import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.db import IntegrityError, connection, transaction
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
from commerce.store_orders import expire_store_orders
from content.models import AdminCreationReceipt
from farms.models import Farm, FarmProduct, FarmProductStockBatch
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


def test_duplicate_prefill_leaves_expired_source_order_untouched(
    admin, store_product, payment_settings
):
    response = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json")
    assert response.status_code == 201
    order_id = response.data["data"]["id"]
    StoreOrder.objects.filter(pk=order_id).update(expires_at=timezone.now() - timedelta(minutes=1))

    prefill = admin.get(f"{ORDERS}/{order_id}?prefill=1")
    assert prefill.status_code == 200
    assert prefill.data["data"]["buyer_user_id"] is None
    assert StoreOrder.objects.get(pk=order_id).status == "pending_review"

    detail = admin.get(f"{ORDERS}/{order_id}")
    assert detail.status_code == 200
    assert detail.data["data"]["status"] == "cancelled"
    assert StoreOrder.objects.get(pk=order_id).status == "cancelled"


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
    assert "buyer_user_id" not in data
    detail = admin.get(f"{ORDERS}/{saved.pk}")
    assert detail.status_code == 200
    assert detail.data["data"]["buyer_user_id"] == (str(buyer.pk) if registered else None)
    assert data["creation"] == {
        "origin": "admin",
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
        assert saved.expires_at.astimezone(VIETNAM).date() == saved.delivery_date + timedelta(
            days=1
        )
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


def test_list_filters_by_who_created_the_order(admin, buyer, store_product, payment_settings):
    created = create_recorded(admin, recorded_body(store_product, quantity=1, buyer=buyer))

    def ids(**query):
        response = admin.get(ORDERS, query)
        assert response.status_code == 200, response.data
        return [item["id"] for item in response.data["data"]]

    assert ids(created_by="admin") == [created["id"]]
    assert ids(created_by="customer") == []
    assert ids() == [created["id"]]
    assert admin.get(ORDERS, {"created_by": "someone"}).status_code == 400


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
        assert detail.data["data"]["status"] == "cancelled"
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
    assert StoreStockReservation.objects.get().released_at is not None


def test_historical_quote_product_queries_are_batched(admin, store_product):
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
    body = order_body(store_product, kind="historical")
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
        "farmproduct" in query["sql"].lower() or "stockreservation" in query["sql"].lower()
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


# --- Admin-recorded orders (kind=recorded) -------------------------------------------------

NOW = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)  # 10:00 in Vietnam


def recorded_body(product, *, status="payment_pending", buyer=None, quantity=2, **changes):
    now = timezone.now().astimezone(VIETNAM)
    body = {
        "kind": "recorded",
        "initial_status": status,
        "placed_at": (now - timedelta(days=3)).isoformat(),
        "lines": [{"product_id": str(product.pk), "quantity": quantity, "unit_price_vnd": "40000"}],
        "shipping_fee_vnd": "25000",
    }
    if buyer:
        body["buyer_user_id"] = str(buyer.pk)
    else:
        body["guest"] = guest_payload(product)["guest"]
    if status == "delivered":
        body["delivered_at"] = (now - timedelta(days=1)).isoformat()
    else:
        body["delivery_date"] = (now.date() + timedelta(days=10)).isoformat()
        body["lines"][0]["farm_id"] = str(
            product.farm_offers.order_by("farm__name_vi").first().farm_id
        )
    return {**body, **changes}


@pytest.mark.parametrize("status", ["payment_pending", "pending_delivery", "delivered"])
def test_every_status_requires_a_supported_shipping_area(
    admin, store_product, payment_settings, status
):
    body = recorded_body(store_product, status=status)
    body["guest"] = {**body["guest"], "province_code": "01", "ward_code": "00004"}
    response = admin.post(QUOTE, body, format="json")
    assert response.status_code == 400
    assert response.data["errors"][0]["code"] == "store_shipping_area_unsupported"
    assert not StoreOrder.objects.exists()


def create_recorded(admin, body, *, code=201):
    response = admin.post(ORDERS, confirm(admin, body), format="json")
    assert response.status_code == code, response.data
    return response.data["data"]


def add_farm(product, *, quantity):
    farm = Farm.objects.create(
        name_vi="Nông trại B",
        name_en="Farm B",
        location_vi="Lâm Đồng",
        location_en="Lam Dong",
    )
    offer = FarmProduct.objects.create(farm=farm, product=product)
    FarmProductStockBatch.objects.create(
        farm_product=offer,
        start_date=timezone.localdate() - timedelta(days=1),
        end_date=timezone.localdate() + timedelta(days=2),
        quantity_units=quantity,
    )
    return farm


