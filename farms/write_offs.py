"""Stock that leaves a batch without a sale: expiry, cancellation, damage and loss."""

import uuid
from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from commerce.models import Product, StoreStockMovement
from content.services import audit
from farms.models import (
    Farm,
    FarmProduct,
    FarmProductStockBatch,
    FarmStockWriteOff,
    FarmStockWriteOffKind,
)
from farms.stock import (
    batch_net_sold,
    batch_remaining_units,
    consumed_by_batch,
    stock_batch_retired_on,
    stock_movement_totals,
    written_off_by_batch,
)


def closed_stock_batch_q(*, today):
    """Batches whose remaining stock can never be sold again.

    Deactivating a Farm does not close its batches, because the Farm can be
    reactivated; they still close when they expire or are cancelled.
    """
    historical = Q(farm_product__removed_at__isnull=False) | ~Q(
        supply_generation=F("farm_product__supply_generation")
    )
    return Q(cancelled_at__isnull=False) | Q(end_date__lt=today) | historical


def stock_batch_closing(batch, *, today):
    """Return the write-off kind and effective date for a closed batch.

    The kind is the status the batch list shows: a batch that ended before its supply was
    removed expired, it was not cancelled. An expired batch is written off on its last
    selling day: the nightly run records it after midnight, but the stock left with the day.
    """
    if batch.cancelled_at is not None:
        return FarmStockWriteOffKind.CANCELLED, timezone.localdate(batch.cancelled_at)
    retired_on = stock_batch_retired_on(batch, today=today)
    if retired_on is not None and batch.end_date >= retired_on:
        return FarmStockWriteOffKind.CANCELLED, retired_on
    if batch.end_date < today:
        return FarmStockWriteOffKind.EXPIRED, batch.end_date
    return None, None


def closing_day(batch, effective_date):
    # Stock is received on start_date; it cannot leave the ledger before that.
    return max(effective_date, batch.start_date)


def _pending_closures(*, today, limit):
    return list(
        FarmProductStockBatch.objects.filter(closed_stock_batch_q(today=today))
        .annotate(remaining=batch_remaining_units(batch_net_sold()))
        .filter(remaining__gt=0)
        .order_by("farm_product__product_id", "pk")
        .values_list("pk", "farm_product__product_id", "farm_product_id", "farm_product__farm_id")[
            :limit
        ]
    )


def _lock_closing_sources(rows):
    """Lock in the order used by Store writers: Product, source, Farm, then batch."""
    list(
        Product.objects.select_for_update()
        .filter(pk__in={row[1] for row in rows})
        .order_by("pk")
        .only("pk")
    )
    sources = {
        source.pk: source
        for source in FarmProduct.objects.select_for_update()
        .filter(pk__in={row[2] for row in rows})
        .order_by("pk")
    }
    list(Farm.objects.select_for_update().filter(pk__in={row[3] for row in rows}).order_by("pk"))
    batches = list(
        FarmProductStockBatch.objects.select_for_update()
        .filter(pk__in={row[0] for row in rows})
        .order_by("pk")
    )
    for batch in batches:
        batch.farm_product = sources[batch.farm_product_id]
    return batches


def close_stock_batches(*, limit=500, now=None):
    """Write off what is left in closed batches. Safe to rerun and to run concurrently.

    What was in the batch on the day it closed is written off on that day. A cancelled
    approved order can restock a batch after it closed; those late units are written off
    on the day the run finds them, so the closing day never goes below zero.
    """
    rows = _pending_closures(today=timezone.localdate(now or timezone.now()), limit=limit)
    by_product = {}
    for row in rows:
        by_product.setdefault(row[1], []).append(row)
    written = 0
    for product_rows in by_product.values():
        written += _close_product_batches(product_rows, now=now)
    return written


# Batches per statement: SQLite refuses an expression deeper than 1000 terms.
NET_SOLD_CHUNK = 100


def net_sold_through(batch_ids_by_day):
    """Net sold per batch by the end of a given Vietnam day: ``{batch_id: day}``.

    One statement per ``NET_SOLD_CHUNK`` batches, each batch with its own day.
    """
    sold = dict.fromkeys(batch_ids_by_day, 0)
    pairs = list(batch_ids_by_day.items())
    for start in range(0, len(pairs), NET_SOLD_CHUNK):
        through = Q()
        for batch_id, day in pairs[start : start + NET_SOLD_CHUNK]:
            until = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
            through |= Q(batch_id=batch_id, created_at__lt=until)
        for row in stock_movement_totals(StoreStockMovement.objects.filter(through)):
            sold[row["batch_id"]] = row["net_sold"]
    return sold


