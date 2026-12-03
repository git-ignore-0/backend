from decimal import Decimal
from io import StringIO
from json import loads
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection
from rest_framework.test import APIClient

from commerce.models import CatalogTreeLock, Product, StoreOrder, StoreStockReservation
from farms.models import FarmProductStockBatch
from farms.preflight import validate_lifecycle_preflight
from memberships import csa_rounds
from tests.test_commerce_catalog_api import admin_api as admin_api
from tests.test_commerce_catalog_api import product_payload
from tests.test_csa_rounds import context as context
from tests.test_public_store_catalog_api import (
    make_category,
    make_image,
    make_product,
    make_quota_group,
)
from tests.test_store_delivery import checkout_body, member_client
from tests.test_store_delivery import companion as companion
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = pytest.mark.django_db
ADMIN_PRODUCTS = "/api/v1/admin/store-products"
PUBLIC_PRODUCTS = "/api/v1/public/store-products"
PUBLIC_CATEGORIES = "/api/v1/public/store-categories"
V2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}


@pytest.fixture
def weight_payload():
    CatalogTreeLock.objects.get_or_create(pk=1)
    category = make_category("meat")
    return {
        **product_payload(category.pk, image_id=str(make_image("pork").pk)),
        "sku": "PORK",
        "slug": "pork",
        "sale_mode": "weight",
        "retail_price_vnd": 180_500,
    }


def add_weight_stock(product, unit):
    unit_batch = FarmProductStockBatch.objects.get(farm_product__product=unit)
    offer = product.farm_offers.create(farm=unit_batch.farm_product.farm)
    offer.stock_batches.create(
        start_date=unit_batch.start_date, end_date=unit_batch.end_date, quantity_units=2000
    )


@pytest.mark.parametrize("minimum", [None, 500])
def test_weight_product_creation_sets_price_basis_and_initial_minimum(
    admin_api, settings, weight_payload, minimum
):
    settings.COMMERCE_WEIGHT_ENABLED = True
    body = {**weight_payload, "idempotency_key": str(uuid4())}
    if minimum is not None:
        body["min_order_quantity"] = minimum
        for key in ("unit_size", "unit_label_vi", "unit_label_en"):
            del body[key]
    response = admin_api.post(ADMIN_PRODUCTS, body, format="json", **V2)

    assert response.status_code == 201, response.json()
    data = response.json()["data"]
    assert data["sale_mode"] == "weight"
    assert data["min_order_quantity"] == (100 if minimum is None else 500)
    assert data["price_basis_quantity"] == 1000
    assert data["retail_price_vnd"] == "180500"
    product = Product.objects.get(pk=data["id"])
    assert product.unit_size == Decimal("1.000")
    assert product.unit_label_vi == product.unit_label_en == "kg"

    settings.COMMERCE_WEIGHT_ENABLED = False
    replay = admin_api.post(ADMIN_PRODUCTS, body, format="json", **V2)
    assert replay.status_code == 200
    assert replay.json()["data"] == data
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    assert admin_api.get(url).status_code == 409
    assert admin_api.get(url, **V2).status_code == 200


@pytest.mark.parametrize("minimum", [0, True, "500", 500.0, None, 2_147_483_648])
def test_weight_product_minimum_requires_a_positive_json_integer(
    admin_api, settings, weight_payload, minimum
):
    settings.COMMERCE_WEIGHT_ENABLED = True
    response = admin_api.post(
        ADMIN_PRODUCTS, {**weight_payload, "min_order_quantity": minimum}, format="json", **V2
    )

    assert response.status_code == 400
    assert "min_order_quantity" in response.json()
    assert not Product.objects.exists()


