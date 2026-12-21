"""Returning a completed order: the buyer asks once, an Admin decides."""

import hashlib
import uuid

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from commerce.models import (
    StoreOrder,
    StoreOrderStatus,
    StorePaymentStatus,
    StoreReturnImage,
    StoreReturnRequest,
    StoreReturnStatus,
    StoreStockMovement,
    StoreStockMovementCause,
    StoreStockMovementKind,
)
from commerce.store_orders import (
    StoreOrderError,
    _action_replay,
    _lock_cancellation_resources,
    _order_stock_allocations,
    _record_action,
    _require_action,
    _require_current_admin,
    _restocked_by_allocation,
    _reverse_store_quota,
    order_action_allowed,
    request_fingerprint,
    require_order_contract,
    return_window_open,
)
from content.serializers import media_payload
from content.services import discard_media_files, store_media_image
from farms.models import FarmStockWriteOff, FarmStockWriteOffKind
from farms.stock import OPEN_STOCK_BATCH_STATUSES, stock_batch_status
from memberships.csa_rounds import reverse_delivered_usage
from memberships.models import CSASelection, MembershipUsageAllocation, UsageOrderStatus
from memberships.services import quota_forfeited
from referrals.models import StoreReferralReward
from referrals.store_rewards import lock_store_referral_referrer, revoke_store_referral_reward

RESTOCK = "restock"
DISCARD = "discard"


def _digest(upload):
    value = hashlib.sha256()
    for chunk in upload.chunks():
        value.update(chunk)
    upload.seek(0)
    return value.hexdigest()


@transaction.atomic
def request_store_return(*, order_id, user, idempotency_key, reason, images, contract_version=None):
    order = StoreOrder.objects.select_for_update().get(pk=order_id, buyer_user=user)
    require_order_contract(order, contract_version)
    fingerprint = request_fingerprint(
        {"reason": reason, "images": [_digest(image) for image in images]}
    )
    if _action_replay(order, "request_return", idempotency_key, fingerprint):
        return order
    if order.status != StoreOrderStatus.COMPLETED:
        raise StoreOrderError("store_order_state_conflict")
    if StoreReturnRequest.objects.filter(order=order).exists():
        raise StoreOrderError("store_return_exists")
    if not return_window_open(order):
        raise StoreOrderError("store_return_window_closed")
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
        _record_action(order, "request_return", idempotency_key, fingerprint, user)
    except Exception:
        # The rows roll back with the transaction; the files would stay.
        discard_media_files(assets)
        raise
    return order


def return_request_payload(order, request):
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
        "images": [
            {"url": media_payload(image.asset, request)["url"]} for image in record.images.all()
        ],
    }


def _taken_allocations(order):
    """The order's batches still holding goods, as (allocation, quantity)."""
    allocations = list(_order_stock_allocations(order).select_related("batch__farm_product"))
    restored = _restocked_by_allocation([item.pk for item in allocations])
    return [
        (item, item.quantity - restored.get(item.pk, 0))
        for item in allocations
        if item.quantity > restored.get(item.pk, 0)
    ]


def _refund_vnd(order):
    """The goods paid for; shipping is not refunded."""
    if order.payment_status != StorePaymentStatus.RECEIVED:
        return 0
    return order.total_vnd - order.shipping_fee_vnd


def _returnable_quota_units(order):
    """The points approving would give back; those of an ended term only expire."""
    selection = CSASelection.objects.filter(order=order).first()
    usage = (
        Q(line__order_id=selection.current_usage_id)
        if selection
        else Q(line__order__store_order=order)
    )
    rows = MembershipUsageAllocation.objects.filter(
        usage, line__order__status=UsageOrderStatus.APPLIED
    ).select_related("cycle_quota__cycle__membership")
    forfeited = {}
    units = 0
    for row in rows:
        membership = row.cycle_quota.cycle.membership
        if membership.pk not in forfeited:
            forfeited[membership.pk] = quota_forfeited(membership)
        if not forfeited[membership.pk]:
            units += row.units
    return units


def return_preview(order):
    """What approving would do, or None when this order cannot be approved."""
    if not order_action_allowed(order, "approve_return"):
        return None
    reward = (
        StoreReferralReward.objects.select_related("point_transaction")
        .filter(order=order, point_transaction__isnull=False, revoked_at__isnull=True)
        .first()
    )
    allocations = []
    for item, _ in _taken_allocations(order):
        batch_status = stock_batch_status(item.batch)
        blocked = None if batch_status in OPEN_STOCK_BATCH_STATUSES else batch_status
        allocations.append(
            {"allocation_id": str(item.pk), "can_restock": not blocked, "blocked_reason": blocked}
        )
    return {
        "refund_vnd": str(_refund_vnd(order)),
        "quota_units": str(_returnable_quota_units(order)),
        "referral_points": reward.point_transaction.amount if reward else 0,
        "allocations": allocations,
    }


def _take_goods_back(order, actor, choices):
    """Every batch comes back; discarded goods then leave it as damaged stock."""
    taken = _taken_allocations(order)
    if set(choices) != {item.pk for item, _ in taken}:
        raise StoreOrderError("store_return_allocation_incomplete")
    today = timezone.localdate()
    for item, quantity in taken:
        discard = choices[item.pk] == DISCARD
        if not discard and stock_batch_status(item.batch) not in OPEN_STOCK_BATCH_STATUSES:
            raise StoreOrderError("store_return_restock_closed_batch")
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


def _give_back_quota(order, actor):
    reason = f"Order {order.reference_code} returned"
    selection = CSASelection.objects.filter(order=order).first()
    if selection:
        reverse_delivered_usage(selection, actor, reason)
    else:
        _reverse_store_quota(order, actor, reason)


@transaction.atomic
def approve_store_return(
    *,
    order_id,
    actor,
    idempotency_key,
    allocations,
    reason="",
    refund_confirmed=False,
    contract_version=None,
):
    """Accept a return: goods, points, referral reward and money move together."""
    order = StoreOrder.objects.select_for_update().get(pk=order_id)
    require_order_contract(order, contract_version)
    choices = {item["allocation_id"]: item["disposition"] for item in allocations}
    fingerprint = request_fingerprint(
        {
            "allocations": {str(key): value for key, value in choices.items()},
            "reason": reason,
            "refund_confirmed": refund_confirmed,
        }
    )
    if _action_replay(order, "approve_return", idempotency_key, fingerprint):
        return order
    lock_store_referral_referrer(order)
    _lock_cancellation_resources(order, actor=actor)
    _require_current_admin(actor)
    _require_action(order, "approve_return")
    # As on cancellation, the system moves no money: the Admin pays it back and says so.
    refund_vnd = _refund_vnd(order)
    if refund_vnd and not refund_confirmed:
        raise StoreOrderError("store_refund_confirmation_required")
    record = StoreReturnRequest.objects.filter(order=order).first()
    if record is None:
        if not reason:
            raise StoreOrderError("store_return_reason_required")
        record = StoreReturnRequest(order=order, reason=reason)
    _take_goods_back(order, actor, choices)
    _give_back_quota(order, actor)
    revoke_store_referral_reward(order=order, actor=actor)
    now = timezone.now()
    record.status = StoreReturnStatus.APPROVED
    record.refund_vnd = refund_vnd
    record.decided_by = actor
    record.decided_at = now
    record.save()
    if record.refund_vnd:
        order.payment_status = StorePaymentStatus.REFUNDED
    order.status = StoreOrderStatus.RETURNED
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
        context={"refund_vnd": record.refund_vnd},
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
