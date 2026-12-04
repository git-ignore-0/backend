from copy import copy, deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import (
    ShippingAddress,
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreQuotaReservation,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockReservation,
)
from commerce.store_delivery import VIETNAM
from content.models import AdminCreationReceipt
from identity.models import AccountStatus, User
from memberships.models import (
    CouponUsage,
    CSASelection,
    CSAStockHold,
    MembershipUsageOrder,
)
from referrals.models import PointTransaction, StoreReferralReward
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import act, approve
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

ORDERS = "/api/v1/admin/store-orders"
QUOTE = f"{ORDERS}/quote"


@pytest.fixture
def buyer(supported_area):
    user = User.objects.create_user(
        email="buyer@example.com",
        name="Người nhận",
        login_phone_number="0901234567",
        status=AccountStatus.ACTIVE,
    )
    ShippingAddress.objects.create(
        user=user,
        province_code=supported_area.province_code,
        ward_code=supported_area.ward_code,
        address="12 Nguyễn Huệ",
        recipient_name="Tên cũ",
        phone_number="+84999999999",
    )
    return user


def order_body(product, *, kind="new", buyer=None, quantity=2):
    today = timezone.now().astimezone(VIETNAM).date()
    body = {
        "kind": kind,
        "delivery_date": (today - timedelta(days=int(kind == "historical"))).isoformat(),
        "lines": [{"product_id": str(product.pk), "quantity": quantity}],
    }
    if buyer:
        body["buyer_user_id"] = str(buyer.pk)
    else:
        body["guest"] = guest_payload(product)["guest"]
    if kind == "historical":
        body["lines"][0]["unit_price_vnd"] = "34000"
        body["shipping_fee_vnd"] = "7000"
    return body


def quote_body(admin, body, *, code=200):
    response = admin.post(QUOTE, body, format="json")
    assert response.status_code == code, response.content
    return response.data


def confirm(admin, body):
    quote = quote_body(admin, body)["data"]
    return {**body, "confirmation": quote["confirmation"], "idempotency_key": str(uuid4())}


@pytest.mark.parametrize("kind", ["new", "historical"])
@pytest.mark.parametrize("registered", [True, False])
def test_creation_matrix(admin, buyer, store_product, payment_settings, kind, registered):
    body = order_body(store_product, kind=kind, buyer=buyer if registered else None)
    payload = confirm(admin, body)
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()
    response = admin.post(ORDERS, payload, format="json")
    assert response.status_code == 201, response.data
    data = response.data["data"]
    saved = StoreOrder.objects.get(pk=data["id"])
    line = saved.lines.get()
    assert saved.buyer_user_id == (buyer.pk if registered else None)
    assert saved.recipient_name_snapshot == ("Người nhận" if registered else "Nguyễn Văn An")
    assert saved.phone_e164_snapshot == "+84901234567"
    assert saved.refund_status is None
    assert data["payment"] is None
    assert "guest_access_token" not in data
    assert data["creation"] == {
        "origin": "admin_historical" if kind == "historical" else "admin",
        "actor_id": str(AdminCreationReceipt.objects.get().actor_id),
    }
    assert response.data["meta"] == {
        "idempotent_replay": False,
        "action_receipt": {
            "action": "create_store_order",
            "resource_id": data["id"],
            "idempotency_key": payload["idempotency_key"],
        },
    }
    if kind == "historical":
        assert saved.status == "delivered"
        assert saved.payment_status == "received"
        assert (line.unit_price_vnd_snapshot, saved.shipping_fee_vnd, saved.total_vnd) == (
            34_000,
            7_000,
            75_000,
        )
        assert saved.created_at.astimezone(VIETNAM).date() > saved.delivery_date
        assert all(
            value is None
            for value in (
                saved.approved_at,
                saved.delivered_at,
                saved.payment_received_at,
                saved.transfer_reported_at,
                saved.transfer_content,
                saved.expires_at,
            )
        )
        assert data["allocation_suggestion"] == data["allocations"] == []
        assert data["source_inventory"] == {
            "refresh_required_before_approve": False,
            "lines": [
                {
                    "line_id": str(line.pk),
                    "product_id": str(line.product_id),
                    "required_quantity": 2,
                    "assigned_farm_id": None,
                    "suggested_farm_id": None,
                    "farms": [],
                }
            ],
            "candidates": [],
            "product_reservations": [],
        }
        assert not StoreStockReservation.objects.exists()
    else:
        assert saved.status == "pending_review"
        assert saved.workflow_version == 2
        assert saved.payment_status == "unconfirmed"
        assert saved.expires_at is None
        assert (line.unit_price_vnd_snapshot, saved.shipping_fee_vnd, saved.total_vnd) == (
            45_000,
            30_000,
            120_000,
        )
        assert StoreStockReservation.objects.get(line=line).quantity == 2
    for model in (
        StoreStockAllocation,
        StoreStockMovement,
        StoreOrderAction,
        StoreQuotaReservation,
        CouponUsage,
        StoreReferralReward,
        PointTransaction,
        CSASelection,
        CSAStockHold,
        MembershipUsageOrder,
    ):
        assert not model.objects.exists()
    assert admin.get(ORDERS).data["data"][0]["creation"] == data["creation"]
    with CaptureQueriesContext(connection) as queries:
        detail = admin.get(f"{ORDERS}/{saved.pk}")
    assert detail.status_code == 200
    assert detail.data["data"]["creation"] == data["creation"]
    if kind == "historical":
        assert not any(
            name in query["sql"].lower()
            for query in queries
            for name in ("farmproduct", "stockreservation", "stockallocation", "stockmovement")
        )
    viewer = APIClient()
    if registered:
        viewer.force_authenticate(buyer, token=SimpleNamespace(scope="profile email"))
        history = viewer.get("/api/v1/store-orders").data["data"]
        assert history[0]["id"] == data["id"]
        assert history[0].get("is_historical") is (True if kind == "historical" else None)
        public = viewer.get(f"/api/v1/store-orders/{saved.pk}")
    else:
        assert viewer.get(f"/api/v1/public/store-orders/{saved.pk}").status_code == 404
        public = viewer.post(
            "/api/v1/public/store-order-lookups",
            {"reference_code": data["reference_code"], "phone_number": "0901234567"},
            format="json",
        )
        current = viewer.get("/api/v1/public/store-order-lookups/current")
        assert current.status_code == 200
        assert current.data["data"].get("is_historical") is (True if kind == "historical" else None)
    assert public.status_code == 200
    projected = public.data["data"]
    assert projected["id"] == data["id"]
    assert "creation" not in projected
    assert "admin_creation_receipt" not in projected
    assert "guest_access_token" not in projected
    if kind == "historical":
        assert projected["is_historical"] is True
        assert projected["status"] == "delivered"
        assert projected["payment_status"] == "received"
        assert projected["delivery_date"] == body["delivery_date"]
        assert projected["created_at"] == saved.created_at.isoformat()
        assert projected["delivered_at"] is projected["payment_received_at"] is None
    else:
        assert "is_historical" not in projected


