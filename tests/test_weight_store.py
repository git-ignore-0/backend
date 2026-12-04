from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest
from django.db.models import QuerySet
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import (
    MAX_STORE_ORDER_AMOUNT_VND,
    CatalogTreeLock,
    Product,
    ShippingAddress,
    StoreOrder,
    StoreOrderLine,
    StorePaymentStatus,
    StoreQuotaReservation,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockReservation,
)
from commerce.store_delivery import VIETNAM
from content.models import AdminCreationReceipt
from farms.models import Farm, FarmProduct, FarmProductStockBatch
from memberships.models import MembershipPaymentSettings
from tests.test_admin_store_order_creation import ORDERS, QUOTE, order_body, unified_body
from tests.test_store_orders import (
    attach_active_membership,
    guest_payload,
    make_store_product,
    quota_checkout_payload,
)
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import admin as admin
from tests.test_weight_farms import assert_weight_snapshot

WEIGHT_CONTRACT = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}


@pytest.fixture
def weight_product(settings):
    settings.COMMERCE_WEIGHT_ENABLED = True
    product = make_store_product(
        sale_mode="weight", min_order_quantity=500, price=180_500, quantity=2_000
    )
    assert_weight_snapshot(FarmProductStockBatch.objects.get(farm_product__product=product))
    return product


def quote(client, product, quantity, *, mode="weight", use_quota=False):
    payload = guest_payload(product)
    return client.post(
        "/api/v1/public/store-quotes",
        {
            "guest": payload["guest"],
            "delivery_date": payload["delivery_date"].isoformat(),
            "lines": [
                {
                    "product_id": str(product.pk),
                    "sale_mode": mode,
                    "quantity": quantity,
                    "use_quota": use_quota,
                }
            ],
        },
        content_type="application/json",
        **WEIGHT_CONTRACT,
    )


def test_weight_calculation_rounds_once_per_line():
    from commerce.sale_quantity import line_subtotal_vnd

    assert line_subtotal_vnd("unit", 2, 25_000) == 50_000
    assert line_subtotal_vnd("weight", 350, 180_001) == 63_000
    assert line_subtotal_vnd("weight", 500, 180_001) == 90_001
    assert line_subtotal_vnd("weight", 535, 180_500) == 96_568
    assert line_subtotal_vnd("weight", 1500, 180_500) == 270_750
    assert line_subtotal_vnd("weight", 1000, 9_007_199_254_740_991) == 9_007_199_254_740_991


def test_mixed_checkout_requotes_when_quota_day_changes_waiting_for_payment(
    active_user, access_token, store_product, payment_settings, supported_area, monkeypatch
):
    CatalogTreeLock.objects.get_or_create(pk=1)
    today = timezone.localdate()
    tomorrow = today + timedelta(days=1)
    clock = datetime.combine(today, time(23, 59, 59), VIETNAM)
    active_user.login_phone_number = "0901234567"
    active_user.save(update_fields=["login_phone_number"])
    membership = attach_active_membership(active_user, store_product)
    membership.cycles.update(end_date=tomorrow)
    weight = Product.objects.create(
        category=store_product.category,
        sku="QUOTA-CLOCK-WEIGHT",
        slug="quota-clock-weight",
        sale_mode="weight",
        min_order_quantity=100,
        unit_size=1,
        unit_label_vi="kg",
        unit_label_en="kg",
        retail_price_vnd=180_500,
        status="active",
        is_published=True,
    )
    source = FarmProduct.objects.create(product=weight, farm=store_product.farm_offers.get().farm)
    FarmProductStockBatch.objects.create(
        farm_product=source, start_date=today, end_date=tomorrow, quantity_units=1500
    )
    access_token.expires = clock + timedelta(hours=1)
    access_token.save(update_fields=["expires"])
    monkeypatch.setattr(timezone, "now", lambda: clock)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    address = ShippingAddress.objects.get(user=active_user)
    payload = quota_checkout_payload(store_product, address, quantity=1)
    payload.update(
        delivery_date=tomorrow.isoformat(),
        expected_shipping_fee_vnd=30_000,
        expected_total_vnd=126_568,
    )
    payload["lines"][0]["sale_mode"] = "unit"
    payload["lines"].append(
        {
            "product_id": str(weight.pk),
            "quantity": 535,
            "sale_mode": "weight",
            "use_quota": False,
            "expected_unit_price_vnd": 180_500,
            "expected_available_quantity": 1500,
            "expected_quota_quantity": 0,
        }
    )
    fetch_all = QuerySet._fetch_all

    def fetch_with_payment_wait(queryset):
        nonlocal clock
        fetch_all(queryset)
        if queryset.model is MembershipPaymentSettings and queryset.query.select_for_update:
            clock += timedelta(seconds=2)

    monkeypatch.setattr(QuerySet, "_fetch_all", fetch_with_payment_wait)
    response = client.post(
        "/api/v1/public/store-checkouts", payload, format="json", **WEIGHT_CONTRACT
    )
    assert response.status_code == 409, response.data
    assert response.json()["errors"] == [
        {"code": "store_requote_required", "context": {"reason": "quota_changed"}}
    ]
    assert not StoreOrder.objects.exists()
    assert not StoreQuotaReservation.objects.exists()
    assert not StoreStockReservation.objects.exists()


