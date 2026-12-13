from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from identity.models import AuditLog, User
from memberships.models import (
    CSA_PURCHASE_CUSTOMER_CANCELLED,
    CSA_PURCHASE_EXPIRY_ELAPSED,
    OPEN_CSA_PURCHASE_REQUEST_STATUSES,
    CSAPurchaseRequest,
    CSAPurchaseRequestStatus,
)
from memberships.voucher_usage import lock_coupons, release_coupon

DEFAULT_EXPIRY_SECONDS = 7 * 24 * 60 * 60
MIN_EXPIRY_SECONDS = 5 * 60
MAX_EXPIRY_SECONDS = 30 * 24 * 60 * 60
DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 1000
EXPIRED_REASON = CSA_PURCHASE_EXPIRY_ELAPSED


def purchase_request_expiry_seconds() -> int:
    configured = int(
        getattr(settings, "CSA_PURCHASE_REQUEST_EXPIRY_SECONDS", DEFAULT_EXPIRY_SECONDS)
    )
    return max(MIN_EXPIRY_SECONDS, min(configured, MAX_EXPIRY_SECONDS))


def purchase_request_expires_at(*, now=None):
    return (now or timezone.now()) + timedelta(seconds=purchase_request_expiry_seconds())


def _close_locked_request(item: CSAPurchaseRequest, *, now, reason, outcome, actor=None) -> None:
    """Close an open request as `expired`, free its slot and release its voucher."""
    item.status = CSAPurchaseRequestStatus.EXPIRED
    item.expired_at = now
    item.expired_reason = reason
    item.membership = None
    item.approved_at = None
    item.approved_by = None
    item.rejected_at = None
    item.rejected_by = None
    item.rejection_reason = ""
    item.save(
        update_fields=[
            "status",
            "expired_at",
            "expired_reason",
            "membership",
            "approved_at",
            "approved_by",
            "rejected_at",
            "rejected_by",
            "rejection_reason",
            "updated_at",
        ]
    )
    release_coupon(purchase_request=item, reason=outcome)
    AuditLog.objects.create(
        user=actor,
        action=f"csa_purchase_request.{outcome}",
        context={
            "request_id": str(item.pk),
            "expired_at": item.expired_at.isoformat(),
            "expired_reason": item.expired_reason,
        },
    )


def expire_locked_request(item: CSAPurchaseRequest, *, now=None) -> bool:
    """Caller holds the owner and request locks until its transaction ends."""
    now = now or timezone.now()
    if (
        item.status not in OPEN_CSA_PURCHASE_REQUEST_STATUSES
        or item.expires_at is None
        or item.expires_at > now
    ):
        return False
    _close_locked_request(item, now=now, reason=EXPIRED_REASON, outcome="expired")
    return True


def cancel_locked_request(item: CSAPurchaseRequest, *, now, actor) -> None:
    """The customer gives up a request that has not reported a payment yet."""
    _close_locked_request(
        item, now=now, reason=CSA_PURCHASE_CUSTOMER_CANCELLED, outcome="cancelled", actor=actor
    )


def _lock_expiry_candidates(owners):
    # Closing the unique (user, open_slot) entry makes InnoDB check the User FK.
    # Discover owners without locks, then take both sets in primary key order.
    user_ids = set(owners.values()) - {None}
    if user_ids:
        list(
            User.objects.select_for_update()
            .filter(pk__in=user_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    rows = CSAPurchaseRequest.objects.select_for_update().filter(pk__in=owners).order_by("pk")
    return [item for item in rows if item.user_id == owners[item.pk]]


@transaction.atomic
def expire_csa_purchase_request_if_due(*, request_id, now=None) -> bool:
    candidates = CSAPurchaseRequest.objects.filter(
        pk=request_id, status__in=OPEN_CSA_PURCHASE_REQUEST_STATUSES
    )
    items = _lock_expiry_candidates(dict(candidates.values_list("pk", "user_id")))
    return bool(items and expire_locked_request(items[0], now=now))


def _due_owners(queryset, now):
    return (
        queryset.filter(expires_at__lte=now)
        .order_by("expires_at", "id")
        .values_list("pk", "user_id")
    )


@transaction.atomic
def _expire_batch(owners, now, additional_coupon_ids=()):
    items = _lock_expiry_candidates(owners)
    lock_coupons((*additional_coupon_ids, *(item.coupon_id for item in items)))
    return sum(expire_locked_request(item, now=now) for item in items)


def expire_due_csa_purchase_requests(queryset, *, now=None, additional_coupon_ids=()) -> int:
    now = now or timezone.now()
    return _expire_batch(
        dict(_due_owners(queryset.filter(open_slot=True), now)), now, additional_coupon_ids
    )


def expire_open_csa_purchase_requests_for_user(*, user_id, now=None) -> int:
    return expire_due_csa_purchase_requests(
        CSAPurchaseRequest.objects.filter(user_id=user_id), now=now
    )


def expire_csa_purchase_requests(*, now=None, batch_size=DEFAULT_BATCH_SIZE, dry_run=False) -> int:
    now = now or timezone.now()
    batch_size = int(batch_size)
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")
    eligible = CSAPurchaseRequest.objects.filter(
        status__in=OPEN_CSA_PURCHASE_REQUEST_STATUSES,
        expires_at__isnull=False,
        expires_at__lte=now,
    )
    if dry_run:
        return eligible.count()

    expired_count = 0
    candidates = _due_owners(eligible, now)[:batch_size]
    while owners := dict(candidates.all()):
        expired_count += _expire_batch(owners, now)
    return expired_count