def test_replay_recovery_and_identity_scope(admin, buyer, store_product, payment_settings):
    body = order_body(store_product)
    first_payload = confirm(admin, body)
    first = admin.post(ORDERS, first_payload, format="json")
    assert first.status_code == 201
    original = first.data["data"]
    assert approve(admin, original).status_code == 200
    key = first_payload["idempotency_key"]
    recovered = admin.get(ORDERS, {"creation_key": key})
    assert recovered.status_code == 200
    assert recovered.data["meta"]["action_receipt"] == first.data["meta"]["action_receipt"]
    assert recovered.data["data"]["status"] == "payment_pending"
    replay = admin.post(ORDERS, first_payload, format="json")
    assert replay.status_code == 200
    assert replay.data["meta"]["idempotent_replay"] is True
    assert replay.data["data"]["id"] == original["id"]
    assert StoreStockReservation.objects.count() == 1
    changed = deepcopy(first_payload)
    changed["lines"][0]["quantity"] = 1
    conflict = admin.post(ORDERS, changed, format="json")
    assert conflict.status_code == 409
    assert conflict.data["errors"][0]["code"] == "store_idempotency_conflict"

    other_admin = APIClient()
    buyer.groups.add(Group.objects.get(name="website_admin"))
    other_admin.force_authenticate(buyer, token=SimpleNamespace(scope="content:manage"))
    assert other_admin.get(ORDERS, {"creation_key": key}).status_code == 404
    assert other_admin.post(ORDERS, first_payload, format="json").status_code == 409
    public = APIClient().post(
        "/api/v1/public/store-checkouts",
        guest_payload(store_product, idempotency_key=key, expected_available=8),
        format="json",
    )
    assert public.status_code == 201
    assert public.data["data"]["id"] != original["id"]


@pytest.mark.parametrize("kind", ["new", "historical"])
def test_changed_contact_requires_fresh_confirmation(
    admin, buyer, store_product, payment_settings, kind
):
    body = order_body(store_product, kind=kind, buyer=buyer)
    payload = confirm(admin, body)
    User.objects.filter(pk=buyer.pk).update(name="Người nhận mới")
    response = admin.post(ORDERS, payload, format="json")
    assert response.status_code == 409
    assert response.data["errors"][0]["code"] == "store_requote_required"
    assert not AdminCreationReceipt.objects.exists()
    assert not StoreOrder.objects.exists()


def test_historical_uses_catalog_history_without_shipping_or_payment_settings(
    admin,
    store_product,
    supported_area,
):
    store_product.status = "discontinued"
    store_product.is_published = False
    store_product.is_active = False
    store_product.save(update_fields=["status", "is_published", "is_active"])
    supported_area.delete()
    body = order_body(store_product, kind="historical", quantity=999)
    body["shipping_fee_vnd"] = body["lines"][0]["unit_price_vnd"] = "0"
    response = admin.post(ORDERS, confirm(admin, body), format="json")
    assert response.status_code == 201, response.data
    data = response.data["data"]
    assert data["total_vnd"] == "0"
    assert data["payment_status"] == "not_required"
    assert data["payment"] is None
    assert quote_body(admin, order_body(store_product), code=400)["errors"][0]["code"] == (
        "store_product_changed"
    )


@pytest.mark.parametrize(
    ("action", "extra"),
    [
        ("cancel", {"reason": "Kiểm tra"}),
        ("deliver", {}),
        ("record-payment", {}),
        ("refund", {"amount_vnd": 75000, "note": "Kiểm tra"}),
        ("close-refund-request", {"reason": "Kiểm tra"}),
        ("restock", {"allocations": [{"allocation_id": str(uuid4()), "quantity": 1}]}),
        ("approve", {"sources": [{"line_id": str(uuid4()), "farm_id": str(uuid4())}]}),
    ],
)
def test_historical_is_terminal(admin, store_product, action, extra):
    body = order_body(store_product, kind="historical")
    order = admin.post(ORDERS, confirm(admin, body), format="json").data["data"]
    assert act(admin, order, action, **extra).status_code == 409
    assert not StoreOrderAction.objects.exists()


@pytest.mark.parametrize(
    ("now", "kind", "delivery", "valid"),
    [
        (datetime(2026, 12, 31, 16, 59, tzinfo=UTC), "historical", "2026-12-30", True),
        (datetime(2026, 12, 31, 16, 59, tzinfo=UTC), "historical", "2026-12-31", False),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "historical", "2026-12-31", True),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "historical", "2027-01-02", False),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "new", "2026-12-31", False),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "new", "2027-01-01", True),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "new", "2027-01-02", True),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "new", "2027-01-08", True),
        (datetime(2026, 12, 31, 17, 0, tzinfo=UTC), "new", "2027-01-09", False),
        (datetime(2026, 4, 30, 17, 0, tzinfo=UTC), "historical", "2026-04-30", True),
        (datetime(2026, 4, 30, 17, 0, tzinfo=UTC), "historical", "2026-04-31", False),
    ],
)
def test_vietnam_date_boundary(admin, store_product, monkeypatch, now, kind, delivery, valid):
    batch = store_product.farm_offers.get().stock_batches.get()
    type(batch).objects.filter(pk=batch.pk).update(
        start_date=now.date() - timedelta(days=2), end_date=now.date() + timedelta(days=10)
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    body = order_body(store_product, kind=kind)
    body["delivery_date"] = delivery
    quote_body(admin, body, code=200 if valid else 400)


def test_quote_create_and_recovery_require_admin_scope_and_group(
    admin,
    active_user,
    buyer,
    store_product,
):
    body = order_body(store_product)
    for user, scope in [(None, ""), (active_user, "profile email"), (buyer, "content:manage")]:
        client = APIClient()
        if user:
            client.force_authenticate(user, token=SimpleNamespace(scope=scope))
        assert client.post(QUOTE, body, format="json").status_code in {401, 403}
        assert client.post(ORDERS, body, format="json").status_code in {401, 403}
        assert client.get(ORDERS, {"creation_key": str(uuid4())}).status_code in {401, 403}

    assert admin.get(f"{ORDERS}?creation_key={uuid4()}&creation_key={uuid4()}").status_code == 400
    assert (
        admin.get(ORDERS, {"creation_key": str(uuid4()), "status": "delivered"}).status_code == 400
    )
    create = {**body, "actor_id": str(buyer.pk)}
    assert admin.post(ORDERS, create, format="json").status_code == 400


def test_admin_fields_rejected_at_public_checkout_boundary(store_product, payment_settings):
    response = APIClient().post(
        "/api/v1/public/store-checkouts",
        {**guest_payload(store_product), "kind": "new", "buyer_user_id": str(uuid4())},
        format="json",
    )
    assert response.status_code == 400
    assert "kind" in response.data and "buyer_user_id" in response.data
    assert not StoreOrder.objects.exists()


@pytest.mark.parametrize(
    ("change", "code", "field"),
    [
        ({"guest": None}, 400, "guest"),
        ({"guest": {}}, 400, "guest"),
        ({"guest": {"phone_number": "wrong"}}, 400, "guest"),
        ({"guest": {"ward_code": "00000"}}, 400, "guest"),
        ({"buyer_user_id": str(uuid4())}, 400, "non_field_errors"),
        ({"lines": []}, 400, "lines"),
        ({"lines": [{"quantity": 0}]}, 400, "lines"),
        ({"lines": [{"quantity": -1}]}, 400, "lines"),
        ({"lines": [{"quantity": 1.5}]}, 400, "lines"),
        ({"lines": [{"quantity": 1.0}]}, 400, "lines"),
        ({"lines": [{"quantity": "2"}]}, 400, "lines"),
        ({"lines": [{"quantity": 1000}]}, 400, "lines"),
        ({"lines": [{"farm_id": str(uuid4())}]}, 400, "lines"),
        ({"lines": [{"use_quota": False}]}, 400, "lines"),
        ({"lines": [{"unit_price_vnd": "1"}]}, 400, "lines"),
        ({"shipping_fee_vnd": "0"}, 400, "shipping_fee_vnd"),
        ({"voucher": "token"}, 400, "voucher"),
        ({"status": "delivered"}, 400, "status"),
        ({"buyer_user_id": None}, 400, "buyer_user_id"),
    ],
)
def test_strict_quote_body(admin, store_product, change, code, field):
    body = order_body(store_product)
    updates = deepcopy(change)
    if updates.get("lines"):
        updates["lines"] = [{**body["lines"][0], **updates["lines"][0]}]
    if isinstance(updates.get("guest"), dict) and updates["guest"]:
        updates["guest"] = {**body["guest"], **updates["guest"]}
    error = quote_body(admin, {**body, **updates}, code=code)
    assert field in error


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("unit_price_vnd", -1),
        ("unit_price_vnd", "1.2"),
        ("unit_price_vnd", 1.0),
        ("unit_price_vnd", "9007199254740992"),
        ("shipping_fee_vnd", "1e3"),
        ("shipping_fee_vnd", "9007199254740992"),
        ("shipping_fee_vnd", None),
    ],
)
def test_historical_money_fields(admin, store_product, field, value):
    body = order_body(store_product, kind="historical")
    target = body if field == "shipping_fee_vnd" else body["lines"][0]
    target[field] = value
    quote_body(admin, body, code=400)


