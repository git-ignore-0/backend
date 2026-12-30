"""Admin quote, creation and receipt handling for Store orders."""

from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from commerce.catalog_filters import public_product_filter
from commerce.coins import coin_balance
from commerce.guest_contacts import save_from_order
from commerce.inventory import inventory_capacity, inventory_wire_quantity
from commerce.models import (
    HISTORICAL_ORDER_PRODUCT_STATUSES,
    MAX_STORE_ORDER_AMOUNT_VND,
    CatalogTreeLock,
    ProductStatus,
    StoreOrder,
    StoreOrderInitialStatus,
    StoreOrderLine,
    StoreOrderSource,
    StoreOrderStatus,
    StorePaymentStatus,
    StoreQuotaReservation,
    StoreStockReservation,
)
from commerce.order_coins import spend_order_coins
from commerce.sale_quantity import line_subtotal_vnd, price_basis_quantity
from commerce.store_delivery import VIETNAM
from commerce.store_orders import (
    StoreOrderError,
    _active_membership_for_user,
    _address_for_checkout,
    _lock_checkout_identity,
    _reference_code,
    _store_address_version,
    _store_line_snapshots,
    _store_products,
    allocate_quota,
    delivered_status,
    mark_paid_with_coins,
    request_fingerprint,
    validate_store_sale_line,
)
from content.creation_receipts import (
    CreationIdempotencyConflict,
    claim_creation_receipt,
    find_creation_receipt,
)
from content.models import AdminCreationReceipt
from farms.models import Farm, FarmProduct
from identity.models import User
from memberships.coupons import CouponError, store_coupon_quote
from memberships.services import quota_availability_rows
from memberships.voucher_usage import consume_coupon

CREATION_ACTION = AdminCreationReceipt.Action.STORE_ORDER


def _buyer(payload):
    if "buyer_user_id" not in payload:
        return None
    user = User.objects.filter(pk=payload["buyer_user_id"]).first()
    if user is None:
        raise StoreOrderError("store_buyer_not_found")
    if not user.can_access_core():
        raise StoreOrderError("store_buyer_ineligible")
    return user


def _recorded_delivered(payload):
    return payload["initial_status"] == StoreOrderInitialStatus.DELIVERED


def _recorded_products(payload, *, lock=False):
    # A discontinued Product can only appear on an order that is already delivered.
    eligible = (
        Q(status__in=HISTORICAL_ORDER_PRODUCT_STATUSES)
        if _recorded_delivered(payload)
        else public_product_filter()
    )
    return _store_products(
        payload["lines"], eligible=eligible, lock=lock, include_unavailable_ids=True
    )


def _check_recorded_dates(payload, *, now):
    placed_at = payload["placed_at"]
    if placed_at > now:
        raise StoreOrderError("store_placed_at_invalid")
    if _recorded_delivered(payload):
        if not placed_at <= payload["delivered_at"] <= now:
            raise StoreOrderError("store_delivered_at_invalid")
        return
    # The order may be placed in the past, but it is still waiting to be delivered.
    first_day = max(now.astimezone(VIETNAM).date(), placed_at.astimezone(VIETNAM).date())
    if payload["delivery_date"] < first_day:
        raise StoreOrderError("store_delivery_date_invalid")


def _check_recorded_farm(inventory, product, item):
    """The chosen Farm, if any, can fill the line from its stock selling today."""
    farm_id = item.get("farm_id")
    if farm_id is not None:
        if farm_id not in inventory.farms_by_product.get(product.pk, ()):
            # A Farm that offers the Product but has no stock left is a stock problem.
            offered = FarmProduct.objects.filter(
                product=product, farm_id=farm_id, removed_at__isnull=True, farm__is_active=True
            ).exists()
            if offered:
                raise StoreOrderError(
                    "store_stock_changed",
                    context={"product_id": str(product.pk), "available_quantity": 0},
                )
            raise StoreOrderError(
                "store_farm_invalid",
                context={"product_id": str(product.pk), "farm_id": str(farm_id)},
            )
        remaining = inventory.remaining(product.pk, farm_id)
        if remaining < item["quantity"]:
            raise StoreOrderError(
                "store_stock_changed",
                context={
                    "product_id": str(product.pk),
                    "available_quantity": inventory_wire_quantity(remaining),
                },
            )


