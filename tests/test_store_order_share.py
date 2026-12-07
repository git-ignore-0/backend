import re
from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import ShippingAddress, StoreGuestLookupSession, StoreOrder
from memberships import csa_rounds
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save as select_csa_products
from tests.test_store_orders import (
    attach_active_membership,
    guest_payload,
    legacy_checkout_snapshot,
)
from tests.test_store_orders import zero_shipping_fee as zero_shipping_fee
from tests.test_store_workflow_api import act, approve
from tests.test_store_workflow_api import admin as admin
from tests.test_store_workflow_api import checkout as checkout
from tests.test_store_workflow_api import payment_settings as payment_settings
from tests.test_store_workflow_api import store_product as store_product
from tests.test_store_workflow_api import supported_area as supported_area
from tests.test_weight_store import WEIGHT_CONTRACT
from tests.test_weight_store import weight_product as weight_product

pytestmark = pytest.mark.django_db

LOOKUP = "/api/v1/public/store-order-shares/lookup"
REPORT = "/api/v1/public/store-order-shares/report-transfer"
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
    source.transfer_content = None
    source.save(force_insert=True)
    first_token = share(admin, checkout["id"])
    second_token = share(admin, source.pk)
    assert first_token != second_token
    assert use_share(LOOKUP, first_token).json()["data"]["id"] == checkout["id"]
    assert use_share(LOOKUP, second_token).json()["data"]["id"] == str(source.pk)
    with pytest.raises(IntegrityError), transaction.atomic():
        StoreOrder.objects.filter(pk=source.pk).update(share_token=first_token)


@pytest.mark.parametrize("path", [LOOKUP, REPORT])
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
def test_invalid_share_body_is_rejected(path, body):
    response = APIClient().post(path, body, format="json")
    assert response.status_code == 400
    assert response["Cache-Control"] == "private, no-store"
    assert "data" not in response.json()


@pytest.mark.parametrize("path", [LOOKUP, REPORT])
def test_wrong_token_cannot_fall_back_to_owner_guest_or_query_auth(
    path, checkout, admin, active_user
):
    token = share(admin, checkout["id"])
    StoreOrder.objects.filter(pk=checkout["id"]).update(buyer_user=active_user)
    response = use_share(
        path, "0" * 64, client=admin, HTTP_X_STORE_ACCESS_TOKEN=checkout["guest_access_token"]
    )
    assert response.status_code == 404
    assert response.json() == NOT_FOUND
    assert response["Cache-Control"] == "private, no-store"
    assert admin.post(f"{path}?share_token={token}", {}, format="json").status_code == 400
    assert StoreOrder.objects.get(pk=checkout["id"]).transfer_reported_at is None


def test_share_lookup_matches_phone_lookup_and_live_qr(admin, checkout):
    token = share(admin, checkout["id"])
    first = use_share(LOOKUP, token)
    assert first.json()["data"]["payment"] is None
    assert first["Cache-Control"] == "private, no-store"
    assert not first.cookies
    assert not StoreGuestLookupSession.objects.exists()

    assert approve(admin, checkout).status_code == 200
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
    assert {**current, "server_time": legacy.json()["data"]["server_time"]} == legacy.json()["data"]
    assert current["status"] == "payment_pending"
    assert current["lines"] == checkout["lines"]
    assert current["payment"]["qr_payload"]["amount"] == int(checkout["total_vnd"])
    assert (
        not {"share_token", "guest_access_token", "source_inventory", "creation"} & current.keys()
    )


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
    for path in (LOOKUP, REPORT):
        unsupported = use_share(path, token)
        assert unsupported.status_code == 409
        assert unsupported.json() == {"errors": [{"code": "commerce_contract_upgrade_required"}]}
    result = use_share(LOOKUP, token, **WEIGHT_CONTRACT)
    assert result.status_code == 200
    data = result.json()["data"]
    assert data["lines"] == created.json()["data"]["lines"]
    assert data["total_vnd"] == "126568"
    assert data["lines"][0]["quantity"] == 535


