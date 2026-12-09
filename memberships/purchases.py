import hashlib
import hmac
import json
import secrets
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from commerce.models import ShippingAddress
from commerce.shipping import (
    active_shipping_area,
    shipping_address_version,
    shipping_recipient_details,
)
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone
from identity.locks import lock_user_for_shared_read
from identity.models import AuditLog, User
from members.administrative_units import province_exists, ward_choices
from memberships.banks import transfer_qr_payload
from memberships.contract_pdfs import (
    CSAContractPDFStorageError,
    delete_contract_documents,
    get_contract_pdf_storage,
)
from memberships.contract_versions import issue_contract_version
from memberships.contracts import build_online_contract_snapshot, create_online_contract
from memberships.coupons import (
    CouponError,
    check_coupon_customer,
    coupon_for_code,
    coupon_quote_snapshot,
    discounted_plan,
)
from memberships.expiry import (
    expire_csa_purchase_request_if_due,
    expire_due_csa_purchase_requests,
    purchase_request_expires_at,
)
from memberships.models import (
    CSAContract,
    CSAContractVersionReason,
    CSACoupon,
    CSAPurchasePayment,
    CSAPurchasePaymentStatus,
    CSAPurchaseRefundStatus,
    CSAPurchaseRequest,
    CSAPurchaseRequestStatus,
    Membership,
    MembershipPackage,
    MembershipPackagePriceOption,
    MembershipPaymentPlan,
    MembershipPaymentPlanInstallment,
    MembershipPaymentSettings,
    MembershipStatus,
    generate_csa_purchase_request_code,
)
from memberships.payment_plans import (
    PaymentPlanValidationError,
    validate_payment_plan_configuration,
)
from memberships.payments import (
    CSAPaymentError,
    confirm_locked_csa_payment,
    ensure_csa_payment_schedule,
    set_csa_payment_due_dates,
)
from memberships.services import MembershipOverlap, add_months, assign_membership
from memberships.terms import InvalidCSATerms, get_csa_terms, get_current_csa_terms
from memberships.voucher_usage import consume_coupon, release_coupon


class CSAPurchaseError(ValueError):
    code = "invalid_csa_purchase_request"


class PurchaseRequestConflict(CSAPurchaseError):
    code = "csa_purchase_request_open_exists"


class PurchasePackageUnavailable(CSAPurchaseError):
    code = "csa_purchase_package_unavailable"


class PurchasePaymentPlanRequired(CSAPurchaseError):
    code = "csa_purchase_payment_plan_required"


class PurchasePaymentPlanUnavailable(CSAPurchaseError):
    code = "csa_purchase_payment_plan_unavailable"


class PaymentSettingsUnavailable(CSAPurchaseError):
    code = "csa_purchase_payment_unavailable"


class PurchaseAddressInvalid(CSAPurchaseError):
    code = "invalid_csa_purchase_address"


class PurchaseShippingAreaUnsupported(CSAPurchaseError):
    code = "csa_shipping_area_unsupported"


class AuthAccountIncomplete(CSAPurchaseError):
    code = "csa_purchase_auth_account_incomplete"
    client_message = (
        "Please add a supported delivery address in Account before purchasing a CSA package."
    )


class AuthAccountInactive(CSAPurchaseError):
    code = "account_inactive"


class PurchaseConfirmationDenied(CSAPurchaseError):
    code = "csa_purchase_request_not_found"


class PurchaseTransitionConflict(CSAPurchaseError):
    code = "csa_purchase_request_not_pending"


class PurchaseRequestExpired(CSAPurchaseError):
    code = "csa_purchase_request_expired"


class PaymentQuoteUnavailable(CSAPurchaseError):
    code = "csa_payment_quote_unavailable"


class PaymentQuoteExpired(CSAPurchaseError):
    code = "csa_payment_quote_expired"


class PaymentQuoteIdentityMismatch(CSAPurchaseError):
    code = "csa_payment_quote_identity_mismatch"


class PurchaseTermsChanged(CSAPurchaseError):
    code = "csa_purchase_terms_changed"


class PaymentQuoteTermsChanged(PurchaseTermsChanged):
    pass


class PurchaseAdminNotFound(CSAPurchaseError):
    code = "csa_purchase_request_not_found"


class PurchaseAdminWorkflowConflict(CSAPurchaseError):
    code = "csa_purchase_request_state_conflict"


class PurchaseStartDateInvalid(CSAPurchaseError):
    code = "csa_purchase_start_date_before_next_available"


class PurchaseRefundConflict(CSAPurchaseError):
    code = "csa_purchase_refund_state_conflict"


PAYMENT_QUOTE_TTL = timedelta(minutes=5)
PAYMENT_QUOTE_SALT = "memberships.csa-payment-quote.v1"
LEGACY_PAYMENT_QUOTE_VERSION = 1
PAYMENT_QUOTE_VERSION = 2


