from datetime import timedelta
from decimal import Decimal
from io import StringIO
from json import loads
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from commerce import services
from commerce.contract import CommerceContractError
from commerce.models import (
    CatalogTreeLock,
    Product,
    StoreOrder,
    StoreOrderLine,
    StoreStockReservation,
)
from commerce.store_orders import active_product_stock_totals
from farms import services as farm_services
from farms.models import Farm, FarmProduct, FarmProductStockBatch, LegacyFarmWeeklySupply
from farms.preflight import validate_lifecycle_preflight
from memberships import csa_rounds
from memberships.models import CSASelection, CSASelectionLine, CSAStockHold
from tests.farm_source_helpers import readd_source, remove_source
from tests.test_commerce_catalog_api import admin_api as admin_api
from tests.test_commerce_catalog_api import product_payload
from tests.test_csa_rounds import context as context
from tests.test_farm_bulk_supply import bulk_payload, bulk_url
from tests.test_farm_source_lifecycle import intent, values
from tests.test_farmer_supply_requests import farmer_client, link_url, supply_payload
from tests.test_public_store_catalog_api import (
    make_category,
    make_image,
    make_product,
    make_quota_group,
)
from tests.test_store_delivery import checkout_body, member_client
from tests.test_store_delivery import companion as companion
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_weight_farms import batch_intent, source_url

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
    product.refresh_from_db()
    unit_batch = FarmProductStockBatch.objects.get(farm_product__product=unit)
    offer = product.farm_offers.create(farm=unit_batch.farm_product.farm)
    batch = offer.stock_batches.create(
        start_date=unit_batch.start_date, end_date=unit_batch.end_date, quantity_units=2000
    )
    assert batch.sale_mode_snapshot == "weight"
    assert batch.unit_size_snapshot == product.unit_size
    assert batch.unit_label_vi_snapshot == product.unit_label_vi
    assert batch.unit_label_en_snapshot == product.unit_label_en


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


def test_weight_product_rejects_quota_and_keeps_minimum_immutable_without_conversion(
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


def conversion_payload(mode, *, version=1):
    data = {"version": version, "sale_mode": mode, "retail_price_vnd": "120000"}
    if mode == "weight":
        return {**data, "min_order_quantity": 200}
    return {**data, "unit_size": "500.000", "unit_label_vi": "g", "unit_label_en": "g"}


@pytest.fixture
def convertible_product(settings):
    settings.COMMERCE_WEIGHT_ENABLED = True
    CatalogTreeLock.objects.get_or_create(pk=1)
    return make_product("convertible", make_category("convertible"))


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
@pytest.mark.parametrize("status", ["draft", "active", "discontinued"])
def test_sale_mode_conversion_round_trips_preserve_product_and_farm(
    admin_api, convertible_product, initial_mode, status, django_capture_on_commit_callbacks
):
    product = convertible_product
    product.status = status
    product.is_active = status != "discontinued"
    product.is_published = status == "active"
    if initial_mode == "weight":
        product.sale_mode, product.min_order_quantity = "weight", 100
    product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    source_before = FarmProduct.objects.values().get(pk=source.pk)
    before = Product.objects.values().get(pk=product.pk)
    translations = list(product.translations.values())
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    old_caps = admin_api.get(url).json()["data"]["capabilities"] if initial_mode == "unit" else None
    assert "edit_sale_mode" not in (old_caps or {})
    for version in range(1, 5):
        mode = "weight" if product.sale_mode == "unit" else "unit"
        with django_capture_on_commit_callbacks() as callbacks:
            response = admin_api.patch(
                url, conversion_payload(mode, version=version), format="json", **V2
            )
        assert response.status_code == 200, response.json()
        assert len(callbacks) == 1
        product.refresh_from_db()
        data = response.json()["data"]
        assert product.sale_mode == data["sale_mode"] == mode
        assert product.version == data["version"] == version + 1
        assert product.retail_price_vnd == 120000
        assert product.min_order_quantity == (200 if mode == "weight" else None)
        assert product.unit_size == Decimal("1.000" if mode == "weight" else "500.000")
        assert product.unit_label_vi == product.unit_label_en == ("kg" if mode == "weight" else "g")
        assert data["min_order_quantity"] == (200 if mode == "weight" else 1)
        assert data["price_basis_quantity"] == (1000 if mode == "weight" else 1)
        assert data["capabilities"]["edit_sale_mode"] == {"allowed": True, "reasons": []}
        assert data["capabilities"]["delete"]["allowed"] is False
        assert product.csa_quota_group_id is None and product.csa_quota_cost == 0
        assert Product.objects.count() == 1 and not FarmProductStockBatch.objects.exists()
        assert list(product.translations.values()) == translations
        source_after = FarmProduct.objects.values().get(pk=source.pk)
        assert source_after["version"] == source_before["version"] + version
        assert {k: v for k, v in source_after.items() if k not in {"version", "updated_at"}} == {
            k: v for k, v in source_before.items() if k not in {"version", "updated_at"}
        }
        after = Product.objects.values().get(pk=product.pk)
        changed = {
            "sale_mode",
            "min_order_quantity",
            "unit_size",
            "unit_label_vi",
            "unit_label_en",
            "retail_price_vnd",
            "version",
            "updated_at",
        }
        assert {k: v for k, v in after.items() if k not in changed} == {
            k: v for k, v in before.items() if k not in changed
        }


@pytest.mark.parametrize(
    "mode,field",
    [
        ("weight", "version"),
        ("weight", "retail_price_vnd"),
        ("weight", "min_order_quantity"),
        ("unit", "version"),
        ("unit", "retail_price_vnd"),
        ("unit", "unit_size"),
        ("unit", "unit_label_vi"),
        ("unit", "unit_label_en"),
    ],
)
def test_sale_mode_conversion_requires_explicit_new_fields(
    admin_api, convertible_product, mode, field
):
    product = convertible_product
    if mode == "unit":
        product.sale_mode, product.min_order_quantity = "weight", 100
        product.save()
    before = Product.objects.values().get(pk=product.pk)
    body = conversion_payload(mode)
    del body[field]
    response = admin_api.patch(f"{ADMIN_PRODUCTS}/{product.pk}", body, format="json", **V2)
    assert response.status_code == 400, response.json()
    assert field in response.json()
    assert Product.objects.values().get(pk=product.pk) == before


@pytest.mark.parametrize("mode", ["unit", "weight"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("retail_price_vnd", 0),
        ("retail_price_vnd", -1),
        ("retail_price_vnd", 9223372036854775808),
        ("csa_quota_cost", 1),
        ("sale_mode", "bad"),
    ],
)
def test_sale_mode_conversion_invalid_shared_fields(
    admin_api, convertible_product, mode, field, value
):
    product = convertible_product
    if mode == "unit":
        product.sale_mode, product.min_order_quantity = "weight", 100
        product.save()
    before = Product.objects.values().get(pk=product.pk)
    response = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{product.pk}",
        {**conversion_payload(mode), field: value},
        format="json",
        **V2,
    )
    assert response.status_code == 400, response.json()
    assert field in response.json()
    assert Product.objects.values().get(pk=product.pk) == before


