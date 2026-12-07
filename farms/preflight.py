"""Current-schema Farm checks; historical migrations retain their frozen policy.

The demand query owns the post-U03 Membership.user relationship, and coverage
subtracts write-offs, which the historical schema did not have. Ledger and schema
checks are reused from the immutable historical implementation.
"""

from django.db import models
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Cast, Round
from django.utils import timezone

from farms.migrations._lifecycle_preflight import (
    SAMPLE_LIMIT,
    STORE_WAITING,
    TERMINAL,
    VIETNAM,
    _check_ledger,
    _check_schema,
    _reject,
    _sum_by,
)
from farms.migrations._lifecycle_preflight import (
    FarmProductLifecyclePreflightError as FarmProductLifecyclePreflightError,
)


def _check_demand(
    line, reservation, quota_reservation, selection, selection_line, hold, quota_hold, *, now
):
    _reject(
        reservation.exclude(product_id=F("line__product_id"), quantity=F("line__quantity")),
        "store_reservation_scope_or_quantity",
    )
    _reject(
        reservation.filter(released_at__isnull=True).exclude(
            line__order__status__in=STORE_WAITING,
            line__order__approved_at__isnull=True,
            line__order__expires_at__isnull=False,
            line__order__csa_selection__isnull=True,
        ),
        "store_unreleased_reservation_state",
    )
    current_store_lines = line.filter(
        order__status__in=STORE_WAITING,
        order__approved_at__isnull=True,
        order__expires_at__gt=now,
        order__csa_selection__isnull=True,
    )
    _reject(
        current_store_lines.exclude(
            Exists(reservation.filter(line_id=OuterRef("pk"), released_at__isnull=True))
        ),
        "store_missing_effective_reservation",
    )
    _reject(
        quota_reservation.filter(
            ~Q(
                cycle_quota__product_snapshot__product_id=F("line__quota_group_id"),
                cycle_quota__cycle__membership__user_id=F("line__order__buyer_user_id"),
                line__quota_group_id__isnull=False,
                line__order__buyer_user_id__isnull=False,
            )
            | Q(released_at__isnull=False, consumed_at__isnull=False)
        ),
        "store_quota_reservation_scope_or_state",
    )
    _reject(
        current_store_lines.annotate(
            reserved_quota=Round(
                Sum(
                    "quota_reservations__units",
                    filter=Q(
                        quota_reservations__released_at__isnull=True,
                        quota_reservations__consumed_at__isnull=True,
                    ),
                    default=0,
                ),
                precision=2,
            )
        ).exclude(reserved_quota=F("quota_units")),
        "store_quota_reservation_total",
    )

    _reject(
        selection.exclude(state__in=("selecting", "locked", "reselecting", "confirmed", *TERMINAL))
        | selection.filter(state="reselecting", reopen_until__isnull=True),
        "csa_selection_state_or_deadline",
    )
    _reject(
        selection.filter(current_usage_id__isnull=False).exclude(
            current_usage__status="applied",
            current_usage__membership_id=F("membership_id"),
        )
        | selection.filter(current_usage__csa_selection_id__isnull=False).exclude(
            pk=F("current_usage__csa_selection_id")
        ),
        "csa_current_usage_scope_or_state",
    )
    _reject(
        hold.exclude(
            Exists(
                selection_line.filter(
                    selection_id=OuterRef("selection_id"),
                    product_id=OuterRef("product_id"),
                    quantity=OuterRef("quantity"),
                )
            )
        ),
        "csa_stock_hold_scope_or_quantity",
    )
    effective_selections = (
        selection.exclude(state__in=TERMINAL)
        .filter(round__cancelled_at__isnull=True)
        .exclude(state="reselecting", reopen_until__lte=now)
    )
    _reject(
        hold.filter(
            selection__in=effective_selections, selection__order__approved_at__isnull=False
        ),
        "csa_hold_after_sale",
    )
    _reject(
        selection_line.filter(
            selection__in=effective_selections, selection__order__approved_at__isnull=True
        ).exclude(
            Exists(
                hold.filter(
                    selection_id=OuterRef("selection_id"), product_id=OuterRef("product_id")
                )
            )
        ),
        "csa_missing_effective_stock_hold",
    )
    _reject(
        selection_line.filter(selection__in=effective_selections).exclude(
            snapshot__has_keys=("quota_group_id", "quota_cost"),
        ),
        "csa_stock_hold_snapshot_missing",
    )
    _reject(
        selection_line.filter(
            selection__state__in=("locked", "confirmed"), selection__order_id__isnull=False
        ).exclude(
            Exists(
                line.filter(
                    order_id=OuterRef("selection__order_id"),
                    product_id=OuterRef("product_id"),
                    quantity=OuterRef("quantity"),
                )
            )
        ),
        "csa_order_line_scope_or_quantity",
    )
    _reject(
        quota_hold.exclude(
            Q(selection__membership_id=F("cycle_quota__cycle__membership_id"))
            & Q(selection__membership_id=F("cycle_quota__product_snapshot__membership_id"))
            & Q(selection__state__in=("selecting", "reselecting"))
        ),
        "csa_quota_hold_scope_or_state",
    )
    return (
        reservation.filter(
            released_at__isnull=True,
            line__order__status__in=STORE_WAITING,
            line__order__expires_at__gt=now,
        ),
        hold.filter(selection__in=effective_selections),
    )