def test_historical_total_overflow_and_maximum(admin, store_product):
    body = order_body(store_product, kind="historical", quantity=1)
    body["lines"][0]["unit_price_vnd"] = "9007199254740991"
    too_large = quote_body(admin, body, code=400)
    assert too_large["errors"][0]["code"] == "store_order_amount_out_of_range"
    body["shipping_fee_vnd"] = "0"
    response = admin.post(ORDERS, confirm(admin, body), format="json")
    assert response.status_code == 201, response.data
    assert response.data["data"]["total_vnd"] == "9007199254740991"


@pytest.mark.parametrize(
    ("condition", "code", "error"),
    [
        ("removed", 404, "store_buyer_not_found"),
        ("ineligible", 400, "store_buyer_ineligible"),
        ("missing_address", 400, "store_shipping_address_required"),
        ("invalid_contact", 400, "store_shipping_address_required"),
    ],
)
def test_system_buyer_eligibility(admin, buyer, store_product, condition, code, error):
    body = order_body(store_product, buyer=buyer)
    if condition == "removed":
        body["buyer_user_id"] = str(uuid4())
    elif condition == "ineligible":
        User.objects.filter(pk=buyer.pk).update(status=AccountStatus.SUSPENDED, is_active=False)
    elif condition == "missing_address":
        ShippingAddress.objects.filter(user=buyer).delete()
    else:
        User.objects.filter(pk=buyer.pk).update(login_phone_number=None)
    assert quote_body(admin, body, code=code)["errors"][0]["code"] == error


@pytest.mark.parametrize("kind", ["new", "historical"])
def test_user_address_cannot_be_overridden(admin, buyer, store_product, kind):
    body = order_body(store_product, buyer=buyer, kind=kind)
    body["guest"] = guest_payload(store_product)["guest"]
    quote_body(admin, body, code=400)
    del body["guest"]
    body["shipping_address"] = {"address": "Khác"}
    assert "shipping_address" in quote_body(admin, body, code=400)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("duplicate", "store_duplicate_product"),
        ("missing", "store_product_changed"),
        ("draft", "store_product_changed"),
        ("category_disabled", "store_product_changed"),
    ],
)
def test_catalog_eligibility(admin, store_product, change, error):
    body = order_body(store_product, kind="historical" if change == "draft" else "new")
    if change == "duplicate":
        body["lines"] *= 2
    elif change == "missing":
        body["lines"][0]["product_id"] = str(uuid4())
    elif change == "draft":
        type(store_product).objects.filter(pk=store_product.pk).update(
            status="draft", is_published=False
        )
    else:
        type(store_product.category).objects.filter(pk=store_product.category_id).update(
            is_active=False
        )
    expected = {"code": error}
    if change != "duplicate":
        missing_id = str(uuid4())
        body["lines"].append({**body["lines"][0], "product_id": missing_id})
        expected["context"] = {"product_ids": [body["lines"][0]["product_id"], missing_id]}
    assert quote_body(admin, body, code=400)["errors"] == [expected]


@pytest.mark.parametrize("kind", ["new", "historical"])
def test_create_identifies_the_product_that_became_ineligible(
    admin, store_product, payment_settings, kind
):
    payload = confirm(admin, order_body(store_product, kind=kind))
    type(store_product).objects.filter(pk=store_product.pk).update(
        status="draft", is_published=False
    )

    response = admin.post(ORDERS, payload, format="json")

    assert response.status_code == 400
    assert response.data["errors"] == [
        {
            "code": "store_product_changed",
            "context": {"product_ids": [str(store_product.pk)]},
        }
    ]
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()


@pytest.mark.parametrize("change", ["price", "availability", "shipping", "address", "eligibility"])
def test_new_order_rechecks_before_write(
    admin,
    buyer,
    store_product,
    payment_settings,
    supported_area,
    change,
):
    body = order_body(store_product, buyer=buyer)
    payload = confirm(admin, body)
    if change == "price":
        type(store_product).objects.filter(pk=store_product.pk).update(retail_price_vnd=47_000)
    elif change == "availability":
        store_product.farm_offers.get().stock_batches.update(quantity_units=8)
    elif change == "shipping":
        type(supported_area).objects.filter(pk=supported_area.pk).update(shipping_fee_vnd=40_000)
    elif change == "address":
        ShippingAddress.objects.filter(user=buyer).update(address="Địa chỉ mới")
    else:
        User.objects.filter(pk=buyer.pk).update(status=AccountStatus.SUSPENDED, is_active=False)
    response = admin.post(ORDERS, payload, format="json")
    if change == "eligibility":
        assert response.status_code == 400
        assert response.data["errors"][0]["code"] == "store_buyer_ineligible"
    else:
        assert response.status_code == 409
        assert response.data["errors"][0]["code"] == "store_requote_required"
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()
    assert not StoreStockReservation.objects.exists()


def test_insufficient_stock_is_rejected_by_quote_and_submit(admin, store_product, payment_settings):
    body = order_body(store_product, quantity=8)
    payload = confirm(admin, body)
    store_product.farm_offers.get().stock_batches.update(quantity_units=5)
    assert quote_body(admin, body, code=409)["errors"][0]["code"] == "store_stock_changed"
    response = admin.post(ORDERS, payload, format="json")
    assert response.status_code == 409
    assert response.data["errors"][0]["code"] == "store_stock_changed"
    assert not AdminCreationReceipt.objects.exists()
    assert not StoreOrder.objects.exists()


@pytest.mark.parametrize("kind", ["new", "historical"])
def test_order_lines_reservations_and_receipt_rollback_together(
    admin,
    store_product,
    payment_settings,
    monkeypatch,
    kind,
):
    payload = confirm(admin, order_body(store_product, kind=kind))
    if kind == "historical":
        manager = StoreOrderLine.objects
        method = "bulk_create"
    else:
        manager = StoreStockReservation.objects
        method = "create"
    write = getattr(manager, method)

    def write_then_fail(*args, **kwargs):
        write(*args, **kwargs)
        assert StoreOrder.objects.count() == 1
        assert StoreOrderLine.objects.count() == 1
        raise RuntimeError("write failed before commit")

    with monkeypatch.context() as patch:
        patch.setattr(manager, method, write_then_fail)
        with pytest.raises(RuntimeError, match="write failed before commit"):
            admin.post(ORDERS, payload, format="json")
    for model in (StoreOrder, StoreOrderLine, StoreStockReservation, AdminCreationReceipt):
        assert not model.objects.exists()
    assert admin.get(ORDERS, {"creation_key": payload["idempotency_key"]}).status_code == 404
    assert admin.post(ORDERS, payload, format="json").status_code == 201


