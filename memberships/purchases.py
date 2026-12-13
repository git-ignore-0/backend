import hmac
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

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
from memberships.contract_pdfs import (
    CSAContractPDFStorageError,
    delete_contract_documents,
    get_contract_pdf_storage,
)
from memberships.contract_versions import issue_contract_version
from memberships.contracts import build_online_contract_snapshot, create_online_contract
from memberships.coupons import (
    check_coupon_customer,
    coupon_for_code,
    coupon_quote_snapshot,
    discounted_plan,
)
from memberships.expiry import (
    cancel_locked_request,
    expire_due_csa_purchase_requests,
    expire_locked_request,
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
from memberships.terms import get_current_csa_terms
from memberships.voucher_usage import consume_coupon, lock_coupons, release_coupon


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


class PurchaseTermsChanged(CSAPurchaseError):
    code = "csa_purchase_terms_changed"


class PurchaseAdminNotFound(CSAPurchaseError):
    code = "csa_purchase_request_not_found"


class PurchaseAdminWorkflowConflict(CSAPurchaseError):
    code = "csa_purchase_request_state_conflict"


class PurchaseStartDateInvalid(CSAPurchaseError):
    code = "csa_purchase_start_date_before_next_available"


class PurchaseRefundConflict(CSAPurchaseError):
    code = "csa_purchase_refund_state_conflict"


def csa_purchase_admin_queryset():
    return (
        CSAPurchaseRequest.objects.select_related(
            "user",
            "membership",
            "csa_contract",
            "package",
            "price_option",
            "approved_by",
            "rejected_by",
            "refund_marked_by",
        )
        .prefetch_related(
            Prefetch(
                "payments",
                queryset=CSAPurchasePayment.objects.select_related(
                    "confirmed_by", "rejected_by"
                ).order_by("installment_sequence", "id"),
            )
        )
        .order_by("-created_at", "-id")
    )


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


def _locked_authenticated_identity(user):
    _require_authenticated_user(user)
    # A reassigned phone can still occupy another purchaser's open slot.
    # Discover both owners before taking any catalog or request locks.
    phone = User.objects.filter(pk=user.pk).values("login_phone_number")[:1]
    previous = CSAPurchaseRequest.objects.filter(phone_e164=phone, open_slot=True).values_list(
        "user_id", flat=True
    )
    owner_ids = {user.pk, *previous} - {None}
    owners = {
        owner.pk: owner
        for owner in User.objects.select_for_update().filter(pk__in=owner_ids).order_by("pk")
    }
    return _purchase_identity_from_locked_user(owners.get(user.pk)), owners.keys()


def _purchase_identity_from_locked_user(locked_user) -> dict:
    if locked_user is None or not locked_user.can_access_core():
        raise AuthAccountInactive("The account cannot access Core")
    try:
        shipping_address = ShippingAddress.objects.select_for_update().get(user=locked_user)
    except ShippingAddress.DoesNotExist as error:
        raise AuthAccountIncomplete("Delivery address is missing") from error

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


def _require_available_purchase_slot(*, user, phone_e164, now, locked_owner_ids, coupon_id=None):
    requests = _matching_purchase_requests(user=user, phone_e164=phone_e164)
    # If the phone changed while waiting, leave an unseen owner's slot to
    # the worker. The conflict check below still covers every matching row.
    expire_due_csa_purchase_requests(
        requests.filter(Q(user_id__in=locked_owner_ids) | Q(user_id__isnull=True)),
        now=now,
        additional_coupon_ids=(coupon_id,),
    )
    if requests.filter(open_slot=True).exists():
        raise PurchaseRequestConflict("User already has an open CSA purchase request")


@transaction.atomic
def create_csa_purchase_request(
    *,
    package_id,
    price_option_id,
    payment_plan_id=None,
    coupon_code=None,
    zalo_whatsapp=None,
    terms_locale="vi",
    terms_version=None,
    terms_hash=None,
    terms_acceptance_ip=None,
    terms_acceptance_user_agent=None,
    user=None,
) -> CSAPurchaseRequest:
    identity, locked_owner_ids = _locked_authenticated_identity(user)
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

    plan = _payment_plan_snapshot(option=option, payment_plan_id=payment_plan_id)
    has_plan = plan["id"] is not None
    now = timezone.now()
    coupon = coupon_for_code(coupon_code) if coupon_code is not None else None
    _require_available_purchase_slot(
        user=user,
        phone_e164=normalized_phone,
        locked_owner_ids=locked_owner_ids,
        now=now,
        coupon_id=coupon.pk if coupon is not None else None,
    )
    coupon_snapshot = None
    if coupon is not None:
        coupon = CSACoupon.objects.select_for_update().get(pk=coupon.pk)
        check_coupon_customer(coupon=coupon, user=user)
        coupon_snapshot = coupon_quote_snapshot(
            coupon=coupon,
            package_id=package.pk,
            price_option_id=option.pk,
            plan={**plan, "contract_total": str(option.total_price_vnd)},
            # Waiting for the ordered coupon locks can cross an eligibility boundary.
            now=timezone.now(),
        )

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
        payment_plan_id=plan["id"],
        package_name_snapshot=package.name,
        price_option_name_snapshot=f"{option.duration_months} months",
        duration_months_snapshot=option.duration_months,
        amount_snapshot=int(Decimal(plan["total_amount"])),
        price_option_monthly_amount_snapshot=option.monthly_price_vnd,
        payment_plan_name_snapshot=plan["name"],
        payment_type_snapshot=plan["payment_type"] if has_plan else None,
        total_payment_amount_snapshot=plan["total_amount"] if has_plan else None,
        installment_count_snapshot=plan["installment_count"] if has_plan else None,
        payment_installments_snapshot=(
            (discounted_plan(plan, coupon_snapshot) if coupon_snapshot else plan["installments"])
            if has_plan
            else None
        ),
        coupon=coupon,
        coupon_snapshot=coupon_snapshot,
        customer_payable_total_snapshot=(
            coupon_snapshot["customer_payable_total"] if coupon_snapshot else None
        ),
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
    if coupon is not None:
        # An open request holds its voucher; expiry, rejection and cancellation release it.
        consume_coupon(coupon=coupon, user=user, purchase_request=item)
    return item


def _payment_plan_snapshot(*, option, payment_plan_id):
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


def _selected_payment_plan(*, package_id, price_option_id, payment_plan_id=None):
    try:
        package = MembershipPackage.objects.select_for_update().get(pk=package_id, is_active=True)
        option = MembershipPackagePriceOption.objects.select_for_update().get(
            pk=price_option_id, package=package, is_active=True
        )
    except (MembershipPackage.DoesNotExist, MembershipPackagePriceOption.DoesNotExist) as error:
        raise PurchasePackageUnavailable("Package or price option is unavailable") from error
    plan = _payment_plan_snapshot(option=option, payment_plan_id=payment_plan_id)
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
    package, option, plan = _selected_payment_plan(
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
        expire_locked_request(item)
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


@transaction.atomic
def cancel_csa_purchase_request(*, request_code, user) -> CSAPurchaseRequest:
    """Let the owner withdraw a request that has not reported a payment yet.

    Cancelling closes it as `expired` (reason `customer_cancelled`), frees the open slot
    and releases the voucher. A repeat call and a request that already expired return
    the stored request; a request past `pending` cannot be cancelled.
    """

    _require_authenticated_user(user)
    locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
    if locked_user is None or not locked_user.can_access_core():
        raise AuthAccountInactive("The account cannot access Core")
    item = (
        CSAPurchaseRequest.objects.select_for_update()
        .filter(request_code=request_code, user_id=locked_user.pk)
        .first()
    )
    if item is None:
        raise PurchaseConfirmationDenied("Purchase request is unavailable")
    if item.status == CSAPurchaseRequestStatus.EXPIRED:
        return item
    if item.status != CSAPurchaseRequestStatus.PENDING:
        raise PurchaseTransitionConflict("Purchase request is no longer pending")
    now = timezone.now()
    # The voucher is locked before anything that releases it, as expiry does.
    lock_coupons([item.coupon_id])
    if not expire_locked_request(item, now=now):
        cancel_locked_request(item, now=now, actor=locked_user)
    return item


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


def _lock_admin_request(request_id, actor, *, for_approval=False):
    # Account changes and request creation lock User before touching the request.
    # Serialize approvals for the same buyer and order both account locks by UUID.
    owner_id = (
        CSAPurchaseRequest.objects.filter(pk=request_id).values_list("user_id", flat=True).first()
    )
    actor_id = actor.pk if actor is not None else None
    locked_user = None
    for user_id in sorted({owner_id, actor_id} - {None}):
        if for_approval and user_id == owner_id:
            locked_user = User.objects.select_for_update().filter(pk=user_id).first()
            continue
        try:
            lock_user_for_shared_read(user_id)
        except User.DoesNotExist:
            raise PurchaseAdminNotFound("Purchase account does not exist") from None
    try:
        item = CSAPurchaseRequest.objects.select_for_update().get(pk=request_id)
    except CSAPurchaseRequest.DoesNotExist as error:
        raise PurchaseAdminNotFound("Purchase request does not exist") from error
    if item.user_id != owner_id:
        raise PurchaseAdminWorkflowConflict("Original purchaser ownership is unavailable")
    return item, locked_user


def reject_csa_purchase_request(*, request_id, reason, actor) -> CSAPurchaseRequest:
    with transaction.atomic():
        item, _ = _lock_admin_request(request_id, actor)
        expire_locked_request(item)
        if item.status != CSAPurchaseRequestStatus.EXPIRED:
            if item.status == CSAPurchaseRequestStatus.REJECTED:
                return item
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
    raise PurchaseRequestExpired("Purchase request has expired")


def mark_csa_purchase_request_refunded(*, request_id, actor, note="") -> CSAPurchaseRequest:
    with transaction.atomic():
        item, _ = _lock_admin_request(request_id, actor)
        expire_locked_request(item)
        if item.status != CSAPurchaseRequestStatus.EXPIRED:
            note = str(note or "").strip()
            if len(note) > 1000:
                raise CSAPurchaseError("Refund note is too long")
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
    raise PurchaseRequestExpired("Purchase request has expired")


def approve_csa_purchase_request(
    *, request_id, start_date: date, actor
) -> tuple[CSAPurchaseRequest, Membership | None]:
    storage = get_contract_pdf_storage()
    documents = None
    try:
        with transaction.atomic():
            item, locked_user = _lock_admin_request(request_id, actor, for_approval=True)
            owner_id = item.user_id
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
            expire_locked_request(item)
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
