"""Read models for stock history and the receipt / sale / write-off ledger.

Every unit in a batch is accounted for by three sources:

* receipt: ``FarmProductStockBatch.quantity_units`` on ``start_date``
* sale and return: ``StoreStockMovement`` on its creation day (Vietnam time)
* write-off: ``FarmStockWriteOff`` on ``effective_date``

so opening + received - sold + returned - written off = closing, for any period.
"""

from collections import defaultdict
from datetime import UTC, timedelta

from django.db import connection
from django.db.models import (
    BigIntegerField,
    Case,
    CharField,
    DateTimeField,
    F,
    Q,
    Sum,
    UUIDField,
    Value,
    When,
)
from django.db.models.functions import Cast, Collate, TruncDate
from django.utils import timezone

from commerce.catalog_filters import product_category_filter
from commerce.inventory import inventory_capacity
from commerce.models import (
    Product,
    ProductTranslation,
    StoreOrder,
    StoreStockMovement,
    StoreStockMovementKind,
)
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
    local_day_start,
    one_snapshot,
    written_off_by_batch,
)
from farms.write_offs import (
    closed_stock_batch_q,
    closing_day,
    net_sold_through,
    stock_batch_closing,
)
from identity.models import User

HISTORY_PAGE_SIZE = 30
LEDGER_PAGE_SIZE = 30
DEFAULT_LEDGER_SORT = "waste_desc"
# Older clients pass the column alone, selecting its default direction.
LEDGER_SORT_DEFAULTS = {"waste": DEFAULT_LEDGER_SORT, "name": "name_asc"}
# A product row needs attention at or above this share of received units wasted.
HIGH_WASTE_RATE = 0.15
WASTE_KINDS = (
    FarmStockWriteOffKind.EXPIRED,
    FarmStockWriteOffKind.DAMAGED,
    FarmStockWriteOffKind.LOST,
)

HISTORY_TYPES = (
    "receipt",
    "sale",
    "return",
    *(kind.value for kind in FarmStockWriteOffKind),
)


def _scope_q(prefix, *, farm_id=None, category_id=None, product_id=None):
    q = Q()
    if farm_id is not None:
        q &= Q(**{f"{prefix}farm_product__farm_id": farm_id})
    if product_id is not None:
        q &= Q(**{f"{prefix}farm_product__product_id": product_id})
    if category_id is not None:
        q &= product_category_filter(category_id, product_path=f"{prefix}farm_product__product")
    return q


# History ---------------------------------------------------------------------------------------


def _history_columns(*, kind, quantity, occurred_at, product, farm, order_id, order_ref, reason):
    return {
        "event_kind": kind,
        "signed_quantity": quantity,
        "occurred_at": occurred_at,
        "event_product_id": product,
        "event_farm_id": farm,
        "event_order_id": order_id,
        "event_order_ref": order_ref,
        "event_reason": reason,
    }


_NO_UUID = Value(None, output_field=UUIDField())
_NO_TEXT = Value("", output_field=CharField())
_FIELDS = (
    "pk",
    "event_kind",
    "signed_quantity",
    "occurred_at",
    "batch_ref",
    "event_product_id",
    "event_farm_id",
    "event_order_id",
    "event_order_ref",
    "event_reason",
    "event_actor_id",
)


# Vietnam is UTC+7 all year; this avoids MySQL time zone tables, as in memberships.
_VIETNAM_OFFSET = timedelta(hours=7)


def _on_ledger_day(day_field):
    """When an event the ledger dates by ``day_field`` happened.

    Its creation time on that Vietnam day, or the start of that day for a record made
    on another day (a receipt entered before its selling start, a backfilled write-off).
    """
    created_day = TruncDate(F("created_at") + _VIETNAM_OFFSET, tzinfo=UTC)
    day_start = Cast(day_field, DateTimeField()) - _VIETNAM_OFFSET
    return Case(
        When(**{day_field: created_day}, then=F("created_at")),
        default=day_start,
        output_field=DateTimeField(),
    )