def test_weight_product_rejects_quota_and_cannot_change_mode_or_minimum(
    admin_api, settings, weight_payload
):
    settings.COMMERCE_WEIGHT_ENABLED = True
    quota_group = make_quota_group()
    rejected_unit = admin_api.post(
        ADMIN_PRODUCTS,
        {**weight_payload, "sale_mode": "unit", "min_order_quantity": 100},
        format="json",
        **V2,
    )
    assert rejected_unit.status_code == 400
    assert "min_order_quantity" in rejected_unit.json()
    assert not Product.objects.exists()

    response = admin_api.post(
        ADMIN_PRODUCTS,
        {
            **weight_payload,
            "csa_quota_group_id": str(quota_group.pk),
            "csa_quota_cost": 1,
        },
        format="json",
        **V2,
    )
    assert response.status_code == 400
    assert "csa_quota_group_id" in response.json()

    response = admin_api.post(ADMIN_PRODUCTS, weight_payload, format="json", **V2)
    assert response.status_code == 201, response.json()
    url = f"{ADMIN_PRODUCTS}/{response.json()['data']['id']}"
    rejected_patch = admin_api.patch(url, {"csa_quota_cost": 1}, format="json", **V2)
    assert rejected_patch.status_code == 400
    assert "csa_quota_cost" in rejected_patch.json()
    for patch in ({"sale_mode": "unit"}, {"min_order_quantity": 500}):
        assert admin_api.patch(url, patch, format="json", **V2).status_code == 400
    assert admin_api.patch(url, {"sale_mode": "unit"}, format="json").status_code == 409
    product = Product.objects.get(sku="PORK")
    assert (product.sale_mode, product.min_order_quantity, product.version) == ("weight", 100, 1)


def test_weight_feature_switch_blocks_create_and_activation_but_allows_discontinuing(
    admin_api, settings, weight_payload
):
    settings.COMMERCE_WEIGHT_ENABLED = False
    response = admin_api.post(ADMIN_PRODUCTS, weight_payload, format="json", **V2)
    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "commerce_weight_disabled"
    assert not Product.objects.exists()

    settings.COMMERCE_WEIGHT_ENABLED = True
    response = admin_api.post(ADMIN_PRODUCTS, weight_payload, format="json")
    assert response.status_code == 409
    response = admin_api.post(ADMIN_PRODUCTS, weight_payload, format="json", **V2)
    assert response.status_code == 201, response.json()
    url = f"{ADMIN_PRODUCTS}/{response.json()['data']['id']}/transition"
    activate = {"expected_status": "draft", "target_status": "active"}
    settings.COMMERCE_WEIGHT_ENABLED = False
    assert admin_api.post(url, activate, format="json", **V2).status_code == 409
    settings.COMMERCE_WEIGHT_ENABLED = True
    assert admin_api.post(url, activate, format="json", **V2).status_code == 200
    settings.COMMERCE_WEIGHT_ENABLED = False
    discontinue = {"expected_status": "active", "target_status": "discontinued"}
    assert admin_api.post(url, discontinue, format="json", **V2).status_code == 200