def _required_snapshot(value, label: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise CSAPurchaseError(f"{label} is required")
    return normalized


def _normalized_address(*, province_code, ward_code, address) -> tuple[str, str, str]:
    province_code = _required_snapshot(province_code, "Province")
    ward_code = _required_snapshot(ward_code, "Ward")
    address = _required_snapshot(address, "Address")
    if not province_exists(province_code):
        raise PurchaseAddressInvalid("Province code is invalid")
    valid_wards = {code for code, _name in ward_choices(province_code, "vi")}
    if ward_code not in valid_wards:
        raise PurchaseAddressInvalid("Ward code does not belong to province")
    return province_code, ward_code, address


def _validated_address(*, province_code, ward_code, address) -> tuple[str, str, str]:
    province_code, ward_code, address = _normalized_address(
        province_code=province_code,
        ward_code=ward_code,
        address=address,
    )
    area = active_shipping_area(province_code=province_code, ward_code=ward_code)
    if area is None:
        raise PurchaseShippingAreaUnsupported("Shipping area is not supported")
    return province_code, ward_code, address


def _require_authenticated_user(user):
    if user is None or not user.is_authenticated:
        raise AuthAccountInactive("An authenticated account is required")


def _locked_authenticated_identity(user) -> dict:
    _require_authenticated_user(user)
    locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
    return _purchase_identity_from_locked_user(locked_user)


def _purchase_identity_from_locked_user(
    locked_user, *, quote_version=PAYMENT_QUOTE_VERSION
) -> dict:
    if locked_user is None or not locked_user.can_access_core():
        raise AuthAccountInactive("The account cannot access Core")
    try:
        shipping_address = ShippingAddress.objects.select_for_update().get(user=locked_user)
    except ShippingAddress.DoesNotExist as error:
        raise AuthAccountIncomplete("Delivery address is missing") from error

    if quote_version == LEGACY_PAYMENT_QUOTE_VERSION:
        # V1 fingerprints bind to the contact stored on the address row.
        contact = {
            "recipient_name": shipping_address.recipient_name.strip(),
            "phone_number": shipping_address.phone_number.strip(),
        }
    else:
        contact = shipping_recipient_details(shipping_address, user=locked_user)
    values = {
        "name": contact["recipient_name"],
        "phone": contact["phone_number"],
        "province_code": str(shipping_address.province_code or "").strip(),
        "ward_code": str(shipping_address.ward_code or "").strip(),
        "address": str(shipping_address.address or "").strip(),
    }
    if any(not value for value in values.values()):
        raise AuthAccountIncomplete("Auth Account profile is incomplete")
    try:
        values["phone"] = normalize_vietnam_phone(values["phone"])
        (
            values["province_code"],
            values["ward_code"],
            values["address"],
        ) = _validated_address(
            province_code=values["province_code"],
            ward_code=values["ward_code"],
            address=values["address"],
        )
    except (InvalidPhoneNumber, CSAPurchaseError) as error:
        raise AuthAccountIncomplete("Auth Account profile is incomplete") from error
    values["email"] = locked_user.email
    values["user"] = locked_user
    values["shipping_address_updated_at"] = shipping_address.updated_at.isoformat()
    values["shipping_address_version"] = shipping_address_version(shipping_address, **contact)
    return values


@transaction.atomic
def update_membership_payment_settings(
    *,
    bank_bin,
    bank_name,
    account_number,
    account_name,
    direct_transfer_enabled,
    actor=None,
) -> MembershipPaymentSettings:
    # Assignment/quotes hold owner identity before this singleton. Acquire the
    # actor FK reader first too, avoiding Settings -> User versus User -> Settings.
    if actor is not None:
        lock_user_for_shared_read(actor.pk)
    values = {
        "bank_bin": str(bank_bin or "").strip(),
        "bank_name": str(bank_name or "").strip(),
        "account_number": str(account_number or "").strip(),
        "account_name": str(account_name or "").strip(),
        "direct_transfer_enabled": bool(direct_transfer_enabled),
        "updated_by": actor,
    }
    try:
        current = MembershipPaymentSettings.objects.select_for_update().get(pk="default")
    except MembershipPaymentSettings.DoesNotExist:
        try:
            with transaction.atomic():
                return MembershipPaymentSettings.objects.create(key="default", **values)
        except IntegrityError:
            current = MembershipPaymentSettings.objects.select_for_update().get(pk="default")

    for field, value in values.items():
        setattr(current, field, value)
    current.version += 1
    current.save()
    return current


def _locked_payment_settings() -> MembershipPaymentSettings:
    try:
        settings = MembershipPaymentSettings.objects.select_for_update().get(pk="default")
    except MembershipPaymentSettings.DoesNotExist as error:
        raise PaymentSettingsUnavailable("CSA payment settings are missing") from error
    if not settings.direct_transfer_enabled:
        raise PaymentSettingsUnavailable("Direct transfer is disabled")
    try:
        settings.full_clean(validate_unique=False, validate_constraints=False)
    except ValidationError as error:
        raise PaymentSettingsUnavailable("CSA payment settings are invalid") from error
    return settings


def _matching_purchase_requests(*, user, phone_e164):
    match = Q(phone_e164=phone_e164)
    if user is not None:
        match |= Q(user_id=user.pk)
    return CSAPurchaseRequest.objects.filter(match)


def _require_available_purchase_slot(*, user, phone_e164, now, coupon_id=None):
    requests = _matching_purchase_requests(user=user, phone_e164=phone_e164)
    expire_due_csa_purchase_requests(requests, now=now, additional_coupon_ids=(coupon_id,))
    if requests.filter(open_slot=True).exists():
        raise PurchaseRequestConflict("User already has an open CSA purchase request")


@transaction.atomic
def create_csa_purchase_request(
    *,
    package_id,
    price_option_id,
    payment_plan_id=None,
    zalo_whatsapp=None,
    terms_locale="vi",
    terms_version=None,
    terms_hash=None,
    terms_acceptance_ip=None,
    terms_acceptance_user_agent=None,
    user=None,
) -> CSAPurchaseRequest:
    identity = _locked_authenticated_identity(user)
    user = identity["user"]
    name = identity["name"]
    normalized_phone = identity["phone"]
    province_code = identity["province_code"]
    ward_code = identity["ward_code"]
    address = identity["address"]
    email = identity["email"]
    zalo_whatsapp = str(zalo_whatsapp or "").strip() or None
    terms = get_current_csa_terms(terms_locale)
    if terms_version is not None and (
        not hmac.compare_digest(str(terms_version), terms["version"])
        or not hmac.compare_digest(str(terms_hash or ""), terms["hash"])
    ):
        raise PurchaseTermsChanged("CSA terms changed")
    terms_accepted_at = timezone.now()
    try:
        package = MembershipPackage.objects.select_for_update().get(pk=package_id, is_active=True)
        option = MembershipPackagePriceOption.objects.select_for_update().get(
            pk=price_option_id,
            package=package,
            is_active=True,
        )
    except (MembershipPackage.DoesNotExist, MembershipPackagePriceOption.DoesNotExist) as error:
        raise PurchasePackageUnavailable("Package or price option is unavailable") from error

    plan = None
    plan_installments = []
    if payment_plan_id is not None:
        try:
            plan = MembershipPaymentPlan.objects.select_for_update().get(pk=payment_plan_id)
        except MembershipPaymentPlan.DoesNotExist as error:
            raise PurchasePaymentPlanUnavailable("Payment plan is unavailable") from error
        if plan.price_option_id != option.pk or not plan.is_active:
            raise PurchasePaymentPlanUnavailable("Payment plan is unavailable")
        plan_installments = list(
            MembershipPaymentPlanInstallment.objects.select_for_update()
            .filter(payment_plan=plan)
            .order_by("sequence", "id")
        )
        try:
            validate_payment_plan_configuration(plan, plan_installments)
        except PaymentPlanValidationError as error:
            raise PurchasePaymentPlanUnavailable("Payment plan is unavailable") from error
    elif MembershipPaymentPlan.objects.filter(price_option=option, is_active=True).exists():
        raise PurchasePaymentPlanRequired("Select a payment plan for this price option")

    plan_snapshot = (
        [
            {
                "sequence": row.sequence,
                "amount": format(row.amount, "f"),
                "cycle_count": row.cycle_count,
            }
            for row in plan_installments
        ]
        if plan is not None
        else None
    )

    _require_available_purchase_slot(user=user, phone_e164=normalized_phone, now=timezone.now())

    payment = _locked_payment_settings()
    request_code = generate_csa_purchase_request_code()
    item = CSAPurchaseRequest(
        user=user,
        request_code=request_code,
        phone_e164=normalized_phone,
        name_snapshot=name,
        email_snapshot=email,
        zalo_whatsapp_snapshot=zalo_whatsapp,
        province_code_snapshot=province_code,
        ward_code_snapshot=ward_code,
        address_snapshot=address,
        package=package,
        price_option=option,
        payment_plan=plan,
        package_name_snapshot=package.name,
        price_option_name_snapshot=f"{option.duration_months} months",
        duration_months_snapshot=option.duration_months,
        amount_snapshot=int(plan.total_amount) if plan is not None else option.total_price_vnd,
        price_option_monthly_amount_snapshot=option.monthly_price_vnd,
        payment_plan_name_snapshot=plan.name if plan is not None else None,
        payment_type_snapshot=plan.payment_type if plan is not None else None,
        total_payment_amount_snapshot=plan.total_amount if plan is not None else None,
        installment_count_snapshot=plan.installment_count if plan is not None else None,
        payment_installments_snapshot=plan_snapshot,
        currency_snapshot="VND",
        bank_bin_snapshot=payment.bank_bin,
        bank_name_snapshot=payment.bank_name,
        account_number_snapshot=payment.account_number,
        account_name_snapshot=payment.account_name,
        transfer_content=request_code,
        payment_config_version=payment.version,
        terms_version=terms["version"],
        terms_locale=terms["locale"],
        terms_snapshot=terms["content"],
        terms_hash=terms["hash"],
        terms_accepted_at=terms_accepted_at,
        terms_acceptance_ip=terms_acceptance_ip,
        terms_acceptance_user_agent=(str(terms_acceptance_user_agent or "")[:1000] or None),
        terms_acceptance_method="online",
        expires_at=purchase_request_expires_at(now=terms_accepted_at),
    )
    try:
        with transaction.atomic():
            item.save(force_insert=True)
    except IntegrityError as error:
        if (
            _matching_purchase_requests(user=user, phone_e164=normalized_phone)
            .filter(open_slot=True)
            .exists()
        ):
            raise PurchaseRequestConflict(
                "Phone already has an open CSA purchase request"
            ) from error
        raise
    try:
        if item.payment_plan_id is not None:
            ensure_csa_payment_schedule(request_id=item.pk)
    except CSAPaymentError as error:
        raise CSAPurchaseError("Purchase payment schedule is invalid") from error
    return item


def _purchase_identity_fingerprint(identity: dict) -> str:
    canonical = json.dumps(
        {
            "address": identity["address"],
            "name": identity["name"],
            "phone": identity["phone"],
            "province_code": identity["province_code"],
            "ward_code": identity["ward_code"],
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _quote_plan_snapshot(*, option, payment_plan_id):
    plan = None
    rows = []
    if payment_plan_id is not None:
        try:
            plan = MembershipPaymentPlan.objects.select_for_update().get(pk=payment_plan_id)
        except MembershipPaymentPlan.DoesNotExist as error:
            raise PurchasePaymentPlanUnavailable("Payment plan is unavailable") from error
        if plan.price_option_id != option.pk or not plan.is_active:
            raise PurchasePaymentPlanUnavailable("Payment plan is unavailable")
        rows = list(
            MembershipPaymentPlanInstallment.objects.select_for_update()
            .filter(payment_plan=plan)
            .order_by("sequence", "id")
        )
        try:
            validate_payment_plan_configuration(plan, rows)
        except PaymentPlanValidationError as error:
            raise PurchasePaymentPlanUnavailable("Payment plan is unavailable") from error
    elif MembershipPaymentPlan.objects.filter(price_option=option, is_active=True).exists():
        raise PurchasePaymentPlanRequired("Select a payment plan for this price option")

    if plan is None:
        total_amount = str(option.total_price_vnd)
        installments = [
            {
                "sequence": 1,
                "amount": total_amount,
                "cycle_count": option.duration_months,
            }
        ]
        return {
            "id": None,
            "name": None,
            "payment_type": "full",
            "total_amount": total_amount,
            "initial_payment_amount": total_amount,
            "installment_count": 1,
            "installments": installments,
        }
    installments = [
        {
            "sequence": row.sequence,
            "amount": format(row.amount, "f"),
            "cycle_count": row.cycle_count,
        }
        for row in rows
    ]
    return {
        "id": str(plan.pk),
        "name": plan.name,
        "payment_type": plan.payment_type,
        "total_amount": format(plan.total_amount, "f"),
        "initial_payment_amount": installments[0]["amount"],
        "installment_count": plan.installment_count,
        "installments": installments,
    }


def _quote_token(payload: dict) -> str:
    return signing.dumps(payload, salt=PAYMENT_QUOTE_SALT, compress=True)


def _quote_positive_amount(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return Decimal(value) > 0 and Decimal(value) == Decimal(value).to_integral_value()
    except (InvalidOperation, ValueError):
        return False


def _validate_payment_quote(quote: dict, *, now) -> dict:
    """Validate every signed quote field before it is used to create a request."""
    if (
        quote.get("v") not in (LEGACY_PAYMENT_QUOTE_VERSION, PAYMENT_QUOTE_VERSION)
        or not isinstance(quote.get("nonce"), str)
        or len(quote["nonce"]) < 32
    ):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    if not isinstance(quote.get("request_code"), str) or not quote["request_code"].startswith(
        "CSA-"
    ):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    expires_at = parse_datetime(str(quote.get("expires_at") or ""))
    if expires_at is None or timezone.is_naive(expires_at) or now >= expires_at:
        raise PaymentQuoteExpired("Payment quote has expired")
    subject = quote.get("subject")
    selection = quote.get("selection")
    payment = quote.get("payment")
    terms = quote.get("terms")
    if not all(isinstance(value, dict) for value in (subject, selection, payment, terms)):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    if subject.get("kind") == "user":
        valid_subject = (
            isinstance(subject.get("user_id"), str)
            and bool(subject["user_id"])
            and isinstance(subject.get("fingerprint"), str)
            and len(subject["fingerprint"]) == 64
        )
    else:
        valid_subject = False
    if not valid_subject:
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    plan = selection.get("plan")
    if (
        not isinstance(plan, dict)
        or not isinstance(selection.get("package_id"), str)
        or not isinstance(selection.get("price_option_id"), str)
        or not isinstance(selection.get("package_name"), str)
        or not isinstance(selection.get("price_option_name"), str)
        or not isinstance(selection.get("duration_months"), int)
        or selection["duration_months"] < 1
        or not _quote_positive_amount(selection.get("monthly_price"))
    ):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    for identifier in (
        selection["package_id"],
        selection["price_option_id"],
        plan.get("id"),
        quote.get("coupon_id"),
    ):
        if identifier is not None:
            try:
                uuid.UUID(identifier)
            except (ValueError, TypeError, AttributeError) as error:
                raise PaymentQuoteUnavailable("Payment quote is unavailable") from error
    if plan.get("payment_type") not in {"full", "installment"} or not _quote_positive_amount(
        plan.get("total_amount")
    ):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    rows = plan.get("installments")
    if not isinstance(rows, list) or not rows or plan.get("installment_count") != len(rows):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    sequences = []
    total_amount = Decimal("0")
    total_cycles = 0
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("sequence"), int)
            or row["sequence"] < 1
            or not _quote_positive_amount(row.get("amount"))
            or not isinstance(row.get("cycle_count"), int)
            or row["cycle_count"] < 1
        ):
            raise PaymentQuoteUnavailable("Payment quote is unavailable")
        sequences.append(row["sequence"])
        total_amount += Decimal(row["amount"])
        total_cycles += row["cycle_count"]
    if (
        sorted(sequences) != list(range(1, len(rows) + 1))
        or total_amount != Decimal(plan["total_amount"])
        or total_cycles != selection["duration_months"]
    ):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    if plan["payment_type"] == "full" and len(rows) != 1:
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    if plan["payment_type"] == "installment" and len(rows) < 2:
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    if plan.get("initial_payment_amount") != rows[0]["amount"]:
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    coupon = quote.get("coupon")
    if coupon is not None:
        if not isinstance(coupon, dict) or not isinstance(quote.get("coupon_id"), str):
            raise PaymentQuoteUnavailable("Payment quote is unavailable")
        required = (
            "coupon_code",
            "discount_type",
            "discount_value",
            "discount_amount",
            "contract_total_before_discount",
            "payment_plan_total_before_discount",
            "customer_payable_total",
            "initial_payment_before_discount",
            "initial_payment_after_discount",
        )
        if any(not isinstance(coupon.get(key), str) for key in required):
            raise PaymentQuoteUnavailable("Payment quote is unavailable")
        discount = Decimal(coupon["discount_amount"])
        first = Decimal(rows[0]["amount"])
        if (
            coupon["discount_type"] not in {"percent", "fixed"}
            or discount < 0
            or discount > first
            or Decimal(coupon["payment_plan_total_before_discount"]) != total_amount
            or Decimal(coupon["initial_payment_before_discount"]) != first
            or Decimal(coupon["initial_payment_after_discount"]) != first - discount
            or Decimal(coupon["customer_payable_total"]) != total_amount - discount
        ):
            raise PaymentQuoteUnavailable("Payment quote is unavailable")
    required_payment = (
        "bank_bin",
        "bank_name",
        "account_number",
        "account_name",
        "transfer_content",
        "payment_config_version",
    )
    if any(
        not isinstance(payment.get(key), str) or not payment[key].strip()
        for key in required_payment[:-1]
    ) or not isinstance(payment.get("payment_config_version"), int):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    if not all(
        isinstance(terms.get(key), str) and terms[key] for key in ("version", "locale", "hash")
    ):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    return quote


def _load_payment_quote(*, quote_token: str, now) -> dict:
    try:
        quote = signing.loads(
            quote_token,
            salt=PAYMENT_QUOTE_SALT,
            max_age=PAYMENT_QUOTE_TTL,
        )
    except signing.SignatureExpired as error:
        raise PaymentQuoteExpired("Payment quote has expired") from error
    except (signing.BadSignature, TypeError, ValueError) as error:
        raise PaymentQuoteUnavailable("Payment quote is unavailable") from error
    if not isinstance(quote, dict):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    try:
        return _validate_payment_quote(quote, now=now)
    except PaymentQuoteExpired:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise PaymentQuoteUnavailable("Payment quote is unavailable") from error


def _selected_quote_plan(*, package_id, price_option_id, payment_plan_id=None):
    try:
        package = MembershipPackage.objects.select_for_update().get(pk=package_id, is_active=True)
        option = MembershipPackagePriceOption.objects.select_for_update().get(
            pk=price_option_id, package=package, is_active=True
        )
    except (MembershipPackage.DoesNotExist, MembershipPackagePriceOption.DoesNotExist) as error:
        raise PurchasePackageUnavailable("Package or price option is unavailable") from error
    plan = _quote_plan_snapshot(option=option, payment_plan_id=payment_plan_id)
    return package, option, plan


def _coupon_payment_payload(plan, coupon=None):
    summary = {
        "payment_type": plan["payment_type"],
        "total_amount": plan["total_amount"],
        "initial_payment_amount": plan["initial_payment_amount"],
        "installment_count": plan["installment_count"],
        "installments": plan["installments"],
    }
    if not coupon:
        return {"payment_summary": summary}
    summary.update(
        {
            key: coupon[key]
            for key in (
                "contract_total_before_discount",
                "payment_plan_total_before_discount",
                "discount_amount",
                "customer_payable_total",
                "initial_payment_before_discount",
            )
        }
    )
    summary["initial_payment_amount"] = coupon["initial_payment_after_discount"]
    summary["installments"] = discounted_plan(plan, coupon)
    return {
        "payment_summary": summary,
        "coupon": {
            "code": coupon["coupon_code"],
            **{
                key: coupon[key]
                for key in (
                    "discount_type",
                    "discount_value",
                    "maximum_discount_amount",
                    "discount_amount",
                )
            },
        },
    }


@transaction.atomic
def preview_csa_voucher(*, user, package_id, price_option_id, coupon_code, payment_plan_id=None):
    _require_authenticated_user(user)
    if not user.can_access_core():
        raise AuthAccountInactive("The account cannot access Core")
    package, option, plan = _selected_quote_plan(
        package_id=package_id, price_option_id=price_option_id, payment_plan_id=payment_plan_id
    )
    coupon = coupon_for_code(coupon_code)
    check_coupon_customer(coupon=coupon, user=user)
    snapshot = coupon_quote_snapshot(
        coupon=coupon,
        package_id=package.pk,
        price_option_id=option.pk,
        plan={**plan, "contract_total": str(option.total_price_vnd)},
        now=timezone.now(),
    )
    return _coupon_payment_payload(plan, snapshot)


@transaction.atomic
def create_csa_payment_quote(
    *,
    package_id,
    price_option_id,
    payment_plan_id=None,
    coupon_code=None,
    terms_locale="vi",
    terms_version=None,
    terms_hash=None,
    user=None,
    now=None,
) -> tuple[str, dict]:
    identity = _locked_authenticated_identity(user)
    user = identity["user"]
    subject = {
        "kind": "user",
        "user_id": str(user.pk),
        "fingerprint": _purchase_identity_fingerprint(identity),
        "shipping_address_updated_at": identity["shipping_address_updated_at"],
        "shipping_address_version": identity["shipping_address_version"],
    }
    package, option, plan = _selected_quote_plan(
        package_id=package_id, price_option_id=price_option_id, payment_plan_id=payment_plan_id
    )
    payment = _locked_payment_settings()
    terms = get_current_csa_terms(terms_locale)
    if terms_version is not None and (
        not hmac.compare_digest(str(terms_version), terms["version"])
        or not hmac.compare_digest(str(terms_hash or ""), terms["hash"])
    ):
        raise PaymentQuoteTermsChanged("CSA terms changed")
    now = now or timezone.now()
    coupon = coupon_for_code(coupon_code) if coupon_code is not None else None
    coupon_snapshot = None
    if coupon is not None:
        check_coupon_customer(coupon=coupon, user=user)
        coupon_snapshot = coupon_quote_snapshot(
            coupon=coupon,
            package_id=package.pk,
            price_option_id=option.pk,
            plan={**plan, "contract_total": str(option.total_price_vnd)},
            now=now,
        )
    if (
        _matching_purchase_requests(user=identity["user"], phone_e164=identity["phone"])
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now), open_slot=True)
        .exists()
    ):
        raise PurchaseRequestConflict("User already has an open CSA purchase request")
    expires_at = now + PAYMENT_QUOTE_TTL
    request_code = generate_csa_purchase_request_code()
    quote = {
        "v": PAYMENT_QUOTE_VERSION,
        "nonce": secrets.token_hex(32),
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "subject": subject,
        "request_code": request_code,
        "selection": {
            "package_id": str(package.pk),
            "package_name": package.name,
            "price_option_id": str(option.pk),
            "price_option_name": f"{option.duration_months} months",
            "duration_months": option.duration_months,
            "monthly_price": str(option.monthly_price_vnd),
            "plan": plan,
        },
        "payment": {
            "bank_bin": payment.bank_bin,
            "bank_name": payment.bank_name,
            "account_number": payment.account_number,
            "account_name": payment.account_name,
            "transfer_content": request_code,
            "payment_config_version": payment.version,
        },
        "terms": {
            "version": terms["version"],
            "locale": terms["locale"],
            "hash": terms["hash"],
        },
    }
    if coupon_snapshot is not None:
        quote["coupon_id"] = str(coupon.pk)
        quote["coupon"] = coupon_snapshot
    return _quote_token(quote), quote


