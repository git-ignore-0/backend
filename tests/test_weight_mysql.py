"""Verify gram-based reservation and supply races using native MySQL locks."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

from commerce import public_catalog
from commerce.models import (
    CatalogTreeLock,
    Product,
    ShippingProvinceRule,
    StoreOrder,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockReservation,
)
from commerce.shipping import save_shipping_settings
from commerce.store_orders import expire_order_if_needed
from content.models import AdminCreationReceipt
from farms.models import Farm, FarmProduct, FarmProductStockBatch, FarmSupplyRequest
from tests.test_admin_store_order_creation import order_body
from tests.test_farmer_supply_requests import farmer_client, link_url, supply_payload
from tests.test_farms_api import farm_admin_api as farm_admin_api
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_public_store_catalog_api import make_quota_group
from tests.test_store_orders import guest_payload, make_store_product
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import admin as admin
from tests.test_weight_farms import assert_weight_snapshot, batch_intent, source_url
from tests.test_weight_products import conversion_payload
from tests.test_weight_products import convertible_product as convertible_product

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="Requires native MySQL row locks"),
]

CONTRACT_V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
CHECKOUT = "/api/v1/public/store-checkouts"
ADMIN_ORDERS = "/api/v1/admin/store-orders"


@pytest.fixture
def weight_stock(settings):
    settings.COMMERCE_WEIGHT_ENABLED = True
    product = make_store_product(sale_mode="weight", min_order_quantity=100, quantity=2_000)
    batch_a = FarmProductStockBatch.objects.get(farm_product__product=product)
    farm_b = Farm.objects.create(name_vi="Nông trại B", name_en="Farm B")
    offer_b = FarmProduct.objects.create(farm=farm_b, product=product)
    batch_b = FarmProductStockBatch.objects.create(
        farm_product=offer_b,
        start_date=batch_a.start_date,
        end_date=batch_a.end_date,
        quantity_units=1_500,
    )
    assert_weight_snapshot(batch_a)
    assert_weight_snapshot(batch_b)
    return product, batch_a


def post_weight_checkout(payload):
    return APIClient().post(CHECKOUT, payload, format="json", **CONTRACT_V2)


def checkout_payload(product):
    payload = guest_payload(product, quantity=2_000, expected_available=2_000)
    payload["lines"][0]["sale_mode"] = "weight"
    payload["expected_total_vnd"] = 120_000
    return payload


def assert_only_one_weight_reservation(batch):
    line = StoreOrder.objects.get().lines.get()
    assert (line.quantity, line.cash_subtotal_vnd, line.sale_mode_snapshot) == (
        2_000,
        90_000,
        "weight",
    )
    reservation = StoreStockReservation.objects.get(line=line, released_at__isnull=True)
    assert (reservation.quantity, reservation.farm_id) == (2_000, batch.farm_product.farm_id)
    return line.order


def mysql_catalog_race(left, right, *, left_first=True):
    left_result, right_result = run_in_lock_order(
        left, right, left_first=left_first, lock_model=CatalogTreeLock
    )
    return left_result.result(), right_result.result()


def run_concurrently(left, right):
    barrier = Barrier(2)

    def invoke(operation):
        try:
            barrier.wait(timeout=10)
            return operation()
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(invoke, [left, right]))


def test_mysql_weight_checkouts_serialize_single_farm_capacity(weight_stock, payment_settings):
    product, batch_a = weight_stock
    first, second = mysql_catalog_race(
        lambda: post_weight_checkout(checkout_payload(product)),
        lambda: post_weight_checkout(checkout_payload(product)),
    )

    assert first.status_code == 201, first.data
    assert second.status_code == 409, second.data
    error = second.json()["errors"][0]
    assert error["code"] == "store_requote_required"
    assert error["context"]["available_quantity"] == 1_500
    order = assert_only_one_weight_reservation(batch_a)
    catalog = f"/api/v1/public/store-products/{product.slug}?locale=vi"
    assert APIClient().get(catalog, **CONTRACT_V2).json()["data"]["max_order_quantity"] == 1_500

    response = APIClient().post(
        f"/api/v1/public/store-orders/{order.pk}/cancel",
        {
            "idempotency_key": str(uuid4()),
            "access_token": first.json()["data"]["guest_access_token"],
        },
        format="json",
        **CONTRACT_V2,
    )
    assert response.status_code == 200, response.data
    assert APIClient().get(catalog, **CONTRACT_V2).json()["data"]["max_order_quantity"] == 2_000


def test_mysql_weight_checkout_waits_for_shipping_rate_change(
    weight_stock, payment_settings, supported_area
):
    product, _ = weight_stock
    ShippingProvinceRule.objects.get_or_create(
        province_code=supported_area.province_code,
        defaults={"default_shipping_fee_vnd": 30_000, "is_active": True},
    )

    def change_fee():
        return save_shipping_settings(
            province_code=supported_area.province_code,
            data={
                "default_shipping_fee_vnd": 40_000,
                "is_active": True,
                "overrides": [
                    {
                        "ward_code": supported_area.ward_code,
                        "shipping_fee_vnd": 40_000,
                        "is_active": True,
                    }
                ],
            },
        )

    _, checkout = run_in_lock_order(
        change_fee,
        lambda: post_weight_checkout(checkout_payload(product)),
        left_first=True,
        lock_model=ShippingProvinceRule,
    )
    response = checkout.result()
    assert response.status_code == 409, response.data
    error = response.json()["errors"][0]
    assert error["code"] == "store_requote_required"
    assert error["context"]["reason"] == "total_changed"
    assert error["context"]["shipping_fee_vnd"] == 40_000
    assert not StoreOrder.objects.exists()
    assert not StoreStockReservation.objects.exists()


def test_mysql_weight_same_key_checkout_replays_once(weight_stock, payment_settings):
    product, batch_a = weight_stock
    payload = checkout_payload(product)
    created, replay = mysql_catalog_race(
        lambda: post_weight_checkout(payload), lambda: post_weight_checkout(payload)
    )
    assert created.status_code == 201, created.data
    assert replay.status_code == 200, replay.data
    order = assert_only_one_weight_reservation(batch_a)
    assert created.json()["data"]["id"] == replay.json()["data"]["id"] == str(order.pk)


@pytest.mark.parametrize("public_first", [True, False])
def test_mysql_weight_admin_new_and_public_share_capacity(
    weight_stock, payment_settings, admin, public_first
):
    product, batch_a = weight_stock
    body = order_body(product, quantity=2_000)
    body["lines"][0]["sale_mode"] = "weight"
    quote = admin.post(f"{ADMIN_ORDERS}/quote", body, format="json", **CONTRACT_V2)
    assert quote.status_code == 200, quote.data
    payload = {
        **body,
        "confirmation": quote.json()["data"]["confirmation"],
        "idempotency_key": str(uuid4()),
    }

    public, entered_by_admin = mysql_catalog_race(
        lambda: post_weight_checkout(checkout_payload(product)),
        lambda: admin.post(ADMIN_ORDERS, payload, format="json", **CONTRACT_V2),
        left_first=public_first,
    )

    order = assert_only_one_weight_reservation(batch_a)
    winner, contender = (public, entered_by_admin) if public_first else (entered_by_admin, public)
    assert winner.status_code == 201, winner.data
    assert contender.status_code == 409, contender.data
    assert winner.json()["data"]["id"] == str(order.pk)
    assert AdminCreationReceipt.objects.filter(action="create_store_order").count() == int(
        not public_first
    )


@pytest.mark.parametrize("approve_first", [True, False])
def test_mysql_weight_approve_and_batch_decrease_preserve_grams(
    weight_stock, payment_settings, admin, farm_admin_api, approve_first
):
    product, batch = weight_stock
    checkout = post_weight_checkout(checkout_payload(product))
    assert checkout.status_code == 201, checkout.data
    line = StoreOrder.objects.get().lines.get()
    farm_id = batch.farm_product.farm_id
    approve_url = f"{ADMIN_ORDERS}/{line.order_id}/approve"
    batch_url = f"/api/v1/admin/farms/{farm_id}/products/{product.pk}/batches/{batch.pk}"

    def approve():
        return admin.post(
            approve_url,
            {
                "idempotency_key": str(uuid4()),
                "sources": [{"line_id": str(line.pk), "farm_id": str(farm_id)}],
            },
            format="json",
            **CONTRACT_V2,
        )

    def decrease():
        return farm_admin_api.patch(
            batch_url,
            {"version": batch.version, "quantity_units": 1_999, "sale_mode": "weight"},
            format="json",
            **CONTRACT_V2,
        )

    approved, edited = run_in_lock_order(
        approve, decrease, left_first=approve_first, lock_model=Product
    )
    approved, edited = approved.result(), edited.result()
    assert approved.status_code == 200, approved.data
    assert edited.status_code == 409, edited.data
    batch.refresh_from_db()
    assert batch.quantity_units == 2_000
    assert StoreStockAllocation.objects.get(line=line).quantity == 2_000
    assert StoreStockMovement.objects.get(line=line, kind="sale").quantity == 2_000


def test_mysql_weight_approve_and_expiry_release_without_allocation(
    weight_stock, payment_settings, admin
):
    product, batch = weight_stock
    checkout = post_weight_checkout(checkout_payload(product))
    assert checkout.status_code == 201, checkout.data
    order = StoreOrder.objects.get()
    StoreOrder.objects.filter(pk=order.pk).update(expires_at=timezone.now())
    line = order.lines.get()

    approved, expired = run_concurrently(
        lambda: admin.post(
            f"{ADMIN_ORDERS}/{order.pk}/approve",
            {
                "idempotency_key": str(uuid4()),
                "sources": [{"line_id": str(line.pk), "farm_id": str(batch.farm_product.farm_id)}],
            },
            format="json",
            **CONTRACT_V2,
        ),
        lambda: expire_order_if_needed(order.pk)[0],
    )

    assert approved.status_code == 409, approved.data
    assert expired.status == "cancelled"
    assert not StoreStockAllocation.objects.exists()
    assert not StoreStockMovement.objects.exists()
    reservation = line.stock_reservations.get()
    assert reservation.quantity == 2_000 and reservation.released_at is not None


def test_mysql_weight_farmer_submit_and_approve_replays_create_one_batch(
    weight_stock, farm_admin_api, access_token
):
    product, batch = weight_stock
    source = FarmProduct.objects.select_related("product").get(pk=batch.farm_product_id)
    link = farm_admin_api.post(link_url(source), {}, format="json")
    assert link.status_code == 201, link.data
    payload = supply_payload([source])
    payload["items"][0].update(sale_mode="weight", quantity_units=12_500)

    def submit():
        return farmer_client(link).post(
            "/api/v1/farmer/supply-requests", payload, format="json", **CONTRACT_V2
        )

    submitted = run_concurrently(submit, submit)
    assert sorted(result.status_code for result in submitted) == [200, 201], [
        result.data for result in submitted
    ]
    request = FarmSupplyRequest.objects.get()
    assert {result.json()["data"]["id"] for result in submitted} == {str(request.pk)}
    assert FarmProductStockBatch.objects.filter(farm_product__product=product).count() == 2

    intent = {"idempotency_key": str(uuid4())}

    def approve():
        client = APIClient(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
        return client.post(
            f"/api/v1/admin/farm-supply-requests/{request.pk}/approve",
            intent,
            format="json",
            **CONTRACT_V2,
        )

    approved = run_concurrently(approve, approve)
    assert [result.status_code for result in approved] == [200, 200], [
        result.data for result in approved
    ]
    assert sorted(result.json()["meta"]["idempotent_replay"] for result in approved) == [
        False,
        True,
    ]
    item = request.items.get()
    assert item.approved_batch.quantity_units == 12_500
    assert FarmProductStockBatch.objects.filter(farm_product__product=product).count() == 3


@pytest.mark.parametrize("terminal_action", ["deliver", "refund"])
def test_mysql_weight_fulfillment_survives_sales_switch_off(
    weight_stock, payment_settings, admin, settings, terminal_action
):
    product, batch = weight_stock
    catalog = f"/api/v1/public/store-products/{product.slug}?locale=vi"
    guest = APIClient()
    payload = checkout_payload(product)
    settings.COMMERCE_WEIGHT_ENABLED = False
    cache.clear()
    assert guest.get(catalog, **CONTRACT_V2).status_code == 404
    rejected = post_weight_checkout(payload)
    assert rejected.status_code == 409, rejected.data
    assert rejected.json()["errors"][0]["code"] == "commerce_weight_disabled"

    settings.COMMERCE_WEIGHT_ENABLED = True
    cache.clear()
    assert guest.get(catalog).status_code == 404
    listing = guest.get(catalog, **CONTRACT_V2)
    assert listing.status_code == 200, listing.data
    assert "X-NFV-Commerce-Contract" in listing["Vary"]
    created = post_weight_checkout(payload)
    assert created.status_code == 201, created.data
    order = created.json()["data"]

    settings.COMMERCE_WEIGHT_ENABLED = False
    cache.clear()
    assert guest.get(catalog).status_code == 404
    assert guest.get(catalog, **CONTRACT_V2).status_code == 404
    rejected = post_weight_checkout(checkout_payload(product))
    assert rejected.status_code == 409, rejected.data
    assert rejected.json()["errors"][0]["code"] == "commerce_weight_disabled"
    replay = post_weight_checkout(payload)
    assert replay.status_code == 200, replay.data
    assert replay.json()["data"]["id"] == order["id"]

    public_order = f"/api/v1/public/store-orders/{order['id']}"
    token = {"HTTP_X_STORE_ACCESS_TOKEN": order["guest_access_token"]}
    assert guest.get(public_order, **token).status_code == 409
    detail = guest.get(public_order, **token, **CONTRACT_V2)
    assert detail.status_code == 200, detail.data
    assert detail["Cache-Control"] == "private, no-store"
    assert detail.json()["data"]["lines"][0]["sale_mode"] == "weight"

    def act(action, **data):
        response = admin.post(
            f"{ADMIN_ORDERS}/{order['id']}/{action}",
            {"idempotency_key": str(uuid4()), **data},
            format="json",
            **CONTRACT_V2,
        )
        assert response.status_code == 200, response.data
        return response.json()["data"]

    approved = act(
        "approve",
        sources=[{"line_id": order["lines"][0]["id"], "farm_id": str(batch.farm_product.farm_id)}],
    )
    assert approved["payment"]["qr_payload"]["amount"] == 120_000
    assert act("record-payment")["payment_status"] == "received"
    sale = StoreStockMovement.objects.get(kind="sale")
    assert sale.quantity == 2_000
    if terminal_action == "deliver":
        assert act("deliver")["status"] == "delivered"
    else:
        assert act("cancel", reason="Buyer cancellation")["status"] == "cancelled"
        refunded = act("refund", amount_vnd=120_000, note="Bank transfer returned")
        assert refunded["refund_amount_vnd"] == "120000"
        assert refunded["payment_status"] == "refunded"
        assert StoreStockMovement.objects.get(kind="restock").quantity == 2_000


@pytest.fixture
def conversion_source(convertible_product):
    return FarmProduct.objects.create(
        product=convertible_product,
        farm=Farm.objects.create(name_vi="Farm", name_en="Farm"),
    )


def set_conversion_initial_mode(source, mode):
    source.product.sale_mode = mode
    source.product.min_order_quantity = 100 if mode == "weight" else None
    source.product.save(update_fields=["sale_mode", "min_order_quantity"])


def convert(client, product):
    target = "weight" if product.sale_mode == "unit" else "unit"
    return client.patch(
        f"/api/v1/admin/store-products/{product.pk}",
        conversion_payload(target, version=product.version),
        format="json",
        **CONTRACT_V2,
    )


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_batch_creation(
    farm_admin_api, conversion_source, initial_mode, conversion_first
):
    source = conversion_source
    set_conversion_initial_mode(source, initial_mode)
    body = batch_intent(source, 2000, initial_mode)
    converted, stocked = run_in_lock_order(
        lambda: convert(farm_admin_api, source.product),
        lambda: farm_admin_api.post(
            f"{source_url(source)}/batches", body, format="json", **CONTRACT_V2
        ),
        left_first=conversion_first,
    )
    converted, stocked = converted.result(), stocked.result()
    source.product.refresh_from_db()
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert stocked.status_code == 409, stocked.data
        assert stocked.data["errors"][0]["code"] == "product_identity_changed"
        assert not source.stock_batches.exists()
    else:
        assert stocked.status_code == 201, stocked.data
        assert converted.status_code == 409, converted.data
        assert converted.data["errors"][0]["code"] == "product_sale_mode_locked"
        assert source.product.sale_mode == initial_mode and source.product.version == 1
        assert source.stock_batches.get().quantity_units == 2000


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_pending_supply(
    farm_admin_api, conversion_source, initial_mode, conversion_first
):
    source = conversion_source
    set_conversion_initial_mode(source, initial_mode)
    farmer = farmer_client(farm_admin_api.post(link_url(source), {}, format="json"))
    body = supply_payload([source])
    body["items"][0]["sale_mode"] = initial_mode
    converted, submitted = run_in_lock_order(
        lambda: convert(farm_admin_api, source.product),
        lambda: farmer.post("/api/v1/farmer/supply-requests", body, format="json", **CONTRACT_V2),
        left_first=conversion_first,
    )
    converted, submitted = converted.result(), submitted.result()
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert submitted.status_code == 409, submitted.data
        assert submitted.data["errors"][0]["code"] == "product_identity_changed"
        assert not FarmSupplyRequest.objects.exists()
    else:
        assert submitted.status_code == 201, submitted.data
        assert converted.status_code == 409, converted.data
        assert converted.data["errors"][0]["code"] == "product_sale_mode_locked"
        assert FarmSupplyRequest.objects.get().status == "pending"
        source.product.refresh_from_db()
        assert source.product.sale_mode == initial_mode and source.product.version == 1
    assert not source.stock_batches.exists()


@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_csa_configuration(
    farm_admin_api, conversion_source, conversion_first
):
    product = conversion_source.product
    group = make_quota_group()
    converted, configured = run_in_lock_order(
        lambda: convert(farm_admin_api, product),
        lambda: farm_admin_api.patch(
            f"/api/v1/admin/store-products/{product.pk}",
            {"csa_quota_group_id": str(group.pk), "csa_quota_cost": 1},
            format="json",
            **CONTRACT_V2,
        ),
        left_first=conversion_first,
        lock_model=CatalogTreeLock,
    )
    converted, configured = converted.result(), configured.result()
    product.refresh_from_db()
    assert product.version == 2
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert configured.status_code == 400, configured.data
        assert product.sale_mode == "weight" and product.csa_quota_group_id is None
    else:
        assert configured.status_code == 200, configured.data
        assert converted.status_code == 409, converted.data
        assert converted.data["errors"][0]["code"] == "version_conflict"
        assert product.sale_mode == "unit" and product.csa_quota_group_id == group.pk


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_order_creation(
    farm_admin_api, conversion_source, initial_mode, conversion_first, supported_area
):
    source = conversion_source
    set_conversion_initial_mode(source, initial_mode)
    product = source.product
    body = order_body(product, kind="historical", quantity=200 if initial_mode == "weight" else 1)
    body["lines"][0]["sale_mode"] = initial_mode
    quote = farm_admin_api.post(f"{ADMIN_ORDERS}/quote", body, format="json", **CONTRACT_V2)
    assert quote.status_code == 200, quote.data
    payload = {
        **body,
        "confirmation": quote.data["data"]["confirmation"],
        "idempotency_key": str(uuid4()),
    }
    converted, ordered = run_in_lock_order(
        lambda: convert(farm_admin_api, product),
        lambda: farm_admin_api.post(ADMIN_ORDERS, payload, format="json", **CONTRACT_V2),
        left_first=conversion_first,
    )
    converted, ordered = converted.result(), ordered.result()
    product.refresh_from_db()
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert ordered.status_code == 409, ordered.data
        assert ordered.data["errors"][0]["context"]["reason"] == "sale_mode_changed"
        assert not StoreOrder.objects.exists()
    else:
        assert ordered.status_code == 201, ordered.data
        assert converted.status_code == 409, converted.data
        assert converted.data["errors"][0]["code"] == "product_sale_mode_locked"
        assert product.sale_mode == initial_mode and product.version == 1
        assert StoreOrder.objects.get().lines.get().sale_mode_snapshot == initial_mode


@pytest.mark.parametrize("second_conversion", [True, False])
def test_mysql_sale_mode_conversion_competing_same_version(
    farm_admin_api, conversion_source, second_conversion
):
    product = conversion_source.product
    first, second = run_in_lock_order(
        lambda: convert(farm_admin_api, product),
        lambda: (
            convert(farm_admin_api, product)
            if second_conversion
            else farm_admin_api.patch(
                f"/api/v1/admin/store-products/{product.pk}",
                {"version": 1, "retail_price_vnd": 99000},
                format="json",
                **CONTRACT_V2,
            )
        ),
        left_first=True,
        lock_model=CatalogTreeLock,
    )
    assert first.result().status_code == 200
    response = second.result()
    assert response.status_code == 409, response.data
    assert response.data["errors"][0]["code"] == "version_conflict"
    product.refresh_from_db()
    assert product.sale_mode == "weight" and product.version == 2


@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_legacy_patch_recheck_locked_contract(
    farm_admin_api, conversion_source, conversion_first
):
    product = conversion_source.product
    converted, legacy = run_in_lock_order(
        lambda: convert(farm_admin_api, product),
        lambda: farm_admin_api.patch(
            f"/api/v1/admin/store-products/{product.pk}", {"retail_price_vnd": 99000}, format="json"
        ),
        left_first=conversion_first,
        lock_model=CatalogTreeLock,
    )
    converted, legacy = converted.result(), legacy.result()
    product.refresh_from_db()
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert legacy.status_code == 409, legacy.data
        assert legacy.data["errors"][0]["code"] == "commerce_contract_upgrade_required"
        assert product.sale_mode == "weight" and product.retail_price_vnd == 120000
    else:
        assert legacy.status_code == 200, legacy.data
        assert converted.status_code == 409, converted.data
        assert converted.data["errors"][0]["code"] == "version_conflict"
        assert product.sale_mode == "unit" and product.retail_price_vnd == 99000
    assert product.version == 2


@pytest.mark.parametrize("legacy_kind", ["batch", "supply", "checkout"])
def test_mysql_sale_mode_conversion_first_rejects_waiting_legacy_writer(
    farm_admin_api, conversion_source, legacy_kind, payment_settings
):
    source = conversion_source
    if legacy_kind == "batch":
        body = batch_intent(source, 1, "unit")
        del body["sale_mode"]

        def operation():
            return farm_admin_api.post(f"{source_url(source)}/batches", body, format="json")

        lock_model = Product
    elif legacy_kind == "supply":
        farmer = farmer_client(farm_admin_api.post(link_url(source), {}, format="json"))
        body = supply_payload([source])

        def operation():
            return farmer.post("/api/v1/farmer/supply-requests", body, format="json")

        lock_model = Product
    else:
        body = guest_payload(source.product, expected_available=0)

        def operation():
            return APIClient().post(CHECKOUT, body, format="json")

        lock_model = CatalogTreeLock
    converted, legacy = run_in_lock_order(
        lambda: convert(farm_admin_api, source.product),
        operation,
        left_first=True,
        lock_model=lock_model,
    )
    assert converted.result().status_code == 200
    response = legacy.result()
    assert response.status_code == 409, response.data
    assert response.data["errors"][0]["code"] == "commerce_contract_upgrade_required"
    assert (
        not source.stock_batches.exists()
        and not FarmSupplyRequest.objects.exists()
        and not StoreOrder.objects.exists()
    )


@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_legacy_delete_recheck_locked_contract(
    farm_admin_api, convertible_product, conversion_first
):
    product = convertible_product
    converted, deleted = run_in_lock_order(
        lambda: convert(farm_admin_api, product),
        lambda: farm_admin_api.delete(f"/api/v1/admin/store-products/{product.pk}", format="json"),
        left_first=conversion_first,
    )
    converted, deleted = converted.result(), deleted.result()
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert deleted.status_code == 409, deleted.data
        assert deleted.data["errors"][0]["code"] == "commerce_contract_upgrade_required"
        product.refresh_from_db()
        assert product.sale_mode == "weight" and product.version == 2
        assert product.primary_image_id is not None
    else:
        assert deleted.status_code == 204, deleted.data
        assert converted.status_code == 404, converted.data
        assert not Product.objects.filter(pk=product.pk).exists()


@pytest.mark.parametrize("conversion_first", [True, False])
def test_mysql_sale_mode_conversion_and_legacy_transition_recheck_locked_contract(
    farm_admin_api, convertible_product, conversion_first
):
    product = convertible_product
    converted, transitioned = mysql_catalog_race(
        lambda: convert(farm_admin_api, product),
        lambda: farm_admin_api.post(
            f"/api/v1/admin/store-products/{product.pk}/transition",
            {"expected_status": "active", "target_status": "discontinued"},
            format="json",
        ),
        left_first=conversion_first,
    )
    product.refresh_from_db()
    assert product.version == 2
    if conversion_first:
        assert converted.status_code == 200, converted.data
        assert transitioned.status_code == 409, transitioned.data
        assert transitioned.data["errors"][0]["code"] == "commerce_contract_upgrade_required"
        assert (product.status, product.sale_mode) == ("active", "weight")
    else:
        assert transitioned.status_code == 200, transitioned.data
        assert converted.status_code == 409, converted.data
        assert converted.data["errors"][0]["code"] == "version_conflict"
        assert (product.status, product.sale_mode) == ("discontinued", "unit")


def convert_and_stock(source, admin_client):
    product = source.product
    response = convert(admin_client, product)
    assert response.status_code == 200, response.data
    source.refresh_from_db()
    mode = source.product.sale_mode
    response = admin_client.post(
        f"{source_url(source)}/batches",
        batch_intent(source, 1_250 if mode == "weight" else 10, mode),
        format="json",
        **CONTRACT_V2,
    )
    assert response.status_code == 201, response.data


def commit_during_read(operation):
    def write():
        try:
            return operation()
        finally:
            connections["default"].close()

    with connection.cursor() as cursor:
        cursor.execute("SELECT @@transaction_isolation")
        assert cursor.fetchone()[0] == "READ-COMMITTED"
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(write).result(timeout=15)


@pytest.mark.parametrize(
    ("initial_mode", "endpoint", "headers"),
    [
        ("unit", "detail", CONTRACT_V2),
        ("weight", "list", CONTRACT_V2),
        ("unit", "detail", {}),
        ("unit", "list", {}),
    ],
    ids=["detail-weight", "list-unit", "legacy-detail", "legacy-list"],
)
def test_mysql_catalog_rereads_converted_product_before_returning_stock(
    monkeypatch, conversion_source, farm_admin_api, initial_mode, endpoint, headers
):
    source = conversion_source
    product = source.product
    set_conversion_initial_mode(source, initial_mode)
    read_capacity = public_catalog.inventory_capacity
    changed = False

    def capacity(*args, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            commit_during_read(lambda: convert_and_stock(source, farm_admin_api))
        return read_capacity(*args, **kwargs)

    monkeypatch.setattr(public_catalog, "inventory_capacity", capacity)
    url = "/api/v1/public/store-products"
    if endpoint == "detail":
        url += f"/{product.slug}"
    response = APIClient().get(url, {"locale": "vi"}, **headers)
    assert changed
    if not headers:
        if endpoint == "detail":
            assert response.status_code == 404, response.data
        else:
            assert response.status_code == 200, response.data
            assert response.data["data"] == []
            assert response.data["meta"]["total"] == 0
        return
    assert response.status_code == 200, response.data
    data = response.data["data"]
    if endpoint == "list":
        (data,) = data
    expected = ("weight", 1_250) if initial_mode == "unit" else ("unit", 10)
    assert (data["sale_mode"], data["available_quantity"]) == expected
    assert data["max_order_quantity"] == expected[1]


@pytest.mark.parametrize("headers", [{}, CONTRACT_V2], ids=["legacy", "v2"])
def test_mysql_farm_batch_page_rechecks_source_and_compatibility_after_conversion(
    conversion_source, farm_admin_api, headers
):
    source = conversion_source
    if not headers:
        today = timezone.localdate()
        FarmProductStockBatch.objects.create(
            farm_product=source, start_date=today, end_date=today, quantity_units=10
        )
        source.is_active = False
        source.removed_at = timezone.now()
        source.save(update_fields=["is_active", "removed_at"])
    old_version = source.version
    changed = False
    reader = APIClient()
    reader.credentials(**farm_admin_api._credentials)

    def convert_source():
        if headers:
            convert_and_stock(source, farm_admin_api)
            return
        product = source.product
        assert convert(farm_admin_api, product).status_code == 200
        product.refresh_from_db()
        response = farm_admin_api.patch(
            f"/api/v1/admin/store-products/{product.pk}",
            conversion_payload("unit", version=product.version),
            format="json",
            **CONTRACT_V2,
        )
        assert response.status_code == 200, response.data

    def convert_after_compatibility(execute, sql, params, many, context):
        nonlocal changed
        if not changed and "COUNT(" in sql and FarmProductStockBatch._meta.db_table in sql:
            changed = True
            commit_during_read(convert_source)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(convert_after_compatibility):
        response = reader.get(f"{source_url(source)}/batches", **headers)
    assert changed
    if not headers:
        assert response.status_code == 409, response.data
        assert response.data["errors"][0]["code"] == "commerce_contract_upgrade_required"
        return
    assert response.status_code == 200, response.data
    (row,) = response.data["data"]
    assert row["sale_mode"] == "weight"
    assert (row["unit_size"], row["unit_label_vi"], row["unit_label_en"]) == ("1.000", "kg", "kg")
    assert row["source_version"] == old_version + 2
    assert row["quantity_units"] == 1_250


def test_mysql_admin_product_list_recounts_after_conversion_changes_csa_filter(
    monkeypatch, conversion_source, farm_admin_api
):
    source = conversion_source
    set_conversion_initial_mode(source, "weight")
    product = source.product
    group = make_quota_group()
    read_capacity = public_catalog.inventory_capacity
    changed = False

    def convert_to_csa():
        response = farm_admin_api.patch(
            f"/api/v1/admin/store-products/{product.pk}",
            {
                **conversion_payload("unit", version=product.version),
                "csa_quota_group_id": str(group.pk),
                "csa_quota_cost": 1,
            },
            format="json",
            **CONTRACT_V2,
        )
        assert response.status_code == 200, response.data

    def capacity(*args, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            commit_during_read(convert_to_csa)
        return read_capacity(*args, **kwargs)

    monkeypatch.setattr(public_catalog, "inventory_capacity", capacity)
    reader = APIClient()
    reader.credentials(**farm_admin_api._credentials)
    response = reader.get(
        "/api/v1/admin/store-products",
        {"order_kind": "new", "csa_eligible": "false"},
        **CONTRACT_V2,
    )

    assert changed
    assert response.status_code == 200, response.data
    assert response.data["data"] == []
    assert response.data["meta"] == {"page": 1, "page_size": 30, "total": 0}


@pytest.mark.parametrize("endpoint", ["catalog", "farm"])
def test_mysql_catalog_and_farm_reject_a_second_revision_change(
    monkeypatch, conversion_source, farm_admin_api, endpoint
):
    source = conversion_source
    conversions = []

    def change_sale_mode():
        source.refresh_from_db()
        response = convert(farm_admin_api, source.product)
        assert response.status_code == 200, response.data
        conversions.append(response.data["data"]["sale_mode"])

    if endpoint == "catalog":
        read_capacity = public_catalog.inventory_capacity

        def capacity(*args, **kwargs):
            commit_during_read(change_sale_mode)
            return read_capacity(*args, **kwargs)

        monkeypatch.setattr(public_catalog, "inventory_capacity", capacity)
        response = APIClient().get("/api/v1/public/store-products", {"locale": "vi"}, **CONTRACT_V2)
    else:
        reader = APIClient()
        reader.credentials(**farm_admin_api._credentials)

        def change_before_batch_count(execute, sql, params, many, context):
            if "COUNT(" in sql and FarmProductStockBatch._meta.db_table in sql:
                commit_during_read(change_sale_mode)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(change_before_batch_count):
            response = reader.get(f"{source_url(source)}/batches", **CONTRACT_V2)

    assert conversions == ["weight", "unit"]
    assert response.status_code == 409, response.data
    assert response.data["errors"][0]["code"] == "version_conflict"
