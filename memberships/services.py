import calendar
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.db.models.functions import Round
from django.utils import timezone

from commerce.models import ShippingAddress
from commerce.shipping import active_shipping_area, shipping_recipient_details
from identity.locks import lock_user_for_shared_read
from identity.models import AuditLog, User
from memberships.contract_pdfs import (
    delete_contract_documents,
    generate_revoked_contract_documents,
    get_contract_pdf_storage,
)
from memberships.contract_versions import issue_contract_version
from memberships.contracts import (
    build_manual_contract_snapshot,
    create_manual_contract,
)
from memberships.models import (
    CSAContract,
    CSAContractStatus,
    CSAContractVersionReason,
    CSAPurchasePayment,
    CSAPurchaseRequest,
    Membership,
    MembershipCycle,
    MembershipCycleQuota,
    MembershipPackage,
    MembershipPackageItem,
    MembershipPackagePriceOption,
    MembershipPackageTranslation,
    MembershipPaymentSettings,
    MembershipProductSnapshot,
    MembershipStatus,
    MembershipUsageAllocation,
    MembershipUsageLine,
    MembershipUsageOrder,
    MembershipUsageReversal,
    Product,
    ProductTranslation,
    QuotaPolicy,
    UsageOrderStatus,
)
from memberships.payments import confirm_locked_csa_payment, paid_cycle_count, payment_due_at
from memberships.pricing import calculate_total_price_vnd
from memberships.quota_points import POINT_INPUT_ERROR, is_allowed_point_input


class MembershipError(ValueError):
    code = "invalid_membership_operation"


class PackageUnavailable(MembershipError):
    code = "package_unavailable"


class PriceOptionUnavailable(MembershipError):
    code = "price_option_unavailable"


class DuplicateFarmbriteOrderReference(MembershipError):
    code = "duplicate_farmbrite_order_reference"


class FarmbriteOrderReferenceRequired(MembershipError):
    code = "farmbrite_order_reference_required"


class StartDateInPast(MembershipError):
    code = "start_date_in_past"


class PriceOptionConflict(MembershipError):
    code = "price_option_conflict"


class PriceOptionTotalInvalid(MembershipError):
    code = "price_option_total_invalid"


class QuotaError(MembershipError):
    code = "invalid_quota_usage"


class ProductNotInMembership(QuotaError):
    code = "product_not_in_membership"


class InsufficientQuota(QuotaError):
    code = "insufficient_quota"


class UsageIdempotencyConflict(QuotaError):
    code = "usage_idempotency_conflict"


class UsageUndoConflict(QuotaError):
    code = "usage_undo_conflict"


class MembershipNotRevocable(MembershipError):
    code = "membership_not_revocable"


class MembershipPaymentSettingsUnavailable(MembershipError):
    code = "membership_payment_settings_unavailable"


class UsageIntegrityConflict(QuotaError):
    code = "usage_integrity_conflict"


class MembershipUserRequired(MembershipError):
    code = "membership_user_required"


class MembershipUserUnavailable(MembershipError):
    code = "membership_user_unavailable"


class MembershipShippingAddressUnavailable(MembershipError):
    code = "membership_shipping_address_unavailable"


class MembershipOverlap(MembershipError):
    code = "membership_overlap"


def lock_membership_assignment_user(*, user_id, actor=None):
    """Replace the old owner mutex; lock actor FK readers in UUID order too."""
    if not user_id:
        raise MembershipUserRequired("A User owner is required")
    user = None
    try:
        for account_id in sorted({str(user_id), *([str(actor.pk)] if actor else [])}):
            if account_id == str(user_id):
                user = User.objects.select_for_update().get(pk=user_id)
            else:
                lock_user_for_shared_read(account_id)
    except (User.DoesNotExist, ValidationError, ValueError) as error:
        raise MembershipUserUnavailable("Membership owner is unavailable") from error
    if not user.can_access_core():
        raise MembershipUserUnavailable("Membership owner is unavailable")
    return user


def _locked_supported_shipping_address(user):
    """Use canonical contact/address without importing any legacy profile."""
    try:
        address = ShippingAddress.objects.select_for_update().get(user=user)
    except ShippingAddress.DoesNotExist as error:
        raise MembershipShippingAddressUnavailable(
            "A supported shipping address is required"
        ) from error
    from commerce.serializers import ShippingLocationSerializer

    contact = shipping_recipient_details(address, user=user)
    location = ShippingLocationSerializer(
        data={
            "province_code": address.province_code,
            "ward_code": address.ward_code,
            "address": address.address,
        }
    )
    if not location.is_valid() or not contact["recipient_name"] or not contact["phone_number"]:
        raise MembershipShippingAddressUnavailable("A supported shipping address is required")
    values = location.validated_data
    if (
        active_shipping_area(province_code=values["province_code"], ward_code=values["ward_code"])
        is None
    ):
        raise MembershipShippingAddressUnavailable("A supported shipping address is required")
    return address, values


