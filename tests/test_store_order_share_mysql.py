"""Check Store Order Share against native MySQL collation and row locks."""

from functools import partial

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import StoreOrder, StoreStockMovement
from commerce.store_orders import expire_order_if_needed
from tests.test_admin_store_order_creation import ORDERS, confirm, unified_body
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_order_share import LOOKUP, NOT_FOUND, REPORT, share, use_share
from tests.test_store_order_share import clear_throttle as clear_throttle
from tests.test_store_workflow_api import act, approve
from tests.test_store_workflow_api import admin as admin
from tests.test_store_workflow_api import checkout as checkout
from tests.test_store_workflow_api import payment_settings as payment_settings
from tests.test_store_workflow_api import store_product as store_product
from tests.test_store_workflow_api import supported_area as supported_area

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


def test_concurrent_first_share_returns_one_token(admin, checkout):
    order_id = checkout["id"]
    before = StoreOrder.objects.values().get(pk=order_id)
    assert before["share_token"] is None
    first, second = run_in_lock_order(
        partial(share, admin, order_id),
        partial(share, admin, order_id),
        left_first=True,
        lock_model=StoreOrder,
    )
    token = first.result()
    assert second.result() == token
    assert StoreOrder.objects.values().get(pk=order_id) == {**before, "share_token": token}


def test_share_lookup_checks_exact_match_under_case_insensitive_collation(checkout):
    stored = "A" * 64
    alternate = stored.lower()
    rows = StoreOrder.objects.filter(pk=checkout["id"])
    with connection.cursor() as cursor:
        cursor.execute("SHOW FULL COLUMNS FROM commerce_storeorder LIKE 'share_token'")
        collation = cursor.fetchone()[2]
    assert collation.endswith("_ci")

    # Simulate a noncanonical stored credential and prove that SQL equality
    # alone would accept the wrong bytes when the client submits valid syntax.
    rows.update(share_token=stored)
    assert rows.filter(share_token=alternate).exists()
    response = use_share(LOOKUP, alternate)
    assert response.status_code == 404
    assert response.json() == NOT_FOUND
    response = use_share(REPORT, alternate)
    assert response.status_code == 404
    assert response.json() == NOT_FOUND
    assert rows.get().transfer_reported_at is None


@pytest.mark.parametrize("other_auth", ["share", "guest"])
def test_concurrent_transfer_reports_share_one_timestamp(admin, checkout, other_auth):
    assert approve(admin, checkout).status_code == 200
    token = share(admin, checkout["id"])

    def other_report():
        if other_auth == "share":
            return use_share(REPORT, token)
        return APIClient().post(
            f"/api/v1/public/store-orders/{checkout['id']}/report-transfer",
            {"access_token": checkout["guest_access_token"]},
            format="json",
        )

    first, second = run_in_lock_order(
        partial(use_share, REPORT, token), other_report, left_first=True, lock_model=StoreOrder
    )
    first, second = first.result(), second.result()
    assert first.status_code == second.status_code == 200
    left, right = first.json()["data"], second.json()["data"]
    assert left["status"] == right["status"] == "payment_review"
    assert left["transfer_reported_at"] == right["transfer_reported_at"]
    assert left["expires_at"] == right["expires_at"]
    order = StoreOrder.objects.get(pk=checkout["id"])
    assert order.transfer_reported_at.isoformat() == left["transfer_reported_at"]
    assert order.expires_at.isoformat() == left["expires_at"]


@pytest.mark.parametrize("admin_first", [False, True])
@pytest.mark.parametrize("source", ["public", "admin_managed", "admin_recorded"])
def test_share_report_races_with_admin_cancel(
    admin, store_product, payment_settings, request, admin_first, source
):
    if source == "public":
        checkout = request.getfixturevalue("checkout")
        assert approve(admin, checkout).status_code == 200
    else:
        body = unified_body(store_product, managed=source == "admin_managed")
        created = admin.post(ORDERS, confirm(admin, body), format="json")
        assert created.status_code == 201, created.data
        checkout = created.data["data"]
    token = share(admin, checkout["id"])
    cancel, report = run_in_lock_order(
        partial(act, admin, checkout, "cancel", reason="Customer request"),
        partial(use_share, REPORT, token),
        left_first=admin_first,
        lock_model=StoreOrder,
    )
    cancelled, reported = cancel.result(), report.result()
    assert cancelled.status_code == 200, cancelled.json()
    if admin_first:
        assert reported.status_code == 409
    else:
        assert reported.status_code in {200, 409}
    detail = use_share(LOOKUP, token).json()["data"]
    assert detail["status"] == "cancelled"
    assert detail["refund_status"] == "pending"
    assert detail["expires_at"] is None
    movement_count = int(source != "admin_recorded")
    assert StoreStockMovement.objects.filter(kind="sale").count() == movement_count
    assert StoreStockMovement.objects.filter(kind="restock").count() == movement_count
    if reported.status_code == 409:
        assert reported.json() == {"errors": [{"code": "store_order_state_conflict"}]}
        assert detail["transfer_reported_at"] is None
    else:
        stamp = reported.json()["data"]["transfer_reported_at"]
        assert stamp and detail["transfer_reported_at"] == stamp


@pytest.mark.parametrize("worker_first", [False, True])
def test_due_share_report_races_with_expiration(admin, checkout, worker_first, monkeypatch):
    assert approve(admin, checkout).status_code == 200
    token = share(admin, checkout["id"])
    deadline = StoreOrder.objects.get(pk=checkout["id"]).expires_at
    monkeypatch.setattr(timezone, "now", lambda: deadline)
    expire, report = run_in_lock_order(
        partial(expire_order_if_needed, checkout["id"]),
        partial(use_share, REPORT, token),
        left_first=worker_first,
        lock_model=StoreOrder,
    )
    _, worker_expired = expire.result()
    response = report.result()
    assert worker_expired is worker_first
    assert response.status_code == 409
    code = "store_order_state_conflict" if worker_first else "store_order_expired"
    assert response.json() == {"errors": [{"code": code}]}
    data = use_share(LOOKUP, token).json()["data"]
    assert data["status"] == "cancelled"
    assert data["transfer_reported_at"] is None
