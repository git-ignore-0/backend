"""Verify gram-based reservation and supply races using native MySQL locks."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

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
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import admin as admin

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="Requires native MySQL row locks"),
]

CONTRACT_V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
CHECKOUT = "/api/v1/public/store-checkouts"
ADMIN_ORDERS = "/api/v1/admin/store-orders"


@pytest.fixture
def weight_stock(settings, store_product):
    settings.COMMERCE_WEIGHT_ENABLED = True
    CatalogTreeLock.objects.get_or_create(pk=1)
    store_product.sale_mode = "weight"
    store_product.min_order_quantity = 100
    store_product.save(update_fields=["sale_mode", "min_order_quantity"])
    batch_a = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    batch_a.quantity_units = 2_000
    batch_a.save(update_fields=["quantity_units"])
    farm_b = Farm.objects.create(name_vi="Nông trại B", name_en="Farm B")
    offer_b = FarmProduct.objects.create(farm=farm_b, product=store_product)
    FarmProductStockBatch.objects.create(
        farm_product=offer_b,
        start_date=batch_a.start_date,
        end_date=batch_a.end_date,
        quantity_units=1_500,
    )
    return store_product, batch_a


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