def _lock_membership_actor(*, membership_id, actor):
    """Take actor/owner shared locks before the Membership row, never after it."""
    owner_id = Membership.objects.values_list("user_id", flat=True).get(pk=membership_id)
    for account_id in sorted({str(owner_id), *([str(actor.pk)] if actor else [])}):
        lock_user_for_shared_read(account_id)


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def normalize_farmbrite_order_reference(value: str) -> tuple[str, str]:
    reference = value.strip()
    if not reference:
        raise FarmbriteOrderReferenceRequired("Farmbrite order reference is required")
    if len(reference) > 120:
        raise FarmbriteOrderReferenceRequired("Farmbrite order reference is too long")
    return reference, reference.casefold()


@transaction.atomic
def sync_package_price_options(*, package: MembershipPackage, options: list[dict]) -> None:
    """Replace a package's option set while retaining any option used by history."""
    package = MembershipPackage.objects.select_for_update().get(pk=package.pk)
    normalized_options = [dict(item) for item in options]
    existing = {
        str(option.pk): option
        for option in MembershipPackagePriceOption.objects.select_for_update()
        .filter(package=package)
        .order_by("id")
    }
    supplied_ids = {str(item["id"]) for item in normalized_options if item.get("id")}
    if unknown := supplied_ids - set(existing):
        raise PriceOptionConflict(f"Price options do not belong to package: {sorted(unknown)}")
    if not any(item["is_active"] for item in normalized_options):
        raise PriceOptionConflict("A package requires at least one active price option")
    active_durations = [item["duration_months"] for item in normalized_options if item["is_active"]]
    if len(active_durations) != len(set(active_durations)):
        raise PriceOptionConflict(
            "A package cannot have two active price options with the same duration"
        )

    for item in normalized_options:
        try:
            calculate_total_price_vnd(
                duration_months=item["duration_months"],
                monthly_price_vnd=item["monthly_price_vnd"],
            )
        except ValueError as error:
            raise PriceOptionTotalInvalid(str(error)) from error
        if not item.get("id"):
            continue
        option = existing[str(item["id"])]
        if option.memberships.exists():
            if (
                option.duration_months != item["duration_months"]
                or option.monthly_price_vnd != item["monthly_price_vnd"]
            ):
                raise PriceOptionConflict(
                    "A used price option's duration and monthly price are immutable"
                )
            if not option.is_active and item["is_active"]:
                raise PriceOptionConflict("A historical used price option cannot be reactivated")

    for option_id, option in existing.items():
        if option_id in supplied_ids:
            continue
        if option.memberships.exists():
            option.is_active = False
            option.active_duration_key = None
            option.save(update_fields=["is_active", "active_duration_key", "updated_at"])
        else:
            option.delete()

    desired_by_id = {str(item["id"]): item for item in normalized_options if item.get("id")}
    for option_id, desired in desired_by_id.items():
        option = existing[option_id]
        desired_key = desired["duration_months"] if desired["is_active"] else None
        if option.active_duration_key is not None and (option.active_duration_key != desired_key):
            option.is_active = False
            option.active_duration_key = None
            option.save(update_fields=["is_active", "active_duration_key", "updated_at"])

    for item in normalized_options:
        option_id = str(item.pop("id")) if item.get("id") else None
        item["active_duration_key"] = item["duration_months"] if item["is_active"] else None
        if option_id:
            option = existing[option_id]
            for field, value in item.items():
                setattr(option, field, value)
            option.save()
        else:
            MembershipPackagePriceOption.objects.create(package=package, **item)

    if not package.price_options.filter(is_active=True).exists():
        raise PriceOptionConflict("The last active price option cannot be deactivated or removed")


