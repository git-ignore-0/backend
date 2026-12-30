import hashlib
import json
import secrets
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Prefetch, Q, Sum, prefetch_related_objects
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from commerce.catalog_filters import public_product_filter
from commerce.contract import require_weight_contract, sale_configuration_fingerprint
from commerce.inventory import (
    WAITING_STATES,
    active_stock_batches,
    effective_store_stock_reservations,
    inventory_capacity,
    inventory_wire_quantity,
)
from commerce.models import (
    MAX_STORE_ORDER_AMOUNT_VND,
    STORE_LEGACY_ALLOCATION_MAX_QUANTITY,
    CatalogTreeLock,
    Product,
    ProductTranslation,
    ShippingAddress,
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreOrderSource,
    StoreOrderStatus,
    StorePaymentMethod,
    StorePaymentStatus,
    StoreQuotaReservation,
    StoreReturnRequest,
    StoreReturnStatus,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockMovementCause,
    StoreStockMovementKind,
    StoreStockReservation,
)
from commerce.order_coins import release_order_coins, spend_order_coins
from commerce.sale_quantity import (
    SaleMode,
    line_subtotal_vnd,
    maximum_line_quantity,
    price_basis_quantity,
    purchase_quantity_bounds,
)
from commerce.shipping import (
    active_shipping_area,
    shipping_address_version,
    shipping_recipient_details,
)
from commerce.store_delivery import (
    companion_benefits,
    lock_companion_sources,
    validate_delivery_date,
)
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone
from farms.models import Farm, FarmProduct, FarmProductStockBatch
from farms.stock import (
    batch_net_sold,
    batch_remaining_units,
    consumed_by_batch,
    is_current_stock_batch,
    product_stock_totals_query,
)
from identity.locks import lock_user_for_shared_read
from identity.models import User
from members.administrative_units import province_exists, ward_choices
from memberships.coupons import CouponError, store_coupon_quote, store_discount_vnd
from memberships.models import (
    Membership,
    MembershipCycleQuota,
    MembershipProductSnapshot,
    MembershipStatus,
    MembershipUsageAllocation,
    MembershipUsageLine,
    MembershipUsageOrder,
    MembershipUsageReversal,
    UsageOrderStatus,
)
from memberships.services import (
    ensure_due_cycles,
    expire_ended_quota,
    quota_availability_rows,
    quota_forfeited,
    return_quota_units,
    sync_membership_status,
)
from memberships.voucher_usage import consume_coupon, release_coupon
from referrals.store_rewards import (
    evaluate_store_referral_reward,
    lock_store_referral_referrer,
    store_referral_rewards_active,
)

VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")

# How long after an order is completed the buyer may ask to return it.
RETURN_WINDOW = timedelta(hours=48)

# The lifecycle in one place: the statuses each action starts from, then what each
# source rules out. Writes check these after taking their locks; payloads list them.
ORDER_ACTION_STATUSES = {
    "confirm": {StoreOrderStatus.PENDING_REVIEW},
    "prepare": {StoreOrderStatus.PREPARING},
    # Add, remove or resize lines before preparing; see store_lines_edit.
    "edit_lines": {StoreOrderStatus.PREPARING},
    "start_delivery": {StoreOrderStatus.PENDING_DELIVERY},
    "deliver": {StoreOrderStatus.SHIPPING},
    # Payment can arrive as soon as the totals are final, before or after delivery.
    "record_payment": {
        StoreOrderStatus.PENDING_DELIVERY,
        StoreOrderStatus.SHIPPING,
        StoreOrderStatus.DELIVERED,
    },
    "cancel": {
        StoreOrderStatus.PENDING_REVIEW,
        StoreOrderStatus.PREPARING,
        StoreOrderStatus.PENDING_DELIVERY,
        StoreOrderStatus.SHIPPING,
    },
    "change_delivery_date": {
        StoreOrderStatus.PENDING_REVIEW,
        StoreOrderStatus.PREPARING,
        StoreOrderStatus.PENDING_DELIVERY,
    },
    "edit_note": set(StoreOrderStatus),
    "buyer_cancel": {StoreOrderStatus.PENDING_REVIEW},
    "request_return": {StoreOrderStatus.COMPLETED},
    "approve_return": {StoreOrderStatus.COMPLETED},
    "reject_return": {StoreOrderStatus.COMPLETED},
    # Only Admin-created orders; an order that took money or came back keeps its trail.
    "delete": set(StoreOrderStatus) - {StoreOrderStatus.RETURNED},
}
SOURCE_EXCLUDED_ACTIONS = {
    StoreOrderSource.CUSTOMER: frozenset({"delete"}),
    # Admins create these orders and only an Admin cancels them.
    StoreOrderSource.ADMIN: frozenset({"buyer_cancel"}),
    # Members change or cancel in the round; its delivery date is the round's.
    # Their lines come from the round's selection, so Admins do not edit them.
    StoreOrderSource.CSA_ROUND: frozenset(
        {"buyer_cancel", "change_delivery_date", "delete", "edit_lines"}
    ),
}
# Money has reached the shop (and maybe gone back): such an order keeps its trail.
PAID_PAYMENT_STATUSES = frozenset({StorePaymentStatus.RECEIVED, StorePaymentStatus.REFUNDED})
# The goods left the shop, whether or not anyone has recorded their delivery yet.
GOODS_SENT_STATUSES = frozenset(
    {StoreOrderStatus.SHIPPING, StoreOrderStatus.DELIVERED, StoreOrderStatus.COMPLETED}
)
# Orders whose goods have not reached the buyer; past their delivery date they are late.
OVERDUE_STATUSES = (
    StoreOrderStatus.PENDING_REVIEW,
    StoreOrderStatus.PREPARING,
    StoreOrderStatus.PENDING_DELIVERY,
    StoreOrderStatus.SHIPPING,
)


def overdue_csa_order_filter(*, now):
    """A reselection past its deadline: listed as cancelled before the worker runs."""
    return Q(
        status="pending_review",
        csa_selection__state="reselecting",
        csa_selection__reopen_until__lte=now,
        csa_selection__round__published_at__isnull=False,
        csa_selection__round__cancelled_at__isnull=True,
    )


def order_list_status_q(requested_status, *, now):
    # Count overdue CSA orders as cancelled even when they are off-page.
    if not requested_status:
        return Q()
    status = Q(status=requested_status)
    if requested_status == StoreOrderStatus.CANCELLED:
        return status | overdue_csa_order_filter(now=now)
    if requested_status in WAITING_STATES:
        return status & ~overdue_csa_order_filter(now=now)
    return status


def overdue_order_q(*, now):
    """Exclude effective cancellations even while the reselection worker is behind."""
    today = now.astimezone(VIETNAM).date()
    return Q(delivery_date__lt=today, status__in=OVERDUE_STATUSES) & ~overdue_csa_order_filter(
        now=now
    )


def order_overdue(order, *, today):
    """Goods not delivered although the delivery date (Vietnam time) has passed."""
    return (
        order.delivery_date is not None
        and order.delivery_date < today
        and order.status in OVERDUE_STATUSES
        and not getattr(order, "csa_reselection_overdue", False)
    )


ADMIN_ORDER_ACTIONS = (
    "confirm",
    "prepare",
    "start_delivery",
    "deliver",
    "record_payment",
    "cancel",
    "change_delivery_date",
    "delete",
    "approve_return",
    "reject_return",
    "edit_note",
    "edit_lines",
)


def _took_money(order):
    """Whether money, not only coins, has reached the shop: it is paid back by hand."""
    return (
        order.payment_status in PAID_PAYMENT_STATUSES
        and order.payment_method != StorePaymentMethod.COINS
    )


def order_action_allowed(order, action):
    if order.deleted_at is not None or action in SOURCE_EXCLUDED_ACTIONS[order.source]:
        return False
    if order.status not in ORDER_ACTION_STATUSES[action]:
        return False
    if action == "record_payment":
        return order.payment_status == StorePaymentStatus.UNCONFIRMED
    if action == "delete":
        return not _took_money(order) and getattr(order, "return_request", None) is None
    if action == "request_return":
        return getattr(order, "return_request", None) is None and return_window_open(order)
    if action in ("approve_return", "reject_return"):
        record = getattr(order, "return_request", None)
        if record is not None:
            return record.status == StoreReturnStatus.PENDING
        # Many buyers call or bring the goods, so the Admin may record a return for anyone.
        return action == "approve_return"
    if action == "confirm":
        # A member reselecting has not settled what the order holds yet.
        csa = getattr(order, "csa_selection", None)
        return csa is None or csa.state in ("locked", "confirmed")
    return True


def return_window_open(order):
    """An order completes once it is delivered and paid, whichever comes last."""
    if order.delivered_at is None:
        return False
    completed_at = max(order.delivered_at, order.payment_received_at or order.delivered_at)
    return timezone.now() < completed_at + RETURN_WINDOW


def partially_returned(order):
    """Some products came back and the rest of the order stands."""
    record = getattr(order, "return_request", None)
    return (
        order.status == StoreOrderStatus.COMPLETED
        and record is not None
        and record.status == StoreReturnStatus.APPROVED
    )


def needs_another_admin(order, action, admin):
    """An Admin who is the buyer may not hand coins or CSA points back to themselves.

    A return always pays coins. Cancelling or deleting gives back what paid for the order, so
    it is theirs to do only until the goods leave the shop.
    """
    if order.buyer_user_id is None or order.buyer_user_id != getattr(admin, "pk", None):
        return False
    if action == "approve_return":
        return True
    if action not in ("cancel", "delete") or order.status not in GOODS_SENT_STATUSES:
        return False
    if order.coins_used:
        return True
    # Lists load the lines up front.
    lines = getattr(order, "payload_lines", None)
    return any(line.quota_quantity for line in (order.lines.all() if lines is None else lines))


def allowed_order_actions(order, *, admin, viewer=None):
    """What the viewer may do next, so clients never infer it from the status."""
    if not admin:
        actions = ["cancel"] if order_action_allowed(order, "buyer_cancel") else []
        # Only the account that bought may ask; a guest or a share link holder may not.
        if (
            order.buyer_user_id is not None
            and order.buyer_user_id == getattr(viewer, "pk", None)
            and order_action_allowed(order, "request_return")
        ):
            actions.append("request_return")
        return actions
    return [
        action
        for action in ADMIN_ORDER_ACTIONS
        if order_action_allowed(order, action) and not needs_another_admin(order, action, viewer)
    ]