def buyer_client(buyer):
    client = APIClient()
    client.force_authenticate(buyer, token=SimpleNamespace(scope="profile email"))
    return client


def error_code(response):
    return response.data["errors"][0]["code"]


def test_recorded_fields_default_for_customer_orders(admin, store_product, payment_settings):
    response = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json")
    data = response.data["data"]
    saved = StoreOrder.objects.get(pk=data["id"])
    assert (
        saved.admin_initial_status,
        saved.payment_method,
        saved.admin_note,
    ) == (
        "",
        "bank_transfer",
        "",
    )
    assert data["placed_at"] == saved.placed_at.isoformat()
    assert data["created_by_admin"] is True
    assert data["payment_method"] == "bank_transfer"
    assert data["admin_note"] == ""
    assert "initial_status" not in data["creation"]
    with pytest.raises(IntegrityError), transaction.atomic():
        StoreOrder.objects.filter(pk=saved.pk).update(admin_note="chỉ dành cho đơn admin nhập")


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("status", ["payment_pending", "pending_delivery", "delivered"])
def test_recorded_creation_by_status(
    admin, buyer, store_product, payment_settings, status, registered
):
    body = recorded_body(
        store_product, status=status, buyer=buyer if registered else None, admin_note="Khách quen"
    )
    data = create_recorded(admin, body)
    saved = StoreOrder.objects.get(pk=data["id"])
    placed_at = datetime.fromisoformat(body["placed_at"])
    line = saved.lines.get()
    assert saved.buyer_user_id == (buyer.pk if registered else None)
    assert saved.workflow_version == 2
    assert not saved.is_historical
    assert saved.referral_rewards_eligible is False
    assert (saved.placed_at, saved.approved_at) == (placed_at, placed_at)
    assert saved.admin_initial_status == status
    assert saved.admin_note == "Khách quen"
    assert saved.reconciliation_note == ""
    assert saved.expires_at is None
    assert (line.unit_price_vnd_snapshot, saved.shipping_fee_vnd, saved.total_vnd) == (
        40_000,
        25_000,
        105_000,
    )
    assert data["creation"] == {
        "origin": "admin",
        "actor_id": str(AdminCreationReceipt.objects.get().actor_id),
        "initial_status": status,
    }
    assert datetime.fromisoformat(data["placed_at"]) == placed_at
    assert data["created_by_admin"] is True
    assert not StoreStockReservation.objects.exists()
    assert not StoreOrderAction.objects.filter(action="deliver").exists()
    if status == "delivered":
        delivered_at = datetime.fromisoformat(body["delivered_at"])
        assert saved.status == "delivered"
        assert saved.payment_status == "received"
        assert saved.payment_method == "bank_transfer"
        assert saved.delivered_at == delivered_at
        assert saved.delivery_date == delivered_at.astimezone(VIETNAM).date()
        assert saved.payment_received_at == placed_at
        assert (saved.transfer_content, saved.bank_bin_snapshot) == (None, "")
        assert data["payment"] is None
        assert data["allocations"] == []
        assert not StoreStockAllocation.objects.exists()
        assert not StoreStockMovement.objects.exists()
    else:
        allocation = StoreStockAllocation.objects.get(line=line)
        assert allocation.quantity == 2
        assert str(allocation.batch.farm_product.farm_id) == body["lines"][0]["farm_id"]
        assert saved.delivery_date.isoformat() == body["delivery_date"]
        assert saved.delivered_at is None
        assert data["allocations"][0]["quantity"] == 2
        assert StoreOrderAction.objects.filter(order=saved, action="approve").count() == 1
    if status == "payment_pending":
        assert (saved.status, saved.payment_status) == ("payment_pending", "unconfirmed")
        assert saved.payment_method == "bank_transfer"
        assert saved.payment_received_at is None
        assert data["payment"]["qr_payload"]["amount"] == 105_000
        assert data["payment"]["status"] == "unconfirmed"
    if status == "pending_delivery":
        assert (saved.status, saved.payment_status) == ("pending_delivery", "received")
        assert saved.payment_method == "bank_transfer"
        assert saved.payment_received_at == placed_at
        assert saved.payment_received_by == AdminCreationReceipt.objects.get().actor
        assert data["payment"]["status"] == "received"
        assert StoreOrderAction.objects.filter(order=saved, action="record_payment").count() == 1


