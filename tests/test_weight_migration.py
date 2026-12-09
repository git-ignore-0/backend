"""Rehearse the additive sale-mode migration on an existing UNIT ledger."""

from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import CatalogTreeLock, Product, StoreOrder, StoreOrderLine
from content.models import AdminCreationReceipt
from farms.models import FarmProduct, FarmProductStockBatch, FarmSupplyRequestItem
from tests.store_order_migrations import migrate_to_latest
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save
from tests.test_farm_stock_batches import make_farm
from tests.test_farmer_supply_requests import ADMIN, FARMER, farmer_client, link_url, supply_payload
from tests.test_farms_api import farm_admin_api as farm_admin_api
from tests.test_store_orders import (
    guest_payload,
    make_store_product,
)
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_weight_farms import assert_weight_snapshot
from tests.test_weight_products import conversion_payload
from tests.test_weight_products import convertible_product as convertible_product

pytestmark = pytest.mark.usefixtures("isolated_auth_rate_limits")

LEGACY = ("commerce", "0018_admin_store_order_creation")
EXPANDED = ("commerce", "0019_product_sale_mode")
FARMS_BEFORE_SNAPSHOTS = ("farms", "0009_farmer_supply_requests")
FARMS_WITH_SNAPSHOTS = ("farms", "0010_stock_batch_unit_snapshots")
CHECKOUT = "/api/v1/public/store-checkouts"
CONTRACT_V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}

# Store orders are left out: they cannot cross commerce 0024 (deliver, then pay)
# back to this schema; see tests/store_order_migrations.py.
LEDGER_MODELS = {
    "commerce": ("Product",),
    "farms": ("FarmProductStockBatch", "FarmSupplyRequest", "FarmSupplyRequestItem"),
    "memberships": (
        "CSASelection",
        "CSASelectionLine",
        "CSAStockHold",
        "CSAQuotaHold",
        "MembershipCycleQuota",
    ),
}


def historical_fields(apps):
    return {
        (app, name): tuple(
            field.attname for field in apps.get_model(app, name)._meta.concrete_fields
        )
        for app, names in LEDGER_MODELS.items()
        for name in names
    }


def ledger(apps, fields):
    return {
        (app, name): list(apps.get_model(app, name).objects.order_by("pk").values(*columns))
        for (app, name), columns in fields.items()
    }


def verify_legacy_orm_writes_new_schema(old_apps, product_id):
    old_product = old_apps.get_model("commerce", "Product").objects.get(pk=product_id)
    with transaction.atomic():
        old_product.pk = None
        old_product.sku = "LEGACY-WRITER"
        old_product.slug = "legacy-writer"
        old_product.save(force_insert=True)
        assert Product.objects.get(pk=old_product.pk).sale_mode == "unit"
        transaction.set_rollback(True)


@pytest.mark.django_db(transaction=True)
def test_sale_mode_migration_preserves_legacy_catalog_csa_and_supply_identity(
    context, farm_admin_api, settings
):
    settings.COMMERCE_WEIGHT_ENABLED = False
    CatalogTreeLock.objects.get_or_create(pk=1)
    _, product, _, _, _ = context
    batch = FarmProductStockBatch.objects.get(farm_product__product=product)
    batch.quantity_units = 8
    batch.save(update_fields=["quantity_units"])

    selecting = save(context, quantity=1)
    assert selecting.stock_holds.get().quantity == 1
    assert selecting.quota_holds.get().units == 1

    source = batch.farm_product
    link = farm_admin_api.post(link_url(source), {}, format="json")
    assert link.status_code == 201, link.data
    farmer = farmer_client(link)
    pending_payload = supply_payload([source])
    submitted = farmer.post("/api/v1/farmer/supply-requests", pending_payload, format="json")
    assert submitted.status_code == 201, submitted.data
    pending_id = submitted.data["data"]["id"]

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    other_targets = [target for target in latest if target[0] not in {"commerce", "farms"}]
    prior = [*other_targets, FARMS_BEFORE_SNAPSHOTS, LEGACY]
    migration = [*other_targets, FARMS_BEFORE_SNAPSHOTS, EXPANDED]
    try:
        executor.migrate(prior)
        old_apps = executor.loader.project_state(prior).apps
        fields = historical_fields(old_apps)
        before = ledger(old_apps, fields)
        assert before[("commerce", "Product")][0]["unit_size"] == Decimal("1.000")
        assert before[("farms", "FarmProductStockBatch")][0]["quantity_units"] == 8
        assert len(before[("memberships", "CSAStockHold")]) == 1

        executor = MigrationExecutor(connection)
        old_history = set(executor.loader.applied_migrations)
        executor.migrate(migration)
        executor = MigrationExecutor(connection)
        assert set(executor.loader.applied_migrations) - old_history == {EXPANDED}
        upgraded_apps = executor.loader.project_state(migration).apps
        assert ledger(upgraded_apps, fields) == before
        assert set(Product.objects.values_list("sale_mode", "min_order_quantity")) == {
            ("unit", None)
        }

        # Validate old writers against the expanded schema before rolling back.
        verify_legacy_orm_writes_new_schema(old_apps, product.pk)
        executor.migrate(prior)
        executor = MigrationExecutor(connection)
        assert set(executor.loader.applied_migrations) == old_history
        assert ledger(executor.loader.project_state(prior).apps, fields) == before
        executor.migrate(migration)
        assert ledger(upgraded_apps, fields) == before
    finally:
        MigrationExecutor(connection).migrate(latest)

    submission_replay = farmer.post(
        "/api/v1/farmer/supply-requests", pending_payload, format="json"
    )
    assert submission_replay.status_code == 200, submission_replay.data
    assert submission_replay.data["data"]["id"] == pending_id
    approved = farm_admin_api.post(
        f"/api/v1/admin/farm-supply-requests/{pending_id}/approve",
        {"idempotency_key": str(uuid4())},
        format="json",
    )
    assert approved.status_code == 200, approved.data
    assert approved.data["data"]["status"] == "approved"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("weight_record", ["product", "order_line"])