def csa_payment_quote_payload(quote_token: str, quote: dict) -> dict:
    plan = quote["selection"]["plan"]
    payment = quote["payment"]
    coupon = quote.get("coupon")
    initial_amount = (
        coupon["initial_payment_after_discount"] if coupon else plan["initial_payment_amount"]
    )
    result = {
        "quote_token": quote_token,
        "expires_at": quote["expires_at"],
        "request_code": quote["request_code"],
        "payment": {
            "amount": initial_amount,
            "bank_code": payment["bank_bin"],
            "bank_name": payment["bank_name"],
            "account_number": payment["account_number"],
            "account_name": payment["account_name"],
            "transfer_content": payment["transfer_content"],
        },
        **_coupon_payment_payload(plan, coupon),
        "terms": quote["terms"],
        "qr_payload": {
            **transfer_qr_payload(
                bank_bin=payment["bank_bin"],
                account_number=payment["account_number"],
                account_name=payment["account_name"],
                amount=initial_amount,
                content=payment["transfer_content"],
            ),
            "format": "text",
            "template": "compact2",
        },
    }
    for key in ("shipping_address_updated_at", "shipping_address_version"):
        if value := quote["subject"].get(key):
            result[key] = value
    return result


@transaction.atomic
def confirm_csa_payment_quote(*, quote_token, user=None, now=None) -> CSAPurchaseRequest:
    _require_authenticated_user(user)
    supplied_now = now
    now = now or timezone.now()
    quote = _load_payment_quote(quote_token=quote_token, now=now)
    subject = quote["subject"]
    if subject.get("kind") != "user" or str(user.pk) != subject.get("user_id"):
        raise PaymentQuoteIdentityMismatch("Payment quote is unavailable")
    # User is the serialization boundary; never lock a request before its owner.
    locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
    if locked_user is None or not locked_user.can_access_core():
        raise AuthAccountInactive("The account cannot access Core")
    existing = (
        CSAPurchaseRequest.objects.select_for_update().filter(quote_nonce=quote["nonce"]).first()
    )
    if existing is not None:
        if existing.user_id != locked_user.pk:
            raise PaymentQuoteIdentityMismatch("Payment quote is unavailable")
        return existing
    identity = _purchase_identity_from_locked_user(locked_user, quote_version=quote["v"])
    user = locked_user
    if not hmac.compare_digest(
        str(subject.get("fingerprint") or ""), _purchase_identity_fingerprint(identity)
    ):
        raise PaymentQuoteIdentityMismatch("Payment quote is unavailable")

    selection = quote["selection"]
    plan_data = selection.get("plan")
    payment = quote["payment"]
    terms_data = quote["terms"]
    if not isinstance(selection, dict) or not isinstance(plan_data, dict):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    try:
        package = MembershipPackage.objects.select_for_update().get(pk=selection["package_id"])
        option = MembershipPackagePriceOption.objects.select_for_update().get(
            pk=selection["price_option_id"], package=package
        )
        plan = (
            MembershipPaymentPlan.objects.select_for_update().get(pk=plan_data["id"])
            if plan_data.get("id")
            else None
        )
    except (
        KeyError,
        MembershipPackage.DoesNotExist,
        MembershipPackagePriceOption.DoesNotExist,
        MembershipPaymentPlan.DoesNotExist,
    ) as error:
        raise PaymentQuoteUnavailable("Payment quote is unavailable") from error
    if plan is not None and plan.price_option_id != option.pk:
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    try:
        terms = get_csa_terms(version=terms_data["version"], locale=terms_data["locale"])
    except (KeyError, InvalidCSATerms) as error:
        raise PaymentQuoteUnavailable("Payment quote is unavailable") from error
    if not hmac.compare_digest(str(terms_data.get("hash") or ""), terms["hash"]):
        raise PaymentQuoteUnavailable("Payment quote is unavailable")

    _require_available_purchase_slot(
        user=identity["user"],
        phone_e164=identity["phone"],
        now=now,
        coupon_id=quote.get("coupon_id"),
    )
    coupon = None
    coupon_snapshot = quote.get("coupon")
    if coupon_snapshot is not None:
        try:
            coupon = CSACoupon.objects.select_for_update().get(pk=quote["coupon_id"])
        except CSACoupon.DoesNotExist as error:
            raise CouponError("coupon_invalid") from error
        if coupon.used_count >= coupon.usage_limit:
            raise CouponError("coupon_usage_exhausted")
        if coupon.application_scope not in {"csa", "both"}:
            raise CouponError("coupon_scope_mismatch")
        check_coupon_customer(coupon=coupon, user=user)

    # User, address, catalog and coupon locks may have waited past the TTL.
    # Revalidate before writing a new financial record; supplied clocks are for
    # deterministic callers/tests, production always uses the current time.
    now = supplied_now or timezone.now()
    _load_payment_quote(quote_token=quote_token, now=now)
    installments = plan_data.get("installments")
    if not isinstance(installments, list) or not installments:
        raise PaymentQuoteUnavailable("Payment quote is unavailable")
    item = CSAPurchaseRequest(
        user=identity["user"],
        request_code=quote["request_code"],
        quote_nonce=quote["nonce"],
        phone_e164=identity["phone"],
        name_snapshot=identity["name"],
        email_snapshot=identity["email"],
        province_code_snapshot=identity["province_code"],
        ward_code_snapshot=identity["ward_code"],
        address_snapshot=identity["address"],
        package=package,
        price_option=option,
        payment_plan=plan,
        package_name_snapshot=selection["package_name"],
        price_option_name_snapshot=selection["price_option_name"],
        duration_months_snapshot=selection["duration_months"],
        amount_snapshot=int(plan_data["total_amount"]),
        price_option_monthly_amount_snapshot=selection["monthly_price"],
        payment_plan_name_snapshot=plan_data["name"] if plan is not None else None,
        payment_type_snapshot=plan_data["payment_type"] if plan is not None else None,
        total_payment_amount_snapshot=plan_data["total_amount"] if plan is not None else None,
        installment_count_snapshot=plan_data["installment_count"] if plan is not None else None,
        payment_installments_snapshot=(
            discounted_plan(plan_data, coupon_snapshot)
            if coupon_snapshot and plan is not None
            else installments
            if plan is not None
            else None
        ),
        coupon=coupon,
        coupon_snapshot=coupon_snapshot,
        customer_payable_total_snapshot=(
            coupon_snapshot["customer_payable_total"] if coupon_snapshot else None
        ),
        currency_snapshot="VND",
        bank_bin_snapshot=payment["bank_bin"],
        bank_name_snapshot=payment["bank_name"],
        account_number_snapshot=payment["account_number"],
        account_name_snapshot=payment["account_name"],
        transfer_content=payment["transfer_content"],
        payment_config_version=payment["payment_config_version"],
        terms_version=terms["version"],
        terms_locale=terms["locale"],
        terms_snapshot=terms["content"],
        terms_hash=terms["hash"],
        terms_accepted_at=now,
        terms_acceptance_method="online",
        status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED,
        payment_confirmed_at=now,
        expires_at=purchase_request_expires_at(now=now),
    )
    try:
        with transaction.atomic():
            item.save(force_insert=True)
    except (IntegrityError, ValidationError) as error:
        existing = (
            CSAPurchaseRequest.objects.select_for_update()
            .filter(quote_nonce=quote["nonce"])
            .first()
        )
        if existing is not None:
            if existing.user_id != user.pk:
                raise PaymentQuoteIdentityMismatch("Payment quote is unavailable") from error
            return existing
        if (
            _matching_purchase_requests(user=user, phone_e164=identity["phone"])
            .filter(open_slot=True)
            .exists()
        ):
            raise PurchaseRequestConflict(
                "Phone already has an open CSA purchase request"
            ) from error
        raise PaymentQuoteUnavailable("Payment quote is unavailable") from error
    try:
        ensure_csa_payment_schedule(request_id=item.pk)
        first = CSAPurchasePayment.objects.select_for_update().get(
            purchase_request=item, installment_sequence=1
        )
        first.status = CSAPurchasePaymentStatus.REPORTED
        first.save(update_fields=["status", "updated_at"])
    except CSAPaymentError as error:
        raise CSAPurchaseError("Purchase payment schedule is invalid") from error
    if coupon is not None:
        consume_coupon(coupon=coupon, user=user, purchase_request=item)
    return item