def _recorded_farm_rows(inventory, product, item, farm_names):
    """Farms that can fill this line, and the one the Backend would pick."""
    _check_recorded_farm(inventory, product, item)
    farm_id = item.get("farm_id")
    farm_ids = inventory.farms_by_product.get(product.pk, ())
    rows = [
        {
            "farm_id": str(candidate),
            "farm_name": farm_names[candidate],
            "available_quantity": inventory_wire_quantity(
                inventory.remaining(product.pk, candidate)
            ),
        }
        for candidate in farm_ids
    ]
    suggested = inventory.choose_farm(product.pk, item["quantity"], preferred_farm_id=farm_id)
    return rows, str(suggested) if suggested is not None else None


def _member_quota_groups(membership, products, *, as_of):
    """Quota groups of these Products that the buyer's package grants, spent or not."""
    if membership is None:
        return set()
    group_ids = {product.csa_quota_group_id for product in products.values()} - {None}
    if not group_ids:
        return set()
    rows = quota_availability_rows(
        membership, product_ids=group_ids, as_of=as_of, project_missing=True
    )
    return {row.product_snapshot.product_id for row, *_ in rows}


def _recorded_quote(*, user, payload, products, lock=False):
    delivered = _recorded_delivered(payload)
    address, area, saved_address = _address_for_checkout(
        user,
        payload.get("guest"),
        lock=lock,
        lock_shipping=lock,
        admin=True,
    )
    inventory = None
    farm_names = {}
    membership = None
    membership_day = timezone.localdate()
    if not delivered:
        # Keep the frozen-membership restriction and the Membership -> Farm lock order.
        membership = _active_membership_for_user(user, lock=lock, as_of=membership_day)
        if lock:
            offers = list(
                FarmProduct.objects.select_for_update()
                .filter(product_id__in=products)
                .order_by("pk")
            )
            list(
                Farm.objects.select_for_update()
                .filter(pk__in=[offer.farm_id for offer in offers])
                .order_by("pk")
            )
        inventory = inventory_capacity(products, now=timezone.now())
        name_field = "name_vi" if payload["locale"] == "vi" else "name_en"
        farm_names = dict(
            Farm.objects.filter(
                pk__in={farm for farms in inventory.farms_by_product.values() for farm in farms}
            ).values_list("pk", name_field)
        )
    # Quota rows are locked last, after the Farms.
    allocations = allocate_quota(
        membership, payload["lines"], products, lock=lock, as_of=membership_day
    )
    quota_groups = (
        _member_quota_groups(membership, products, as_of=membership_day)
        if any("use_quota" in item for item in payload["lines"])
        else set()
    )
    line_values = []
    for item, (quota_quantity, reservations) in zip(payload["lines"], allocations, strict=True):
        product = products[item["product_id"]]
        validate_store_sale_line(item, product, delivered=delivered)
        suggested_price = (
            product.retail_price_vnd if product.status == ProductStatus.ACTIVE else None
        )
        unit_price = item.get("unit_price_vnd", suggested_price)
        farms, suggested_farm_id = (
            _recorded_farm_rows(inventory, product, item, farm_names)
            if inventory is not None
            else ([], None)
        )
        line_values.append(
            {
                "item": item,
                "product": product,
                "unit_price": unit_price,
                "suggested_price": suggested_price,
                "quota_eligible": product.csa_quota_group_id in quota_groups,
                "quota_quantity": quota_quantity,
                "quota_units": quota_quantity * product.csa_quota_cost,
                "cash_quantity": item["quantity"] - quota_quantity,
                "reservations": reservations,
                "subtotal": None
                if unit_price is None
                else line_subtotal_vnd(
                    product.sale_mode, item["quantity"] - quota_quantity, unit_price
                ),
                "farms": farms,
                "suggested_farm_id": suggested_farm_id,
            }
        )
    suggested_fee = area.shipping_fee_vnd
    shipping_fee = payload.get("shipping_fee_vnd", suggested_fee)
    amounts = [row["subtotal"] for row in line_values]
    subtotal = None if None in amounts else sum(amounts)
    # The code row is locked last, after every catalog, identity, quota and stock row.
    coupon, coupon_snapshot, discount = None, None, 0
    if payload.get("coupon_code") is not None and subtotal is not None:
        try:
            coupon, coupon_snapshot, discount = store_coupon_quote(
                code=payload["coupon_code"], user=user, subtotal_vnd=subtotal, lock=lock
            )
        except CouponError as error:
            raise StoreOrderError(error.code) from error
    total = None if subtotal is None or shipping_fee is None else subtotal - discount + shipping_fee
    if any(value is not None and value > MAX_STORE_ORDER_AMOUNT_VND for value in (subtotal, total)):
        raise StoreOrderError("store_order_amount_out_of_range")
    if any(item.get("use_quota") for item in payload["lines"]) and (
        membership_day != timezone.localdate()
    ):
        raise StoreOrderError("store_requote_required", context={"reason": "quota_changed"})
    # All locks have been taken; decide the dates against the clock now.
    _check_recorded_dates(payload, now=timezone.now())
    coins_used = 0
    if payload.get("use_coins"):
        coins_used = None if total is None else min(coin_balance(user), total)
    return {
        "address": address,
        "address_version": _store_address_version(saved_address, address),
        "line_values": line_values,
        "subtotal": subtotal,
        "coupon": coupon,
        "coupon_snapshot": coupon_snapshot,
        "discount": discount,
        "shipping_fee": shipping_fee,
        "suggested_shipping_fee": suggested_fee,
        "total": total,
        "coins_used": coins_used,
        "delivery_date": payload["delivery_date"],
    }


