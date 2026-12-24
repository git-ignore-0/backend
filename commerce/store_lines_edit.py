"""Admins add, remove and resize the lines of a preparing order before preparing it.

Each save holds today's stock and the buyer's points for the lines as they now stand
and settles the totals, as checkout did for the order as placed. Preparing then takes
the saved lines from stock. CSA round orders are not edited here.
"""

from django.db import transaction
from django.utils import timezone

from commerce.admin_store_orders import _check_recorded_farm
from commerce.catalog_filters import public_product_filter
from commerce.inventory import inventory_capacity, inventory_wire_quantity
from commerce.models import (
    MAX_STORE_ORDER_AMOUNT_VND,
    Product,
    StoreOrder,
    StoreOrderLine,
    StorePaymentStatus,
    StoreQuotaReservation,
    StoreStockReservation,
)
from commerce.sale_quantity import SaleMode, line_subtotal_vnd, maximum_line_quantity
from commerce.store_orders import (
    StoreOrderError,
    _action_replay,
    _active_membership_for_user,
    _hold_raised_quota,
    _jsonable,
    _lock_checkout_identity,
    _lock_order_memberships,
    _lock_order_quotas,
    _open_quota_holds,
    _order_quota_membership,
    _raised_quota_ids,
    _raised_quota_lines,
    _record_action,
    _require_action,
    _require_current_admin,
    _spare_order_quota,
    _store_line_snapshots,
    _store_products,
    expire_released_quota,
    raise_prepared_quota,
    request_fingerprint,
    require_order_contract,
    split_kept,
    validate_store_sale_line,
)
from farms.models import Farm, FarmProduct
from memberships.coupons import store_discount_vnd
from memberships.services import ensure_due_cycles

EDITED = "edited"


def _requested(lines):
    """The lines as sent, in a stable order for the request fingerprint."""
    return sorted(
        lines, key=lambda item: (str(item.get("line_id", "")), str(item.get("product_id", "")))
    )


def _snapshot(lines):
    return [
        {
            "line_id": str(line.pk),
            "product_id": str(line.product_id),
            "quantity": line.quantity,
            "quota_quantity": line.quota_quantity,
        }
        for line in sorted(lines, key=lambda line: line.position)
    ]