def confirm_csa_purchase_payment(*, request_id, user=None) -> CSAPurchaseRequest:
    _require_authenticated_user(user)
    with transaction.atomic():
        locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
        if locked_user is None or not locked_user.can_access_core():
            raise AuthAccountInactive("The account cannot access Core")
        try:
            item = CSAPurchaseRequest.objects.select_for_update().get(pk=request_id)
        except CSAPurchaseRequest.DoesNotExist as error:
            raise PurchaseConfirmationDenied("Purchase request is unavailable") from error
        if item.user_id != locked_user.pk:
            raise PurchaseConfirmationDenied("Purchase request is unavailable")
        expire_csa_purchase_request_if_due(request_id=item.pk)
        item.refresh_from_db()
        expired = item.status == CSAPurchaseRequestStatus.EXPIRED
        if not expired:
            if item.status != CSAPurchaseRequestStatus.PENDING:
                raise PurchaseTransitionConflict("Purchase request is no longer pending")

            try:
                ensure_csa_payment_schedule(request_id=item.pk)
            except CSAPaymentError as error:
                raise CSAPurchaseError("Purchase payment schedule is invalid") from error
            first = CSAPurchasePayment.objects.select_for_update().get(
                purchase_request=item, installment_sequence=1
            )
            if first.status == CSAPurchasePaymentStatus.PENDING:
                first.status = CSAPurchasePaymentStatus.REPORTED
                first.save(update_fields=["status", "updated_at"])

            item.status = CSAPurchaseRequestStatus.PAYMENT_CONFIRMED
            item.payment_confirmed_at = timezone.now()
            item.save(update_fields=["status", "payment_confirmed_at", "updated_at"])
            return item
    # Returning an expired business error inside atomic would undo the expiry,
    # slot/coupon release and audit. Authorization was checked before any write.
    raise PurchaseRequestExpired("Purchase request has expired")