def test_pending_delivery_records_bank_transfer(admin, store_product, payment_settings):
    body = recorded_body(store_product, status="pending_delivery")
    saved = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    assert saved.payment_method == "bank_transfer"
    # Only a delivered order lets the admin choose how it was paid.
    changed = {**recorded_body(store_product, status="pending_delivery"), "payment_method": "cash"}
    assert "payment_method" in quote_body(admin, changed, code=400)


def test_delivered_order_records_chosen_payment_method(admin, store_product):
    cash = recorded_body(store_product, status="delivered", payment_method="cash")
    saved = StoreOrder.objects.get(pk=create_recorded(admin, cash)["id"])
    assert (saved.payment_method, saved.payment_status) == ("cash", "received")


@pytest.mark.parametrize(
    ("status", "change", "field"),
    [
        ("payment_pending", {"delivered_at": "2026-01-01T09:00:00+07:00"}, "delivered_at"),
        ("payment_pending", {"payment_method": "cash"}, "payment_method"),
        ("pending_delivery", {"payment_method": "bank_transfer"}, "payment_method"),
        ("payment_pending", {"delivery_date": None}, "delivery_date"),
        ("delivered", {"delivery_date": "2020-01-01"}, "delivery_date"),
        ("delivered", {"delivered_at": None}, "delivered_at"),
        ("delivered", {"payment_method": "card"}, "payment_method"),
        ("payment_pending", {"initial_status": None}, "initial_status"),
        ("payment_pending", {"initial_status": "cancelled"}, "initial_status"),
        ("payment_pending", {"placed_at": None}, "placed_at"),
        ("payment_pending", {"admin_note": "x" * 2001}, "admin_note"),
    ],
)
def test_recorded_field_matrix_by_status(admin, store_product, status, change, field):
    body = recorded_body(store_product, status=status)
    for key, value in change.items():
        if value is None:  # None means the field is left out.
            body.pop(key)
        else:
            body[key] = value
    assert field in quote_body(admin, body, code=400)


def test_delivered_line_rejects_farm_and_waiting_quote_does_not_require_one(admin, store_product):
    delivered = recorded_body(store_product, status="delivered")
    delivered["lines"][0]["farm_id"] = str(store_product.farm_offers.get().farm_id)
    assert "lines" in quote_body(admin, delivered, code=400)
    waiting = recorded_body(store_product)
    del waiting["lines"][0]["farm_id"]
    quote_body(admin, waiting)


@pytest.mark.parametrize("status", ["payment_pending", "pending_delivery", "delivered"])
def test_recorded_creation_requires_explicit_prices_and_farm(admin, store_product, status):
    complete = recorded_body(store_product, status=status)
    base = {"confirmation": "0" * 64, "idempotency_key": str(uuid4())}
    cases = {"shipping_fee_vnd": ["shipping_fee_vnd"], "unit_price_vnd": ["lines"]}
    if status != "delivered":
        cases["farm_id"] = ["lines"]
    for removed, fields in cases.items():
        body = deepcopy(complete)
        if removed == "shipping_fee_vnd":
            del body[removed]
        else:
            del body["lines"][0][removed]
        response = admin.post(ORDERS, {**body, **base}, format="json")
        assert response.status_code == 400
        assert set(fields) <= set(response.data), (removed, response.data)
        quote_body(admin, body)  # A quote may leave them to the Backend.


@pytest.mark.parametrize("kind", ["new", "historical"])
@pytest.mark.parametrize(
    "extra",
    [
        {"initial_status": "delivered"},
        {"placed_at": "2026-01-01T09:00:00+07:00"},
        {"delivered_at": "2026-01-01T09:00:00+07:00"},
        {"payment_method": "cash"},
        {"admin_note": "ghi chú"},
    ],
)
def test_legacy_kinds_unchanged(admin, store_product, kind, extra):
    body = order_body(store_product, kind=kind)
    quote_body(admin, body)
    assert set(extra) <= set(quote_body(admin, {**body, **extra}, code=400))
    missing = {key: value for key, value in body.items() if key != "delivery_date"}
    assert "delivery_date" in quote_body(admin, missing, code=400)


