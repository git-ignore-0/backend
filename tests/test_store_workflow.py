"""Goods first, payment on delivery: approval takes stock, the Admin confirms money last."""

import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from commerce import store_orders as services
from commerce.models import StoreOrder, StoreOrderAction, StoreStockMovement
from tests.test_store_orders import guest_payload
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = pytest.mark.django_db
VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")


def checkout(product, *, days=1):
    payload = guest_payload(product)
    payload["delivery_date"] = timezone.localdate(timezone=VIETNAM) + timedelta(days=days)
    response = APIClient().post("/api/v1/public/store-checkouts", payload, format="json")
    assert response.status_code == 201, response.data
    data = response.data["data"]
    return StoreOrder.objects.get(pk=data["id"]), data["guest_access_token"]


def approve(order, actor):
    line = order.lines.get()
    return services.approve_store_order(
        order_id=order.pk,
        actor=actor,
        idempotency_key=uuid.uuid4(),
        allocations=[
            {
                "line_id": line.pk,
                "batch_id": line.product.farm_offers.get().stock_batches.get().pk,
                "quantity": line.quantity,
            }
        ],
    )


def deliver(order, actor):
    return services.deliver_store_order(
        order_id=order.pk, actor=actor, idempotency_key=uuid.uuid4()
    )


def record_payment(order, actor, *, key=None, method="cash", note=""):
    return services.record_store_payment(
        order_id=order.pk,
        actor=actor,
        idempotency_key=key or uuid.uuid4(),
        payment_method=method,
        note=note,
    )


def test_checkout_waits_for_review_until_delivery_end_without_payment_details(store_product):
    order, _ = checkout(store_product)
    assert order.status == "pending_review"
    assert order.payment_status == "unconfirmed"
    assert order.payment_method == ""
    assert order.transfer_content is None
    assert order.account_number_snapshot == ""
    assert order.expires_at == datetime.combine(
        order.delivery_date + timedelta(days=1), time.min, VIETNAM
    )


def test_approval_takes_stock_and_waits_for_delivery_without_deadline(store_product, active_user):
    order, _ = checkout(store_product)
    approved = approve(order, active_user)
    assert approved.status == "pending_delivery"
    assert approved.payment_status == "unconfirmed"
    assert approved.expires_at is None
    assert StoreStockMovement.objects.filter(line__order=order, kind="sale").count() == 1


def test_delivery_then_payment_confirmation_completes_the_order(store_product, active_user):
    order, _ = checkout(store_product)
    approve(order, active_user)
    delivered = deliver(order, active_user)
    assert delivered.status == "delivered"
    assert delivered.payment_status == "unconfirmed"
    key = uuid.uuid4()
    paid = record_payment(order, active_user, key=key, method="bank_transfer", note="Bank app")
    assert paid.status == "completed"
    assert paid.payment_status == "received"
    assert paid.payment_method == "bank_transfer"
    assert paid.payment_received_by == active_user
    assert paid.reconciliation_note == "Bank app"
    replay = record_payment(order, active_user, key=key, method="bank_transfer", note="Bank app")
    assert replay.payment_received_at == paid.payment_received_at
    with pytest.raises(services.StoreOrderError, match="store_idempotency_conflict"):
        record_payment(order, active_user, key=key, method="cash", note="Bank app")
    with pytest.raises(services.StoreOrderError, match="store_payment_state_conflict"):
        record_payment(order, active_user)
    assert StoreOrderAction.objects.filter(order=order, action="record_payment").count() == 1


def test_payment_cannot_be_confirmed_before_delivery(store_product, active_user):
    order, _ = checkout(store_product)
    with pytest.raises(services.StoreOrderError, match="store_payment_state_conflict"):
        record_payment(order, active_user)
    approve(order, active_user)
    with pytest.raises(services.StoreOrderError, match="store_payment_state_conflict"):
        record_payment(order, active_user)
    order.refresh_from_db()
    assert (order.status, order.payment_status, order.payment_method) == (
        "pending_delivery",
        "unconfirmed",
        "",
    )


def test_payment_rolls_back_when_action_write_fails(store_product, active_user, monkeypatch):
    order, _ = checkout(store_product)
    approve(order, active_user)
    deliver(order, active_user)

    def fail(*args, **kwargs):
        raise RuntimeError("action write failed")

    monkeypatch.setattr(services, "_record_action", fail)
    with pytest.raises(RuntimeError, match="action write failed"):
        record_payment(order, active_user)
    order.refresh_from_db()
    assert (order.status, order.payment_status, order.payment_method) == (
        "delivered",
        "unconfirmed",
        "",
    )
    assert order.payment_received_at is None