def _check_coverage(product, batch, movement, write_off, retail, csa, *, today):
    """Current stock must cover what orders and CSA hold.

    Stock is what each sellable batch has left: received, less net sold and written off.
    """
    eligible = batch.filter(
        farm_product__product_id=OuterRef("pk"),
        farm_product__is_active=True,
        farm_product__farm__is_active=True,
        cancelled_at__isnull=True,
        start_date__lte=today,
        end_date__gte=today,
        supply_generation=F("farm_product__supply_generation"),
    )
    units = Cast("quantity", models.BigIntegerField())
    net_sold = _sum_by(
        movement.filter(batch_id=OuterRef("pk")),
        "batch_id",
        models.Case(models.When(kind="sale", then=units), default=-units),
    )
    left = Cast("quantity_units", models.BigIntegerField()) - net_sold
    if write_off is not None:
        left -= _sum_by(write_off.filter(batch_id=OuterRef("pk")), "batch_id", units)
    stock = _sum_by(eligible, "farm_product__product_id", left)
    demand = _sum_by(retail.filter(product_id=OuterRef("pk")), "product_id", "quantity") + _sum_by(
        csa.filter(product_id=OuterRef("pk")), "product_id", "quantity"
    )
    deficits = product.annotate(available=stock, outstanding=demand).filter(
        available__lt=F("outstanding")
    )
    examples = list(
        deficits.order_by("pk").values_list("pk", "available", "outstanding")[:SAMPLE_LIMIT]
    )
    if examples:
        bounds = ", ".join(
            f"{pk} available={stock} demand={demand}" for pk, stock, demand in examples
        )
        raise FarmProductLifecyclePreflightError(f"coverage_deficit: {bounds}")


def validate_lifecycle_preflight(apps, connection, *, now=None):
    """Validate the current ownership schema without changing persisted data."""

    def rows(app, model):
        return apps.get_model(app, model).objects.using(connection.alias)

    now = now or timezone.now()
    farm, source, batch, archive = (
        rows("farms", name)
        for name in ("Farm", "FarmProduct", "FarmProductStockBatch", "LegacyFarmWeeklySupply")
    )
    product, order, line, reservation, quota_reservation, allocation, movement = (
        rows("commerce", name)
        for name in (
            "Product",
            "StoreOrder",
            "StoreOrderLine",
            "StoreStockReservation",
            "StoreQuotaReservation",
            "StoreStockAllocation",
            "StoreStockMovement",
        )
    )
    round_rows, selection, selection_line, hold, quota_hold = (
        rows("memberships", name)
        for name in (
            "CSARound",
            "CSASelection",
            "CSASelectionLine",
            "CSAStockHold",
            "CSAQuotaHold",
        )
    )
    finalized = _check_schema(
        connection,
        (
            farm,
            source,
            batch,
            archive,
            product,
            order,
            line,
            reservation,
            quota_reservation,
            allocation,
            movement,
            round_rows,
            selection,
            selection_line,
            hold,
            quota_hold,
        ),
    )
    compatible = (
        Q(status="draft", is_active=True, is_published=False)
        | Q(status="active", is_active=True, is_published=True)
        | Q(status="discontinued", is_active=False, is_published=False)
    )
    _reject(product.exclude(compatible), "product_status_legacy_flags")
    _reject(archive.filter(quantity_units__lt=0), "legacy_archive_negative_quantity")
    matching_batch = batch.filter(pk=OuterRef("pk"))
    _reject(
        archive.filter(Exists(matching_batch)).filter(
            Q(quantity_units=0)
            | ~Exists(matching_batch.filter(farm_product_id=OuterRef("farm_product_id")))
        ),
        "legacy_archive_batch_collision",
    )
    _reject(
        batch.filter(
            Q(quantity_units__lte=0) | Q(start_date__gt=F("end_date")) | Q(version__lte=0)
        ),
        "stock_batch_quantity_dates_or_version",
    )
    if "supply_generation" in {field.name for field in batch.model._meta.concrete_fields}:
        if not finalized:
            _reject(source.exclude(version=1, supply_generation=1), "unexpected_source_at_cutover")
            _reject(batch.exclude(supply_generation=1), "unexpected_batch_generation_at_cutover")
        _reject(
            source.filter(Q(supply_generation__lt=1) | Q(version__lt=1)), "source_lifecycle_version"
        )
        _reject(
            batch.filter(
                Q(supply_generation__lt=1)
                | Q(supply_generation__gt=F("farm_product__supply_generation"))
            ),
            "stock_batch_generation",
        )
    try:
        write_offs = rows("farms", "FarmStockWriteOff")
    except LookupError:
        # Before farms 0011 there are no write-offs: the check runs ahead of the upgrade too.
        write_offs = None
    _check_ledger(batch, line, allocation, movement)
    retail, csa = _check_demand(
        line, reservation, quota_reservation, selection, selection_line, hold, quota_hold, now=now
    )
    _check_coverage(
        product,
        batch,
        movement,
        write_offs,
        retail,
        csa,
        today=timezone.localdate(now, timezone=VIETNAM),
    )