def test_order_collection_validates_contract_even_when_empty(admin):
    response = admin.get("/api/v1/admin/store-orders", HTTP_X_NFV_COMMERCE_CONTRACT="unsupported")
    assert response.status_code == 400, response.data


@pytest.mark.parametrize(("quantity", "status"), [(499, 400), (535, 200), (1500, 200), (2001, 409)])
def test_guest_quote_enforces_weight_min_and_single_farm_capacity(
    client, weight_product, quantity, status
):
    response = quote(client, weight_product, quantity)
    assert response.status_code == status, response.json()
    if quantity == 535:
        line = response.json()["data"]["lines"][0]
        assert line["cash_subtotal_vnd"] == "96568"
        assert line["price_basis_quantity"] == 1000
        assert line["expected_available_quantity"] == 2000


def test_weight_checkout_accepts_the_command_fields_from_quote(
    client, weight_product, payment_settings
):
    quoted = quote(client, weight_product, 535).json()["data"]
    quoted_line = quoted["lines"][0]
    payload = guest_payload(weight_product)
    payload.update(
        delivery_date=quoted["delivery_date"],
        expected_shipping_fee_vnd=int(quoted["shipping_fee_vnd"]),
        expected_total_vnd=int(quoted["total_vnd"]),
        lines=[quoted_line],
    )
    url = "/api/v1/public/store-checkouts"
    rejected = client.post(url, payload, content_type="application/json", **WEIGHT_CONTRACT)
    assert rejected.status_code == 400, rejected.json()
    assert not StoreStockReservation.objects.exists()

    payload["lines"] = [
        {
            key: quoted_line[key]
            for key in (
                "product_id",
                "sale_mode",
                "quantity",
                "use_quota",
                "expected_unit_price_vnd",
                "expected_available_quantity",
                "expected_quota_quantity",
            )
        }
    ]
    result = client.post(url, payload, content_type="application/json", **WEIGHT_CONTRACT)
    assert result.status_code == 201, result.json()
    assert result.json()["data"]["total_vnd"] == "126568"
    assert StoreStockReservation.objects.get().quantity == 535


def test_weight_checkout_holds_one_farm_and_replays_with_sales_disabled(
    client, weight_product, payment_settings, settings
):
    farm = Farm.objects.create(name_vi="Farm B", name_en="Farm B")
    link = FarmProduct.objects.create(farm=farm, product=weight_product)
    today = timezone.localdate()
    FarmProductStockBatch.objects.create(
        farm_product=link,
        start_date=today,
        end_date=today + timedelta(days=1),
        quantity_units=1500,
    )
    payload = guest_payload(weight_product, quantity=2000, expected_available=2000)
    payload["delivery_date"] = today.isoformat()
    payload["lines"][0].update(sale_mode="weight", expected_unit_price_vnd=180500)
    payload["expected_total_vnd"] = 391_000
    url = "/api/v1/public/store-checkouts"
    created = client.post(url, payload, content_type="application/json", **WEIGHT_CONTRACT)
    assert created.status_code == 201, created.json()
    assert created.json()["data"]["lines"][0]["sale_mode"] == "weight"
    assert StoreStockReservation.objects.get().quantity == 2000
    assert (
        quote(client, weight_product, 2000).json()["errors"][0]["context"]["available_quantity"]
        == 1500
    )
    assert quote(client, weight_product, 1500).status_code == 200
    settings.COMMERCE_WEIGHT_ENABLED = False
    replay = client.post(url, payload, content_type="application/json", **WEIGHT_CONTRACT)
    assert replay.status_code == 200, replay.json()
    assert replay.json()["data"]["id"] == created.json()["data"]["id"]
    assert StoreOrder.objects.count() == 1