def test_buyer_cancel_releases_reserved_stock_once(store_product):
    order, token = checkout(store_product)
    key = uuid.uuid4()
    result = services.cancel_pending_store_order(
        order_id=order.pk, user=None, guest_token=token, idempotency_key=key
    )
    assert result.status == "cancelled"
    assert result.payment_status == "unconfirmed"
    assert not result.lines.get().stock_reservations.filter(released_at__isnull=True).exists()
    assert services.active_product_stock_totals([store_product.pk])[store_product.pk] == 10
    replay = services.cancel_pending_store_order(
        order_id=order.pk, user=None, guest_token=token, idempotency_key=key
    )
    assert replay.cancelled_at == result.cancelled_at


@pytest.mark.parametrize("state", ["pending_delivery", "delivered", "completed", "cancelled"])
def test_buyer_can_cancel_only_while_waiting_for_review(store_product, state):
    order, token = checkout(store_product)
    # A completed order has nothing left to collect.
    settled = {"payment_status": "not_required"} if state == "completed" else {}
    StoreOrder.objects.filter(pk=order.pk).update(status=state, **settled)
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        services.cancel_pending_store_order(
            order_id=order.pk, user=None, guest_token=token, idempotency_key=uuid.uuid4()
        )


def test_wrong_guest_and_wrong_owner_cannot_cancel(store_product, active_user):
    order, token = checkout(store_product)
    with pytest.raises(services.StoreOrderError, match="store_order_not_found"):
        services.cancel_pending_store_order(
            order_id=order.pk, user=None, guest_token="wrong", idempotency_key=uuid.uuid4()
        )
    StoreOrder.objects.filter(pk=order.pk).update(buyer_user=active_user)
    with pytest.raises(services.StoreOrderError, match="store_order_not_found"):
        services.cancel_pending_store_order(
            order_id=order.pk, user=None, guest_token=token, idempotency_key=uuid.uuid4()
        )


def test_admin_cancel_requires_reason_and_restocks_approved_goods_once(store_product, active_user):
    order, _ = checkout(store_product)
    with pytest.raises(services.StoreOrderError, match="store_cancellation_reason_required"):
        services.cancel_store_order(
            order_id=order.pk, actor=active_user, idempotency_key=uuid.uuid4(), reason=" "
        )
    approve(order, active_user)
    assert services.active_product_stock_totals([store_product.pk])[store_product.pk] == 8
    key = uuid.uuid4()
    result = services.cancel_store_order(
        order_id=order.pk, actor=active_user, idempotency_key=key, reason="Insufficient supply"
    )
    assert result.status == "cancelled"
    assert result.payment_status == "unconfirmed"
    assert result.cancelled_by == active_user
    services.cancel_store_order(
        order_id=order.pk, actor=active_user, idempotency_key=key, reason="Insufficient supply"
    )
    assert services.active_product_stock_totals([store_product.pk])[store_product.pk] == 10
    assert StoreStockMovement.objects.filter(line__order=order, kind="restock").count() == 1


@pytest.mark.parametrize("paid", [False, True])
def test_admin_cannot_cancel_after_delivery(store_product, active_user, paid):
    order, _ = checkout(store_product)
    approve(order, active_user)
    deliver(order, active_user)
    if paid:
        record_payment(order, active_user)
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        services.cancel_store_order(
            order_id=order.pk, actor=active_user, idempotency_key=uuid.uuid4(), reason="Late"
        )


def test_cancel_rolls_back_resources_when_action_write_fails(
    store_product, active_user, monkeypatch
):
    order, _ = checkout(store_product)
    approve(order, active_user)

    def fail(*args, **kwargs):
        raise RuntimeError("injected ledger failure")

    monkeypatch.setattr(services, "_record_action", fail)
    with pytest.raises(RuntimeError, match="injected ledger failure"):
        services.cancel_store_order(
            order_id=order.pk, actor=active_user, idempotency_key=uuid.uuid4(), reason="Stop"
        )
    order.refresh_from_db()
    assert order.status == "pending_delivery"
    assert services.active_product_stock_totals([store_product.pk])[store_product.pk] == 8
    assert not StoreStockMovement.objects.filter(line__order=order, kind="restock").exists()


def test_expiry_cancels_unreviewed_order_at_delivery_end(store_product, monkeypatch):
    order, _ = checkout(store_product)
    late = datetime.combine(order.delivery_date + timedelta(days=2), time.min, VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: late)
    assert services.expire_store_orders() == 1
    order.refresh_from_db()
    assert order.status == "cancelled"
    assert order.cancellation_reason == "delivery_date_expired"
    assert services.expire_store_orders() == 0
    assert not order.lines.get().stock_reservations.filter(released_at__isnull=True).exists()