@pytest.mark.parametrize(
    ("status", "placed_offset", "delivered_offset", "delivery_days", "code"),
    [
        # offsets are minutes from now; delivery_days are days from today (Vietnam).
        ("payment_pending", -1, None, 0, None),
        ("payment_pending", -60 * 24 * 400, None, 40, None),
        ("payment_pending", 1, None, 0, "store_placed_at_invalid"),
        ("payment_pending", -1, None, -1, "store_delivery_date_invalid"),
        ("pending_delivery", -60 * 24 * 5, None, -1, "store_delivery_date_invalid"),
        ("pending_delivery", -60 * 24 * 5, None, 0, None),
        ("delivered", -60, 0, None, None),
        ("delivered", -60 * 24 * 400, -60 * 24 * 399, None, None),
        ("delivered", -10, -20, None, "store_delivered_at_invalid"),
        ("delivered", -10, 1, None, "store_delivered_at_invalid"),
        ("delivered", 1, 2, None, "store_placed_at_invalid"),
    ],
)
def test_recorded_date_rules(
    admin, store_product, monkeypatch, status, placed_offset, delivered_offset, delivery_days, code
):
    batch = store_product.farm_offers.get().stock_batches.get()
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(
        start_date=NOW.date() - timedelta(days=500), end_date=NOW.date() + timedelta(days=100)
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    body = recorded_body(store_product, status=status)
    body["placed_at"] = (NOW + timedelta(minutes=placed_offset)).isoformat()
    if status == "delivered":
        body["delivered_at"] = (NOW + timedelta(minutes=delivered_offset)).isoformat()
    else:
        today = NOW.astimezone(VIETNAM).date()
        body["delivery_date"] = (today + timedelta(days=delivery_days)).isoformat()
    if code is None:
        quote_body(admin, body)
    else:
        assert error_code(admin.post(QUOTE, body, format="json")) == code


def test_waiting_order_rejects_past_delivery_date(admin, store_product, monkeypatch):
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    FarmProductStockBatch.objects.update(
        start_date=NOW.date() - timedelta(days=3), end_date=NOW.date() + timedelta(days=100)
    )
    today = NOW.astimezone(VIETNAM).date()
    body = recorded_body(store_product, delivery_date=(today - timedelta(days=1)).isoformat())
    assert error_code(admin.post(QUOTE, body, format="json")) == "store_delivery_date_invalid"


def test_quote_allows_delivery_beyond_7_days(admin, store_product, payment_settings):
    body = recorded_body(
        store_product,
        delivery_date=(timezone.now().astimezone(VIETNAM).date() + timedelta(days=45)).isoformat(),
    )
    data = create_recorded(admin, body)
    assert data["delivery_date"] == body["delivery_date"]
    assert data["expires_at"] is None
    # The old new/historical rules are unchanged.
    legacy = order_body(store_product)
    legacy["delivery_date"] = body["delivery_date"]
    quote_body(admin, legacy, code=400)


def test_zero_total_rejects_payment_pending(admin, store_product, payment_settings):
    free = recorded_body(store_product, shipping_fee_vnd="0")
    free["lines"][0]["unit_price_vnd"] = "0"
    assert error_code(admin.post(QUOTE, free, format="json")) == (
        "store_payment_pending_requires_total"
    )
    free["initial_status"] = "pending_delivery"
    saved = StoreOrder.objects.get(pk=create_recorded(admin, free)["id"])
    assert (saved.status, saved.payment_status, saved.total_vnd) == (
        "pending_delivery",
        "not_required",
        0,
    )
    assert (saved.payment_method, saved.payment_received_at, saved.transfer_content) == (
        "bank_transfer",
        None,
        None,
    )
    free["initial_status"] = "delivered"
    free["delivered_at"] = (timezone.now() - timedelta(hours=1)).isoformat()
    del free["delivery_date"], free["lines"][0]["farm_id"]
    saved = StoreOrder.objects.get(pk=create_recorded(admin, free)["id"])
    assert (saved.status, saved.payment_status, saved.payment_method) == (
        "delivered",
        "not_required",
        "bank_transfer",
    )


def test_recorded_quote_suggests_price_fee_and_farm(admin, store_product):
    small_farm = add_farm(store_product, quantity=1)
    body = recorded_body(store_product)
    del body["shipping_fee_vnd"], body["lines"][0]["unit_price_vnd"], body["lines"][0]["farm_id"]
    quote = quote_body(admin, body)["data"]
    line = quote["lines"][0]
    farm_a = Farm.objects.get(name_vi="Nông trại A")
    assert (line["unit_price_vnd"], line["suggested_unit_price_vnd"]) == ("45000", "45000")
    assert (line["subtotal_vnd"], quote["subtotal_vnd"]) == ("90000", "90000")
    assert (quote["shipping_fee_vnd"], quote["suggested_shipping_fee_vnd"]) == ("30000", "30000")
    assert quote["total_vnd"] == "120000"
    assert line["farm_id"] is None
    assert line["suggested_farm_id"] == str(farm_a.pk)
    assert sorted(line["farms"], key=lambda row: row["farm_name"]) == [
        {"farm_id": str(farm_a.pk), "farm_name": "Nông trại A", "available_quantity": 10},
        {"farm_id": str(small_farm.pk), "farm_name": "Nông trại B", "available_quantity": 1},
    ]
    assert quote["confirmation"]
    # An explicit Farm without enough stock is rejected instead of being replaced.
    body["lines"][0]["farm_id"] = str(small_farm.pk)
    response = admin.post(QUOTE, body, format="json")
    assert response.status_code == 409
    assert error_code(response) == "store_stock_changed"
    body["lines"][0]["farm_id"] = str(uuid4())
    response = admin.post(QUOTE, body, format="json")
    assert (response.status_code, error_code(response)) == (400, "store_farm_invalid")


def test_delivered_quote_leaves_discontinued_price_to_the_admin(admin, store_product):
    store_product.status = "discontinued"
    store_product.is_published = False
    store_product.is_active = False
    store_product.save(update_fields=["status", "is_published", "is_active"])
    body = recorded_body(store_product, status="delivered")
    del body["lines"][0]["unit_price_vnd"]
    quote = quote_body(admin, body)["data"]
    line = quote["lines"][0]
    assert (line["unit_price_vnd"], line["subtotal_vnd"], quote["total_vnd"]) == (None, None, None)
    assert (line["farms"], line["suggested_farm_id"]) == ([], None)
    unconfirmed = {**body, "confirmation": "0" * 64, "idempotency_key": str(uuid4())}
    assert admin.post(ORDERS, unconfirmed, format="json").status_code == 400
    body["lines"][0]["unit_price_vnd"] = "12000"
    saved = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    assert saved.status == "delivered"
    # A discontinued Product cannot start an order that is still waiting.
    waiting = recorded_body(store_product)
    assert error_code(admin.post(QUOTE, waiting, format="json")) == "store_product_changed"


def test_insufficient_farm_stock_rolls_back_everything(admin, store_product, payment_settings):
    payload = confirm(admin, recorded_body(store_product, status="pending_delivery"))
    FarmProductStockBatch.objects.update(quantity_units=1)
    response = admin.post(ORDERS, payload, format="json")
    assert response.status_code == 409
    assert error_code(response) == "store_stock_changed"
    for model in (
        StoreOrder,
        StoreOrderLine,
        StoreOrderAction,
        StoreStockAllocation,
        StoreStockMovement,
        StoreStockReservation,
        AdminCreationReceipt,
    ):
        assert not model.objects.exists(), model


def test_delivered_does_not_change_stock(admin, store_product, payment_settings):
    before = list(FarmProductStockBatch.objects.values_list("pk", "quantity_units"))
    body = recorded_body(store_product, status="delivered", quantity=3)
    create_recorded(admin, body)
    assert list(FarmProductStockBatch.objects.values_list("pk", "quantity_units")) == before
    assert not StoreStockAllocation.objects.exists()
    assert not StoreStockMovement.objects.exists()
    waiting = recorded_body(store_product, quantity=10)
    create_recorded(admin, waiting)  # All ten units are still available.


def test_replay_same_key_creates_once(admin, store_product, payment_settings):
    payload = confirm(admin, recorded_body(store_product))
    first = admin.post(ORDERS, payload, format="json")
    second = admin.post(ORDERS, payload, format="json")
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.data["meta"]["idempotent_replay"] is True
    assert second.data["data"]["id"] == first.data["data"]["id"]
    assert StoreOrder.objects.count() == StoreStockAllocation.objects.count() == 1
    changed = deepcopy(payload)
    changed["lines"][0]["quantity"] = 3
    assert error_code(admin.post(ORDERS, changed, format="json")) == "store_idempotency_conflict"


def test_changed_price_requires_fresh_confirmation(admin, store_product, payment_settings):
    payload = confirm(admin, recorded_body(store_product))
    payload["lines"][0]["unit_price_vnd"] = "41000"
    response = admin.post(ORDERS, payload, format="json")
    assert (response.status_code, error_code(response)) == (409, "store_requote_required")
    assert not StoreOrder.objects.exists()


@pytest.mark.parametrize("status", ["payment_pending", "pending_delivery", "delivered"])
def test_recorded_order_not_referral_eligible(
    admin, buyer, store_product, payment_settings, status
):
    data = create_recorded(admin, recorded_body(store_product, status=status, buyer=buyer))
    if status == "pending_delivery":
        assert act(admin, data, "deliver").status_code == 200
    assert StoreOrder.objects.get(pk=data["id"]).referral_rewards_eligible is False
    assert not StoreReferralReward.objects.exists()
    assert not PointTransaction.objects.exists()


def test_recorded_order_sends_no_notification(admin, buyer, store_product, payment_settings):
    create_recorded(admin, recorded_body(store_product, buyer=buyer))
    create_recorded(admin, recorded_body(store_product, status="pending_delivery", buyer=buyer))
    create_recorded(admin, recorded_body(store_product, status="delivered", buyer=buyer))
    assert mail.outbox == []


def test_recorded_order_never_expires(admin, buyer, store_product, payment_settings, monkeypatch):
    waiting = create_recorded(admin, recorded_body(store_product, buyer=buyer))
    paid = create_recorded(admin, recorded_body(store_product, status="pending_delivery"))
    later = timezone.now() + timedelta(days=90)
    monkeypatch.setattr(timezone, "now", lambda: later)
    assert expire_store_orders(now=later) == 0
    for order, status in ((waiting, "payment_pending"), (paid, "pending_delivery")):
        detail = admin.get(f"{ORDERS}/{order['id']}").data["data"]
        assert (detail["status"], detail["expires_at"]) == (status, None)
    assert StoreOrder.objects.filter(status="cancelled").count() == 0


def test_transfer_report_keeps_no_deadline(admin, buyer, store_product, payment_settings):
    data = create_recorded(admin, recorded_body(store_product, buyer=buyer))
    client = buyer_client(buyer)
    response = client.post(
        f"/api/v1/public/store-orders/{data['id']}/report-transfer", {}, format="json"
    )
    assert response.status_code == 200, response.data
    assert response.data["data"]["status"] == "payment_review"
    assert response.data["data"]["expires_at"] is None
    saved = StoreOrder.objects.get(pk=data["id"])
    assert (saved.status, saved.expires_at) == ("payment_review", None)
    # The remaining steps are the usual ones.
    assert act(admin, data, "record-payment").status_code == 200
    assert act(admin, data, "deliver").status_code == 200
    saved.refresh_from_db()
    assert (saved.status, saved.payment_status) == ("delivered", "received")


def test_cancel_restores_stock(admin, buyer, store_product, payment_settings):
    data = create_recorded(admin, recorded_body(store_product, quantity=10, buyer=buyer))
    other = recorded_body(store_product, quantity=1)
    assert admin.post(QUOTE, other, format="json").status_code == 409  # Nothing is left.
    response = act(admin, data, "cancel", reason="Nhập nhầm")
    assert response.status_code == 200, response.data
    assert StoreOrder.objects.get(pk=data["id"]).status == "cancelled"
    assert StoreStockMovement.objects.filter(kind="restock").count() == 1
    quote_body(admin, other)


def test_customer_cannot_cancel_recorded_order(admin, buyer, store_product, payment_settings):
    waiting = create_recorded(admin, recorded_body(store_product, quantity=4, buyer=buyer))
    paid = create_recorded(
        admin, recorded_body(store_product, status="pending_delivery", quantity=3, buyer=buyer)
    )
    client = buyer_client(buyer)
    for order, status in ((waiting, "payment_pending"), (paid, "pending_delivery")):
        response = client.post(
            f"/api/v1/public/store-orders/{order['id']}/cancel",
            {"idempotency_key": str(uuid4())},
            format="json",
        )
        assert (response.status_code, error_code(response)) == (409, "store_order_state_conflict")
        assert StoreOrder.objects.get(pk=order["id"]).status == status
    # After the customer reports a transfer the order is still the admin's to cancel.
    client.post(f"/api/v1/public/store-orders/{waiting['id']}/report-transfer", {}, format="json")
    response = client.post(
        f"/api/v1/public/store-orders/{waiting['id']}/cancel",
        {"idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 409
    assert not StoreStockMovement.objects.filter(kind="restock").exists()
    assert act(admin, waiting, "cancel", reason="Khách đổi ý").status_code == 200


@pytest.mark.parametrize(
    ("status", "now", "delivery_days", "valid"),
    [
        ("payment_pending", datetime(2026, 12, 5, 16, 29, tzinfo=UTC), 0, True),  # 23:29
        ("payment_pending", datetime(2026, 12, 5, 16, 30, tzinfo=UTC), 0, False),  # 23:30
        ("payment_pending", datetime(2026, 12, 5, 16, 30, tzinfo=UTC), 1, True),
        ("payment_pending", datetime(2026, 12, 5, 16, 59, tzinfo=UTC), 0, False),
        ("payment_pending", datetime(2026, 12, 5, 17, 0, tzinfo=UTC), 0, True),  # next day
        ("pending_delivery", datetime(2026, 12, 5, 16, 45, tzinfo=UTC), 0, True),
    ],
)
def test_payment_pending_late_evening_delivers_next_day(
    admin, store_product, monkeypatch, status, now, delivery_days, valid
):
    FarmProductStockBatch.objects.update(
        start_date=now.date() - timedelta(days=3), end_date=now.date() + timedelta(days=100)
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    body = recorded_body(store_product, status=status)
    body["placed_at"] = (now - timedelta(hours=2)).isoformat()
    body["delivery_date"] = (
        now.astimezone(VIETNAM).date() + timedelta(days=delivery_days)
    ).isoformat()
    response = admin.post(QUOTE, body, format="json")
    if valid:
        assert response.status_code == 200, response.data
    else:
        assert error_code(response) == "store_delivery_date_invalid"


def test_delivery_date_is_rechecked_when_creating(
    admin, store_product, payment_settings, monkeypatch
):
    now = datetime(2026, 12, 5, 16, 0, tzinfo=UTC)  # 23:00 in Vietnam
    FarmProductStockBatch.objects.update(
        start_date=now.date() - timedelta(days=3), end_date=now.date() + timedelta(days=100)
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    body = recorded_body(store_product)
    body["placed_at"] = (now - timedelta(hours=2)).isoformat()
    body["delivery_date"] = now.astimezone(VIETNAM).date().isoformat()
    payload = confirm(admin, body)
    later = now + timedelta(minutes=40)  # 23:40
    monkeypatch.setattr(timezone, "now", lambda: later)
    response = admin.post(ORDERS, payload, format="json")
    assert (response.status_code, error_code(response)) == (400, "store_delivery_date_invalid")
    assert not StoreOrder.objects.exists()


def test_confirming_payment_records_bank_transfer(admin, buyer, store_product, payment_settings):
    data = create_recorded(admin, recorded_body(store_product, buyer=buyer))
    assert StoreOrder.objects.get(pk=data["id"]).payment_method == "bank_transfer"
    assert act(admin, data, "record-payment").status_code == 200
    saved = StoreOrder.objects.get(pk=data["id"])
    assert (saved.status, saved.payment_method) == ("pending_delivery", "bank_transfer")
    assert admin.get(f"{ORDERS}/{saved.pk}").data["data"]["payment_method"] == "bank_transfer"
    # Orders that were not recorded by an admin are paid the same way.
    plain = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json").data[
        "data"
    ]
    assert approve(admin, plain).status_code == 200
    assert StoreOrder.objects.get(pk=plain["id"]).payment_method == "bank_transfer"
    assert act(admin, plain, "record-payment").status_code == 200
    assert StoreOrder.objects.get(pk=plain["id"]).payment_method == "bank_transfer"


def test_late_payment_on_cancelled_order_records_bank_transfer(
    admin, buyer, store_product, payment_settings
):
    data = create_recorded(admin, recorded_body(store_product, buyer=buyer))
    assert act(admin, data, "cancel", reason="Khách chưa chuyển").status_code == 200
    assert StoreOrder.objects.get(pk=data["id"]).refund_status == "pending"
    assert act(admin, data, "record-payment").status_code == 200
    saved = StoreOrder.objects.get(pk=data["id"])
    assert (saved.status, saved.payment_status) == ("cancelled", "refund_required")
    assert saved.payment_method == "bank_transfer"


def test_every_order_has_a_payment_method(admin, buyer, store_product, payment_settings):
    saved = StoreOrder.objects.get(
        pk=create_recorded(admin, recorded_body(store_product, status="pending_delivery"))["id"]
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        StoreOrder.objects.filter(pk=saved.pk).update(payment_method="")
    plain = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json").data[
        "data"
    ]
    assert plain["payment_method"] == "bank_transfer"
    quote = admin.post(QUOTE, recorded_body(store_product), format="json").data["data"]
    assert quote["payment_method"] == "bank_transfer"
    free = recorded_body(store_product, status="pending_delivery", shipping_fee_vnd="0")
    free["lines"][0]["unit_price_vnd"] = "0"
    assert admin.post(QUOTE, free, format="json").data["data"]["payment_method"] == "bank_transfer"


def test_delivered_recorded_order_cannot_request_refund(admin, buyer, store_product):
    data = create_recorded(admin, recorded_body(store_product, status="delivered", buyer=buyer))
    client = buyer_client(buyer)
    response = client.post(
        f"/api/v1/public/store-orders/{data['id']}/request-refund",
        {"idempotency_key": str(uuid4())},
        format="json",
    )
    assert response.status_code == 409
    saved = StoreOrder.objects.get(pk=data["id"])
    assert (saved.refund_requested_at, saved.refund_status, saved.status) == (
        None,
        None,
        "delivered",
    )
    assert act(admin, data, "cancel", reason="Nhầm").status_code == 409


def test_customer_order_still_expires(admin, store_product, payment_settings):
    data = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json").data["data"]
    assert approve(admin, data).status_code == 200
    saved = StoreOrder.objects.get(pk=data["id"])
    assert saved.status == "payment_pending"
    assert saved.expires_at is not None
    assert expire_store_orders(now=saved.expires_at + timedelta(minutes=1)) == 1


def test_note_never_in_customer_or_share_payload(
    admin, buyer, store_product, payment_settings, isolated_auth_rate_limits
):
    note = "Ghi chú nội bộ không được lộ"
    data = create_recorded(admin, recorded_body(store_product, buyer=buyer, admin_note=note))
    saved = StoreOrder.objects.get(pk=data["id"])
    assert data["admin_note"] == note
    assert admin.get(f"{ORDERS}/{saved.pk}").data["data"]["admin_note"] == note
    listed = admin.get(ORDERS).data["data"][0]
    assert "admin_note" not in listed and "payment_method" in listed
    assert "buyer_user_id" not in listed
    client = buyer_client(buyer)
    token = admin.post(f"{ORDERS}/{saved.pk}/share", {}, format="json").json()["data"][
        "share_token"
    ]
    shared = APIClient().post(
        "/api/v1/public/store-order-shares/lookup", {"share_token": token}, format="json"
    )
    assert shared.status_code == 200
    payloads = [
        client.get(f"/api/v1/store-orders/{saved.pk}").data,
        client.get("/api/v1/store-orders").data,
        shared.json(),
    ]
    for payload in payloads:
        assert note not in json.dumps(payload, default=str)
        assert "admin_note" not in json.dumps(payload, default=str)
        assert "buyer_user_id" not in json.dumps(payload, default=str)
        assert "payment_method" in json.dumps(payload, default=str)
    customer = payloads[0]["data"]
    assert customer["created_by_admin"] is True
    assert customer["placed_at"] == saved.placed_at.isoformat()
    assert "creation" not in customer


def test_list_sorts_by_placed_at(admin, buyer, store_product, payment_settings):
    now = timezone.now()
    recent = recorded_body(
        store_product, quantity=1, buyer=buyer, placed_at=(now - timedelta(days=1)).isoformat()
    )
    old = recorded_body(
        store_product, quantity=1, buyer=buyer, placed_at=(now - timedelta(days=60)).isoformat()
    )
    first = create_recorded(admin, recent)  # Created first, placed last.
    second = create_recorded(admin, old)

    def ids(response):
        return [item["id"] for item in response.data["data"]]

    assert ids(admin.get(ORDERS, {"sort": "created_desc"})) == [first["id"], second["id"]]
    assert ids(admin.get(ORDERS, {"sort": "created_asc"})) == [second["id"], first["id"]]
    assert ids(buyer_client(buyer).get("/api/v1/store-orders")) == [first["id"], second["id"]]


@pytest.mark.parametrize(
    ("action", "extra"),
    [
        ("cancel", {"reason": "Kiểm tra"}),
        ("deliver", {}),
        ("record-payment", {}),
        ("refund", {"amount_vnd": 105000, "note": "Kiểm tra"}),
        ("close-refund-request", {"reason": "Kiểm tra"}),
        ("restock", {"allocations": [{"allocation_id": str(uuid4()), "quantity": 1}]}),
        ("approve", {"sources": [{"line_id": str(uuid4()), "farm_id": str(uuid4())}]}),
    ],
)
def test_delivered_recorded_order_is_terminal(admin, store_product, action, extra):
    order = create_recorded(admin, recorded_body(store_product, status="delivered"))
    assert act(admin, order, action, **extra).status_code == 409
    assert not StoreOrderAction.objects.exists()


def test_transfer_details_require_bank_transfer(admin, buyer, store_product, payment_settings):
    data = create_recorded(admin, recorded_body(store_product, buyer=buyer))
    saved = StoreOrder.objects.get(pk=data["id"])
    assert saved.transfer_content and saved.payment_method == "bank_transfer"
    with pytest.raises(IntegrityError), transaction.atomic():
        StoreOrder.objects.filter(pk=saved.pk).update(payment_method="cash")


def test_recorded_order_keeps_the_real_creation_key(admin, buyer, store_product, payment_settings):
    body = recorded_body(store_product, buyer=buyer)
    data = create_recorded(admin, body)
    saved = StoreOrder.objects.get(pk=data["id"])
    assert str(saved.create_idempotency_key) == str(saved.admin_creation_receipt.key)