def _recorded_preview(quote, payload, *, core=False):
    """The confirmed part is the core; suggestions and live stock are advisory."""
    locale = payload["locale"] if payload.get("include_line_snapshot") else None

    def money(value):
        return None if value is None else str(value)

    lines = []
    for row in quote["line_values"]:
        item, product = row["item"], row["product"]
        line = {
            "product_id": str(item["product_id"]),
            "quantity": item["quantity"],
            "unit_price_vnd": money(row["unit_price"]),
            "subtotal_vnd": money(row["subtotal"]),
        }
        if "sale_mode" in item:
            line.update(
                sale_mode=product.sale_mode,
                price_basis_quantity=price_basis_quantity(product.sale_mode),
            )
        if locale is not None:
            snapshot = _store_line_snapshots(product, locale)
            line.update(
                name=snapshot["name_snapshot"],
                sku=snapshot["sku_snapshot"],
                unit_size=str(snapshot["unit_size_snapshot"]),
                unit_label=snapshot["unit_label_snapshot"],
            )
        if "use_quota" in item:
            line.update(quota_quantity=row["quota_quantity"], quota_units=float(row["quota_units"]))
            if not core:
                line["quota_eligible"] = row["quota_eligible"]
        if not core:
            line.update(
                farm_id=str(item["farm_id"]) if "farm_id" in item else None,
                farms=row["farms"],
                suggested_farm_id=row["suggested_farm_id"],
                suggested_unit_price_vnd=money(row["suggested_price"]),
            )
        lines.append(line)
    address = quote["address"]
    delivered = _recorded_delivered(payload)
    preview = {
        "initial_status": payload["initial_status"],
        "placed_at": payload["placed_at"].astimezone(VIETNAM).isoformat(),
        "delivered_at": payload["delivered_at"].astimezone(VIETNAM).isoformat()
        if delivered
        else None,
        "delivery_date": quote["delivery_date"].isoformat(),
        "shipping_address": {
            "recipient_name": address["recipient_name_snapshot"],
            "phone_number": address["phone_e164_snapshot"],
            "province_code": address["province_code_snapshot"],
            "ward_code": address["ward_code_snapshot"],
            "address": address["address_snapshot"],
        },
        "shipping_address_version": quote["address_version"],
        "shipping_discount_reason": None,
        "subtotal_vnd": money(quote["subtotal"]),
        "coupon": quote["coupon_snapshot"],
        "discount_amount_vnd": money(quote["discount"]),
        "shipping_fee_vnd": money(quote["shipping_fee"]),
        "total_vnd": money(quote["total"]),
        "lines": lines,
    }
    if "use_coins" in payload:
        preview["coins_used"] = money(quote["coins_used"])
    if not core:
        preview["suggested_shipping_fee_vnd"] = money(quote["suggested_shipping_fee"])
    return preview


