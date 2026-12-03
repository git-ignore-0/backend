from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from commerce.models import Product, StoreOrder, StoreOrderLine, StoreStockReservation
from content.creation_receipts import creation_fingerprint
from farms.models import FarmProduct, FarmProductStockBatch, FarmSupplyRequestItem
from tests.test_farm_bulk_supply import bulk_payload, bulk_url
from tests.test_farm_stock_batches import batch_payload, make_farm, make_product
from tests.test_farmer_supply_requests import ADMIN, FARMER, farmer_client, link_url, supply_payload
from tests.test_farms_api import farm_admin_api as farm_admin_api

pytestmark = pytest.mark.django_db

V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
V1_HEADERS = ({}, {"HTTP_X_NFV_COMMERCE_CONTRACT": "1"})
WEIGHT_UNIT = {
    "sale_mode": "weight",
    "unit_size": "1.000",
    "unit_label_vi": "kg",
    "unit_label_en": "kg",
}


@pytest.fixture
def weight_source():
    unit = make_product("FARM-UNIT")
    product = Product.objects.create(
        category=unit.category,
        sku="FARM-WEIGHT",
        slug="farm-weight",
        sale_mode="weight",
        min_order_quantity=100,
        unit_size="1.000",
        unit_label_vi="kg",
        unit_label_en="kg",
        retail_price_vnd=180500,
        status="active",
        is_active=True,
        is_published=True,
    )
    return FarmProduct.objects.create(farm=make_farm(), product=product)


def source_url(source):
    return f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}"


def batch_intent(source, quantity, sale_mode):
    today = timezone.localdate()
    return {
        "expected_link_id": str(source.pk),
        "expected_version": source.version,
        **batch_payload(start_date=today, end_date=today + timedelta(days=1)),
        "quantity_units": quantity,
        "sale_mode": sale_mode,
    }


def assert_upgrade(response):
    assert response.status_code == 409, response.content
    assert response.json()["errors"][0]["code"] == "commerce_contract_upgrade_required"
    assert response["Cache-Control"] == "private, no-store"


def assert_weight_snapshot(batch):
    assert batch.sale_mode_snapshot == "weight"
    assert str(batch.unit_size_snapshot) == "1.000"
    assert batch.unit_label_vi_snapshot == batch.unit_label_en_snapshot == "kg"


def test_unit_source_projection_preserves_v1_and_declares_mode_in_v2(farm_admin_api):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    url = source_url(source)
    old = farm_admin_api.get(url)
    new = farm_admin_api.get(url, **V2)
    assert old.status_code == new.status_code == 200
    assert new.json()["data"] == {**old.json()["data"], "sale_mode": "unit"}
    assert "sale_mode" not in old.json()["data"]


@pytest.mark.parametrize("quantity", ["12500", 12500.0, True, -1, 2_147_483_648])
def test_batch_v2_rejects_non_integer_or_out_of_range_quantities(farm_admin_api, quantity):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    response = farm_admin_api.post(
        f"{source_url(source)}/batches", batch_intent(source, quantity, "unit"), format="json", **V2
    )
    assert response.status_code == 400
    assert "quantity_units" in response.json()
    assert not source.stock_batches.exists()


@pytest.mark.parametrize("headers", V1_HEADERS, ids=("default", "explicit-v1"))
def test_batch_create_v1_rejects_sale_mode(farm_admin_api, headers):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    response = farm_admin_api.post(
        f"{source_url(source)}/batches", batch_intent(source, 10, "unit"), format="json", **headers
    )
    assert response.status_code == 400, response.content
    assert "sale_mode" in response.json()
    assert not source.stock_batches.exists()


@pytest.mark.parametrize("headers", V1_HEADERS, ids=("default", "explicit-v1"))
def test_batch_update_v1_rejects_sale_mode(farm_admin_api, headers):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    today = timezone.localdate()
    batch = source.stock_batches.create(start_date=today, end_date=today, quantity_units=10)
    response = farm_admin_api.patch(
        f"{source_url(source)}/batches/{batch.pk}",
        {"version": batch.version, "quantity_units": 8, "sale_mode": "unit"},
        format="json",
        **headers,
    )
    assert response.status_code == 400, response.content
    assert "sale_mode" in response.json()
    batch.refresh_from_db()
    assert batch.quantity_units == 10


@pytest.mark.parametrize("headers", V1_HEADERS, ids=("default", "explicit-v1"))
def test_bulk_batch_v1_rejects_sale_mode(farm_admin_api, headers):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    payload = bulk_payload([source])
    payload["items"][0]["sale_mode"] = "unit"
    response = farm_admin_api.post(bulk_url(source.farm_id), payload, format="json", **headers)
    assert response.status_code == 400, response.content
    assert "sale_mode" in response.json()["items"]["0"]
    assert not source.stock_batches.exists()


