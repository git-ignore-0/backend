"""Returning a completed order: the buyer asks once, an Admin decides."""

import hashlib
import uuid
from collections import defaultdict
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from commerce.coins import change_coins
from commerce.models import (
    CoinTransactionKind,
    StoreOrder,
    StoreOrderStatus,
    StorePaymentStatus,
    StoreRefundMethod,
    StoreReturnDisposition,
    StoreReturnImage,
    StoreReturnLine,
    StoreReturnRequest,
    StoreReturnStatus,
    StoreStockMovement,
    StoreStockMovementCause,
    StoreStockMovementKind,
)
from commerce.return_refunds import line_refunds
from commerce.store_orders import (
    StoreOrderError,
    _action_replay,
    _lock_checkout_identity,
    _lock_order_products,
    _lock_order_stock_sources,
    _order_stock_allocations,
    _record_action,
    _require_action,
    _require_current_admin,
    request_fingerprint,
    require_order_contract,
    return_window_open,
)
from content.serializers import media_payload
from content.services import discard_media_files, store_media_image
from farms.models import FarmStockWriteOff, FarmStockWriteOffKind
from farms.stock import OPEN_STOCK_BATCH_STATUSES, stock_batch_status
from referrals.models import StoreReferralReward
from referrals.store_rewards import lock_store_referral_referrer, revoke_store_referral_reward


def _digest(upload):
    value = hashlib.sha256()
    for chunk in upload.chunks():
        value.update(chunk)
    upload.seek(0)
    return value.hexdigest()


def _checked_quantities(order_lines, lines):
    """The returned quantity by line id; every one must be part of what was delivered."""
    bought = {line.pk: line.quantity for line in order_lines}
    quantities = {item["line_id"]: item["quantity"] for item in lines}
    if (
        not lines
        or len(quantities) != len(lines)
        or any(not 1 <= quantity <= bought.get(pk, 0) for pk, quantity in quantities.items())
    ):
        raise StoreOrderError("store_return_line_invalid")
    return quantities


def _whole_order(order_lines):
    # A line removed while preparing holds nothing to return.
    return {line.pk: line.quantity for line in order_lines if line.quantity}


@transaction.atomic
def request_store_return(
    *, order_id, user, idempotency_key, reason, images, lines=None, contract_version=None
):
    order = StoreOrder.objects.select_for_update().get(pk=order_id, buyer_user=user)
    require_order_contract(order, contract_version)
    content = {"reason": reason, "images": [_digest(image) for image in images]}
    if lines is not None:
        content["lines"] = {str(item["line_id"]): item["quantity"] for item in lines}
    fingerprint = request_fingerprint(content)
    if _action_replay(order, "request_return", idempotency_key, fingerprint):
        return order
    if order.status != StoreOrderStatus.COMPLETED:
        raise StoreOrderError("store_order_state_conflict")
    if StoreReturnRequest.objects.filter(order=order).exists():
        raise StoreOrderError("store_return_exists")
    if not return_window_open(order):
        raise StoreOrderError("store_return_window_closed")
    order_lines = list(order.lines.all())
    quantities = (
        _whole_order(order_lines) if lines is None else _checked_quantities(order_lines, lines)
    )
    assets = []
    try:
        for image in images:
            try:
                assets.append(store_media_image(image, actor=user, storage_prefix="returns"))
            except ValueError as error:
                raise StoreOrderError("store_return_image_invalid") from error
        request = StoreReturnRequest.objects.create(order=order, reason=reason, requested_by=user)
        StoreReturnImage.objects.bulk_create(
            StoreReturnImage(request=request, asset=asset, position=position)
            for position, asset in enumerate(assets)
        )
        StoreReturnLine.objects.bulk_create(
            StoreReturnLine(request=request, line_id=pk, requested_quantity=quantity)
            for pk, quantity in quantities.items()
        )
        _record_action(order, "request_return", idempotency_key, fingerprint, user)
    except Exception:
        # The rows roll back with the transaction; the files would stay.
        discard_media_files(assets)
        raise
    return order


def _return_lines_payload(record, order_lines):
    rows = list(record.lines.all())
    if rows:
        return [
            {
                "line_id": str(row.line_id),
                "requested_quantity": row.requested_quantity,
                "approved_quantity": row.approved_quantity,
                "refund_vnd": str(row.refund_vnd) if row.approved_quantity is not None else None,
            }
            for row in rows
        ]
    # Made before products could be chosen: the whole order, with only a total refunded.
    approved = record.status == StoreReturnStatus.APPROVED
    return [
        {
            "line_id": str(pk),
            "requested_quantity": quantity,
            "approved_quantity": quantity if approved else None,
            "refund_vnd": None,
        }
        for pk, quantity in _whole_order(order_lines).items()
    ]