def _confirmation(actor, intent, preview):
    material = request_fingerprint({"actor_id": actor.pk, "intent": intent, "quote": preview})
    return salted_hmac(
        "commerce.admin-store-confirmation", material, algorithm="sha256"
    ).hexdigest()


def _draft_quota(payload, products):
    """Points for the lines that ask about them; what cannot be paid in points is just cash."""
    if not any("use_quota" in item for item in payload["lines"]):
        return {}
    today = timezone.localdate()
    buyer = _buyer(payload)
    try:
        membership = _active_membership_for_user(buyer, as_of=today)
    except StoreOrderError as error:
        if error.code != "store_membership_frozen":
            raise
        membership = None  # Only the points are unavailable here; the quote still refuses.
    groups = _member_quota_groups(membership, products, as_of=today)
    requested = [
        {
            **item,
            "use_quota": item.get("use_quota", False)
            and products[item["product_id"]].csa_quota_group_id in groups,
        }
        for item in payload["lines"]
    ]
    allocations = allocate_quota(membership, requested, products, lock=False, as_of=today)
    fields = {}
    for item, (quota_quantity, _) in zip(payload["lines"], allocations, strict=True):
        if "use_quota" in item:
            product = products[item["product_id"]]
            fields[item["product_id"]] = {
                "quota_eligible": product.csa_quota_group_id in groups,
                "quota_quantity": quota_quantity,
                "quota_units": float(quota_quantity * product.csa_quota_cost),
            }
    return fields


def admin_store_order_farm_options(*, payload):
    """Farms whose batches selling today can fill each line, before the rest of the order.

    Stock does not depend on the buyer or the delivery date: Core sells from today's batches.
    Only the CSA points, reported for lines sending ``use_quota``, depend on the buyer.
    """
    products = _store_products(
        payload["lines"],
        eligible=public_product_filter(),
        lock=False,
        include_unavailable_ids=True,
    )
    for item in payload["lines"]:
        validate_store_sale_line({**item, "use_quota": False}, products[item["product_id"]])
    quota = _draft_quota(payload, products)
    inventory = inventory_capacity(products, now=timezone.now())
    name_field = "name_vi" if payload["locale"] == "vi" else "name_en"
    farm_names = dict(
        Farm.objects.filter(
            pk__in={farm for farms in inventory.farms_by_product.values() for farm in farms}
        ).values_list("pk", name_field)
    )
    lines = []
    for item in payload["lines"]:
        farms, suggested_farm_id = _recorded_farm_rows(
            inventory, products[item["product_id"]], item, farm_names
        )
        lines.append(
            {
                "product_id": str(item["product_id"]),
                "farms": farms,
                "suggested_farm_id": suggested_farm_id,
                **quota.get(item["product_id"], {}),
            }
        )
    return {"lines": lines}


def quote_admin_store_order(*, actor, payload):
    quote = _recorded_quote(
        user=_buyer(payload), payload=payload, products=_recorded_products(payload)
    )
    return {
        **_recorded_preview(quote, payload),
        "confirmation": _confirmation(actor, payload, _recorded_preview(quote, payload, core=True)),
    }


