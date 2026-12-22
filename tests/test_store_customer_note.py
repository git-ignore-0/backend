from copy import deepcopy
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import connection
from rest_framework.test import APIClient

from commerce.models import ShippingAddress, StoreOrder
from tests.test_admin_store_order_creation import (
    ORDERS,
    QUOTE,
    confirm,
    create_recorded,
    recorded_body,
)
from tests.test_admin_store_order_creation import buyer as buyer
from tests.test_store_order_share import LOOKUP, share, use_share
from tests.test_store_orders import PROVINCE, WARD, guest_payload
from tests.test_store_workflow_api import admin as admin
from tests.test_store_workflow_api import payment_settings as payment_settings
from tests.test_store_workflow_api import store_product as store_product
from tests.test_store_workflow_api import supported_area as supported_area

pytestmark = pytest.mark.django_db

CHECKOUT = "/api/v1/public/store-checkouts"
NOTE = "Giao sau 17h.\nChia 2 túi."


def checkout(product, note=None, **changes):
    body = guest_payload(product)
    if note is not None:
        body["customer_note"] = note
    return APIClient().post(CHECKOUT, {**body, **changes}, format="json")


def test_checkout_stores_the_normalized_note_and_returns_it(store_product, payment_settings):
    response = checkout(store_product, "  Giao sau 17h.\r\nChia 2 túi.\r  ")
    assert response.status_code == 201, response.data
    assert response.data["data"]["customer_note"] == NOTE
    assert StoreOrder.objects.get().customer_note == NOTE


@pytest.mark.parametrize("blank", [None, "", " \r\n\t "])
def test_blank_note_is_the_same_as_no_note(store_product, payment_settings, blank):
    body = guest_payload(store_product)
    first = APIClient().post(CHECKOUT, body, format="json")
    assert first.status_code == 201
    replay = APIClient().post(
        CHECKOUT, {**body, **({} if blank is None else {"customer_note": blank})}, format="json"
    )
    assert replay.status_code == 200, replay.data
    assert replay.data["data"]["id"] == first.data["data"]["id"]
    assert replay.data["data"]["customer_note"] == ""


def test_note_length_counts_code_points(store_product, payment_settings):
    assert checkout(store_product, "😀" * 120).status_code == 201
    too_long = checkout(store_product, "😀" * 121)
    assert too_long.status_code == 400
    assert "customer_note" in too_long.data
    assert StoreOrder.objects.count() == 1


@pytest.mark.parametrize("value", [5, True, None, ["x"], {"a": 1}])
def test_note_must_be_a_string(store_product, payment_settings, value):
    response = checkout(
        store_product, value, **({} if value is not None else {"customer_note": None})
    )
    assert response.status_code == 400
    assert "customer_note" in response.data
    assert not StoreOrder.objects.exists()


def test_replaying_a_key_with_another_note_conflicts(store_product, payment_settings):
    key = str(uuid4())
    body = {**guest_payload(store_product, idempotency_key=key), "customer_note": NOTE}
    assert APIClient().post(CHECKOUT, body, format="json").status_code == 201
    same = APIClient().post(CHECKOUT, body, format="json")
    assert same.status_code == 200
    other = APIClient().post(CHECKOUT, {**body, "customer_note": "Khác"}, format="json")
    assert other.status_code == 409
    assert other.data["errors"][0]["code"] == "store_idempotency_conflict"


def test_checkout_rejects_the_internal_note(store_product, payment_settings):
    response = checkout(store_product, NOTE, admin_note="nội bộ")
    assert response.status_code == 400
    assert "admin_note" in response.data


def test_note_is_read_by_the_owner_and_admin_but_not_in_lists_or_shares(
    admin, store_product, payment_settings
):
    created = checkout(store_product, NOTE).data["data"]
    token = created["guest_access_token"]
    guest = APIClient()
    detail = guest.get(
        f"/api/v1/public/store-orders/{created['id']}", HTTP_X_STORE_ACCESS_TOKEN=token
    )
    assert detail.data["data"]["customer_note"] == NOTE
    lookup = guest.post(
        "/api/v1/public/store-order-lookups",
        {
            "reference_code": created["reference_code"],
            "phone_number": created["shipping_address"]["phone_number"],
        },
        format="json",
    )
    assert lookup.data["data"]["customer_note"] == NOTE
    current = guest.get("/api/v1/public/store-order-lookups/current")
    assert current.data["data"]["customer_note"] == NOTE

    admin_detail = admin.get(f"/api/v1/admin/store-orders/{created['id']}")
    assert admin_detail.data["data"]["customer_note"] == NOTE
    assert admin_detail.data["data"]["admin_note"] == ""
    listed = admin.get("/api/v1/admin/store-orders").data["data"]
    assert listed and all("customer_note" not in row for row in listed)

    shared = use_share(LOOKUP, share(admin, created["id"]), client=admin)
    assert shared.status_code == 200
    assert "customer_note" not in shared.data["data"]
    assert NOTE not in shared.content.decode()