@pytest.mark.parametrize("minimum", [0, -1, 2147483648, 1.5, "200", True, None])
def test_sale_mode_conversion_invalid_weight_minimum(admin_api, convertible_product, minimum):
    response = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{convertible_product.pk}",
        {**conversion_payload("weight"), "min_order_quantity": minimum},
        format="json",
        **V2,
    )
    assert response.status_code == 400
    assert "min_order_quantity" in response.json()
    convertible_product.refresh_from_db()
    assert convertible_product.version == 1 and convertible_product.sale_mode == "unit"


@pytest.mark.parametrize(
    "field,value",
    [
        ("unit_size", "0"),
        ("unit_size", "1.0001"),
        ("unit_size", "10000000"),
        ("unit_label_vi", ""),
        ("unit_label_en", " "),
        ("min_order_quantity", 200),
    ],
)
def test_sale_mode_conversion_invalid_unit_configuration(
    admin_api, convertible_product, field, value
):
    product = convertible_product
    product.sale_mode, product.min_order_quantity = "weight", 100
    product.save()
    response = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{product.pk}",
        {**conversion_payload("unit"), field: value},
        format="json",
        **V2,
    )
    assert response.status_code == 400, response.json()
    assert field in response.json()
    product.refresh_from_db()
    assert product.sale_mode == "weight" and product.version == 1


@pytest.mark.parametrize(
    "blocker",
    [
        "active",
        "expired",
        "cancelled",
        "legacy_supply",
        "quota",
        "pending_review",
        "delivered",
        "cancelled_order",
    ],
)
def test_sale_mode_conversion_dependency_blocks_capability_and_patch(
    admin_api, convertible_product, blocker
):
    product = convertible_product
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    assert admin_api.get(url, **V2).json()["data"]["capabilities"]["edit_sale_mode"]["allowed"]
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    today = timezone.localdate()
    code = "stock_batch"
    if blocker in {"active", "expired", "cancelled"}:
        day = today - timedelta(days=3) if blocker == "expired" else today
        ref = source.stock_batches.create(
            start_date=day,
            end_date=day,
            quantity_units=1,
            cancelled_at=timezone.now() if blocker == "cancelled" else None,
        )
    elif blocker == "legacy_supply":
        ref = LegacyFarmWeeklySupply.objects.create(
            farm_product=source, week_start=today, quantity_units=0
        )
        code = "legacy_supply"
    elif blocker == "quota":
        ref = make_quota_group()
        product.csa_quota_group, product.csa_quota_cost = ref, 1
        product.save()
        code = "csa_quota"
    else:
        ref = StoreOrder.objects.create(
            reference_code="BLOCKER",
            create_idempotency_key=uuid4(),
            status="cancelled" if blocker == "cancelled_order" else blocker,
            subtotal_vnd=1,
            shipping_fee_vnd=0,
            total_vnd=1,
            source="customer",
            ordered_subtotal_vnd=1,
            ordered_total_vnd=1,
        )
        StoreOrderLine.objects.create(
            order=ref,
            product=product,
            position=0,
            unit_size_snapshot=1,
            unit_price_vnd_snapshot=1,
            quantity=1,
            cash_quantity=1,
            cash_subtotal_vnd=1,
            ordered_quantity=1,
            ordered_quota_quantity=0,
            ordered_cash_quantity=1,
            ordered_cash_subtotal_vnd=1,
        )
        code = "store_order"
    before = Product.objects.values().get(pk=product.pk)
    cap = admin_api.get(url, **V2).json()["data"]["capabilities"]["edit_sale_mode"]
    assert cap["allowed"] is False
    assert any(r["code"] == code and r["id"] == str(ref.pk) for r in cap["reasons"])
    source_before = FarmProduct.objects.values().get(pk=source.pk)
    response = admin_api.patch(
        url,
        {**conversion_payload("weight"), "csa_quota_group_id": None, "csa_quota_cost": 0},
        format="json",
        **V2,
    )
    assert response.status_code == 409, response.json()
    assert response.json()["errors"][0]["code"] == "product_sale_mode_locked"
    assert Product.objects.values().get(pk=product.pk) == before
    assert FarmProduct.objects.values().get(pk=source.pk) == source_before


