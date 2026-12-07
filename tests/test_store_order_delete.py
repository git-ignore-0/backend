from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from commerce.models import (
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreStockMovement,
)
from commerce.store_orders import StoreOrderError, delete_store_order
from content.models import AdminCreationReceipt, ContentAuditLog
from farms.ledger import stock_history
from tests.test_admin_store_order_creation import (
    buyer as buyer,
)
from tests.test_admin_store_order_creation import (
    buyer_client,
    create_recorded,
    error_code,
    recorded_body,
)
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import act
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

ORDERS = "/api/v1/admin/store-orders"


@pytest.fixture(autouse=True)
def clear_throttle(isolated_auth_rate_limits):
    pass


def recorded(admin, product, *, status="pending_delivery", quantity=3, buyer=None):
    data = create_recorded(
        admin, recorded_body(product, status=status, quantity=quantity, buyer=buyer)
    )
    return StoreOrder.objects.get(pk=data["id"])


def admin_user():
    return AdminCreationReceipt.objects.first().actor


def moves(order, kind):
    return list(StoreStockMovement.objects.filter(line__order_id=order.pk, kind=kind))


def delete(admin, order, key=None):
    return admin.post(
        f"{ORDERS}/{order.pk}/delete", {"idempotency_key": str(key or uuid4())}, format="json"
    )


def test_deleted_orders_hide_from_the_default_manager_but_not_from_lines(
    admin, store_product, payment_settings
):
    order = recorded(admin, store_product)
    line = order.lines.get()
    StoreOrder.all_objects.filter(pk=order.pk).update(deleted_at=timezone.now())
    assert not StoreOrder.objects.filter(pk=order.pk).exists()
    assert StoreOrder.all_objects.filter(pk=order.pk).exists()
    assert StoreOrderLine.objects.get(pk=line.pk).order.pk == order.pk


def test_delete_pending_delivery_returns_stock_once_marked_as_deletion(
    admin, store_product, payment_settings
):
    order = recorded(admin, store_product)
    actor = admin_user()
    delete_store_order(order_id=order.pk, actor=actor, idempotency_key=uuid4())
    (restock,) = moves(order, "restock")
    assert (restock.quantity, restock.cause) == (3, "order_deleted")
    assert len(moves(order, "sale")) == 1
    saved = StoreOrder.all_objects.get(pk=order.pk)
    assert saved.deleted_at and saved.deleted_by == actor
    assert saved.status == "cancelled"
    assert ContentAuditLog.objects.filter(
        action="store_order.delete", entity_id=str(order.pk)
    ).exists()


def test_delete_delivered_order_with_stock_returns_it(admin, store_product, payment_settings):
    order = recorded(admin, store_product)
    assert act(admin, {"id": str(order.pk)}, "deliver").status_code == 200
    delete_store_order(order_id=order.pk, actor=admin_user(), idempotency_key=uuid4())
    (restock,) = moves(order, "restock")
    assert (restock.quantity, restock.cause) == (3, "order_deleted")


def test_delete_cancelled_order_only_hides_it(admin, store_product, payment_settings):
    order = recorded(admin, store_product)
    assert act(admin, {"id": str(order.pk)}, "cancel", reason="Nhầm").status_code == 200
    delete_store_order(order_id=order.pk, actor=admin_user(), idempotency_key=uuid4())
    (restock,) = moves(order, "restock")
    assert restock.cause == ""
    saved = StoreOrder.all_objects.get(pk=order.pk)
    assert saved.deleted_at is not None
    assert saved.cancellation_reason == "Nhầm"


def test_delete_recorded_delivered_order_touches_no_stock(admin, store_product, payment_settings):
    order = recorded(admin, store_product, status="delivered")
    delete_store_order(order_id=order.pk, actor=admin_user(), idempotency_key=uuid4())
    assert not StoreStockMovement.objects.exists()
    assert StoreOrder.all_objects.get(pk=order.pk).deleted_at is not None


def test_customer_order_cannot_be_deleted(admin, store_product, payment_settings):
    from rest_framework.test import APIClient

    response = APIClient().post(
        "/api/v1/public/store-checkouts", guest_payload(store_product), format="json"
    )
    order = StoreOrder.objects.get(pk=response.data["data"]["id"])
    with pytest.raises(StoreOrderError, match="store_order_delete_forbidden"):
        delete_store_order(order_id=order.pk, actor=None, idempotency_key=uuid4())
    response = delete(admin, order)
    assert (response.status_code, error_code(response)) == (409, "store_order_delete_forbidden")
    assert StoreOrder.objects.filter(pk=order.pk, deleted_at=None).exists()