def test_legacy_product_keeps_shape_and_weight_public_visibility_is_versioned(
    admin_api, settings, weight_payload, store_product
):
    settings.COMMERCE_WEIGHT_ENABLED = True
    legacy = dict(weight_payload, sku="LEGACY", slug="legacy")
    del legacy["sale_mode"]
    response = admin_api.post(ADMIN_PRODUCTS, legacy, format="json")
    assert response.status_code == 201
    legacy_data = response.json()["data"]
    assert {"sale_mode", "min_order_quantity", "price_basis_quantity"}.isdisjoint(legacy_data)
    assert Product.objects.get(pk=legacy_data["id"]).sale_mode == "unit"

    response = admin_api.post(ADMIN_PRODUCTS, weight_payload, format="json", **V2)
    assert response.status_code == 201, response.json()
    product = Product.objects.get(pk=response.json()["data"]["id"])
    add_weight_stock(product, store_product)
    FarmProductStockBatch.objects.filter(farm_product__product=store_product).update(
        quantity_units=12500
    )
    activate = {"expected_status": "draft", "target_status": "active"}
    assert (
        admin_api.post(
            f"{ADMIN_PRODUCTS}/{product.pk}/transition", activate, format="json", **V2
        ).status_code
        == 200
    )

    public = APIClient()
    first_page = f"{PUBLIC_PRODUCTS}?locale=vi&page_size=1&sort=price_desc"
    v1 = public.get(first_page).json()
    v2 = public.get(first_page, **V2).json()
    assert v1["meta"]["total"] == 1
    assert v1["data"][0]["slug"] == store_product.slug
    assert "sale_mode" not in v1["data"][0]
    assert v2["meta"]["total"] == 2
    assert v2["data"][0]["slug"] == store_product.slug

    unit = public.get(f"{PUBLIC_PRODUCTS}/{store_product.slug}?locale=vi", **V2).json()["data"]
    assert unit["sale_mode"] == "unit"
    assert unit["unit_label"] == "kg"
    assert unit["min_order_quantity"] == unit["price_basis_quantity"] == 1
    assert unit["available_quantity"] == 12500 and unit["max_order_quantity"] == 999

    detail_url = f"{PUBLIC_PRODUCTS}/{product.slug}?locale=vi"
    assert public.get(detail_url).status_code == 404
    weight_detail = public.get(detail_url, **V2)
    assert weight_detail.status_code == 200
    weight = weight_detail.json()["data"]
    assert weight["available_quantity"] == weight["max_order_quantity"] == 2000
    assert weight["price_basis_quantity"] == 1000
    assert public.get(first_page, HTTP_X_NFV_COMMERCE_CONTRACT="3").status_code == 400
    legacy_admin = admin_api.get(ADMIN_PRODUCTS)
    assert legacy_admin.status_code == 409
    assert legacy_admin.headers["Cache-Control"] == "private, no-store"
    assert admin_api.get(ADMIN_PRODUCTS, **V2).status_code == 200
    categories_url = f"{PUBLIC_CATEGORIES}?locale=vi"
    assert [row["slug"] for row in public.get(categories_url).json()["data"]] == ["vegetables"]
    categories = public.get(categories_url, **V2)
    assert "X-NFV-Commerce-Contract" in categories["Vary"]
    assert {row["slug"] for row in categories.json()["data"]} == {"vegetables", "meat"}

    settings.COMMERCE_WEIGHT_ENABLED = False
    assert public.get(detail_url, **V2).status_code == 404
    assert admin_api.get(f"{ADMIN_PRODUCTS}/{product.pk}", **V2).status_code == 200


def test_v2_catalog_compares_rounded_price_of_minimum_order(settings, store_product):
    settings.COMMERCE_WEIGHT_ENABLED = True
    weight = make_product("pork", store_product.category)
    Product.objects.filter(pk=weight.pk).update(
        sale_mode="weight", min_order_quantity=535, retail_price_vnd=180_500
    )
    public = APIClient()

    for sort, expected in (
        ("price_asc", [store_product.slug, weight.slug]),
        ("price_desc", [weight.slug, store_product.slug]),
    ):
        result = public.get(PUBLIC_PRODUCTS, {"locale": "vi", "sort": sort}, **V2)
        assert result.status_code == 200, result.data
        assert [item["slug"] for item in result.json()["data"]] == expected

    match = public.get(
        PUBLIC_PRODUCTS, {"locale": "vi", "price_min": 96_568, "price_max": 96_568}, **V2
    )
    assert [item["slug"] for item in match.json()["data"]] == [weight.slug]
    assert match.json()["data"][0]["retail_price_vnd"] == 180_500
    below = public.get(PUBLIC_PRODUCTS, {"locale": "vi", "price_max": 96_567}, **V2)
    assert [item["slug"] for item in below.json()["data"]] == [store_product.slug]
    legacy = public.get(PUBLIC_PRODUCTS, {"locale": "vi", "price_min": 45_000, "price_max": 45_000})
    assert [item["slug"] for item in legacy.json()["data"]] == [store_product.slug]
    Product.objects.filter(pk=weight.pk).update(
        min_order_quantity=2_147_483_647, retail_price_vnd=1_000_000_000
    )
    high = public.get(PUBLIC_PRODUCTS, {"locale": "vi", "price_min": 2_147_483_647_000_000}, **V2)
    assert high.status_code == 200, high.data
    assert [item["slug"] for item in high.json()["data"]] == [weight.slug]


def test_weight_stock_below_minimum_has_no_purchasable_quantity(settings, store_product):
    settings.COMMERCE_WEIGHT_ENABLED = True
    weight = make_product("pork", store_product.category)
    Product.objects.filter(pk=weight.pk).update(sale_mode="weight", min_order_quantity=100)
    add_weight_stock(weight, store_product)
    batches = FarmProductStockBatch.objects.filter(farm_product__product=weight)
    public = APIClient()
    url = f"{PUBLIC_PRODUCTS}/{weight.slug}?locale=vi"
    for stock, maximum in ((80, 0), (100, 100)):
        batches.update(quantity_units=stock)
        response = public.get(url, **V2)
        assert response.status_code == 200, response.data
        item = response.json()["data"]
        assert (item["available_quantity"], item["max_order_quantity"]) == (stock, maximum)


