from datetime import UTC, date, timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from commerce.models import StoreStockAllocation, StoreStockMovement
from content.models import ContentAuditLog
from farms.models import FarmProduct, FarmProductStockBatch
from tests.db_assertions import rejected_by_check
from tests.farm_source_helpers import readd_source, remove_source
from tests.historical_csa_helpers import (
    legacy_cancel_order,
    legacy_membership,
    legacy_selection,
    legacy_store_history,
)
from tests.store_order_migrations import PAYMENT_AFTER_DELIVERY, migrate_to_latest
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

LEGACY = ("farms", "0004_repair_missing_legacy_supply_table")
EXPAND = ("farms", "0005_farm_product_lifecycle_expand")
BACKFILL = ("farms", "0006_farm_product_lifecycle_backfill")
COMPLETE = ("farms", "0007_farm_product_lifecycle_constraints")
CLASSIFICATION = "farm.product.lifecycle_backfill"


def restore_leaf_migrations(latest):
    migrate_to_latest(connection)
    assert not MigrationExecutor(connection).migration_plan(latest)
    with connection.cursor() as cursor:
        columns = connection.introspection.get_table_description(
            cursor, FarmProductStockBatch._meta.db_table
        )
    assert {field.column for field in FarmProductStockBatch._meta.concrete_fields} <= {
        column.name for column in columns
    }


@pytest.fixture
def historical_allocated_order(
    active_user, store_product, empty_user_csa_schema_reverse, monkeypatch
):
    """Populate the ownership schema understood by the frozen Farm cutover."""
    now = timezone.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(timezone, "now", lambda: now)
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("memberships", "0045_farm_stock_assignment"), PAYMENT_AFTER_DELIVERY])
        apps = (
            MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        )
        member, quota = legacy_membership(apps, user=active_user, product=store_product)
        apps.get_model("commerce", "Product").objects.filter(pk=store_product.pk).update(
            csa_quota_cost=1
        )
        selection = legacy_selection(apps, membership=member, quota=quota, product=store_product)
        order, _ = legacy_store_history(
            apps,
            user=active_user,
            product=store_product,
            quota=quota,
            native_selection=selection,
        )
        assert (
            selection.order_id == order.pk
            and selection.current_usage.csa_selection_id == selection.pk
        )
        assert selection.current_usage.store_order_id is None
        assert not order.lines.get().quota_reservations.exists()
        assert not order.lines.get().stock_reservations.exists()
        assert selection.state == "locked" and selection.current_usage.status == "applied"
        assert order.shipping_discount_reason == "csa_round"
        assert order.payment_status == "not_required" and order.total_vnd == 0
        assert quota.__class__.objects.get(pk=quota.pk).remaining_units == 2
        yield active_user, store_product, order, now, apps, selection
    finally:
        # Finish the historical Farm policy before crossing U03's one-way cutover.
        try:
            MigrationExecutor(connection).migrate([COMPLETE])
        finally:
            restore_leaf_migrations(latest)