def test_legacy_quote_rejects_weight_even_when_quantity_fits_legacy_cap(client, weight_product):
    payload = guest_payload(weight_product)
    response = client.post(
        "/api/v1/public/store-quotes",
        {
            "guest": payload["guest"],
            "delivery_date": payload["delivery_date"].isoformat(),
            "lines": [{"product_id": str(weight_product.pk), "quantity": 535, "use_quota": False}],
        },
        content_type="application/json",
    )
    assert response.status_code == 409, response.json()
    assert response.json()["errors"][0]["code"] == "commerce_contract_upgrade_required"


@pytest.mark.parametrize("quantity", [True, "535", 535.0])
def test_v2_quantity_is_a_json_integer(client, weight_product, quantity):
    assert quote(client, weight_product, quantity).status_code == 400


def test_weight_cannot_use_quota(client, weight_product):
    response = quote(client, weight_product, 535, use_quota=True)
    assert response.status_code == 400, response.json()
    assert response.json()["errors"][0]["code"] == "store_quota_unavailable"


def test_weight_quote_rejects_total_above_client_money_range(
    client, weight_product, supported_area
):
    supported_area.shipping_fee_vnd = MAX_STORE_ORDER_AMOUNT_VND
    supported_area.save(update_fields=["shipping_fee_vnd"])
    response = quote(client, weight_product, 535)
    assert response.status_code == 400, response.json()
    assert response.json()["errors"] == [{"code": "store_order_amount_out_of_range"}]
    assert not StoreStockReservation.objects.exists()


@pytest.mark.parametrize("overflow", [False, True])
def test_v1_unit_checkout_respects_safe_total_for_payment_qr(
    client, admin, store_product, supported_area, payment_settings, overflow
):
    total = MAX_STORE_ORDER_AMOUNT_VND + int(overflow)
    supported_area.shipping_fee_vnd = total - store_product.retail_price_vnd
    supported_area.save(update_fields=["shipping_fee_vnd"])
    body = guest_payload(store_product, quantity=1)
    body.update(expected_shipping_fee_vnd=supported_area.shipping_fee_vnd, expected_total_vnd=total)
    quoted = client.post(
        "/api/v1/public/store-quotes",
        {
            "guest": body["guest"],
            "delivery_date": body["delivery_date"].isoformat(),
            "lines": [{"product_id": str(store_product.pk), "quantity": 1, "use_quota": False}],
        },
        content_type="application/json",
    )
    created = client.post("/api/v1/public/store-checkouts", body, content_type="application/json")
    if overflow:
        for response in (quoted, created):
            assert response.status_code == 400, response.data
            assert response.json()["errors"] == [{"code": "store_order_amount_out_of_range"}]
        assert not StoreOrder.objects.exists()
        assert not StoreStockReservation.objects.exists()
        return
    assert quoted.status_code == 200, quoted.data
    assert created.status_code == 201, created.data
    order = created.json()["data"]
    approved = admin.post(
        f"/api/v1/admin/store-orders/{order['id']}/approve",
        {
            "idempotency_key": str(uuid4()),
            "sources": [
                {
                    "line_id": order["lines"][0]["id"],
                    "farm_id": str(store_product.farm_offers.get().farm_id),
                }
            ],
        },
        format="json",
    )
    assert approved.status_code == 200, approved.data
    assert approved.json()["data"]["payment"]["qr_payload"]["amount"] == total


def test_zero_total_weight_order_allocates_and_delivers_without_payment(
    client, admin, weight_product, supported_area
):
    supported_area.shipping_fee_vnd = 0
    supported_area.save(update_fields=["shipping_fee_vnd"])
    weight_product.min_order_quantity = 1
    weight_product.retail_price_vnd = 400
    weight_product.save(update_fields=["min_order_quantity", "retail_price_vnd"])
    body = guest_payload(weight_product, quantity=1, expected_available=2000)
    body["lines"][0].update(sale_mode="weight", expected_unit_price_vnd=400)
    body.update(expected_shipping_fee_vnd=0, expected_total_vnd=0)
    created = client.post(
        "/api/v1/public/store-checkouts", body, content_type="application/json", **WEIGHT_CONTRACT
    )
    assert created.status_code == 201, created.data
    order = created.json()["data"]
    assert order["lines"][0]["cash_subtotal_vnd"] == order["total_vnd"] == "0"
    assert order["payment"] is None
    assert order["payment_status"] == StorePaymentStatus.NOT_REQUIRED
    url = f"/api/v1/admin/store-orders/{order['id']}"
    approved = admin.post(
        f"{url}/approve",
        {
            "idempotency_key": str(uuid4()),
            "sources": [
                {
                    "line_id": order["lines"][0]["id"],
                    "farm_id": str(weight_product.farm_offers.get().farm_id),
                }
            ],
        },
        format="json",
        **WEIGHT_CONTRACT,
    )
    assert approved.status_code == 200, approved.data
    assert approved.json()["data"]["status"] == "pending_delivery"
    assert StoreStockMovement.objects.get().quantity == 1
    delivered = admin.post(
        f"{url}/deliver", {"idempotency_key": str(uuid4())}, format="json", **WEIGHT_CONTRACT
    )
    assert delivered.status_code == 200, delivered.data
    assert delivered.json()["data"]["status"] == "delivered"
    assert delivered.json()["data"]["payment_status"] == StorePaymentStatus.NOT_REQUIRED


