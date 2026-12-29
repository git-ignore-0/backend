from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from rest_framework.test import APIClient

from commerce.guest_contacts import create_account_from_contact
from commerce.models import GuestContact, ShippingArea, StoreOrder
from commerce.store_orders import StoreOrderError
from content.creation_receipts import creation_fingerprint
from content.models import AdminCreationReceipt
from identity.models import AuditLog, User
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
            client.post(f"{url}/account", account_body(supported_area), format="json"),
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


def account_values(area, **changes):
    return {**values(area), "phone_number": "+84912345678", **changes}


def make_account(actor, contact, area, *, key=None, password="NFV482913", **changes):
    return create_account_from_contact(
        actor=actor,
        contact_id=contact["id"],
        key=key or uuid4(),
        values=account_values(area, **changes),
        password=password,
    )


def assert_nothing_created(contact):
    assert not User.objects.filter(login_phone_number="+84912345678").exists()
    assert GuestContact.objects.filter(pk=contact["id"]).exists()
    assert not AdminCreationReceipt.objects.filter(action="create_guest_account").exists()


def test_account_from_guest_uses_sent_details_and_removes_guest(admin, active_user, supported_area):
    contact = create(admin, supported_area)
    user, created = make_account(
        active_user, contact, supported_area, recipient_name="Lan Trần", address="9 Trần Phú"
    )
    assert created is True
    assert (user.name, user.login_phone_number) == ("Lan Trần", "+84912345678")
    assert user.check_password("NFV482913") and user.can_access_core()
    assert user.shipping_address.address == "9 Trần Phú"
    assert user.shipping_address.ward_code == supported_area.ward_code
    assert not GuestContact.objects.exists()
    log = AuditLog.objects.get(user=user, action="user.created")
    assert log.context == {"actor_user_id": str(active_user.pk)}


def test_account_replay_returns_the_same_user(admin, active_user, supported_area):
    contact, key = create(admin, supported_area), uuid4()
    user, _ = make_account(active_user, contact, supported_area, key=key)
    again, created = make_account(active_user, contact, supported_area, key=key)
    assert (again.pk, created) == (user.pk, False)
    with pytest.raises(StoreOrderError, match="store_idempotency_conflict"):
        make_account(active_user, contact, supported_area, key=key, address="Khác")


def test_receipt_fingerprint_does_not_cover_the_password(admin, active_user, supported_area):
    contact = create(admin, supported_area)
    make_account(active_user, contact, supported_area)
    receipt = AdminCreationReceipt.objects.get(action="create_guest_account")
    assert receipt.request_fingerprint == creation_fingerprint(
        {"contact_id": contact["id"], **account_values(supported_area)}
    )


@pytest.mark.parametrize("status", ["active", "suspended"])
def test_account_exists_reports_it_and_keeps_guest(admin, active_user, supported_area, status):
    contact = create(admin, supported_area)
    owner = User.objects.create_user(
        password="StrongPassword12",
        name="Chủ số",
        login_phone_number="+84912345678",
        status=status,
        is_active=status == "active",
    )
    with pytest.raises(StoreOrderError) as raised:
        make_account(active_user, contact, supported_area)
    assert raised.value.code == "store_guest_account_exists"
    assert raised.value.context == {
        "user_id": str(owner.pk),
        "name": "Chủ số",
        "active": status == "active",
    }
    assert GuestContact.objects.filter(pk=contact["id"]).exists()


def test_account_rejects_missing_or_changed_guest(admin, active_user, supported_area):
    contact = create(admin, supported_area)
    with pytest.raises(StoreOrderError, match="store_guest_contact_not_found"):
        make_account(active_user, {"id": str(uuid4())}, supported_area)
    GuestContact.objects.update(phone_e164="+84987654321")
    with pytest.raises(StoreOrderError, match="store_guest_contact_changed"):
        make_account(active_user, contact, supported_area)
    assert_nothing_created(contact)


def test_account_rejects_weak_password_and_unsupported_area(admin, active_user, supported_area):
    contact = create(admin, supported_area)
    with pytest.raises(ValidationError) as raised:
        make_account(active_user, contact, supported_area, password="0912345678")
    assert set(raised.value.message_dict) == {"password1"}
    assert_nothing_created(contact)
    ShippingArea.objects.update(is_active=False)
    with pytest.raises(StoreOrderError, match="store_shipping_area_unsupported"):
        make_account(active_user, contact, supported_area)
    assert_nothing_created(contact)


def test_account_rolls_back_when_the_address_fails(admin, active_user, supported_area, monkeypatch):
    contact = create(admin, supported_area)
    monkeypatch.setattr(
        "commerce.guest_contacts.save_admin_shipping_address", Mock(side_effect=RuntimeError)
    )
    with pytest.raises(RuntimeError):
        make_account(active_user, contact, supported_area)
    assert_nothing_created(contact)


def test_account_leaves_guest_orders_alone(
    admin, active_user, store_product, payment_settings, supported_area
):
    body = order_body(store_product)
    body["guest"]["phone_number"] = "0912345678"
    _, response = place(admin, body)
    assert response.status_code == 201, response.content
    [contact] = listing(admin)["data"]
    make_account(active_user, contact, supported_area)
    assert StoreOrder.objects.get().buyer_user_id is None


def account_body(area, **changes):
    return {**values(area), "idempotency_key": str(uuid4()), "password1": "NFV482913", **changes}


def account_url(contact):
    return f"{CONTACTS}/{contact['id']}/account"


def test_account_endpoint_creates_then_replays(admin, supported_area):
    contact, body = create(admin, supported_area), account_body(supported_area)
    first = admin.post(account_url(contact), body, format="json")
    again = admin.post(account_url(contact), body, format="json")
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.data["data"]["id"] == again.data["data"]["id"]
    assert first.data["data"]["status"] == "active"
    assert "NFV482913" not in first.content.decode()
    assert first["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"recipient_name": "a" * 151}, "recipient_name"),
        ({"password1": "123456"}, "password1"),
        ({"password1": ""}, "password1"),
    ],
)
def test_account_endpoint_names_the_wrong_field(admin, supported_area, changes, field):
    contact = create(admin, supported_area)
    response = admin.post(
        account_url(contact), account_body(supported_area, **changes), format="json"
    )
    assert response.status_code == 400
    assert field in response.data
    assert_nothing_created(contact)


def test_account_endpoint_codes(admin, supported_area):
    contact = create(admin, supported_area)
    missing = admin.post(account_url({"id": uuid4()}), account_body(supported_area), format="json")
    assert (missing.status_code, code(missing)) == (404, "store_guest_contact_not_found")
    changed = admin.post(
        account_url(contact), account_body(supported_area, phone_number="0987654321"), format="json"
    )
    assert (changed.status_code, code(changed)) == (409, "store_guest_contact_changed")
    User.objects.create_user(
        password="StrongPassword12", name="Chủ số", login_phone_number="+84912345678"
    )
    exists = admin.post(account_url(contact), account_body(supported_area), format="json")
    assert (exists.status_code, code(exists)) == (409, "store_guest_account_exists")
    assert exists.data["errors"][0]["context"]["name"] == "Chủ số"