@pytest.mark.django_db(transaction=True)
def test_lifecycle_cutover_and_reapply_preserve_archive_ledger_and_classification(
    historical_allocated_order, monkeypatch
):
    actor, product, order, now, apps, selection = historical_allocated_order
    usage = legacy_cancel_order(apps, order=order, actor=actor, reason="No harvest")
    selection.refresh_from_db()
    usage.refresh_from_db()
    assert selection.state == "cancelled" and selection.current_usage_id is None
    assert usage.status == "reversed" and usage.reversal.reason == "No harvest"
    assert usage.reversal.actor_id == actor.pk and usage.reversed_at == now
    assert order.cancelled_at == now and order.cancelled_by_id == actor.pk
    assert order.actions.filter(action="cancel", actor_id=actor.pk).count() == 1
    assert selection.events.filter(action="cancelled").count() == 1
    assert not selection.stock_holds.exists() and not selection.quota_holds.exists()
    assert apps.get_model("memberships", "MembershipCycleQuota").objects.get().remaining_units == 4
    assert list(StoreStockMovement.objects.values_list("kind", "quantity")) == [("sale", 2)]
    allocations = list(StoreStockAllocation.objects.values())
    movements = list(StoreStockMovement.objects.values())
    assert allocations and movements
    native_models = {
        "commerce": ("StoreOrder", "StoreOrderLine", "StoreOrderAction"),
        "memberships": (
            "CSARound",
            "CSASelection",
            "CSASelectionLine",
            "CSASelectionEvent",
            "MembershipUsageOrder",
            "MembershipUsageLine",
            "MembershipUsageAllocation",
            "MembershipUsageReversal",
            "MembershipCycleQuota",
        ),
    }

    def native_history():
        return {
            f"{app}.{name}": list(apps.get_model(app, name).objects.order_by("pk").values())
            for app, names in native_models.items()
            for name in names
        }

    original_native_history = native_history()
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    legacy_targets = [
        node for node in latest if node[0] not in {"commerce", "farms", "memberships"}
    ] + [
        LEGACY,
        ("memberships", "0045_farm_stock_assignment"),
        PAYMENT_AFTER_DELIVERY,
    ]
    try:
        executor.migrate(legacy_targets)
        historical = executor.loader.project_state(legacy_targets).apps
        Source = historical.get_model("farms", "FarmProduct")
        Batch = historical.get_model("farms", "FarmProductStockBatch")
        Archive = historical.get_model("farms", "LegacyFarmWeeklySupply")
        Farm = historical.get_model("farms", "Farm")
        dormant_farm = Farm.objects.create(
            name_en="Dormant farm", name_vi="Trại nghỉ", is_active=False
        )
        active = Source.objects.create(farm_id=dormant_farm.pk, product_id=product.pk)
        disabled = Source.objects.exclude(pk=active.pk).get(product_id=product.pk)
        Source.objects.filter(pk=disabled.pk).update(is_active=False)
        first_day = date(2026, 1, 5)
        for offset, cancelled_at in [(0, None), (7, now)]:
            Batch.objects.create(
                farm_product=disabled,
                start_date=first_day + timedelta(days=offset),
                end_date=first_day + timedelta(days=offset + 6),
                quantity_units=7,
                cancelled_at=cancelled_at,
                version=2 if cancelled_at else 1,
            )
        Archive.objects.create(farm_product=disabled, week_start=first_day, quantity_units=0)
        original_batches = list(Batch.objects.order_by("pk").values())
        original_archive = list(Archive.objects.values())
        legacy_audit = ContentAuditLog.objects.create(
            action="farm.product.update",
            entity_type="farmproduct",
            entity_id=str(disabled.pk),
            actor=actor,
            context={"is_active": False},
        )

        MigrationExecutor(connection).migrate([EXPAND])
        ExpandedSource = executor.loader.project_state([EXPAND]).apps.get_model(
            "farms", "FarmProduct"
        )
        assert ExpandedSource.objects.values_list("removed_at", "supply_generation").get(
            pk=disabled.pk
        ) == (None, 1)
        MigrationExecutor(connection).migrate([BACKFILL])

        def assert_cutover_data():
            cutover = (
                MigrationExecutor(connection)
                ._create_project_state(with_applied_migrations=True)
                .apps
            )
            CutoverSource = cutover.get_model("farms", "FarmProduct")
            CutoverBatch = cutover.get_model("farms", "FarmProductStockBatch")
            assert CutoverSource.objects.values_list(
                "is_active", "removed_at", "removed_by_id", "supply_generation", "version"
            ).get(pk=active.pk) == (True, None, None, 1, 1)
            removed = CutoverSource.objects.get(pk=disabled.pk)
            assert (removed.is_active, removed.removed_at, removed.removed_by_id) == (
                False,
                now,
                None,
            )
            assert (removed.supply_generation, removed.version) == (1, 1)
            assert removed.updated_at == disabled.updated_at
            assert list(CutoverBatch.objects.order_by("pk").values()) == [
                {**batch, "supply_generation": 1} for batch in original_batches
            ]
            assert list(Archive.objects.values()) == original_archive
            assert list(StoreStockAllocation.objects.values()) == allocations
            assert list(StoreStockMovement.objects.values()) == movements
            assert native_history() == original_native_history
            assert ContentAuditLog.objects.get(pk=legacy_audit.pk).context == {"is_active": False}
            audit = ContentAuditLog.objects.get(action=CLASSIFICATION, entity_id=str(disabled.pk))
            assert audit.actor_id is None
            assert audit.context == {
                "farm_id": str(disabled.farm_id),
                "product_id": str(disabled.product_id),
                "supply_generation": 1,
                "classified_at": now.isoformat(),
                "provenance": "legacy_disabled_link",
            }
            return audit.pk

        audit_id = assert_cutover_data()
        MigrationExecutor(connection).migrate([COMPLETE])
        assert assert_cutover_data() == audit_id
        MigrationExecutor(connection).migrate(legacy_targets)
        monkeypatch.setattr(timezone, "now", lambda: now + timedelta(hours=2))
        MigrationExecutor(connection).migrate([COMPLETE])
        assert assert_cutover_data() == audit_id
    finally:
        MigrationExecutor(connection).migrate([COMPLETE])


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"supply_generation": 0}, "farms_product_generation_positive"),
        ({"version": 0}, "farms_product_version_positive"),
        ({"is_active": False}, "farms_product_lifecycle_state"),
    ],
)
def test_farm_product_rejects_invalid_lifecycle_state(store_product, values, constraint):
    source = store_product.farm_offers.get()
    rows = FarmProduct.objects.filter(pk=source.pk)
    with rejected_by_check(rows, constraint):
        rows.update(**values)


