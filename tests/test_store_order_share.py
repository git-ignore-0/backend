import re
from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import StoreGuestLookupSession, StoreOrder, StoreOrderAction
from memberships import csa_rounds
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save as select_csa_products
from tests.test_store_orders import guest_payload
from tests.test_store_workflow_api import act, prepare, ship
from tests.test_store_workflow_api import admin as admin
from tests.test_store_workflow_api import checkout as checkout
from tests.test_store_workflow_api import payment_settings as payment_settings
from tests.test_store_workflow_api import store_product as store_product
from tests.test_store_workflow_api import supported_area as supported_area
from tests.test_weight_store import WEIGHT_CONTRACT
from tests.test_weight_store import weight_product as weight_product

pytestmark = pytest.mark.django_db

LOOKUP = "/api/v1/public/store-order-shares/lookup"
CANCEL = "/api/v1/public/store-order-lookups/cancel"
NOT_FOUND = {"errors": [{"code": "store_order_not_found"}]}


@pytest.fixture(autouse=True)
def clear_throttle(isolated_auth_rate_limits):
    pass


def share_path(order_id):
    return f"/api/v1/admin/store-orders/{order_id}/share"


def share(admin, order_id):
    response = admin.post(share_path(order_id), {}, format="json")
    assert response.status_code == 200, response.json()
    assert response["Cache-Control"] == "private, no-store"
    return response.json()["data"]["share_token"]


def use_share(path, token, client=None, **headers):
    return (client or APIClient()).post(path, {"share_token": token}, format="json", **headers)


def test_admin_share_requires_scope_and_group(checkout, active_user, access_token):
    path = share_path(checkout["id"])
    anonymous = APIClient().post(path, {}, format="json")
    assert anonymous.status_code == 401
    assert anonymous["Cache-Control"] == "private, no-store"

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    group, _ = Group.objects.get_or_create(name="website_admin")
    active_user.groups.add(group)
    assert client.post(path, {}, format="json").status_code == 403
    active_user.groups.remove(group)
    access_token.scope += " content:manage"
    access_token.save(update_fields=["scope"])
    assert client.post(path, {}, format="json").status_code == 403
    active_user.groups.add(group)
    assert re.fullmatch("[a-f0-9]{64}", share(client, checkout["id"]))


def test_admin_share_returns_not_found_for_unknown_order(admin):
    missing = admin.post(share_path(uuid4()), {}, format="json")
    assert missing.status_code == 404
    assert missing.json() == NOT_FOUND
    assert missing["Cache-Control"] == "private, no-store"
    assert admin.post(share_path("invalid"), {}, format="json").status_code == 404


def test_admin_share_rejects_unexpected_body_before_issuing_token(admin, checkout):
    response = admin.post(share_path(checkout["id"]), {"share_token": "a" * 64}, format="json")
    assert response.status_code == 400
    assert response["Cache-Control"] == "private, no-store"
    assert StoreOrder.objects.get(pk=checkout["id"]).share_token is None


def test_share_is_lazy_stable_and_does_not_update_order_or_audit(admin, checkout):
    order_id = checkout["id"]
    rows = StoreOrder.objects.filter(pk=order_id)
    assert rows.values_list("share_token", flat=True).get() is None
    before = rows.values().get()
    share_token = share(admin, order_id)
    assert share(admin, order_id) == share_token
    assert rows.values().get() == {**before, "share_token": share_token}
    assert not rows.get().actions.exists()

    for path in ("/api/v1/admin/store-orders", f"/api/v1/admin/store-orders/{order_id}"):
        response = admin.get(path)
        assert response.status_code == 200
        assert "share_token" not in response.content.decode()
        assert share_token not in response.content.decode()


def test_token_is_unique_across_orders_and_bound_to_its_order(admin, checkout):
    source = StoreOrder.objects.get(pk=checkout["id"])
    source.pk = uuid4()
    source.reference_code = "SO-SHARE-SECOND"
    source.create_idempotency_key = uuid4()
    source.save(force_insert=True)
    first_token = share(admin, checkout["id"])
    second_token = share(admin, source.pk)
    assert first_token != second_token
    assert use_share(LOOKUP, first_token).json()["data"]["id"] == checkout["id"]
    assert use_share(LOOKUP, second_token).json()["data"]["id"] == str(source.pk)
    with pytest.raises(IntegrityError), transaction.atomic():
        StoreOrder.objects.filter(pk=source.pk).update(share_token=first_token)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"share_token": "A" * 64},
        {"share_token": "a" * 64 + "\n"},
        {"share_token": "a" * 65},
        {"share_token": None},
        {"share_token": int("1" * 64)},
        {"share_token": "a" * 64, "order_id": str(uuid4())},
        {"access_token": "a" * 64},
    ],
)
def test_invalid_share_body_is_rejected(body):
    response = APIClient().post(LOOKUP, body, format="json")
    assert response.status_code == 400
    assert response["Cache-Control"] == "private, no-store"
    assert "data" not in response.json()