@pytest.mark.parametrize("kind", ["selection", "active_hold", "historical_hold"])
def test_sale_mode_conversion_csa_history_without_other_blockers(
    admin_api, convertible_product, context, kind
):
    _, _, membership, round_, _ = context
    product = convertible_product
    selection = CSASelection.objects.create(
        round=round_,
        membership=membership,
        state="cancelled" if kind != "active_hold" else "selecting",
    )
    if kind == "selection":
        CSASelectionLine.objects.create(
            selection=selection, product=product, quantity=1, snapshot={}
        )
    else:
        CSAStockHold.objects.create(selection=selection, product=product, quantity=1)
    code = "csa_hold" if kind == "active_hold" else "csa_history"
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    cap = admin_api.get(url, **V2).json()["data"]["capabilities"]["edit_sale_mode"]
    assert cap == {
        "allowed": False,
        "reasons": [{"code": code, "id": str(round_.pk), "label": round_.name}],
    }
    before = Product.objects.values().get(pk=product.pk)
    assert (
        admin_api.patch(url, conversion_payload("weight"), format="json", **V2).json()["errors"][0][
            "code"
        ]
        == "product_sale_mode_locked"
    )
    assert Product.objects.values().get(pk=product.pk) == before


def test_sale_mode_conversion_pending_and_rejected_supply_history(admin_api, convertible_product):
    product = convertible_product
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    farmer = farmer_client(admin_api.post(link_url(source), {}, format="json"))
    body = supply_payload([source])
    submitted = farmer.post("/api/v1/farmer/supply-requests", body, format="json")
    assert submitted.status_code == 201, submitted.json()
    entry = submitted.json()["data"]
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    cap = admin_api.get(url, **V2).json()["data"]["capabilities"]["edit_sale_mode"]
    assert cap == {
        "allowed": False,
        "reasons": [{"code": "pending_supply_request", "id": entry["id"], "label": entry["code"]}],
    }
    before = Product.objects.values().get(pk=product.pk)
    rejected = admin_api.patch(url, conversion_payload("weight"), format="json", **V2)
    assert rejected.status_code == 409
    assert rejected.json()["errors"][0]["code"] == "product_sale_mode_locked"
    assert Product.objects.values().get(pk=product.pk) == before
    decision = admin_api.post(
        f"/api/v1/admin/farm-supply-requests/{entry['id']}/reject",
        {"idempotency_key": str(uuid4()), "reason": "Not supplied"},
        format="json",
    )
    assert decision.status_code == 200, decision.json()
    history_url = f"/api/v1/farmer/supply-requests/{entry['id']}"
    history = farmer.get(history_url).json()
    assert (
        admin_api.patch(url, conversion_payload("weight"), format="json", **V2).status_code == 200
    )
    assert farmer.get(history_url).json() == history
    replay = farmer.post("/api/v1/farmer/supply-requests", body, format="json")
    assert replay.status_code == 200 and replay.json()["data"]["id"] == entry["id"]
    stale = farmer.post(
        "/api/v1/farmer/supply-requests", {**body, "idempotency_key": str(uuid4())}, format="json"
    )
    assert stale.status_code == 409
    assert stale.json()["errors"][0]["code"] == "commerce_contract_upgrade_required"


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
def test_sale_mode_conversion_stale_farm_checkout_and_public_projection(
    admin_api, convertible_product, initial_mode, payment_settings
):
    product = convertible_product
    if initial_mode == "weight":
        product.sale_mode, product.min_order_quantity = "weight", 100
        product.save()
    old_price = product.retail_price_vnd
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    farmer = farmer_client(admin_api.post(link_url(source), {}, format="json"))
    supply = supply_payload([source])
    supply["items"][0]["sale_mode"] = initial_mode
    batch = batch_intent(source, 2000, initial_mode)
    checkout = guest_payload(
        product, quantity=200 if initial_mode == "weight" else 1, expected_available=0
    )
    checkout["lines"][0]["sale_mode"] = initial_mode
    target = "weight" if initial_mode == "unit" else "unit"
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    assert admin_api.patch(url, conversion_payload(target), format="json", **V2).status_code == 200
    stale_supply = farmer.post("/api/v1/farmer/supply-requests", supply, format="json", **V2)
    assert stale_supply.status_code == 409, stale_supply.json()
    assert stale_supply.json()["errors"][0]["code"] == "product_identity_changed"
    stale_batch = admin_api.post(f"{source_url(source)}/batches", batch, format="json", **V2)
    assert (
        stale_batch.status_code == 409
        and stale_batch.json()["errors"][0]["code"] == "product_identity_changed"
    )
    stale_checkout = APIClient().post(
        "/api/v1/public/store-checkouts", checkout, format="json", **V2
    )
    assert stale_checkout.status_code == 409, stale_checkout.json()
    assert stale_checkout.json()["errors"][0]["context"]["reason"] == "sale_mode_changed"
    assert not StoreOrder.objects.exists() and not source.stock_batches.exists()
    product.refresh_from_db()
    catalog = APIClient().get(f"{PUBLIC_PRODUCTS}/{product.slug}?locale=vi", **V2).json()["data"]
    assert catalog["sale_mode"] == target and catalog["available_quantity"] == 0
    assert catalog["min_order_quantity"] == (200 if target == "weight" else 1)
    assert catalog["price_basis_quantity"] == (1000 if target == "weight" else 1)
    assert catalog["unit_label"] == ("kg" if target == "weight" else "g")
    minimum_price = 24000 if target == "weight" else 120000
    for price, expected in [(minimum_price, 1), (minimum_price - 1, 0)]:
        filtered = APIClient().get(f"{PUBLIC_PRODUCTS}?locale=vi&price_max={price}", **V2)
        assert filtered.status_code == 200
        assert filtered.json()["meta"]["total"] == expected
    # A round trip restores neither price nor unit configuration. Existing checkout
    # expected pricing still protects a stale cart even though the mode matches again.
    assert (
        admin_api.patch(
            url, conversion_payload(initial_mode, version=2), format="json", **V2
        ).status_code
        == 200
    )
    assert old_price != 120000
    price_conflict = APIClient().post(
        "/api/v1/public/store-checkouts", checkout, format="json", **V2
    )
    assert price_conflict.status_code == 409
    assert price_conflict.json()["errors"][0]["context"]["reason"] == "price_changed"
    source.refresh_from_db()
    created = admin_api.post(
        f"{source_url(source)}/batches",
        batch_intent(source, 2000, initial_mode),
        format="json",
        **V2,
    )
    assert created.status_code == 201, created.json()
    product.refresh_from_db()
    catalog = APIClient().get(f"{PUBLIC_PRODUCTS}/{product.slug}?locale=vi", **V2).json()["data"]
    assert catalog["available_quantity"] == 2000
    assert source.stock_batches.get().quantity_units == 2000