def _history_sources(*, farm_id, category_id, product_id, types, start, end):
    """Events dated like the ledger: receipts by selling start, write-offs by effect."""

    def window(rows, field, *, start, end):
        if start is not None:
            rows = rows.filter(**{f"{field}__gte": start})
        if end is not None:
            rows = rows.filter(**{f"{field}__lt": end})
        # Compound statements may not order their parts; the page orders the union.
        return rows.order_by()

    start_at = local_day_start(start) if start is not None else None
    end_at = local_day_start(end + timedelta(days=1)) if end is not None else None
    after_end = end + timedelta(days=1) if end is not None else None

    sources = []
    if "receipt" in types:
        rows = window(
            FarmProductStockBatch.objects.filter(
                _scope_q("", farm_id=farm_id, category_id=category_id, product_id=product_id)
            ),
            "start_date",
            start=start,
            end=after_end,
        )
        sources.append(
            rows.annotate(
                **_history_columns(
                    kind=Value("receipt", output_field=CharField()),
                    quantity=Cast("quantity_units", BigIntegerField()),
                    occurred_at=_on_ledger_day("start_date"),
                    product=F("farm_product__product_id"),
                    farm=F("farm_product__farm_id"),
                    order_id=_NO_UUID,
                    order_ref=_NO_TEXT,
                    reason=_NO_TEXT,
                ),
                batch_ref=F("pk"),
                event_actor_id=_NO_UUID,
            ).values_list(*_FIELDS)
        )
    movement_kinds = [
        kind
        for kind, name in (
            (StoreStockMovementKind.SALE, "sale"),
            (StoreStockMovementKind.RESTOCK, "return"),
        )
        if name in types
    ]
    if movement_kinds:
        rows = window(
            StoreStockMovement.objects.filter(
                _scope_q(
                    "batch__", farm_id=farm_id, category_id=category_id, product_id=product_id
                ),
                kind__in=movement_kinds,
            ),
            "created_at",
            start=start_at,
            end=end_at,
        )
        units = Cast("quantity", BigIntegerField())
        sources.append(
            rows.annotate(
                **_history_columns(
                    kind=F("kind"),
                    quantity=units,
                    occurred_at=F("created_at"),
                    product=F("batch__farm_product__product_id"),
                    farm=F("batch__farm_product__farm_id"),
                    order_id=F("line__order_id"),
                    order_ref=F("line__order__reference_code"),
                    # A movement has no reason; this slot carries its cause instead.
                    reason=F("cause"),
                ),
                batch_ref=F("batch_id"),
                event_actor_id=F("actor_id"),
            ).values_list(*_FIELDS)
        )
    write_off_kinds = [kind.value for kind in FarmStockWriteOffKind if kind.value in types]
    if write_off_kinds:
        rows = window(
            FarmStockWriteOff.objects.filter(
                _scope_q(
                    "batch__", farm_id=farm_id, category_id=category_id, product_id=product_id
                ),
                kind__in=write_off_kinds,
            ),
            "effective_date",
            start=start,
            end=after_end,
        )
        sources.append(
            rows.annotate(
                **_history_columns(
                    kind=F("kind"),
                    quantity=Cast("quantity", BigIntegerField()),
                    occurred_at=_on_ledger_day("effective_date"),
                    product=F("batch__farm_product__product_id"),
                    farm=F("batch__farm_product__farm_id"),
                    order_id=_NO_UUID,
                    order_ref=_NO_TEXT,
                    reason=F("reason"),
                ),
                batch_ref=F("batch_id"),
                event_actor_id=F("actor_id"),
            ).values_list(*_FIELDS)
        )
    return sources


def _history_kind(kind):
    if kind == StoreStockMovementKind.SALE:
        return "sale"
    if kind == StoreStockMovementKind.RESTOCK:
        return "return"
    return kind


@one_snapshot()
def stock_history(
    *, farm_id=None, category_id=None, product_id=None, types=None, start=None, end=None, page=1
):
    """One page of stock events, newest first. Filters apply before paging."""
    types = set(types or HISTORY_TYPES)
    sources = _history_sources(
        farm_id=farm_id,
        category_id=category_id,
        product_id=product_id,
        types=types,
        start=start,
        end=end,
    )
    if not sources:
        return [], 0
    rows = sources[0].union(*sources[1:], all=True) if len(sources) > 1 else sources[0]
    total = rows.count()
    offset = (page - 1) * HISTORY_PAGE_SIZE
    events = list(rows.order_by("-occurred_at", "-pk")[offset : offset + HISTORY_PAGE_SIZE])
    return _history_page(events), total