def _confirm_quote(preview, *, actor, intent, confirmation):
    if not constant_time_compare(confirmation, _confirmation(actor, intent, preview)):
        raise StoreOrderError("store_requote_required", context={"reason": "confirmation_changed"})


def _line_quota_fields(row):
    """A line that asked for points keeps its group and cost, as a checkout line does."""
    if not row["item"].get("use_quota"):
        return {}
    product = row["product"]
    return {
        "quota_group_id": product.csa_quota_group_id,
        "quota_cost_snapshot": product.csa_quota_cost,
        "quota_units": row["quota_units"],
    }


def _create_recorded_lines(order, payload, quote):
    return StoreOrderLine.objects.bulk_create(
        [
            StoreOrderLine(
                order=order,
                product=row["product"],
                position=position,
                **_store_line_snapshots(row["product"], payload["locale"]),
                unit_price_vnd_snapshot=row["unit_price"],
                quantity=row["item"]["quantity"],
                **_line_quota_fields(row),
                quota_quantity=row["quota_quantity"],
                cash_quantity=row["cash_quantity"],
                cash_subtotal_vnd=row["subtotal"],
                ordered_quantity=row["item"]["quantity"],
                ordered_quota_quantity=row["quota_quantity"],
                ordered_cash_quantity=row["cash_quantity"],
                ordered_cash_subtotal_vnd=row["subtotal"],
            )
            for position, row in enumerate(quote["line_values"])
        ]
    )


def _record_recorded_order(*, actor, user, payload, receipt, quote, products):
    """Create the order at its chosen starting status, then follow the usual lifecycle.

    The Admin confirms the order by creating it: a preparing order holds its stock on
    the chosen Farms; a delivered one never touches stock and waits for its payment.
    """
    if quote["total"] is None:
        raise StoreOrderError("store_order_invalid")
    status = payload["initial_status"]
    placed_at = payload["placed_at"]
    total = quote["total"]
    order = StoreOrder(
        source=StoreOrderSource.ADMIN,
        reference_code=_reference_code(),
        buyer_user=user,
        admin_creation_receipt=receipt,
        create_idempotency_key=receipt.key,
        request_fingerprint=receipt.request_fingerprint,
        locale=payload["locale"],
        **quote["address"],
        subtotal_vnd=quote["subtotal"],
        coupon=quote["coupon"],
        coupon_snapshot=quote["coupon_snapshot"],
        discount_amount_vnd=quote["discount"],
        ordered_discount_amount_vnd=quote["discount"],
        shipping_fee_vnd=quote["shipping_fee"],
        total_vnd=total,
        ordered_subtotal_vnd=quote["subtotal"],
        ordered_total_vnd=total,
        coins_used=quote["coins_used"],
        delivery_date=quote["delivery_date"],
        placed_at=placed_at,
        admin_initial_status=status,
        admin_note=payload["admin_note"],
        customer_note=payload.get("customer_note", ""),
        payment_status=StorePaymentStatus.UNCONFIRMED if total else StorePaymentStatus.NOT_REQUIRED,
    )
    if status == StoreOrderInitialStatus.DELIVERED:
        order.delivered_at = payload["delivered_at"]
        order.delivered_by = actor
        if order.coins_used and not order.amount_due_vnd:
            mark_paid_with_coins(order, timezone.now())
        order.status = delivered_status(order)
        order.save(force_insert=True)
        _create_recorded_lines(order, payload, quote)
        return order
    order.status = StoreOrderStatus.PREPARING
    order.confirmed_at = placed_at
    order.confirmed_by = actor
    order.save(force_insert=True)
    lines = _create_recorded_lines(order, payload, quote)
    if quote["coupon"]:
        try:
            consume_coupon(coupon=quote["coupon"], user=user, store_order=order)
        except CouponError as error:
            raise StoreOrderError(error.code) from error
    # The receipt claim may have waited: check the chosen Farms against stock now.
    inventory = inventory_capacity(products, now=timezone.now())
    for row in quote["line_values"]:
        _check_recorded_farm(inventory, row["product"], row["item"])
    StoreQuotaReservation.objects.bulk_create(
        [
            StoreQuotaReservation(line=line, cycle_quota=quota, units=units)
            for line, row in zip(lines, quote["line_values"], strict=True)
            for quota, units in row["reservations"]
        ]
    )
    StoreStockReservation.objects.bulk_create(
        [
            StoreStockReservation(
                line=line,
                product=row["product"],
                farm_id=row["item"]["farm_id"],
                quantity=line.quantity,
            )
            for line, row in zip(lines, quote["line_values"], strict=True)
        ]
    )
    return order