def test_wrong_token_cannot_fall_back_to_owner_guest_or_query_auth(checkout, admin, active_user):
    token = share(admin, checkout["id"])
    StoreOrder.objects.filter(pk=checkout["id"]).update(buyer_user=active_user)
    response = use_share(
        LOOKUP, "0" * 64, client=admin, HTTP_X_STORE_ACCESS_TOKEN=checkout["guest_access_token"]
    )
    assert response.status_code == 404
    assert response.json() == NOT_FOUND
    assert response["Cache-Control"] == "private, no-store"
    assert admin.post(f"{LOOKUP}?share_token={token}", {}, format="json").status_code == 400


def test_share_lookup_matches_phone_lookup(admin, checkout):
    token = share(admin, checkout["id"])
    first = use_share(LOOKUP, token)
    assert "payment" not in first.json()["data"]
    assert first["Cache-Control"] == "private, no-store"
    assert not first.cookies
    assert not StoreGuestLookupSession.objects.exists()

    assert prepare(admin, checkout).status_code == 200
    current = use_share(LOOKUP, token).json()["data"]
    legacy = APIClient().post(
        "/api/v1/public/store-order-lookups",
        {
            "reference_code": checkout["reference_code"],
            "phone_number": checkout["shipping_address"]["phone_number"],
        },
        format="json",
    )
    assert legacy.status_code == 200
    assert legacy.cookies["nfv_store_lookup"]["httponly"]
    # The share link never carries the buyer's note; the verified lookup does.
    looked_up = legacy.json()["data"]
    assert "customer_note" not in current
    assert {**current, "server_time": looked_up["server_time"], "customer_note": ""} == looked_up
    assert current["status"] == "pending_delivery"
    assert current["lines"] == checkout["lines"]
    assert (
        not {"share_token", "guest_access_token", "source_inventory", "creation"} & current.keys()
    )


def test_share_and_phone_lookup_show_the_payment_qr_only_while_money_is_due(
    admin, checkout, payment_settings
):
    token = share(admin, checkout["id"])
    assert use_share(LOOKUP, token).json()["data"]["payment_qr"] is None
    assert ship(admin, checkout).status_code == 200
    qr = use_share(LOOKUP, token).json()["data"]["payment_qr"]
    assert qr["transfer_content"] == checkout["reference_code"]
    assert qr["amount_vnd"] == int(checkout["total_vnd"])
    legacy = APIClient().post(
        "/api/v1/public/store-order-lookups",
        {
            "reference_code": checkout["reference_code"],
            "phone_number": checkout["shipping_address"]["phone_number"],
        },
        format="json",
    )
    assert legacy.json()["data"]["payment_qr"] == qr
    assert act(admin, checkout, "record-payment", payment_method="cash").status_code == 200
    assert use_share(LOOKUP, token).json()["data"]["payment_qr"] is None


def test_lookup_session_can_cancel_a_waiting_guest_order_once(admin, checkout):
    client = APIClient()
    looked = client.post(
        "/api/v1/public/store-order-lookups",
        {
            "reference_code": checkout["reference_code"],
            "phone_number": checkout["shipping_address"]["phone_number"],
        },
        format="json",
    )
    assert looked.status_code == 200
    key = str(uuid4())
    cancelled = client.post(CANCEL, {"idempotency_key": key}, format="json")
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "cancelled"
    assert cancelled.json()["data"]["cancellation_reason"] == "buyer_cancelled"
    replay = client.post(CANCEL, {"idempotency_key": key}, format="json")
    assert replay.status_code == 200
    assert (
        StoreOrderAction.objects.filter(order_id=checkout["id"], action="buyer_cancel").count() == 1
    )
    assert APIClient().post(CANCEL, {"idempotency_key": key}, format="json").status_code == 404


def test_lookup_cancel_is_refused_once_the_order_is_confirmed(admin, checkout):
    client = APIClient()
    client.post(
        "/api/v1/public/store-order-lookups",
        {
            "reference_code": checkout["reference_code"],
            "phone_number": checkout["shipping_address"]["phone_number"],
        },
        format="json",
    )
    assert act(admin, checkout, "confirm").status_code == 200
    refused = client.post(CANCEL, {"idempotency_key": str(uuid4())}, format="json")
    assert refused.status_code == 409
    assert refused.json()["errors"][0]["code"] == "store_order_state_conflict"


def test_share_preserves_weight_contract_and_price_snapshot(
    admin, weight_product, payment_settings
):
    body = guest_payload(weight_product, quantity=535, expected_available=2000)
    body["lines"][0].update(sale_mode="weight", expected_unit_price_vnd=180_500)
    body["expected_total_vnd"] = 126_568
    created = APIClient().post(
        "/api/v1/public/store-checkouts", body, format="json", **WEIGHT_CONTRACT
    )
    assert created.status_code == 201, created.json()
    token = share(admin, created.json()["data"]["id"])
    unsupported = use_share(LOOKUP, token)
    assert unsupported.status_code == 409
    assert unsupported.json() == {"errors": [{"code": "commerce_contract_upgrade_required"}]}
    result = use_share(LOOKUP, token, **WEIGHT_CONTRACT)
    assert result.status_code == 200
    data = result.json()["data"]
    assert data["lines"] == created.json()["data"]["lines"]
    assert data["total_vnd"] == "126568"
    assert data["lines"][0]["quantity"] == 535