def _history_page(events):
    batches = {
        batch.pk: batch
        for batch in FarmProductStockBatch.objects.filter(pk__in={row[4] for row in events})
    }
    products = _product_labels({row[5] for row in events})
    farms = _farm_labels({row[6] for row in events})
    actors = dict(
        User.objects.filter(pk__in={row[10] for row in events if row[10]}).values_list("pk", "name")
    )
    deleted = set(
        StoreOrder.all_objects.filter(
            pk__in={row[7] for row in events if row[7]}, deleted_at__isnull=False
        ).values_list("pk", flat=True)
    )
    page = []
    for (
        pk,
        kind,
        quantity,
        occurred_at,
        batch_id,
        product,
        farm,
        order,
        ref,
        reason,
        actor,
    ) in events:
        kind = _history_kind(kind)
        # Sales and returns carry their movement cause where other events keep a reason.
        cause = None
        if kind in ("sale", "return"):
            cause, reason = reason or None, ""  # StoreStockMovementCause, "" is the plain flow
        batch = batches[batch_id]
        page.append(
            {
                "id": f"{kind}:{pk}",
                "type": kind,
                "occurred_at": occurred_at.isoformat(),
                "quantity": quantity if kind in ("receipt", "return") else -quantity,
                "product": products[product],
                "farm": farms[farm],
                "batch": {
                    "id": str(batch.pk),
                    "start_date": batch.start_date.isoformat(),
                    "end_date": batch.end_date.isoformat(),
                    "sale_mode": batch.sale_mode_snapshot,
                    "unit_label_vi": batch.unit_label_vi_snapshot,
                    "unit_label_en": batch.unit_label_en_snapshot,
                },
                "order": (
                    {"id": str(order), "reference_code": ref, "deleted": order in deleted}
                    if order
                    else None
                ),
                "reason": reason,
                "cause": cause,
                "actor": {"id": str(actor), "name": actors.get(actor, "")} if actor else None,
            }
        )
    return page


def _product_labels(product_ids):
    names = defaultdict(dict)
    for product_id, locale, name in ProductTranslation.objects.filter(
        product_id__in=product_ids
    ).values_list("product_id", "locale", "name"):
        names[product_id][locale] = name
    labels = {}
    for product in Product.objects.filter(pk__in=product_ids).only(
        "pk", "sku", "sale_mode", "unit_size", "unit_label_vi", "unit_label_en"
    ):
        own = names[product.pk]
        labels[product.pk] = {
            "id": str(product.pk),
            "sku": product.sku,
            "name_vi": own.get("vi") or own.get("en") or product.sku,
            "name_en": own.get("en") or own.get("vi") or product.sku,
            "sale_mode": product.sale_mode,
            # Batch rows carry the size too: two sizes may share a label.
            "unit_size": str(product.unit_size),
            "unit_label_vi": product.unit_label_vi,
            "unit_label_en": product.unit_label_en,
        }
    return labels


def _farm_labels(farm_ids):
    return {
        farm.pk: {"id": str(farm.pk), "name_vi": farm.name_vi, "name_en": farm.name_en}
        for farm in Farm.objects.filter(pk__in=farm_ids).only("pk", "name_vi", "name_en")
    }


# Ledger ----------------------------------------------------------------------------------------

LEDGER_NUMBERS = (
    "opening",
    "received",
    "sold",
    "returned",
    *(kind.value for kind in FarmStockWriteOffKind),
    "closing",
)


def _sum_when(condition, field):
    return Sum(
        Case(
            When(condition, then=Cast(field, BigIntegerField())),
            default=Value(0),
            output_field=BigIntegerField(),
        )
    )


UNIT_FIELDS = ("sale_mode", "unit_size", "unit_label_vi", "unit_label_en")


def _exact(field):
    """A text column grouped by its exact characters.

    MySQL's default collation would put "bó" with "bo" and "Pack" with "pack".
    """
    if connection.vendor == "mysql":
        return Collate(F(field), "utf8mb4_bin")
    return F(field)


def _unit_values(prefix):
    """The unit stored on each batch, as ``values()`` keyword arguments."""
    return {
        f"unit_{field}": F(f"{prefix}{field}_snapshot")
        if field == "unit_size"
        else _exact(f"{prefix}{field}_snapshot")
        for field in UNIT_FIELDS
    }


