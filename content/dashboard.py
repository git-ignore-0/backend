"""Bounded Admin projections. Reads never reconcile pending domain transitions."""

from collections import Counter
from datetime import datetime, timedelta

from django.db import connection
from django.db.models import BigIntegerField, Case, Count, Exists, F, OuterRef, Q, Sum, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from commerce.catalog_filters import localized_product_name, public_product_filter
from commerce.inventory import inventory_capacity
from commerce.models import (
    Product,
    StoreOrder,
    StoreOrderStatus,
    StorePaymentStatus,
    StoreReturnRequest,
    StoreReturnStatus,
)
from commerce.store_orders import (
    PAID_PAYMENT_STATUSES,
    VIETNAM,
    order_list_status_q,
    overdue_order_q,
)
from farms.models import FarmSupplyRequest
from farms.stock import local_day_start, one_snapshot
from identity.models import User
from memberships.csa_rounds import filter_rounds_by_status, round_status
from memberships.models import (
    CSAContract,
    CSAContractSource,
    CSAPurchasePayment,
    CSAPurchasePaymentStatus,
    CSAPurchaseRequestStatus,
    CSARound,
    Membership,
    MembershipStatus,
)
from memberships.payments import has_unmatched_payment_confirmation
from memberships.purchases import csa_purchase_admin_queryset
from memberships.summaries import with_csa_representative

RECEIPT_DAYS = 7
ROUND_LIMIT = 3
STOCK_LIMIT = 5
# Keep early matches cheap while amortizing repeated localized sorts on long scans.
PRODUCT_BATCH_SIZE = 100
PRODUCT_SCAN_BATCH_SIZE = 1500
SQLITE_SCAN_BATCH_SIZE = 300


def _orders(now, start, end):
    states = (
        StoreOrderStatus.PENDING_REVIEW,
        StoreOrderStatus.PREPARING,
        StoreOrderStatus.PENDING_DELIVERY,
        StoreOrderStatus.SHIPPING,
    )
    return StoreOrder.objects.aggregate(
        today_count=Count("pk", filter=Q(placed_at__gte=start, placed_at__lt=end)),
        **{
            state.value: Count("pk", filter=order_list_status_q(state, now=now)) for state in states
        },
        delivered_unconfirmed=Count(
            "pk",
            filter=order_list_status_q(StoreOrderStatus.DELIVERED, now=now)
            & Q(payment_status=StorePaymentStatus.UNCONFIRMED),
        ),
        overdue=Count("pk", filter=overdue_order_q(now=now)),
    )


def _daily_amounts(rows, timestamp, amount, boundaries, *, invalid=None):
    """Sum `amount` per day index; None when any row in range matches `invalid`."""
    # Compare instants instead of asking MySQL to convert named time zones.
    rows = rows.filter(**{f"{timestamp}__gte": boundaries[0], f"{timestamp}__lt": boundaries[-1]})
    day = Case(
        *(When(**{f"{timestamp}__lt": end}, then=index) for index, end in enumerate(boundaries[1:]))
    )
    aggregates = {"total": Sum(amount, output_field=BigIntegerField())}
    if invalid is not None:
        aggregates["unknown"] = Count("pk", filter=invalid)
    totals = rows.order_by().values(bucket=day).annotate(**aggregates)
    result = {}
    for row in totals:
        if row.get("unknown"):
            return None
        result[row["bucket"]] = row["total"]
    return result


def _missing_initial_payment(start, end):
    # Contracts issued before memberships/0021 can lack a payment schedule.
    # Issuance identifies a gap, never an amount or a collection date.
    first = CSAPurchasePayment.objects.filter(
        installment_sequence=1, status=CSAPurchasePaymentStatus.CONFIRMED
    )
    return (
        CSAContract.objects.filter(issued_at__gte=start, issued_at__lt=end)
        .filter(
            (
                Q(source=CSAContractSource.ONLINE)
                & ~Exists(first.filter(purchase_request_id=OuterRef("purchase_request_id")))
            )
            | (
                Q(source=CSAContractSource.ADMIN_MANUAL)
                & ~Exists(first.filter(membership_id=OuterRef("membership_id")))
            )
        )
        .exists()
    )