def _lock_products(product_ids):
    list(Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk"))


def _quota_membership(order, *, as_of, lock=False):
    """The membership whose points new units may use, or None.

    An order spends one membership's points: the one it already holds points of, and
    only while that membership is still active today; else the buyer's active one.
    ``lock`` is for a save that may take the points of a membership the order does not
    hold yet: it locks and syncs that membership, as order creation does.
    """
    if order.buyer_user is None:
        return None
    paying = _order_quota_membership(order)
    try:
        active = _active_membership_for_user(
            order.buyer_user, lock=lock and paying is None, as_of=as_of
        )
    except StoreOrderError:
        return None  # A frozen membership gives no points.
    if paying is None:
        return active
    return active if active is not None and active.pk == paying.pk else None


def _quota_groups(membership, products, *, as_of):
    from commerce.admin_store_orders import _member_quota_groups

    return _member_quota_groups(membership, products, as_of=as_of)


def _set_line(line, quantity):
    """Resize a line: lowering gives up cash before points; raising starts as cash."""
    line.quantity = quantity
    line.quota_quantity = min(line.quota_quantity, quantity)
    line.cash_quantity = quantity - line.quota_quantity
    line.quota_units = line.quota_quantity * line.quota_cost_snapshot
    line.cash_subtotal_vnd = line_subtotal_vnd(
        line.sale_mode_snapshot, line.cash_quantity, line.unit_price_vnd_snapshot
    )


def _check_quantity(line, quantity):
    maximum = maximum_line_quantity(line.sale_mode_snapshot)
    if type(quantity) is not int or not 1 <= quantity <= maximum:
        raise StoreOrderError(
            "store_prepare_quantity_invalid",
            context={"line_id": str(line.pk), "maximum_quantity": maximum},
        )


def _plan(order, existing, requested):
    """Split the request into resized lines, re-added lines and new Products."""
    by_product = {line.product_id: line for line in existing.values()}
    resized, added = {}, []
    for item in requested:
        if "line_id" in item:
            line = existing.get(item["line_id"])
            if line is None or not line.quantity:
                # The Admin edited an older copy of the order.
                raise StoreOrderError("store_order_state_conflict")
            resized[line.pk] = item["quantity"]
            continue
        line = by_product.get(item["product_id"])
        if line is None:
            added.append(item)
        elif line.quantity or line.pk in resized:
            raise StoreOrderError("store_duplicate_product")
        elif "farm_id" in item:
            # A line brought back keeps its Farm until prepared, as every kept line does.
            raise StoreOrderError("store_order_invalid")
        else:
            # A removed ordered line comes back at its ordered price and points.
            resized[line.pk] = item["quantity"]
    if not resized and not added:
        raise StoreOrderError("store_order_invalid")
    return resized, added


def _new_lines(order, added, products, *, membership, as_of):
    groups = (
        _quota_groups(membership, products, as_of=as_of)
        if membership and any(item.get("use_quota") for item in added)
        else set()
    )
    position = max((line.position for line in order.lines.all()), default=-1)
    created = []
    for item in added:
        product = products[item["product_id"]]
        validate_store_sale_line(item, product)
        if product.retail_price_vnd != item["expected_unit_price_vnd"]:
            raise StoreOrderError(
                "store_requote_required",
                context={
                    "reason": "price_changed",
                    "product_id": str(product.pk),
                    "unit_price_vnd": product.retail_price_vnd,
                },
            )
        use_quota = bool(item.get("use_quota"))
        if use_quota and (
            product.csa_quota_group_id not in groups or product.sale_mode == SaleMode.WEIGHT
        ):
            raise StoreOrderError(
                "store_quota_unavailable", context={"product_id": str(product.pk)}
            )
        position += 1
        quantity = item["quantity"]
        created.append(
            StoreOrderLine(
                order=order,
                product=product,
                position=position,
                **_store_line_snapshots(product, order.locale),
                unit_price_vnd_snapshot=product.retail_price_vnd,
                quantity=quantity,
                # Only a line that asks for points keeps the group, as Admin-recorded lines.
                quota_group_id=product.csa_quota_group_id if use_quota else None,
                quota_cost_snapshot=product.csa_quota_cost if use_quota else 0,
                quota_quantity=0,
                quota_units=0,
                cash_quantity=quantity,
                cash_subtotal_vnd=line_subtotal_vnd(
                    product.sale_mode, quantity, product.retail_price_vnd
                ),
                ordered_quantity=0,
                ordered_quota_quantity=0,
                ordered_cash_quantity=0,
                ordered_cash_subtotal_vnd=0,
            )
        )
    return StoreOrderLine.objects.bulk_create(created)


def _hold_stock(order, lines, grown, chosen, *, now):
    """Hold today's stock for every kept line; a grown line may move to a Farm that fits.

    A Product added at a Farm the Admin chose is held there, as when recording an order.
    """
    capacity = inventory_capacity({line.product_id for line in lines}, now=now, exclude_order=order)
    holds = {
        hold.line_id: hold
        for hold in StoreStockReservation.objects.select_for_update().filter(
            line__in=[line.pk for line in lines]
        )
    }
    for line in lines:
        hold = holds.get(line.pk)
        if not line.quantity:
            if hold and hold.released_at is None:
                hold.released_at, hold.release_reason = now, EDITED
                hold.save(update_fields=["released_at", "release_reason"])
            continue
        farm_id = hold.farm_id if hold else None
        if line.pk in chosen:
            farm_id = chosen[line.pk]
            _check_recorded_farm(
                capacity, line.product, {"farm_id": farm_id, "quantity": line.quantity}
            )
        elif line.pk in grown or hold is None or hold.released_at is not None:
            farm_id = capacity.choose_farm(line.product_id, line.quantity, farm_id)
            if farm_id is None:
                raise StoreOrderError(
                    "store_stock_changed",
                    context={
                        "product_id": str(line.product_id),
                        "available_quantity": inventory_wire_quantity(
                            capacity.maximum(line.product_id)
                        ),
                    },
                )
        if hold is None:
            StoreStockReservation.objects.create(
                line=line, product_id=line.product_id, farm_id=farm_id, quantity=line.quantity
            )
            continue
        hold.farm_id, hold.quantity = farm_id, line.quantity
        hold.released_at, hold.release_reason = None, ""
        hold.save(update_fields=["farm", "quantity", "released_at", "release_reason"])


def _trim_quota_holds(order, lines, *, now):
    """Keep only the points each line now pays with; release the rest."""
    needed = {line.pk: line.quota_units for line in lines}
    holds = list(_open_quota_holds(order).select_for_update())
    kept, released, freed = [], [], set()
    for hold, take, spare in split_kept(holds, needed, key=lambda hold: hold.line_id):
        if spare:
            freed.add(hold.cycle_quota_id)
        if take:
            hold.units = take
            kept.append(hold)
        else:
            released.append(hold.pk)
    if any(needed.values()):
        raise StoreOrderError("store_quota_changed")
    StoreQuotaReservation.objects.bulk_update(kept, ["units"])
    StoreQuotaReservation.objects.filter(pk__in=released).update(released_at=now)
    # Points the order gave back expire now if their term is over, as on cancel; what the
    # order still holds keeps them.
    expire_released_quota(freed)


def _drop_added_lines(lines):
    """Lines added while preparing and removed again never existed for the buyer."""
    gone = [line.pk for line in lines if not line.quantity and not line.ordered_quantity]
    if gone:
        StoreQuotaReservation.objects.filter(line_id__in=gone).delete()
        StoreStockReservation.objects.filter(line_id__in=gone).delete()
        StoreOrderLine.objects.filter(pk__in=gone).delete()
    return [line for line in lines if line.pk not in gone]


def _settle(order, lines):
    order.subtotal_vnd = sum(line.cash_subtotal_vnd for line in lines)
    if order.coupon_snapshot:
        order.discount_amount_vnd = store_discount_vnd(
            order.coupon_snapshot, subtotal_vnd=order.subtotal_vnd
        )
    order.total_vnd = order.subtotal_vnd - order.discount_amount_vnd + order.shipping_fee_vnd
    if max(order.subtotal_vnd, order.total_vnd) > MAX_STORE_ORDER_AMOUNT_VND:
        raise StoreOrderError("store_order_amount_out_of_range")
    if not order.total_vnd:
        order.payment_status = StorePaymentStatus.NOT_REQUIRED
    elif order.payment_status == StorePaymentStatus.NOT_REQUIRED:
        order.payment_status = StorePaymentStatus.UNCONFIRMED
    order.save(
        update_fields=[
            "subtotal_vnd",
            "discount_amount_vnd",
            "total_vnd",
            "payment_status",
            "updated_at",
        ]
    )


def _apply(order, actor, lines, now):
    """Resize, add and remove lines, then hold their stock and points and settle."""
    existing = {line.pk: line for line in order.lines.select_for_update().order_by("position")}
    resized, added = _plan(order, existing, lines)
    for line in existing.values():
        if line.quantity and line.pk not in resized:
            resized[line.pk] = 0
    # Lock Product -> buyer -> Membership -> FarmProduct -> Farm -> quota rows.
    product_ids = {line.product_id for line in existing.values()}
    product_ids |= {item["product_id"] for item in added}
    _lock_products(product_ids)
    products = _store_products(added, eligible=public_product_filter(), lock=False)
    _lock_checkout_identity(actor)
    _lock_order_memberships(order)
    today = timezone.localdate(now)
    wants_points = any(item.get("use_quota") for item in added)
    first_points = wants_points and _order_quota_membership(order) is None
    membership = _quota_membership(order, as_of=today, lock=wants_points)
    offers = list(
        FarmProduct.objects.select_for_update().filter(product_id__in=product_ids).order_by("pk")
    )
    list(
        Farm.objects.select_for_update()
        .filter(pk__in={offer.farm_id for offer in offers})
        .order_by("pk")
    )
    if membership is not None and first_points:
        # Quota rows come after the Farms, as in order creation (allocate_quota).
        ensure_due_cycles(membership, as_of=today)
    base = {line.pk: line.quantity for line in existing.values()}
    grown = set()
    for line_id, quantity in resized.items():
        line = existing[line_id]
        if quantity:
            _check_quantity(line, quantity)
        if quantity > line.quantity:
            grown.add(line_id)
        _set_line(line, quantity)
    created = _new_lines(order, added, products, membership=membership, as_of=today)
    grown.update(line.pk for line in created)
    chosen = {
        line.pk: item["farm_id"]
        for line, item in zip(created, added, strict=True)
        if "farm_id" in item
    }
    base.update({line.pk: 0 for line in created})
    lines = [*existing.values(), *created]
    raised = _raised_quota_lines(lines, base) if membership else []
    spare = _spare_order_quota(order, lines) if raised else {}
    _lock_order_quotas(order, also=_raised_quota_ids(membership, raised, as_of=today))
    extra = raise_prepared_quota(membership, raised, as_of=today, spare=spare, base=base)
    StoreOrderLine.objects.bulk_update(
        lines, ["quantity", "quota_quantity", "cash_quantity", "quota_units", "cash_subtotal_vnd"]
    )
    _hold_stock(order, lines, grown, chosen, now=now)
    _hold_raised_quota({line.pk: line for line in lines}, extra)
    _trim_quota_holds(order, lines, now=now)
    lines = _drop_added_lines(lines)
    _settle(order, lines)
    return lines


@transaction.atomic
def edit_store_order_lines(
    *, order_id, actor, idempotency_key, lines, expected_updated_at, contract_version=None
):
    """Save the lines of a preparing order as the Admin left them."""
    order = StoreOrder.objects.select_for_update().select_related("buyer_user").get(pk=order_id)
    require_order_contract(order, contract_version)
    requested = _requested(lines)
    fingerprint = request_fingerprint(
        {"lines": requested, "expected_updated_at": expected_updated_at.isoformat()}
    )
    _require_current_admin(actor)
    if _action_replay(order, "edit_lines", idempotency_key, fingerprint):
        return order
    _require_action(order, "edit_lines")
    if order.updated_at != expected_updated_at:
        raise StoreOrderError("store_order_state_conflict")
    before = _snapshot(order.lines.all())
    after = _apply(order, actor, requested, timezone.now())
    _record_action(
        order,
        "edit_lines",
        idempotency_key,
        fingerprint,
        actor,
        context={"before": before, "after": _jsonable(_snapshot(after))},
    )
    return order


class _Rollback(Exception):
    def __init__(self, result):
        self.result = result


def _quota_eligible_product_ids(order, lines, *, as_of):
    """Products of these lines whose units may be paid with the buyer's points now."""
    membership = _quota_membership(order, as_of=as_of)
    if membership is None:
        return []
    products = {line.product_id: line.product for line in lines}
    groups = _quota_groups(membership, products, as_of=as_of)
    return sorted(
        str(product.pk)
        for product in products.values()
        if product.sale_mode == SaleMode.UNIT and product.csa_quota_group_id in groups
    )


def preview_store_order_line_edit(
    *, order_id, actor, lines, expected_updated_at, render, contract_version=None
):
    """What saving these lines would give, rendered by ``render(order, eligible)``.

    Runs the save inside a savepoint and rolls it back, so the preview takes the same
    locks and gives the same errors as the save but writes nothing.
    """
    try:
        with transaction.atomic():
            order = (
                StoreOrder.objects.select_for_update().select_related("buyer_user").get(pk=order_id)
            )
            require_order_contract(order, contract_version)
            _require_current_admin(actor)
            _require_action(order, "edit_lines")
            if order.updated_at != expected_updated_at:
                raise StoreOrderError("store_order_state_conflict")
            now = timezone.now()
            after = _apply(order, actor, _requested(lines), now)
            eligible = _quota_eligible_product_ids(
                order,
                StoreOrderLine.objects.filter(pk__in=[line.pk for line in after]).select_related(
                    "product"
                ),
                as_of=timezone.localdate(now),
            )
            raise _Rollback(render(order, eligible))
    except _Rollback as done:
        return done.result