def test_delete_api_hides_the_order_everywhere(admin, buyer, store_product, payment_settings):
    order = recorded(admin, store_product, buyer=buyer)
    key = uuid4()
    response = delete(admin, order, key)
    assert response.status_code == 200, response.data
    assert response.data["data"] == {"id": str(order.pk), "deleted": True}
    assert response.data["meta"]["action_receipt"] == {
        "order_id": str(order.pk),
        "action": "delete",
        "idempotency_key": str(key),
    }
    assert admin.get(f"{ORDERS}/{order.pk}").status_code == 404
    assert admin.get(ORDERS).data["meta"]["total"] == 0
    mine = buyer_client(buyer)
    assert mine.get("/api/v1/store-orders").data["meta"]["total"] == 0
    assert mine.get(f"/api/v1/store-orders/{order.pk}").status_code == 404
    response = act(admin, {"id": str(order.pk)}, "cancel", reason="x")
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


def test_delete_replay_returns_the_same_receipt(admin, store_product, payment_settings):
    order = recorded(admin, store_product)
    key = uuid4()
    assert delete(admin, order, key).status_code == 200
    replay = delete(admin, order, key)
    assert replay.status_code == 200, replay.data
    assert replay.data["meta"]["action_receipt"]["idempotency_key"] == str(key)
    assert len(moves(order, "restock")) == 1
    assert StoreOrderAction.objects.filter(order_id=order.pk, action="delete").count() == 1


def test_delete_with_a_new_key_after_deletion_is_not_found(admin, store_product, payment_settings):
    order = recorded(admin, store_product)
    assert delete(admin, order).status_code == 200
    response = delete(admin, order)
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


def test_delete_requires_admin(buyer, admin, store_product, payment_settings):
    order = recorded(admin, store_product)
    response = buyer_client(buyer).post(
        f"{ORDERS}/{order.pk}/delete", {"idempotency_key": str(uuid4())}, format="json"
    )
    assert response.status_code == 403
    assert StoreOrder.objects.filter(pk=order.pk).exists()


def test_stock_history_marks_deleted_orders_and_deletion_returns(
    admin, store_product, payment_settings
):
    deleted = recorded(admin, store_product)
    cancelled = recorded(admin, store_product, quantity=1)
    assert act(admin, {"id": str(cancelled.pk)}, "cancel", reason="x").status_code == 200
    delete_store_order(order_id=deleted.pk, actor=admin_user(), idempotency_key=uuid4())
    rows, _ = stock_history(product_id=store_product.pk)
    by_order = {}
    for row in rows:
        if row["order"]:
            by_order[(row["order"]["id"], row["type"])] = row
    sale = by_order[(str(deleted.pk), "sale")]
    back = by_order[(str(deleted.pk), "return")]
    assert (sale["order"]["deleted"], sale["cause"]) == (True, None)
    assert (back["cause"], back["quantity"], back["reason"]) == ("order_deleted", 3, "")
    kept = by_order[(str(cancelled.pk), "return")]
    assert (kept["order"]["deleted"], kept["cause"]) == (False, None)
    receipt = next(row for row in rows if row["type"] == "receipt")
    assert receipt["cause"] is None


def test_shared_link_of_a_deleted_order_is_not_found(admin, store_product, payment_settings):
    from tests.test_store_order_share import LOOKUP, share, use_share

    order = recorded(admin, store_product, status="payment_pending")
    token = share(admin, str(order.pk))
    assert use_share(LOOKUP, token).status_code == 200
    assert delete(admin, order).status_code == 200
    response = use_share(LOOKUP, token)
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


def test_delete_payment_pending_returns_stock(admin, store_product, payment_settings):
    order = recorded(admin, store_product, status="payment_pending")
    assert delete(admin, order).status_code == 200
    (restock,) = moves(order, "restock")
    assert (restock.quantity, restock.cause) == (3, "order_deleted")


