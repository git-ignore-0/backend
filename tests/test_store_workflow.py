"""The order lifecycle: confirm, prepare the real quantities, ship, deliver, then collect."""

import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from commerce import store_orders as services
from commerce.models import StoreOrder, StoreOrderAction, StoreStockMovement
from commerce.sale_quantity import line_subtotal_vnd
from tests.admin_user_helpers import second_admin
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


def stock(product):
    """What a buyer could still order: physical stock less the holds."""
    from commerce.inventory import inventory_capacity

    return inventory_capacity([product.pk], now=timezone.now()).maximum(product.pk)


def confirm(order, actor, *, key=None):
    return services.confirm_store_order(
        order_id=order.pk, actor=actor, idempotency_key=key or uuid.uuid4()
    )


def prepare(order, actor, *, quantity=None, key=None):
    lines = [
        {
            "line_id": line.pk,
            "quantity": line.quantity if quantity is None else quantity,
            "farm_id": line.product.farm_offers.get().farm_id,
        }
        for line in order.lines.select_related("product")
    ]
    return services.prepare_store_order(
        order_id=order.pk, actor=actor, idempotency_key=key or uuid.uuid4(), lines=lines
    )


def start_delivery(order, actor, *, key=None):
    return services.start_store_delivery(
        order_id=order.pk, actor=actor, idempotency_key=key or uuid.uuid4()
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


def cancel(order, actor, *, key=None, reason="Hết hàng"):
    return services.cancel_store_order(
        order_id=order.pk, actor=actor, idempotency_key=key or uuid.uuid4(), reason=reason
    )


def change_date(order, actor, day, *, key=None):
    return services.change_store_delivery_date(
        order_id=order.pk, actor=actor, idempotency_key=key or uuid.uuid4(), delivery_date=day
    )


def advance(order, actor, status):
    """Move an order through the lifecycle up to ``status``."""
    steps = [
        ("preparing", confirm),
        ("pending_delivery", prepare),
        ("shipping", start_delivery),
        ("delivered", deliver),
    ]
    order_of = ["pending_review", *(reached for reached, _ in steps)]
    for reached, step in steps[order_of.index(order.status) :]:
        if order.status == status:
            break
        order = step(order, actor)
        assert order.status == reached
    return order


def test_checkout_waits_for_review_and_keeps_the_ordered_amounts(store_product):
    order, _ = checkout(store_product)
    line = order.lines.get()
    assert (order.status, order.source, order.payment_status) == (
        "pending_review",
        "customer",
        "unconfirmed",
    )
    assert order.payment_method == ""
    assert (order.ordered_subtotal_vnd, order.ordered_total_vnd) == (90_000, 120_000)
    assert (line.ordered_quantity, line.ordered_cash_quantity, line.ordered_quota_quantity) == (
        2,
        2,
        0,
    )
    assert line.ordered_cash_subtotal_vnd == 90_000
    assert services.allowed_order_actions(order, admin=False) == ["cancel"]
    assert services.allowed_order_actions(order, admin=True) == [
        "confirm",
        "cancel",
        "change_delivery_date",
        "edit_note",
    ]


def test_each_step_moves_forward_once_and_records_who_did_it(store_product, active_user):
    order, _ = checkout(store_product)
    confirmed = confirm(order, active_user)
    assert (confirmed.status, confirmed.confirmed_by) == ("preparing", active_user)
    # Confirming only keeps the stock held.
    assert stock(store_product) == 8
    assert not StoreStockMovement.objects.exists()
    assert services.allowed_order_actions(confirmed, admin=True) == [
        "prepare",
        "cancel",
        "change_delivery_date",
        "edit_note",
        "edit_lines",
    ]
    prepared = prepare(order, active_user)
    assert (prepared.status, prepared.prepared_by) == ("pending_delivery", active_user)
    assert StoreStockMovement.objects.get(kind="sale").quantity == 2
    assert stock(store_product) == 8
    assert services.allowed_order_actions(prepared, admin=True) == [
        "start_delivery",
        "record_payment",
        "cancel",
        "change_delivery_date",
        "edit_note",
    ]
    shipping = start_delivery(order, active_user)
    assert (shipping.status, shipping.shipping_by) == ("shipping", active_user)
    assert services.allowed_order_actions(shipping, admin=True) == [
        "deliver",
        "record_payment",
        "cancel",
        "edit_note",
    ]
    delivered = deliver(order, active_user)
    assert (delivered.status, delivered.payment_status) == ("delivered", "unconfirmed")
    assert services.allowed_order_actions(delivered, admin=True) == ["record_payment", "edit_note"]
    paid = record_payment(order, active_user, method="bank_transfer", note="Bank app")
    assert (paid.status, paid.payment_status, paid.payment_method) == (
        "completed",
        "received",
        "bank_transfer",
    )
    assert paid.reconciliation_note == "Bank app"
    # A guest cannot ask for a return, so the Admin may record one.
    assert services.allowed_order_actions(paid, admin=True) == ["approve_return", "edit_note"]
    assert all(
        value is not None
        for value in (paid.confirmed_at, paid.prepared_at, paid.shipping_at, paid.delivered_at)
    )


@pytest.mark.parametrize(
    "status,action",
    [
        ("pending_review", "prepare"),
        ("pending_review", "start_delivery"),
        ("pending_review", "deliver"),
        ("preparing", "confirm"),
        ("preparing", "start_delivery"),
        ("pending_delivery", "prepare"),
        ("pending_delivery", "deliver"),
        ("shipping", "start_delivery"),
        ("delivered", "deliver"),
    ],
)
def test_actions_from_the_wrong_status_conflict(store_product, active_user, status, action):
    order = advance(checkout(store_product)[0], active_user, status)
    step = {
        "confirm": confirm,
        "prepare": prepare,
        "start_delivery": start_delivery,
        "deliver": deliver,
    }[action]
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        step(order, active_user)
    order.refresh_from_db()
    assert order.status == status


def test_payment_waits_for_the_final_totals_and_is_recorded_once(store_product, active_user):
    order, _ = checkout(store_product)
    for status in ("pending_review", "preparing"):
        order = advance(order, active_user, status)
        with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
            record_payment(order, active_user)
    order = advance(order, active_user, "delivered")
    key = uuid.uuid4()
    paid = record_payment(order, active_user, key=key)
    replay = record_payment(order, active_user, key=key)
    assert replay.payment_received_at == paid.payment_received_at
    with pytest.raises(services.StoreOrderError, match="store_idempotency_conflict"):
        record_payment(order, active_user, key=key, method="bank_transfer")
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        record_payment(order, active_user)
    assert StoreOrderAction.objects.filter(order=order, action="record_payment").count() == 1


@pytest.mark.parametrize("paid_at", ["pending_delivery", "shipping"])
def test_payment_before_delivery_keeps_the_status_and_delivery_completes_the_order(
    store_product, active_user, paid_at
):
    order, _ = checkout(store_product)
    order = advance(order, active_user, paid_at)
    paid = record_payment(order, active_user, method="bank_transfer")
    assert (paid.status, paid.payment_status, paid.payment_method) == (
        paid_at,
        "received",
        "bank_transfer",
    )
    assert paid.payment_received_at is not None
    assert "record_payment" not in services.allowed_order_actions(paid, admin=True)
    if paid_at == "pending_delivery":
        paid = start_delivery(paid, active_user)
    done = deliver(paid, active_user)
    assert (done.status, done.payment_status) == ("completed", "received")


def test_delivery_without_payment_waits_for_it_to_complete(store_product, active_user):
    order, _ = checkout(store_product)
    delivered = advance(order, active_user, "delivered")
    assert (delivered.status, delivered.payment_status) == ("delivered", "unconfirmed")
    assert record_payment(delivered, active_user).status == "completed"


def test_cancelling_a_received_payment_needs_the_refund_confirmation(store_product, active_user):
    order, _ = checkout(store_product)
    order = advance(order, active_user, "pending_delivery")
    paid = record_payment(order, active_user)
    with pytest.raises(services.StoreOrderError, match="store_refund_confirmation_required"):
        cancel(paid, active_user)
    assert StoreOrder.objects.get(pk=order.pk).status == "pending_delivery"
    cancelled = services.cancel_store_order(
        order_id=order.pk,
        actor=active_user,
        idempotency_key=uuid.uuid4(),
        reason="Khách đổi ý",
        refund_confirmed=True,
    )
    assert (cancelled.status, cancelled.payment_status) == ("cancelled", "refunded")
    assert cancelled.payment_method == "cash"
    assert stock(store_product) == 10


def test_cancelling_an_unpaid_order_leaves_the_payment_unconfirmed(store_product, active_user):
    order, _ = checkout(store_product)
    order = advance(order, active_user, "shipping")
    cancelled = cancel(order, active_user)
    assert (cancelled.status, cancelled.payment_status) == ("cancelled", "unconfirmed")


def test_new_actions_replay_their_key_and_reject_a_changed_request(store_product, active_user):
    order, _ = checkout(store_product)
    day = order.delivery_date + timedelta(days=1)
    key = uuid.uuid4()
    change_date(order, active_user, day, key=key)
    assert change_date(order, active_user, day, key=key).delivery_date == day
    with pytest.raises(services.StoreOrderError, match="store_idempotency_conflict"):
        change_date(order, active_user, day + timedelta(days=1), key=key)
    key = uuid.uuid4()
    confirmed = confirm(order, active_user, key=key)
    assert confirm(order, active_user, key=key).confirmed_at == confirmed.confirmed_at
    key = uuid.uuid4()
    prepare(order, active_user, quantity=1, key=key)
    assert prepare(order, active_user, quantity=1, key=key).lines.get().quantity == 1
    with pytest.raises(services.StoreOrderError, match="store_idempotency_conflict"):
        prepare(order, active_user, quantity=2, key=key)
    key = uuid.uuid4()
    shipping = start_delivery(order, active_user, key=key)
    assert start_delivery(order, active_user, key=key).shipping_at == shipping.shipping_at
    actions = StoreOrderAction.objects.filter(order=order).values_list("action", flat=True)
    assert sorted(actions) == ["change_delivery_date", "confirm", "prepare", "start_delivery"]
    assert StoreStockMovement.objects.filter(kind="sale").count() == 1


def test_prepare_takes_less_recomputes_the_total_and_releases_the_rest(store_product, active_user):
    order, _ = checkout(store_product)
    confirm(order, active_user)
    prepared = prepare(order, active_user, quantity=1)
    line = prepared.lines.get()
    assert (line.quantity, line.cash_quantity, line.cash_subtotal_vnd) == (1, 1, 45_000)
    assert (line.ordered_quantity, line.ordered_cash_subtotal_vnd) == (2, 90_000)
    # The fee stays as placed; only the goods change.
    assert (prepared.subtotal_vnd, prepared.shipping_fee_vnd, prepared.total_vnd) == (
        45_000,
        30_000,
        75_000,
    )
    assert (prepared.ordered_subtotal_vnd, prepared.ordered_total_vnd) == (90_000, 120_000)
    assert StoreStockMovement.objects.get(kind="sale").quantity == 1
    assert stock(store_product) == 9
    assert not line.stock_reservations.filter(released_at__isnull=True).exists()


@pytest.mark.parametrize("quantity", [0, 1000])
def test_prepare_rejects_zero_and_above_the_cap(store_product, active_user, quantity):
    order, _ = checkout(store_product)
    confirm(order, active_user)
    with pytest.raises(services.StoreOrderError, match="store_prepare_quantity_invalid") as error:
        prepare(order, active_user, quantity=quantity)
    assert error.value.context["maximum_quantity"] == 999
    order.refresh_from_db()
    assert order.status == "preparing"
    assert stock(store_product) == 8


def test_prepare_takes_more_and_charges_the_extra_at_the_order_price(store_product, active_user):
    order, _ = checkout(store_product)
    confirm(order, active_user)
    # A later price change does not reach the extra units.
    store_product.retail_price_vnd = 99_000
    store_product.save(update_fields=["retail_price_vnd", "updated_at"])
    prepared = prepare(order, active_user, quantity=3)
    line = prepared.lines.get()
    assert (line.quantity, line.quota_quantity, line.cash_quantity, line.cash_subtotal_vnd) == (
        3,
        0,
        3,
        135_000,
    )
    assert line.ordered_quantity == 2
    assert (prepared.subtotal_vnd, prepared.shipping_fee_vnd, prepared.total_vnd) == (
        135_000,
        30_000,
        165_000,
    )
    assert prepared.payment_status == "unconfirmed"
    assert stock(store_product) == 7
    assert StoreStockMovement.objects.get(kind="sale").quantity == 3


def test_prepare_more_than_the_free_stock_is_stale(store_product, active_user):
    order, _ = checkout(store_product)
    payload = guest_payload(store_product, quantity=5, expected_available=8)
    response = APIClient().post("/api/v1/public/store-checkouts", payload, format="json")
    assert response.status_code == 201, response.data
    confirm(order, active_user)
    # The other order holds 5 of the 10, so this one can take 5 at most.
    with pytest.raises(services.StoreOrderError, match="store_allocation_stale") as error:
        prepare(order, active_user, quantity=6)
    assert error.value.context["available_quantity"] == 5
    assert prepare(order, active_user, quantity=5).lines.get().quantity == 5
    assert stock(store_product) == 0


def test_prepare_requires_every_line_and_a_farm_with_stock(store_product, active_user):
    from farms.models import Farm

    order, _ = checkout(store_product)
    confirm(order, active_user)
    line = order.lines.get()
    with pytest.raises(services.StoreOrderError, match="store_allocation_incomplete"):
        services.prepare_store_order(
            order_id=order.pk, actor=active_user, idempotency_key=uuid.uuid4(), lines=[]
        )
    other = Farm.objects.create(name_vi="Nông trại B", name_en="Farm B")
    with pytest.raises(services.StoreOrderError, match="store_allocation_stale"):
        services.prepare_store_order(
            order_id=order.pk,
            actor=active_user,
            idempotency_key=uuid.uuid4(),
            lines=[{"line_id": line.pk, "quantity": 2, "farm_id": other.pk}],
        )
    order.refresh_from_db()
    assert order.status == "preparing"


@pytest.mark.parametrize("weighed", [400, 1_250])
def test_weighed_line_is_charged_what_was_weighed(active_user, supported_area, settings, weighed):
    """Below the Product's minimum or above the order, the weighed amount is what sells."""
    from tests.test_store_orders import make_store_product

    settings.COMMERCE_WEIGHT_ENABLED = True
    product = make_store_product(
        sale_mode="weight", min_order_quantity=500, price=180_500, quantity=2_000
    )
    payload = guest_payload(product)
    total = line_subtotal_vnd("weight", 600, 180_500)
    payload["lines"][0].update(
        sale_mode="weight",
        quantity=600,
        expected_unit_price_vnd=180_500,
        expected_available_quantity=2_000,
    )
    payload.update(expected_total_vnd=total + 30_000)
    response = APIClient().post(
        "/api/v1/public/store-checkouts",
        payload,
        format="json",
        HTTP_X_NFV_COMMERCE_CONTRACT="2",
    )
    assert response.status_code == 201, response.data
    order = StoreOrder.objects.get(pk=response.data["data"]["id"])
    confirm(order, active_user)
    prepared = prepare(order, active_user, quantity=weighed)
    line = prepared.lines.get()
    assert (line.quantity, line.ordered_quantity) == (weighed, 600)
    assert line.cash_subtotal_vnd == line_subtotal_vnd("weight", weighed, 180_500)
    assert prepared.total_vnd == line.cash_subtotal_vnd + 30_000
    assert stock(product) == 2_000 - weighed


@pytest.mark.parametrize("status", ["pending_review", "preparing", "pending_delivery", "shipping"])
def test_admin_cancel_returns_everything_the_order_holds(store_product, active_user, status):
    order = advance(checkout(store_product)[0], active_user, status)
    assert stock(store_product) == 8
    with pytest.raises(services.StoreOrderError, match="store_cancellation_reason_required"):
        cancel(order, active_user, reason=" ")
    key = uuid.uuid4()
    result = cancel(order, active_user, key=key, reason="Giao không thành công")
    assert (result.status, result.cancelled_by) == ("cancelled", active_user)
    assert result.cancellation_reason == "Giao không thành công"
    cancel(order, active_user, key=key, reason="Giao không thành công")
    assert stock(store_product) == 10
    restocks = StoreStockMovement.objects.filter(line__order=order, kind="restock")
    assert restocks.count() == (status in {"pending_delivery", "shipping"})
    assert not order.lines.get().stock_reservations.filter(released_at__isnull=True).exists()


@pytest.mark.parametrize("paid", [False, True])
def test_admin_cannot_cancel_after_delivery(store_product, active_user, paid):
    order = advance(checkout(store_product)[0], active_user, "delivered")
    if paid:
        record_payment(order, active_user)
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        cancel(order, active_user)


def test_cancel_rolls_back_resources_when_action_write_fails(
    store_product, active_user, monkeypatch
):
    order = advance(checkout(store_product)[0], active_user, "pending_delivery")

    def fail(*args, **kwargs):
        raise RuntimeError("injected ledger failure")

    monkeypatch.setattr(services, "_record_action", fail)
    with pytest.raises(RuntimeError, match="injected ledger failure"):
        cancel(order, active_user)
    order.refresh_from_db()
    assert order.status == "pending_delivery"
    assert stock(store_product) == 8
    assert not StoreStockMovement.objects.filter(line__order=order, kind="restock").exists()


def test_buyer_cancel_releases_reserved_stock_once(store_product):
    order, token = checkout(store_product)
    key = uuid.uuid4()
    result = services.cancel_pending_store_order(
        order_id=order.pk, user=None, guest_token=token, idempotency_key=key
    )
    assert (result.status, result.cancellation_reason) == ("cancelled", "buyer_cancelled")
    assert stock(store_product) == 10
    replay = services.cancel_pending_store_order(
        order_id=order.pk, user=None, guest_token=token, idempotency_key=key
    )
    assert replay.cancelled_at == result.cancelled_at


@pytest.mark.parametrize("status", ["preparing", "pending_delivery", "shipping", "delivered"])
def test_buyer_can_cancel_only_while_waiting_for_review(store_product, active_user, status):
    order, token = checkout(store_product)
    order = advance(order, active_user, status)
    assert services.allowed_order_actions(order, admin=False) == []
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


def test_orders_wait_without_a_deadline(store_product, active_user, monkeypatch):
    order, _ = checkout(store_product)
    late = datetime.combine(order.delivery_date + timedelta(days=5), time.min, VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: late)
    services.reconcile_csa_order(order.pk)
    order.refresh_from_db()
    assert order.status == "pending_review"
    assert order.lines.get().stock_reservations.get().released_at is None
    assert confirm(order, active_user).status == "preparing"


@pytest.mark.parametrize("status", ["pending_review", "preparing", "pending_delivery"])
def test_delivery_date_moves_until_shipping_without_touching_fee_or_stock(
    store_product, active_user, status
):
    order = advance(checkout(store_product)[0], active_user, status)
    day = order.delivery_date + timedelta(days=10)
    moved = change_date(order, active_user, day)
    assert (moved.delivery_date, moved.status, moved.shipping_fee_vnd) == (day, status, 30_000)
    assert stock(store_product) == 8
    action = StoreOrderAction.objects.get(order=order, action="change_delivery_date")
    assert action.context["to"] == day.isoformat()


def test_delivery_date_cannot_move_into_the_past_or_once_shipping(store_product, active_user):
    order, _ = checkout(store_product)
    yesterday = timezone.localdate(timezone=VIETNAM) - timedelta(days=1)
    with pytest.raises(services.StoreOrderError, match="store_delivery_date_invalid"):
        change_date(order, active_user, yesterday)
    today = timezone.localdate(timezone=VIETNAM)
    assert change_date(order, active_user, today).delivery_date == today
    order = advance(order, active_user, "shipping")
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        change_date(order, active_user, today + timedelta(days=1))


def member_checkout(user, token, product, *, quantity=3):
    from commerce.models import ShippingAddress

    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
    body = {
        "delivery_date": (timezone.localdate(timezone=VIETNAM) + timedelta(days=1)).isoformat(),
        "lines": [{"product_id": str(product.pk), "quantity": quantity, "use_quota": True}],
    }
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
    response = client.post("/api/v1/public/store-checkouts", checkout_body, format="json")
    assert response.status_code == 201, response.data
    return StoreOrder.objects.get(pk=response.data["data"]["id"])


@pytest.fixture
def member(active_user, store_product, supported_area):
    from tests.test_store_orders import attach_active_membership

    # Two units of quota (2 points each) and the rest in cash.
    attach_active_membership(active_user, store_product)
    supported_area.shipping_fee_vnd = 0
    supported_area.save(update_fields=["shipping_fee_vnd"])
    return active_user


def test_coupon_code_is_no_longer_accepted(store_product, supported_area):
    payload = guest_payload(store_product)
    payload["coupon_code"] = "SALE"
    response = APIClient().post("/api/v1/public/store-checkouts", payload, format="json")
    assert response.status_code == 400
    assert not StoreOrder.objects.exists()


@pytest.mark.parametrize(
    "prepared,quota,cash,remaining",
    [(3, 2, 1, 0), (2, 2, 0, 0), (1, 1, 0, 2)],
)
def test_quota_and_cash_line_gives_up_cash_first(
    store_product, member, access_token, prepared, quota, cash, remaining
):
    from memberships.models import MembershipCycleQuota, MembershipUsageAllocation

    order = member_checkout(member, access_token, store_product, quantity=3)
    line = order.lines.get()
    assert (line.quota_quantity, line.cash_quantity, order.total_vnd) == (2, 1, 45_000)
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    confirm(order, member)
    result = prepare(order, member, quantity=prepared)
    line = result.lines.get()
    assert (line.quota_quantity, line.cash_quantity) == (quota, cash)
    assert line.quota_units == 2 * quota
    assert result.total_vnd == 45_000 * cash
    assert MembershipCycleQuota.objects.get().remaining_units == remaining
    assert MembershipUsageAllocation.objects.get().units == 2 * quota
    reservation = line.quota_reservations.get()
    assert (reservation.units, reservation.consumed_at is not None) == (2 * quota, True)


def test_raised_points_order_pays_the_extra_in_cash(store_product, member, access_token):
    from memberships.models import MembershipCycleQuota

    order = member_checkout(member, access_token, store_product, quantity=2)
    assert (order.total_vnd, order.payment_status) == (0, "not_required")
    confirm(order, member)
    prepared = prepare(order, member, quantity=3)
    line = prepared.lines.get()
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (3, 2, 1)
    assert line.quota_units == 4
    assert MembershipCycleQuota.objects.get().remaining_units == 0
    # Nothing was due before; the extra unit is now owed like any order.
    assert (prepared.total_vnd, prepared.payment_status) == (45_000, "unconfirmed")
    start_delivery(order, member)
    assert deliver(order, member).status == "delivered"


def test_prepared_to_zero_total_completes_on_delivery(store_product, member, access_token):
    order = member_checkout(member, access_token, store_product, quantity=3)
    assert order.payment_status == "unconfirmed"
    confirm(order, member)
    prepared = prepare(order, member, quantity=2)
    assert (prepared.total_vnd, prepared.payment_status) == (0, "not_required")
    start_delivery(order, member)
    delivered = deliver(order, member)
    assert (delivered.status, delivered.payment_method) == ("completed", "")
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        record_payment(order, member)


@pytest.mark.parametrize("status", ["preparing", "pending_delivery", "shipping"])
def test_cancel_returns_held_or_spent_quota_once(store_product, member, access_token, status):
    from memberships.models import MembershipCycleQuota, MembershipUsageReversal

    order = member_checkout(member, access_token, store_product, quantity=2)
    order = advance(order, member, status)
    spent = status != "preparing"
    assert MembershipCycleQuota.objects.get().remaining_units == (0 if spent else 4)
    key = uuid.uuid4()
    # The member is an Admin here, who may not take their own points back once goods left.
    actor = second_admin() if status == "shipping" else member
    cancel(order, actor, key=key)
    cancel(order, actor, key=key)
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    assert MembershipUsageReversal.objects.count() == int(spent)
    assert stock(store_product) == 10


def test_cancelled_quota_of_an_ended_term_reverses_to_expired_ledger_once(
    store_product, member, access_token, monkeypatch
):
    from memberships.models import MembershipCycleQuota, MembershipUsageReversal

    order = member_checkout(member, access_token, store_product)
    advance(order, member, "pending_delivery")
    quota = MembershipCycleQuota.objects.get()
    now = datetime.combine(quota.cycle.membership.end_date, time.min, VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: now.date())
    key = uuid.uuid4()
    for _ in range(2):
        cancel(order, member, key=key, reason="Term ended")
    quota.refresh_from_db()
    assert quota.remaining_units == 0
    assert quota.expired_units == 4
    assert MembershipUsageReversal.objects.count() == 1


def test_prepared_quota_given_back_expires_with_the_term(
    store_product, member, access_token, monkeypatch
):
    from memberships.models import MembershipCycleQuota
    from memberships.services import ensure_due_cycles

    order = member_checkout(member, access_token, store_product, quantity=3)
    confirm(order, member)
    prepare(order, member, quantity=1)
    quota = MembershipCycleQuota.objects.get()
    assert (quota.remaining_units, quota.expired_units) == (2, 0)
    membership = quota.cycle.membership
    now = datetime.combine(membership.end_date, time.min, VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: now.date())
    ensure_due_cycles(membership, as_of=now.date())
    quota.refresh_from_db()
    # The 2 points the smaller order gave back are not held by anything, so they expire.
    assert (quota.remaining_units, quota.expired_units) == (0, 2)


def test_csa_round_order_returns_part_of_its_quota_when_prepared(context):
    from memberships import csa_rounds
    from memberships.models import (
        CSASelection,
        MembershipCycleQuota,
        MembershipUsageOrder,
        MembershipUsageReversal,
    )
    from tests.test_csa_rounds import save

    user, product, _, round_, _ = context
    save(context, quantity=3)
    csa_rounds.process_round(round_.pk, now=round_.closes_at)
    selection = CSASelection.objects.get()
    order = selection.order
    assert (order.source, order.status, order.total_vnd) == ("csa_round", "pending_review", 0)
    assert MembershipCycleQuota.objects.get().remaining_units == 1
    assert "change_delivery_date" not in services.allowed_order_actions(order, admin=True)
    assert "edit_note" in services.allowed_order_actions(order, admin=True)
    services.edit_store_order_note(
        order_id=order.pk,
        actor=user,
        idempotency_key=uuid.uuid4(),
        admin_note="CSA",
        expected_updated_at=order.updated_at,
    )
    order.refresh_from_db()
    assert order.admin_note == "CSA"
    with pytest.raises(services.StoreOrderError, match="store_order_state_conflict"):
        change_date(order, user, timezone.localdate(timezone=VIETNAM) + timedelta(days=1))
    confirm(order, user)
    prepared = prepare(order, user, quantity=1)
    assert prepared.lines.get().quota_quantity == 1
    assert MembershipCycleQuota.objects.get().remaining_units == 3
    assert MembershipUsageReversal.objects.count() == 1
    selection.refresh_from_db()
    assert selection.current_usage.status == "applied"
    assert selection.current_usage.lines.get().units == 1
    assert MembershipUsageOrder.objects.filter(status="reversed").count() == 1
    assert not selection.stock_holds.exists()
    # Cancelling now returns what the order kept and its stock.
    cancel(order, user)
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    assert StoreStockMovement.objects.get(kind="restock").quantity == 1


def _csa_order_for_three(context):
    from memberships import csa_rounds
    from memberships.models import CSASelection
    from tests.test_csa_rounds import save

    user, _, _, round_, _ = context
    save(context, quantity=3)
    csa_rounds.process_round(round_.pk, now=round_.closes_at)
    order = CSASelection.objects.get().order
    confirm(order, user)
    return user, order


def test_raised_csa_order_spends_more_points_then_cash(context):
    from memberships.models import CSASelection, MembershipCycleQuota

    user, order = _csa_order_for_three(context)
    assert MembershipCycleQuota.objects.get().remaining_units == 1
    prepared = prepare(order, user, quantity=5)
    line = prepared.lines.get()
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (5, 4, 1)
    assert line.cash_subtotal_vnd == line.unit_price_vnd_snapshot
    assert MembershipCycleQuota.objects.get().remaining_units == 0
    usage = CSASelection.objects.get().current_usage
    assert (usage.status, usage.lines.get().units) == ("applied", 4)
    assert (prepared.total_vnd, prepared.payment_status) == (
        line.unit_price_vnd_snapshot,
        "unconfirmed",
    )
    start_delivery(order, user)
    assert deliver(order, user).status == "delivered"


def test_raised_csa_order_with_points_left_stays_free(context):
    from memberships.models import MembershipCycleQuota

    user, order = _csa_order_for_three(context)
    prepared = prepare(order, user, quantity=4)
    line = prepared.lines.get()
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (4, 4, 0)
    assert MembershipCycleQuota.objects.get().remaining_units == 0
    assert (prepared.total_vnd, prepared.payment_status) == (0, "not_required")


def test_csa_points_a_lowered_line_gives_up_pay_for_a_raised_line(context):
    from memberships import csa_rounds
    from memberships.models import CSASelection, MembershipCycleQuota
    from tests.test_admin_store_order_quota import clone_product

    user, product, _, round_, _ = context
    other = clone_product(product)
    csa_rounds.save_selection(
        round_id=round_.pk,
        user=user,
        lines=[{"product_id": product.pk, "quantity": 2}, {"product_id": other.pk, "quantity": 2}],
    )
    csa_rounds.process_round(round_.pk, now=round_.closes_at)
    order = CSASelection.objects.get().order
    assert MembershipCycleQuota.objects.get().remaining_units == 0
    confirm(order, user)
    farm_id = product.farm_offers.get().farm_id
    lines = {line.product_id: line for line in order.lines.all()}
    services.prepare_store_order(
        order_id=order.pk,
        actor=user,
        idempotency_key=uuid.uuid4(),
        lines=[
            {"line_id": lines[product.pk].pk, "quantity": 1, "farm_id": farm_id},
            {"line_id": lines[other.pk].pk, "quantity": 3, "farm_id": farm_id},
        ],
    )
    first, second = (order.lines.get(product=item) for item in (product, other))
    assert (first.quota_quantity, first.cash_quantity) == (1, 0)
    assert (second.quantity, second.quota_quantity, second.cash_quantity) == (3, 3, 0)
    assert MembershipCycleQuota.objects.get().remaining_units == 0
    order.refresh_from_db()
    assert (order.total_vnd, order.payment_status) == (0, "not_required")


def test_cancel_after_a_raised_csa_prepare_returns_every_point(context):
    from memberships.models import MembershipCycleQuota

    user, order = _csa_order_for_three(context)
    prepare(order, user, quantity=5)
    cancel(order, user)
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    assert StoreStockMovement.objects.get(kind="restock").quantity == 5


def _prepared_csa_order(context):
    user, order = _csa_order_for_three(context)
    prepare(order, user, quantity=1)
    return user, order


def _at_term_end(monkeypatch, membership):
    now = datetime.combine(membership.end_date, time.min, VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: now.date())
    return now


def test_csa_round_cancel_after_the_term_ends_expires_the_points_it_returns(context, monkeypatch):
    from memberships.models import MembershipCycleQuota
    from memberships.services import expire_ended_quota_batch

    user, order = _prepared_csa_order(context)
    quota = MembershipCycleQuota.objects.get()
    membership = quota.cycle.membership
    now = _at_term_end(monkeypatch, membership)

    cancel(order, user)
    quota.refresh_from_db()
    # Same rule as a Store order: the point it kept can no longer be spent, so it expires.
    assert (quota.remaining_units, quota.expired_units) == (3, 1)
    assert expire_ended_quota_batch(as_of=now.date()) == 1
    quota.refresh_from_db()
    assert (quota.remaining_units, quota.expired_units) == (0, 4)


def test_csa_round_cancel_inside_an_admin_extension_returns_the_points(context, monkeypatch):
    from memberships.models import MembershipCycleQuota

    user, order = _prepared_csa_order(context)
    quota = MembershipCycleQuota.objects.get()
    membership = quota.cycle.membership
    membership.extension_end_date = membership.end_date + timedelta(days=5)
    membership.save(update_fields=["extension_end_date"])
    _at_term_end(monkeypatch, membership)

    cancel(order, user)
    quota.refresh_from_db()
    assert (quota.remaining_units, quota.expired_units) == (4, 0)


@pytest.mark.parametrize("through", ["order", "selection"])
def test_both_csa_cancel_routes_give_back_the_same_before_preparing(context, through):
    from memberships import csa_rounds
    from memberships.models import CSASelection, MembershipCycleQuota
    from tests.test_csa_rounds import save

    user, _, _, round_, _ = context
    save(context, quantity=3)
    csa_rounds.process_round(round_.pk, now=round_.closes_at)
    selection = CSASelection.objects.get()
    assert MembershipCycleQuota.objects.get().remaining_units == 1
    if through == "order":
        cancel(selection.order, user)
    else:
        csa_rounds.cancel_selection(selection_id=selection.pk, actor=user, reason="Cancelled")
    assert MembershipCycleQuota.objects.get().remaining_units == 4
    selection.refresh_from_db()
    selection.order.refresh_from_db()
    assert (selection.state, selection.order.status) == ("cancelled", "cancelled")


def test_selection_cancel_is_refused_once_the_order_took_stock(context):
    from memberships import csa_rounds
    from memberships.models import CSASelection

    user, order = _prepared_csa_order(context)
    selection = CSASelection.objects.get()
    with pytest.raises(csa_rounds.CSARoundError, match="csa_order_already_allocated"):
        csa_rounds.cancel_selection(selection_id=selection.pk, actor=user, reason="Late")
    # The order screen is the way to cancel it: it also puts the stock back.
    cancel(order, user)
    assert StoreStockMovement.objects.filter(kind="restock").count() == 1


def test_csa_round_order_cannot_be_reopened_once_confirmed(context):
    from memberships import csa_rounds
    from memberships.models import CSASelection
    from tests.test_csa_rounds import save

    user, _, _, round_, now = context
    save(context, quantity=2)
    csa_rounds.process_round(round_.pk, now=round_.closes_at)
    selection = CSASelection.objects.get()
    confirm(selection.order, user)
    with pytest.raises(csa_rounds.CSARoundError, match="csa_selection_locked"):
        csa_rounds.reopen_selection(
            selection_id=selection.pk,
            actor=user,
            deadline=round_.closes_at + timedelta(hours=1),
            now=round_.closes_at,
        )


@pytest.fixture
def context(active_user, store_product, monkeypatch):
    from tests.test_csa_rounds import context as csa_context

    return csa_context.__wrapped__(active_user, store_product, monkeypatch)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("race", ["prepare_cancel", "payment_payment", "deliver_cancel"])
def test_native_row_lock_races_serialize_transitions_and_ledgers(store_product, active_user, race):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection
    from django.db.models import Sum

    if not connection.features.has_select_for_update:
        pytest.skip("Requires native row locks (MySQL/PostgreSQL); SQLite cannot prove this race")
    order, _ = checkout(store_product)
    order = advance(
        order,
        active_user,
        {"prepare_cancel": "preparing", "deliver_cancel": "shipping"}.get(race, "delivered"),
    )
    barrier = Barrier(2)

    def invoke(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            if race == "payment_payment":
                return record_payment(order, active_user)
            if index == 1:
                return cancel(order, active_user, reason="Race")
            if race == "prepare_cancel":
                return prepare(order, active_user)
            return deliver(order, active_user)
        except services.StoreOrderError as error:
            return error.code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(invoke, (0, 1)))
    assert all(
        not isinstance(outcome, str) or outcome == "store_order_state_conflict"
        for outcome in outcomes
    )
    order.refresh_from_db()
    if race == "payment_payment":
        assert order.status == "completed"
        assert StoreOrderAction.objects.filter(order=order, action="record_payment").count() == 1
    if order.status == "cancelled":
        moved = StoreStockMovement.objects.filter(line__order=order)
        sold = moved.filter(kind="sale").aggregate(total=Sum("quantity"))["total"] or 0
        restored = moved.filter(kind="restock").aggregate(total=Sum("quantity"))["total"] or 0
        assert restored == sold