def test_csa_excludes_weight_products_and_rejects_direct_selection(context):
    user, unit, _, round_, _ = context
    weight = make_product("csa-weight", unit.category)
    Product.objects.filter(pk=weight.pk).update(sale_mode="weight", min_order_quantity=100)
    client = APIClient()
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email"))
    url = f"/api/v1/csa-rounds/{round_.pk}/products"
    response = client.get(url)
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["data"]] == [str(unit.pk)]
    with pytest.raises(csa_rounds.CSARoundError, match="csa_product_unavailable"):
        csa_rounds.save_selection(
            round_id=round_.pk, user=user, lines=[{"product_id": weight.pk, "quantity": 100}]
        )


def test_csa_existing_hold_cannot_be_reduced_or_written_as_weight(context):
    user, unit, _, round_, _ = context
    selection = csa_rounds.save_selection(
        round_id=round_.pk, user=user, lines=[{"product_id": unit.pk, "quantity": 2}]
    )
    # Simulate an inconsistent linked selection through the database, bypassing
    # the catalog service, which makes sale mode immutable.
    Product.objects.filter(pk=unit.pk).update(
        sale_mode="weight", min_order_quantity=100, csa_quota_group=None, csa_quota_cost=0
    )
    assert csa_rounds.selection_held_lines(selection, now=round_.opens_at) == {}
    with pytest.raises(csa_rounds.CSARoundError, match="csa_product_unavailable"):
        csa_rounds.save_selection(
            round_id=round_.pk, user=user, lines=[{"product_id": unit.pk, "quantity": 1}]
        )
    with pytest.raises(csa_rounds.CSARoundError, match="csa_product_unavailable"):
        csa_rounds.process_round(round_.pk, now=round_.closes_at)
    assert not StoreOrder.objects.exists()


def test_weight_retail_order_qualifies_for_companion_delivery(
    companion, payment_settings, settings
):
    (user, unit, _, round_, _), selection = companion
    assert selection.order.lines.get().sale_mode_snapshot == "unit"
    settings.COMMERCE_WEIGHT_ENABLED = True
    weight = make_product("companion-weight", unit.category, price=180_500)
    Product.objects.filter(pk=weight.pk).update(sale_mode="weight", min_order_quantity=100)
    add_weight_stock(weight, unit)

    client = member_client(user)
    response = client.post(
        "/api/v1/public/store-quotes",
        {
            "delivery_date": round_.delivery_date.isoformat(),
            "lines": [
                {
                    "product_id": str(weight.pk),
                    "sale_mode": "weight",
                    "quantity": 535,
                    "use_quota": False,
                }
            ],
        },
        format="json",
        **V2,
    )
    assert response.status_code == 200, response.json()
    quote = response.json()["data"]
    assert quote["shipping_discount_reason"] == "csa_companion_delivery"
    assert quote["shipping_fee_vnd"] == "0"
    assert quote["total_vnd"] == "96568"

    checkout = checkout_body(quote)
    checkout["lines"] = [
        {
            key: line[key]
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
        for line in checkout["lines"]
    ]
    response = client.post("/api/v1/public/store-checkouts", checkout, format="json", **V2)
    assert response.status_code == 201, response.json()
    order = StoreOrder.objects.get(pk=response.json()["data"]["id"])
    assert order.shipping_discount_reason == "csa_companion_delivery"
    assert order.shipping_fee_vnd == 0
    assert order.lines.get().sale_mode_snapshot == "weight"
    reservation = StoreStockReservation.objects.get(line__order=order)
    assert reservation.quantity == 535

    validate_lifecycle_preflight(apps, connection)
    output = StringIO()
    call_command("check_farm_fulfillment", stdout=output)
    assert loads(output.getvalue()) == {
        "checked_products": 2,
        "unassigned_holds": 0,
        "stranded_holds": 0,
        "blocked": 0,
    }