@pytest.mark.parametrize("terminal", ["cancelled", "delivered"])
def test_share_access_persists_after_real_admin_transitions(admin, checkout, monkeypatch, terminal):
    token = share(admin, checkout["id"])
    if terminal == "delivered":
        assert approve(admin, checkout).status_code == 200
        assert act(admin, checkout, "record-payment").status_code == 200
        assert act(admin, checkout, "deliver").status_code == 200
    else:
        assert act(admin, checkout, "cancel", reason="Requested by customer").status_code == 200
    future = timezone.now() + timedelta(days=3650)
    monkeypatch.setattr(timezone, "now", lambda: future)
    response = use_share(LOOKUP, token)
    assert response.status_code == 200
    assert response.json()["data"]["status"] == terminal
    assert share(admin, checkout["id"]) == token
    assert use_share(REPORT, token).json() == {"errors": [{"code": "store_order_state_conflict"}]}


@pytest.mark.parametrize("legacy", [False, True])
def test_report_transfer_share_and_guest_retries_preserve_first_report(admin, checkout, legacy):
    other = StoreOrder.objects.get(pk=checkout["id"])
    other.pk = uuid4()
    other.reference_code = "SO-SHARE-OTHER"
    other.create_idempotency_key = uuid4()
    other.transfer_content = None
    other.save(force_insert=True)
    token = share(admin, checkout["id"])
    if legacy:
        legacy_checkout_snapshot(checkout)
    else:
        assert approve(admin, checkout).status_code == 200
    first = use_share(REPORT, token)
    assert first.status_code == 200, first.json()
    body = first.json()["data"]
    assert body["id"] == checkout["id"]
    assert body["status"] == ("pending_review" if legacy else "payment_review")
    assert body["payment_status"] == "unconfirmed"
    assert body["transfer_reported_at"]
    assert body["transfer_reported_by"] is None
    assert first["Cache-Control"] == "private, no-store"
    assert not first.cookies

    legacy_retry = APIClient().post(
        f"/api/v1/public/store-orders/{checkout['id']}/report-transfer",
        {"access_token": checkout["guest_access_token"]},
        format="json",
    )
    shared_retry = use_share(REPORT, token)
    for response in (legacy_retry, shared_retry):
        assert response.status_code == 200
        assert {**response.json()["data"], "server_time": body["server_time"]} == body

    other.refresh_from_db()
    assert other.transfer_reported_at is None
    assert share(admin, checkout["id"]) == token


def test_share_for_owned_order_never_assigns_bearer_privileges(
    admin, active_user, access_token, checkout
):
    assert approve(admin, checkout).status_code == 200
    StoreOrder.objects.filter(pk=checkout["id"]).update(buyer_user=active_user)
    token = share(admin, checkout["id"])
    owner = APIClient()
    owner.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    assert owner.get(f"/api/v1/store-orders/{checkout['id']}").json()["data"]["can_buy_again"]
    for client in (APIClient(), owner):
        result = use_share(LOOKUP, token, client=client)
        assert result.status_code == 200
        assert result.json()["data"]["can_buy_again"] is False
    reported = use_share(REPORT, token, client=owner)
    assert reported.status_code == 200
    assert reported.json()["data"]["transfer_reported_by"] is None

    guest = APIClient()
    assert guest.get(f"/api/v1/store-orders/{checkout['id']}/buy-again").status_code == 401
    assert guest.get("/api/v1/public/store-order-lookups/current").status_code == 404


def test_share_cannot_authorize_legacy_detail_or_mutations(admin, checkout):
    token = share(admin, checkout["id"])
    public = f"/api/v1/public/store-orders/{checkout['id']}"
    client = APIClient()
    assert client.get(public, HTTP_X_STORE_ACCESS_TOKEN=token).json() == NOT_FOUND
    for action in ("report-transfer", "cancel", "request-refund"):
        body = {"access_token": token}
        if action != "report-transfer":
            body["idempotency_key"] = str(uuid4())
        assert client.post(f"{public}/{action}", body, format="json").json() == NOT_FOUND