def _receipts(boundaries):
    start, end = boundaries[0], boundaries[-1]
    if _missing_initial_payment(start, end) or has_unmatched_payment_confirmation(
        start=start, end=end
    ):
        return None
    # Preparation fixes total_vnd before record_payment. Refunds retain both
    # that total and payment_received_at. Never sum replayable action rows.
    # Shipping is collected for delivery and is not revenue.
    goods = F("total_vnd") - F("shipping_fee_vnd")
    store = _daily_amounts(
        StoreOrder.objects.all(),
        "payment_received_at",
        goods,
        boundaries,
        invalid=~Q(payment_status__in=PAID_PAYMENT_STATUSES),
    )
    # A refund counts on the day it was made, so it never changes earlier days. A cancelled
    # order gives back all its goods; a return gives back what was approved, in coins or by
    # hand. A deleted order was a mistake: one paid in coins leaves its day altogether.
    cancelled = StoreOrder.objects.filter(
        status=StoreOrderStatus.CANCELLED, payment_status=StorePaymentStatus.REFUNDED
    )
    refunds = Counter(_daily_amounts(cancelled, "cancelled_at", goods, boundaries))
    returned = StoreReturnRequest.objects.filter(status=StoreReturnStatus.APPROVED)
    refunds.update(_daily_amounts(returned, "decided_at", "refund_vnd", boundaries))
    csa = _daily_amounts(
        CSAPurchasePayment.objects.filter(status=CSAPurchasePaymentStatus.CONFIRMED),
        "confirmed_at",
        "amount_paid",
        boundaries,
        invalid=Q(amount_paid__isnull=True),
    )
    if store is None or csa is None:
        return None
    days = [
        {
            "date": start.date().isoformat(),
            "store_vnd": str(store.get(i, 0)),
            "csa_vnd": str(csa.get(i, 0)),
            "store_refund_vnd": str(refunds.get(i, 0)),
        }
        for i, start in enumerate(boundaries[:-1])
    ]
    last = len(days) - 1
    return {"days": days, "today_total_vnd": str(store.get(last, 0) + csa.get(last, 0))}


def _rounds(now):
    rows = CSARound.objects.all()
    upcoming = filter_rounds_by_status(rows, "open", now=now) | filter_rounds_by_status(
        rows, "scheduled", now=now
    )
    occurrences = upcoming.only(
        "name", "published_at", "cancelled_at", "opens_at", "closes_at", "delivery_date"
    ).order_by("delivery_date", "opens_at", "pk")[:ROUND_LIMIT]
    return [
        {
            "id": str(row.pk),
            "name": row.name,
            "status": round_status(row, now),
            "opens_at": row.opens_at.astimezone(VIETNAM).isoformat(),
            "closes_at": row.closes_at.astimezone(VIETNAM).isoformat(),
            "delivery_date": row.delivery_date.isoformat(),
            "progress": None,
        }
        for row in occurrences
    ]


def _customers(today):
    # Skip ranking for accounts without any membership. Both reads share one_snapshot.
    members = User.objects.filter(pk__in=Membership.objects.values("user_id"))
    users = with_csa_representative(members, as_of=today)
    groups = (
        users.order_by().values(state=F("csa_representative_status")).annotate(total=Count("pk"))
    )
    counts = {row["state"]: row["total"] for row in groups}
    return {
        state.value: counts.get(state, 0)
        for state in (MembershipStatus.ACTIVE, MembershipStatus.SCHEDULED, MembershipStatus.FROZEN)
    }, User.objects.count()


def _out_of_stock(now, locale):
    products = (
        Product.objects.filter(public_product_filter(contract_version=2))
        .values(
            "pk",
            "sale_mode",
            name=Coalesce(localized_product_name(locale), F("sku")),
            unit_label=F(f"unit_label_{locale}"),
        )
        .order_by("name", "pk")
    )
    result = []
    # Keep three UNION branches within SQLite’s parameter budget.
    scan_size = PRODUCT_SCAN_BATCH_SIZE if connection.vendor == "mysql" else SQLITE_SCAN_BATCH_SIZE
    remaining = products
    size = PRODUCT_BATCH_SIZE
    while page := list(remaining[: size + 1]):
        batch = page[:size]
        capacity = inventory_capacity([row["pk"] for row in batch], now=now)
        for row in batch:
            # The ledger sums free quantities per farm. For nonnegative
            # quantities that sum is zero exactly when the maximum is zero.
            if capacity.maximum(row["pk"]) == 0:
                result.append(
                    {
                        "product_id": str(row["pk"]),
                        "name": row["name"],
                        "sale_mode": row["sale_mode"],
                        "unit_label": row["unit_label"],
                        "sellable": 0,
                    }
                )
                if len(result) == STOCK_LIMIT:
                    return result
        if len(page) <= size:
            break
        size = scan_size
        last = batch[-1]
        remaining = products.filter(
            Q(name__gt=last["name"]) | Q(name=last["name"], pk__gt=last["pk"])
        )
    return result


def build_admin_dashboard(*, now: datetime, locale: str) -> dict:
    now = now.astimezone(VIETNAM)
    with timezone.override(VIETNAM), one_snapshot():
        end = local_day_start(now.date() + timedelta(days=1))
        boundaries = [end - timedelta(days=i) for i in range(RECEIPT_DAYS, -1, -1)]
        customers, total = _customers(now.date())
        return {
            "as_of": now.isoformat(),
            "today": now.date().isoformat(),
            "orders": _orders(now, boundaries[-2], end),
            "receipts": _receipts(boundaries),
            "csa": {
                **customers,
                "purchase_pending_approval": csa_purchase_admin_queryset()
                .filter(status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED)
                .count(),
                "rounds": _rounds(now),
            },
            "users": {"total": total},
            "stock": {
                "pending_supply_requests": FarmSupplyRequest.objects.filter(
                    status=FarmSupplyRequest.Status.PENDING
                ).count(),
                "out_of_stock_products": _out_of_stock(now, locale),
            },
        }