def _audit_purchase_request(*, item, actor, action, **context):
    AuditLog.objects.create(
        user=actor,
        action=f"csa_purchase_request.{action}",
        context={"request_id": str(item.pk), **context},
    )


def _reject_locked_purchase_request(*, item, actor, reason):
    refund_status = (
        CSAPurchaseRefundStatus.PENDING
        if item.status == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED
        else CSAPurchaseRefundStatus.NOT_APPLICABLE
    )
    item.status = CSAPurchaseRequestStatus.REJECTED
    item.rejected_by = actor
    item.rejected_at = timezone.now()
    item.rejection_reason = reason.strip()
    item.refund_status = refund_status
    item.save(
        update_fields=[
            "status",
            "rejected_by",
            "rejected_at",
            "rejection_reason",
            "refund_status",
            "updated_at",
        ]
    )
    _audit_purchase_request(
        item=item,
        actor=actor,
        action="rejected",
        rejection_reason=item.rejection_reason,
        membership_id=None,
        refund_status=item.refund_status,
    )
    release_coupon(purchase_request=item, reason="rejected")


@transaction.atomic
def _reject_csa_purchase_request(*, request_id, reason, actor) -> CSAPurchaseRequest:
    if actor is not None:
        lock_user_for_shared_read(actor.pk)
    try:
        item = CSAPurchaseRequest.objects.select_for_update().get(pk=request_id)
    except CSAPurchaseRequest.DoesNotExist as error:
        raise PurchaseAdminNotFound("Purchase request does not exist") from error
    if item.status == CSAPurchaseRequestStatus.REJECTED:
        return item
    if item.status == CSAPurchaseRequestStatus.EXPIRED:
        raise PurchaseRequestExpired("Purchase request has expired")
    if item.status not in {
        CSAPurchaseRequestStatus.PENDING,
        CSAPurchaseRequestStatus.PAYMENT_CONFIRMED,
    }:
        raise PurchaseAdminWorkflowConflict("Purchase request can no longer be rejected")
    rejection_reason = str(reason or "").strip()
    if not rejection_reason:
        raise CSAPurchaseError("Rejection reason is required")
    _reject_locked_purchase_request(item=item, actor=actor, reason=rejection_reason)
    return item