def test_mixed_order_has_fixed_total_and_weight_allocation(
    client, admin, weight_product, payment_settings
):
    weight_batch = FarmProductStockBatch.objects.get(farm_product__product=weight_product)
    unit = Product.objects.create(
        category=weight_product.category,
        sku="UNIT-BUNCH",
        slug="unit-bunch",
        unit_size=1,
        unit_label_vi="bó",
        unit_label_en="bunch",
        retail_price_vnd=25_000,
        status="active",
        is_published=True,
    )
    unit_source = FarmProduct.objects.create(farm=weight_batch.farm_product.farm, product=unit)
    FarmProductStockBatch.objects.create(
        farm_product=unit_source,
        quantity_units=5,
        start_date=weight_batch.start_date,
        end_date=weight_batch.end_date,
    )
    payload = guest_payload(weight_product, quantity=535, expected_available=2000)
    payload["delivery_date"] = payload["delivery_date"].isoformat()
    payload["lines"][0].update(sale_mode="weight", expected_unit_price_vnd=180_500)
    payload["lines"].append(
        {
            "product_id": str(unit.pk),
            "sale_mode": "unit",
            "quantity": 2,
            "use_quota": False,
            "expected_unit_price_vnd": 25_000,
            "expected_available_quantity": 5,
            "expected_quota_quantity": 0,
        }
    )
    payload["expected_total_vnd"] = 176_568
    created = client.post(
        "/api/v1/public/store-checkouts",
        payload,
        content_type="application/json",
        **WEIGHT_CONTRACT,
    )
    assert created.status_code == 201, created.json()
    order = created.json()["data"]
    assert order["subtotal_vnd"] == "146568"
    assert [line["cash_subtotal_vnd"] for line in order["lines"]] == ["96568", "50000"]
    assert order["payment"] is None
    url = f"/api/v1/admin/store-orders/{order['id']}/approve"
    approval = {
        "idempotency_key": str(uuid4()),
        "sources": [
            {"line_id": line["id"], "farm_id": str(weight_batch.farm_product.farm_id)}
            for line in order["lines"]
        ],
    }
    rejected = admin.post(url, approval, format="json")
    assert rejected.status_code == 409, rejected.data
    assert not StoreStockMovement.objects.exists()
    approved = admin.post(url, approval, format="json", **WEIGHT_CONTRACT)
    assert approved.status_code == 200, approved.data
    assert approved.data["data"]["payment"]["qr_payload"]["amount"] == 176_568
    assert StoreStockMovement.objects.get(batch=weight_batch).quantity == 535
    cancellation = admin.post(
        f"/api/v1/admin/store-orders/{order['id']}/cancel",
        {"idempotency_key": str(uuid4()), "reason": "Hết nhu cầu"},
        format="json",
        **WEIGHT_CONTRACT,
    )
    assert cancellation.status_code == 200, cancellation.data
    assert StoreStockMovement.objects.get(batch=weight_batch, kind="restock").quantity == 535


