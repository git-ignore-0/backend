"""Admin quote, creation and receipt handling for Store orders."""

from datetime import UTC
from functools import partial
from uuid import uuid4

from django.db import DatabaseError, connection, transaction
from django.utils.crypto import constant_time_compare, salted_hmac

from commerce.contract import sale_configuration_fingerprint
from commerce.inventory import inventory_wire_quantity
from commerce.models import (
    CatalogTreeLock,
    StoreOrder,
    StoreOrderLine,
    StoreOrderStatus,
    StorePaymentStatus,
)
from commerce.sale_quantity import price_basis_quantity
from commerce.store_orders import (
    StoreOrderError,
    _approve_locked_store_order,
    _create_store_checkout,
    _deliver_locked_store_order,
    _record_locked_store_payment,
    _reference_code,
    _store_line_snapshots,
    _store_unit_price,
    calculate_store_quote,
    request_fingerprint,
)
from content.creation_receipts import (
    CreationIdempotencyConflict,
    claim_creation_receipt,
    find_creation_receipt,
)
from content.models import AdminCreationReceipt
from farms.models import Farm
from identity.models import User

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


def _retail_payload(payload):
    return {
        **payload,
        "lines": [{**line, "use_quota": False} for line in payload["lines"]],
    }


def _preview(quote, lines):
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


def _order_preview(quote, intent):
    unified = "ordered_at" in intent
    locale = intent["locale"] if unified or intent.get("include_line_snapshot") else None
    inventory = quote["inventory"]
    farm_names = {}
    if unified and inventory is not None:
        candidate_ids = {
            farm_id for farms in inventory.farms_by_product.values() for farm_id in farms
        }
        farm_names = dict(
            Farm.objects.filter(pk__in=candidate_ids, is_active=True).values_list(
                "pk", "name_vi" if locale == "vi" else "name_en"
            )
        )
    lines = []
    for _, item, product, _, _, subtotal, _ in quote["line_values"]:
        line = _preview_line(
            item,
            product,
            locale,
            _store_unit_price(item, product),
            subtotal,
            inventory_wire_quantity(inventory.maximum(product.pk))
            if not unified and inventory is not None
            else None,
        )
        if unified:
            farm_id = item.get("farm_id") or quote["assignments"].get(product.pk)
            line.update(
                farm_id=str(farm_id) if farm_id is not None else None,
                default_unit_price_vnd=str(product.retail_price_vnd),
                sale_configuration_fingerprint=sale_configuration_fingerprint(product),
            )
            line["source_candidates"] = (
                [
                    {
                        "farm_id": str(candidate),
                        "farm_name": farm_names[candidate],
                        "available_quantity": inventory_wire_quantity(
                            inventory.remaining(product.pk, candidate)
                        ),
                    }
                    for candidate in inventory.farms_by_product.get(product.pk, ())
                    if candidate in farm_names
                ]
                if inventory is not None
                else []
            )
            if inventory is not None and farm_id not in farm_names:
                if "farm_id" in item:
                    raise StoreOrderError(
                        "store_stock_changed",
                        context={"product_id": str(product.pk), "available_quantity": 0},
                    )
                line["farm_id"] = None
            if inventory is not None:
                line["available_quantity"] = max(
                    (candidate["available_quantity"] for candidate in line["source_candidates"]),
                    default=0,
                )
        lines.append(line)
    preview = _preview(quote, lines)
    if unified:
        default_fee = quote["default_shipping_fee"]
        preview.update(
            ordered_at=intent["ordered_at"].astimezone(UTC).isoformat(),
            initial_status=intent["initial_status"],
            inventory_managed=intent["inventory_managed"],
            default_shipping_fee_vnd=str(default_fee) if default_fee is not None else None,
        )
    return preview


def _confirmation(actor, intent, preview):
    if "ordered_at" in intent:
        # Capacity is checked under locks during approval. Bind the exact Farm,
        # configuration and snapshots, allowing unrelated stock changes.
        preview = {
            **preview,
            "lines": [
                {
                    key: value
                    for key, value in line.items()
                    if key not in {"available_quantity", "source_candidates"}
                }
                for line in preview["lines"]
            ],
        }
    material = request_fingerprint({"actor_id": actor.pk, "intent": intent, "quote": preview})
    return salted_hmac(
        "commerce.admin-store-confirmation", material, algorithm="sha256"
    ).hexdigest()