def reject_csa_purchase_request(*, request_id, reason, actor) -> CSAPurchaseRequest:
    expire_csa_purchase_request_if_due(request_id=request_id)
    return _reject_csa_purchase_request(request_id=request_id, reason=reason, actor=actor)


@transaction.atomic
def _mark_csa_purchase_request_refunded(*, request_id, actor, note="") -> CSAPurchaseRequest:
    note = str(note or "").strip()
    if len(note) > 1000:
        raise CSAPurchaseError("Refund note is too long")
    if actor is not None:
        lock_user_for_shared_read(actor.pk)
    try:
        item = CSAPurchaseRequest.objects.select_for_update().get(pk=request_id)
    except CSAPurchaseRequest.DoesNotExist as error:
        raise PurchaseAdminNotFound("Purchase request does not exist") from error
    if item.status == CSAPurchaseRequestStatus.EXPIRED:
        raise PurchaseRequestExpired("Purchase request has expired")
    if (
        item.status == CSAPurchaseRequestStatus.REJECTED
        and item.refund_status == CSAPurchaseRefundStatus.COMPLETED
    ):
        return item
    if (
        item.status != CSAPurchaseRequestStatus.REJECTED
        or item.refund_status != CSAPurchaseRefundStatus.PENDING
    ):
        raise PurchaseRefundConflict("Purchase request is not awaiting a refund")
    item.refund_status = CSAPurchaseRefundStatus.COMPLETED
    item.refund_marked_at = timezone.now()
    item.refund_marked_by = actor
    item.refund_note = note or None
    item.save(
        update_fields=[
            "refund_status",
            "refund_marked_at",
            "refund_marked_by",
            "refund_note",
            "updated_at",
        ]
    )
    _audit_purchase_request(
        item=item,
        actor=actor,
        action="refund_completed",
        refund_status=item.refund_status,
    )
    release_coupon(purchase_request=item, reason="refunded")
    return item