@pytest.mark.parametrize("headers", V1_HEADERS, ids=("default", "explicit-v1"))
def test_farmer_submit_v1_rejects_sale_mode(farm_admin_api, headers):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    farmer = farmer_client(farm_admin_api.post(link_url(source), {}, format="json"))
    payload = supply_payload([source])
    payload["items"][0]["sale_mode"] = "unit"
    response = farmer.post(f"{FARMER}/supply-requests", payload, format="json", **headers)
    assert response.status_code == 400, response.content
    assert "sale_mode" in response.json()["items"]["0"]
    assert not FarmSupplyRequestItem.objects.exists()


def test_weight_batch_create_patch_cancel_and_v1_gate(farm_admin_api, weight_source):
    url = f"{source_url(weight_source)}/batches"
    intent = batch_intent(weight_source, 12500, "weight")
    legacy = {field: value for field, value in intent.items() if field != "sale_mode"}
    assert_upgrade(farm_admin_api.post(url, legacy, format="json"))
    assert not weight_source.stock_batches.exists()
    assert (
        farm_admin_api.post(url, {**intent, "sale_mode": "unit"}, format="json", **V2).status_code
        == 409
    )
    assert not weight_source.stock_batches.exists()

    created = farm_admin_api.post(url, intent, format="json", **V2)
    assert created.status_code == 201, created.content
    batch = created.json()["data"]
    assert {key: batch[key] for key in WEIGHT_UNIT} == WEIGHT_UNIT
    assert_weight_snapshot(weight_source.stock_batches.get())
    assert batch["quantity_units"] == 12500
    assert weight_source.stock_batches.get().quantity_units == 12500
    assert_upgrade(farm_admin_api.get(url))
    assert_upgrade(farm_admin_api.get(source_url(weight_source)))
    assert_upgrade(farm_admin_api.get(source_url(weight_source).rsplit("/", 1)[0]))

    batch_url = f"{url}/{batch['id']}"
    assert_upgrade(
        farm_admin_api.patch(batch_url, {"version": 1, "quantity_units": 50}, format="json")
    )
    amended = farm_admin_api.patch(
        batch_url, {"version": 1, "quantity_units": 50, "sale_mode": "weight"}, format="json", **V2
    )
    assert amended.status_code == 200, amended.content
    assert amended.json()["data"]["quantity_units"] == 50
    assert {key: amended.json()["data"][key] for key in WEIGHT_UNIT} == WEIGHT_UNIT
    assert_upgrade(farm_admin_api.post(f"{batch_url}/cancel", {"version": 2}, format="json"))
    cancelled = farm_admin_api.post(f"{batch_url}/cancel", {"version": 2}, format="json", **V2)
    assert cancelled.status_code == 200, cancelled.content
    assert {key: cancelled.json()["data"][key] for key in WEIGHT_UNIT} == WEIGHT_UNIT
    assert_weight_snapshot(weight_source.stock_batches.get())

    weight_source.refresh_from_db()
    small_lot = farm_admin_api.post(
        url, batch_intent(weight_source, 50, "weight"), format="json", **V2
    )
    assert small_lot.status_code == 201, small_lot.content
    assert small_lot.json()["data"]["quantity_units"] == 50


def test_weight_source_remove_readd_and_history_preserve_mode(farm_admin_api, weight_source):
    url = source_url(weight_source)
    revision = {"expected_link_id": str(weight_source.pk), "expected_version": 1}
    assert_upgrade(farm_admin_api.post(f"{url}/remove", revision, format="json"))
    removed = farm_admin_api.post(f"{url}/remove", revision, format="json", **V2)
    assert removed.status_code == 200, removed.content
    assert removed.json()["data"]["sale_mode"] == "weight"

    available_url = f"/api/v1/admin/farms/{weight_source.farm_id}/available-products"
    assert_upgrade(farm_admin_api.get(available_url, {"search": "FARM-WEIGHT"}))
    available = farm_admin_api.get(available_url, {"search": "FARM-WEIGHT"}, **V2)
    assert available.json()["data"][0]["sale_mode"] == "weight"

    readd_url = f"{url}/re-add"
    key = str(uuid4())
    intent = {**revision, "expected_version": 2, "idempotency_key": key}
    assert_upgrade(farm_admin_api.post(readd_url, intent, format="json"))
    restored = farm_admin_api.post(readd_url, intent, format="json", **V2)
    assert restored.status_code == 200, restored.content
    assert restored.json()["data"]["sale_mode"] == "weight"
    assert restored.json()["data"]["supply_generation"] == 2
    assert_upgrade(farm_admin_api.get(readd_url, {"creation_key": key}))
    assert_upgrade(farm_admin_api.get(f"{url}/history"))
    history = farm_admin_api.get(f"{url}/history", **V2)
    assert [row["sale_mode"] for row in history.json()["data"]] == ["weight", "weight"]