def _existing_receipt(*, actor, key, fingerprint):
    receipt = find_creation_receipt(actor=actor, action=CREATION_ACTION, key=key)
    if receipt is not None:
        if receipt.resource_id is None:
            raise StoreOrderError("store_creation_closed")
        if receipt.request_fingerprint != fingerprint:
            raise StoreOrderError("store_idempotency_conflict")
    return receipt


def close_admin_store_order_creation(*, actor, idempotency_key):
    # The unique actor/action/key arbitrates against an in-flight create. A
    # committed receipt without a resource reserves the key against late writes.
    receipt, _ = AdminCreationReceipt.objects.get_or_create(
        actor=actor,
        action=CREATION_ACTION,
        key=idempotency_key,
        defaults={"request_fingerprint": request_fingerprint({"closed": True})},
    )
    return receipt


@transaction.atomic
def create_admin_store_order(*, actor, payload):
    key = payload["idempotency_key"]
    fingerprint = request_fingerprint(payload)
    find_receipt = partial(_existing_receipt, actor=actor, key=key, fingerprint=fingerprint)
    if receipt := find_receipt():
        return receipt, False

    intent = {
        field: value
        for field, value in payload.items()
        if field not in {"confirmation", "idempotency_key", "save_guest_contact"}
    }
    confirm = partial(
        _confirm_quote, actor=actor, intent=intent, confirmation=payload["confirmation"]
    )
    receipt_claimed = False

    def claim_receipt():
        nonlocal receipt_claimed
        receipt, receipt_claimed = claim_creation_receipt(
            actor=actor, action=CREATION_ACTION, key=key, fingerprint=fingerprint
        )
        return receipt, receipt_claimed

    try:
        CatalogTreeLock.objects.select_for_update().get(pk=1)
        products = _recorded_products(intent, lock=True)
        if receipt := find_receipt():
            return receipt, False
        user = _buyer(intent)
        _lock_checkout_identity(user, actor=actor)
        quote = _recorded_quote(user=user, payload=intent, products=products, lock=True)
        confirm(_recorded_preview(quote, intent, core=True))
        receipt, created = claim_receipt()
        if not created:
            return receipt, False
        # Claiming the receipt may have waited past midnight.
        _check_recorded_dates(intent, now=timezone.now())
        order = _record_recorded_order(
            actor=actor,
            user=user,
            payload=intent,
            receipt=receipt,
            quote=quote,
            products=products,
        )
        if payload.get("save_guest_contact"):
            save_from_order(quote["address"])
        if not spend_order_coins(order, actor=actor):
            raise StoreOrderError("store_requote_required", context={"reason": "coins_changed"})
    except CreationIdempotencyConflict as error:
        find_receipt()  # A concurrent close has the same unique slot.
        raise StoreOrderError("store_idempotency_conflict") from error
    except User.DoesNotExist as error:
        raise StoreOrderError("store_buyer_not_found") from error
    except StoreOrderError:
        # Before claiming the key, a concurrent writer may have committed a receipt.
        # Our own provisional receipt will roll back with the rejected order.
        if not receipt_claimed and (receipt := find_receipt()):
            return receipt, False
        raise

    receipt.resource_id = order.pk
    receipt.save(update_fields=["resource_id"])
    return receipt, True