def return_request_payload(order, request, order_lines):
    record = getattr(order, "return_request", None)
    if record is None:
        return None
    return {
        "status": record.status,
        "reason": record.reason,
        "rejection_reason": record.rejection_reason or None,
        "created_at": record.created_at.isoformat(),
        "decided_at": record.decided_at.isoformat() if record.decided_at else None,
        "refund_vnd": str(record.refund_vnd),
        # What of it was given as coins; the rest was paid back by hand.
        "refund_coins": str(
            sum(
                row.refund_vnd
                for row in record.lines.all()
                if row.refund_method == StoreRefundMethod.COINS
            )
        ),
        "lines": _return_lines_payload(record, order_lines),
        "images": [
            {"url": media_payload(image.asset, request)["url"]} for image in record.images.all()
        ],
    }


@dataclass
class _PlannedLine:
    line_id: uuid.UUID
    quantity: int
    refund_vnd: int
    # (allocation, quantity) taken back, from the batch allocated last.
    goods: list
    # Why its goods cannot go back into stock: the status of a closed batch.
    blocked_reason: str | None


@dataclass
class _ReturnPlan:
    lines: list
    full: bool

    @property
    def refund_vnd(self):
        return sum(line.refund_vnd for line in self.lines)


def _return_plan(order, lines):
    """What taking these products back does. The preview shows it and approval applies it."""
    order_lines = list(order.lines.all())
    quantities = _checked_quantities(order_lines, lines)
    refunds = line_refunds(
        discount_vnd=order.discount_amount_vnd, lines=order_lines, quantities=quantities
    )
    allocations = defaultdict(list)
    for item in _order_stock_allocations(order).order_by("-created_at", "pk"):
        allocations[item.line_id].append(item)
    planned = []
    for pk, refund_vnd in refunds.items():
        left, goods = quantities[pk], []
        for item in allocations[pk]:
            taken = min(left, item.quantity)
            if taken:
                goods.append((item, taken))
                left -= taken
        statuses = [stock_batch_status(item.batch) for item, _ in goods]
        blocked = next(
            (value for value in statuses if value not in OPEN_STOCK_BATCH_STATUSES), None
        )
        planned.append(_PlannedLine(pk, quantities[pk], refund_vnd, goods, blocked))
    return _ReturnPlan(planned, full=quantities == _whole_order(order_lines))


def _refund_method(order):
    """An account gets coins; a buyer without one is paid back by hand."""
    return StoreRefundMethod.COINS if order.buyer_user_id else StoreRefundMethod.MANUAL


def preview_store_return(*, order_id, lines, contract_version=None):
    """What approving these products would give back. Reads only."""
    order = StoreOrder.objects.select_related("return_request").get(pk=order_id)
    require_order_contract(order, contract_version)
    _require_action(order, "approve_return")
    plan = _return_plan(order, lines)
    reward = (
        StoreReferralReward.objects.select_related("point_transaction")
        .filter(order=order, point_transaction__isnull=False, revoked_at__isnull=True)
        .first()
        if plan.full
        else None
    )
    return {
        "refund_vnd": str(plan.refund_vnd),
        "refund_method": _refund_method(order),
        "referral_points": reward.point_transaction.amount if reward else 0,
        "lines": [
            {
                "line_id": str(line.line_id),
                "quantity": line.quantity,
                "refund_vnd": str(line.refund_vnd),
                "takes_stock": bool(line.goods),
                "can_restock": bool(line.goods) and line.blocked_reason is None,
                "blocked_reason": line.blocked_reason,
            }
            for line in plan.lines
        ],
    }


def _take_goods_back(order, actor, plan, dispositions):
    """The goods return to their batches; discarded ones then leave as damaged stock."""
    today = timezone.localdate()
    for line in plan.lines:
        if not line.goods:
            continue
        disposition = dispositions[line.line_id]
        if not disposition:
            raise StoreOrderError("store_return_disposition_required")
        discard = disposition == StoreReturnDisposition.DISCARD
        if line.blocked_reason and not discard:
            raise StoreOrderError("store_return_restock_closed_batch")
        for item, quantity in line.goods:
            StoreStockMovement.objects.create(
                allocation=item,
                batch_id=item.batch_id,
                line_id=item.line_id,
                kind=StoreStockMovementKind.RESTOCK,
                quantity=quantity,
                cause=StoreStockMovementCause.ORDER_RETURNED,
                idempotency_key=uuid.uuid5(order.pk, f"return:{item.pk}"),
                actor=actor,
            )
            if discard:
                # Written directly: the manual write-off service refuses closed batches.
                FarmStockWriteOff.objects.create(
                    batch_id=item.batch_id,
                    kind=FarmStockWriteOffKind.DAMAGED,
                    quantity=quantity,
                    effective_date=today,
                    reason=f"Khách trả hàng — {order.reference_code}",
                    idempotency_key=uuid.uuid5(order.pk, f"return-writeoff:{item.pk}"),
                    actor=actor,
                )