def test_weight_bulk_batch_replays_only_under_v2(farm_admin_api, weight_source):
    url = bulk_url(weight_source.farm_id)
    payload = bulk_payload([weight_source])
    payload["items"][0]["quantity_units"] = 12500
    assert_upgrade(farm_admin_api.post(url, payload, format="json"))
    payload["items"][0]["sale_mode"] = "weight"
    created = farm_admin_api.post(url, payload, format="json", **V2)
    assert created.status_code == 201, created.content
    assert_weight_snapshot(weight_source.stock_batches.get())
    assert weight_source.stock_batches.get().quantity_units == 12500
    query = {"creation_key": payload["idempotency_key"]}
    assert_upgrade(farm_admin_api.get(url, query))
    assert farm_admin_api.get(url, query, **V2).status_code == 200
    legacy_retry = {
        **payload,
        "items": [{k: v for k, v in payload["items"][0].items() if k != "sale_mode"}],
    }
    assert_upgrade(farm_admin_api.post(url, legacy_retry, format="json"))
    replay = farm_admin_api.post(url, payload, format="json", **V2)
    assert replay.status_code == 200, replay.content
    assert replay.json()["meta"]["idempotent_replay"] is True
    assert weight_source.stock_batches.count() == 1


def test_weight_farmer_identity_history_replays_and_approval(farm_admin_api, weight_source):
    farmer = farmer_client(farm_admin_api.post(link_url(weight_source), {}, format="json"))
    assert_upgrade(farmer.get(f"{FARMER}/products"))
    products = farmer.get(f"{FARMER}/products", **V2)
    assert products.status_code == 200, products.content
    (projected,) = products.json()["data"]
    assert projected["sale_mode"] == "weight"
    legacy_identity = {
        "sku": "FARM-WEIGHT",
        "unit_size": "1",
        "unit_label_vi": "kg",
        "unit_label_en": "kg",
    }
    assert projected["product_identity"] == creation_fingerprint(
        {**legacy_identity, "sale_mode": "weight"}
    )

    url = f"{FARMER}/supply-requests"
    intent = supply_payload([weight_source])
    item = intent["items"][0]
    item.update(
        quantity_units=12500, expected_product_identity=creation_fingerprint(legacy_identity)
    )
    assert_upgrade(farmer.post(url, intent, format="json"))
    item["sale_mode"] = "weight"
    invalid = farmer.post(url, intent, format="json", **V2)
    assert invalid.status_code == 409, invalid.content
    assert invalid.json()["errors"][0]["code"] == "product_identity_changed"
    item["expected_product_identity"] = projected["product_identity"]
    submitted = farmer.post(url, intent, format="json", **V2)
    assert submitted.status_code == 201, submitted.content
    entry = submitted.json()["data"]
    assert entry["items"][0]["sale_mode"] == "weight"
    assert FarmSupplyRequestItem.objects.get().product_snapshot["sale_mode"] == "weight"
    assert_upgrade(farmer.get(url))
    assert_upgrade(farmer.get(f"{url}/{entry['id']}"))
    wrong_farm = FarmProduct.objects.create(farm=make_farm("Other"), product=weight_source.product)
    other = farmer_client(farm_admin_api.post(link_url(wrong_farm), {}, format="json"))
    assert other.get(f"{url}/{entry['id']}").status_code == 404

    approve_url = f"{ADMIN}/{entry['id']}/approve"
    decision = {"idempotency_key": str(uuid4())}
    assert_upgrade(farm_admin_api.post(approve_url, decision, format="json"))
    assert not weight_source.stock_batches.exists()
    approved = farm_admin_api.post(approve_url, decision, format="json", **V2)
    assert approved.status_code == 200, approved.content
    assert_weight_snapshot(FarmSupplyRequestItem.objects.get().approved_batch)
    assert approved.json()["data"]["items"][0]["quantity_units"] == 12500
    assert weight_source.stock_batches.get().quantity_units == 12500
    replay = farmer.post(url, intent, format="json", **V2)
    assert replay.status_code == 200, replay.content
    assert replay.json()["meta"]["idempotent_replay"] is True
    assert farm_admin_api.post(approve_url, decision, format="json", **V2).status_code == 200
    assert FarmProductStockBatch.objects.count() == 1


