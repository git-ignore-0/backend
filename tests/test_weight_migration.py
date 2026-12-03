"""Rehearse the additive sale-mode migration on an existing UNIT ledger."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import CatalogTreeLock, Product, StoreOrder, StoreOrderLine
from farms.models import FarmProductStockBatch
from memberships import csa_rounds
from memberships.models import CSACoupon
from tests.test_admin_store_order_creation import confirm, order_body
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import publish_overlapping_round, save
from tests.test_farmer_supply_requests import farmer_client, link_url, supply_payload
from tests.test_farms_api import farm_admin_api as farm_admin_api
from tests.test_store_orders import (
    guest_payload,
    legacy_checkout_snapshot,
)
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import act, approve
from tests.test_store_workflow_api import admin as admin

LEGACY = ("commerce", "0018_admin_store_order_creation")
EXPANDED = ("commerce", "0019_product_sale_mode")
FARMS_BEFORE_SNAPSHOTS = ("farms", "0009_farmer_supply_requests")
CHECKOUT = "/api/v1/public/store-checkouts"
ADMIN_ORDERS = "/api/v1/admin/store-orders"
CONTRACT_V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}

LEDGER_MODELS = {
    "commerce": (
        "Product",
        "StoreOrder",
        "StoreOrderLine",
        "StoreOrderAction",
        "StoreStockReservation",
        "StoreQuotaReservation",
        "StoreStockAllocation",
        "StoreStockMovement",
    ),
    "content": ("AdminCreationReceipt",),
    "farms": ("FarmProductStockBatch", "FarmSupplyRequest", "FarmSupplyRequestItem"),
    "memberships": (
        "CSACoupon",
        "CouponUsage",
        "CSASelection",
        "CSASelectionLine",
        "CSAStockHold",
        "CSAQuotaHold",
        "MembershipCycleQuota",
        "MembershipUsageOrder",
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


def checkout_with_voucher(client, product):
    coupon = CSACoupon.objects.create(
        code="LEGACY30",
        application_scope="both",
        discount_type="fixed",
        discount_value=30_000,
        usage_limit=1,
        starts_at=timezone.now() - timedelta(days=1),
        expires_at=timezone.now() + timedelta(days=1),
    )
    delivery_date = timezone.localdate().isoformat()
    quote_response = client.post(
        "/api/v1/store-voucher-preview",
        {
            "delivery_date": delivery_date,
            "coupon_code": coupon.code,
            "lines": [{"product_id": str(product.pk), "quantity": 2, "use_quota": False}],
        },
        format="json",
    )
    assert quote_response.status_code == 200, quote_response.data
    quote = quote_response.data["data"]
    response = client.post(
        CHECKOUT,
        {
            "delivery_date": delivery_date,
            "idempotency_key": str(uuid4()),
            "coupon_code": coupon.code,
            "expected_voucher_quote": quote["voucher_quote"],
            "lines": quote["lines"],
            "shipping_address_updated_at": quote["shipping_address_updated_at"],
            "shipping_address_version": quote["shipping_address_version"],
            "expected_shipping_fee_vnd": 30_000,
            "expected_total_vnd": 90_000,
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    return response.data["data"]


def verify_legacy_orm_writes_new_schema(old_apps, order_id, product_id):
    OldProduct = old_apps.get_model("commerce", "Product")
    OldOrder = old_apps.get_model("commerce", "StoreOrder")
    OldLine = old_apps.get_model("commerce", "StoreOrderLine")
    old_product = OldProduct.objects.get(pk=product_id)
    old_order = OldOrder.objects.get(pk=order_id)
    old_line = OldLine.objects.get(order=old_order)
    with transaction.atomic():
        old_product.pk = None
        old_product.sku = "LEGACY-WRITER"
        old_product.slug = "legacy-writer"
        old_product.save(force_insert=True)
        old_order.pk = uuid4()
        old_order.reference_code = "LEGACY-WRITER"
        old_order.create_idempotency_key = uuid4()
        old_order.transfer_content = None
        old_order.save(force_insert=True)
        old_line.pk = uuid4()
        old_line.order = old_order
        old_line.product = old_product
        old_line.save(force_insert=True)
        assert Product.objects.get(pk=old_product.pk).sale_mode == "unit"
        assert StoreOrderLine.objects.get(pk=old_line.pk).sale_mode_snapshot == "unit"
        transaction.set_rollback(True)


@pytest.mark.django_db(transaction=True)
def test_sale_mode_migration_preserves_legacy_quantity_money_and_action_identity(
    context, payment_settings, farm_admin_api, admin, settings
):
    settings.COMMERCE_WEIGHT_ENABLED = False
    CatalogTreeLock.objects.get_or_create(pk=1)
    _, product, _, first_round, now = context
    batch = FarmProductStockBatch.objects.get(farm_product__product=product)
    batch.quantity_units = 8
    batch.save(update_fields=["quantity_units"])

    native = save(context, quantity=1)
    csa_rounds.process_round(first_round.pk, now=first_round.closes_at)
    native.refresh_from_db()
    assert native.order_id is not None
    other_round = publish_overlapping_round(context)
    selecting = save((*context[:3], other_round, now), quantity=1)
    assert selecting.stock_holds.get().quantity == 1
    assert selecting.quota_holds.get().units == 1

    guest = APIClient()
    open_v1_payload = guest_payload(product, expected_available=6)
    created_v1 = guest.post(CHECKOUT, open_v1_payload, format="json")
    assert created_v1.status_code == 201, created_v1.data
    open_v1 = legacy_checkout_snapshot(created_v1.data["data"])

    created_v2 = guest.post(CHECKOUT, guest_payload(product, expected_available=4), format="json")
    assert created_v2.status_code == 201, created_v2.data
    open_v2 = created_v2.data["data"]

    paid = checkout_with_voucher(farm_admin_api, product)
    approval = approve(admin, paid)
    assert approval.status_code == 200, approval.data
    recorded = act(admin, paid, "record-payment", note="Legacy bank receipt")
    assert recorded.status_code == 200, recorded.data

    historical_payload = confirm(admin, order_body(product, kind="historical"))
    archived = admin.post(ADMIN_ORDERS, historical_payload, format="json")
    assert archived.status_code == 201, archived.data
    historical = archived.data["data"]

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
        assert len(before[("commerce", "StoreOrder")]) == 5
        assert len(before[("memberships", "CouponUsage")]) == 1
        assert len(before[("content", "AdminCreationReceipt")]) == 1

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
        assert set(StoreOrderLine.objects.values_list("sale_mode_snapshot", flat=True)) == {"unit"}

        # Validate old writers against the expanded schema before rolling back.
        verify_legacy_orm_writes_new_schema(old_apps, open_v2["id"], product.pk)
        executor.migrate(prior)
        executor = MigrationExecutor(connection)
        assert set(executor.loader.applied_migrations) == old_history
        assert ledger(executor.loader.project_state(prior).apps, fields) == before
        executor.migrate(migration)
        assert ledger(upgraded_apps, fields) == before
    finally:
        MigrationExecutor(connection).migrate(latest)

    v1_replay = guest.post(CHECKOUT, open_v1_payload, format="json")
    assert v1_replay.status_code == 200, v1_replay.data
    assert v1_replay.data["data"]["id"] == open_v1["id"]
    assert v1_replay.data["data"]["lines"][0]["quantity"] == 2
    assert v1_replay.data["data"]["lines"][0]["cash_subtotal_vnd"] == "90000"
    assert "sale_mode" not in v1_replay.data["data"]["lines"][0]
    v2_detail = guest.get(
        f"/api/v1/public/store-orders/{open_v1['id']}",
        HTTP_X_STORE_ACCESS_TOKEN=open_v1["guest_access_token"],
        **CONTRACT_V2,
    )
    assert v2_detail.status_code == 200, v2_detail.data
    assert v2_detail.data["data"]["lines"][0]["sale_mode"] == "unit"

    history_replay = admin.post(ADMIN_ORDERS, historical_payload, format="json")
    assert history_replay.status_code == 200, history_replay.data
    assert history_replay.data["data"]["id"] == historical["id"]
    assert StoreOrder.objects.count() == 5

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
def test_sale_mode_migration_blocks_rollback_with_weight_data(
    store_product, payment_settings, weight_record
):
    CatalogTreeLock.objects.get_or_create(pk=1)
    store_product.sale_mode = "weight"
    store_product.min_order_quantity = 100
    store_product.unit_label_en = store_product.unit_label_vi = "kg"
    store_product.save(
        update_fields=["sale_mode", "min_order_quantity", "unit_label_en", "unit_label_vi"]
    )
    if weight_record == "product":
        # This case isolates the Commerce rollback guard without a stock ledger.
        store_product.farm_offers.get().stock_batches.all().delete()
    if weight_record == "order_line":
        store_product.farm_offers.get().stock_batches.update(quantity_units=3000)
        payload = guest_payload(store_product, quantity=2235, expected_available=3000)
        payload["lines"][0]["sale_mode"] = "weight"
        payload["expected_total_vnd"] = 130_575
        response = APIClient().post(CHECKOUT, payload, format="json", **CONTRACT_V2)
        assert response.status_code == 201, response.data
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
            line = StoreOrderLine.objects.get()
            assert (line.sale_mode_snapshot, line.quantity, line.cash_subtotal_vnd) == (
                "weight",
                2235,
                100_575,
            )
        assert EXPANDED in MigrationExecutor(connection).loader.applied_migrations
    finally:
        MigrationExecutor(connection).migrate(latest)