def test_sale_mode_conversion_csa_payload_version_flag_and_atomic_validation(
    admin_api, convertible_product, settings, django_capture_on_commit_callbacks
):
    product = convertible_product
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    before = Product.objects.values().get(pk=product.pk)
    settings.COMMERCE_WEIGHT_ENABLED = False
    response = admin_api.patch(url, conversion_payload("weight"), format="json", **V2)
    assert (
        response.status_code == 409
        and response.json()["errors"][0]["code"] == "commerce_weight_disabled"
    )
    settings.COMMERCE_WEIGHT_ENABLED = True
    group = make_quota_group()
    for body, field in [
        (
            {**conversion_payload("weight"), "csa_quota_group_id": str(group.pk)},
            "csa_quota_group_id",
        ),
        ({**conversion_payload("weight"), "csa_quota_cost": 1}, "csa_quota_cost"),
        ({**conversion_payload("weight"), "primary_image_id": None}, "primary_image_id"),
    ]:
        with django_capture_on_commit_callbacks() as callbacks:
            response = admin_api.patch(url, body, format="json", **V2)
        assert response.status_code == 400 and field in response.json()
        assert Product.objects.values().get(pk=product.pk) == before
        assert not callbacks
    assert (
        admin_api.patch(url, conversion_payload("weight"), format="json", **V2).status_code == 200
    )
    response = admin_api.patch(url, conversion_payload("unit", version=1), format="json", **V2)
    assert (
        response.status_code == 409 and response.json()["errors"][0]["code"] == "version_conflict"
    )
    response = admin_api.patch(
        url,
        {
            **conversion_payload("unit", version=2),
            "csa_quota_group_id": str(group.pk),
            "csa_quota_cost": 1,
        },
        format="json",
        **V2,
    )
    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    product.refresh_from_db()
    assert product.sale_mode == data["sale_mode"] == "unit"
    assert product.version == data["version"] == 3
    assert product.csa_quota_group_id == group.pk
    assert data["csa_quota_group_id"] == str(group.pk)
    assert product.csa_quota_cost == data["csa_quota_cost"] == 1
    assert not data["capabilities"]["edit_sale_mode"]["allowed"]
    assert [r["code"] for r in data["capabilities"]["edit_sale_mode"]["reasons"]] == ["csa_quota"]


@pytest.mark.parametrize(
    "group_state,cost,field",
    [
        ("active", None, "csa_quota_cost"),
        (None, 1, "csa_quota_cost"),
        ("active", "0.10", "csa_quota_cost"),
        ("inactive", 1, "csa_quota_group_id"),
    ],
)
def test_weight_to_unit_conversion_rejects_invalid_csa_atomically(
    admin_api, convertible_product, django_capture_on_commit_callbacks, group_state, cost, field
):
    product = convertible_product
    product.sale_mode, product.min_order_quantity = "weight", 200
    product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    before = Product.objects.values().get(pk=product.pk)
    body = conversion_payload("unit")
    if group_state:
        group = make_quota_group()
        if group_state == "inactive":
            group.is_active = False
            group.save(update_fields=["is_active"])
        body["csa_quota_group_id"] = str(group.pk)
    if cost is not None:
        body["csa_quota_cost"] = cost
    with django_capture_on_commit_callbacks() as callbacks:
        response = admin_api.patch(f"{ADMIN_PRODUCTS}/{product.pk}", body, format="json", **V2)

    assert response.status_code == 400 and field in response.json(), response.json()
    assert Product.objects.values().get(pk=product.pk) == before
    assert FarmProduct.objects.get(pk=source.pk).version == source.version
    assert not callbacks