def test_sale_mode_migration_blocks_rollback_with_weight_data(payment_settings, weight_record):
    store_product = make_store_product(
        sale_mode="weight",
        min_order_quantity=100,
        quantity=3_000 if weight_record == "order_line" else None,
    )
    if weight_record == "order_line":
        batch = store_product.farm_offers.get().stock_batches.get()
        assert_weight_snapshot(batch)
        payload = guest_payload(store_product, quantity=2235, expected_available=3000)
        payload["lines"][0]["sale_mode"] = "weight"
        payload["expected_total_vnd"] = 130_575
        response = APIClient().post(CHECKOUT, payload, format="json", **CONTRACT_V2)
        assert response.status_code == 201, response.data
        batch.delete()
        # A paid order fits the rules on every side of commerce 0024 and 0025, so the
        # rollback reaches the WEIGHT check (see tests/store_order_migrations.py).
        StoreOrder.objects.update(
            status="pending_delivery",
            prepared_at=timezone.now(),
            payment_status="received",
            payment_received_at=timezone.now(),
            payment_method="bank_transfer",
        )
        # Model a database recovery that restores a catalog separately from the ledger.
        Product.objects.filter(pk=store_product.pk).update(
            sale_mode="unit", min_order_quantity=None
        )
        assert not Product.objects.filter(sale_mode="weight").exists()

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    prior = [target for target in latest if target[0] not in {"commerce", "farms"}]
    prior += [FARMS_BEFORE_SNAPSHOTS, LEGACY]
    try:
        with pytest.raises(RuntimeError, match="WEIGHT data"):
            executor.migrate(prior)
        if weight_record == "product":
            assert Product.objects.get(pk=store_product.pk).sale_mode == "weight"
        else:
            # The rollback undid commerce 0025 before stopping, so read only older columns.
            line = StoreOrderLine.objects.values_list(
                "sale_mode_snapshot", "quantity", "cash_subtotal_vnd"
            ).get()
            assert line == (
                "weight",
                2235,
                100_575,
            )
        assert EXPANDED in MigrationExecutor(connection).loader.applied_migrations
    finally:
        migrate_to_latest(connection)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("farm_schema", [FARMS_BEFORE_SNAPSHOTS, FARMS_WITH_SNAPSHOTS])
def test_rollback_preserves_rejected_weight_supply_after_conversion(
    farm_admin_api, convertible_product, farm_schema
):
    product = convertible_product
    product.sale_mode, product.min_order_quantity = "weight", 100
    product.save(update_fields=["sale_mode", "min_order_quantity"])
    source = FarmProduct.objects.create(product=product, farm=make_farm())
    farmer = farmer_client(farm_admin_api.post(link_url(source), {}, format="json"))
    intent = supply_payload([source])
    intent["items"][0].update(sale_mode="weight", quantity_units=1_250)
    submitted = farmer.post(f"{FARMER}/supply-requests", intent, format="json", **CONTRACT_V2)
    assert submitted.status_code == 201, submitted.data
    request_id = submitted.data["data"]["id"]
    rejected = farm_admin_api.post(
        f"{ADMIN}/{request_id}/reject",
        {"idempotency_key": str(uuid4()), "reason": "Rejected"},
        format="json",
        **CONTRACT_V2,
    )
    assert rejected.status_code == 200, rejected.data
    converted = farm_admin_api.patch(
        f"/api/v1/admin/store-products/{product.pk}",
        conversion_payload("unit", version=product.version),
        format="json",
        **CONTRACT_V2,
    )
    assert converted.status_code == 200, converted.data
    assert not Product.objects.filter(sale_mode="weight").exists()
    assert not StoreOrderLine.objects.filter(sale_mode_snapshot="weight").exists()
    assert not source.stock_batches.exists()

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([farm_schema, EXPANDED])
        before = set(MigrationExecutor(connection).loader.applied_migrations)
        with pytest.raises(RuntimeError, match="WEIGHT data"):
            if farm_schema == FARMS_WITH_SNAPSHOTS:
                call_command("migrate", *LEGACY, verbosity=0)
            else:
                MigrationExecutor(connection).migrate([farm_schema, LEGACY])
        assert set(MigrationExecutor(connection).loader.applied_migrations) == before
        snapshot = FarmSupplyRequestItem.objects.get(request_id=request_id)
        assert snapshot.product_snapshot["sale_mode"] == "weight"
        assert snapshot.quantity_units == 1_250
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db(transaction=True)
def test_full_rollback_checks_weight_receipts_before_unapplying_farm_snapshots():
    receipt = AdminCreationReceipt.objects.create(
        action=AdminCreationReceipt.Action.FARM_PRODUCT_READD,
        key=uuid4(),
        request_fingerprint="a" * 64,
        resource_id=uuid4(),
        resource_scope={"farm_id": str(uuid4()), "product_id": str(uuid4()), "sale_mode": "weight"},
    )
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    before = set(executor.loader.applied_migrations)
    try:
        with pytest.raises(RuntimeError, match="WEIGHT data"):
            call_command("migrate", *LEGACY, verbosity=0)
        assert set(MigrationExecutor(connection).loader.applied_migrations) == before
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(
                cursor, FarmProductStockBatch._meta.db_table
            )
        assert "sale_mode_snapshot" in {column.name for column in columns}
        receipt.refresh_from_db()
        assert receipt.resource_scope["sale_mode"] == "weight"
    finally:
        MigrationExecutor(connection).migrate(latest)