@pytest.mark.parametrize("state", ["pending_delivery", "delivered"])
def test_approved_and_delivered_orders_never_expire(store_product, active_user, monkeypatch, state):
    order, _ = checkout(store_product)
    approve(order, active_user)
    if state == "delivered":
        deliver(order, active_user)
    monkeypatch.setattr(
        timezone,
        "now",
        lambda: datetime.combine(order.delivery_date + timedelta(days=3), time.min, VIETNAM),
    )
    assert services.expire_store_orders() == 0
    order.refresh_from_db()
    assert order.status == state


@pytest.mark.parametrize("action", ["approve", "cancel", "expire"])
def test_waiting_for_resource_lock_rechecks_clock(store_product, active_user, monkeypatch, action):
    order, token = checkout(store_product)
    old_clock = timezone.now()
    clock = [old_clock]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    original = services._lock_order_memberships

    def delayed_lock(order_to_lock):
        original(order_to_lock)
        clock[0] = order.expires_at

    monkeypatch.setattr(services, "_lock_order_memberships", delayed_lock)
    if action == "expire":
        services.expire_order_if_needed(order.pk, now=old_clock)
    else:
        with pytest.raises(services.StoreOrderError, match="store_order_expired"):
            if action == "approve":
                approve(order, active_user)
            else:
                services.cancel_pending_store_order(
                    order_id=order.pk, user=None, guest_token=token, idempotency_key=uuid.uuid4()
                )
    order.refresh_from_db()
    assert order.status == "cancelled"
    assert order.cancellation_reason == "delivery_date_expired"


def test_goods_approval_rechecks_clock_after_waiting_for_actor_identity_lock(
    store_product, active_user, monkeypatch
):
    order, _ = checkout(store_product)
    clock = [timezone.now()]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    original = services._lock_checkout_identity

    def delayed_actor_lock(actor):
        original(actor)
        clock[0] = order.expires_at

    monkeypatch.setattr(services, "_lock_checkout_identity", delayed_actor_lock)
    with pytest.raises(services.StoreOrderError, match="store_order_expired"):
        approve(order, active_user)
    order.refresh_from_db()
    assert order.status == "cancelled"
    assert order.approved_at is None
    assert not StoreStockMovement.objects.filter(line__order=order).exists()


def member_checkout(user, token, product, *, quantity=3, coupon=None):
    from commerce.models import ShippingAddress

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
    body = {
        "delivery_date": (timezone.localdate(timezone=VIETNAM) + timedelta(days=1)).isoformat(),
        "lines": [{"product_id": str(product.pk), "quantity": quantity, "use_quota": True}],
    }
    if coupon:
        body["coupon_code"] = coupon.code
    response = client.post("/api/v1/public/store-quotes", body, format="json")
    assert response.status_code == 200, response.data
    quote = response.data["data"]
    checkout_body = {
        "delivery_date": body["delivery_date"],
        "idempotency_key": str(uuid.uuid4()),
        "locale": "vi",
        "lines": quote["lines"],
        "shipping_address_updated_at": ShippingAddress.objects.get(
            user=user
        ).updated_at.isoformat(),
        "expected_shipping_fee_vnd": quote["shipping_fee_vnd"],
        "expected_total_vnd": quote["total_vnd"],
    }
    if coupon:
        checkout_body.update(coupon_code=coupon.code, expected_voucher_quote=quote["voucher_quote"])
    response = client.post("/api/v1/public/store-checkouts", checkout_body, format="json")
    assert response.status_code == 201, response.data
    return StoreOrder.objects.get(pk=response.data["data"]["id"])