def test_farmer_unit_fingerprint_and_old_snapshot_replay_across_contracts(farm_admin_api):
    source = FarmProduct.objects.create(farm=make_farm(), product=make_product())
    farmer = farmer_client(farm_admin_api.post(link_url(source), {}, format="json"))
    products = farmer.get(f"{FARMER}/products", **V2)
    assert products.status_code == 200, products.content
    (projected,) = products.json()["data"]
    assert projected["sale_mode"] == "unit"
    assert projected["product_identity"] == creation_fingerprint(
        {"sku": "TOMATO-500G", "unit_size": "0.5", "unit_label_vi": "kg", "unit_label_en": "kg"}
    )

    intent = supply_payload([source])
    url = f"{FARMER}/supply-requests"
    submitted = farmer.post(url, intent, format="json")
    assert submitted.status_code == 201, submitted.content
    entry = submitted.json()["data"]
    assert "sale_mode" not in FarmSupplyRequestItem.objects.get().product_snapshot
    assert "sale_mode" not in entry["items"][0]
    intent["items"][0]["sale_mode"] = "unit"
    replay = farmer.post(url, intent, format="json", **V2)
    assert replay.status_code == 200, replay.content
    assert replay.json()["meta"]["idempotent_replay"] is True
    assert replay.json()["data"]["items"][0] == {**entry["items"][0], "sale_mode": "unit"}

    decision = {"idempotency_key": str(uuid4())}
    approve_url = f"{ADMIN}/{entry['id']}/approve"
    approved = farm_admin_api.post(approve_url, decision, format="json", **V2)
    assert approved.status_code == 200, approved.content
    assert approved.json()["data"]["items"][0]["sale_mode"] == "unit"
    old_replay = farm_admin_api.post(approve_url, decision, format="json")
    assert old_replay.status_code == 200, old_replay.content
    assert "sale_mode" not in old_replay.json()["data"]["items"][0]
    assert source.stock_batches.count() == 1


def test_weight_supply_changes_keep_gram_reservations_on_assigned_farm(
    farm_admin_api, weight_source
):
    today = timezone.localdate()
    batch = weight_source.stock_batches.create(
        start_date=today, end_date=today, quantity_units=2000
    )
    backup = FarmProduct.objects.create(farm=make_farm("Backup"), product=weight_source.product)
    backup.stock_batches.create(start_date=today, end_date=today, quantity_units=3000)
    order = StoreOrder.objects.create(
        reference_code="T-WEIGHT-RESERVATION",
        create_idempotency_key=uuid4(),
        request_fingerprint="f" * 64,
        subtotal_vnd=361000,
        shipping_fee_vnd=0,
        total_vnd=361000,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    line = StoreOrderLine.objects.create(
        order=order,
        product=weight_source.product,
        position=0,
        sale_mode_snapshot="weight",
        unit_size_snapshot="1.000",
        unit_price_vnd_snapshot=180500,
        quantity=2000,
        cash_quantity=2000,
        cash_subtotal_vnd=361000,
    )
    hold = StoreStockReservation.objects.create(
        line=line, product=weight_source.product, farm=weight_source.farm, quantity=2000
    )

    url = source_url(weight_source)
    batch_url = f"{url}/batches/{batch.pk}"
    reduced = farm_admin_api.patch(
        batch_url,
        {"version": 1, "quantity_units": 1999, "sale_mode": "weight"},
        format="json",
        **V2,
    )
    cancelled = farm_admin_api.post(f"{batch_url}/cancel", {"version": 1}, format="json", **V2)
    for rejected in (reduced, cancelled):
        assert rejected.status_code == 409, rejected.content
        assert rejected.json()["errors"] == [
            {"code": "stock_reserved", "context": {"sale_mode": "weight"}}
        ]
    revision = {
        "expected_link_id": str(weight_source.pk),
        "expected_version": weight_source.version,
    }
    removed = farm_admin_api.post(f"{url}/remove", revision, format="json", **V2)
    assert removed.status_code == 409, removed.content
    assert removed.json()["errors"] == [
        {
            "code": "farm_product_supply_shortfall",
            "context": {
                "required_units": 2000,
                "remaining_units": 0,
                "shortfall_units": 2000,
                "sale_mode": "weight",
            },
        }
    ]
    deactivated = farm_admin_api.patch(
        f"/api/v1/admin/farms/{weight_source.farm_id}",
        {"version": 1, "is_active": False},
        format="json",
        **V2,
    )
    assert deactivated.status_code == 409, deactivated.content
    assert deactivated.json()["errors"][0]["code"] == "stock_reserved"
    batch.refresh_from_db()
    hold.refresh_from_db()
    assert (
        batch.quantity_units,
        batch.cancelled_at,
        hold.quantity,
        hold.farm_id,
        hold.released_at,
    ) == (2000, None, 2000, weight_source.farm_id, None)