def test_recovery_after_response_failure(admin, store_product, payment_settings, monkeypatch):
    from commerce import store_views

    payload = confirm(admin, order_body(store_product))

    def fail_response(*args, **kwargs):
        raise RuntimeError("response lost after write")

    with monkeypatch.context() as patch:
        patch.setattr(store_views, "store_creation_response", fail_response)
        with pytest.raises(RuntimeError, match="response lost after write"):
            admin.post(ORDERS, payload, format="json")
    recovery = admin.get(ORDERS, {"creation_key": payload["idempotency_key"]})
    assert recovery.status_code == 200
    assert recovery.data["meta"]["action_receipt"]["resource_id"] == str(
        StoreOrder.objects.get().pk
    )
    assert StoreStockReservation.objects.count() == 1


@pytest.mark.parametrize("operation", ["cancel", "expiry", "deliver"])
def test_admin_new_order_uses_standard_lifecycle(admin, store_product, payment_settings, operation):
    payload = confirm(admin, order_body(store_product))
    order = admin.post(ORDERS, payload, format="json").data["data"]
    if operation == "cancel":
        assert act(admin, order, "cancel", reason="Kiểm tra").status_code == 200
    elif operation == "expiry":
        StoreOrder.objects.filter(pk=order["id"]).update(expires_at=timezone.now())
        detail = admin.get(f"{ORDERS}/{order['id']}")
        assert detail.data["data"]["status"] == "pending_review"
        assert detail.data["data"]["expires_at"] is None
    else:
        saved = StoreOrder.objects.get(pk=order["id"])
        line = saved.lines.get()
        farm = store_product.farm_offers.get().farm
        approval = act(
            admin, order, "approve", sources=[{"line_id": str(line.pk), "farm_id": str(farm.pk)}]
        )
        assert approval.status_code == 200, approval.data
        assert StoreStockMovement.objects.get().quantity == 2
        assert act(admin, order, "record-payment").status_code == 200
        assert act(admin, order, "deliver").status_code == 200
        assert StoreOrder.objects.get().status == "delivered"
    assert (StoreStockReservation.objects.get().released_at is None) == (operation == "expiry")


@pytest.mark.parametrize("legacy", [True, False])
def test_unmanaged_quote_product_queries_are_batched(admin, store_product, legacy):
    product_model = type(store_product)
    more = product_model.objects.bulk_create(
        [
            product_model(
                category=store_product.category,
                sku=f"SAMPLE-{index}",
                slug=f"sample-{index}",
                unit_size=1,
                unit_label_vi="kg",
                unit_label_en="kg",
                retail_price_vnd=1,
                status="active",
                is_published=True,
            )
            for index in range(49)
        ]
    )
    body = (
        order_body(store_product, kind="historical")
        if legacy
        else unified_body(store_product, managed=False)
    )
    with CaptureQueriesContext(connection) as single:
        quote_body(admin, body)
    body["lines"].extend(
        {"product_id": str(product.pk), "quantity": 1, "unit_price_vnd": "1"} for product in more
    )
    with CaptureQueriesContext(connection) as batch:
        response = quote_body(admin, body)
    assert len(response["data"]["lines"]) == 50
    assert len(batch) == len(single)
    assert not any(
        "farms_farm" in query["sql"].lower() or "stockreservation" in query["sql"].lower()
        for query in batch
    )


def test_registered_buyer_cannot_mutate_historical_order(admin, buyer, store_product):
    payload = confirm(admin, order_body(store_product, kind="historical", buyer=buyer))
    order = admin.post(ORDERS, payload, format="json").data["data"]
    client = APIClient()
    client.force_authenticate(buyer, token=SimpleNamespace(scope="profile email"))
    for action in ("report-transfer", "cancel", "request-refund"):
        body = {} if action == "report-transfer" else {"idempotency_key": str(uuid4())}
        response = client.post(
            f"/api/v1/public/store-orders/{order['id']}/{action}", body, format="json"
        )
        assert response.status_code == 409
    assert not StoreOrderAction.objects.exists()