@pytest.mark.parametrize("first_action", [LOOKUP, REPORT])
def test_share_reconciles_deadline_before_read_or_report(
    admin, checkout, monkeypatch, first_action
):
    assert approve(admin, checkout).status_code == 200
    token = share(admin, checkout["id"])
    order = StoreOrder.objects.get(pk=checkout["id"])
    deadline = order.expires_at
    monkeypatch.setattr(timezone, "now", lambda: deadline)
    response = use_share(first_action, token)
    if first_action == REPORT:
        assert response.status_code == 409
        assert response.json() == {"errors": [{"code": "store_order_expired"}]}
    else:
        assert response.status_code == 200
    data = use_share(LOOKUP, token).json()["data"]
    assert data["status"] == "cancelled"
    assert data["cancellation_reason"] == (
        "payment_expired"
        if timezone.localdate(deadline) == order.delivery_date
        else "delivery_date_expired"
    )
    assert data["transfer_reported_at"] is None


def test_report_conflicts_before_goods_approval_and_on_zero_total(
    admin, active_user, access_token, store_product, zero_shipping_fee, payment_settings
):
    attach_active_membership(active_user, store_product)
    body = guest_payload(store_product)
    body.pop("guest")
    body["lines"][0].update(use_quota=True, expected_quota_quantity=2)
    body.update(
        expected_shipping_fee_vnd=0,
        expected_total_vnd=0,
        shipping_address_updated_at=ShippingAddress.objects.get(
            user=active_user
        ).updated_at.isoformat(),
    )
    owner = APIClient()
    owner.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    created = owner.post("/api/v1/public/store-checkouts", body, format="json")
    assert created.status_code == 201, created.json()
    order = created.json()["data"]
    token = share(admin, order["id"])
    assert order["total_vnd"] == "0"
    assert order["payment"] is None
    for state in ("pending_review", "pending_delivery"):
        assert use_share(LOOKUP, token).json()["data"]["status"] == state
        response = use_share(REPORT, token)
        assert response.status_code == 409
        assert response.json() == {"errors": [{"code": "store_order_state_conflict"}]}
        if state == "pending_review":
            assert approve(admin, order).status_code == 200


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
    assert data["payment"] is None
    assert use_share(REPORT, token).status_code == 409


def test_share_lookup_and_report_use_existing_trusted_ip_throttle():
    for _ in range(5):
        assert use_share(LOOKUP, "0" * 64).status_code == 404
        assert use_share(REPORT, "0" * 64).status_code == 404
    throttled = use_share(REPORT, "0" * 64, HTTP_X_FORWARDED_FOR="192.0.2.100")
    assert throttled.status_code == 429
    assert throttled["Retry-After"]
    assert throttled["Cache-Control"] == "private, no-store"


@pytest.mark.django_db(transaction=True)
def test_share_migration_preserves_existing_orders(admin, checkout):
    order_id = checkout["id"]
    before = StoreOrder.objects.values().get(pk=order_id)
    before.pop("share_token")
    # Admin-recorded order fields arrived after this migration; the method is backfilled.
    before.pop("placed_at")
    recorded = {
        "admin_initial_status": "",
        "payment_method": "bank_transfer",
        "admin_note": "",
        # Soft deletion arrived after this migration too.
        "deleted_at": None,
        "deleted_by_id": None,
    }
    assert {name: before.pop(name) for name in recorded} == recorded
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    previous = [("commerce", "0019_product_sale_mode")]
    try:
        executor.migrate(previous)
        old_order = executor.loader.project_state(previous).apps.get_model("commerce", "StoreOrder")
        assert old_order.objects.values().get(pk=order_id) == before
        MigrationExecutor(connection).migrate(latest)
        assert StoreOrder.objects.values().get(pk=order_id) == {
            **before,
            "share_token": None,
            "placed_at": before["created_at"],
            **recorded,
        }
        result = use_share(LOOKUP, share(admin, order_id))
        assert result.status_code == 200
        assert result.json()["data"]["reference_code"] == checkout["reference_code"]
    finally:
        MigrationExecutor(connection).migrate(latest)