def quote_admin_store_order(*, actor, payload):
    quote = calculate_store_quote(
        user=_buyer(payload), payload=_retail_payload(payload), admin_actor=actor
    )
    preview = _order_preview(quote, payload)
    preview["confirmation"] = _confirmation(actor, payload, preview)
    if "ordered_at" in payload and not payload.get("include_line_snapshot"):
        for line in preview["lines"]:
            for field in ("name", "sku", "unit_size", "unit_label"):
                del line[field]
    return preview


def _confirm_quote(quote, *, actor, intent, confirmation):
    preview = _order_preview(quote, intent)
    if not constant_time_compare(confirmation, _confirmation(actor, intent, preview)):
        raise StoreOrderError("store_requote_required", context={"reason": "confirmation_changed"})


def _record_historical_order(*, user, payload, receipt, quote):
    order = StoreOrder.objects.create(
        reference_code=_reference_code(),
        buyer_user=user,
        admin_creation_receipt=receipt,
        is_historical=True,
        inventory_managed=False,
        create_idempotency_key=uuid4(),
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
            for position, item, product, _, _, subtotal, _ in quote["line_values"]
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
        if field not in {"confirmation", "idempotency_key"}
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

    managed = intent.get("inventory_managed", intent.get("kind") != "historical")
    try:
        if managed:
            CatalogTreeLock.objects.select_for_update().get(pk=1)
            if receipt := find_receipt():
                return receipt, False
        user = _buyer(intent)
        if intent.get("kind") == "historical":
            quote = calculate_store_quote(
                user=user, payload=_retail_payload(intent), lock=True, admin_actor=actor
            )
            if receipt := find_receipt():
                return receipt, False
            confirm(quote)
            receipt, created = claim_receipt()
            if not created:
                return receipt, False
            order = _record_historical_order(
                user=user, payload=intent, receipt=receipt, quote=quote
            )
        else:
            order, _, created = _create_store_checkout(
                user=user,
                payload=_retail_payload(intent),
                key=uuid4(),
                fingerprint=fingerprint,
                admin_actor=actor,
                claim_admin_receipt=claim_receipt,
                confirm_admin_quote=confirm,
                initial_status_handler=partial(
                    _apply_initial_status, actor=actor, key=key, intent=intent
                ),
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


def _apply_initial_status(order, lines, *, actor, key, intent):
    # The checkout transaction owns the new order, its lines, the Product mutexes
    # and the shared User locks. Approval acquires the selected Farm/batch locks.
    sources = (
        [
            {"line_id": line.pk, "farm_id": item["farm_id"]}
            for line, item in zip(lines, intent["lines"], strict=True)
        ]
        if order.inventory_managed
        else []
    )
    approval_fingerprint = request_fingerprint(
        {"sources": sorted(sources, key=lambda item: str(item["line_id"]))}
    )
    _approve_locked_store_order(
        order,
        actor=actor,
        idempotency_key=key,
        fingerprint=approval_fingerprint,
        allocations=None,
        sources=sources,
        lines={line.pk: line for line in lines},
    )
    initial_status = intent["initial_status"]
    if order.total_vnd and initial_status != StoreOrderStatus.PAYMENT_PENDING:
        _record_locked_store_payment(
            order,
            actor=actor,
            idempotency_key=key,
            fingerprint=request_fingerprint({"note": ""}),
            note="",
        )
    if initial_status == StoreOrderStatus.DELIVERED:
        try:
            _deliver_locked_store_order(
                order,
                actor=actor,
                idempotency_key=key,
                fingerprint=request_fingerprint({}),
                inline_creation=True,
            )
        except DatabaseError as error:
            # MySQL ER_LOCK_NOWAIT. Release every creation lock by rolling back
            # the outer transaction before allowing the same key to be retried.
            if connection.vendor != "mysql" or error.args[:1] != (3572,):
                raise
            raise StoreOrderError("store_creation_busy") from error
