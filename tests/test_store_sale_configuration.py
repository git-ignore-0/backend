from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connection
from rest_framework.test import APIClient

from commerce.models import (
    CatalogTreeLock,
    StoreOrder,
    StoreQuotaReservation,
    StoreStockReservation,
)
from commerce.services import update_product
from farms.services import create_stock_batch, readd_farm_product, remove_farm_product
from memberships.models import MembershipCycleQuota
from tests.test_commerce_catalog_api import admin_api as admin_api
from tests.test_farm_source_lifecycle import intent, values
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_public_store_catalog_api import make_image, make_quota_group
from tests.test_store_delivery import member_client
from tests.test_store_orders import attach_active_membership, guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_weight_products import conversion_payload

pytestmark = pytest.mark.django_db
V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
GUARDED = {**V2, "HTTP_X_NFV_STORE_SALE_CONFIGURATION": "1"}
QUOTE = "/api/v1/public/store-quotes"
CHECKOUT = "/api/v1/public/store-checkouts"
FINGERPRINT = "sale_configuration_fingerprint"
EXPECTED = "expected_sale_configuration_fingerprint"


def catalog_product(client, product, locale="vi"):
    response = client.get(f"/api/v1/public/store-products/{product.slug}?locale={locale}", **V2)
    assert response.status_code == 200, response.data
    return response.data["data"]


def quote_request(product, published, *, quantity=2, use_quota=False):
    request = {
        "delivery_date": guest_payload(product)["delivery_date"],
        "locale": "vi",
        "lines": [
            {
                "product_id": str(product.pk),
                "sale_mode": published["sale_mode"],
                "quantity": quantity,
                "use_quota": use_quota,
                EXPECTED: published[FINGERPRINT],
            }
        ],
    }
    if not use_quota:
        request["guest"] = guest_payload(product)["guest"]
    return request


def checkout_from_quote(client, request):
    response = client.post(QUOTE, request, format="json", **GUARDED)
    assert response.status_code == 200, response.data
    quote = response.data["data"]
    line = quote["lines"][0]
    assert line[EXPECTED] == request["lines"][0][EXPECTED]
    body = {
        **request,
        "idempotency_key": str(uuid4()),
        "lines": [
            {
                key: value
                for key, value in line.items()
                if key not in {"price_basis_quantity", "cash_subtotal_vnd"}
            }
        ],
        "expected_shipping_fee_vnd": int(quote["shipping_fee_vnd"]),
        "expected_total_vnd": int(quote["total_vnd"]),
    }
    if "guest" not in request:
        body.update(
            shipping_address_updated_at=quote["shipping_address_updated_at"],
            shipping_address_version=quote["shipping_address_version"],
        )
    return body


def assert_requote(response, product, reason="sale_configuration_changed"):
    assert response.status_code == 409, response.data
    assert response.data["errors"] == [
        {
            "code": "store_requote_required",
            "context": {"reason": reason, "product_id": str(product.pk)},
        }
    ]
    assert not StoreOrder.objects.exists()
    assert not StoreStockReservation.objects.exists()
    assert not StoreQuotaReservation.objects.exists()


def test_round_trip_requires_requote_with_same_price_and_stock(
    admin_api, active_user, store_product, payment_settings, settings
):
    settings.COMMERCE_WEIGHT_ENABLED = True
    product = store_product
    client = APIClient()
    before = catalog_product(client, product)
    request = quote_request(product, before)
    checkout = checkout_from_quote(client, request)
    source = product.farm_offers.get()
    source = remove_farm_product(**intent(source, active_user), contract_version=2)
    url = f"/api/v1/admin/store-products/{product.pk}"
    for version, mode in [(1, "weight"), (2, "unit")]:
        conversion = {
            **conversion_payload(mode, version=version),
            "retail_price_vnd": str(product.retail_price_vnd),
        }
        response = admin_api.patch(url, conversion, format="json", **V2)
        assert response.status_code == 200, response.data
        if mode == "weight":
            assert_requote(
                client.post(CHECKOUT, checkout, format="json", **GUARDED),
                product,
                reason="sale_mode_changed",
            )
    source.refresh_from_db()
    readd_farm_product(**intent(source, active_user), idempotency_key=uuid4(), contract_version=2)
    source.refresh_from_db()
    create_stock_batch(
        **intent(source, active_user),
        data={**values(before["available_quantity"]), "sale_mode": "unit"},
        contract_version=2,
    )

    after = catalog_product(client, product)
    for field in ("sale_mode", "retail_price_vnd", "available_quantity"):
        assert after[field] == before[field]
    assert after["unit_size"] != before["unit_size"]
    assert after[FINGERPRINT] != before[FINGERPRINT]
    assert_requote(client.post(QUOTE, request, format="json", **GUARDED), product)
    assert_requote(client.post(CHECKOUT, checkout, format="json", **GUARDED), product)

    fresh = checkout_from_quote(client, quote_request(product, after))
    created = client.post(CHECKOUT, fresh, format="json", **GUARDED)
    assert created.status_code == 201, created.data
    assert StoreOrder.objects.get().lines.get().unit_size_snapshot == Decimal("500.000")


