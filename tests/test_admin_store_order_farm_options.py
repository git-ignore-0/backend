from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from farms.models import Farm, FarmProduct, FarmProductStockBatch
from tests.test_store_orders import store_product as store_product
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

OPTIONS = "/api/v1/admin/store-orders/farm-options"


def options(client, product, *, quantity=2, locale="en", code=200):
    response = client.post(
        OPTIONS,
        {"locale": locale, "lines": [{"product_id": str(product.pk), "quantity": quantity}]},
        format="json",
    )
    assert response.status_code == code, response.data
    return response.data


def second_farm(product, *, quantity, start, end):
    farm = Farm.objects.create(
        name_vi="Nông trại B",
        name_en="Farm B",
        location_vi="Lâm Đồng",
        location_en="Lam Dong",
        is_active=True,
    )
    offer = FarmProduct.objects.create(farm=farm, product=product)
    FarmProductStockBatch.objects.create(
        farm_product=offer,
        start_date=start,
        end_date=end,
        quantity_units=quantity,
        sale_mode_snapshot=product.sale_mode,
        unit_size_snapshot=product.unit_size,
        unit_label_vi_snapshot=product.unit_label_vi,
        unit_label_en_snapshot=product.unit_label_en,
    )
    return farm


def test_lists_farms_from_products_and_quantities_alone(admin, store_product):
    farm = store_product.farm_offers.get().farm
    data = options(admin, store_product)["data"]
    assert data == {
        "lines": [
            {
                "product_id": str(store_product.pk),
                "farms": [
                    {"farm_id": str(farm.pk), "farm_name": "Farm A", "available_quantity": 10}
                ],
                "suggested_farm_id": str(farm.pk),
            }
        ]
    }
    assert options(admin, store_product, locale="vi")["data"]["lines"][0]["farms"][0][
        "farm_name"
    ] == ("Nông trại A")


def test_counts_only_batches_selling_today(admin, store_product):
    today = timezone.localdate()
    second_farm(
        store_product,
        quantity=50,
        start=today + timedelta(days=7),
        end=today + timedelta(days=13),
    )
    farms = options(admin, store_product)["data"]["lines"][0]["farms"]
    assert [row["farm_name"] for row in farms] == ["Farm A"]

    current = second_farm(store_product, quantity=50, start=today, end=today)
    line = options(admin, store_product, quantity=20)["data"]["lines"][0]
    assert {row["farm_name"] for row in line["farms"]} == {"Farm A", "Farm B"}
    # Only a Farm with enough stock is suggested.
    assert line["suggested_farm_id"] == str(current.pk)


def test_suggests_no_farm_when_none_has_enough(admin, store_product):
    line = options(admin, store_product, quantity=11)["data"]["lines"][0]
    assert [row["available_quantity"] for row in line["farms"]] == [10]
    assert line["suggested_farm_id"] is None


def test_rejects_products_that_cannot_be_sold(admin, store_product):
    store_product.status = "discontinued"
    store_product.is_published = False
    store_product.is_active = False
    store_product.save(update_fields=["status", "is_published", "is_active"])
    data = options(admin, store_product, code=400)
    assert data["errors"][0]["code"] == "store_product_changed"


@pytest.mark.parametrize(
    "body",
    [
        {"lines": []},
        {"lines": [{"product_id": "not-a-uuid", "quantity": 1}]},
        {"lines": [{"product_id": str(uuid4()), "quantity": 0}]},
        {"lines": [{"product_id": str(uuid4()), "quantity": 1}], "buyer_user_id": str(uuid4())},
    ],
)
def test_strict_body(admin, body):
    assert admin.post(OPTIONS, body, format="json").status_code == 400


def test_requires_website_admin(store_product, active_user):
    body = {"lines": [{"product_id": str(store_product.pk), "quantity": 1}]}
    assert APIClient().post(OPTIONS, body, format="json").status_code in {401, 403}
    client = APIClient()
    client.force_authenticate(active_user)
    assert client.post(OPTIONS, body, format="json").status_code == 403