def test_sale_mode_conversion_service_copies_input_and_rechecks_contract(convertible_product):
    product = convertible_product
    body = conversion_payload("weight")
    body["retail_price_vnd"] = 120000
    version = body.pop("version")
    original = body.copy()
    services.update_product(actor=None, product=product, payload=body, version=version)
    assert body == original
    with pytest.raises(CommerceContractError):
        services.update_product(
            actor=None, product=product, payload={"retail_price_vnd": 777}, contract_version=1
        )
    product.refresh_from_db()
    assert product.retail_price_vnd == 120000 and product.version == 2


def test_sale_mode_capability_reuses_dependency_queries_and_stays_out_of_lists(
    admin_api, convertible_product
):
    with CaptureQueriesContext(connection) as queries:
        caps = services.product_capabilities(convertible_product, include_sale_mode=True)
    sql = [q["sql"].lower() for q in queries]
    for table in [
        "farms_farmproductstockbatch",
        "farms_legacyfarmweeklysupply",
        "commerce_storeorderline",
        "farms_farmsupplyrequestitem",
        "memberships_csaselectionline",
    ]:
        assert sum(f'from "{table}"' in s or f"from `{table}`" in s for s in sql) == 1
    assert caps["edit_sale_mode"] == {"allowed": True, "reasons": []}
    legacy = services.product_capabilities(convertible_product)
    assert {k: v for k, v in caps.items() if k != "edit_sale_mode"} == legacy
    for url in [ADMIN_PRODUCTS, f"{PUBLIC_PRODUCTS}?locale=vi"]:
        with CaptureQueriesContext(connection) as queries:
            response = admin_api.get(url, **V2)
        assert response.status_code == 200
        assert "capabilities" not in response.json()["data"][0]
        assert not any("farms_farmsupplyrequestitem" in q["sql"].lower() for q in queries)


def test_sale_mode_normal_updates_and_weight_normalization(
    admin_api, convertible_product, settings
):
    product = convertible_product
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    response = admin_api.patch(
        url,
        {
            **conversion_payload("weight"),
            "unit_size": "5.000",
            "unit_label_vi": "ignored",
            "unit_label_en": "ignored",
        },
        format="json",
        **V2,
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["unit_size"] == "1.000"
    assert response.json()["data"]["unit_label_en"] == "kg"
    for body in [
        {"sale_mode": "weight"},
        {"retail_price_vnd": 100000},
        {
            "translations": [
                {"locale": "en", "name": "Changed name"},
                {"locale": "vi", "name": "Tên mới"},
            ]
        },
    ]:
        response = admin_api.patch(url, body, format="json", **V2)
        assert response.status_code == 200, response.json()
    product.refresh_from_db()
    version = product.version
    response = admin_api.patch(
        url, {"sale_mode": "weight", "min_order_quantity": 500}, format="json", **V2
    )
    assert response.status_code == 400 and "min_order_quantity" in response.json()
    product.refresh_from_db()
    assert product.version == version and product.min_order_quantity == 200
    settings.COMMERCE_WEIGHT_ENABLED = False
    response = admin_api.patch(
        url, conversion_payload("unit", version=version), format="json", **V2
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["sale_mode"] == "unit"
    names = {item["locale"]: item["name"] for item in response.json()["data"]["translations"]}
    assert names["en"] == "Changed name"


def test_sale_mode_normal_update_preserves_identity_guard_precedence(
    admin_api, convertible_product
):
    product = convertible_product
    product.sale_mode, product.min_order_quantity = "weight", 100
    product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    today = timezone.localdate()
    source.stock_batches.create(start_date=today, end_date=today, quantity_units=100)
    response = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{product.pk}",
        {"unit_label_en": "pack", "min_order_quantity": 500},
        format="json",
        **V2,
    )
    assert response.status_code == 409, response.json()
    assert response.json()["errors"][0]["code"] == "product_unit_in_use"


def test_sale_mode_normal_update_keeps_csa_hold_error_precedence(admin_api, context):
    user, product, _, round_, _ = context
    csa_rounds.save_selection(
        round_id=round_.pk, user=user, lines=[{"product_id": product.pk, "quantity": 1}]
    )
    response = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{product.pk}",
        {"unit_label_en": "pack", "csa_quota_cost": 2},
        format="json",
        **V2,
    )
    assert response.status_code == 409, response.json()
    assert response.json()["errors"][0]["code"] == "product_csa_hold_in_use"


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
@pytest.mark.parametrize("batch_kind", ["single", "bulk"])
def test_sale_mode_round_trip_rejects_stale_batch_revision(
    admin_api, convertible_product, initial_mode, batch_kind
):
    product = convertible_product
    if initial_mode == "weight":
        product.sale_mode, product.min_order_quantity = "weight", 100
        product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    if batch_kind == "single":
        body = batch_intent(source, 10, initial_mode)
        url = f"{source_url(source)}/batches"
    else:
        body = bulk_payload([source])
        body["items"][0]["sale_mode"] = initial_mode
        url = bulk_url(source.farm_id)
    product_url = f"{ADMIN_PRODUCTS}/{product.pk}"
    target = "weight" if initial_mode == "unit" else "unit"
    for mode, version in [(target, 1), (initial_mode, 2)]:
        response = admin_api.patch(
            product_url, conversion_payload(mode, version=version), format="json", **V2
        )
        assert response.status_code == 200, response.json()
    response = admin_api.post(url, body, format="json", **V2)
    assert response.status_code == 409, response.json()
    assert response.json()["errors"][0]["code"] == "farm_product_version_conflict"
    source.refresh_from_db()
    assert source.version == 3 and not source.stock_batches.exists()
    if batch_kind == "single":
        body["expected_version"] = 3
    else:
        body["items"][0]["expected_version"] = 3
    created = admin_api.post(url, body, format="json", **V2)
    assert created.status_code == 201, created.json()
    assert source.stock_batches.get().quantity_units == 10