def test_blockers_name_a_shown_order_first_and_flag_a_deleted_one(
    admin, store_product, payment_settings
):
    from farms.models import FarmProduct
    from farms.services import supply_deletion_reasons

    sources = FarmProduct.objects.filter(product=store_product)
    farm_id = sources.get().farm_id
    deleted = recorded(admin, store_product, quantity=1)
    assert delete(admin, deleted).status_code == 200
    (reason,) = [
        r for r in supply_deletion_reasons(sources, farm_id=farm_id) if r["code"] == "store_order"
    ]
    assert reason == {
        "code": "store_order",
        "id": str(deleted.pk),
        "label": deleted.reference_code,
        "deleted": True,
    }
    shown = recorded(admin, store_product, quantity=1)
    (reason,) = [
        r for r in supply_deletion_reasons(sources, farm_id=farm_id) if r["code"] == "store_order"
    ]
    assert (reason["id"], reason["deleted"]) == (str(shown.pk), False)


def test_delete_historical_order_only_hides_it(admin, store_product, payment_settings):
    from tests.test_admin_store_order_creation import confirm, order_body

    response = admin.post(
        ORDERS, confirm(admin, order_body(store_product, kind="historical")), format="json"
    )
    assert response.status_code == 201, response.data
    order = StoreOrder.objects.get(pk=response.data["data"]["id"])
    assert delete(admin, order).status_code == 200
    saved = StoreOrder.all_objects.get(pk=order.pk)
    assert (saved.status, saved.is_historical) == ("delivered", True)
    assert saved.deleted_at is not None
    assert not StoreStockMovement.objects.exists()


def test_order_with_credited_referral_points_cannot_be_deleted(admin, store_product, settings):
    from content.models import AdminCreationReceipt as Receipt
    from identity.models import AccountStatus, User
    from referrals.models import StoreReferralReward
    from referrals.services import assign_referrer
    from tests.test_store_referral_rewards import complete

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    actor = admin.handler._force_user
    buyer = User.objects.create_user(
        email="ref-buyer@example.com", name="Buyer", status=AccountStatus.ACTIVE
    )
    assign_referrer(referee=buyer, code=actor.referral_account.code)
    order = StoreOrder.objects.create(
        reference_code="SODELETEREWARD",
        buyer_user=buyer,
        create_idempotency_key=uuid4(),
        request_fingerprint="a" * 64,
        referral_rewards_eligible=True,
        locale="vi",
        recipient_name_snapshot="Buyer",
        phone_e164_snapshot="+84901234567",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="Private",
        status="pending_delivery",
        subtotal_vnd=300_000,
        shipping_fee_vnd=30_000,
        total_vnd=330_000,
        admin_creation_receipt=Receipt.objects.create(
            actor=actor,
            action=Receipt.Action.STORE_ORDER,
            key=uuid4(),
            request_fingerprint="b" * 64,
        ),
    )
    StoreOrderLine.objects.create(
        order=order,
        product=store_product,
        position=0,
        sku_snapshot="SKU",
        name_snapshot="Product",
        unit_size_snapshot=1,
        unit_label_snapshot="kg",
        unit_price_vnd_snapshot=300_000,
        quantity=1,
        cash_quantity=1,
        cash_subtotal_vnd=300_000,
    )
    complete(order, actor)
    assert StoreReferralReward.objects.get(order=order).point_transaction_id
    response = delete(admin, order)
    assert (response.status_code, error_code(response)) == (409, "store_order_delete_rewarded")
    assert StoreOrder.objects.filter(pk=order.pk).exists()


def test_delete_rechecks_admin_access_after_the_locks(admin, store_product, payment_settings):
    from django.core.exceptions import PermissionDenied

    order = recorded(admin, store_product)
    actor = admin_user()
    actor.groups.clear()
    with pytest.raises(PermissionDenied):
        delete_store_order(order_id=order.pk, actor=actor, idempotency_key=uuid4())
    assert StoreOrder.objects.filter(pk=order.pk).exists()


def test_reads_racing_a_deletion_answer_not_found(admin, store_product, payment_settings):
    from commerce import store_views

    order = recorded(admin, store_product)
    real = store_views.expire_order_if_needed

    def delete_meanwhile(order_id, **kwargs):
        result = real(order_id, **kwargs)
        StoreOrder.all_objects.filter(pk=order_id).update(deleted_at=timezone.now())
        return result

    store_views.expire_order_if_needed = delete_meanwhile
    try:
        response = admin.get(f"{ORDERS}/{order.pk}")
    finally:
        store_views.expire_order_if_needed = real
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


def test_admin_detail_of_a_deleted_order_answers_with_the_order_code(
    admin, store_product, payment_settings
):
    order = recorded(admin, store_product)
    assert delete(admin, order).status_code == 200
    response = admin.get(f"{ORDERS}/{order.pk}")
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