@pytest.mark.parametrize("terminal", ["cancelled", "completed"])
def test_share_access_persists_after_real_admin_transitions(admin, checkout, monkeypatch, terminal):
    token = share(admin, checkout["id"])
    if terminal == "completed":
        assert ship(admin, checkout).status_code == 200
        assert act(admin, checkout, "deliver").status_code == 200
        assert act(admin, checkout, "record-payment", payment_method="cash").status_code == 200
    else:
        assert act(admin, checkout, "cancel", reason="Requested by customer").status_code == 200
    future = timezone.now() + timedelta(days=3650)
    monkeypatch.setattr(timezone, "now", lambda: future)
    response = use_share(LOOKUP, token)
    assert response.status_code == 200
    assert response.json()["data"]["status"] == terminal
    assert share(admin, checkout["id"]) == token


def test_share_for_owned_order_never_assigns_bearer_privileges(
    admin, active_user, access_token, checkout
):
    assert prepare(admin, checkout).status_code == 200
    StoreOrder.objects.filter(pk=checkout["id"]).update(buyer_user=active_user)
    token = share(admin, checkout["id"])
    owner = APIClient()
    owner.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    assert owner.get(f"/api/v1/store-orders/{checkout['id']}").json()["data"]["can_buy_again"]
    for client in (APIClient(), owner):
        result = use_share(LOOKUP, token, client=client)
        assert result.status_code == 200
        assert result.json()["data"]["can_buy_again"] is False

    guest = APIClient()
    assert guest.get(f"/api/v1/store-orders/{checkout['id']}/buy-again").status_code == 401
    assert guest.get("/api/v1/public/store-order-lookups/current").status_code == 404


def test_share_cannot_authorize_legacy_detail_or_mutations(admin, checkout):
    token = share(admin, checkout["id"])
    public = f"/api/v1/public/store-orders/{checkout['id']}"
    client = APIClient()
    assert client.get(public, HTTP_X_STORE_ACCESS_TOKEN=token).json() == NOT_FOUND
    body = {"access_token": token, "idempotency_key": str(uuid4())}
    assert client.post(f"{public}/cancel", body, format="json").json() == NOT_FOUND


def test_csa_share_reuses_public_projection_and_reselection_expiry(admin, context, monkeypatch):
    selected = select_csa_products(context)
    round_ = context[3]
    csa_rounds.process_round(round_.pk, now=round_.closes_at)
    deadline = csa_rounds.delivery_start(round_) - timedelta(hours=1)
    csa_rounds.reopen_selection(
        selection_id=selected.pk, actor=context[0], deadline=deadline, now=round_.closes_at
    )
    selected.refresh_from_db()
    token = share(admin, selected.order_id)
    monkeypatch.setattr(timezone, "now", lambda: deadline)
    response = use_share(LOOKUP, token)
    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["status"] == data["csa"]["selection"]["state"] == "cancelled"
    assert "payment" not in data


def test_share_lookup_uses_existing_trusted_ip_throttle():
    for _ in range(10):
        assert use_share(LOOKUP, "0" * 64).status_code == 404
    throttled = use_share(LOOKUP, "0" * 64, HTTP_X_FORWARDED_FOR="192.0.2.100")
    assert throttled.status_code == 429
    assert throttled["Retry-After"]
    assert throttled["Cache-Control"] == "private, no-store"


@pytest.mark.django_db(transaction=True)
def test_share_migration_preserves_existing_orders(empty_user_csa_schema_reverse):
    from tests.store_order_migrations import (
        migrate_before_payment_after_delivery,
        migrate_to_latest,
    )

    previous = [("commerce", "0019_product_sale_mode")]
    try:
        executor = MigrationExecutor(connection)
        executor.migrate(previous)
        old_order = executor.loader.project_state(previous).apps.get_model("commerce", "StoreOrder")
        order = old_order.objects.create(
            reference_code="LEGACY-SHARE",
            create_idempotency_key=uuid4(),
            request_fingerprint="legacy",
            locale="vi",
            subtotal_vnd=0,
            shipping_fee_vnd=0,
            total_vnd=0,
        )
        before = old_order.objects.values().get(pk=order.pk)
        apps = migrate_before_payment_after_delivery(connection)
        after = apps.get_model("commerce", "StoreOrder").objects.values().get(pk=order.pk)
        # Fields added after 0019 start empty; placed_at is backfilled from created_at.
        assert after == {
            **before,
            "share_token": None,
            "placed_at": before["created_at"],
            "admin_initial_status": "",
            "payment_method": "bank_transfer",
            "admin_note": "",
            "deleted_at": None,
            "deleted_by_id": None,
        }
    finally:
        migrate_to_latest(connection)
