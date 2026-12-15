from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, time

from django.db import connection, transaction
from django.db.models import (
    BigIntegerField,
    Case,
    Exists,
    F,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Greatest
from django.utils import timezone

from commerce.models import (
    ProductStatus,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockMovementKind,
)
from farms.models import FarmStockWriteOff, FarmSupplyRequestItem

# Stock days stay well inside what dates and their Vietnam/UTC conversion can hold:
# reports and the daily closing step a day past a batch, and back seven hours.
STOCK_DATE_MIN = date(2000, 1, 1)
STOCK_DATE_MAX = date(2099, 12, 31)


@contextmanager
def one_snapshot():
    """Run a report's reads on one snapshot of the data.

    MySQL connections read committed, so each statement would see the writes made
    since the previous one: a total and its page could disagree, or a batch read for
    its label could be gone. A repeatable read sees every statement as of the first.
    """
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost and connection.vendor == "mysql":
            # Applies to the transaction the next statement starts.
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield


def local_day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def stock_batch_source_q():
    return Q(removed_at__isnull=True, product__status=ProductStatus.ACTIVE)


def stock_batch_source_blocker(source):
    if source.removed_at is not None:
        return "farm_product_removed"
    if source.product.status != ProductStatus.ACTIVE:
        return "product_not_selling"
    return None


def stock_batch_status(batch, *, today=None):
    """Sale status of a batch.

    Removing a product from a Farm closes its unsold batches, so a batch of a
    removed or earlier supply is cancelled unless it had already expired.
    """
    current_date = today or timezone.localdate()
    if batch.cancelled_at is not None:
        return "cancelled"
    retired_on = stock_batch_retired_on(batch, today=current_date)
    if retired_on is not None:
        return "expired" if batch.end_date < retired_on else "cancelled"
    if batch.start_date > current_date:
        return "upcoming"
    if batch.end_date < current_date:
        return "expired"
    return "active"


def stock_batch_retired_on(batch, *, today):
    """The day a removed or earlier supply took the batch off sale, or None if it is current.

    Re-adding the product records that day on the earlier supply's batches. Only an
    earlier supply whose removal was never recorded falls back to today.
    """
    if not is_historical_stock_batch(batch):
        return None
    if batch.supply_generation == batch.farm_product.supply_generation:
        retired_at = batch.farm_product.removed_at
    else:
        retired_at = batch.retired_at
    return timezone.localdate(retired_at) if retired_at else today


def is_historical_stock_batch(batch):
    source = batch.farm_product
    return source.removed_at is not None or batch.supply_generation != source.supply_generation


def non_historical_stock_batch_q():
    return Q(
        farm_product__removed_at__isnull=True,
        supply_generation=F("farm_product__supply_generation"),
    )


def stock_batch_records_q(prefix=""):
    """Batches something has happened to, so they are stock history and cannot be deleted.

    A Store allocation, a sale or return, a write-off, or a farmer supply request that
    created the batch.
    """
    batch = OuterRef(f"{prefix}pk")
    return (
        Exists(StoreStockAllocation.objects.filter(batch_id=batch))
        | Exists(StoreStockMovement.objects.filter(batch_id=batch))
        | Exists(FarmStockWriteOff.objects.filter(batch_id=batch))
        | Exists(FarmSupplyRequestItem.objects.filter(approved_batch_id=batch))
    )


OPEN_STOCK_BATCH_STATUSES = ("upcoming", "active")


def deletable_stock_batch_q(*, today):
    """Untouched batches still upcoming or on sale: entered by mistake, so deletable."""
    return (
        Q(cancelled_at__isnull=True, end_date__gte=today)
        & non_historical_stock_batch_q()
        & ~stock_batch_records_q()
    )


def is_current_stock_batch(batch, *, today=None):
    return (
        not is_historical_stock_batch(batch)
        and batch.farm_product.farm.is_active
        and stock_batch_status(batch, today=today) == "active"
    )


def current_stock_batch_q(*, today):
    return (
        Q(cancelled_at__isnull=True, start_date__lte=today, end_date__gte=today)
        & Q(farm_product__farm__is_active=True)
        & non_historical_stock_batch_q()
    )


def stock_movement_totals(movements):
    units = Cast("quantity", BigIntegerField())
    return (
        movements.order_by()
        .values("batch_id")
        .annotate(
            net_sold=Sum(
                Case(
                    When(kind=StoreStockMovementKind.SALE, then=units),
                    default=-units,
                    output_field=BigIntegerField(),
                )
            )
        )
    )


def batch_net_sold():
    movements = stock_movement_totals(StoreStockMovement.objects.filter(batch_id=OuterRef("pk")))
    return Coalesce(
        Subquery(movements.values("net_sold")), Value(0), output_field=BigIntegerField()
    )


def batch_written_off():
    """Units that left the batch without a sale (expiry, cancellation, damage, loss)."""
    totals = (
        FarmStockWriteOff.objects.filter(batch_id=OuterRef("pk"))
        .order_by()
        .values("batch_id")
        .annotate(total=Sum(Cast("quantity", BigIntegerField())))
        .values("total")
    )
    return Coalesce(Subquery(totals), Value(0), output_field=BigIntegerField())


def written_off_by_batch(batch_ids):
    rows = (
        FarmStockWriteOff.objects.filter(batch_id__in=batch_ids)
        .order_by()
        .values("batch_id")
        .annotate(total=Sum("quantity"))
        .values_list("batch_id", "total")
    )
    return dict(rows)


def consumed_by_batch(batch_ids):
    """Net sold plus written-off units per batch: everything no longer in the batch."""
    batch_ids = list(batch_ids)
    rows = stock_movement_totals(StoreStockMovement.objects.filter(batch_id__in=batch_ids))
    consumed = defaultdict(int, rows.values_list("batch_id", "net_sold"))
    for batch_id, units in written_off_by_batch(batch_ids).items():
        consumed[batch_id] += units
    return consumed


def batch_remaining_units(net_sold, written_off=None):
    # The cast avoids unsigned subtraction on MySQL for legacy over-sold batches.
    written_off = batch_written_off() if written_off is None else written_off
    return Greatest(
        Value(0),
        Cast("quantity_units", BigIntegerField()) - net_sold - written_off,
        output_field=BigIntegerField(),
    )


def product_stock_totals_query(batches):
    return (
        batches.order_by()
        .values("farm_product__product_id")
        .annotate(total=Sum(batch_remaining_units(batch_net_sold())))
    )