def test_historical_admin_weight_uses_historical_rate_and_no_stock(admin, weight_product):
    url = "/api/v1/admin/store-orders"
    body = order_body(weight_product, kind="historical", quantity=50)
    body["lines"][0].update(sale_mode="weight", unit_price_vnd="180500")
    response = admin.post(f"{url}/quote", body, format="json", **WEIGHT_CONTRACT)
    assert response.status_code == 200, response.data
    preview = response.data["data"]
    assert preview["subtotal_vnd"] == "9025"
    assert preview["lines"][0]["price_basis_quantity"] == 1000
    created = admin.post(
        url,
        {**body, "confirmation": preview["confirmation"], "idempotency_key": str(uuid4())},
        format="json",
        **WEIGHT_CONTRACT,
    )
    assert created.status_code == 201, created.data
    order = StoreOrder.objects.get()
    assert order.is_historical
    assert order.lines.get().quantity == 50
    assert order.lines.get().sale_mode_snapshot == "weight"
    assert not StoreStockReservation.objects.exists()
    assert not StoreStockMovement.objects.exists()


def test_admin_weight_checkout_rechecks_delivery_date_after_receipt_claim(
    admin, weight_product, payment_settings, monkeypatch
):
    from commerce import admin_store_orders

    today = timezone.localdate()
    clock = datetime.combine(today, time(23, 59, 59), VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: clock)
    url = "/api/v1/admin/store-orders"
    body = order_body(weight_product, quantity=535)
    body["lines"][0]["sale_mode"] = "weight"
    quoted = admin.post(f"{url}/quote", body, format="json", **WEIGHT_CONTRACT)
    assert quoted.status_code == 200, quoted.data
    payload = {
        **body,
        "confirmation": quoted.data["data"]["confirmation"],
        "idempotency_key": str(uuid4()),
    }
    claim = admin_store_orders.claim_creation_receipt

    def claim_after_midnight(**kwargs):
        nonlocal clock
        receipt = claim(**kwargs)
        clock += timedelta(seconds=2)
        return receipt

    monkeypatch.setattr(admin_store_orders, "claim_creation_receipt", claim_after_midnight)
    response = admin.post(url, payload, format="json", **WEIGHT_CONTRACT)
    assert response.status_code == 400, response.data
    assert response.json()["errors"][0]["code"] == "store_delivery_date_invalid"
    assert not StoreOrder.objects.exists()
    assert not StoreStockReservation.objects.exists()
    assert not AdminCreationReceipt.objects.exists()


def test_weight_source_suggestion_covers_a_line_above_legacy_allocation_cap(
    client, admin, weight_product, payment_settings
):
    quantity = 1_000_000
    batch = FarmProductStockBatch.objects.get(farm_product__product=weight_product)
    batch.quantity_units = quantity
    batch.save(update_fields=["quantity_units"])
    payload = guest_payload(weight_product, quantity=quantity, expected_available=quantity)
    payload["delivery_date"] = payload["delivery_date"].isoformat()
    payload["lines"][0].update(sale_mode="weight", expected_unit_price_vnd=180_500)
    payload["expected_total_vnd"] = 180_530_000
    created = client.post(
        "/api/v1/public/store-checkouts",
        payload,
        content_type="application/json",
        **WEIGHT_CONTRACT,
    )
    assert created.status_code == 201, created.json()
    order_id = created.json()["data"]["id"]
    detail = admin.get(f"/api/v1/admin/store-orders/{order_id}", **WEIGHT_CONTRACT)
    assert detail.status_code == 200, detail.data
    assert [row["quantity"] for row in detail.data["data"]["allocation_suggestion"]] == [quantity]


def test_legacy_weight_order_read_leaves_expiry_for_a_compatible_request(
    client, weight_product, payment_settings
):
    payload = guest_payload(weight_product, quantity=535, expected_available=2000)
    payload["delivery_date"] = payload["delivery_date"].isoformat()
    payload["lines"][0].update(sale_mode="weight", expected_unit_price_vnd=180_500)
    payload["expected_total_vnd"] = 126_568
    created = client.post(
        "/api/v1/public/store-checkouts",
        payload,
        content_type="application/json",
        **WEIGHT_CONTRACT,
    )
    assert created.status_code == 201, created.json()
    data = created.json()["data"]
    order = StoreOrder.objects.get(pk=data["id"])
    order.expires_at = timezone.now() - timedelta(seconds=1)
    order.save(update_fields=["expires_at"])
    url = f"/api/v1/public/store-orders/{order.pk}"
    access = {"HTTP_X_STORE_ACCESS_TOKEN": data["guest_access_token"]}

    legacy = client.get(url, **access)
    assert legacy.status_code == 409
    assert legacy.json() == {"errors": [{"code": "commerce_contract_upgrade_required"}]}
    assert legacy.headers["Cache-Control"] == "private, no-store"
    assert legacy.headers["Pragma"] == "no-cache"
    order.refresh_from_db()
    assert order.status == "pending_review"
    assert StoreStockReservation.objects.get().released_at is None

    assert client.get(url, **access, **WEIGHT_CONTRACT).status_code == 200
    order.refresh_from_db()
    assert order.status == "cancelled"
    assert StoreStockReservation.objects.get().released_at is not None