def _unit(row):
    return tuple(row[f"unit_{field}"] for field in UNIT_FIELDS)


def unit_label(unit):
    sale_mode, unit_size, label_vi, label_en = unit
    return {
        "sale_mode": sale_mode,
        "unit_size": str(unit_size),
        "unit_label_vi": label_vi,
        "unit_label_en": label_en,
    }


def _ledger_totals(*, key, farm_id, category_id, product_id, start, end):
    """Per-row period totals. A row is a ``product`` or ``farm`` and the unit of its batches.

    Each batch keeps the unit it was received in. A product that changed its sale mode
    keeps its earlier batches on their own rows, so units are never added together.
    """
    start_at, end_at = local_day_start(start), local_day_start(end + timedelta(days=1))
    totals = defaultdict(lambda: dict.fromkeys(LEDGER_NUMBERS, 0))

    batch_key = f"farm_product__{key}_id"
    for row in (
        FarmProductStockBatch.objects.filter(
            _scope_q("", farm_id=farm_id, category_id=category_id, product_id=product_id)
        )
        .order_by()
        .values(batch_key, **_unit_values(""))
        .annotate(
            before=_sum_when(Q(start_date__lt=start), "quantity_units"),
            within=_sum_when(Q(start_date__gte=start, start_date__lte=end), "quantity_units"),
        )
    ):
        own = totals[row[batch_key], _unit(row)]
        own["opening"] += row["before"] or 0
        own["received"] += row["within"] or 0

    movement_key = f"batch__farm_product__{key}_id"
    sale, restock = StoreStockMovementKind.SALE, StoreStockMovementKind.RESTOCK
    for row in (
        StoreStockMovement.objects.filter(
            _scope_q("batch__", farm_id=farm_id, category_id=category_id, product_id=product_id)
        )
        .filter(created_at__lt=end_at)
        .order_by()
        .values(movement_key, **_unit_values("batch__"))
        .annotate(
            sold_before=_sum_when(Q(kind=sale, created_at__lt=start_at), "quantity"),
            returned_before=_sum_when(Q(kind=restock, created_at__lt=start_at), "quantity"),
            sold=_sum_when(Q(kind=sale, created_at__gte=start_at), "quantity"),
            returned=_sum_when(Q(kind=restock, created_at__gte=start_at), "quantity"),
        )
    ):
        own = totals[row[movement_key], _unit(row)]
        own["opening"] += (row["returned_before"] or 0) - (row["sold_before"] or 0)
        own["sold"] += row["sold"] or 0
        own["returned"] += row["returned"] or 0

    for row in (
        FarmStockWriteOff.objects.filter(
            _scope_q("batch__", farm_id=farm_id, category_id=category_id, product_id=product_id)
        )
        .filter(effective_date__lte=end)
        .order_by()
        .values(movement_key, "kind", **_unit_values("batch__"))
        .annotate(
            before=_sum_when(Q(effective_date__lt=start), "quantity"),
            within=_sum_when(Q(effective_date__gte=start), "quantity"),
        )
    ):
        own = totals[row[movement_key], _unit(row)]
        own["opening"] -= row["before"] or 0
        own[row["kind"]] += row["within"] or 0

    for own in totals.values():
        _close(own)
    return totals