@pytest.mark.parametrize("field", ["unit_label_vi", "unit_label_en", "min_order_quantity"])
def test_stale_configuration_is_rejected_before_quantity_validation(store_product, field, settings):
    product = store_product
    if field == "min_order_quantity":
        settings.COMMERCE_WEIGHT_ENABLED = True
        product.sale_mode = "weight"
        product.min_order_quantity = 2
        product.save(update_fields=["sale_mode", "min_order_quantity"])
    client = APIClient()
    request = quote_request(product, catalog_product(client, product))
    checkout = checkout_from_quote(client, request)
    # Simulate the locked checkout reading a newer configuration already committed by a writer.
    setattr(product, field, 3 if field == "min_order_quantity" else "new label")
    product.save(update_fields=[field])

    assert_requote(client.post(QUOTE, request, format="json", **GUARDED), product)
    assert_requote(client.post(CHECKOUT, checkout, format="json", **GUARDED), product)


@pytest.mark.parametrize("field", ["csa_quota_group_id", "csa_quota_cost"])
def test_quota_configuration_change_leaves_quota_and_stock_untouched(
    active_user, store_product, payment_settings, field
):
    product = store_product
    membership = attach_active_membership(active_user, product)
    quota = MembershipCycleQuota.objects.get(cycle__membership=membership)
    client = member_client(active_user)
    request = quote_request(product, catalog_product(client, product), quantity=1, use_quota=True)
    checkout = checkout_from_quote(client, request)
    value = make_quota_group().pk if field == "csa_quota_group_id" else Decimal("3")
    update_product(actor=active_user, product=product, payload={field: value})

    assert_requote(client.post(CHECKOUT, checkout, format="json", **GUARDED), product)
    quota.refresh_from_db()
    assert quota.remaining_units == quota.granted_units == 4


def test_display_edits_do_not_stale_quote_or_change_checkout_replay(
    active_user, store_product, payment_settings
):
    client = APIClient()
    product = store_product
    before = catalog_product(client, product)
    assert catalog_product(client, product, locale="en")[FINGERPRINT] == before[FINGERPRINT]
    listing = client.get("/api/v1/public/store-products?locale=vi", **V2)
    assert listing.data["data"][0][FINGERPRINT] == before[FINGERPRINT]
    legacy = client.get(f"/api/v1/public/store-products/{product.slug}?locale=vi")
    assert FINGERPRINT not in legacy.data["data"]
    checkout = checkout_from_quote(client, quote_request(product, before))
    edited = update_product(
        actor=active_user,
        product=product,
        payload={
            "translations": [
                {"locale": "vi", "name": "Tên mới", "description": "Mô tả mới"},
                {"locale": "en", "name": "Tomato"},
            ],
            "primary_image_id": make_image("changed").pk,
        },
    )
    assert edited.version > product.version
    after = catalog_product(client, product)
    assert after["name"] == "Tên mới" and after["description"] == "Mô tả mới"
    assert after["primary_image"] != before["primary_image"]
    assert after[FINGERPRINT] == before[FINGERPRINT]
    created = client.post(CHECKOUT, checkout, format="json", **GUARDED)
    assert created.status_code == 201, created.data

    group = make_quota_group()
    update_product(
        actor=active_user,
        product=product,
        payload={"csa_quota_group_id": group.pk, "csa_quota_cost": 1},
    )
    replay = client.post(CHECKOUT, checkout, format="json", **GUARDED)
    assert replay.status_code == 200, replay.data
    assert replay.data["data"]["id"] == created.data["data"]["id"]
    assert replay.data["data"]["lines"] == created.data["data"]["lines"]
    assert StoreStockReservation.objects.count() == 1
    checkout["lines"][0][EXPECTED] = catalog_product(client, product)[FINGERPRINT]
    conflict = client.post(CHECKOUT, checkout, format="json", **GUARDED)
    assert conflict.status_code == 409
    assert conflict.data["errors"][0]["code"] == "store_idempotency_conflict"


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_checkout_and_replay_preserve_existing_payload(
    active_user, store_product, payment_settings, version
):
    product = store_product
    client = APIClient()
    body = guest_payload(product)
    headers = V2 if version == 2 else {}
    if version == 2:
        body["lines"][0]["sale_mode"] = "unit"
    created = client.post(CHECKOUT, body, format="json", **headers)
    assert created.status_code == 201, created.data
    update_product(
        actor=active_user,
        product=product,
        payload={"csa_quota_group_id": make_quota_group().pk, "csa_quota_cost": 1},
    )
    replay = client.post(CHECKOUT, body, format="json", **headers)
    assert replay.status_code == 200, replay.data
    assert replay.data["data"]["id"] == created.data["data"]["id"]
    assert StoreOrder.objects.count() == StoreStockReservation.objects.count() == 1
    if version == 2:
        assert client.post(CHECKOUT, body, format="json", **GUARDED).status_code == 400