def _record_lines(record, order, plan, dispositions, method, *, asked_by_buyer):
    """What was accepted beside what was asked; a product asked but not accepted gets 0."""
    asked = {row.line_id: row for row in record.lines.all()}
    # A request older than the lines table asked for the whole order; one the Admin records
    # asked for nothing.
    if not asked and asked_by_buyer:
        asked = {
            pk: StoreReturnLine(request=record, line_id=pk, requested_quantity=quantity)
            for pk, quantity in _whole_order(order.lines.all()).items()
        }
    planned = {line.line_id: line for line in plan.lines}
    for pk in {**asked, **planned}:
        row = asked.get(pk) or StoreReturnLine(request=record, line_id=pk, requested_quantity=0)
        line = planned.get(pk)
        row.approved_quantity = line.quantity if line else 0
        if line:
            row.disposition = dispositions[pk] if line.goods else ""
            row.refund_method = method
            row.refund_vnd = line.refund_vnd
        row.save()


@transaction.atomic
def approve_store_return(
    *,
    order_id,
    actor,
    idempotency_key,
    lines,
    expected_refund_vnd,
    reason="",
    refund_confirmed=False,
    contract_version=None,
):
    """Accept a return: goods, coins, referral reward and status move together."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    dispositions = {item["line_id"]: item.get("disposition", "") for item in lines}
    fingerprint = request_fingerprint(
        {
            "lines": {
                str(item["line_id"]): [item["quantity"], item.get("disposition", "")]
                for item in lines
            },
            "expected_refund_vnd": expected_refund_vnd,
            "reason": reason,
            "refund_confirmed": refund_confirmed,
        }
    )
    if _action_replay(order, "approve_return", idempotency_key, fingerprint):
        return order
    lock_store_referral_referrer(order)
    _lock_order_products(order)
    # Both accounts are locked before the stock, in the order checkout uses: coins and actors
    # are written below, and a CSA purchase holds its buyer exclusively.
    _lock_checkout_identity(order.buyer_user, actor=actor)
    _lock_order_stock_sources(list(_order_stock_allocations(order)))
    _require_current_admin(actor)
    _require_action(order, "approve_return")
    record = StoreReturnRequest.objects.filter(order=order).first()
    asked_by_buyer = record is not None
    if record is None:
        if not reason:
            raise StoreOrderError("store_return_reason_required")
        record = StoreReturnRequest(order=order, reason=reason)
    elif reason:
        # The Admin was recording a return the buyer has asked for meanwhile: read it first.
        raise StoreOrderError("store_return_exists")
    plan = _return_plan(order, lines)
    refund_vnd, method = plan.refund_vnd, _refund_method(order)
    if refund_vnd != expected_refund_vnd:
        raise StoreOrderError("store_return_refund_changed")
    # The system moves no money: the Admin pays it back and says so.
    if refund_vnd and method == StoreRefundMethod.MANUAL and not refund_confirmed:
        raise StoreOrderError("store_refund_confirmation_required")
    _take_goods_back(order, actor, plan, dispositions)
    now = timezone.now()
    record.status = StoreReturnStatus.APPROVED
    record.refund_vnd = refund_vnd
    record.decided_by = actor
    record.decided_at = now
    record.save()
    _record_lines(record, order, plan, dispositions, method, asked_by_buyer=asked_by_buyer)
    if plan.full:
        revoke_store_referral_reward(order=order, actor=actor)
        order.status = StoreOrderStatus.RETURNED
        if refund_vnd and order.payment_status == StorePaymentStatus.RECEIVED:
            order.payment_status = StorePaymentStatus.REFUNDED
    order.returned_at = now
    order.returned_by = actor
    order.save(
        update_fields=["status", "payment_status", "returned_at", "returned_by", "updated_at"]
    )
    _record_action(
        order,
        "approve_return",
        idempotency_key,
        fingerprint,
        actor,
        context={"refund_vnd": refund_vnd, "refund_method": method},
    )
    # Locked last, after everything above.
    if refund_vnd and method == StoreRefundMethod.COINS:
        change_coins(
            user=order.buyer_user,
            kind=CoinTransactionKind.RETURN_REFUND,
            amount=refund_vnd,
            order=order,
            actor=actor,
            idempotency_key=uuid.uuid5(order.pk, "return-refund"),
        )
    return StoreOrder.objects.get(pk=order.pk)


@transaction.atomic
def reject_store_return(*, order_id, actor, idempotency_key, reason, contract_version=None):
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint({"reason": reason})
    if _action_replay(order, "reject_return", idempotency_key, fingerprint):
        return order
    _require_current_admin(actor)
    _require_action(order, "reject_return")
    record = order.return_request
    record.status = StoreReturnStatus.REJECTED
    record.rejection_reason = reason
    record.decided_by = actor
    record.decided_at = timezone.now()
    record.save(update_fields=["status", "rejection_reason", "decided_by", "decided_at"])
    _record_action(
        order, "reject_return", idempotency_key, fingerprint, actor, context={"reason": reason}
    )
    return order