@transaction.atomic
def _close_product_batches(rows, *, now=None):
    batches = _lock_closing_sources(rows)
    # Read the day once the locks are held: a run that waited past midnight dates late
    # returns on the day they came back, not on the day it started.
    today = timezone.localdate(now or timezone.now())
    batch_ids = [batch.pk for batch in batches]
    consumed = consumed_by_batch(batch_ids)
    already = written_off_by_batch(batch_ids)
    closings = {}
    for batch in batches:
        kind, effective_date = stock_batch_closing(batch, today=today)
        if kind is not None and batch.quantity_units - consumed.get(batch.pk, 0) > 0:
            closings[batch.pk] = kind, closing_day(batch, effective_date)
    sold_by_close = net_sold_through({pk: day for pk, (_, day) in closings.items()})
    written = 0
    for batch in batches:
        if batch.pk not in closings:
            continue
        kind, closed_on = closings[batch.pk]
        written_off = already.get(batch.pk, 0)
        remaining = batch.quantity_units - consumed.get(batch.pk, 0)
        # Units in the batch when it closed leave on that day; units returned later leave
        # on the day they are found, so no day between them goes below zero.
        at_close = min(
            remaining, max(0, batch.quantity_units - sold_by_close[batch.pk] - written_off)
        )
        parts = [(at_close, closed_on), (remaining - at_close, today)]
        if closed_on == today:
            parts = [(remaining, today)]
        for index, (quantity, effective_date) in enumerate(part for part in parts if part[0]):
            # Equal keys for equal history make a concurrent second run a no-op.
            suffix = ":late" if index else ""
            key = uuid.uuid5(batch.pk, f"close:{kind}:{written_off}{suffix}")
            _, created = FarmStockWriteOff.objects.get_or_create(
                batch=batch,
                idempotency_key=key,
                defaults={
                    "kind": kind,
                    "quantity": quantity,
                    "effective_date": effective_date,
                },
            )
            written += int(created)
    return written


@transaction.atomic
def create_stock_write_off(
    *,
    farm_id,
    product_id,
    batch_id,
    actor,
    expected_version,
    kind,
    quantity,
    reason,
    idempotency_key,
    sale_mode=None,
    contract_version=1,
    authorize_write=None,
):
    """Record damaged or lost stock from a sellable batch.

    Like the other writes with an idempotency key, ``authorize_write`` checks the
    Admin again once the locks are held: the request may have waited for them.
    """
    from commerce.contract import require_weight_contract
    from farms.services import (
        FarmConflict,
        _locked_current_batch,
        _locked_supply,
        ensure_batch_change_keeps_holds,
        require_open_stock_batch,
        schedule_store_revalidation,
        validate_supply_sale_mode,
    )

    source = _locked_supply(farm_id, product_id)
    if authorize_write is not None:
        actor = authorize_write()
    replay = (
        FarmStockWriteOff.objects.select_related("batch")
        .filter(batch_id=batch_id, idempotency_key=idempotency_key)
        .first()
    )
    if replay is not None:
        # The batch keeps the unit it was written off in, even if the product changed.
        recorded_mode = replay.batch.sale_mode_snapshot
        if (replay.kind, replay.quantity, replay.reason) != (kind, quantity, reason) or (
            sale_mode is not None and sale_mode != recorded_mode
        ):
            raise FarmConflict("idempotency_conflict")
        require_weight_contract(recorded_mode, contract_version)
        return replay
    validate_supply_sale_mode(
        source.product, sale_mode=sale_mode, contract_version=contract_version
    )
    batch = _locked_current_batch(source, batch_id, expected_version)
    decision_at = timezone.now()
    require_open_stock_batch(batch, today=timezone.localdate(decision_at))
    remaining = max(0, batch.quantity_units - consumed_by_batch([batch.pk]).get(batch.pk, 0))
    if quantity > remaining:
        raise FarmConflict("write_off_exceeds_remaining", context={"remaining_quantity": remaining})
    # Writing off stock is the same reservation check as lowering the batch quantity.
    ensure_batch_change_keeps_holds(
        source,
        batch,
        contract_version=contract_version,
        quantity_units=batch.quantity_units - quantity,
        now=decision_at,
    )
    write_off = FarmStockWriteOff.objects.create(
        batch=batch,
        kind=kind,
        quantity=quantity,
        effective_date=max(timezone.localdate(decision_at), batch.start_date),
        reason=reason,
        idempotency_key=idempotency_key,
        actor=actor,
    )
    batch.version += 1
    batch.save(update_fields=["version", "updated_at"])
    audit(
        actor=actor,
        action="farm.stock_batch.write_off",
        entity=batch,
        context={
            "write_off_id": str(write_off.pk),
            "kind": kind,
            "quantity": quantity,
            "reason": reason,
        },
    )
    schedule_store_revalidation(slugs=[source.product.slug])
    return write_off