@pytest.mark.parametrize(("quantity", "amount"), [(1, "181"), (499, "90070"), (535, "96568")])
def test_unified_weight_price_uses_shared_vnd_rounding(
    admin, weight_product, payment_settings, settings, quantity, amount
):
    settings.COMMERCE_WEIGHT_ENABLED = False
    body = unified_body(weight_product, managed=False)
    body["lines"][0].update(sale_mode="weight", quantity=quantity, unit_price_vnd=180_500)
    quote = admin.post(QUOTE, body, format="json", **WEIGHT_CONTRACT)
    assert quote.status_code == 200, quote.data
    line = quote.data["data"]["lines"][0]
    assert line["price_basis_quantity"] == 1000
    assert quote.data["data"]["total_vnd"] == line["subtotal_vnd"] == amount
    payload = {
        **body,
        "confirmation": quote.data["data"]["confirmation"],
        "idempotency_key": str(uuid4()),
    }
    response = admin.post(ORDERS, payload, format="json", **WEIGHT_CONTRACT)
    assert response.status_code == 201, response.data
    order_line = StoreOrderLine.objects.get()
    assert (order_line.quantity, order_line.sale_mode_snapshot, order_line.cash_subtotal_vnd) == (
        quantity,
        "weight",
        int(amount),
    )
    assert not StoreStockReservation.objects.exists()
    assert not StoreStockAllocation.objects.exists()
    assert not StoreStockMovement.objects.exists()
    weight_product.refresh_from_db()
    assert weight_product.min_order_quantity == 500


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, 2_147_483_648])
def test_unified_unmanaged_weight_rejects_invalid_base_quantity(
    admin, weight_product, payment_settings, quantity
):
    body = unified_body(weight_product, managed=False)
    body["lines"][0].update(sale_mode="weight", quantity=500)
    quote = admin.post(QUOTE, body, format="json", **WEIGHT_CONTRACT)
    assert quote.status_code == 200, quote.data
    body["lines"][0]["quantity"] = quantity
    result = admin.post(QUOTE, body, format="json", **WEIGHT_CONTRACT)
    assert result.status_code == 400
    assert "quantity" in result.data["lines"][0]
    result = admin.post(
        ORDERS,
        {
            **body,
            "confirmation": quote.data["data"]["confirmation"],
            "idempotency_key": str(uuid4()),
        },
        format="json",
        **WEIGHT_CONTRACT,
    )
    assert result.status_code == 400
    assert "quantity" in result.data["lines"][0]
    assert not StoreOrder.objects.exists()


def test_unified_managed_weight_applies_the_current_purchase_minimum(
    admin, weight_product, payment_settings, settings
):
    body = unified_body(weight_product)
    body["lines"][0].update(sale_mode="weight", quantity=500)
    quote = admin.post(QUOTE, body, format="json", **WEIGHT_CONTRACT)
    assert quote.status_code == 200, quote.data
    valid_payload = {
        **body,
        "confirmation": quote.data["data"]["confirmation"],
        "idempotency_key": str(uuid4()),
    }
    too_small = {**body, "lines": [{**body["lines"][0], "quantity": 499}]}
    bad = admin.post(QUOTE, too_small, format="json", **WEIGHT_CONTRACT)
    assert bad.status_code == 400
    assert bad.data["errors"][0]["context"]["min_order_quantity"] == 500
    bad_create = admin.post(
        ORDERS, {**valid_payload, **too_small}, format="json", **WEIGHT_CONTRACT
    )
    assert bad_create.status_code == 400
    assert bad_create.data["errors"][0]["code"] == bad.data["errors"][0]["code"]
    assert not StoreOrder.objects.exists()
    settings.COMMERCE_WEIGHT_ENABLED = False
    disabled = admin.post(QUOTE, body, format="json", **WEIGHT_CONTRACT)
    assert disabled.status_code == 409
    assert disabled.data["errors"][0]["code"] == "commerce_weight_disabled"
    settings.COMMERCE_WEIGHT_ENABLED = True
    assert admin.post(ORDERS, valid_payload, format="json", **WEIGHT_CONTRACT).status_code == 201
    assert StoreStockMovement.objects.get().quantity == 500