def test_sale_mode_revision_changes_only_on_successful_conversion(
    admin_api, convertible_product, django_capture_on_commit_callbacks
):
    product = convertible_product
    active = product.farm_offers.create(
        farm=Farm.objects.create(name_vi="Farm A", name_en="Farm A"), version=3, supply_generation=2
    )
    removed = product.farm_offers.create(
        farm=Farm.objects.create(name_vi="Farm B", name_en="Farm B"),
        version=7,
        supply_generation=9,
        is_active=False,
        removed_at=timezone.now(),
    )
    other = make_product("other-product", product.category)
    unrelated = FarmProduct.objects.create(product=other, farm=active.farm, version=5)
    before = {row["id"]: row for row in FarmProduct.objects.values()}
    product_url = f"{ADMIN_PRODUCTS}/{product.pk}"
    normal = admin_api.patch(
        product_url, {"sale_mode": "unit", "retail_price_vnd": 99000}, format="json", **V2
    )
    assert normal.status_code == 200, normal.json()
    assert {row["id"]: row for row in FarmProduct.objects.values()} == before
    with django_capture_on_commit_callbacks() as callbacks:
        rejected = admin_api.patch(
            product_url,
            {**conversion_payload("weight", version=2), "primary_image_id": None},
            format="json",
            **V2,
        )
    assert rejected.status_code == 400 and "primary_image_id" in rejected.json()
    assert not callbacks
    assert {row["id"]: row for row in FarmProduct.objects.values()} == before
    converted = admin_api.patch(
        product_url, conversion_payload("weight", version=2), format="json", **V2
    )
    assert converted.status_code == 200, converted.json()
    for source, version in [(active, 4), (removed, 8), (unrelated, 5)]:
        after = FarmProduct.objects.values().get(pk=source.pk)
        assert after["version"] == version
        assert {k: v for k, v in after.items() if k not in {"version", "updated_at"}} == {
            k: v for k, v in before[source.pk].items() if k not in {"version", "updated_at"}
        }
    snapshot = {row["id"]: row for row in FarmProduct.objects.values()}
    stale = admin_api.patch(product_url, conversion_payload("unit", version=2), format="json", **V2)
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "version_conflict"
    assert {row["id"]: row for row in FarmProduct.objects.values()} == snapshot
    assert not FarmProductStockBatch.objects.exists()


def test_sale_mode_revision_rolls_back_with_late_product_failure(
    convertible_product, monkeypatch, django_capture_on_commit_callbacks
):
    product = convertible_product
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    before_product = Product.objects.values().get(pk=product.pk)
    before_source = FarmProduct.objects.values().get(pk=source.pk)

    def fail_translations(*args, **kwargs):
        raise ValidationError({"translations": "Translation write failed."})

    monkeypatch.setattr(services, "_save_translations", fail_translations)
    with django_capture_on_commit_callbacks() as callbacks:
        with pytest.raises(ValidationError):
            services.update_product(
                actor=None,
                product=product,
                version=1,
                payload={
                    "sale_mode": "weight",
                    "retail_price_vnd": 120000,
                    "min_order_quantity": 200,
                },
            )
    assert Product.objects.values().get(pk=product.pk) == before_product
    assert FarmProduct.objects.values().get(pk=source.pk) == before_source
    assert not callbacks