def test_expiry_job_skips_an_order_deleted_after_listing(monkeypatch):
    from commerce import store_orders

    gone, kept = uuid4(), uuid4()
    calls = []

    def expire(order_id, **kwargs):
        calls.append(order_id)
        if order_id == gone:
            raise StoreOrder.DoesNotExist
        return None, True

    class Rows:
        def filter(self, **kwargs):
            return self

        def order_by(self, *args):
            return self

        def values_list(self, *args, **kwargs):
            return [gone, kept]

    monkeypatch.setattr(store_orders.StoreOrder, "objects", Rows())
    monkeypatch.setattr(store_orders, "expire_order_if_needed", expire)
    assert store_orders.expire_store_orders(limit=10) == 1
    assert calls == [gone, kept]


def test_shared_link_racing_a_deletion_is_not_found(admin, store_product, payment_settings):
    from commerce import store_views
    from tests.test_store_order_share import LOOKUP, share, use_share

    order = recorded(admin, store_product, status="payment_pending")
    token = share(admin, str(order.pk))
    real = store_views.expire_order_if_needed

    def delete_meanwhile(order_id, **kwargs):
        result = real(order_id, **kwargs)
        StoreOrder.all_objects.filter(pk=order_id).update(deleted_at=timezone.now())
        return result

    store_views.expire_order_if_needed = delete_meanwhile
    try:
        response = use_share(LOOKUP, token)
    finally:
        store_views.expire_order_if_needed = real
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


def test_guest_lookup_cookie_of_a_deleted_order_is_not_found(
    admin, store_product, payment_settings
):
    import hashlib

    from rest_framework.test import APIClient

    from commerce.models import StoreGuestLookupSession

    order = recorded(admin, store_product, status="payment_pending")
    StoreGuestLookupSession.objects.create(
        order=order,
        token_hash=hashlib.sha256(b"cookie").hexdigest(),
        expires_at=timezone.now() + timedelta(minutes=15),
    )
    client = APIClient()
    client.cookies["nfv_store_lookup"] = "cookie"
    current = "/api/v1/public/store-order-lookups/current"
    assert client.get(current).status_code == 200
    assert delete(admin, order).status_code == 200
    response = client.get(current)
    assert (response.status_code, error_code(response)) == (404, "store_order_not_found")


@pytest.mark.parametrize("raises", [False, True])
def test_order_list_drops_an_overdue_order_deleted_while_reading(
    admin, store_product, payment_settings, monkeypatch, raises
):
    from commerce import store_views

    order = recorded(admin, store_product, status="payment_pending")
    StoreOrder.objects.filter(pk=order.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    real = store_views.expire_order_if_needed

    def delete_meanwhile(order_id, **kwargs):
        if raises:
            StoreOrder.all_objects.filter(pk=order_id).update(deleted_at=timezone.now())
            raise StoreOrder.DoesNotExist
        result = real(order_id, **kwargs)
        StoreOrder.all_objects.filter(pk=order_id).update(deleted_at=timezone.now())
        return result

    monkeypatch.setattr(store_views, "expire_order_if_needed", delete_meanwhile)
    response = admin.get(ORDERS)
    assert response.status_code == 200, response.data
    assert response.data["data"] == []


def test_deleted_order_is_not_found_before_any_contract_check(
    admin, store_product, payment_settings, monkeypatch
):
    from commerce import store_orders

    order = recorded(admin, store_product)
    key = uuid4()
    delete_store_order(order_id=order.pk, actor=admin_user(), idempotency_key=key)

    def outdated(*args, **kwargs):
        raise StoreOrderError("weight_contract_required")

    monkeypatch.setattr(store_orders, "require_order_contract", outdated)
    replay = delete_store_order(
        order_id=order.pk, actor=admin_user(), idempotency_key=key, contract_version=1
    )
    assert replay.pk == order.pk
    with pytest.raises(StoreOrder.DoesNotExist):
        delete_store_order(
            order_id=order.pk, actor=admin_user(), idempotency_key=uuid4(), contract_version=1
        )


def test_admin_created_orders_never_earn_referral_points(
    admin, store_product, payment_settings, monkeypatch
):
    from commerce import store_orders
    from tests.test_admin_store_order_creation import confirm, order_body

    monkeypatch.setattr(store_orders, "store_referral_rewards_active", lambda: True)
    response = admin.post(ORDERS, confirm(admin, order_body(store_product)), format="json")
    assert response.status_code == 201, response.data
    saved = StoreOrder.objects.get(pk=response.data["data"]["id"])
    assert saved.referral_rewards_eligible is False