def mark_csa_purchase_request_refunded(*, request_id, actor, note="") -> CSAPurchaseRequest:
    expire_csa_purchase_request_if_due(request_id=request_id)
    return _mark_csa_purchase_request_refunded(request_id=request_id, actor=actor, note=note)


def approve_csa_purchase_request(
    *, request_id, start_date: date, actor
) -> tuple[CSAPurchaseRequest, Membership | None]:
    storage = get_contract_pdf_storage()
    documents = None
    try:
        with transaction.atomic():
            # Account changes and request creation lock User before touching the request.
            # Serialize approvals for the same buyer and order both account locks by UUID.
            owner_id = (
                CSAPurchaseRequest.objects.filter(pk=request_id)
                .values_list("user_id", flat=True)
                .first()
            )
            actor_id = actor.pk if actor is not None else None
            locked_user = None
            for user_id in sorted({owner_id, actor_id} - {None}):
                if user_id == owner_id:
                    locked_user = User.objects.select_for_update().filter(pk=user_id).first()
                    continue
                try:
                    lock_user_for_shared_read(user_id)
                except User.DoesNotExist:
                    raise PurchaseAdminNotFound("Approving account does not exist") from None
            try:
                item = CSAPurchaseRequest.objects.select_for_update().get(pk=request_id)
            except CSAPurchaseRequest.DoesNotExist as error:
                raise PurchaseAdminNotFound("Purchase request does not exist") from error
            if item.user_id != owner_id:
                raise PurchaseAdminWorkflowConflict("Original purchaser ownership is unavailable")
            if item.status == CSAPurchaseRequestStatus.APPROVED and item.membership_id:
                # Completed replay preserves even suspended/settled guest history.
                # The original purchaser is never inferred from the beneficiary.
                membership = Membership.objects.select_for_update().get(pk=item.membership_id)
                if owner_id is not None and membership.user_id != owner_id:
                    raise PurchaseAdminWorkflowConflict(
                        "Approved purchase ownership is inconsistent"
                    )
                contract = (
                    CSAContract.objects.select_for_update()
                    .filter(purchase_request=item, membership_id=item.membership_id)
                    .first()
                )
                if not contract:
                    raise PurchaseAdminWorkflowConflict(
                        "Approved purchase request is missing its CSA contract"
                    )
                keys = (contract.pdf_vi_storage_key, contract.pdf_en_storage_key)
                try:
                    storage_complete = all(keys) and all(storage.exists(key) for key in keys)
                except Exception:
                    raise CSAContractPDFStorageError(
                        "Approved purchase request contract PDF storage is unavailable"
                    ) from None
                if not storage_complete:
                    raise CSAContractPDFStorageError(
                        "Approved purchase request contract PDF storage is incomplete"
                    )
                return item, membership
            if locked_user is None:
                raise PurchaseAdminWorkflowConflict("Original purchaser ownership is unavailable")
            if not locked_user.can_access_core():
                raise AuthAccountInactive("The account cannot access Core")
            # Recheck after the owner/request waits. Expiry release is the final
            # lock stage of this branch, and its error is raised after commit.
            expire_csa_purchase_request_if_due(request_id=item.pk)
            item.refresh_from_db()
            expired = item.status == CSAPurchaseRequestStatus.EXPIRED
            if not expired:
                if item.status != CSAPurchaseRequestStatus.PAYMENT_CONFIRMED or item.membership_id:
                    raise PurchaseAdminWorkflowConflict(
                        "Only a payment-confirmed request can be approved"
                    )
                existing_memberships = list(
                    Membership.objects.select_for_update()
                    .filter(user=locked_user)
                    .exclude(status=MembershipStatus.REVOKED)
                    .order_by("-start_date", "id")
                )
                proposed_end = add_months(start_date, item.duration_months_snapshot)
                if any(
                    membership.start_date < proposed_end and membership.end_date > start_date
                    for membership in existing_memberships
                ):
                    raise MembershipOverlap("Membership dates overlap an existing membership")
                today = timezone.localdate()
                next_valid_start = max(
                    [
                        today,
                        *(
                            membership.end_date
                            for membership in existing_memberships
                            if membership.end_date > today
                        ),
                    ]
                )
                if start_date < next_valid_start:
                    raise PurchaseStartDateInvalid(
                        "Start date is before the next available user date"
                    )

                ensure_csa_payment_schedule(request_id=item.pk)

                membership = assign_membership(
                    user_id=locked_user.pk,
                    package_id=item.package_id,
                    price_option_id=item.price_option_id,
                    start_date=start_date,
                    farmbrite_order_reference=item.request_code,
                    actor=actor,
                    purchase_request=item,
                )
                item.membership = membership
                item.status = CSAPurchaseRequestStatus.APPROVED
                item.approved_by = actor
                item.approved_at = timezone.now()
                item.save(
                    update_fields=[
                        "membership",
                        "status",
                        "approved_by",
                        "approved_at",
                        "updated_at",
                    ]
                )
                set_csa_payment_due_dates(request_id=item.pk, start_date=start_date)
                first = CSAPurchasePayment.objects.select_for_update().get(
                    purchase_request=item, installment_sequence=1
                )
                confirm_locked_csa_payment(payment=first, amount_paid=first.amount_due, actor=actor)
                from memberships.services import ensure_due_cycles

                ensure_due_cycles(membership)
                snapshot = build_online_contract_snapshot(
                    purchase_request=item,
                    membership=membership,
                )
                contract = create_online_contract(
                    membership_id=membership.pk,
                    purchase_request_id=item.pk,
                    snapshot=snapshot,
                )
                _audit_purchase_request(
                    item=item,
                    actor=actor,
                    action="approved",
                    user_id=str(locked_user.pk),
                    membership_id=str(membership.pk),
                    contract_id=str(contract.pk),
                    contract_reference_code=contract.reference_code,
                    start_date=start_date.isoformat(),
                )
                _version, documents = issue_contract_version(
                    contract_id=contract.pk,
                    reason=CSAContractVersionReason.ISSUED,
                    actor=actor,
                    storage=storage,
                )
        if expired:
            raise PurchaseRequestExpired("Purchase request has expired")
        return item, membership
    except Exception:
        if documents is not None:
            delete_contract_documents(documents, storage=storage)
        raise