@pytest.mark.django_db
def test_stock_batch_rejects_zero_supply_generation(store_product):
    batches = FarmProductStockBatch.objects.filter(farm_product__product=store_product)
    with rejected_by_check(batches, "farms_batch_generation_positive"):
        batches.update(supply_generation=0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("readded", [False, True])
def test_lifecycle_rollback_blocks_after_source_has_real_transitions(
    store_product, active_user, readded, settings
):
    settings.CONTENT_FRONTEND_REVALIDATE_URL = ""
    source = store_product.farm_offers.get()
    old_batch_id = source.stock_batches.get().pk
    intent = {
        "farm_id": source.farm_id,
        "product_id": source.product_id,
        "expected_link_id": source.pk,
        "actor": active_user,
    }
    removed = remove_source(**intent, expected_version=source.version)
    if readded:
        readd_source(
            **intent,
            expected_version=removed.version,
            idempotency_key=uuid4(),
        )
    original_audit = list(ContentAuditLog.objects.order_by("pk").values())
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        with pytest.raises(RuntimeError, match="roll forward|compatible backend"):
            executor.migrate([LEGACY])
        failed_rollback = MigrationExecutor(connection)
        assert COMPLETE in failed_rollback.loader.applied_migrations
        historical = failed_rollback._create_project_state(with_applied_migrations=True).apps
        Source = historical.get_model("farms", "FarmProduct")
        Batch = historical.get_model("farms", "FarmProductStockBatch")
        source = Source.objects.get(pk=source.pk)
        assert (source.version, source.supply_generation) == ((3, 2) if readded else (2, 1))
        assert source.is_active is readded
        assert Batch.objects.get(pk=old_batch_id).supply_generation == 1
        assert list(ContentAuditLog.objects.order_by("pk").values()) == original_audit
    finally:
        restore_leaf_migrations(latest)


@pytest.mark.django_db(transaction=True)
def test_lifecycle_cutover_rechecks_disabled_source_with_open_allocation(
    historical_allocated_order,
):
    _actor, _product, order, _now, _apps, selection = historical_allocated_order
    assert selection.state == "locked" and selection.current_usage.status == "applied"
    assert order.status == "pending_delivery"
    executor = MigrationExecutor(connection)
    executor.migrate([LEGACY])
    source = (
        order.lines.get().stock_allocations.values_list("batch__farm_product_id", flat=True).get()
    )
    FarmProduct.objects.filter(pk=source).update(is_active=False)
    try:
        with pytest.raises(RuntimeError, match=str(source)):
            MigrationExecutor(connection).migrate([COMPLETE])
        executor = MigrationExecutor(connection)
        assert EXPAND in executor.loader.applied_migrations
        assert BACKFILL not in executor.loader.applied_migrations
        assert COMPLETE not in executor.loader.applied_migrations
        assert FarmProduct.objects.values_list("is_active", "removed_at").get(pk=source) == (
            False,
            None,
        )
        assert not ContentAuditLog.objects.filter(action=CLASSIFICATION).exists()
    finally:
        FarmProduct.objects.filter(pk=source).update(is_active=True)
        MigrationExecutor(connection).migrate([COMPLETE])