def _close(own):
    own["closing"] = (
        own["opening"]
        + own["received"]
        - own["sold"]
        + own["returned"]
        - sum(own[kind.value] for kind in FarmStockWriteOffKind)
    )
    received = own["received"]
    waste = sum(own[kind.value] for kind in WASTE_KINDS)
    # Rounded down, in whole numbers: a shown rate reaches the threshold only when the
    # real one does (14.999% stays under 15%).
    own["waste_rate"] = (waste * 10000 // received) / 10000 if received else None


def _reserved_and_sellable(*, key, farm_id, product_id, keys, now, capacity=None):
    """Current holds and free stock for the rows of one page."""
    if capacity is None:
        product_ids = list(keys) if key == "product" else [product_id]
        capacity = inventory_capacity(product_ids, now=now)
    live = {}
    for value in keys:

        def matches(pair, value=value):
            pid, fid = pair
            return (
                pid == value if key == "product" else (pid == product_id and fid == value)
            ) and (farm_id is None or fid == farm_id)

        if key == "product" and farm_id is None:
            # All holds of the product count, including those not yet placed at a Farm.
            reserved = capacity.total_demand.get(value, 0)
        else:
            # Holds stay with their Farm even when its stock ran out.
            reserved = sum(units for pair, units in capacity.assigned.items() if matches(pair))
        live[value] = {
            "reserved": reserved,
            "sellable": sum(
                capacity.remaining(*pair) for pair in capacity.physical if matches(pair)
            ),
        }
    return live


def _unclosed(*, key, farm_id, category_id, product_id, end, now):
    """Units the period's closing still counts, though their batch closed by ``end``.

    The daily closing writes them off; until it runs, the closing of a period that
    includes the closing day is not final. A batch closing after ``end`` does not touch
    the period.
    """
    today = timezone.localdate(now)
    closing = {}
    for batch in (
        FarmProductStockBatch.objects.filter(
            _scope_q("", farm_id=farm_id, category_id=category_id, product_id=product_id),
            closed_stock_batch_q(today=today),
            start_date__lte=end,
        )
        .select_related("farm_product")
        .annotate(remaining=batch_remaining_units(batch_net_sold()))
        .filter(remaining__gt=0)
    ):
        _, closed_on = stock_batch_closing(batch, today=today)
        if closed_on is not None and (day := closing_day(batch, closed_on)) <= end:
            closing[batch] = day
    # Like the closing run: units returned after the closing day leave on the day the run
    # finds them, so a period that ended before today counts only what was left at close.
    past = [batch for batch in closing if end < today]
    sold = net_sold_through({batch.pk: closing[batch] for batch in past})
    written_off = written_off_by_batch([batch.pk for batch in past])
    unclosed = defaultdict(int)
    for batch in closing:
        units = batch.remaining
        if end < today:
            at_close = batch.quantity_units - sold[batch.pk] - written_off.get(batch.pk, 0)
            units = min(units, max(0, at_close))
        if units:
            unit = tuple(getattr(batch, f"{field}_snapshot") for field in UNIT_FIELDS)
            unclosed[getattr(batch.farm_product, f"{key}_id"), unit] += units
    return unclosed


def _search_product_ids(search):
    search = search.strip()
    if not search:
        return None
    named = ProductTranslation.objects.filter(name__icontains=search).values("product_id")
    return set(
        Product.objects.filter(Q(sku__icontains=search) | Q(pk__in=named)).values_list(
            "pk", flat=True
        )
    )


def _ordered_ledger_keys(keys, *, sort, labels, totals, current_unit):
    """Keep ties stable across pages, including historical units with the same sale mode."""
    sort = LEDGER_SORT_DEFAULTS.get(sort, sort)
    reverse_name = sort == "name_desc"

    def name_key(key):
        value, unit = key
        # Reversing the name order must still put the current unit first.
        is_current = unit == current_unit(key)
        return (
            labels[value]["name_vi"].casefold(),
            value,
            is_current if reverse_name else not is_current,
            unit,
        )

    if sort in ("name_asc", "name_desc"):
        return sorted(keys, key=name_key, reverse=reverse_name)

    def waste_key(key):
        rate = totals[key]["waste_rate"]
        # No receipts means no rate, distinct from 0% and last in both directions.
        if rate is not None and sort == "waste_desc":
            rate = -rate
        return rate is None, rate, *name_key(key)

    return sorted(keys, key=waste_key)


@one_snapshot()
def stock_ledger(
    *,
    start,
    end,
    group,
    farm_id=None,
    category_id=None,
    product_id=None,
    search="",
    sort=DEFAULT_LEDGER_SORT,
    page=1,
    now=None,
):
    """Ledger rows for one page, the matching row count and a summary of every match.

    ``group=product`` lists products (of one Farm, or of all Farms); units differ between
    products, so the summary counts products that need attention instead of adding units.
    ``group=farm`` lists the Farms of one product; the summary adds up its units, one
    total per unit the product was received in.

    Each row is also split by the unit stored on its batches (``row["unit"]``).
    """
    now = now or timezone.now()
    totals = _ledger_totals(
        key=group,
        farm_id=farm_id,
        category_id=category_id,
        product_id=product_id,
        start=start,
        end=end,
    )
    values = {value for value, _ in totals}
    if group == "product":
        matching = _search_product_ids(search)
        if matching is not None:
            values &= matching
        labels = _product_labels(values)
        current = _current_units(values)
    else:
        labels = _farm_labels(values)
        current = _current_units([product_id])
    values &= set(labels)
    keys = [key for key in totals if key[0] in values]
    units_of = defaultdict(list)
    for value, unit in keys:
        units_of[value].append(unit)

    def current_unit(key):
        return current.get(key[0] if group == "product" else product_id)

    ordered = _ordered_ledger_keys(
        keys, sort=sort, labels=labels, totals=totals, current_unit=current_unit
    )
    offset = (page - 1) * LEDGER_PAGE_SIZE
    page_keys = ordered[offset : offset + LEDGER_PAGE_SIZE]
    # One read of current stock serves the rows, the header and the Farm picker.
    capacity = inventory_capacity([product_id], now=now) if group == "farm" else None
    live = _reserved_and_sellable(
        key=group,
        farm_id=farm_id,
        product_id=product_id,
        keys={value for value, _ in page_keys},
        now=now,
        capacity=capacity,
    )
    unclosed = _unclosed(
        key=group, farm_id=farm_id, category_id=category_id, product_id=product_id, end=end, now=now
    )
    rows = []
    for key in page_keys:
        value, unit = key
        # Live stock is only ever in the current unit; earlier units are history.
        holds_stock = unit == current_unit(key) or (
            current_unit(key) not in units_of[value] and len(units_of[value]) == 1
        )
        rows.append(
            {
                group: labels[value],
                "unit": unit_label(unit),
                **{number: totals[key][number] for number in LEDGER_NUMBERS},
                "waste_rate": totals[key]["waste_rate"],
                "unclosed": unclosed.get(key, 0),
                **(live[value] if holds_stock else {"reserved": 0, "sellable": 0}),
            }
        )
    if group == "product":
        # Units differ between products, so the summary counts products instead.
        summary = {
            "high_waste": len(
                {
                    value
                    for value, unit in keys
                    if (totals[value, unit]["waste_rate"] or 0) >= HIGH_WASTE_RATE
                }
            )
        }
    else:
        by_unit = defaultdict(lambda: dict.fromkeys((*LEDGER_NUMBERS, "unclosed"), 0))
        for key in keys:
            for number in LEDGER_NUMBERS:
                by_unit[key[1]][number] += totals[key][number]
            by_unit[key[1]]["unclosed"] += unclosed.get(key, 0)
        summary = {
            "product": _product_labels([product_id]).get(product_id),
            # One total per unit; the product's current unit first.
            "totals": [
                {"unit": unit_label(unit), **by_unit[unit]}
                for unit in sorted(
                    by_unit, key=lambda unit: (unit != current.get(product_id), str(unit))
                )
            ],
            # The whole product now, whichever Farm or page the rows show.
            "stock": {
                "reserved": capacity.total_demand.get(product_id, 0),
                "sellable": sum(
                    capacity.remaining(*pair) for pair in capacity.physical if pair[0] == product_id
                ),
            },
            "farms": _product_farms(product_id=product_id, farm_id=farm_id, capacity=capacity),
        }
    return rows, len(ordered), summary


def _product_farms(*, product_id, farm_id, capacity):
    """Every Farm to pick for one product: those with batches and those supplying it now.

    A Farm linked to the product before its first batch has no ledger row yet, but it
    still belongs in the product's Farm picker. The picker lists every Farm even when
    ``farm_id`` narrows the rows, so switching Farm does not depend on the period or on
    which ledger page is loaded. ``stock`` is the units at the Farm now, held or free.
    """
    linked = FarmProduct.objects.filter(product_id=product_id)
    supplying = set(linked.filter(removed_at__isnull=True).values_list("farm_id", flat=True))
    with_batches = set(
        linked.filter(stock_batches__isnull=False).values_list("farm_id", flat=True).distinct()
    )
    labels = _farm_labels(supplying | with_batches | ({farm_id} if farm_id else set()))
    return [
        {
            **labels[farm],
            "supplying": farm in supplying,
            "stock": capacity.physical.get((product_id, farm), 0),
        }
        for farm in sorted(labels, key=lambda farm: (labels[farm]["name_vi"].casefold(), str(farm)))
    ]


def _current_units(product_ids):
    return {
        row[0]: tuple(row[1:])
        for row in Product.objects.filter(pk__in=product_ids).values_list("pk", *UNIT_FIELDS)
    }