@transaction.atomic
def assign_membership(
    *,
    user_id=None,
    package_id,
    price_option_id,
    start_date: date | None = None,
    farmbrite_order_reference: str,
    actor,
    purchase_request: CSAPurchaseRequest | None = None,
):
    reference, reference_key = normalize_farmbrite_order_reference(farmbrite_order_reference)
    user = lock_membership_assignment_user(user_id=user_id, actor=actor)
    if purchase_request is None:
        _locked_supported_shipping_address(user)
    elif purchase_request.user_id != user.pk:
        raise MembershipUserUnavailable("Purchase owner does not match Membership owner")
    today = timezone.localdate()
    Membership.objects.filter(user=user, current_slot=True, end_date__lte=today).update(
        status=MembershipStatus.ENDED, current_slot=None
    )
    existing_memberships = list(
        Membership.objects.select_for_update()
        .filter(user=user)
        .exclude(status=MembershipStatus.REVOKED)
        .order_by("-start_date", "id")
    )
    if start_date is None:
        future_boundaries = [
            membership.end_date
            for membership in existing_memberships
            if membership.end_date > today
        ]
        start_date = max([today, *future_boundaries])
    if start_date < today:
        raise StartDateInPast("Membership start date cannot be in the past")

    if purchase_request is None:
        try:
            package = MembershipPackage.objects.select_for_update().get(
                pk=package_id, is_active=True
            )
        except MembershipPackage.DoesNotExist as error:
            raise PackageUnavailable("Package does not exist or is inactive") from error
        try:
            price_option = MembershipPackagePriceOption.objects.select_for_update().get(
                pk=price_option_id, package=package, is_active=True
            )
        except MembershipPackagePriceOption.DoesNotExist as error:
            raise PriceOptionUnavailable(
                "Price option must be active and belong to the selected package"
            ) from error
    else:
        try:
            package = MembershipPackage.objects.select_for_update().get(pk=package_id)
        except MembershipPackage.DoesNotExist as error:
            raise PackageUnavailable("Purchase request package does not exist") from error
        try:
            price_option = MembershipPackagePriceOption.objects.select_for_update().get(
                pk=price_option_id, package=package
            )
        except MembershipPackagePriceOption.DoesNotExist as error:
            raise PriceOptionUnavailable(
                "Purchase request price option must belong to the selected package"
            ) from error

    if purchase_request is None:
        duration_months = price_option.duration_months
        monthly_price_vnd = price_option.monthly_price_vnd
        try:
            total_price_vnd = calculate_total_price_vnd(
                duration_months=duration_months,
                monthly_price_vnd=monthly_price_vnd,
            )
        except ValueError as error:
            raise PriceOptionTotalInvalid(str(error)) from error
        package_name_snapshot = package.name
    else:
        if (
            purchase_request.package_id != package.pk
            or purchase_request.price_option_id != price_option.pk
            or purchase_request.currency_snapshot != "VND"
            or purchase_request.duration_months_snapshot <= 0
            or purchase_request.amount_snapshot <= 0
            or not purchase_request.package_name_snapshot.strip()
            or (
                purchase_request.payment_plan_id is None
                and purchase_request.amount_snapshot % purchase_request.duration_months_snapshot
            )
        ):
            raise PriceOptionTotalInvalid("Purchase request pricing snapshot is invalid")
        duration_months = purchase_request.duration_months_snapshot
        total_price_vnd = purchase_request.amount_snapshot
        monthly_price_vnd = (
            purchase_request.price_option_monthly_amount_snapshot
            or max(1, total_price_vnd // duration_months)
            if purchase_request.payment_plan_id
            else total_price_vnd // duration_months
        )
        package_name_snapshot = purchase_request.package_name_snapshot

    end_date = add_months(start_date, duration_months)
    if any(
        membership.start_date < end_date and membership.end_date > start_date
        for membership in existing_memberships
    ):
        raise MembershipOverlap("Membership dates overlap an existing membership")

    items = list(
        MembershipPackageItem.objects.select_for_update().filter(package=package).order_by("id")
    )
    if not items:
        raise PackageUnavailable("Package has no quota items")
    product_ids = [item.product_id for item in items]
    products = {
        product.pk: product
        for product in Product.objects.select_for_update().filter(pk__in=product_ids).order_by("id")
    }
    if len(products) != len(product_ids) or any(
        not products[item.product_id].is_active for item in items
    ):
        raise PackageUnavailable("Package contains an unavailable product")
    package_translations = {
        item.locale: item
        for item in MembershipPackageTranslation.objects.select_for_update()
        .filter(package=package)
        .order_by("locale", "id")
    }
    package_vi = package_translations.get("vi")
    package_en = package_translations.get("en")
    product_translations = {
        (item.product_id, item.locale): item
        for item in ProductTranslation.objects.select_for_update()
        .filter(product_id__in=product_ids)
        .order_by("product_id", "locale", "id")
    }

    try:
        with transaction.atomic():
            membership = Membership.objects.create(
                user=user,
                package=package,
                price_option=price_option,
                package_name_snapshot=package_name_snapshot,
                package_description_snapshot=package.description,
                package_name_vi_snapshot=(
                    package_name_snapshot
                    if purchase_request
                    else package_vi.name
                    if package_vi
                    else package.name
                ),
                package_name_en_snapshot=(package_en.name if package_en else ""),
                package_description_vi_snapshot=(
                    package_vi.description if package_vi else package.description
                ),
                package_description_en_snapshot=(package_en.description if package_en else ""),
                monthly_price_vnd_snapshot=monthly_price_vnd,
                total_price_vnd_snapshot=total_price_vnd,
                pricing_basis=(
                    "payment_plan"
                    if purchase_request and purchase_request.payment_plan_id
                    else "monthly"
                ),
                duration_months_snapshot=duration_months,
                quota_policy_snapshot=QuotaPolicy.ROLLOVER,
                farmbrite_order_reference=reference,
                farmbrite_order_reference_key=reference_key,
                start_date=start_date,
                end_date=end_date,
                status=(
                    MembershipStatus.SCHEDULED if start_date > today else MembershipStatus.ACTIVE
                ),
                current_slot=True,
                activated_by=actor,
            )
    except IntegrityError as error:
        if Membership.objects.filter(farmbrite_order_reference_key=reference_key).exists():
            raise DuplicateFarmbriteOrderReference(
                "Farmbrite order reference has already been assigned"
            ) from error
        raise

    MembershipProductSnapshot.objects.bulk_create(
        [
            MembershipProductSnapshot(
                membership=membership,
                product=products[item.product_id],
                product_name=products[item.product_id].name,
                product_name_vi_snapshot=(
                    product_translations[(item.product_id, "vi")].name
                    if (item.product_id, "vi") in product_translations
                    else products[item.product_id].name
                ),
                product_name_en_snapshot=(
                    product_translations[(item.product_id, "en")].name
                    if (item.product_id, "en") in product_translations
                    else ""
                ),
                unit_size=products[item.product_id].unit_size,
                unit_label_vi=products[item.product_id].unit_label_vi,
                unit_label_en=products[item.product_id].unit_label_en,
                quota_units_per_cycle=item.quota_units,
            )
            for item in items
        ]
    )
    if start_date <= today and not (purchase_request and purchase_request.payment_plan_id):
        ensure_due_cycles(membership, as_of=today)
    return membership


def _locked_manual_payment_settings() -> MembershipPaymentSettings:
    try:
        payment_settings = MembershipPaymentSettings.objects.select_for_update().get(pk="default")
    except MembershipPaymentSettings.DoesNotExist as error:
        raise MembershipPaymentSettingsUnavailable("CSA payment settings are missing") from error
    try:
        payment_settings.full_clean(validate_unique=False, validate_constraints=False)
    except ValidationError as error:
        raise MembershipPaymentSettingsUnavailable("CSA payment settings are invalid") from error
    return payment_settings


def assign_membership_with_contract(
    *,
    package_id,
    price_option_id,
    start_date: date | None = None,
    farmbrite_order_reference: str,
    actor,
    user_id=None,
):
    """Admin assignment boundary: Membership, Contract, and PDFs succeed together."""
    storage = get_contract_pdf_storage()
    documents = None
    try:
        with transaction.atomic():
            user = lock_membership_assignment_user(user_id=user_id, actor=actor)
            shipping_address, _ = _locked_supported_shipping_address(user)
            membership = assign_membership(
                user_id=user.pk,
                package_id=package_id,
                price_option_id=price_option_id,
                start_date=start_date,
                farmbrite_order_reference=farmbrite_order_reference,
                actor=actor,
            )
            manual_payment = CSAPurchasePayment.objects.create(
                membership=membership,
                installment_sequence=1,
                amount_due=membership.total_price_vnd_snapshot,
                cycle_count=membership.duration_months_snapshot,
                due_at=payment_due_at(membership.start_date, 0),
            )
            confirm_locked_csa_payment(
                payment=manual_payment,
                amount_paid=manual_payment.amount_due,
                actor=actor,
            )
            payment_settings = _locked_manual_payment_settings()
            snapshot = build_manual_contract_snapshot(
                user=user,
                shipping_address=shipping_address,
                membership=membership,
                payment_settings=payment_settings,
            )
            contract = create_manual_contract(membership_id=membership.pk, snapshot=snapshot)
            AuditLog.objects.create(
                user=actor,
                action="membership.assigned",
                context={
                    "user_id": str(user.pk),
                    "membership_id": str(membership.pk),
                    "contract_id": str(contract.pk),
                    "contract_reference_code": contract.reference_code,
                },
            )
            _version, documents = issue_contract_version(
                contract_id=contract.pk,
                reason=CSAContractVersionReason.ISSUED,
                actor=actor,
                storage=storage,
            )
        return membership
    except Exception:
        if documents is not None:
            delete_contract_documents(documents, storage=storage)
        raise


def _quota_cycle(membership: Membership, sequence: int) -> MembershipCycle:
    start = add_months(membership.start_date, sequence - 1)
    end = min(add_months(membership.start_date, sequence), membership.end_date)
    return MembershipCycle(
        membership=membership, sequence=sequence, start_date=start, end_date=end
    )


def _create_cycle(membership: Membership, sequence: int) -> MembershipCycle | None:
    dates = _quota_cycle(membership, sequence)
    cycle, created = MembershipCycle.objects.get_or_create(
        membership=membership,
        sequence=sequence,
        defaults={"start_date": dates.start_date, "end_date": dates.end_date},
    )
    if not created:
        return None
    MembershipCycleQuota.objects.bulk_create(
        [
            MembershipCycleQuota(
                cycle=cycle,
                product_snapshot=snapshot,
                granted_units=snapshot.quota_units_per_cycle,
                remaining_units=snapshot.quota_units_per_cycle,
            )
            for snapshot in membership.product_snapshots.all()
        ]
    )
    return cycle


@transaction.atomic
def sync_membership_status(membership: Membership, *, as_of: date | None = None) -> Membership:
    as_of = as_of or timezone.localdate()
    membership = Membership.objects.select_for_update().get(pk=membership.pk)
    if membership.status in {MembershipStatus.REVOKED, MembershipStatus.ENDED}:
        return membership
    if membership.end_date <= as_of:
        expected_status = (
            MembershipStatus.FROZEN
            if membership.extension_end_date and membership.extension_end_date >= as_of
            else MembershipStatus.ENDED
        )
        expected_slot = None
    elif membership.start_date <= as_of:
        expected_status = MembershipStatus.ACTIVE
        expected_slot = True
    else:
        expected_status = MembershipStatus.SCHEDULED
        expected_slot = True
    if membership.status != expected_status or membership.current_slot != expected_slot:
        membership.status = expected_status
        membership.current_slot = expected_slot
        membership.save(update_fields=["status", "current_slot", "updated_at"])
    return membership


@transaction.atomic
def refresh_membership_statuses(*, as_of: date | None = None, user=None) -> None:
    as_of = as_of or timezone.localdate()
    rows = Membership.objects.exclude(status=MembershipStatus.REVOKED)
    if user is not None:
        # Keep the transition predicates in a single UPDATE on MySQL. A joined
        # owner filter can cause Django to preselect IDs and then update by IDs
        # alone, overwriting a concurrent terminal revoke.
        rows = rows.filter(user_id=user.pk)
    updated_at = timezone.now()
    # A renewal can need the preceding grants. Transition its row before the
    # older terms, in the same order as quota writers.
    rows.filter(
        current_slot=True,
        status=MembershipStatus.SCHEDULED,
        start_date__lte=as_of,
        end_date__gt=as_of,
    ).update(status=MembershipStatus.ACTIVE, updated_at=updated_at)
    rows.filter(end_date__lte=as_of, extension_end_date__gte=as_of).exclude(
        status=MembershipStatus.FROZEN,
        current_slot__isnull=True,
    ).update(status=MembershipStatus.FROZEN, current_slot=None, updated_at=updated_at)
    rows.filter(end_date__lte=as_of).filter(
        Q(extension_end_date__lt=as_of) | Q(extension_end_date__isnull=True)
    ).exclude(status=MembershipStatus.ENDED, current_slot__isnull=True).update(
        status=MembershipStatus.ENDED, current_slot=None, updated_at=updated_at
    )


def due_cycle_count(membership, *, as_of):
    """Read-only paid/calendar limit shared by cycle creation and Store preview."""
    due = 0
    for sequence in range(1, membership.duration_months_snapshot + 1):
        if add_months(membership.start_date, sequence - 1) <= as_of:
            due = sequence
        else:
            break
    due = min(due, membership.duration_months_snapshot)
    plan_request_id = (
        CSAPurchaseRequest.objects.filter(membership=membership, payment_plan__isnull=False)
        .values_list("pk", flat=True)
        .first()
    )
    if plan_request_id is not None:
        paid = paid_cycle_count(request_id=plan_request_id)
        if paid > membership.duration_months_snapshot:
            raise QuotaError("Confirmed payment cycles exceed Membership duration")
        due = min(due, paid)
    return due


def _missing_quota_sequences(membership, *, as_of):
    due = due_cycle_count(membership, as_of=as_of)
    existing = set(membership.cycles.values_list("sequence", flat=True))
    return [sequence for sequence in range(1, due + 1) if sequence not in existing]


def _approved_before_start(membership):
    if timezone.localdate(membership.activated_at) >= membership.start_date:
        return False
    request = getattr(membership, "purchase_request", None)
    return request is None or (
        request.approved_at is not None
        and timezone.localdate(request.approved_at) < membership.start_date
    )


def _quota_sources(membership, *, product_ids=None):
    """Use the original grants through uninterrupted renewals within each quota group."""
    yield membership, product_ids
    if not _approved_before_start(membership):
        return
    predecessors = {
        item.end_date: item
        for item in Membership.objects.select_related("purchase_request").filter(
            user_id=membership.user_id, end_date__lte=membership.start_date
        ).exclude(status=MembershipStatus.REVOKED)
    }
    groups = set(membership.product_snapshots.values_list("product_id", flat=True))
    if product_ids is not None:
        groups.intersection_update(product_ids)
    while groups and (previous := predecessors.get(membership.start_date)) is not None:
        previous_groups = previous.product_snapshots.values_list("product_id", flat=True)
        groups = groups.intersection(previous_groups)
        if groups:
            yield previous, groups
        membership = previous
        if not _approved_before_start(membership):
            break


def quota_term_ended(membership, *, as_of):
    if membership.end_date > as_of:
        return False
    renewals = (
        Membership.objects.filter(user_id=membership.user_id, start_date=membership.end_date)
        .exclude(status=MembershipStatus.REVOKED)
        .select_related("purchase_request")
        .only("start_date", "activated_at", "purchase_request__approved_at")
    )
    return not any(_approved_before_start(renewal) for renewal in renewals)


@transaction.atomic
def ensure_due_cycles(
    membership: Membership, *, as_of: date | None = None
) -> list[MembershipCycle]:
    as_of = as_of or timezone.localdate()
    membership = sync_membership_status(membership, as_of=as_of)
    if membership.status == MembershipStatus.REVOKED:
        return []
    created = []
    if membership.start_date <= as_of:
        for source, _groups in _quota_sources(membership):
            for sequence in _missing_quota_sequences(source, as_of=as_of):
                cycle = _create_cycle(source, sequence)
                if cycle is not None and source.pk == membership.pk:
                    created.append(cycle)
    if quota_term_ended(membership, as_of=as_of):
        from commerce.models import StoreQuotaReservation
        from memberships.csa_rounds import preserve_expiring_quota, reserved_quota

        if preserve_expiring_quota(membership):
            return created

        expiring = list(
            MembershipCycleQuota.objects.select_for_update(of=("self",))
            .filter(
                cycle__membership=membership,
                remaining_units__gt=0,
            )
            .order_by("pk")
        )
        held_by_quota = {
            row["cycle_quota_id"]: row["total"]
            for row in StoreQuotaReservation.objects.filter(
                cycle_quota_id__in=[quota.pk for quota in expiring],
                released_at__isnull=True,
                consumed_at__isnull=True,
                line__order__status__in=["payment_pending", "pending_review", "payment_review"],
                line__order__expires_at__gt=timezone.now(),
            )
            .values("cycle_quota_id")
            .annotate(total=Round(Sum("units"), precision=2))
        }
        csa_held = reserved_quota([quota.pk for quota in expiring])
        for quota in expiring:
            held = min(
                quota.remaining_units, held_by_quota.get(quota.pk, 0) + csa_held.get(quota.pk, 0)
            )
            newly_expired = quota.remaining_units - held
            if newly_expired:
                quota.expired_units += newly_expired
                quota.remaining_units = held
                quota.save(update_fields=["expired_units", "remaining_units"])
    return created


def quota_availability_rows(
    membership: Membership,
    *,
    product_ids=None,
    current_order_id=None,
    exclude_csa_selection=None,
    lock=False,
    as_of: date | None = None,
    project_missing=False,
):
    """Return quota rows with effective Store holds and spendable balances."""
    as_of = as_of or timezone.localdate()
    if membership.status == MembershipStatus.REVOKED or as_of < membership.start_date:
        return []
    from memberships.csa_rounds import preserve_expiring_quota, reserved_quota

    if membership.end_date <= as_of and not preserve_expiring_quota(membership):
        return []
    sources = list(_quota_sources(membership, product_ids=product_ids))
    matching = Q()
    for source, groups in sources:
        criteria = Q(cycle__membership=source)
        if groups is not None:
            criteria &= Q(product_snapshot__product_id__in=groups)
        matching |= criteria

    rows = MembershipCycleQuota.objects
    if lock:
        rows = rows.select_for_update(of=("self",))
    rows = list(
        rows.filter(matching, cycle__start_date__lte=as_of)
        .select_related("cycle", "product_snapshot")
        .order_by("pk")
    )

    from commerce.models import StoreQuotaReservation

    reservations = StoreQuotaReservation.objects.filter(
        cycle_quota_id__in=[row.pk for row in rows],
        released_at__isnull=True,
        consumed_at__isnull=True,
        line__order__status__in=["payment_pending", "pending_review", "payment_review"],
        line__order__expires_at__gt=timezone.now(),
    )
    reserved = {
        row["cycle_quota_id"]: row["total"]
        for row in reservations.values("cycle_quota_id").annotate(
            total=Round(Sum("units"), precision=2)
        )
    }
    csa_reserved = reserved_quota([row.pk for row in rows], exclude_selection=exclude_csa_selection)
    for pk, amount in csa_reserved.items():
        reserved[pk] = reserved.get(pk, 0) + amount
    current_reserved = {}
    if current_order_id is not None:
        current_reserved = {
            row["cycle_quota_id"]: row["total"]
            for row in reservations.filter(line__order_id=current_order_id)
            .values("cycle_quota_id")
            .annotate(total=Round(Sum("units"), precision=2))
        }
    result = [
        (
            row,
            reserved.get(row.pk, 0),
            max(0, row.remaining_units - reserved.get(row.pk, 0)),
            current_reserved.get(row.pk, 0),
            max(
                0,
                row.remaining_units - reserved.get(row.pk, 0) + current_reserved.get(row.pk, 0),
            ),
        )
        for row in rows
    ]
    if project_missing:
        for source, groups in sources:
            missing = _missing_quota_sequences(source, as_of=as_of)
            if not missing:
                continue
            snapshots = source.product_snapshots.all()
            if groups is not None:
                snapshots = snapshots.filter(product_id__in=groups)
            for sequence in missing:
                cycle = _quota_cycle(source, sequence)
                for snapshot in snapshots:
                    units = snapshot.quota_units_per_cycle
                    quota = MembershipCycleQuota(
                        cycle=cycle,
                        product_snapshot=snapshot,
                        granted_units=units,
                        remaining_units=units,
                    )
                    result.append((quota, 0, units, 0, units))
    return sorted(result, key=lambda entry: (entry[0].cycle.start_date, entry[0].pk or 0))


def _normalized_usage_lines(lines: list[dict]) -> list[tuple[str, Decimal]]:
    normalized = []
    for item in lines:
        try:
            units = Decimal(str(item["units"]))
        except (InvalidOperation, TypeError, ValueError) as error:
            raise QuotaError(POINT_INPUT_ERROR) from error
        if (
            not units.is_finite()
            or units <= 0
            or units > Decimal("999999999999.99")
            or not is_allowed_point_input(units)
        ):
            raise QuotaError(POINT_INPUT_ERROR)
        normalized.append((str(item["product_id"]), units))
    normalized.sort()
    if not normalized:
        raise QuotaError("Usage lines and positive units are required")
    if len({product_id for product_id, _units in normalized}) != len(normalized):
        raise QuotaError("Each product may appear only once")
    return normalized


def validate_usage_integrity(order: MembershipUsageOrder) -> None:
    lines = list(
        order.lines.select_related("product_snapshot").prefetch_related(
            "allocations__cycle_quota__cycle"
        )
    )
    if not lines:
        raise UsageIntegrityConflict("Usage order has no lines")
    for line in lines:
        if line.product_snapshot.membership_id != order.membership_id:
            raise UsageIntegrityConflict("Usage line product does not belong to membership")
        allocations = list(line.allocations.all())
        if not allocations or sum(item.units for item in allocations) != line.units:
            raise UsageIntegrityConflict("Usage line allocations do not match deducted units")
        for allocation in allocations:
            quota = allocation.cycle_quota
            if (
                quota.cycle.membership_id != order.membership_id
                or quota.product_snapshot_id != line.product_snapshot_id
            ):
                raise UsageIntegrityConflict("Usage allocation does not match its line")


@transaction.atomic
def create_usage_order(*, membership_id, actor, idempotency_key, lines: list[dict], note=""):
    _lock_membership_actor(membership_id=membership_id, actor=actor)
    membership = Membership.objects.select_for_update().get(pk=membership_id)
    requested = _normalized_usage_lines(lines)
    existing = (
        MembershipUsageOrder.objects.filter(membership=membership, idempotency_key=idempotency_key)
        .prefetch_related("lines__product_snapshot")
        .first()
    )
    if existing:
        if existing.store_order_id is not None:
            raise UsageIdempotencyConflict("Idempotency key belongs to a Store usage order")
        if existing.csa_selection_id is not None:
            raise UsageIdempotencyConflict("Idempotency key belongs to a CSA selection usage order")
        validate_usage_integrity(existing)
        existing_lines = sorted(
            (str(line.product_snapshot.product_id), line.units) for line in existing.lines.all()
        )
        if existing_lines != requested or existing.note != note.strip():
            raise UsageIdempotencyConflict(
                "Idempotency key was used with a different usage payload"
            )
        return existing, False
    today = timezone.localdate()
    membership = sync_membership_status(membership, as_of=today)
    if membership.status != MembershipStatus.ACTIVE or not (
        membership.start_date <= today < membership.end_date
    ):
        raise QuotaError("Membership is not active today")
    ensure_due_cycles(membership, as_of=today)
    membership.refresh_from_db()
    if membership.status != MembershipStatus.ACTIVE or not (
        membership.start_date <= today < membership.end_date
    ):
        raise QuotaError("Membership is not active today")
    snapshots = {
        str(item.product_id): item
        for item in MembershipProductSnapshot.objects.filter(membership=membership)
    }
    for product_id, _units in requested:
        if product_id not in snapshots:
            raise ProductNotInMembership("Product is not included in this membership")
    quotas = list(
        MembershipCycleQuota.objects.select_for_update()
        .filter(
            cycle__membership=membership,
            product_snapshot__product_id__in=[product_id for product_id, _units in requested],
            remaining_units__gt=0,
        )
        .select_related("cycle", "product_snapshot")
        .order_by("cycle__sequence", "id")
    )
    if membership.quota_policy_snapshot == QuotaPolicy.EXPIRE:
        quotas = [
            quota for quota in quotas if quota.cycle.start_date <= today < quota.cycle.end_date
        ]
    by_product = {}
    from commerce.models import StoreQuotaReservation

    reserved_by_quota = {
        row["cycle_quota_id"]: row["total"]
        for row in StoreQuotaReservation.objects.filter(
            cycle_quota_id__in=[quota.pk for quota in quotas],
            released_at__isnull=True,
            consumed_at__isnull=True,
            line__order__status__in=["payment_pending", "pending_review", "payment_review"],
            line__order__expires_at__gt=timezone.now(),
        )
        .values("cycle_quota_id")
        .annotate(total=Round(Sum("units"), precision=2))
    }
    from memberships.csa_rounds import reserved_quota

    for pk, amount in reserved_quota([quota.pk for quota in quotas]).items():
        reserved_by_quota[pk] = reserved_by_quota.get(pk, 0) + amount
    available_by_quota = {
        quota.pk: max(0, quota.remaining_units - reserved_by_quota.get(quota.pk, 0))
        for quota in quotas
    }
    for quota in quotas:
        by_product.setdefault(str(quota.product_snapshot.product_id), []).append(quota)
    if any(
        sum(available_by_quota[q.pk] for q in by_product.get(pid, [])) < units
        for pid, units in requested
    ):
        raise InsufficientQuota("Requested units exceed available quota")
    order = MembershipUsageOrder.objects.create(
        membership=membership,
        idempotency_key=idempotency_key,
        note=note.strip(),
        created_by=actor,
    )
    for product_id, units in requested:
        line = MembershipUsageLine.objects.create(
            order=order, product_snapshot=snapshots[product_id], units=units
        )
        needed = units
        for quota in by_product[product_id]:
            allocated = min(needed, available_by_quota[quota.pk])
            if not allocated:
                continue
            quota.remaining_units -= allocated
            available_by_quota[quota.pk] -= allocated
            quota.save(update_fields=["remaining_units"])
            MembershipUsageAllocation.objects.create(line=line, cycle_quota=quota, units=allocated)
            needed -= allocated
            if not needed:
                break
    return order, True


@transaction.atomic
def undo_usage_order(*, order_id, actor, reason: str):
    if not reason.strip():
        raise UsageUndoConflict("An undo reason is required")
    membership_id = (
        MembershipUsageOrder.objects.only("membership_id").get(pk=order_id).membership_id
    )
    _lock_membership_actor(membership_id=membership_id, actor=actor)
    membership = Membership.objects.select_for_update().get(pk=membership_id)
    if membership.status == MembershipStatus.REVOKED:
        raise UsageUndoConflict("Usage cannot be undone for a revoked membership")
    order = MembershipUsageOrder.objects.select_for_update().get(pk=order_id)
    if order.store_order_id is not None or order.csa_selection_id is not None:
        raise UsageUndoConflict("Store usage can only be reversed by cancelling its Store order")
    if (
        order.status != UsageOrderStatus.APPLIED
        or MembershipUsageReversal.objects.filter(order=order).exists()
    ):
        raise UsageUndoConflict("Usage order was already undone")
    validate_usage_integrity(order)
    allocations = list(
        MembershipUsageAllocation.objects.filter(line__order=order)
        .select_related("cycle_quota__cycle__membership")
        .order_by("id")
    )
    quota_ids = [item.cycle_quota_id for item in allocations]
    locked_quotas = {
        item.pk: item
        for item in MembershipCycleQuota.objects.select_for_update().filter(pk__in=quota_ids)
    }
    today = timezone.localdate()
    for allocation in allocations:
        quota = locked_quotas[allocation.cycle_quota_id]
        membership = quota.cycle.membership
        if membership.quota_policy_snapshot == QuotaPolicy.EXPIRE and quota.cycle.end_date <= today:
            quota.expired_units += allocation.units
            quota.save(update_fields=["expired_units"])
        else:
            quota.remaining_units += allocation.units
            quota.save(update_fields=["remaining_units"])
    MembershipUsageReversal.objects.create(order=order, actor=actor, reason=reason.strip())
    order.status = UsageOrderStatus.REVERSED
    order.reversed_at = timezone.now()
    order.save(update_fields=["status", "reversed_at"])
    return order


def revoke_membership(*, membership_id, reason: str, actor) -> Membership:
    """Revoke an active or scheduled membership. Sets status=REVOKED and clears current_slot."""
    if not reason.strip():
        raise MembershipNotRevocable("A revoke reason is required")
    storage = get_contract_pdf_storage()
    documents = None
    rejected_status = None
    try:
        with transaction.atomic():
            _lock_membership_actor(membership_id=membership_id, actor=actor)
            membership = Membership.objects.select_for_update().get(pk=membership_id)
            membership = sync_membership_status(membership, as_of=timezone.localdate())
            if membership.status not in {MembershipStatus.SCHEDULED, MembershipStatus.ACTIVE}:
                rejected_status = membership.status
            else:
                membership.status = MembershipStatus.REVOKED
                membership.current_slot = None
                membership.revoked_at = timezone.now()
                membership.revoked_by = actor
                membership.revoke_reason = reason.strip()
                membership.save(
                    update_fields=[
                        "status",
                        "current_slot",
                        "revoked_at",
                        "revoked_by",
                        "revoke_reason",
                        "updated_at",
                    ]
                )
                contract = (
                    CSAContract.objects.select_for_update().filter(membership=membership).first()
                )
                if contract is not None:
                    contract.status = CSAContractStatus.REVOKED
                    contract.revoked_at = membership.revoked_at
                    contract.revoked_by = actor
                    contract.revoked_by_name_snapshot = actor.name or actor.email
                    contract.revocation_reason = reason.strip()
                    contract.save(
                        update_fields=[
                            "status",
                            "revoked_at",
                            "revoked_by",
                            "revoked_by_name_snapshot",
                            "revocation_reason",
                            "updated_at",
                        ]
                    )
                    if contract.current_version_id:
                        _version, documents = issue_contract_version(
                            contract_id=contract.pk,
                            reason=CSAContractVersionReason.MEMBERSHIP_REVOKED,
                            actor=actor,
                            storage=storage,
                        )
                    elif contract.pdf_generated_at:
                        documents = generate_revoked_contract_documents(contract, storage=storage)
        if rejected_status is not None:
            raise MembershipNotRevocable(
                f"Membership cannot be revoked: current status is '{rejected_status}'"
            )
        return membership
    except Exception:
        if documents is not None:
            delete_contract_documents(documents, storage=storage)
        raise