@pytest.mark.parametrize("quantity,coupon_zero", [(2, False), (3, False), (3, True)])
def test_quota_and_voucher_commit_at_goods_then_reverse_once_on_cancel(
    store_product,
    active_user,
    access_token,
    supported_area,
    quantity,
    coupon_zero,
):
    from memberships.models import (
        CouponUsage,
        CSACoupon,
        MembershipCycleQuota,
        MembershipUsageReversal,
    )
    from tests.test_store_orders import attach_active_membership

    attach_active_membership(active_user, store_product)
    supported_area.shipping_fee_vnd = 0
    supported_area.save(update_fields=["shipping_fee_vnd"])
    coupon = None
    if coupon_zero:
        coupon = CSACoupon.objects.create(
            code="FULLCASH",
            application_scope="store",
            discount_type="fixed",
            discount_value=45_000,
            starts_at=timezone.now() - timedelta(days=1),
            expires_at=timezone.now() + timedelta(days=1),
        )
    order = member_checkout(
        active_user, access_token, store_product, quantity=quantity, coupon=coupon
    )
    assert order.status == "pending_review"
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    assert order.lines.get().quota_reservations.get().released_at is None
    approved = approve(order, active_user)
    assert approved.status == "pending_delivery"
    assert MembershipCycleQuota.objects.get().remaining_units == 0
    assert order.lines.get().quota_reservations.get().consumed_at is not None
    key = uuid.uuid4()
    services.cancel_store_order(
        order_id=order.pk, actor=active_user, idempotency_key=key, reason="Supply withdrawn"
    )
    services.cancel_store_order(
        order_id=order.pk, actor=active_user, idempotency_key=key, reason="Supply withdrawn"
    )
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    assert MembershipUsageReversal.objects.count() == 1
    assert services.active_product_stock_totals([store_product.pk])[store_product.pk] == 10
    if coupon:
        coupon.refresh_from_db()
        assert coupon.used_count == 0
        assert CouponUsage.objects.get(store_order=order).released_at is not None


def test_zero_total_order_completes_on_delivery(
    store_product, active_user, access_token, supported_area
):
    from tests.test_store_orders import attach_active_membership

    attach_active_membership(active_user, store_product)
    supported_area.shipping_fee_vnd = 0
    supported_area.save(update_fields=["shipping_fee_vnd"])
    order = member_checkout(active_user, access_token, store_product, quantity=2)
    assert (order.total_vnd, order.payment_status) == (0, "not_required")
    approve(order, active_user)
    delivered = deliver(order, active_user)
    assert delivered.status == "completed"
    assert delivered.payment_method == ""
    with pytest.raises(services.StoreOrderError, match="store_payment_state_conflict"):
        record_payment(order, active_user)


def test_cancelled_quota_of_an_ended_term_reverses_to_expired_ledger_once(
    store_product,
    active_user,
    access_token,
    supported_area,
    monkeypatch,
):
    from memberships.models import MembershipCycleQuota, MembershipUsageReversal
    from tests.test_store_orders import attach_active_membership

    attach_active_membership(active_user, store_product)
    order = member_checkout(active_user, access_token, store_product)
    approve(order, active_user)
    quota = MembershipCycleQuota.objects.get()
    now = datetime.combine(quota.cycle.membership.end_date, time.min, VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: now.date())
    key = uuid.uuid4()
    for _ in range(2):
        services.cancel_store_order(
            order_id=order.pk, actor=active_user, idempotency_key=key, reason="Term ended"
        )
    quota.refresh_from_db()
    assert quota.remaining_units == 0
    assert quota.expired_units == 4
    assert MembershipUsageReversal.objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("race", ["approve_cancel", "payment_payment", "deliver_cancel"])
def test_native_row_lock_races_serialize_transitions_and_ledgers(store_product, active_user, race):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection
    from django.db.models import Sum

    if not connection.features.has_select_for_update:
        pytest.skip("Requires native row locks (MySQL/PostgreSQL); SQLite cannot prove this race")
    order, token = checkout(store_product)
    if race != "approve_cancel":
        approve(order, active_user)
    if race == "payment_payment":
        deliver(order, active_user)
    barrier = Barrier(2)

    def invoke(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            if race == "approve_cancel":
                if index == 0:
                    return approve(order, active_user)
                return services.cancel_pending_store_order(
                    order_id=order.pk, user=None, guest_token=token, idempotency_key=uuid.uuid4()
                )
            if race == "deliver_cancel":
                if index == 0:
                    return deliver(order, active_user)
                return services.cancel_store_order(
                    order_id=order.pk,
                    actor=active_user,
                    idempotency_key=uuid.uuid4(),
                    reason="Race",
                )
            return record_payment(order, active_user)
        except services.StoreOrderError as error:
            return error.code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(invoke, (0, 1)))
    assert all(
        not isinstance(outcome, str)
        or outcome in {"store_order_state_conflict", "store_payment_state_conflict"}
        for outcome in outcomes
    )
    order.refresh_from_db()
    if race == "payment_payment":
        assert order.status == "completed"
        assert StoreOrderAction.objects.filter(order=order, action="record_payment").count() == 1
    if order.status == "cancelled":
        sold = (
            StoreStockMovement.objects.filter(line__order=order, kind="sale").aggregate(
                total=Sum("quantity")
            )["total"]
            or 0
        )
        restored = (
            StoreStockMovement.objects.filter(line__order=order, kind="restock").aggregate(
                total=Sum("quantity")
            )["total"]
            or 0
        )
        assert restored == sold
