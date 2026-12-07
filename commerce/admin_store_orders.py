"""Admin quote, creation and receipt handling for Store orders."""

from datetime import time, timedelta
from functools import partial
from uuid import uuid4, uuid5

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from commerce.inventory import inventory_capacity, inventory_wire_quantity
from commerce.models import (
    HISTORICAL_ORDER_PRODUCT_STATUSES,
    MAX_STORE_ORDER_AMOUNT_VND,
    CatalogTreeLock,
    ProductStatus,
    StoreOrder,
    StoreOrderInitialStatus,
    StoreOrderLine,
    StoreOrderStatus,
    StorePaymentMethod,
    StorePaymentStatus,
)
from commerce.public_catalog import _public_product_filter
from commerce.sale_quantity import line_subtotal_vnd, price_basis_quantity
from commerce.shipping import active_shipping_area
from commerce.store_delivery import VIETNAM
from commerce.store_orders import (
    StoreOrderError,
    _active_membership_for_user,
    _address_for_checkout,
    _approve_store_order_atomic,
    _create_store_checkout,
    _lock_checkout_identity,
    _reference_code,
    _store_address_version,
    _store_line_snapshots,
    _store_products,
    calculate_store_quote,
    mark_payment_received,
    record_store_payment,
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
from memberships.models import MembershipPaymentSettings

CREATION_ACTION = AdminCreationReceipt.Action.STORE_ORDER
# From this Vietnam time, an order waiting for payment is delivered the next day at the earliest.
RECORDED_SAME_DAY_CUTOFF = time(23, 30)


def _buyer(payload):
    if "buyer_user_id" not in payload:
        return None
    user = User.objects.filter(pk=payload["buyer_user_id"]).first()
    if user is None:
        raise StoreOrderError("store_buyer_not_found")
    if not user.can_access_core():
        raise StoreOrderError("store_buyer_ineligible")
    return user


def _retail_payload(payload):
    return {
        **payload,
        "lines": [{**line, "use_quota": False} for line in payload["lines"]],
    }


def _historical_products(payload, *, lock=False):
    return _store_products(
        payload["lines"],
        eligible=Q(status__in=HISTORICAL_ORDER_PRODUCT_STATUSES),
        lock=lock,
        include_unavailable_ids=True,
    )


def _historical_quote(*, user, payload, products, lock=False):
    address, _, saved_address = _address_for_checkout(
        user, payload.get("guest"), lock=lock, admin=True, historical=True
    )
    delivery_date = payload["delivery_date"]
    if delivery_date >= timezone.now().astimezone(VIETNAM).date():
        raise StoreOrderError("store_delivery_date_invalid")
    line_values = []
    for item in payload["lines"]:
        product = products[item["product_id"]]
        validate_store_sale_line(item, product, historical=True)
        amount = line_subtotal_vnd(product.sale_mode, item["quantity"], item["unit_price_vnd"])
        line_values.append((item, product, amount))
    subtotal = sum(amount for _, _, amount in line_values)
    shipping_fee = payload["shipping_fee_vnd"]
    return {
        "address": address,
        "address_version": _store_address_version(saved_address, address),
        "line_values": line_values,
        "subtotal": subtotal,
        "shipping_fee": shipping_fee,
        "total": subtotal + shipping_fee,
        "delivery_date": delivery_date,
    }


def _preview(quote, lines):
    if quote["total"] > MAX_STORE_ORDER_AMOUNT_VND:
        raise StoreOrderError("store_order_amount_out_of_range")
    address = quote["address"]
    return {
        "delivery_date": quote["delivery_date"].isoformat(),
        "shipping_address": {
            "recipient_name": address["recipient_name_snapshot"],
            "phone_number": address["phone_e164_snapshot"],
            "province_code": address["province_code_snapshot"],
            "ward_code": address["ward_code_snapshot"],
            "address": address["address_snapshot"],
        },
        "shipping_address_version": quote["address_version"],
        "shipping_discount_reason": (
            "csa_companion_delivery" if quote.get("free_shipping") else None
        ),
        "subtotal_vnd": str(quote["subtotal"]),
        "shipping_fee_vnd": str(quote["shipping_fee"]),
        "total_vnd": str(quote["total"]),
        "lines": lines,
    }


def _preview_line(item, product, locale, unit_price, subtotal, available=None):
    line = {
        "product_id": str(item["product_id"]),
        "quantity": item["quantity"],
        "unit_price_vnd": str(unit_price),
        "subtotal_vnd": str(subtotal),
        "available_quantity": available,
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
    return line


def _retail_preview(quote, locale):
    return _preview(
        quote,
        [
            _preview_line(
                item,
                product,
                locale,
                product.retail_price_vnd,
                subtotal,
                inventory_wire_quantity(quote["inventory"].maximum(product.pk)),
            )
            for _, item, product, _, _, subtotal, _ in quote["line_values"]
        ],
    )


def _historical_preview(quote, locale):
    return _preview(
        quote,
        [
            _preview_line(item, product, locale, item["unit_price_vnd"], subtotal)
            for item, product, subtotal in quote["line_values"]
        ],
    )


def _recorded_delivered(payload):
    return payload["initial_status"] == StoreOrderInitialStatus.DELIVERED


def _recorded_products(payload, *, lock=False):
    # A discontinued Product can only appear on an order that is already delivered.
    eligible = (
        Q(status__in=HISTORICAL_ORDER_PRODUCT_STATUSES)
        if _recorded_delivered(payload)
        else _public_product_filter()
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
    local_now = now.astimezone(VIETNAM)
    first_day = max(local_now.date(), placed_at.astimezone(VIETNAM).date())
    if (
        payload["initial_status"] == StoreOrderInitialStatus.PAYMENT_PENDING
        and local_now.time() >= RECORDED_SAME_DAY_CUTOFF
    ):
        # Payment cannot be settled and goods delivered in the last half hour of the day.
        first_day += timedelta(days=1)
    if payload["delivery_date"] < first_day:
        raise StoreOrderError("store_delivery_date_invalid")


def _recorded_farm_rows(inventory, product, item, farm_names):
    """Farms that can fill this line, and the one the Backend would pick."""
    farm_ids = inventory.farms_by_product.get(product.pk, ())
    farm_id = item.get("farm_id")
    if farm_id is not None:
        if farm_id not in farm_ids:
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
    if not delivered:
        # Keep the frozen-membership restriction and the Membership -> Farm lock order.
        _active_membership_for_user(user, lock=lock, as_of=timezone.localdate())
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
    if area is None:
        area = active_shipping_area(
            province_code=address["province_code_snapshot"],
            ward_code=address["ward_code_snapshot"],
        )
    line_values = []
    for item in payload["lines"]:
        product = products[item["product_id"]]
        validate_store_sale_line(item, product, historical=delivered)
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
                "subtotal": None
                if unit_price is None
                else line_subtotal_vnd(product.sale_mode, item["quantity"], unit_price),
                "farms": farms,
                "suggested_farm_id": suggested_farm_id,
            }
        )
    suggested_fee = area.shipping_fee_vnd if area is not None else None
    shipping_fee = payload.get("shipping_fee_vnd", suggested_fee)
    amounts = [row["subtotal"] for row in line_values]
    subtotal = None if None in amounts else sum(amounts)
    total = None if subtotal is None or shipping_fee is None else subtotal + shipping_fee
    if any(value is not None and value > MAX_STORE_ORDER_AMOUNT_VND for value in (subtotal, total)):
        raise StoreOrderError("store_order_amount_out_of_range")
    if total == 0 and payload["initial_status"] == StoreOrderInitialStatus.PAYMENT_PENDING:
        raise StoreOrderError("store_payment_pending_requires_total")
    # All locks have been taken; decide the dates against the clock now.
    _check_recorded_dates(payload, now=timezone.now())
    return {
        "address": address,
        "address_version": _store_address_version(saved_address, address),
        "line_values": line_values,
        "subtotal": subtotal,
        "shipping_fee": shipping_fee,
        "suggested_shipping_fee": suggested_fee,
        "total": total,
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
        "payment_method": payload.get("payment_method", StorePaymentMethod.BANK_TRANSFER),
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
        "shipping_fee_vnd": money(quote["shipping_fee"]),
        "total_vnd": money(quote["total"]),
        "lines": lines,
    }
    if not core:
        preview["suggested_shipping_fee_vnd"] = money(quote["suggested_shipping_fee"])
    return preview


def _confirmation(actor, intent, preview):
    material = request_fingerprint({"actor_id": actor.pk, "intent": intent, "quote": preview})
    return salted_hmac(
        "commerce.admin-store-confirmation", material, algorithm="sha256"
    ).hexdigest()


def admin_store_order_farm_options(*, payload):
    """Farms whose batches selling today can fill each line, before the rest of the order.

    Stock does not depend on the buyer or the delivery date: Core sells from today's batches.
    """
    products = _store_products(
        payload["lines"],
        eligible=_public_product_filter(),
        lock=False,
        include_unavailable_ids=True,
    )
    for item in payload["lines"]:
        validate_store_sale_line(item, products[item["product_id"]], historical=False)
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
            }
        )
    return {"lines": lines}