@pytest.mark.parametrize("initial_mode", ["unit", "weight"])
@pytest.mark.parametrize("readded", [False, True])
def test_sale_mode_historical_batch_allows_conversion_without_restoring_stock(
    admin_api, convertible_product, active_user, initial_mode, readded
):
    product = convertible_product
    if initial_mode == "weight":
        product.sale_mode, product.min_order_quantity = "weight", 100
    else:
        product.unit_size = Decimal("0.500")
        product.unit_label_vi, product.unit_label_en = "gói", "pack"
    product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    batch = source.stock_batches.create(**values(1000))
    before_batch = FarmProductStockBatch.objects.values().get(pk=batch.pk)
    source = remove_source(**intent(source, active_user), contract_version=2)
    if readded:
        readd_source(**intent(source, active_user), idempotency_key=uuid4(), contract_version=2)
        source.refresh_from_db()
        # Re-adding dates the earlier supply's removal on its batch.
        before_batch = FarmProductStockBatch.objects.values().get(pk=batch.pk)
        assert before_batch["retired_at"] is not None
    before_source = FarmProduct.objects.values().get(pk=source.pk)
    legacy = services.product_capabilities(product)
    caps = services.product_capabilities(product, include_sale_mode=True)
    assert caps["edit_sale_mode"] == {"allowed": True, "reasons": []}
    for key in ["edit_identity", "delete"]:
        assert caps[key] == legacy[key] and caps[key]["allowed"] is False
        assert any(r["code"] == "stock_batch" for r in caps[key]["reasons"])
    target = "weight" if initial_mode == "unit" else "unit"
    payload = conversion_payload(target)
    payload["retail_price_vnd"] = 120000
    if target == "unit":
        payload["unit_size"] = Decimal("500.000")
    version = payload.pop("version")
    with CaptureQueriesContext(connection) as queries:
        services.update_product(
            actor=active_user, product=product, payload=payload, version=version
        )
    batch_queries = [
        q["sql"].lower()
        for q in queries
        if any(
            f"from {quote}farms_farmproductstockbatch{quote}" in q["sql"].lower()
            for quote in ['"', "`"]
        )
    ]
    assert len(batch_queries) == 1
    product.refresh_from_db()
    source.refresh_from_db()
    after_source = FarmProduct.objects.values().get(pk=source.pk)
    assert source.version == before_source["version"] + 1
    assert {k: v for k, v in after_source.items() if k not in {"version", "updated_at"}} == {
        k: v for k, v in before_source.items() if k not in {"version", "updated_at"}
    }
    assert FarmProductStockBatch.objects.values().get(pk=batch.pk) == before_batch
    assert active_product_stock_totals([product.pk]).get(product.pk, 0) == 0
    public = APIClient().get(f"{PUBLIC_PRODUCTS}/{product.slug}?locale=vi", **V2)
    assert public.status_code == 200 and public.json()["data"]["available_quantity"] == 0
    history = admin_api.get(f"{source_url(source)}/batches?scope=history", **V2)
    assert history.status_code == 200, history.json()
    historic = history.json()["data"][0]
    assert historic["quantity_units"] == 1000 and historic["available_quantity"] == 0
    assert historic["is_historical"] is True
    assert tuple(
        historic[key] for key in ("sale_mode", "unit_size", "unit_label_vi", "unit_label_en")
    ) == (
        ("unit", "0.500", "gói", "pack")
        if initial_mode == "unit"
        else ("weight", "1.000", "kg", "kg")
    )
    if source.removed_at is not None:
        readd_source(**intent(source, active_user), idempotency_key=uuid4(), contract_version=2)
        source.refresh_from_db()
    assert active_product_stock_totals([product.pk]).get(product.pk, 0) == 0
    new_batch = farm_services.create_stock_batch(
        **intent(source, active_user), data={**values(3), "sale_mode": target}, contract_version=2
    )
    assert active_product_stock_totals([product.pk]) == {product.pk: 3}
    # Re-adding only dates the earlier supply's removal on its batch.
    kept = FarmProductStockBatch.objects.values().get(pk=batch.pk)
    assert kept.pop("retired_at") is not None
    assert kept == {k: v for k, v in before_batch.items() if k != "retired_at"}
    batch_url = f"{source_url(source)}/batches"
    mixed = admin_api.get(batch_url, **V2).json()["data"]
    by_id = {row["id"]: row for row in mixed}
    assert by_id[str(batch.pk)]["sale_mode"] == initial_mode
    new = by_id[str(new_batch.pk)]
    assert (new["sale_mode"], new["unit_size"], new["unit_label_vi"], new["unit_label_en"]) == (
        ("weight", "1.000", "kg", "kg") if target == "weight" else ("unit", "500.000", "g", "g")
    )
    assert new["supply_generation"] == source.supply_generation
    assert new["available_quantity"] == 3 and new["is_historical"] is False
    if target == "unit":
        legacy = admin_api.get(f"{batch_url}?page=2")
        assert legacy.status_code == 409
        assert legacy.json()["errors"][0]["code"] == "commerce_contract_upgrade_required"
        current = admin_api.get(f"{batch_url}?scope=current")
        assert current.status_code == 200
        assert set(current.json()["data"][0]) == set(new) - {
            "sale_mode",
            "unit_size",
            "unit_label_vi",
            "unit_label_en",
        }


@pytest.mark.parametrize(
    "unit_patch",
    [
        {"unit_size": "0.750"},
        {"unit_label_vi": "goi"},
        {"unit_label_en": "pack"},
        {},
    ],
    ids=["size", "vi-label", "en-label", "compatible"],
)
def test_unit_round_trip_checks_legacy_batch_configuration(
    admin_api, convertible_product, active_user, unit_patch
):
    product = convertible_product
    original = {"unit_size": "0.500", "unit_label_vi": "gói", "unit_label_en": "Pack"}
    for field, value in original.items():
        setattr(product, field, value)
    product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="Farm", name_en="Farm"))
    historic = source.stock_batches.create(**values(10, days=-7))
    source = remove_source(**intent(source, active_user), contract_version=2)

    product_url = f"{ADMIN_PRODUCTS}/{product.pk}"
    weight = admin_api.patch(product_url, conversion_payload("weight"), format="json", **V2)
    assert weight.status_code == 200, weight.data
    current_unit = {**original, **unit_patch}
    unit = admin_api.patch(
        product_url, {**conversion_payload("unit", version=2), **current_unit}, format="json", **V2
    )
    assert unit.status_code == 200, unit.data
    source.refresh_from_db()
    readd_source(**intent(source, active_user), idempotency_key=uuid4(), contract_version=2)
    source.refresh_from_db()
    current = farm_services.create_stock_batch(
        **intent(source, active_user), data={**values(3), "sale_mode": "unit"}, contract_version=2
    )

    batch_url = f"{source_url(source)}/batches"
    response = admin_api.get(batch_url, **V2)
    assert response.status_code == 200, response.data
    rows = {row["id"]: row for row in response.data["data"]}
    for batch, config in [(historic, original), (current, current_unit)]:
        row = rows[str(batch.pk)]
        assert row["sale_mode"] == "unit"
        assert {key: row[key] for key in config} == config

    for query in ["", "?scope=history", "?page=2"]:
        legacy = admin_api.get(f"{batch_url}{query}")
        if unit_patch:
            assert legacy.status_code == 409, legacy.data
            assert legacy.data["errors"][0]["code"] == "commerce_contract_upgrade_required"
        else:
            assert legacy.status_code == 200, legacy.data
    legacy = admin_api.get(f"{batch_url}?scope=current")
    assert legacy.status_code == 200, legacy.data
    assert [row["id"] for row in legacy.data["data"]] == [str(current.pk)]