@pytest.mark.parametrize("endpoint", [QUOTE, CHECKOUT, "/api/v1/store-voucher-preview"])
@pytest.mark.parametrize("fingerprint", [None, "malformed", "a" * 64])
def test_guarded_schema_cannot_fall_back_to_legacy(
    active_user, store_product, endpoint, fingerprint
):
    client = member_client(active_user) if endpoint.endswith("preview") else APIClient()
    body = guest_payload(store_product)
    if endpoint != CHECKOUT:
        body = {key: body[key] for key in ("delivery_date", "guest", "lines")}
        body["lines"][0] = {
            key: body["lines"][0][key] for key in ("product_id", "quantity", "use_quota")
        }
    if endpoint.endswith("preview"):
        body.pop("guest")
        body["coupon_code"] = "code"
    line = body["lines"][0]
    line["sale_mode"] = "unit"
    if fingerprint is not None:
        line[EXPECTED] = fingerprint
    if fingerprint != "a" * 64:
        result = client.post(endpoint, body, format="json", **GUARDED)
        assert result.status_code == 400
        assert EXPECTED in result.data["lines"][0]
    else:
        result = client.post(endpoint, body, format="json", **V2)
        assert result.status_code == 400
        assert EXPECTED in result.data["lines"][0]
    assert not StoreOrder.objects.exists()


@pytest.mark.parametrize(
    "headers",
    [
        {"HTTP_X_NFV_STORE_SALE_CONFIGURATION": "1"},
        {**GUARDED, "HTTP_X_NFV_STORE_SALE_CONFIGURATION": "9"},
    ],
)
def test_guarded_contract_requires_supported_opt_in(store_product, headers):
    result = APIClient().post(CHECKOUT, guest_payload(store_product), format="json", **headers)
    assert result.status_code == 400
    assert "X-NFV-Store-Sale-Configuration" in result.data
    assert not StoreOrder.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "mysql", reason="Requires native MySQL row locks")
@pytest.mark.parametrize("update_first", [True, False])
def test_mysql_sale_configuration_update_and_guarded_checkout(
    active_user, store_product, payment_settings, update_first
):
    product = store_product
    client = APIClient()
    checkout = checkout_from_quote(client, quote_request(product, catalog_product(client, product)))
    group = make_quota_group()
    update, ordered = run_in_lock_order(
        lambda: update_product(
            actor=active_user,
            product=product,
            payload={"csa_quota_group_id": group.pk, "csa_quota_cost": 1},
        ),
        lambda: APIClient().post(CHECKOUT, checkout, format="json", **GUARDED),
        left_first=update_first,
        lock_model=CatalogTreeLock,
    )
    assert update.result().csa_quota_group_id == group.pk
    result = ordered.result()
    if update_first:
        assert_requote(result, product)
    else:
        assert result.status_code == 201, result.data
        assert StoreOrder.objects.get().lines.get().quota_group_id is None
        assert StoreStockReservation.objects.count() == 1