def store_order_payment_qr(order):
    """Where and how to pay while money is still due, from the Admin's payment settings.

    Nothing is stored on the order: a changed account shows on the next read. The
    transfer content is the order's reference code. None when there is nothing to pay
    or no account is set up.
    """
    if (
        order.payment_status != StorePaymentStatus.UNCONFIRMED
        or not order.amount_due_vnd
        or order.status not in ORDER_ACTION_STATUSES["record_payment"]
    ):
        return None
    from memberships.banks import transfer_qr_payload
    from memberships.models import MembershipPaymentSettings

    account = MembershipPaymentSettings.objects.filter(pk="default").first()
    if account is None:
        return None
    return {
        "bank_bin": account.bank_bin,
        "bank_name": account.bank_name,
        "account_number": account.account_number,
        "account_name": account.account_name,
        "amount_vnd": order.amount_due_vnd,
        "transfer_content": order.reference_code,
        "qr_payload": transfer_qr_payload(
            bank_bin=account.bank_bin,
            account_number=account.account_number,
            account_name=account.account_name,
            amount=order.amount_due_vnd,
            content=order.reference_code,
        ),
    }


def _require_action(order, action):
    if not order_action_allowed(order, action):
        raise StoreOrderError("store_order_state_conflict")


class StoreOrderError(Exception):
    code = "store_order_invalid"

    def __init__(self, code=None, *, context=None):
        self.code = code or self.code
        self.context = context or {}
        super().__init__(self.code)


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _guest_access_token(order_id, idempotency_key):
    return salted_hmac(
        "commerce.store-order-access",
        f"{order_id}:{idempotency_key}",
    ).hexdigest()


def _jsonable(value):
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def request_fingerprint(payload):
    material = dict(payload)
    material.pop("idempotency_key", None)
    return _hash(json.dumps(_jsonable(material), sort_keys=True, separators=(",", ":")))


def _active_membership_for_user(user, *, lock=False, as_of=None):
    if not user or not user.is_authenticated:
        return None
    today = as_of or timezone.localdate()
    rows = Membership.objects
    if lock:
        rows = rows.select_for_update()
    membership = (
        rows.filter(
            user=user,
            current_slot=True,
            start_date__lte=today,
            end_date__gt=today,
        )
        .order_by("start_date", "id")
        .first()
    )
    if membership is None:
        # Dates also cover an expired active row before the status worker runs.
        frozen = (
            rows.filter(
                user=user,
                end_date__lte=today,
                extension_end_date__gte=today,
            )
            .exclude(status=MembershipStatus.REVOKED)
            .exists()
        )
        if frozen:
            raise StoreOrderError("store_membership_frozen")
        return None
    if lock:
        membership = sync_membership_status(membership, as_of=today)
    eligible_statuses = (
        {MembershipStatus.ACTIVE} if lock else {MembershipStatus.ACTIVE, MembershipStatus.SCHEDULED}
    )
    return membership if membership.status in eligible_statuses else None


def active_product_stock_totals(
    product_ids, *, now=None, exclude_source_id=None, exclude_farm_id=None
):
    """Read inventory totals without loading batch or supplier models."""
    batches = active_stock_batches(now=now).filter(farm_product__product_id__in=product_ids)
    if exclude_source_id is not None:
        batches = batches.exclude(farm_product_id=exclude_source_id)
    if exclude_farm_id is not None:
        batches = batches.exclude(farm_product__farm_id=exclude_farm_id)
    stock = product_stock_totals_query(batches)
    return dict(stock.values_list("farm_product__product_id", "total"))


def ensure_batch_change_preserves_reservations(
    batch, *, quantity_units=None, start_date=None, end_date=None, cancelling=False, now=None
):
    from copy import copy

    # All source writers and demand writers serialize on the Product row.
    now = now or timezone.now()
    today = timezone.localdate(now)
    source = batch.farm_product
    consumed = consumed_by_batch([batch.pk]).get(batch.pk, 0)
    proposed = copy(batch)
    proposed.quantity_units = batch.quantity_units if quantity_units is None else quantity_units
    if proposed.quantity_units < consumed:
        raise StoreOrderError("stock_sold")
    proposed.start_date = start_date if start_date is not None else batch.start_date
    proposed.end_date = end_date if end_date is not None else batch.end_date
    if cancelling:
        proposed.cancelled_at = now

    current_remaining = (
        max(0, batch.quantity_units - consumed) if is_current_stock_batch(batch, today=today) else 0
    )
    next_remaining = (
        max(0, proposed.quantity_units - consumed)
        if is_current_stock_batch(proposed, today=today)
        else 0
    )
    delta = next_remaining - current_remaining
    if delta >= 0:
        return

    key = (source.product_id, source.farm_id)
    capacity = inventory_capacity([source.product_id], now=now, stock_adjustments={key: delta})
    if stock_loss_breaks_holds(capacity, key):
        raise StoreOrderError("stock_reserved")


def stock_loss_breaks_holds(capacity, key):
    """Whether a capacity read with less stock at ``key`` leaves holds uncovered."""
    product_id = key[0]
    return (
        capacity.physical.get(key, 0) < capacity.assigned.get(key, 0)
        or product_id in capacity.recovery_shortfalls
    )


def ensure_farm_deactivation_preserves_reservations(farm):
    sources = dict(farm.products.order_by().values_list("product_id", "removed_at"))
    if not sources:
        return
    now = timezone.now()
    capacity = inventory_capacity(sources, now=now, exclude_farm_id=farm.pk)
    # Only stock the Farm has now can be lost: a shortfall elsewhere is not its doing.
    stocked = set(
        active_stock_batches(now=now)
        .filter(farm_product__farm=farm)
        .alias(remaining=batch_remaining_units(batch_net_sold()))
        .filter(remaining__gt=0)
        .values_list("farm_product__product_id", flat=True)
    )
    if any(
        sources[product_id] is None and product_id in stocked
        for product_id in capacity.recovery_shortfalls
    ) or any(capacity.assigned.get((product_id, farm.pk), 0) for product_id in sources):
        raise StoreOrderError("stock_reserved")


def _validate_address(payload, *, lock_shipping=False):
    province = payload["province_code"].strip()
    ward = payload["ward_code"].strip()
    if not province_exists(province) or ward not in dict(ward_choices(province, "vi")):
        raise StoreOrderError("store_shipping_address_invalid")
    area = active_shipping_area(province_code=province, ward_code=ward, lock=lock_shipping)
    if area is None:
        raise StoreOrderError("store_shipping_area_unsupported")
    try:
        phone = normalize_vietnam_phone(payload["phone_number"])
    except InvalidPhoneNumber as error:
        raise StoreOrderError("store_phone_invalid") from error
    return {
        "recipient_name_snapshot": payload["recipient_name"].strip(),
        "phone_e164_snapshot": phone,
        "province_code_snapshot": province,
        "ward_code_snapshot": ward,
        "address_snapshot": payload["address"].strip(),
    }, area


def _address_for_checkout(user, guest, *, lock=True, lock_shipping=False, admin=False):
    validation = {"lock_shipping": lock_shipping}
    if user and user.is_authenticated:
        addresses = ShippingAddress.objects
        # The locking callers already hold a shared User lock. Fetch the
        # related User separately so FOR UPDATE applies to the address only.
        addresses = addresses.select_for_update() if lock else addresses.select_related("user")
        try:
            address = addresses.get(user=user)
        except ShippingAddress.DoesNotExist as error:
            raise StoreOrderError("store_shipping_address_required") from error
        account = address.user
        if admin and not account.can_access_core():
            raise StoreOrderError("store_buyer_ineligible")
        contact = shipping_recipient_details(address, user=account)
        if not all(contact.values()) or (admin and not address.address.strip()):
            raise StoreOrderError("store_shipping_address_required")
        address_values, area = _validate_address(
            {
                **contact,
                "province_code": address.province_code,
                "ward_code": address.ward_code,
                "address": address.address,
            },
            **validation,
        )
        return address_values, area, address
    if not guest:
        raise StoreOrderError("store_guest_address_required")
    address_values, area = _validate_address(guest, **validation)
    return address_values, area, None


def _store_address_version(address, snapshot):
    if address is not None:
        return shipping_address_version(
            address,
            recipient_name=snapshot["recipient_name_snapshot"],
            phone_number=snapshot["phone_e164_snapshot"],
        )


def _available_quota_rows(membership, group_ids, *, lock=True, as_of):
    if not group_ids:
        return []
    return [
        (row, available)
        for row, _reserved, available, _current, _available_for_order in quota_availability_rows(
            membership,
            product_ids=group_ids,
            lock=lock,
            as_of=as_of,
            project_missing=not lock,
        )
        if row.remaining_units > 0
    ]


def _reference_code():
    return f"SO{timezone.localdate():%y%m%d}{secrets.token_hex(4).upper()}"


def _lock_checkout_identity(user, *, actor=None):
    """Serialize with identity updates without blocking actor FK shared locks.

    Quota mutations may already hold Membership when writing an actor FK. An
    exclusive User lock here would invert those locks. Store does not update User.
    """
    # Admin creation writes FKs to both accounts. CMS account mutations lock
    # both identities in UUID order, so take shared locks in that same order.
    for account_id in sorted({account.pk for account in (user, actor) if account}):
        lock_user_for_shared_read(account_id)


def validate_store_sale_line(item, product, *, delivered=False):
    """A delivered Admin order records what was sold: any quantity, weight sales included."""
    requested_mode = item.get("sale_mode")
    require_weight_contract(product.sale_mode, 1 if requested_mode is None else 2)
    if requested_mode is not None and requested_mode != product.sale_mode:
        raise StoreOrderError(
            "store_requote_required",
            context={"reason": "sale_mode_changed", "product_id": str(product.pk)},
        )
    if product.sale_mode == SaleMode.WEIGHT:
        if not delivered and not settings.COMMERCE_WEIGHT_ENABLED:
            raise StoreOrderError("commerce_weight_disabled")
        if item.get("use_quota"):
            raise StoreOrderError(
                "store_quota_unavailable", context={"product_id": str(product.pk)}
            )
    minimum, maximum = purchase_quantity_bounds(product)
    if delivered:
        minimum = 1
    quantity = item["quantity"]
    if type(quantity) is not int or not minimum <= quantity <= maximum:
        if requested_mode is None:
            raise StoreOrderError("store_order_invalid")
        raise StoreOrderError(
            "store_quantity_invalid",
            context={
                "product_id": str(product.pk),
                "sale_mode": product.sale_mode,
                "min_order_quantity": minimum,
            },
        )


def _check_checkout_stock(requested, products, inventory, check_expected):
    assignments = {}
    for item in requested:
        quantity = item["quantity"]
        product_id = item["product_id"]
        product = products[product_id]
        validate_store_sale_line(item, product)
        available = inventory_wire_quantity(inventory.maximum(product_id))
        if check_expected and item["expected_unit_price_vnd"] != product.retail_price_vnd:
            raise StoreOrderError(
                "store_requote_required",
                context={
                    "reason": "price_changed",
                    "product_id": str(product_id),
                    "unit_price_vnd": product.retail_price_vnd,
                },
            )
        if check_expected and item["expected_available_quantity"] != available:
            raise StoreOrderError(
                "store_requote_required",
                context={
                    "reason": "stock_changed",
                    "product_id": str(product_id),
                    "available_quantity": available,
                },
            )
        farm_id = inventory.choose_farm(product_id, quantity)
        if farm_id is None:
            raise StoreOrderError(
                "store_stock_changed",
                context={"product_id": str(product_id), "available_quantity": available},
            )
        assignments[product_id] = farm_id
    return assignments


