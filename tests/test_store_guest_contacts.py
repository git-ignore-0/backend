from types import SimpleNamespace

import pytest
from rest_framework.test import APIClient

from commerce.models import StoreOrder
from tests.test_admin_store_order_creation import ORDERS, confirm, order_body
from tests.test_admin_store_order_creation import buyer as buyer
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

CONTACTS = "/api/v1/admin/store-guest-contacts"


def values(area, **changes):
    return {
        "recipient_name": "Chị Lan",
        "phone_number": "0912345678",
        "province_code": area.province_code,
        "ward_code": area.ward_code,
        "address": "5 Lê Lợi",
        **changes,
    }


def create(admin, area, **changes):
    response = admin.post(CONTACTS, values(area, **changes), format="json")
    assert response.status_code == 201, response.content
    return response.data["data"]


def listing(admin, **query):
    response = admin.get(CONTACTS, query)
    assert response.status_code == 200, response.content
    return response.data


def code(response):
    return response.data["errors"][0]["code"]


def test_create_normalizes_phone_and_rejects_duplicate(admin, supported_area):
    contact = create(admin, supported_area)
    assert contact["phone_number"] == "+84912345678"
    again = admin.post(CONTACTS, values(supported_area, phone_number="+84912345678"), format="json")
    assert again.status_code == 409
    assert code(again) == "store_guest_contact_exists"


def test_list_searches_name_and_phone_with_pages(admin, supported_area):
    create(admin, supported_area)
    create(admin, supported_area, recipient_name="Anh Minh", phone_number="0987654321")
    assert [row["recipient_name"] for row in listing(admin, search="lan")["data"]] == ["Chị Lan"]
    assert [row["recipient_name"] for row in listing(admin, search="0987")["data"]] == ["Anh Minh"]
    page = listing(admin, page_size=1)
    assert page["meta"] == {"page": 1, "page_size": 1, "total": 2}


def test_update_and_delete(admin, supported_area):
    contact = create(admin, supported_area)
    other = create(admin, supported_area, phone_number="0987654321")
    url = f"{CONTACTS}/{contact['id']}"
    taken = admin.patch(
        url, values(supported_area, phone_number=other["phone_number"]), format="json"
    )
    assert taken.status_code == 409
    moved = admin.patch(url, values(supported_area, phone_number="0900000001"), format="json")
    assert moved.status_code == 200, moved.content
    assert moved.data["data"]["id"] == contact["id"]
    assert moved.data["data"]["phone_number"] == "+84900000001"
    assert admin.delete(url).status_code == 204
    missing = admin.delete(url)
    assert missing.status_code == 404
    assert code(missing) == "store_guest_contact_not_found"


def test_requires_website_admin(admin, buyer, supported_area):
    contact = create(admin, supported_area)
    member = APIClient()
    member.force_authenticate(buyer, token=SimpleNamespace(scope="content:manage"))
    for client in (APIClient(), member):
        url = f"{CONTACTS}/{contact['id']}"
        for response in (
            client.get(CONTACTS),
            client.post(CONTACTS, values(supported_area), format="json"),
            client.patch(url, values(supported_area), format="json"),
            client.delete(url),
        ):
            assert response.status_code in (401, 403)


def test_rejects_unsupported_area(admin, supported_area):
    supported_area.is_active = False
    supported_area.save(update_fields=["is_active"])
    response = admin.post(CONTACTS, values(supported_area), format="json")
    assert response.status_code == 400
    assert code(response) == "store_shipping_area_unsupported"


def place(admin, body, *, save=True):
    """Quote without the flag, then create with it, as the CMS does."""
    payload = confirm(admin, body)
    if save:
        payload["save_guest_contact"] = True
    return payload, admin.post(ORDERS, payload, format="json")


def test_order_saves_guest_when_ticked(admin, store_product, payment_settings):
    body = order_body(store_product)
    _, response = place(admin, body)
    assert response.status_code == 201, response.content
    [contact] = listing(admin)["data"]
    assert contact["recipient_name"] == body["guest"]["recipient_name"].strip()


def test_order_overwrites_same_phone(admin, store_product, supported_area, payment_settings):
    body = order_body(store_product)
    old = create(admin, supported_area, phone_number=body["guest"]["phone_number"])
    body["guest"]["address"] = "99 Trần Phú"
    _, response = place(admin, body)
    assert response.status_code == 201, response.content
    [contact] = listing(admin)["data"]
    assert (contact["id"], contact["address"]) == (old["id"], "99 Trần Phú")


def test_order_without_flag_leaves_list_unchanged(admin, store_product, payment_settings):
    _, response = place(admin, order_body(store_product), save=False)
    assert response.status_code == 201, response.content
    assert listing(admin)["data"] == []


def test_failed_or_replayed_order_does_not_write(admin, store_product, payment_settings):
    body = order_body(store_product)
    payload = {**confirm(admin, body), "save_guest_contact": True}
    short = {**payload, "lines": [{**payload["lines"][0], "quantity": 999}]}
    assert admin.post(ORDERS, short, format="json").status_code >= 400
    assert listing(admin)["data"] == []

    assert admin.post(ORDERS, payload, format="json").status_code == 201
    [contact] = listing(admin)["data"]
    assert admin.delete(f"{CONTACTS}/{contact['id']}").status_code == 204
    replay = admin.post(ORDERS, payload, format="json")
    assert replay.status_code == 200, replay.content
    assert listing(admin)["data"] == []
    assert StoreOrder.objects.count() == 1


def test_flag_rejected_for_account_buyer(admin, buyer, store_product, payment_settings):
    payload = confirm(admin, order_body(store_product, buyer=buyer))
    response = admin.post(ORDERS, {**payload, "save_guest_contact": True}, format="json")
    assert response.status_code == 400
    assert StoreOrder.objects.count() == 0
