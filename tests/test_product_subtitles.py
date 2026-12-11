from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from commerce.contract import sale_configuration_fingerprint
from commerce.models import Product
from commerce.serializers import ProductCreateSerializer
from commerce.services import update_product
from content.creation_receipts import creation_fingerprint
from content.models import AdminCreationReceipt
from tests.test_commerce_catalog_api import admin_api as admin_api
from tests.test_commerce_catalog_api import category_payload, product_payload
from tests.test_public_store_catalog_api import make_category, make_product


@pytest.fixture
def created_product(admin_api):
    category = admin_api.post(
        "/api/v1/admin/store-categories", category_payload(), format="json"
    ).json()["data"]
    payload = product_payload(category["id"])
    payload["translations"][0]["subtitle"] = "  Canh tác tự nhiên  "
    payload["translations"][1]["subtitle"] = "Naturally grown"
    response = admin_api.post("/api/v1/admin/store-products", payload, format="json")
    assert response.status_code == 201, response.json()
    return response.json()["data"], payload


@pytest.mark.django_db
def test_product_subtitles_round_trip_in_admin_list_and_detail(admin_api, created_product):
    item, _ = created_product
    for result in (
        item,
        admin_api.get(f"/api/v1/admin/store-products/{item['id']}").json()["data"],
        admin_api.get("/api/v1/admin/store-products").json()["data"][0],
    ):
        translations = {row["locale"]: row for row in result["translations"]}
        assert translations["vi"]["subtitle"] == "Canh tác tự nhiên"
        assert translations["en"]["subtitle"] == "Naturally grown"
        assert translations["vi"]["short_description"] == "Rau tươi"
    category = admin_api.get("/api/v1/admin/store-categories").json()["data"][0]
    assert "subtitle" not in category["translations"][0]