def _store_products(requested, *, eligible, lock, include_unavailable_ids=False):
    product_ids = [item["product_id"] for item in requested]
    if len(product_ids) != len(set(product_ids)):
        raise StoreOrderError("store_duplicate_product")
    products = {
        item.pk: item
        for item in (Product.objects.select_for_update() if lock else Product.objects)
        .filter(eligible, pk__in=product_ids)
        .prefetch_related("translations")
        .order_by("pk")
    }
    if len(products) != len(product_ids):
        context = (
            {
                "product_ids": [
                    str(product_id) for product_id in product_ids if product_id not in products
                ]
            }
            if include_unavailable_ids
            else None
        )
        raise StoreOrderError("store_product_changed", context=context)
    return products


def allocate_quota(membership, requested, products, *, lock, as_of):
    """Points each requested line spends: (units paid in points, [(cycle quota, points)]).

    Lines of one quota group share its balance from the top. A line without
    ``use_quota`` spends nothing.
    """
    group_ids = {
        products[item["product_id"]].csa_quota_group_id
        for item in requested
        if item.get("use_quota") and products[item["product_id"]].csa_quota_group_id
    }
    if lock and membership and group_ids:
        ensure_due_cycles(membership, as_of=as_of)
    quota_rows = (
        _available_quota_rows(membership, group_ids, lock=lock, as_of=as_of) if membership else []
    )
    quota_by_group = defaultdict(list)
    for quota, available in quota_rows:
        quota_by_group[quota.product_snapshot.product_id].append([quota, available])

    allocations = []
    for item in requested:
        product = products[item["product_id"]]
        quota_quantity = 0
        reservations = []
        if item.get("use_quota"):
            if membership is None or product.csa_quota_group_id is None:
                raise StoreOrderError(
                    "store_quota_unavailable", context={"product_id": str(product.pk)}
                )
            quota_quantity, reservations = _take_whole_units(
                quota_by_group[product.csa_quota_group_id],
                item["quantity"],
                product.csa_quota_cost,
            )
        allocations.append((quota_quantity, reservations))
    return allocations


# Points are spent from a line's holds or usage oldest cycle first; every spend and every
# estimate of what is left over walks them in this order.
QUOTA_SPEND_ORDER = ("cycle_quota__cycle__sequence", "cycle_quota_id")


def split_kept(entries, kept, key):
    """Split holds or usage allocations into what their owners keep and what is spare.

    ``entries`` come in ``QUOTA_SPEND_ORDER``; ``key(entry)`` names the owner (a line,
    or a quota group) whose ``kept`` points it serves. ``kept`` is drawn down in place.
    Returns [(entry, points kept, points spare)].
    """
    result = []
    for entry in entries:
        owner = key(entry)
        take = min(entry.units, kept[owner])
        kept[owner] -= take
        result.append((entry, take, entry.units - take))
    return result


def quota_kept_by_group(lines):
    kept = defaultdict(Decimal)
    for line in lines:
        kept[line.quota_group_id] += line.quota_units
    return kept


def _open_quota_holds(order):
    return StoreQuotaReservation.objects.filter(
        line__order=order, released_at__isnull=True, consumed_at__isnull=True
    ).order_by(*QUOTA_SPEND_ORDER)


