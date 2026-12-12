"""Public/admin contract for review, delivery and payment; exercises real domain writes."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from rest_framework.test import APIClient

from commerce.models import StoreOrder, StoreOrderAction
from commerce.store_orders import StoreOrderError
from tests.test_store_orders import assert_admin_action_receipt, guest_payload, prepare_over_api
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


def prepare(client, order):
    return prepare_over_api(client, order["id"])


def ship(client, order):
    """Prepare an order and hand it to the shipper."""
    prepared = prepare(client, order)
    assert prepared.status_code == 200, prepared.data
    return act(client, order, "start-delivery")


def test_wrong_guest_cannot_cancel_order(checkout):
    response = APIClient().post(
        f"/api/v1/public/store-orders/{checkout['id']}/cancel",
        {"access_token": "wrong", "idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    "action",
    [
        "confirm",
        "prepare",
        "start-delivery",
        "deliver",
        "record-payment",
        "cancel",
        "delivery-date",
    ],
)
def test_guest_cannot_call_admin_actions(checkout, action):
    response = act(APIClient(), checkout, action)
    assert response.status_code in {401, 403}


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
    assert ship(admin, checkout).status_code == 200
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

    def fail_after_action_write(*_args, **_kwargs):
        raise StoreOrderError("store_requote_required")

    monkeypatch.setattr("commerce.store_orders._mark_cancelled", fail_after_action_write)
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


def test_payment_qr_follows_the_account_and_stops_once_the_money_arrives(
    checkout, admin, payment_settings
):
    url = f"/api/v1/admin/store-orders/{checkout['id']}"
    assert admin.get(url).data["data"]["payment_qr"] is None
    assert ship(admin, checkout).status_code == 200
    qr = admin.get(url).data["data"]["payment_qr"]
    reference = StoreOrder.objects.get(pk=checkout["id"]).reference_code
    assert qr["transfer_content"] == reference
    assert qr["qr_payload"] == {
        "acqId": "970436",
        "accountNo": "123456789",
        "accountName": "NATURAL FARMING VIETNAM",
        "amount": 120000,
        "addInfo": reference,
    }
    payment_settings.account_number = "987654321"
    payment_settings.save()
    assert admin.get(url).data["data"]["payment_qr"]["account_number"] == "987654321"
    assert act(admin, checkout, "record-payment", payment_method="cash").status_code == 200
    assert admin.get(url).data["data"]["payment_qr"] is None


def test_payment_qr_is_absent_for_an_order_with_nothing_to_pay(checkout, admin, payment_settings):
    from commerce.store_orders import store_order_payment_qr

    assert ship(admin, checkout).status_code == 200
    order = StoreOrder.objects.get(pk=checkout["id"])
    assert store_order_payment_qr(order) is not None
    order.total_vnd = 0
    assert store_order_payment_qr(order) is None


def test_cancel_after_payment_needs_the_refund_flag_over_the_api(checkout, admin):
    assert ship(admin, checkout).status_code == 200
    assert act(admin, checkout, "record-payment", payment_method="cash").status_code == 200
    refused = act(admin, checkout, "cancel", reason="Khách đổi ý")
    assert refused.status_code == 409
    assert refused.data["errors"][0]["code"] == "store_refund_confirmation_required"
    done = act(admin, checkout, "cancel", reason="Khách đổi ý", refund_confirmed=True)
    assert done.status_code == 200
    assert (done.data["data"]["status"], done.data["data"]["payment_status"]) == (
        "cancelled",
        "refunded",
    )
    assert done.data["data"]["payment_qr"] is None


def test_list_filters_the_overdue_orders(checkout, admin):
    from datetime import timedelta

    from django.utils import timezone

    orders = "/api/v1/admin/store-orders"

    def ids(**query):
        return [item["id"] for item in admin.get(orders, query).data["data"]]

    assert ids(overdue="true") == []
    assert admin.get(f"{orders}/{checkout['id']}").data["data"]["is_overdue"] is False
    order = StoreOrder.objects.get(pk=checkout["id"])
    order.delivery_date = timezone.localdate() - timedelta(days=1)
    order.save(update_fields=["delivery_date"])
    assert ids(overdue="true") == [checkout["id"]]
    detail = admin.get(f"{orders}/{checkout['id']}").data["data"]
    assert detail["is_overdue"] is True
    assert ids(overdue="false") == [checkout["id"]]
    assert act(admin, checkout, "cancel", reason="Hết hàng").status_code == 200
    assert ids(overdue="true") == []


@pytest.mark.parametrize("replay", [False, True])
def test_internal_note_rechecks_admin_access_after_lock(
    admin, checkout, active_user, monkeypatch, replay
):
    from commerce import store_orders

    body = {
        "idempotency_key": str(uuid4()),
        "expected_updated_at": checkout["updated_at"],
        "admin_note": "Internal",
    }
    if replay:
        assert act(admin, checkout, "edit-note", **body).status_code == 200

    check_contract = store_orders.require_order_contract

    def revoke_access_after_lock(*args, **kwargs):
        check_contract(*args, **kwargs)
        active_user.groups.clear()

    monkeypatch.setattr(store_orders, "require_order_contract", revoke_access_after_lock)
    response = act(admin, checkout, "edit-note", **body)
    assert response.status_code == 403
    order = StoreOrder.objects.get(pk=checkout["id"])
    assert order.admin_note == ("Internal" if replay else "")
    assert StoreOrderAction.objects.filter(order=order, action="edit_note").count() == int(replay)


def test_internal_note_edit_replay_conflict_and_clear(admin, checkout):
    assert "edit_note" not in checkout["allowed_actions"]
    assert "admin_note" not in checkout
    path = f"/api/v1/admin/store-orders/{checkout['id']}"
    original = admin.get(path).data["data"]
    assert "edit_note" in original["allowed_actions"]
    body = dict(
        idempotency_key=str(uuid4()),
        expected_updated_at=original["updated_at"],
        admin_note="  Gọi trước khi giao  ",
    )
    assert act(APIClient(), checkout, "edit-note", **body).status_code in (401, 403)
    saved = act(admin, checkout, "edit-note", **body)
    assert saved.status_code == 200, saved.data
    data = saved.data["data"]
    assert data["admin_note"] == "Gọi trước khi giao"
    assert data["reconciliation_note"] == ""
    assert act(admin, checkout, "edit-note", **body).status_code == 200
    assert StoreOrderAction.objects.filter(order_id=checkout["id"], action="edit_note").count() == 1
    body.update(idempotency_key=str(uuid4()), admin_note="")
    assert act(admin, checkout, "edit-note", **body).status_code == 409
    body.update(expected_updated_at=data["updated_at"], admin_note="x" * 2001)
    assert act(admin, checkout, "edit-note", **body).status_code == 400
    body.update(admin_note="")
    assert act(admin, checkout, "edit-note", **body).data["data"]["admin_note"] == ""


@pytest.mark.django_db(transaction=True)
def test_concurrent_internal_notes_only_save_once(admin, active_user, checkout):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connection, connections

    if connection.vendor != "mysql":
        pytest.skip("Requires MySQL row locks")
    barrier = Barrier(2)

    def write(note):
        try:
            client = APIClient()
            client.force_authenticate(active_user, token=SimpleNamespace(scope="content:manage"))
            barrier.wait(timeout=10)
            return act(
                client,
                checkout,
                "edit-note",
                admin_note=note,
                expected_updated_at=checkout["updated_at"],
            ).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(write, ["first", "second"])) == [200, 409]
    assert StoreOrderAction.objects.filter(order_id=checkout["id"], action="edit_note").count() == 1