@pytest.mark.django_db
@pytest.mark.parametrize("value", ["", " \t\n ", "á" * 150, "😀" * 150])
def test_product_subtitle_accepts_blank_and_150_code_points(admin_api, created_product, value):
    item, payload = created_product
    translations = deepcopy(payload["translations"])
    translations[0]["subtitle"] = value
    response = admin_api.patch(
        f"/api/v1/admin/store-products/{item['id']}",
        {"version": item["version"], "translations": translations},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert (
        Product.objects.get(pk=item["id"]).translations.get(locale="vi").subtitle == value.strip()
    )


@pytest.mark.django_db
@pytest.mark.parametrize("value", [None, "á" * 151, "😀" * 151, {}, []])
def test_product_subtitle_rejects_invalid_values(admin_api, created_product, value):
    item, _ = created_product
    response = admin_api.patch(
        f"/api/v1/admin/store-products/{item['id']}",
        {"translations": [{"locale": "vi", "subtitle": value}]},
        format="json",
    )
    assert response.status_code == 400, response.json()
    assert (
        Product.objects.get(pk=item["id"]).translations.get(locale="vi").subtitle
        == "Canh tác tự nhiên"
    )


@pytest.mark.django_db
def test_omitted_subtitle_preserves_existing_value_and_stale_patch_is_rejected(
    admin_api, created_product
):
    item, payload = created_product
    translations = deepcopy(payload["translations"])
    for row in translations:
        row.pop("subtitle")
    endpoint = f"/api/v1/admin/store-products/{item['id']}"
    for body in ({"retail_price_vnd": 39000}, {"translations": translations}):
        response = admin_api.patch(endpoint, body, format="json")
        assert response.status_code == 200, response.json()
        product = Product.objects.get(pk=item["id"])
        assert product.translations.get(locale="vi").subtitle == "Canh tác tự nhiên"
        assert product.translations.get(locale="en").subtitle == "Naturally grown"
    response = admin_api.patch(
        endpoint,
        {"version": item["version"], "translations": payload["translations"]},
        format="json",
    )
    assert response.status_code == 409


@pytest.mark.django_db
def test_legacy_creation_receipt_and_subtitle_replay(admin_api, active_user):
    category = make_category("subtitles")
    payload = product_payload(str(category.pk))
    serializer = ProductCreateSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    validated = dict(serializer.validated_data)
    assert all("subtitle" not in row for row in validated["translations"])
    created = admin_api.post("/api/v1/admin/store-products", payload, format="json")
    assert created.status_code == 201, created.json()
    item = created.json()["data"]
    assert all(row["subtitle"] == "" for row in item["translations"])
    key = str(uuid4())
    AdminCreationReceipt.objects.create(
        actor=active_user,
        action=AdminCreationReceipt.Action.PRODUCT,
        key=key,
        request_fingerprint=creation_fingerprint(validated),
        resource_id=item["id"],
    )
    legacy_replay = admin_api.post(
        "/api/v1/admin/store-products", {**payload, "idempotency_key": key}, format="json"
    )
    assert legacy_replay.status_code == 200, legacy_replay.json()
    assert legacy_replay.json()["data"]["id"] == item["id"]
    new_payload = {
        **payload,
        "sku": "NEW-SUBTITLE",
        "slug": "new-subtitle",
        "idempotency_key": str(uuid4()),
    }
    new_payload["translations"][0]["subtitle"] = "Dòng phụ"
    first = admin_api.post("/api/v1/admin/store-products", new_payload, format="json")
    replay = admin_api.post("/api/v1/admin/store-products", new_payload, format="json")
    assert first.status_code == 201, first.json()
    assert replay.status_code == 200, replay.json()
    assert first.json()["data"]["id"] == replay.json()["data"]["id"]
    new_payload["translations"][0]["subtitle"] = "Khác"
    assert (
        admin_api.post("/api/v1/admin/store-products", new_payload, format="json").status_code
        == 409
    )


@pytest.mark.django_db
@pytest.mark.parametrize("contract", [1, 2])
@pytest.mark.parametrize("locale", ["vi", "en"])
def test_public_subtitle_follows_name_translation_and_does_not_fallback_independently(
    contract, locale
):
    category = make_category("subtitles")
    product = make_product("subtitles", category)
    product.translations.filter(locale="vi").update(subtitle="Dòng phụ")
    product.translations.filter(locale="en").update(subtitle="English subtitle")
    client = APIClient()
    headers = {"HTTP_X_NFV_COMMERCE_CONTRACT": str(contract)}
    for suffix in ("", f"/{product.slug}"):
        response = client.get(f"/api/v1/public/store-products{suffix}?locale={locale}", **headers)
        assert response.status_code == 200, response.json()
        row = response.json()["data"] if suffix else response.json()["data"][0]
        assert row["subtitle"] == ("Dòng phụ" if locale == "vi" else "English subtitle")
        assert row["content_locale"] == locale
    product.translations.filter(locale=locale).update(subtitle="")
    response = client.get(
        f"/api/v1/public/store-products/{product.slug}?locale={locale}", **headers
    )
    assert response.json()["data"]["subtitle"] == ""
    product.translations.filter(locale="en").delete()
    product.translations.filter(locale="vi").update(subtitle="Chỉ tiếng Việt")
    response = client.get(f"/api/v1/public/store-products/{product.slug}?locale=en", **headers)
    assert response.json()["data"]["subtitle"] == "Chỉ tiếng Việt"
    assert response.json()["data"]["content_locale"] == "vi"


@pytest.mark.django_db
def test_subtitle_update_revalidates_catalog_without_changing_sale_configuration(
    django_capture_on_commit_callbacks,
):
    category = make_category("subtitle-cache")
    product = make_product("subtitle-cache", category)
    fingerprint = sale_configuration_fingerprint(product)
    original_version = product.version
    with patch("commerce.services.request_frontend_revalidation") as revalidate:
        with django_capture_on_commit_callbacks(execute=True):
            updated = update_product(
                actor=None,
                product=product,
                payload={"translations": [{"locale": "vi", "subtitle": "Mới"}, {"locale": "en"}]},
                version=original_version,
            )
    assert set(revalidate.call_args.args[0]) == {
        "store-products",
        "store-categories",
        "store-product:subtitle-cache",
    }
    assert updated.version == original_version + 1
    assert sale_configuration_fingerprint(updated) == fingerprint
    assert updated.translations.get(locale="vi").name == "VI subtitle-cache"


@pytest.mark.django_db
def test_weight_product_v2_exposes_subtitle_in_list_and_detail(settings):
    settings.COMMERCE_WEIGHT_ENABLED = True
    product = make_product("weight-subtitle", make_category("weight-subtitle"))
    product.sale_mode = "weight"
    product.min_order_quantity = 100
    product.save(update_fields=["sale_mode", "min_order_quantity"])
    product.translations.filter(locale="vi").update(subtitle="Rau bán theo cân")
    client = APIClient()
    for suffix in ("", f"/{product.slug}"):
        response = client.get(
            f"/api/v1/public/store-products{suffix}?locale=vi",
            HTTP_X_NFV_COMMERCE_CONTRACT="2",
        )
        assert response.status_code == 200, response.json()
        row = response.json()["data"] if suffix else response.json()["data"][0]
        assert row["sale_mode"] == "weight"
        assert row["subtitle"] == "Rau bán theo cân"
        assert row["content_locale"] == "vi"
