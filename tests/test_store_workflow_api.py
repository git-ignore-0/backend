"""Public/admin contract for review, delivery and payment; exercises real domain writes."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import StoreOrder, StoreOrderAction
from commerce.store_orders import StoreOrderError
from tests.test_store_orders import assert_admin_action_receipt, guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin(active_user):
    group, _ = Group.objects.get_or_create(name="website_admin")
    active_user.groups.add(group)
    client = APIClient()
    client.force_authenticate(
        active_user, token=SimpleNamespace(scope="profile email content:manage")
    )
    return client


@pytest.fixture
def checkout(store_product, payment_settings, supported_area):
    response = APIClient().post(
        "/api/v1/public/store-checkouts", guest_payload(store_product), format="json"
    )
    assert response.status_code == 201, response.data
    return response.data["data"]


def act(client, order, action, **body):
    return client.post(
        f"/api/v1/admin/store-orders/{order['id']}/{action}",
        {"idempotency_key": str(uuid4()), **body},
        format="json",
    )


def approve(client, order):
    line = StoreOrder.objects.get(pk=order["id"]).lines.get()
    batch = line.product.farm_offers.get().stock_batches.get()
    return act(
        client,
        order,
        "approve",
        allocations=[
            {
                "line_id": str(line.pk),
                "batch_id": str(batch.pk),
                "quantity": line.quantity,
            }
        ],
    )


def test_wrong_guest_cannot_cancel_order(checkout):
    response = APIClient().post(
        f"/api/v1/public/store-orders/{checkout['id']}/cancel",
        {"access_token": "wrong", "idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 404


@pytest.mark.parametrize("action", ["approve", "record-payment", "cancel", "deliver"])
def test_guest_cannot_call_admin_actions(checkout, action):
    response = act(APIClient(), checkout, action)
    assert response.status_code in {401, 403}


def test_order_list_reconciles_expired_store_page(checkout, admin):
    StoreOrder.objects.filter(pk=checkout["id"]).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    response = admin.get("/api/v1/admin/store-orders?status=cancelled")
    assert response.status_code == 200
    assert response.data["meta"]["total"] == 1
    assert response.data["data"][0]["status"] == "cancelled"
    assert StoreOrder.objects.get(pk=checkout["id"]).status == "cancelled"


def test_authenticated_missing_scope_never_falls_back_to_valid_guest(checkout, active_user):
    client = APIClient()
    client.force_authenticate(active_user, token=SimpleNamespace(scope="profile"))
    response = client.post(
        f"/api/v1/public/store-orders/{checkout['id']}/cancel",
        {"access_token": checkout["guest_access_token"], "idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 403
    assert response.data["errors"][0]["code"] == "insufficient_scope"
    assert StoreOrder.objects.get(pk=checkout["id"]).status == "pending_review"


def test_cancel_requires_strict_bodies(checkout, admin):
    for body in ({"request_refund": "false"}, {"request_refund": True, "note": "unknown"}):
        response = APIClient().post(
            f"/api/v1/public/store-orders/{checkout['id']}/cancel",
            {
                "access_token": checkout["guest_access_token"],
                "idempotency_key": str(uuid4()),
                **body,
            },
            format="json",
        )
        assert response.status_code == 400
    assert act(admin, checkout, "cancel", reason="   ").status_code == 400
    assert StoreOrder.objects.get(pk=checkout["id"]).status == "pending_review"


@pytest.mark.parametrize("body", [[], 1, "checkout"])
def test_checkout_rejects_non_object_body_without_server_error(body):
    response = APIClient().post("/api/v1/public/store-checkouts", body, format="json")
    assert response.status_code == 400


def test_payment_receipt_replays_and_rejects_another_payload(checkout, admin):
    assert approve(admin, checkout).status_code == 200
    assert act(admin, checkout, "deliver").status_code == 200
    key = str(uuid4())
    body = {"payment_method": "cash", "note": "Funds verified", "idempotency_key": key}
    first = act(admin, checkout, "record-payment", **body)
    replay = act(admin, checkout, "record-payment", **body)
    for response in (first, replay):
        assert_admin_action_receipt(response, checkout["id"], "record_payment", key)
        assert response.data["data"]["status"] == "completed"
    assert replay.data["data"]["payment_received_at"] == first.data["data"]["payment_received_at"]
    entry = StoreOrderAction.objects.get(order_id=checkout["id"], action="record_payment")
    assert entry.context == {
        "payment_method": "cash",
        "note": "Funds verified",
        "amount_vnd": 120000,
    }

    conflict = act(admin, checkout, "record-payment", **{**body, "payment_method": "bank_transfer"})
    assert conflict.status_code == 409
    assert conflict.data["errors"][0]["code"] == "store_idempotency_conflict"
    assert "meta" not in conflict.data
    invalid = act(admin, checkout, "record-payment", payment_method="card")
    assert invalid.status_code == 400


@pytest.mark.parametrize("mismatch", ["order", "action", "key"])
def test_admin_mutation_requires_an_exact_persisted_receipt(
    checkout, admin, store_product, monkeypatch, mismatch
):
    order = StoreOrder.objects.get(pk=checkout["id"])
    key = uuid4()
    record_order = order
    if mismatch == "order":
        other = APIClient().post(
            "/api/v1/public/store-checkouts",
            guest_payload(store_product, expected_available=8),
            format="json",
        )
        assert other.status_code == 201
        record_order = StoreOrder.objects.get(pk=other.data["data"]["id"])
    record = StoreOrderAction.objects.create(
        order=record_order,
        action="record_payment" if mismatch == "action" else "cancel",
        idempotency_key=uuid4() if mismatch == "key" else key,
        request_fingerprint="fixture",
    )
    # Model an invariant failure after the service returns; the view cannot
    # trust the request fields or a neighboring action as confirmation.
    monkeypatch.setattr("commerce.store_views.cancel_store_order", lambda **_kwargs: order)
    response = act(admin, checkout, "cancel", reason="Harvest shortage", idempotency_key=str(key))
    assert response.status_code == 500
    assert "meta" not in response.data
    assert StoreOrderAction.objects.filter(pk=record.pk).exists()
    assert not StoreOrderAction.objects.filter(
        order=order, action="cancel", idempotency_key=key
    ).exists()


def test_rejected_and_rolled_back_actions_do_not_return_a_receipt(checkout, admin, monkeypatch):
    invalid = act(admin, checkout, "cancel", reason="")
    assert invalid.status_code == 400
    assert "meta" not in invalid.data

    def fail_after_action_write(**_kwargs):
        raise StoreOrderError("store_requote_required")

    monkeypatch.setattr("commerce.store_orders.release_coupon", fail_after_action_write)
    rolled_back = act(admin, checkout, "cancel", reason="Harvest shortage")
    assert rolled_back.status_code == 409
    assert "meta" not in rolled_back.data

    order = StoreOrder.objects.get(pk=checkout["id"])
    assert order.status == "pending_review"
    assert order.lines.get().stock_reservations.filter(released_at__isnull=True).exists()
    assert not StoreOrderAction.objects.filter(order=order).exists()


def test_store_receipt_is_not_available_to_an_authenticated_non_admin(checkout, active_user):
    client = APIClient()
    client.force_authenticate(
        active_user, token=SimpleNamespace(scope="profile email content:manage")
    )
    denied = act(client, checkout, "cancel", reason="Harvest shortage")
    assert denied.status_code == 403
    assert "meta" not in denied.data
    assert not StoreOrderAction.objects.filter(order_id=checkout["id"]).exists()