@pytest.mark.parametrize("current_state", ["active", "expired", "cancelled", "farm_inactive"])
def test_sale_mode_current_generation_blocks_even_with_an_earlier_historical_batch(
    admin_api, convertible_product, current_state
):
    product = convertible_product
    removed = product.farm_offers.create(
        farm=Farm.objects.create(name_vi="Old", name_en="Old"),
        is_active=False,
        removed_at=timezone.now(),
    )
    historic = removed.stock_batches.create(pk="00000000-0000-4000-8000-000000000001", **values(10))
    current = product.farm_offers.create(
        farm=Farm.objects.create(
            name_vi="Current", name_en="Current", is_active=current_state != "farm_inactive"
        ),
        supply_generation=2,
    )
    day = (
        timezone.localdate() - timedelta(days=3)
        if current_state == "expired"
        else timezone.localdate()
    )
    blocker = current.stock_batches.create(
        pk="00000000-0000-4000-8000-000000000002",
        supply_generation=2,
        start_date=day,
        end_date=day,
        quantity_units=10,
        cancelled_at=timezone.now() if current_state == "cancelled" else None,
    )
    caps = services.product_capabilities(product, include_sale_mode=True)
    assert caps["edit_sale_mode"]["allowed"] is False
    assert caps["edit_sale_mode"]["reasons"][0]["id"] == str(blocker.pk)
    assert caps["edit_identity"]["reasons"][0]["id"] == str(historic.pk)
    before = Product.objects.values().get(pk=product.pk)
    response = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{product.pk}", conversion_payload("weight"), format="json", **V2
    )
    assert (
        response.status_code == 409
        and response.json()["errors"][0]["code"] == "product_sale_mode_locked"
    )
    assert Product.objects.values().get(pk=product.pk) == before


def test_sale_mode_historical_batch_does_not_unlock_sku(admin_api, convertible_product):
    product = convertible_product
    source = product.farm_offers.create(
        farm=Farm.objects.create(name_vi="Farm", name_en="Farm"),
        is_active=False,
        removed_at=timezone.now(),
    )
    source.stock_batches.create(**values(10))
    url = f"{ADMIN_PRODUCTS}/{product.pk}"
    normal = admin_api.patch(url, {"sku": "NEW-SKU"}, format="json", **V2)
    assert normal.status_code == 409 and normal.json()["errors"][0]["code"] == "product_unit_in_use"
    deleted = admin_api.delete(url, format="json", **V2)
    assert deleted.status_code == 409 and deleted.json()["errors"][0]["code"] == "product_in_use"
    response = admin_api.patch(
        url, {**conversion_payload("weight"), "sku": "NEW-SKU"}, format="json", **V2
    )
    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "product_unit_in_use"
    product.refresh_from_db()
    assert product.sale_mode == "unit" and product.version == 1
    echoed = admin_api.patch(
        url, {**conversion_payload("weight"), "sku": product.sku.lower()}, format="json", **V2
    )
    assert echoed.status_code == 200, echoed.json()


@pytest.mark.parametrize("contract_version", [1, 2])
def test_sale_mode_delete_service_rechecks_locked_contract(
    admin_api, convertible_product, contract_version, django_capture_on_commit_callbacks
):
    stale = convertible_product
    image_id = stale.primary_image_id
    converted = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{stale.pk}", conversion_payload("weight"), format="json", **V2
    )
    assert converted.status_code == 200, converted.json()
    with django_capture_on_commit_callbacks() as callbacks:
        if contract_version == 1:
            with pytest.raises(CommerceContractError):
                services.delete_product(actor=None, product=stale, contract_version=1)
        else:
            services.delete_product(actor=None, product=stale, contract_version=2)
    assert Product.objects.filter(pk=stale.pk).exists() == (contract_version == 1)
    from content.models import MediaAsset

    assert MediaAsset.objects.filter(pk=image_id).exists() == (contract_version == 1)
    # Successful deletion schedules media-file cleanup and Store revalidation.
    assert len(callbacks) == (0 if contract_version == 1 else 2)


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
    # Both in stock, so only price decides the order.
    add_weight_stock(weight, store_product)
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
    # the catalog service, which rejects conversion once this product has stock.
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