def test_member_reads_the_note_in_detail_but_not_in_the_list(
    active_user, access_token, store_product, payment_settings
):
    active_user.login_phone_number = "0901234567"
    active_user.save(update_fields=["login_phone_number"])
    address = ShippingAddress.objects.create(
        user=active_user,
        recipient_name=active_user.name,
        phone_number="0901234567",
        province_code=PROVINCE,
        ward_code=WARD,
        address="Số 12 Nguyễn Huệ",
    )
    member = APIClient()
    member.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    body = guest_payload(store_product)
    body.pop("guest")
    body["shipping_address_updated_at"] = address.updated_at.isoformat()
    created = member.post(CHECKOUT, {**body, "customer_note": NOTE}, format="json")
    assert created.status_code == 201, created.data
    order_id = created.data["data"]["id"]
    assert created.data["data"]["customer_note"] == NOTE
    assert member.get(f"/api/v1/store-orders/{order_id}").data["data"]["customer_note"] == NOTE
    rows = member.get("/api/v1/store-orders").data["data"]
    assert rows and all("customer_note" not in row for row in rows)


@pytest.mark.parametrize("status", ["preparing", "delivered"])
def test_admin_creates_an_order_with_the_note(admin, store_product, payment_settings, status):
    body = recorded_body(store_product, status=status, customer_note=f" {NOTE} ")
    data = create_recorded(admin, body)
    assert data["customer_note"] == NOTE
    assert StoreOrder.objects.get(pk=data["id"]).customer_note == NOTE


def test_changing_the_note_after_the_quote_requires_a_fresh_confirmation(
    admin, store_product, payment_settings
):
    payload = confirm(admin, recorded_body(store_product, customer_note=NOTE))
    changed = deepcopy(payload)
    changed["customer_note"] = "Khác"
    response = admin.post(ORDERS, changed, format="json")
    assert response.status_code == 409
    assert response.data["errors"][0]["code"] == "store_requote_required"
    assert not StoreOrder.objects.exists()


def test_admin_quote_rejects_an_overlong_note(admin, store_product, payment_settings):
    response = admin.post(
        QUOTE, recorded_body(store_product, customer_note="x" * 121), format="json"
    )
    assert response.status_code == 400
    assert "customer_note" in response.data


def test_rollback_is_refused_while_an_order_holds_a_note(store_product, payment_settings):
    refuse = import_module(
        "commerce.migrations.0034_storeorder_customer_note"
    ).refuse_rollback_with_customer_note
    schema_editor = SimpleNamespace(connection=connection)
    checkout(store_product)
    refuse(apps, schema_editor)
    StoreOrder.objects.update(customer_note=NOTE)
    with pytest.raises(RuntimeError, match="would be lost"):
        refuse(apps, schema_editor)


def test_internal_edits_and_buyer_cancellations_keep_the_note_apart(
    admin, store_product, payment_settings
):
    created = checkout(store_product, NOTE).data["data"]
    phone = created["shipping_address"]["phone_number"]
    edited = admin.post(
        f"/api/v1/admin/store-orders/{created['id']}/edit-note",
        {
            "idempotency_key": str(uuid4()),
            "expected_updated_at": created["updated_at"],
            "admin_note": "Đã gọi",
        },
        format="json",
    )
    assert edited.status_code == 200, edited.data
    assert (edited.data["data"]["customer_note"], edited.data["data"]["admin_note"]) == (
        NOTE,
        "Đã gọi",
    )
    guest = APIClient()
    looked_up = guest.post(
        "/api/v1/public/store-order-lookups",
        {"reference_code": created["reference_code"], "phone_number": phone},
        format="json",
    )
    assert looked_up.data["data"]["customer_note"] == NOTE
    assert "admin_note" not in looked_up.data["data"]
    cancelled = guest.post(
        "/api/v1/public/store-order-lookups/cancel",
        {"idempotency_key": str(uuid4())},
        format="json",
    )
    assert cancelled.status_code == 200, cancelled.data
    assert cancelled.data["data"]["customer_note"] == NOTE
    assert "admin_note" not in cancelled.data["data"]


def test_buyer_cancel_by_token_returns_the_note(store_product, payment_settings):
    created = checkout(store_product, NOTE).data["data"]
    cancelled = APIClient().post(
        f"/api/v1/public/store-orders/{created['id']}/cancel",
        {"access_token": created["guest_access_token"], "idempotency_key": str(uuid4())},
        format="json",
    )
    assert cancelled.status_code == 200, cancelled.data
    assert cancelled.data["data"]["customer_note"] == NOTE


def test_a_guest_reads_the_note_of_an_order_the_admin_recorded(
    admin, store_product, payment_settings
):
    body = recorded_body(store_product, customer_note=NOTE)
    data = create_recorded(admin, body)
    guest = APIClient()
    looked_up = guest.post(
        "/api/v1/public/store-order-lookups",
        {
            "reference_code": data["reference_code"],
            "phone_number": data["shipping_address"]["phone_number"],
        },
        format="json",
    )
    assert looked_up.status_code == 200, looked_up.data
    assert looked_up.data["data"]["customer_note"] == NOTE
    assert "admin_note" not in looked_up.data["data"]