def quote_admin_store_order(*, actor, payload):
    user = _buyer(payload)
    snapshot_locale = payload["locale"] if payload.get("include_line_snapshot") else None
    if payload["kind"] == "recorded":
        quote = _recorded_quote(user=user, payload=payload, products=_recorded_products(payload))
        return {
            **_recorded_preview(quote, payload),
            "confirmation": _confirmation(
                actor, payload, _recorded_preview(quote, payload, core=True)
            ),
        }
    if payload["kind"] == "historical":
        quote = _historical_quote(
            user=user, payload=payload, products=_historical_products(payload)
        )
        preview = _historical_preview(quote, snapshot_locale)
    else:
        quote = calculate_store_quote(
            user=user, payload=_retail_payload(payload), admin_actor=actor
        )
        preview = _retail_preview(quote, snapshot_locale)
    return {**preview, "confirmation": _confirmation(actor, payload, preview)}


def _confirm_quote(preview, *, actor, intent, confirmation):
    if not constant_time_compare(confirmation, _confirmation(actor, intent, preview)):
        raise StoreOrderError("store_requote_required", context={"reason": "confirmation_changed"})


def _record_historical_order(*, user, payload, receipt, quote):
    order = StoreOrder.objects.create(
        reference_code=_reference_code(),
        buyer_user=user,
        admin_creation_receipt=receipt,
        is_historical=True,
        create_idempotency_key=receipt.key,
        request_fingerprint=receipt.request_fingerprint,
        locale=payload["locale"],
        **quote["address"],
        workflow_version=2,
        status=StoreOrderStatus.DELIVERED,
        payment_status=StorePaymentStatus.RECEIVED
        if quote["total"]
        else StorePaymentStatus.NOT_REQUIRED,
        subtotal_vnd=quote["subtotal"],
        shipping_fee_vnd=quote["shipping_fee"],
        total_vnd=quote["total"],
        delivery_date=quote["delivery_date"],
    )
    StoreOrderLine.objects.bulk_create(
        [
            StoreOrderLine(
                order=order,
                product=product,
                position=position,
                **_store_line_snapshots(product, payload["locale"]),
                unit_price_vnd_snapshot=item["unit_price_vnd"],
                quantity=item["quantity"],
                cash_quantity=item["quantity"],
                cash_subtotal_vnd=subtotal,
            )
            for position, (item, product, subtotal) in enumerate(quote["line_values"])
        ]
    )
    return order