def _take_whole_units(rows, quantity, cost):
    """Spend points for up to ``quantity`` whole units, oldest rows first.

    ``rows`` are [quota, available] pairs and are drawn down in place, so lines of one
    group share the balance in the order they ask. Returns (units paid, [(quota, points)]).
    """
    available_units = sum(row[1] for row in rows)
    paid = min(quantity, int(available_units // cost)) if cost > 0 else 0
    units_needed = paid * cost
    taken = []
    for quota_row in rows:
        if not units_needed:
            break
        quota, available = quota_row
        take = min(available, units_needed)
        if take:
            taken.append((quota, take))
            quota_row[1] -= take
            units_needed -= take
    return paid, taken


def calculate_store_quote(*, user, payload, lock=False, check_expected=False):
    """Single authoritative cash/quota/shipping calculator; read-only when lock=False."""
    delivery_date = payload.get("delivery_date")
    validate_delivery_date(delivery_date)
    if lock:
        lock_companion_sources(user=user, delivery_date=delivery_date)
    requested = payload["lines"]
    products = _store_products(
        requested,
        eligible=public_product_filter(),
        lock=lock,
    )
    for item in requested:
        expected = item.get("expected_sale_configuration_fingerprint")
        if expected is None:
            continue
        product = products[item["product_id"]]
        if expected != sale_configuration_fingerprint(product):
            reason = (
                "sale_mode_changed"
                if item["sale_mode"] != product.sale_mode
                else "sale_configuration_changed"
            )
            raise StoreOrderError(
                "store_requote_required",
                context={"reason": reason, "product_id": str(product.pk)},
            )
    # Match Product -> identity -> address/quota. Shared identity locks allow
    # actor FK writes while cancellation or preparation already holds Membership.
    if lock and user and user.is_authenticated:
        _lock_checkout_identity(user)
    address, area, saved_address = _address_for_checkout(
        user, payload.get("guest"), lock=lock, lock_shipping=lock
    )
    address_updated_at = saved_address.updated_at if saved_address else None
    address_version = _store_address_version(saved_address, address)
    if check_expected:
        expected_version = payload.get("shipping_address_version")
        if saved_address is None and expected_version is not None:
            raise StoreOrderError("store_shipping_address_invalid")
        if saved_address is not None:
            if expected_version is None:
                # Timestamp-only attempts reviewed the recipient stored on the address.
                expected_version = shipping_address_version(
                    saved_address,
                    recipient_name=saved_address.recipient_name,
                    phone_number=saved_address.phone_number,
                )
            if (
                payload.get("shipping_address_updated_at") != address_updated_at
                or expected_version != address_version
            ):
                raise StoreOrderError(
                    "store_requote_required", context={"reason": "shipping_address_changed"}
                )
    membership_day = timezone.localdate() if user and user.is_authenticated else None
    membership = _active_membership_for_user(user, lock=lock, as_of=membership_day)

    if lock:
        offers = list(
            FarmProduct.objects.select_for_update().filter(product_id__in=products).order_by("pk")
        )
        list(
            Farm.objects.select_for_update()
            .filter(pk__in=[offer.farm_id for offer in offers])
            .order_by("pk")
        )
    # Product mutexes also serialize Farm status, lot writes and stock demand.
    stock_at = timezone.now()
    inventory = inventory_capacity(products, now=stock_at)
    _check_checkout_stock(requested, products, inventory, check_expected)

    allocations = allocate_quota(membership, requested, products, lock=lock, as_of=membership_day)

    line_values = []
    subtotal = 0
    for position, (item, (quota_quantity, reservations)) in enumerate(
        zip(requested, allocations, strict=True)
    ):
        product = products[item["product_id"]]
        cash_quantity = item["quantity"] - quota_quantity
        if check_expected and item["expected_quota_quantity"] != quota_quantity:
            raise StoreOrderError(
                "store_requote_required",
                context={
                    "reason": "quota_changed",
                    "product_id": str(product.pk),
                    "quota_quantity": quota_quantity,
                },
            )
        cash_subtotal = line_subtotal_vnd(
            product.sale_mode, cash_quantity, product.retail_price_vnd
        )
        subtotal += cash_subtotal
        line_values.append(
            (position, item, product, quota_quantity, cash_quantity, cash_subtotal, reservations)
        )

    if subtotal > MAX_STORE_ORDER_AMOUNT_VND:
        raise StoreOrderError("store_order_amount_out_of_range")
    # All catalog, identity, membership and inventory waits have finished.
    decision_time = timezone.now()
    validate_delivery_date(delivery_date, now=decision_time)
    benefit = companion_benefits(
        user=user, first=delivery_date, last=delivery_date, now=decision_time
    ).get(delivery_date)
    free_shipping = benefit is not None
    shipping_fee = 0 if free_shipping else area.shipping_fee_vnd
    # The code row is locked last, after every catalog, identity, quota and stock row.
    coupon, coupon_snapshot, discount = None, None, 0
    if payload.get("coupon_code") is not None:
        try:
            coupon, coupon_snapshot, discount = store_coupon_quote(
                code=payload["coupon_code"],
                user=user,
                subtotal_vnd=subtotal,
                lock=lock,
            )
        except CouponError as error:
            raise StoreOrderError(error.code) from error
    total = subtotal - discount + shipping_fee
    if total > MAX_STORE_ORDER_AMOUNT_VND:
        raise StoreOrderError("store_order_amount_out_of_range")
    if check_expected:
        if (
            payload["expected_shipping_fee_vnd"] != shipping_fee
            or payload["expected_total_vnd"] != total
        ):
            raise StoreOrderError(
                "store_requote_required",
                context={
                    "reason": "total_changed",
                    "shipping_fee_vnd": shipping_fee,
                    "total_vnd": total,
                },
            )
    return {
        "address": address,
        "address_updated_at": address_updated_at,
        "address_version": address_version,
        "membership_day": membership_day,
        "line_values": line_values,
        "subtotal": subtotal,
        "shipping_fee": shipping_fee,
        "total": total,
        "coupon": coupon,
        "coupon_snapshot": coupon_snapshot,
        "discount": discount,
        "free_shipping": free_shipping,
        "delivery_date": delivery_date,
        "normal_shipping_fee": area.shipping_fee_vnd,
        "inventory": inventory,
    }


def preview_store_quote(*, user, payload):
    quote = calculate_store_quote(user=user, payload=payload)
    return {
        "delivery_date": quote["delivery_date"].isoformat(),
        "shipping_discount_reason": "csa_companion_delivery" if quote["free_shipping"] else None,
        "subtotal_vnd": str(quote["subtotal"]),
        "coupon": quote["coupon_snapshot"],
        "discount_amount_vnd": str(quote["discount"]),
        "shipping_fee_vnd": str(quote["shipping_fee"]),
        "total_vnd": str(quote["total"]),
        "shipping_address_updated_at": quote["address_updated_at"].isoformat()
        if quote["address_updated_at"]
        else None,
        "shipping_address_version": quote["address_version"],
        "lines": [
            {
                "product_id": str(product.pk),
                "quantity": item["quantity"],
                "use_quota": item["use_quota"],
                "expected_unit_price_vnd": product.retail_price_vnd,
                "expected_available_quantity": inventory_wire_quantity(
                    quote["inventory"].maximum(product.pk)
                ),
                "expected_quota_quantity": quota_quantity,
                **(
                    {
                        "expected_sale_configuration_fingerprint": item[
                            "expected_sale_configuration_fingerprint"
                        ]
                    }
                    if "expected_sale_configuration_fingerprint" in item
                    else {}
                ),
                **(
                    {
                        "sale_mode": product.sale_mode,
                        "price_basis_quantity": price_basis_quantity(product.sale_mode),
                        "cash_subtotal_vnd": str(cash_subtotal),
                    }
                    if "sale_mode" in item
                    else {}
                ),
            }
            for _, item, product, quota_quantity, _, cash_subtotal, _ in quote["line_values"]
        ],
    }


@transaction.atomic
def create_store_checkout(*, user, payload):
    fingerprint = request_fingerprint(payload)
    key = payload["idempotency_key"]
    existing = StoreOrder.objects.filter(create_idempotency_key=key).first()
    if existing is None:
        # A concurrent request may create this key while we wait for inventory.
        # Re-read under the shared lock before validating a new quote.
        CatalogTreeLock.objects.select_for_update().get(pk=1)
        existing = StoreOrder.objects.select_for_update().filter(create_idempotency_key=key).first()
    if existing:
        requester_user_id = user.pk if user and user.is_authenticated else None
        if (
            existing.source != StoreOrderSource.CUSTOMER
            or existing.buyer_user_id != requester_user_id
        ):
            raise StoreOrderError("store_idempotency_conflict")
        if existing.request_fingerprint != fingerprint:
            raise StoreOrderError("store_idempotency_conflict")
        guest_token = (
            _guest_access_token(existing.pk, existing.create_idempotency_key)
            if existing.buyer_user_id is None
            else None
        )
        return StoreOrder.objects.get(pk=existing.pk), guest_token, False

    return _create_store_checkout(user=user, payload=payload, key=key, fingerprint=fingerprint)


def _product_names(product):
    return {item.locale: item.name for item in product.translations.all() if item.name}


def _product_unit_labels(product):
    return {"vi": product.unit_label_vi, "en": product.unit_label_en}


def prefetch_invoice_names(lines):
    prefetch_related_objects(
        lines,
        Prefetch(
            "product__translations",
            queryset=ProductTranslation.objects.only("product_id", "locale", "name"),
        ),
    )


def invoice_line_translations(line, order):
    names = line.names_snapshot
    labels = line.unit_labels_snapshot
    if labels is None:
        product = line.product
        labels = _product_unit_labels(product)
        if (
            product.sale_mode != line.sale_mode_snapshot
            or product.unit_size != line.unit_size_snapshot
            or line.unit_label_snapshot not in labels.values()
        ):
            # The catalog no longer describes this pack. Use the saved label in both languages.
            labels = {}
    if names is None:
        names = _product_names(line.product)
        if order.source != StoreOrderSource.CSA_ROUND:
            names[order.locale] = line.name_snapshot
        elif line.name_snapshot not in names.values():
            # A retained CSA line can predate the selection's last language change.
            # Only assign a renamed product to a language when its pack identifies it.
            matches = [lang for lang, label in labels.items() if label == line.unit_label_snapshot]
            if len(matches) == 1:
                names[matches[0]] = line.name_snapshot
            else:
                # Without a reliable language, print the saved name in either locale.
                names = {}
    return {"names": names, "unit_labels": labels}


def _store_line_snapshots(product, locale):
    names = _product_names(product)
    labels = _product_unit_labels(product)
    return {
        "sku_snapshot": product.sku,
        "name_snapshot": names.get(locale) or names.get("vi") or names.get("en") or product.sku,
        "names_snapshot": names,
        "sale_mode_snapshot": product.sale_mode,
        "unit_size_snapshot": product.unit_size,
        "unit_label_snapshot": labels[locale],
        "unit_labels_snapshot": labels,
    }


def _create_store_checkout(*, user, payload, key, fingerprint):
    # The caller holds the catalog mutex inside its transaction.
    quote = calculate_store_quote(user=user, payload=payload, lock=True, check_expected=True)
    address = quote["address"]
    subtotal, shipping_fee, total = quote["subtotal"], quote["shipping_fee"], quote["total"]
    line_values = quote["line_values"]
    order_id = uuid.uuid4()
    guest_token = (
        _guest_access_token(order_id, key) if not user or not user.is_authenticated else None
    )
    now = timezone.now()
    validate_delivery_date(quote["delivery_date"], now=now)
    if quote["membership_day"] is not None and quote["membership_day"] != timezone.localdate(now):
        # Membership eligibility and quota cycles can change while a later lock is pending.
        reason = (
            "quota_changed"
            if any(item["use_quota"] for item in payload["lines"])
            else "total_changed"
        )
        raise StoreOrderError("store_requote_required", context={"reason": reason})
    # A batch date or effective hold deadline can change while waiting for a lock.
    products = {item[2].pk: item[2] for item in line_values}
    inventory = inventory_capacity(products, now=now)
    assignments = _check_checkout_stock(payload["lines"], products, inventory, True)
    benefit = companion_benefits(
        user=user, first=quote["delivery_date"], last=quote["delivery_date"], now=now
    ).get(quote["delivery_date"])
    final_shipping = 0 if benefit else quote["normal_shipping_fee"]
    if final_shipping != shipping_fee:
        raise StoreOrderError(
            "store_requote_required",
            context={
                "reason": "total_changed",
                "shipping_fee_vnd": final_shipping,
                "total_vnd": total - shipping_fee + final_shipping,
            },
        )
    if benefit:
        benefit["decided_at"] = now.isoformat()
    coins_used = payload.get("expected_coins_used", 0)
    if coins_used > total:
        raise StoreOrderError("store_requote_required", context={"reason": "coins_changed"})
    order = StoreOrder.objects.create(
        id=order_id,
        source=StoreOrderSource.CUSTOMER,
        reference_code=_reference_code(),
        buyer_user=user if user and user.is_authenticated else None,
        referral_rewards_eligible=store_referral_rewards_active(),
        create_idempotency_key=key,
        request_fingerprint=fingerprint,
        locale=payload["locale"],
        **address,
        status=StoreOrderStatus.PENDING_REVIEW,
        payment_status=StorePaymentStatus.UNCONFIRMED if total else StorePaymentStatus.NOT_REQUIRED,
        subtotal_vnd=subtotal,
        shipping_fee_vnd=shipping_fee,
        total_vnd=total,
        coupon=quote["coupon"],
        coupon_snapshot=quote["coupon_snapshot"],
        discount_amount_vnd=quote["discount"],
        ordered_subtotal_vnd=subtotal,
        ordered_discount_amount_vnd=quote["discount"],
        ordered_total_vnd=total,
        coins_used=coins_used,
        delivery_date=quote["delivery_date"],
        customer_note=payload.get("customer_note", ""),
        shipping_benefit_snapshot=benefit,
        shipping_discount_reason="csa_companion_delivery" if benefit else "",
        guest_access_token_hash=_hash(guest_token) if guest_token else "",
    )
    for (
        position,
        item,
        product,
        quota_quantity,
        cash_quantity,
        cash_subtotal,
        reservations,
    ) in line_values:
        line = StoreOrderLine.objects.create(
            order=order,
            product=product,
            position=position,
            **_store_line_snapshots(product, payload["locale"]),
            unit_price_vnd_snapshot=product.retail_price_vnd,
            quantity=item["quantity"],
            quota_group_id=product.csa_quota_group_id,
            quota_cost_snapshot=product.csa_quota_cost,
            quota_quantity=quota_quantity,
            quota_units=quota_quantity * product.csa_quota_cost,
            cash_quantity=cash_quantity,
            cash_subtotal_vnd=cash_subtotal,
            ordered_quantity=item["quantity"],
            ordered_quota_quantity=quota_quantity,
            ordered_cash_quantity=cash_quantity,
            ordered_cash_subtotal_vnd=cash_subtotal,
        )
        StoreStockReservation.objects.create(
            line=line, product=product, farm_id=assignments[product.pk], quantity=item["quantity"]
        )
        StoreQuotaReservation.objects.bulk_create(
            [
                StoreQuotaReservation(line=line, cycle_quota=quota, units=units)
                for quota, units in reservations
            ]
        )
    if quote["coupon"]:
        try:
            consume_coupon(coupon=quote["coupon"], user=user, store_order=order)
        except CouponError as error:
            raise StoreOrderError(error.code) from error
    if not spend_order_coins(order, actor=user):
        raise StoreOrderError("store_requote_required", context={"reason": "coins_changed"})
    return order, guest_token, True


def _release_reservations(order, reason):
    now = timezone.now()
    StoreStockReservation.objects.filter(line__order=order, released_at__isnull=True).update(
        released_at=now, release_reason=reason
    )
    quota_reservations = list(
        StoreQuotaReservation.objects.select_for_update()
        .filter(line__order=order, released_at__isnull=True, consumed_at__isnull=True)
        .order_by("cycle_quota_id", "pk")
    )
    expire_released_quota({item.cycle_quota_id for item in quota_reservations}, exclude_order=order)
    StoreQuotaReservation.objects.filter(pk__in=[item.pk for item in quota_reservations]).update(
        released_at=now
    )


def expire_released_quota(quota_ids, *, exclude_order=None):
    """Expire what these quota rows hold for nothing once their membership's term is over.

    ``exclude_order`` leaves out the holds of an order releasing them in the same step.
    """
    quota_ids = sorted(quota_ids)
    if not quota_ids:
        return
    quotas = {
        quota.pk: quota
        for quota in MembershipCycleQuota.objects.select_for_update(of=("self",))
        .select_related("cycle__membership")
        .filter(pk__in=quota_ids)
        .order_by("pk")
    }
    by_membership = defaultdict(list)
    for quota_id in quota_ids:
        quota = quotas[quota_id]
        by_membership[quota.cycle.membership].append(quota)
    for membership, rows in by_membership.items():
        expire_ended_quota(membership, quotas=rows, exclude_order=exclude_order)


def reconcile_csa_order(order_id, *, now=None):
    """Apply a CSA reselection deadline that passed before this read."""
    # Run before taking the StoreOrder lock: CSA locks round before order.
    from memberships.csa_rounds import process_round
    from memberships.models import CSASelection

    selection = CSASelection.objects.filter(order_id=order_id).values_list("round_id", "pk").first()
    if selection:
        round_id, selection_id = selection
        process_round(round_id, now=now, selection_ids=[selection_id])


def _lock_order_products(order):
    product_ids = list(order.lines.order_by("product_id").values_list("product_id", flat=True))
    list(Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk"))


def _store_order_membership_id(order):
    day = timezone.localdate(order.created_at)
    return (
        Membership.objects.filter(
            user_id=order.buyer_user_id,
            start_date__lte=day,
            end_date__gt=day,
            activated_at__lte=order.created_at,
        )
        .filter(Q(revoked_at__isnull=True) | Q(revoked_at__gt=order.created_at))
        .values_list("pk", flat=True)
        .first()
    )


def _lock_order_memberships(order):
    from memberships.models import CSASelection

    # Native CSA orders need not have Store quota reservations. Resolve both
    # ownership paths under the Order lock before taking any source lock.
    store_memberships = (
        StoreQuotaReservation.objects.filter(line__order=order)
        .order_by()
        .values_list("cycle_quota__cycle__membership_id", flat=True)
    )
    csa_memberships = (
        CSASelection.objects.filter(order=order).order_by().values_list("membership_id", flat=True)
    )
    membership_ids = list(store_memberships.union(csa_memberships))
    if membership_ids and order.buyer_user_id:
        membership_ids.append(_store_order_membership_id(order))
    list(
        Membership.objects.select_for_update()
        .filter(pk__in=membership_ids)
        .order_by("-start_date", "pk")
    )


def _lock_order_quotas(order, also=()):
    quota_ids = {
        # Committed quota also needs its lock before cancellation's final clock
        # check, because reversing a consumed usage writes these same rows.
        *StoreQuotaReservation.objects.filter(line__order=order).values_list(
            "cycle_quota_id", flat=True
        ),
        *also,
    }
    list(MembershipCycleQuota.objects.select_for_update().filter(pk__in=quota_ids).order_by("pk"))


def _points_line(line):
    """A line whose extra units are paid in points first.

    An ordered line qualifies when it paid in points (checkout records the group of every
    line). A line added while preparing qualifies when the Admin asked for points, which
    is when it keeps the group, as an Admin-recorded line does.
    """
    if line.ordered_quantity:
        return line.ordered_quota_quantity > 0
    return line.quota_group_id is not None


def _raised_quota_lines(lines, base=None):
    """Points lines now above ``base`` ({line id: quantity}, by default what was ordered)."""
    base = base or {}
    return sorted(
        (
            line
            for line in lines
            if _points_line(line) and line.quantity > base.get(line.pk, line.ordered_quantity)
        ),
        key=lambda line: line.position,
    )


def _order_quota_membership(order):
    """The membership whose points the order spent: its CSA selection's, or its holds'."""
    selection = getattr(order, "csa_selection", None)
    if selection:
        return selection.membership
    reservation = (
        StoreQuotaReservation.objects.filter(line__order=order)
        .select_related("cycle_quota__cycle__membership")
        .first()
    )
    return reservation.cycle_quota.cycle.membership if reservation else None


def _raised_quota_ids(membership, lines, *, as_of):
    """Quota rows a raise may draw on, so prepare locks them with the order's own, in pk order."""
    if membership is None or not lines:
        return []
    return [
        row.pk
        for row, *_ in quota_availability_rows(
            membership, product_ids={line.quota_group_id for line in lines}, as_of=as_of
        )
    ]


def _spare_order_quota(order, lines):
    """Points the order holds, or spent for a CSA round, beyond what its lines keep now.

    Returns {cycle quota id: points}, read before raises move units to points and split
    exactly as the spend will split them. A raise may reuse these points, since what is
    not kept goes back once the order is prepared.
    """
    selection = getattr(order, "csa_selection", None)
    if selection:
        from memberships.csa_rounds import split_usage

        split = split_usage(selection.current_usage_id, quota_kept_by_group(lines))
    else:
        kept = {line.pk: line.quota_units for line in lines}
        split = split_kept(_open_quota_holds(order), kept, key=lambda hold: hold.line_id)
    spare = defaultdict(Decimal)
    for entry, _kept, left in split:
        spare[entry.cycle_quota_id] += left
    return spare


def _hold_raised_quota(lines, extra):
    """Hold raised units' points like the ordered ones, so one spend covers both.

    A line holds one row per cycle quota, so points from a row it already holds are
    added to that hold.
    """
    for line_id, parts in extra.items():
        for quota, units in parts:
            hold = StoreQuotaReservation.objects.filter(line_id=line_id, cycle_quota=quota).first()
            if hold is None:
                StoreQuotaReservation.objects.create(
                    line=lines[line_id], cycle_quota=quota, units=units
                )
            elif hold.released_at is not None:
                # An edit released it earlier; the line holds this row again.
                hold.units, hold.released_at = units, None
                hold.save(update_fields=["units", "released_at"])
            else:
                hold.units += units
                hold.save(update_fields=["units"])


def raise_prepared_quota(membership, lines, *, as_of, spare, base=None):
    """Pay raised units in points while the membership has them; the rest stays cash.

    Only units above ``base`` ({line id: quantity}, by default what was ordered) move:
    what was kept in cash stays cash.
    ``lines`` come from ``_raised_quota_lines``; ``spare`` from ``_spare_order_quota``
    adds back what the order's other lines gave up. Points cost what each line ordered
    at, and lines of one group share the balance from the top. Returns
    {line id: [(cycle quota, points)]} for the points taken.
    """
    if membership is None or not lines:
        return {}
    rows = defaultdict(list)
    for quota, _reserved, available, *_ in quota_availability_rows(
        membership,
        product_ids={line.quota_group_id for line in lines},
        lock=True,
        as_of=as_of,
    ):
        usable = available + spare.get(quota.pk, 0)
        if usable > 0:
            rows[quota.product_snapshot.product_id].append([quota, usable])
    taken = {}
    for line in lines:
        paid, parts = _take_whole_units(
            rows[line.quota_group_id],
            line.quantity - (base or {}).get(line.pk, line.ordered_quantity),
            line.quota_cost_snapshot,
        )
        if not paid:
            continue
        line.quota_quantity += paid
        line.cash_quantity -= paid
        line.quota_units = line.quota_quantity * line.quota_cost_snapshot
        line.cash_subtotal_vnd = line_subtotal_vnd(
            line.sale_mode_snapshot, line.cash_quantity, line.unit_price_vnd_snapshot
        )
        taken[line.pk] = parts
    return taken


def require_order_contract(order, contract_version, *, lines=None):
    if contract_version != 1:
        return
    has_weight = (
        order.lines.filter(sale_mode_snapshot=SaleMode.WEIGHT).exists()
        if lines is None
        else any(line.sale_mode_snapshot == SaleMode.WEIGHT for line in lines)
    )
    if has_weight:
        require_weight_contract(SaleMode.WEIGHT, contract_version)


def verify_order_access(order, *, user=None, guest_token="", contract_version=None):
    if order.buyer_user_id:
        if not user or not user.is_authenticated or order.buyer_user_id != user.pk:
            raise StoreOrderError("store_order_not_found")
    elif not guest_token or not secrets.compare_digest(
        order.guest_access_token_hash, _hash(guest_token)
    ):
        raise StoreOrderError("store_order_not_found")
    require_order_contract(order, contract_version)


@sensitive_variables("order", "share_token")
@transaction.atomic
def get_or_create_store_order_share_token(order_id):
    order = StoreOrder.objects.select_for_update().only("share_token").get(pk=order_id)
    if order.share_token is None:
        share_token = secrets.token_hex(32)
        order.share_token = share_token
        order.save(update_fields=["share_token"])
    return order.share_token


@sensitive_variables("order", "share_token")
def _verify_share_token(order, share_token):
    # The indexed equality lookup can use a case-insensitive MySQL collation.
    if not order.share_token or not secrets.compare_digest(order.share_token, share_token):
        raise StoreOrderError("store_order_not_found")


@sensitive_variables("order", "share_token")
def get_shared_store_order(share_token):
    order = StoreOrder.objects.get(share_token=share_token)
    _verify_share_token(order, share_token)
    return order


@transaction.atomic
def cancel_pending_store_order(
    *, order_id, user, guest_token, idempotency_key, contract_version=None
):
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    verify_order_access(
        order, user=user, guest_token=guest_token, contract_version=contract_version
    )
    return _buyer_cancel(order, user, idempotency_key)


@transaction.atomic
def cancel_looked_up_store_order(*, order_id, idempotency_key, contract_version=None):
    """Cancel a guest order the caller already proved with its reference code and phone."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    if order.buyer_user_id:
        raise StoreOrderError("store_order_not_found")
    require_order_contract(order, contract_version)
    return _buyer_cancel(order, None, idempotency_key)


def _buyer_cancel(order, user, idempotency_key):
    fingerprint = request_fingerprint({})
    if _action_replay(order, "buyer_cancel", idempotency_key, fingerprint):
        return order
    _lock_cancellation_resources(order, actor=user)
    # Nothing has been paid before delivery, so a buyer cancellation never involves money.
    _require_action(order, "buyer_cancel")
    actor = user if user and user.is_authenticated else None
    _cancel_resources(order, actor, "buyer_cancelled")
    _mark_cancelled(order, actor, "buyer_cancelled")
    _record_action(order, "buyer_cancel", idempotency_key, fingerprint, actor)
    return order


def _mark_cancelled(order, actor, reason, *, refunded=False):
    order.status = StoreOrderStatus.CANCELLED
    order.cancelled_at = timezone.now()
    order.cancelled_by = actor
    order.cancellation_reason = reason
    fields = ["status", "cancelled_at", "cancelled_by", "cancellation_reason", "updated_at"]
    if refunded:
        order.payment_status = StorePaymentStatus.REFUNDED
        fields.append("payment_status")
    order.save(update_fields=fields)


def _batch_available(batch, consumed):
    return max(0, batch.quantity_units - consumed.get(batch.pk, 0))


def _batch_allocation_plan(line, batch_quantities):
    needed = line.quantity
    allocations = []
    for batch_id, available in batch_quantities:
        quantity = min(needed, available)
        if quantity:
            allocations.append({"line_id": line.pk, "batch_id": batch_id, "quantity": quantity})
            needed -= quantity
        if not needed:
            return allocations
    return []


def source_inventory(order, *, lines=None):
    from memberships.csa_rounds import effective_stock_hold_rows

    now = timezone.now()
    if lines is None:
        lines = list(order.lines.order_by("position", "id"))
    # A line removed while preparing takes nothing from stock.
    lines = [line for line in lines if line.quantity]
    if order.has_no_stock_sources:
        return {
            "refresh_required_before_prepare": False,
            "lines": [
                {
                    "line_id": str(line.pk),
                    "product_id": str(line.product_id),
                    "required_quantity": line.quantity,
                    "assigned_farm_id": None,
                    "suggested_farm_id": None,
                    "farms": [],
                }
                for line in lines
            ],
            "product_reservations": [],
            "candidates": [],
            "suggestion": [],
        }
    product_ids = {line.product_id for line in lines}
    capacity = inventory_capacity(product_ids, now=now, exclude_order=order, recover_stranded=True)
    batches = (
        active_stock_batches(now=now)
        .filter(farm_product__product_id__in=product_ids)
        .select_related("farm_product")
        .annotate(remaining_units=batch_remaining_units(batch_net_sold()))
        .order_by("farm_product__product_id", "end_date", "start_date", "id")
    )
    farm_name = "farm__name_vi" if order.locale == "vi" else "farm__name_en"
    own_stock = effective_store_stock_reservations().filter(line__order=order)
    own_csa = effective_stock_hold_rows(now=now).filter(selection__order=order)
    own_rows = list(own_stock.values_list("product_id", "quantity", "farm_id", farm_name))
    own_rows.extend(own_csa.values_list("product_id", "quantity", "farm_id", farm_name))
    current_order_reserved = defaultdict(int)
    assigned_farms = {}
    farm_names = defaultdict(dict)
    for product_id, quantity, farm_id, name in own_rows:
        current_order_reserved[product_id] += quantity
        if farm_id is not None:
            assigned_farms[product_id] = farm_id
            farm_names[product_id][farm_id] = name
    active_offers = FarmProduct.objects.filter(
        product_id__in=product_ids, removed_at__isnull=True, farm__is_active=True
    )
    active_farms = set()
    for product_id, farm_id, name in active_offers.values_list("product_id", "farm_id", farm_name):
        active_farms.add((product_id, farm_id))
        farm_names[product_id][farm_id] = name
    other_demand = capacity.total_demand
    by_product = defaultdict(list)
    batch_totals = defaultdict(int)
    for batch in batches:
        offer = batch.farm_product
        key = (offer.product_id, offer.farm_id)
        if key in active_farms:
            by_product[offer.product_id].append(batch)
            batch_totals[key] += batch.remaining_units
    # Farms are chosen while the order is being prepared.
    can_prepare = order_action_allowed(order, "prepare")
    suggestion = []
    complete_suggestion = can_prepare
    candidates = []
    source_lines = []
    for line in lines:
        product_id = line.product_id
        assigned_farm_id = assigned_farms.get(product_id)
        farm_quantities = {
            # Advisory reads can observe different commits. Publish only capacity
            # still backed by the offers and batches used for this projection.
            farm_id: min(capacity.remaining(product_id, farm_id), batch_totals[product_id, farm_id])
            for farm_id in sorted(farm_names[product_id], key=str)
        }
        eligible_farms = {
            farm_id
            for farm_id, quantity in farm_quantities.items()
            if can_prepare and quantity >= line.quantity
        }
        suggested_farm_id = (
            capacity.choose_farm(
                product_id,
                line.quantity,
                preferred_farm_id=assigned_farm_id,
                eligible_farms=eligible_farms,
            )
            if eligible_farms
            else None
        )
        source_lines.append(
            {
                "line_id": str(line.pk),
                "product_id": str(product_id),
                "required_quantity": line.quantity,
                "assigned_farm_id": str(assigned_farm_id) if assigned_farm_id else None,
                "suggested_farm_id": str(suggested_farm_id) if suggested_farm_id else None,
                "farms": [
                    {
                        "farm_id": str(farm_id),
                        "farm_name": farm_names[product_id][farm_id],
                        "available_quantity": inventory_wire_quantity(quantity),
                        "eligible": farm_id in eligible_farms,
                    }
                    for farm_id, quantity in farm_quantities.items()
                ],
            }
        )
        suggested_batches = []
        for batch in by_product[line.product_id]:
            farm_id = batch.farm_product.farm_id
            available = farm_quantities.get(farm_id, 0)
            if farm_id == suggested_farm_id:
                quantity = batch.remaining_units
                if line.sale_mode_snapshot == SaleMode.UNIT:
                    quantity = min(quantity, STORE_LEGACY_ALLOCATION_MAX_QUANTITY)
                suggested_batches.append((batch.pk, quantity))
            candidates.append(
                {
                    "line_id": str(line.pk),
                    "product_id": str(product_id),
                    "farm_id": str(farm_id),
                    "farm_name": farm_names[product_id][farm_id],
                    "batch_id": str(batch.pk),
                    "start_date": batch.start_date.isoformat(),
                    "end_date": batch.end_date.isoformat(),
                    "available_quantity": inventory_wire_quantity(
                        min(available, batch.remaining_units)
                    )
                    if available >= line.quantity
                    else 0,
                }
            )
        if complete_suggestion:
            plan = _batch_allocation_plan(line, suggested_batches)
            if plan:
                suggestion.extend(plan)
            else:
                complete_suggestion = False
    return {
        "refresh_required_before_prepare": True,
        "lines": source_lines,
        "product_reservations": [
            {
                "product_id": str(product_id),
                "reserved_quantity": inventory_wire_quantity(
                    current_order_reserved.get(product_id, 0) + other_demand.get(product_id, 0)
                ),
                "this_order_quantity": inventory_wire_quantity(
                    current_order_reserved.get(product_id, 0)
                ),
                "other_orders_quantity": inventory_wire_quantity(other_demand.get(product_id, 0)),
            }
            for product_id in sorted(product_ids, key=str)
        ],
        "candidates": candidates,
        "suggestion": _jsonable(suggestion) if complete_suggestion else [],
    }


def _action_replay(order, action, key, fingerprint):
    existing = StoreOrderAction.objects.filter(
        order=order, action=action, idempotency_key=key
    ).first()
    if existing and existing.request_fingerprint != fingerprint:
        raise StoreOrderError("store_idempotency_conflict")
    return existing is not None


def _consume_reserved_quota(order, actor, lines):
    """Spend the quota the prepared lines keep; reservations not spent are released after."""
    reservations = list(
        _open_quota_holds(order)
        .select_for_update()
        .select_related("cycle_quota__cycle__membership", "cycle_quota__product_snapshot")
    )
    needed = {line.pk: line.quota_units for line in lines}
    spent = []
    for reservation, take, _spare in split_kept(reservations, needed, lambda hold: hold.line_id):
        if take:
            reservation.units = take
            spent.append(reservation)
    if any(needed.values()):
        raise StoreOrderError("store_quota_changed")
    if not spent:
        return
    # Usage is filed under the membership the order was placed under while it pays some of
    # the points (a renewal may add the next one's); else under the one that pays, as when
    # an Admin added a points line while preparing after that membership ended.
    paying = [hold.cycle_quota.cycle.membership_id for hold in spent]
    placed_under = _store_order_membership_id(order)
    membership_id = placed_under if placed_under in paying else paying[0]
    usage = MembershipUsageOrder.objects.create(
        store_order=order,
        membership_id=membership_id,
        idempotency_key=uuid.uuid4(),
        note=f"Store order {order.reference_code}",
        created_by=actor,
    )
    snapshots = dict(
        MembershipProductSnapshot.objects.filter(membership_id=membership_id).values_list(
            "product_id", "id"
        )
    )
    by_snapshot = defaultdict(list)
    for reservation in spent:
        snapshot = reservation.cycle_quota.product_snapshot
        by_snapshot[snapshots.get(snapshot.product_id, snapshot.pk)].append(reservation)
    for snapshot_id, items in by_snapshot.items():
        line = MembershipUsageLine.objects.create(
            order=usage,
            product_snapshot_id=snapshot_id,
            units=sum(item.units for item in items),
        )
        by_quota = {}
        for reservation in items:
            quota = reservation.cycle_quota
            entry = by_quota.setdefault(quota.pk, [quota, 0])
            entry[1] += reservation.units
        for quota, units in by_quota.values():
            if quota.remaining_units < units:
                raise StoreOrderError("store_quota_changed")
            # The cycle quota is already locked; subtract Decimals in Python so
            # SQLite numeric affinity cannot leave a tiny nonzero balance.
            quota.remaining_units -= units
            quota.save(update_fields=["remaining_units"])
            MembershipUsageAllocation.objects.create(line=line, cycle_quota=quota, units=units)
    # A reservation keeps only the units spent; the rest goes back with the release.
    StoreQuotaReservation.objects.bulk_update(spent, ["units"])
    StoreQuotaReservation.objects.filter(pk__in=[item.pk for item in spent]).update(
        consumed_at=timezone.now()
    )


def _prepare_batch_rows(batches):
    return batches.order_by().values(
        "pk", "farm_product_id", "farm_product__farm_id", "farm_product__product_id"
    )


def _prepare_sources(lines, farms_by_line):
    selected_pairs = {
        (lines[line_id].product_id, farm_id) for line_id, farm_id in farms_by_line.items()
    }
    potential_offers = FarmProduct.objects.filter(
        product_id__in={product_id for product_id, _ in selected_pairs},
        farm_id__in=set(farms_by_line.values()),
        removed_at__isnull=True,
    ).values_list("pk", "product_id", "farm_id")
    offer_ids = [
        pk
        for pk, product_id, farm_id in potential_offers
        if (product_id, farm_id) in selected_pairs
    ]
    # Include upcoming rows that may become current while waiting. Eligibility is
    # decided from the locked rows and the final clock reading.
    batches = FarmProductStockBatch.objects.filter(
        farm_product_id__in=offer_ids,
        cancelled_at__isnull=True,
        supply_generation=F("farm_product__supply_generation"),
        end_date__gte=timezone.localdate(),
    )
    return list(_prepare_batch_rows(batches))


def _prepare_farm_error(line, farm_id, available_quantity):
    return StoreOrderError(
        "store_allocation_stale",
        context={
            "product_id": str(line.product_id),
            "available_quantity": inventory_wire_quantity(available_quantity),
            "line_id": str(line.pk),
            "farm_id": str(farm_id),
        },
    )


def _plan_prepare(lines, farms_by_line, batches, available_by_batch, capacity):
    """Take each line from the chosen Farm's batches selling today, earliest end first."""
    by_farm = defaultdict(list)
    for batch in sorted(batches.values(), key=lambda row: (row.end_date, row.start_date, row.pk)):
        if batch.pk in available_by_batch:
            offer = batch.farm_product
            by_farm[offer.product_id, offer.farm_id].append(
                (batch.pk, available_by_batch[batch.pk])
            )
    allocations = []
    # One line per Product, so lines never share a batch.
    for line_id, farm_id in farms_by_line.items():
        line = lines[line_id]
        available = capacity.remaining(line.product_id, farm_id)
        plan = _batch_allocation_plan(line, by_farm[line.product_id, farm_id])
        if line.quantity > available or not plan:
            raise _prepare_farm_error(line, farm_id, available)
        allocations.extend(plan)
    return allocations


def _prepared_lines(lines, requested):
    """Apply the prepared quantities: at least one, more than ordered while stock lasts.

    Lines removed while preparing (quantity zero) are not sent and stay as they are.

    A line keeps at most the points it holds as last saved (see store_lines_edit): it
    gives up its cash part first, and extra units start as cash at the ordered price
    (``raise_prepared_quota`` then moves them to points while they last). Weighed lines
    may end below the Product's minimum, since that is what was weighed. Stock is
    checked afterwards.
    """
    kept = {line_id for line_id, line in lines.items() if line.quantity}
    if {item["line_id"] for item in requested} != kept or len(requested) != len(kept):
        raise StoreOrderError("store_allocation_incomplete")
    farms_by_line = {}
    for item in requested:
        line = lines[item["line_id"]]
        quantity = item["quantity"]
        maximum = maximum_line_quantity(line.sale_mode_snapshot)
        if type(quantity) is not int or not 1 <= quantity <= maximum:
            raise StoreOrderError(
                "store_prepare_quantity_invalid",
                context={"line_id": str(line.pk), "maximum_quantity": maximum},
            )
        line.quantity = quantity
        line.quota_quantity = min(line.quota_quantity, quantity)
        line.cash_quantity = quantity - line.quota_quantity
        line.quota_units = line.quota_quantity * line.quota_cost_snapshot
        line.cash_subtotal_vnd = line_subtotal_vnd(
            line.sale_mode_snapshot, line.cash_quantity, line.unit_price_vnd_snapshot
        )
        farms_by_line[line.pk] = item["farm_id"]
    return farms_by_line


def settle_order(order, lines, *, actor, prepared_at=None):
    """Total the lines, give back coins the order no longer needs, and say what is owed.

    Coins are never taken again when the total grows: the buyer pays the rest. The total is
    final once prepared, so only then do coins covering it count as payment received. The coin
    account is locked last. Returns the fields to save.
    """
    order.subtotal_vnd = sum(line.cash_subtotal_vnd for line in lines)
    if order.coupon_snapshot:
        order.discount_amount_vnd = store_discount_vnd(
            order.coupon_snapshot, subtotal_vnd=order.subtotal_vnd
        )
    order.total_vnd = order.subtotal_vnd - order.discount_amount_vnd + order.shipping_fee_vnd
    order.coins_used -= release_order_coins(order, actor=actor, keep=order.total_vnd)
    if not order.total_vnd:
        order.payment_status = StorePaymentStatus.NOT_REQUIRED
    elif prepared_at and not order.amount_due_vnd:
        mark_paid_with_coins(order, prepared_at)
    else:
        # Extra units can make a free order (points only, or a CSA round) owe money.
        order.payment_status = StorePaymentStatus.UNCONFIRMED
    return [
        "subtotal_vnd",
        "discount_amount_vnd",
        "total_vnd",
        "coins_used",
        "payment_status",
        "payment_method",
        "payment_received_at",
    ]


def mark_paid_with_coins(order, now):
    """Nothing is left to collect. Nobody received money, so no Admin is named."""
    order.payment_status = StorePaymentStatus.RECEIVED
    order.payment_method = StorePaymentMethod.COINS
    order.payment_received_at = now


@transaction.atomic
def prepare_store_order(*, order_id, actor, idempotency_key, lines, contract_version=None):
    """Fix the quantities actually prepared, take them from stock and settle the total."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    requested = sorted(lines, key=lambda item: str(item["line_id"]))
    fingerprint = request_fingerprint({"lines": requested})
    if _action_replay(order, "prepare", idempotency_key, fingerprint):
        return order
    _lock_order_products(order)
    _lock_checkout_identity(order.buyer_user, actor=actor)
    _lock_order_memberships(order)
    _require_current_admin(actor)
    _require_action(order, "prepare")
    order_lines = {line.pk: line for line in order.lines.select_for_update().all()}
    # Raises count from the lines as last saved, which is what was ordered until an edit.
    saved = {line.pk: line.quantity for line in order_lines.values()}
    farms_by_line = _prepared_lines(order_lines, requested)
    raised = _raised_quota_lines(order_lines.values(), saved)
    membership = _order_quota_membership(order) if raised else None
    spare = _spare_order_quota(order, order_lines.values()) if membership else {}
    # Lock Product -> Membership -> FarmProduct -> Farm -> stock batch -> quota rows.
    batch_sources = _prepare_sources(order_lines, farms_by_line)
    batches = _lock_stock_sources(batch_sources)
    _lock_order_quotas(
        order, also=_raised_quota_ids(membership, raised, as_of=timezone.localdate())
    )
    if len(batches) != len(batch_sources):
        raise StoreOrderError("store_allocation_stale")
    # Waiting for a source or quota lock may have crossed midnight; decide stock now.
    decision_at = timezone.now()
    today = timezone.localdate(decision_at)
    extra_quota = raise_prepared_quota(membership, raised, as_of=today, spare=spare, base=saved)
    consumed = consumed_by_batch(batches)
    available_by_batch = {
        batch.pk: _batch_available(batch, consumed)
        for batch in batches.values()
        if is_current_stock_batch(batch, today=today)
    }
    capacity = inventory_capacity(
        {line.product_id for line in order_lines.values()},
        now=decision_at,
        exclude_order=order,
        recover_stranded=True,
    )
    allocations = _plan_prepare(order_lines, farms_by_line, batches, available_by_batch, capacity)
    for item in allocations:
        allocation = StoreStockAllocation.objects.create(
            line=order_lines[item["line_id"]],
            batch=batches[item["batch_id"]],
            quantity=item["quantity"],
        )
        StoreStockMovement.objects.create(
            allocation=allocation,
            batch=allocation.batch,
            line=allocation.line,
            kind=StoreStockMovementKind.SALE,
            quantity=allocation.quantity,
            idempotency_key=idempotency_key,
            actor=actor,
        )
    StoreOrderLine.objects.bulk_update(
        order_lines.values(),
        ["quantity", "quota_quantity", "cash_quantity", "quota_units", "cash_subtotal_vnd"],
    )
    csa = getattr(order, "csa_selection", None)
    if csa:
        from memberships.csa_rounds import keep_prepared_usage

        csa.stock_holds.all().delete()
        keep_prepared_usage(csa, order_lines.values(), actor, extra=extra_quota)
    else:
        _hold_raised_quota(order_lines, extra_quota)
        _consume_reserved_quota(order, actor, order_lines.values())
    _release_reservations(order, "prepared")
    settled = settle_order(order, order_lines.values(), actor=actor, prepared_at=decision_at)
    order.status = StoreOrderStatus.PENDING_DELIVERY
    order.prepared_at = decision_at
    order.prepared_by = actor
    order.save(update_fields=[*settled, "status", "prepared_at", "prepared_by", "updated_at"])
    _record_action(
        order,
        "prepare",
        idempotency_key,
        fingerprint,
        actor,
        context={
            "lines": _jsonable(requested),
            "allocations": _jsonable(allocations),
            "extra_quota": {
                str(line_id): [[str(quota.pk), str(units)] for quota, units in parts]
                for line_id, parts in extra_quota.items()
            },
        },
    )
    return order


def _record_action(order, action, key, fingerprint, actor, *, context=None):
    StoreOrderAction.objects.create(
        order=order,
        action=action,
        idempotency_key=key,
        request_fingerprint=fingerprint,
        actor=actor,
        context=context or {},
    )


def _reverse_store_quota(order, actor, reason):
    usage = MembershipUsageOrder.objects.select_for_update().filter(store_order=order).first()
    if usage is None or usage.status == UsageOrderStatus.REVERSED:
        return
    allocations = list(
        MembershipUsageAllocation.objects.filter(line__order=usage)
        .select_related("cycle_quota__cycle__membership")
        .order_by("cycle_quota_id")
    )
    quotas = {
        quota.pk: quota
        for quota in MembershipCycleQuota.objects.select_for_update()
        .filter(pk__in=[item.cycle_quota_id for item in allocations])
        .order_by("pk")
    }
    forfeited = {}
    for allocation in allocations:
        membership = allocation.cycle_quota.cycle.membership
        if membership.pk not in forfeited:
            forfeited[membership.pk] = quota_forfeited(membership)
        return_quota_units(
            quotas[allocation.cycle_quota_id],
            allocation.units,
            forfeited=forfeited[membership.pk],
        )
    MembershipUsageReversal.objects.create(order=usage, actor=actor, reason=reason)
    usage.status = UsageOrderStatus.REVERSED
    usage.reversed_at = timezone.now()
    usage.save(update_fields=["status", "reversed_at"])


def _lock_stock_sources(batch_sources):
    """Lock only validated sources under their Product mutexes, in PK order."""
    offers = {
        offer.pk: offer
        for offer in FarmProduct.objects.select_for_update()
        .filter(pk__in={source["farm_product_id"] for source in batch_sources})
        .order_by("pk")
    }
    farms = {
        farm.pk: farm
        for farm in Farm.objects.select_for_update()
        .filter(pk__in={source["farm_product__farm_id"] for source in batch_sources})
        .order_by("pk")
    }
    batches = {
        batch.pk: batch
        for batch in FarmProductStockBatch.objects.select_for_update()
        .filter(pk__in={source["pk"] for source in batch_sources})
        .order_by("pk")
    }
    # Attach the locked versions for eligibility reads without a joined FOR UPDATE.
    for offer in offers.values():
        offer.farm = farms[offer.farm_id]
    for batch in batches.values():
        batch.farm_product = offers[batch.farm_product_id]
    return batches


def _order_stock_allocations(order):
    return (
        StoreStockAllocation.objects.filter(line__order=order)
        .select_related("batch__farm_product")
        .order_by("pk")
    )


def _lock_order_stock_sources(allocations):
    return _lock_stock_sources(
        [
            {
                "pk": item.batch_id,
                "farm_product_id": item.batch.farm_product_id,
                "farm_product__farm_id": item.batch.farm_product.farm_id,
            }
            for item in allocations
        ]
    )


def _lock_cancellation_resources(order, *, actor=None):
    _lock_order_products(order)
    # Match checkout's Product -> shared User -> Membership order, so actor and coin FK
    # writes never wait behind a CSA purchase's exclusive identity lock.
    signed_in = actor if actor is not None and actor.is_authenticated else None
    _lock_checkout_identity(order.buyer_user, actor=signed_in)
    _lock_order_memberships(order)
    _lock_order_stock_sources(list(_order_stock_allocations(order)))
    _lock_order_quotas(order)


def _restocked_by_allocation(allocation_ids):
    return {
        item["allocation_id"]: item["total"]
        for item in StoreStockMovement.objects.filter(
            allocation_id__in=allocation_ids, kind=StoreStockMovementKind.RESTOCK
        )
        .values("allocation_id")
        .annotate(total=Sum("quantity"))
    }


def _restore_committed_stock(order, actor, *, cause=StoreStockMovementCause.NONE):
    """Append reversal movements, including expired/disabled sources, exactly once.

    ``cause`` marks restocks that are not a plain cancellation.
    """
    allocations = list(_order_stock_allocations(order))
    _lock_order_stock_sources(allocations)
    restored = _restocked_by_allocation([item.pk for item in allocations])
    for allocation in allocations:
        remaining = allocation.quantity - restored.get(allocation.pk, 0)
        if remaining:
            StoreStockMovement.objects.create(
                allocation=allocation,
                batch_id=allocation.batch_id,
                line_id=allocation.line_id,
                kind=StoreStockMovementKind.RESTOCK,
                quantity=remaining,
                cause=cause,
                idempotency_key=uuid.uuid5(
                    order.pk, f"{'delete' if cause else 'cancel'}:{allocation.pk}"
                ),
                actor=actor,
            )


def _cancel_resources(
    order, actor, reason, *, reservation_reason=None, cause=StoreStockMovementCause.NONE
):
    """Give back what the order holds: stock taken goes back to its own batches."""
    _restore_committed_stock(order, actor, cause=cause)
    if order.prepared_at is not None:
        _reverse_store_quota(order, actor, reason)
    # Keep the full Admin note on the order and quota reversal. Stock holds a short code.
    _release_reservations(order, reservation_reason or reason)
    # Lock the coupon after stock and quota, and the coins last.
    if order.coupon_id is not None:
        release_coupon(store_order=order, reason="order_cancelled")
    release_order_coins(order, actor=actor)


@transaction.atomic
def cancel_store_order(
    *, order_id, actor, idempotency_key, reason, refund_confirmed=False, contract_version=None
):
    reason = reason.strip()
    if not reason:
        raise StoreOrderError("store_cancellation_reason_required")
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint({"reason": reason, "refund_confirmed": refund_confirmed})
    if _action_replay(order, "cancel", idempotency_key, fingerprint):
        return order
    _lock_cancellation_resources(order, actor=actor)
    _require_current_admin(actor)
    # A delivered order has its goods with the buyer; only its payment is left to confirm.
    _require_action(order, "cancel")
    if needs_another_admin(order, "cancel", actor):
        raise StoreOrderError("store_order_cancel_own")
    # The system moves no money: the Admin pays a received payment back and says so.
    refunded = order.payment_status == StorePaymentStatus.RECEIVED
    if _took_money(order) and not refund_confirmed:
        raise StoreOrderError("store_refund_confirmation_required")
    from memberships.csa_rounds import _cancel_locked
    from memberships.models import CSASelection

    csa = CSASelection.objects.filter(order=order).first()
    if csa:
        _cancel_locked(csa, actor, reason)
    _cancel_resources(order, actor, reason, reservation_reason="admin_cancelled")
    _mark_cancelled(order, actor, reason, refunded=refunded)
    _record_action(
        order,
        "cancel",
        idempotency_key,
        fingerprint,
        actor,
        context={"reason": reason, "refunded": refunded},
    )
    return order


def _require_current_admin(actor):
    """The view checked the actor before waiting for locks; check again before writing."""
    current = User.objects.filter(pk=getattr(actor, "pk", None)).first()
    if (
        current is None
        or not current.can_access_core()
        or not current.groups.filter(name="website_admin").exists()
    ):
        raise PermissionDenied("Website administrator access is required.")


@transaction.atomic
def delete_store_order(*, order_id, actor, idempotency_key, contract_version=None):
    """Soft-delete an Admin-created order: hide it everywhere, keep its stock history.

    Stock it still holds returns to its batches as restocks marked ``order_deleted``,
    whatever its status, since the order is treated as never having happened. An order
    cancelled earlier is only hidden. A replay of the same key returns the deleted order;
    any other request on a deleted order finds nothing.
    """
    order = StoreOrder.all_objects.select_for_update().get(pk=order_id)
    fingerprint = request_fingerprint({})
    # A deleted order answers its replay or "not found" before any contract check.
    if _action_replay(order, "delete", idempotency_key, fingerprint):
        return order
    if order.deleted_at is not None:
        raise StoreOrder.DoesNotExist
    require_order_contract(order, contract_version)
    if order.source != StoreOrderSource.ADMIN:
        raise StoreOrderError("store_order_delete_forbidden")
    _lock_cancellation_resources(order, actor=actor)
    _require_current_admin(actor)
    from referrals.models import StoreReferralReward

    # Points already credited stay in the referrer's ledger; deleting would hide their source.
    if StoreReferralReward.objects.filter(order=order, point_transaction__isnull=False).exists():
        raise StoreOrderError("store_order_delete_rewarded")
    if _took_money(order):
        raise StoreOrderError("store_order_delete_paid")
    if StoreReturnRequest.objects.filter(order=order).exists():
        raise StoreOrderError("store_order_delete_returned")
    if needs_another_admin(order, "delete", actor):
        raise StoreOrderError("store_order_delete_own")
    now = timezone.now()
    fields = ["deleted_at", "deleted_by", "updated_at"]
    # An order cancelled earlier already gave its stock back.
    if order.status != StoreOrderStatus.CANCELLED:
        _cancel_resources(order, actor, "deleted", cause=StoreStockMovementCause.ORDER_DELETED)
        order.status = StoreOrderStatus.CANCELLED
        order.cancelled_at = now
        order.cancelled_by = actor
        fields += ["status", "cancelled_at", "cancelled_by"]
        if order.payment_status == StorePaymentStatus.RECEIVED:
            order.payment_status = StorePaymentStatus.REFUNDED
            fields.append("payment_status")
    order.deleted_at = now
    order.deleted_by = actor
    order.save(update_fields=fields)
    _record_action(order, "delete", idempotency_key, fingerprint, actor, context={})
    from content.services import audit

    audit(
        actor=actor,
        action="store_order.delete",
        entity=order,
        context={"reference_code": order.reference_code},
    )
    return order


@transaction.atomic
def record_store_payment(
    *, order_id, actor, idempotency_key, payment_method, note="", contract_version=None
):
    """Confirm the money received; a delivered order is then complete."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint({"payment_method": payment_method, "note": note.strip()})
    if _action_replay(order, "record_payment", idempotency_key, fingerprint):
        return order
    completes = order.status == StoreOrderStatus.DELIVERED
    if completes:
        lock_store_referral_referrer(order)
    _require_current_admin(actor)
    _require_action(order, "record_payment")
    if completes:
        order.status = StoreOrderStatus.COMPLETED
    order.payment_status = StorePaymentStatus.RECEIVED
    order.payment_method = payment_method
    order.payment_received_at = timezone.now()
    order.payment_received_by = actor
    order.reconciliation_note = note.strip()
    order.save(
        update_fields=[
            "status",
            "payment_status",
            "payment_method",
            "payment_received_at",
            "payment_received_by",
            "reconciliation_note",
            "updated_at",
        ]
    )
    _record_action(
        order,
        "record_payment",
        idempotency_key,
        fingerprint,
        actor,
        context={
            "payment_method": payment_method,
            "note": note.strip(),
            "amount_vnd": order.amount_due_vnd,
        },
    )
    if completes:
        evaluate_store_referral_reward(order_id=order.pk)
    return order


def delivered_status(order):
    """Where delivery leaves an order: completed when nothing is left to collect."""
    return (
        StoreOrderStatus.DELIVERED
        if order.payment_status == StorePaymentStatus.UNCONFIRMED
        else StoreOrderStatus.COMPLETED
    )


def _status_transition(*, order_id, actor, idempotency_key, contract_version, action, apply):
    """Lock the order, replay or check the action, apply it and record it."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint({})
    if _action_replay(order, action, idempotency_key, fingerprint):
        return order
    _require_current_admin(actor)
    _require_action(order, action)
    apply(order, timezone.now())
    _record_action(order, action, idempotency_key, fingerprint, actor)
    return order


@transaction.atomic
def confirm_store_order(*, order_id, actor, idempotency_key, contract_version=None):
    """Accept the order: it is being prepared, and its stock and quota stay held."""

    def apply(order, now):
        order.status = StoreOrderStatus.PREPARING
        order.confirmed_at = now
        order.confirmed_by = actor
        order.save(update_fields=["status", "confirmed_at", "confirmed_by", "updated_at"])

    return _status_transition(
        order_id=order_id,
        actor=actor,
        idempotency_key=idempotency_key,
        contract_version=contract_version,
        action="confirm",
        apply=apply,
    )


@transaction.atomic
def start_store_delivery(*, order_id, actor, idempotency_key, contract_version=None):
    def apply(order, now):
        order.status = StoreOrderStatus.SHIPPING
        order.shipping_at = now
        order.shipping_by = actor
        order.save(update_fields=["status", "shipping_at", "shipping_by", "updated_at"])

    return _status_transition(
        order_id=order_id,
        actor=actor,
        idempotency_key=idempotency_key,
        contract_version=contract_version,
        action="start_delivery",
        apply=apply,
    )


@transaction.atomic
def deliver_store_order(*, order_id, actor, idempotency_key, contract_version=None):
    def apply(order, now):
        from memberships.models import CSASelection

        completes = delivered_status(order) == StoreOrderStatus.COMPLETED
        if completes:
            lock_store_referral_referrer(order)
            # Reward order follows completion order, so read the clock under the lock.
            now = timezone.now()
        CSASelection.objects.filter(order=order).update(state="delivered")
        order.status = delivered_status(order)
        order.delivered_at = now
        order.delivered_by = actor
        order.save(update_fields=["status", "delivered_at", "delivered_by", "updated_at"])
        # Paid before delivery: delivering completes the order and may earn the referral reward.
        if completes:
            evaluate_store_referral_reward(order_id=order.pk)

    return _status_transition(
        order_id=order_id,
        actor=actor,
        idempotency_key=idempotency_key,
        contract_version=contract_version,
        action="deliver",
        apply=apply,
    )


@transaction.atomic
def change_store_delivery_date(
    *, order_id, actor, idempotency_key, delivery_date, contract_version=None
):
    """Move the delivery date. Stock comes from today's batches and the fee stays as placed."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint({"delivery_date": delivery_date})
    if _action_replay(order, "change_delivery_date", idempotency_key, fingerprint):
        return order
    _require_action(order, "change_delivery_date")
    if delivery_date < timezone.now().astimezone(VIETNAM).date():
        raise StoreOrderError("store_delivery_date_invalid")
    previous = order.delivery_date
    order.delivery_date = delivery_date
    order.save(update_fields=["delivery_date", "updated_at"])
    _record_action(
        order,
        "change_delivery_date",
        idempotency_key,
        fingerprint,
        actor,
        context=_jsonable({"from": previous, "to": delivery_date}),
    )
    return order


@transaction.atomic
def edit_store_order_note(
    *, order_id, actor, idempotency_key, admin_note, expected_updated_at, contract_version=None
):
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint(
        {"admin_note": admin_note, "expected_updated_at": expected_updated_at.isoformat()}
    )
    _require_current_admin(actor)
    if _action_replay(order, "edit_note", idempotency_key, fingerprint):
        return order
    _require_action(order, "edit_note")
    if order.updated_at != expected_updated_at:
        raise StoreOrderError("store_order_state_conflict")
    order.admin_note = admin_note
    order.save(update_fields=["admin_note", "updated_at"])
    _record_action(order, "edit_note", idempotency_key, fingerprint, actor)
    return order