@pytest.mark.parametrize("kind", ["new", "historical"])
def test_quote_binds_the_current_order_line_snapshot(admin, store_product, payment_settings, kind):
    body = {**order_body(store_product, kind=kind), "include_line_snapshot": True}
    quoted = quote_body(admin, body)["data"]
    line = quoted["lines"][0]
    assert line["name"] == store_product.translations.get(locale="vi").name
    assert line["sku"] == store_product.sku
    assert line["unit_size"] == "1.000"
    assert line["unit_label"] == store_product.unit_label_vi

    store_product.translations.filter(locale="vi").update(name="Tên mới")
    response = admin.post(
        ORDERS,
        {**body, "confirmation": quoted["confirmation"], "idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 409
    assert response.data["errors"][0]["code"] == "store_requote_required"


def test_quote_preserves_the_original_line_contract_without_opt_in(
    admin, store_product, payment_settings
):
    body = order_body(store_product)
    quoted = quote_body(admin, body)["data"]
    assert set(quoted["lines"][0]) == {
        "product_id",
        "quantity",
        "unit_price_vnd",
        "subtotal_vnd",
        "available_quantity",
    }
    response = admin.post(
        ORDERS,
        {**body, "confirmation": quoted["confirmation"], "idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 201, response.content


@pytest.mark.parametrize("create_first", [True, False])
def test_close_creation_returns_the_durable_result_and_fences_a_late_write(
    admin,
    store_product,
    payment_settings,
    create_first,
):
    payload = confirm(admin, order_body(store_product))
    key = payload["idempotency_key"]
    original = admin.post(ORDERS, payload, format="json") if create_first else None
    response = admin.post(f"{ORDERS}/close-creation", {"idempotency_key": key}, format="json")
    assert response.status_code == 200, response.content
    expected = str(StoreOrder.objects.get().pk) if create_first else None
    assert response.data["meta"]["action_receipt"] == {
        "action": "create_store_order",
        "idempotency_key": key,
        "resource_id": expected,
    }
    recovery = admin.get(ORDERS, {"creation_key": key})
    assert recovery.status_code == 200
    assert recovery.data["meta"]["action_receipt"] == response.data["meta"]["action_receipt"]
    replay = admin.post(ORDERS, payload, format="json")
    if original is None:
        assert response.data["data"] == {"closed": True}
        assert replay.status_code == 409
        assert replay.data["errors"][0]["code"] == "store_creation_closed"
        assert StoreOrder.objects.count() == 0
    else:
        assert replay.status_code == 200
        assert replay.data["data"]["id"] == original.data["data"]["id"]
        assert StoreOrder.objects.count() == 1
    assert AdminCreationReceipt.objects.count() == 1


def unified_body(product, *, status="payment_pending", managed=True, buyer=None):
    body = order_body(product, buyer=buyer)
    body.pop("kind")
    ordered_at = timezone.now() - timedelta(days=2)
    body.update(
        ordered_at=ordered_at.isoformat(),
        delivery_date=ordered_at.astimezone(VIETNAM).date().isoformat(),
        initial_status=status,
        inventory_managed=managed,
        shipping_fee_vnd=0,
    )
    body["lines"][0]["unit_price_vnd"] = 15000
    if managed:
        body["lines"][0]["farm_id"] = str(product.farm_offers.get().farm_id)
    return body


@pytest.mark.parametrize("initial_status", ["payment_pending", "pending_delivery", "delivered"])
@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("registered", [True, False])
def test_unified_creation_matrix(
    admin, buyer, store_product, payment_settings, initial_status, managed, registered
):
    body = unified_body(
        store_product, status=initial_status, managed=managed, buyer=buyer if registered else None
    )
    payload = confirm(admin, body)
    assert not AdminCreationReceipt.objects.exists()
    assert not StoreStockMovement.objects.exists()
    response = admin.post(ORDERS, payload, format="json")
    assert response.status_code == 201, response.data
    data = response.data["data"]
    order = StoreOrder.objects.get()
    line = order.lines.get()
    receipt = AdminCreationReceipt.objects.get()
    assert order.status == initial_status
    assert order.payment_status == (
        "unconfirmed" if initial_status == "payment_pending" else "received"
    )
    assert order.ordered_at == datetime.fromisoformat(body["ordered_at"])
    assert order.created_at > order.ordered_at
    assert order.delivery_date.isoformat() == body["delivery_date"]
    assert data["creation"]["origin"] == "admin"
    assert data["inventory_managed"] is managed
    assert order.buyer_user_id == (buyer.pk if registered else None)
    assert order.approved_at >= order.created_at
    assert order.approved_by_id == receipt.actor_id
    assert order.transfer_reported_at is None
    assert order.expires_at is None
    assert order.total_vnd == line.cash_subtotal_vnd == 30000
    assert line.unit_price_vnd_snapshot == 15000
    assert order.admin_creation_receipt_id == receipt.pk
    assert receipt.resource_id == order.pk
    expected_actions = {"approve"}
    if initial_status != "payment_pending":
        expected_actions.add("record_payment")
        assert order.payment_received_by_id == receipt.actor_id
        assert order.payment_received_at >= order.approved_at
    else:
        assert order.payment_received_at is None
    if initial_status == "delivered":
        expected_actions.add("deliver")
        assert order.delivered_by_id == receipt.actor_id
        assert order.delivered_at >= order.payment_received_at
    else:
        assert order.delivered_at is None
    assert set(StoreOrderAction.objects.values_list("action", flat=True)) == expected_actions
    assert (
        StoreStockMovement.objects.count() == StoreStockAllocation.objects.count() == int(managed)
    )
    assert not StoreStockReservation.objects.filter(released_at__isnull=True).exists()
    assert admin.post(ORDERS, payload, format="json").status_code == 200
    assert StoreStockMovement.objects.count() == int(managed)


@pytest.mark.parametrize(
    ("patch", "error"),
    [
        ({"ordered_at": "2026-12-04T08:01:00+07:00"}, "store_ordered_at_in_future"),
        ({"ordered_at": "2026-12-05T07:00:00+07:00"}, "store_ordered_at_in_future"),
        ({"ordered_at": "2026-12-04T07:00:00"}, "ordered_at"),
        ({"ordered_at": "not a date"}, "ordered_at"),
        ({"ordered_at": "2026-12-02T18:00:00+00:60"}, "ordered_at"),
        ({"delivery_date": "2026-12-02"}, "store_delivery_date_invalid"),
        (
            {"delivery_date": "2026-12-05", "initial_status": "delivered"},
            "store_delivery_date_invalid",
        ),
        ({"delivery_date": "2026-12-05"}, None),
        ({"delivery_date": "2026-12-04"}, None),
        ({"delivery_date": "2026-12-03"}, None),
        ({"initial_status": "delivered"}, None),
        ({"initial_status": "payment_review"}, "initial_status"),
        ({"inventory_managed": "false"}, "inventory_managed"),
        ({"kind": "new"}, "kind"),
    ],
)
def test_unified_date_and_policy_validation(
    admin, store_product, payment_settings, monkeypatch, patch, error
):
    now = datetime(2026, 12, 4, 1, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    body = unified_body(store_product, managed=False)
    # December 2 UTC is already December 3 in Vietnam.
    body.update(ordered_at="2026-12-02T18:00:00Z", delivery_date="2026-12-03")
    if error is None:
        body.update(patch)
        saved = admin.post(ORDERS, confirm(admin, body), format="json")
        assert saved.status_code == 201, saved.data
        assert saved.data["data"]["delivery_date"] == body["delivery_date"]
    else:
        payload = {**confirm(admin, body), **patch}
        quote = quote_body(admin, {**body, **patch}, code=400)
        result = admin.post(ORDERS, payload, format="json")
        assert result.status_code == 400, result.data
        for data in [quote, result.data]:
            if error.startswith("store_"):
                assert data["errors"][0]["code"] == error
            else:
                assert error in data
        assert not AdminCreationReceipt.objects.exists()


@pytest.mark.parametrize("initial_status", ["payment_pending", "pending_delivery", "delivered"])
@pytest.mark.parametrize("managed", [True, False])
def test_unified_free_order(admin, store_product, initial_status, managed):
    body = unified_body(store_product, status=initial_status, managed=managed)
    body["lines"][0]["unit_price_vnd"] = 0
    if initial_status == "payment_pending":
        err = quote_body(admin, body, code=400)["errors"][0]
        assert err["code"] == "store_zero_total_payment_pending"
        return
    response = admin.post(ORDERS, confirm(admin, body), format="json")
    assert response.status_code == 201, response.data
    order = StoreOrder.objects.get()
    assert order.status == initial_status
    assert order.payment_status == "not_required"
    assert order.total_vnd == 0
    assert (
        order.transfer_content is order.payment_received_at is order.payment_received_by_id is None
    )
    assert response.data["data"]["payment"] is None
    assert not order.actions.filter(action="record_payment").exists()
    assert StoreStockMovement.objects.filter(kind="sale").count() == int(managed)


@pytest.mark.parametrize("value", [-1, True, "1.5", " 1", 9_007_199_254_740_992])
@pytest.mark.parametrize("field", ["unit_price_vnd", "shipping_fee_vnd"])
def test_unified_money_rejects_malformed_values(admin, store_product, field, value):
    body = unified_body(store_product, managed=False)
    target = body["lines"][0] if field == "unit_price_vnd" else body
    target[field] = value
    error = quote_body(admin, body, code=400)
    assert field in (error["lines"][0] if field == "unit_price_vnd" else error)


def test_unified_quote_uses_defaults_and_binds_catalog_snapshot(
    admin, store_product, payment_settings
):
    body = unified_body(store_product, managed=False)
    body["lines"][0].pop("unit_price_vnd")
    body.pop("shipping_fee_vnd")
    data = quote_body(admin, body)["data"]
    assert data["default_shipping_fee_vnd"] == data["shipping_fee_vnd"] == "30000"
    line = data["lines"][0]
    assert line["default_unit_price_vnd"] == line["unit_price_vnd"] == "45000"
    assert line["available_quantity"] is None and line["source_candidates"] == []
    assert data["total_vnd"] == "120000"
    payload = {**body, "confirmation": data["confirmation"], "idempotency_key": str(uuid4())}
    type(store_product).objects.filter(pk=store_product.pk).update(retail_price_vnd=45001)
    stale = admin.post(ORDERS, payload, format="json")
    assert stale.status_code == 409
    assert stale.data["errors"][0]["code"] == "store_requote_required"
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()
    posted = admin.post(ORDERS, confirm(admin, body), format="json")
    assert posted.status_code == 201, posted.data
    assert posted.data["data"]["total_vnd"] == "120002"


def test_unified_shipping_override_for_unsupported_address(admin, store_product, supported_area):
    supported_area.delete()
    body = unified_body(store_product, managed=False, status="delivered")
    assert quote_body(admin, body)["data"]["default_shipping_fee_vnd"] is None
    response = admin.post(ORDERS, confirm(admin, body), format="json")
    assert response.status_code == 201, response.data
    assert response.data["data"]["payment"] is None  # A paid order needs no bank instructions.
    body.pop("shipping_fee_vnd")
    assert quote_body(admin, body, code=400)["errors"][0]["code"] == "store_shipping_fee_required"
    managed = unified_body(store_product)
    assert (
        quote_body(admin, managed, code=400)["errors"][0]["code"]
        == "store_shipping_area_unsupported"
    )


@pytest.mark.parametrize("managed", [True, False])
def test_unified_cancellation_and_payment_report_share(
    admin, store_product, payment_settings, managed
):
    from commerce.store_orders import expire_store_orders

    body = unified_body(store_product, managed=managed)
    data = admin.post(ORDERS, confirm(admin, body), format="json").data["data"]
    order = StoreOrder.objects.get()
    StoreOrder.objects.filter(pk=order.pk).update(expires_at=timezone.now() - timedelta(days=1))
    assert expire_store_orders() == 0
    assert admin.get(ORDERS, {"status": "cancelled"}).data["meta"]["total"] == 0
    listed = admin.get(ORDERS, {"status": "payment_pending", "source": "admin"})
    assert listed.data["meta"]["total"] == 1
    assert listed.data["data"][0]["expires_at"] is None
    assert admin.get(f"{ORDERS}/{order.pk}").data["data"]["status"] == "payment_pending"
    share = admin.post(f"{ORDERS}/{order.pk}/share", {}, format="json")
    assert share.status_code in (200, 201), share.data
    token = share.data["data"]["share_token"]
    public = APIClient()
    shared = public.post(
        "/api/v1/public/store-order-shares/lookup", {"share_token": token}, format="json"
    )
    assert shared.data["data"]["payment"]["qr_payload"]["amount"] == 30000
    assert "inventory_managed" not in shared.data["data"]
    assert "creation" not in shared.data["data"]
    reported = public.post(
        "/api/v1/public/store-order-shares/report-transfer", {"share_token": token}, format="json"
    )
    assert reported.status_code == 200, reported.data
    order.refresh_from_db()
    assert order.status == "payment_review"
    assert order.expires_at is None
    assert act(admin, data, "record-payment").status_code == 200
    assert act(admin, data, "cancel", reason="Khách hủy").status_code == 200
    order.refresh_from_db()
    assert order.status == "cancelled"
    assert order.payment_status == "refund_required"
    assert StoreStockMovement.objects.filter(kind="restock").count() == int(managed)


def test_unified_missing_farm_stale_farm_and_no_stock_query(admin, store_product, payment_settings):
    body = unified_body(store_product)
    valid = confirm(admin, deepcopy(body))
    quoted_farm = body["lines"][0].pop("farm_id")
    quote = quote_body(admin, body)["data"]
    assert quote["lines"][0]["farm_id"] == quoted_farm
    missing = admin.post(
        ORDERS,
        {**body, "confirmation": quote["confirmation"], "idempotency_key": str(uuid4())},
        format="json",
    )
    assert missing.status_code == 400
    store_product.farm_offers.get().stock_batches.update(quantity_units=1)
    stale = admin.post(ORDERS, valid, format="json")
    assert stale.status_code == 409
    assert not AdminCreationReceipt.objects.exists()

    unmanaged = unified_body(store_product, managed=False)
    with CaptureQueriesContext(connection) as queries:
        payload = confirm(admin, unmanaged)
        saved = admin.post(ORDERS, payload, format="json")
    assert saved.status_code == 201, saved.data
    assert not any(
        table in query["sql"].lower()
        for query in queries
        for table in [
            "farms_farmproductstockbatch",
            "commerce_storestockreservation",
            "commerce_storestockallocation",
        ]
    )


def test_admin_nearest_deadline_lists_timed_orders_before_no_deadline(admin):
    now = timezone.now()
    deadlines = [now + timedelta(hours=2), now + timedelta(hours=1), now + timedelta(hours=1)]
    rows = [
        StoreOrder.objects.create(
            reference_code=f"DEADLINE-{index}",
            create_idempotency_key=uuid4(),
            request_fingerprint="0" * 64,
            status="payment_pending",
            expires_at=deadline,
            subtotal_vnd=100_000 + index,
            shipping_fee_vnd=0,
            total_vnd=100_000 + index,
        )
        for index, deadline in enumerate([*deadlines, None, now - timedelta(hours=1)])
    ]
    admin_order = rows[-1]
    admin_order.admin_creation_receipt = AdminCreationReceipt.objects.create(
        action="create_store_order",
        key=uuid4(),
        request_fingerprint="1" * 64,
        resource_id=admin_order.pk,
    )
    admin_order.save(update_fields=["admin_creation_receipt"])
    expected = sorted(rows[1:3], key=lambda row: row.pk) + [rows[0]]
    expected += sorted(rows[3:], key=lambda row: row.pk)

    query = {
        "sort": "deadline_asc",
        "status": "payment_pending",
        "payment_status": "unconfirmed",
        "page_size": 2,
    }
    seen = []
    for page in (1, 2, 3):
        response = admin.get(ORDERS, {**query, "page": page})
        assert response.status_code == 200, response.data
        assert response.data["meta"] == {"total": 5, "page": page, "page_size": 2}
        seen.extend(item["id"] for item in response.data["data"])
    assert seen == [str(row.pk) for row in expected]

    response = admin.get(ORDERS, {**query, "source": "admin"})
    assert response.data["meta"]["total"] == 1
    assert [item["id"] for item in response.data["data"]] == [str(admin_order.pk)]
    for sort, field, descending in (
        ("created_asc", "created_at", False),
        ("created_desc", "created_at", True),
        ("ordered_asc", "ordered_at", False),
        ("ordered_desc", "ordered_at", True),
        ("total_desc", "total_vnd", True),
    ):
        response = admin.get(ORDERS, {**query, "sort": sort, "page_size": 5})
        ordered = sorted(
            sorted(rows, key=lambda row: row.pk),
            key=lambda row: getattr(row, field),
            reverse=descending,
        )
        assert [item["id"] for item in response.data["data"]] == [str(row.pk) for row in ordered]


def test_admin_active_hold_counts_without_deadline_and_source_filters_before_pagination(
    admin, store_product, payment_settings
):
    from commerce.inventory import effective_store_stock_reservations

    public = APIClient().post(
        "/api/v1/public/store-checkouts", guest_payload(store_product), format="json"
    )
    assert public.status_code == 201, public.data
    legacy = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json")
    assert legacy.status_code == 201, legacy.data
    body = unified_body(store_product)
    quote = quote_body(admin, body)["data"]
    assert quote["lines"][0]["available_quantity"] == 6
    StoreOrder.objects.filter(pk=public.data["data"]["id"]).update(expires_at=None)
    effective = effective_store_stock_reservations(now=timezone.now())
    assert list(effective.values_list("line__order_id", flat=True)) == [
        StoreOrder.objects.get(pk=legacy.data["data"]["id"]).pk
    ]
    new = admin.post(
        ORDERS, confirm(admin, unified_body(store_product, managed=False)), format="json"
    )
    assert new.status_code == 201, new.data
    search = {"search": "0901234567", "payment_status": "unconfirmed", "page_size": 1}
    result = admin.get(ORDERS, {**search, "source": "admin", "sort": "ordered_asc"})
    assert result.data["meta"] == {"total": 2, "page": 1, "page_size": 1}
    assert result.data["data"][0]["id"] == new.data["data"]["id"]
    result = admin.get(
        ORDERS,
        {
            **search,
            "source": "admin",
            "sort": "ordered_asc",
            "page": 2,
            "status": "pending_review",
        },
    )
    assert result.data["meta"]["total"] == 1 and result.data["data"] == []
    result = admin.get(ORDERS, {**search, "source": "non_admin"})
    assert result.data["meta"]["total"] == 1
    assert result.data["data"][0]["id"] == public.data["data"]["id"]
    assert approve(admin, public.data["data"]).status_code == 200
    projected = admin.get(f"{ORDERS}/{public.data['data']['id']}").data["data"]
    assert "creation" not in projected
    assert StoreOrder.objects.get(pk=projected["id"]).expires_at is not None


@pytest.mark.parametrize("managed", [True, False])
def test_unified_backdated_delivery_referral_uses_completion_clock(
    admin, active_user, buyer, store_product, payment_settings, settings, managed
):
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=active_user.referral_account.code)
    body = unified_body(store_product, buyer=buyer, managed=managed, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150000
    payload = confirm(admin, body)
    result = admin.post(ORDERS, payload, format="json")
    assert result.status_code == 201, result.data
    order = StoreOrder.objects.get()
    assert order.ordered_at < referral.created_at < order.created_at <= order.delivered_at
    assert order.referral_rewards_eligible is managed
    if managed:
        reward = StoreReferralReward.objects.get(order=order)
        assert reward.completed_at == order.delivered_at
        assert reward.milestone == 100
    else:
        assert not StoreReferralReward.objects.exists()
    assert admin.post(ORDERS, payload, format="json").status_code == 200
    assert StoreReferralReward.objects.count() == int(managed)


def test_managed_admin_quote_keeps_the_frozen_membership_guard(
    admin, active_user, store_product, payment_settings
):
    from tests.test_store_orders import attach_active_membership

    membership = attach_active_membership(active_user, store_product)
    today = timezone.localdate()
    type(membership).objects.filter(pk=membership.pk).update(
        start_date=today - timedelta(days=30),
        end_date=today,
        extension_end_date=today + timedelta(days=10),
        current_slot=None,
        status="ended",
    )
    body = unified_body(store_product, buyer=active_user)
    assert quote_body(admin, body, code=409)["errors"][0]["code"] == "store_membership_frozen"
    recorded = unified_body(store_product, buyer=active_user, managed=False)
    assert admin.post(ORDERS, confirm(admin, recorded), format="json").status_code == 201
    assert not StoreQuotaReservation.objects.exists()


def test_unified_catalog_query_selects_one_inventory_policy(admin, store_product):
    endpoint = "/api/v1/admin/store-products"
    headers = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
    ids = {"product_ids": str(store_product.pk)}
    both = admin.get(endpoint, {**ids, "inventory_managed": "true", "order_kind": "new"}, **headers)
    assert both.status_code == 400
    managed = admin.get(endpoint, {**ids, "inventory_managed": "true"}, **headers)
    assert managed.status_code == 200, managed.data
    assert managed.data["data"][0]["available_quantity"] == 10
    recorded = admin.get(endpoint, {**ids, "inventory_managed": "false"}, **headers)
    assert recorded.status_code == 200, recorded.data
    assert "available_quantity" not in recorded.data["data"][0]


@pytest.mark.parametrize(("locale", "label"), [("vi", "Vườn cam"), ("en", "Orange Farm")])
def test_unified_quote_batches_localized_source_candidates(
    admin, store_product, payment_settings, locale, label
):
    from farms.models import Farm, FarmProduct, FarmProductStockBatch

    body = unified_body(store_product)
    body["locale"] = locale
    body["lines"][0].pop("farm_id")
    with CaptureQueriesContext(connection) as original_source:
        quote_body(admin, body)
    extra = copy(store_product)
    extra.pk, extra.sku, extra.slug = uuid4(), "CARROT", "carrot"
    extra.save(force_insert=True)
    old_farm = store_product.farm_offers.get().farm
    shared_offer = FarmProduct.objects.create(farm=old_farm, product=extra)
    today = timezone.localdate()
    FarmProductStockBatch.objects.create(
        farm_product=shared_offer,
        start_date=today,
        end_date=today,
        quantity_units=10,
    )
    farm = Farm.objects.create(name_vi="Vườn cam", name_en="Orange Farm")
    for product in (store_product, extra):
        offer = FarmProduct.objects.create(farm=farm, product=product)
        FarmProductStockBatch.objects.create(
            farm_product=offer,
            start_date=today,
            end_date=today,
            quantity_units=6,
        )
    with CaptureQueriesContext(connection) as one:
        quote_body(admin, body)
    body["lines"].append({"product_id": str(extra.pk), "quantity": 2})
    with CaptureQueriesContext(connection) as many:
        quote = quote_body(admin, body)["data"]
    assert len(original_source) == len(one) == len(many)
    farm_lookup = f"FROM {connection.ops.quote_name(Farm._meta.db_table)}"
    for queries in (original_source, one, many):
        assert sum(farm_lookup in query["sql"] for query in queries) == 1
    for line in quote["lines"]:
        sources = {source["farm_id"]: source for source in line["source_candidates"]}
        assert line["farm_id"] in sources
        assert line["available_quantity"] == 10
        assert sources[str(farm.pk)] == {
            "farm_id": str(farm.pk),
            "farm_name": label,
            "available_quantity": 6,
        }
    for line in body["lines"]:
        line["farm_id"] = str(farm.pk)
    payload = confirm(admin, body)
    # A rename is advisory and must not invalidate a signed Farm.
    Farm.objects.filter(pk=farm.pk).update(name_vi="Tên mới", name_en="New name")
    saved = admin.post(ORDERS, payload, format="json")
    assert saved.status_code == 201, saved.data
    assert set(
        StoreStockAllocation.objects.values_list("batch__farm_product__farm_id", flat=True)
    ) == {farm.pk}
    assert admin.post(ORDERS, payload, format="json").status_code == 200


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ordered_at", "0999-12-31T23:59:59Z"),
        ("ordered_at", "1000-01-01T06:59:59+07:00"),
        ("delivery_date", "0999-12-31"),
    ],
)
def test_admin_order_rejects_dates_outside_storage_range(
    admin, store_product, payment_settings, field, value
):
    body = unified_body(store_product, managed=False)
    payload = confirm(admin, body)
    quote = quote_body(admin, {**body, field: value}, code=400)
    assert field in quote
    create = admin.post(ORDERS, {**payload, field: value}, format="json")
    assert create.status_code == 400
    assert field in create.data
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()


@pytest.mark.parametrize("configuration", ["missing", "disabled", "valid"])
@pytest.mark.parametrize("initial_status", ["pending_delivery", "delivered"])
@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("registered", [True, False])
def test_initially_paid_order_is_visible_without_requiring_bank_configuration(
    admin,
    buyer,
    store_product,
    payment_settings,
    isolated_auth_rate_limits,
    configuration,
    initial_status,
    managed,
    registered,
):
    if configuration == "missing":
        payment_settings.delete()
    elif configuration == "disabled":
        payment_settings.direct_transfer_enabled = False
        payment_settings.save(update_fields=["direct_transfer_enabled"])
    body = unified_body(
        store_product,
        managed=managed,
        status=initial_status,
        buyer=buyer if registered else None,
    )
    response = admin.post(ORDERS, confirm(admin, body), format="json")
    assert response.status_code == 201, response.data
    result = response.data["data"]
    order = StoreOrder.objects.get(pk=result["id"])
    assert order.status == initial_status
    assert order.payment_status == "received"
    assert order.payment_received_at is not None
    action = order.actions.get(action="record_payment")
    assert order.payment_received_by_id == action.actor_id
    assert action.context["amount_vnd"] == order.total_vnd
    assert (order.transfer_content is not None) == (configuration == "valid")

    visitor = APIClient()
    if registered:
        visitor.force_authenticate(buyer, token=SimpleNamespace(scope="profile email"))
        visible = visitor.get(f"/api/v1/store-orders/{order.pk}")
    else:
        visible = visitor.post(
            "/api/v1/public/store-order-lookups",
            {
                "reference_code": order.reference_code,
                "phone_number": order.phone_e164_snapshot,
            },
            format="json",
        )
    assert visible.status_code == 200, visible.data
    share = admin.post(f"{ORDERS}/{order.pk}/share", {}, format="json").data["data"]
    shared = APIClient().post(
        "/api/v1/public/store-order-shares/lookup",
        {"share_token": share["share_token"]},
        format="json",
    )
    assert shared.status_code == 200, shared.data
    for projection in (
        result,
        admin.get(ORDERS).data["data"][0],
        admin.get(f"{ORDERS}/{order.pk}").data["data"],
        visible.data["data"],
        shared.data["data"],
    ):
        assert projection["payment_status"] == "received"
        assert projection["payment_received_by"] == str(action.actor_id)
        assert (projection["payment"] is not None) == (configuration == "valid")
        if configuration == "valid":
            assert projection["payment"]["qr_payload"]["amount"] == order.total_vnd

    if initial_status == "pending_delivery":
        assert act(admin, result, "cancel", reason="Customer request").status_code == 200
        order.refresh_from_db()
        assert order.payment_status == "refund_required"
        assert StoreStockMovement.objects.filter(kind="restock").count() == int(managed)
        refunded = act(admin, result, "refund", amount_vnd=order.total_vnd, note="Refund recorded")
        assert refunded.status_code == 200, refunded.data
        assert refunded.data["data"]["refund_status"] == "refunded"
        assert refunded.data["data"]["refund_amount_vnd"] == str(order.total_vnd)


@pytest.mark.parametrize("configuration", ["missing", "disabled"])
def test_positive_unpaid_checkouts_keep_bank_configuration_requirement(
    admin, store_product, payment_settings, configuration
):
    if configuration == "missing":
        payment_settings.delete()
    else:
        payment_settings.direct_transfer_enabled = False
        payment_settings.save(update_fields=["direct_transfer_enabled"])
    for body in [
        order_body(store_product),
        unified_body(store_product),
        unified_body(store_product, managed=False),
    ]:
        result = admin.post(ORDERS, confirm(admin, body), format="json")
        assert result.status_code == 503, result.data
        assert result.data["errors"][0]["code"] == "store_payment_unavailable"
    checkout = APIClient().post(
        "/api/v1/public/store-checkouts",
        guest_payload(store_product),
        format="json",
    )
    assert checkout.status_code == 503, checkout.data
    assert checkout.data["errors"][0]["code"] == "store_payment_unavailable"
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()


def test_unified_candidates_reject_another_products_farm_and_stale_selection(
    admin, store_product, payment_settings
):
    from farms.models import Farm, FarmProduct, FarmProductStockBatch

    original = store_product.farm_offers.get().farm
    other_farm = Farm.objects.create(name_vi="Nguồn khác", name_en="Another source")
    item = unified_body(store_product)
    item["lines"][0]["farm_id"] = str(other_farm.pk)
    assert quote_body(admin, item, code=409)["errors"][0]["code"] == "store_stock_changed"
    offer = FarmProduct.objects.create(farm=other_farm, product=store_product)
    today = timezone.localdate()
    batch = FarmProductStockBatch.objects.create(
        farm_product=offer,
        start_date=today,
        end_date=today,
        quantity_units=1,
    )
    assert quote_body(admin, item, code=409)["errors"][0]["code"] == "store_stock_changed"
    batch.quantity_units = 3
    batch.save(update_fields=["quantity_units"])
    payload = confirm(admin, item)
    changed = {**payload, "lines": [{**payload["lines"][0], "farm_id": str(original.pk)}]}
    mismatch = admin.post(ORDERS, changed, format="json")
    assert mismatch.status_code == 409
    assert mismatch.data["errors"][0]["code"] == "store_requote_required"
    Farm.objects.filter(pk=other_farm.pk).update(is_active=False)
    stale = admin.post(ORDERS, payload, format="json")
    assert stale.status_code == 409
    assert stale.data["errors"][0]["code"] == "store_allocation_stale"
    assert not StoreOrder.objects.exists()
    assert not StoreStockMovement.objects.exists()
    assert not AdminCreationReceipt.objects.exists()


@pytest.mark.parametrize("selected", [False, True])
def test_quote_handles_farm_disabling_between_capacity_and_name_reads(
    admin, store_product, monkeypatch, selected
):
    from commerce import admin_store_orders
    from farms.models import Farm

    body = unified_body(store_product)
    farm_id = body["lines"][0]["farm_id"]
    if not selected:
        body["lines"][0].pop("farm_id")
    original = admin_store_orders.calculate_store_quote

    def quote_and_disable(**kwargs):
        quote = original(**kwargs)
        Farm.objects.filter(pk=farm_id).update(is_active=False)
        return quote

    monkeypatch.setattr(admin_store_orders, "calculate_store_quote", quote_and_disable)
    if selected:
        assert quote_body(admin, body, code=409)["errors"][0]["code"] == "store_stock_changed"
    else:
        line = quote_body(admin, body)["data"]["lines"][0]
        assert line["farm_id"] is None
        assert line["available_quantity"] == 0
        assert line["source_candidates"] == []


@pytest.mark.parametrize(
    ("ordered_at", "delivery_date"),
    [
        ("1000-01-01T07:00:00+07:00", "1000-01-01"),
        ("2020-01-01T00:00:00Z", "9999-12-31"),
    ],
)
def test_unified_unpaid_order_accepts_supported_date_boundaries(
    admin, store_product, payment_settings, ordered_at, delivery_date
):
    body = unified_body(store_product, managed=False)
    body.update(ordered_at=ordered_at, delivery_date=delivery_date)
    result = admin.post(ORDERS, confirm(admin, body), format="json")
    assert result.status_code == 201, result.data
    assert result.data["data"]["delivery_date"] == delivery_date
    assert result.data["data"]["expires_at"] is None


@pytest.mark.parametrize("past_window", [False, True])
def test_managed_referral_uses_recording_and_completion_after_referral(
    admin, active_user, buyer, store_product, payment_settings, settings, past_window
):
    from referrals.models import Referral
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=active_user.referral_account.code)
    referral_date = timezone.now() - timedelta(days=40 if past_window else 4)
    Referral.objects.filter(pk=referral.pk).update(created_at=referral_date)
    body = unified_body(store_product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    result = admin.post(ORDERS, confirm(admin, body), format="json")
    assert result.status_code == 201, result.data
    order = StoreOrder.objects.get()
    assert referral_date < order.ordered_at < order.created_at <= order.delivered_at
    reward = StoreReferralReward.objects.get(order=order)
    assert reward.completed_at == order.delivered_at
    if past_window:
        assert reward.milestone is None
        assert reward.skip_reason == "deadline_passed"
    else:
        assert reward.milestone == 100