def _recorded_payment_settings(quote, payload):
    if _recorded_delivered(payload) or not quote["total"]:
        return None
    settings = MembershipPaymentSettings.objects.select_for_update().filter(key="default").first()
    if settings is None or not settings.direct_transfer_enabled:
        raise StoreOrderError("store_payment_unavailable")
    return settings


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
                cash_quantity=row["item"]["quantity"],
                cash_subtotal_vnd=row["subtotal"],
            )
            for position, row in enumerate(quote["line_values"])
        ]
    )


def _record_recorded_order(*, actor, user, payload, receipt, quote, payment):
    """Create the order at its chosen starting status, then follow the usual lifecycle."""
    if quote["total"] is None:
        raise StoreOrderError("store_order_invalid")
    status = payload["initial_status"]
    placed_at = payload["placed_at"]
    total = quote["total"]
    common = {
        "reference_code": _reference_code(),
        "buyer_user": user,
        "admin_creation_receipt": receipt,
        "create_idempotency_key": receipt.key,
        "request_fingerprint": receipt.request_fingerprint,
        "locale": payload["locale"],
        **quote["address"],
        "workflow_version": 2,
        "subtotal_vnd": quote["subtotal"],
        "shipping_fee_vnd": quote["shipping_fee"],
        "total_vnd": total,
        "delivery_date": quote["delivery_date"],
        "placed_at": placed_at,
        "admin_initial_status": status,
        "admin_note": payload["admin_note"],
        "approved_at": placed_at,
        "payment_status": StorePaymentStatus.UNCONFIRMED
        if total
        else StorePaymentStatus.NOT_REQUIRED,
    }
    if status == StoreOrderInitialStatus.DELIVERED:
        order = StoreOrder(
            **common
            | {
                "status": StoreOrderStatus.DELIVERED,
                "approved_by": actor,
                "delivered_at": payload["delivered_at"],
                "delivered_by": actor,
                "payment_method": payload["payment_method"],
            }
        )
        if total:
            mark_payment_received(order, actor=actor, at=placed_at)
        order.save(force_insert=True)
        _create_recorded_lines(order, payload, quote)
        return order
    order = StoreOrder.objects.create(
        **common
        | {
            "status": StoreOrderStatus.PENDING_REVIEW,
            "bank_bin_snapshot": payment.bank_bin if payment else "",
            "bank_name_snapshot": payment.bank_name if payment else "",
            "account_number_snapshot": payment.account_number if payment else "",
            "account_name_snapshot": payment.account_name if payment else "",
            "payment_config_version": payment.version if payment else None,
            "transfer_content": _reference_code() if payment else None,
        }
    )
    lines = _create_recorded_lines(order, payload, quote)
    sources = [
        {"line_id": line.pk, "farm_id": row["item"]["farm_id"]}
        for line, row in zip(lines, quote["line_values"], strict=True)
    ]
    # Approval takes the stock and leaves the order waiting for payment (or delivery
    # when nothing is due); it never gives a recorded order a deadline.
    _approve_store_order_atomic(
        order_id=order.pk,
        actor=actor,
        idempotency_key=uuid5(order.pk, "recorded:approve"),
        allocations=None,
        sources=sources,
    )
    if status == StoreOrderInitialStatus.PENDING_DELIVERY and total:
        record_store_payment(
            order_id=order.pk,
            actor=actor,
            idempotency_key=uuid5(order.pk, "recorded:payment"),
        )
        order.refresh_from_db()
        order.payment_received_at = placed_at
        order.save(update_fields=["payment_received_at", "updated_at"])
    order.refresh_from_db()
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
        if field not in {"confirmation", "idempotency_key"}
    }
    confirm = partial(
        _confirm_quote, actor=actor, intent=intent, confirmation=payload["confirmation"]
    )
    snapshot_locale = intent["locale"] if intent.get("include_line_snapshot") else None
    receipt_claimed = False

    def claim_receipt():
        nonlocal receipt_claimed
        receipt, receipt_claimed = claim_creation_receipt(
            actor=actor, action=CREATION_ACTION, key=key, fingerprint=fingerprint
        )
        return receipt, receipt_claimed

    def accept_new_quote(quote):
        confirm(_retail_preview(quote, snapshot_locale))

    try:
        if intent["kind"] == "recorded":
            CatalogTreeLock.objects.select_for_update().get(pk=1)
            products = _recorded_products(intent, lock=True)
            if receipt := find_receipt():
                return receipt, False
            user = _buyer(intent)
            _lock_checkout_identity(user, actor=actor)
            quote = _recorded_quote(user=user, payload=intent, products=products, lock=True)
            confirm(_recorded_preview(quote, intent, core=True))
            payment = _recorded_payment_settings(quote, intent)
            receipt, created = claim_receipt()
            if not created:
                return receipt, False
            # Claiming the receipt may have waited past midnight or the cutoff.
            _check_recorded_dates(intent, now=timezone.now())
            order = _record_recorded_order(
                actor=actor,
                user=user,
                payload=intent,
                receipt=receipt,
                quote=quote,
                payment=payment,
            )
        elif intent["kind"] == "historical":
            products = _historical_products(intent, lock=True)
            if receipt := find_receipt():
                return receipt, False
            user = _buyer(intent)
            _lock_checkout_identity(user, actor=actor)
            quote = _historical_quote(user=user, payload=intent, products=products, lock=True)
            confirm(_historical_preview(quote, snapshot_locale))
            # Both kinds finish taking address and other domain locks before
            # claiming the same actor/key slot.
            receipt, created = claim_receipt()
            if not created:
                return receipt, False
            order = _record_historical_order(
                user=user, payload=intent, receipt=receipt, quote=quote
            )
        else:
            CatalogTreeLock.objects.select_for_update().get(pk=1)
            if receipt := find_receipt():
                return receipt, False
            order, _, created = _create_store_checkout(
                user=_buyer(intent),
                payload=_retail_payload(intent),
                key=uuid4(),
                fingerprint=fingerprint,
                admin_actor=actor,
                claim_admin_receipt=claim_receipt,
                confirm_admin_quote=accept_new_quote,
            )
            receipt = order.admin_creation_receipt
            if not created:
                return receipt, False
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
