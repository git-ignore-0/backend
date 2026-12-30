"""Paying an order with coins: spent when it is placed, given back when it owes less."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from commerce import store_orders
from commerce.coins import change_coins, coin_balance
from commerce.models import CoinTransaction, StoreOrder, StoreOrderAction
from commerce.serializers import StoreRecordPaymentSerializer
from commerce.store_lines_edit import edit_store_order_lines, preview_store_order_line_edit
from commerce.store_returns import approve_store_return
from identity.models import User
from tests.admin_user_helpers import second_admin
from tests.db_assertions import rejected_by_check
from tests.test_store_orders import guest_payload, make_store_product
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_vouchers import admin as admin
from tests.test_store_vouchers import buyer as buyer
from tests.test_store_vouchers import (
    checkout_body,
    error_code,
    fresh_rate_limits,  # noqa: F401
    member_checkout,
    plain_order,
    prepared,
    quoted,
    submit,
)
from tests.test_store_vouchers import member as member
from tests.test_store_vouchers import product as product
from tests.test_store_workflow import (
    cancel,
    confirm,
    deliver,
    prepare,
    record_payment,
    start_delivery,
)

pytestmark = pytest.mark.django_db

# A member's order here: 4 x 100,000 of goods and 30,000 shipping.
TOTAL = 430_000


def give_coins(user, order, amount):
    """Coins from an earlier return; ``order`` is only what the ledger row points at."""
    return change_coins(
        user=user,
        kind="return_refund",
        amount=amount,
        order=order,
        actor=None,
        idempotency_key=uuid.uuid4(),
    )


def coins_body(client, product, coins, **options):
    return {**checkout_body(quoted(client, product, **options)), "expected_coins_used": coins}


@pytest.fixture
def earlier(store_product, payment_settings):
    """Some other order for the ledger, placed on goods of its own."""
    return plain_order(make_store_product(slug="onion"))


@pytest.fixture
def pay_with(buyer, active_user, product, earlier):
    """Place a member's order that uses ``coins``, from a balance of ``balance``."""

    def place(coins, *, balance=None, **options):
        give_coins(active_user, earlier, balance or coins)
        response = submit(buyer, coins_body(buyer, product, coins, **options))
        assert response.status_code == 201, response.data
        return StoreOrder.objects.get(pk=response.json()["data"]["id"])

    return place


@pytest.fixture
def approver():
    """``admin`` is the buyer here, and nobody approves the return of their own order."""
    return second_admin()


def ledger(order):
    rows = CoinTransaction.objects.filter(order=order).order_by("created_at")
    return [(row.kind, row.amount) for row in rows]


@pytest.mark.parametrize("balance,used,left", [(115_000, 115_000, 0), (500_000, TOTAL, 70_000)])
def test_checkout_spends_as_many_coins_as_it_can(
    buyer, active_user, product, earlier, balance, used, left
):
    give_coins(active_user, earlier, balance)

    response = submit(buyer, coins_body(buyer, product, used))

    assert response.status_code == 201, response.data
    data = response.json()["data"]
    assert data["total_vnd"] == str(TOTAL)
    assert data["coins_used"] == str(used)
    assert data["amount_due_vnd"] == str(TOTAL - used)
    # The total can still change until the goods are prepared.
    assert (data["payment_status"], data["payment_method"]) == ("unconfirmed", None)
    assert coin_balance(active_user) == left
    assert ledger(data["id"]) == [("order_payment", -used)]


def test_checkout_without_the_field_keeps_the_coins(buyer, active_user, product, earlier):
    give_coins(active_user, earlier, 115_000)

    order = member_checkout(buyer, product)

    assert (order.coins_used, order.amount_due_vnd) == (0, TOTAL)
    assert coin_balance(active_user) == 115_000


@pytest.mark.parametrize(
    "balance,expected",
    [
        (50_000, 115_000),  # spent elsewhere meanwhile
        (150_000, 115_000),  # a return was approved meanwhile
        (500_000, TOTAL + 1),
    ],
)
def test_checkout_refuses_coins_the_buyer_did_not_see(
    buyer, active_user, product, earlier, balance, expected
):
    give_coins(active_user, earlier, balance)

    response = submit(buyer, coins_body(buyer, product, expected))

    assert (response.status_code, error_code(response)) == (409, "store_requote_required")
    assert response.json()["errors"][0]["context"] == {"reason": "coins_changed"}
    assert StoreOrder.objects.count() == 1
    assert coin_balance(active_user) == balance


def test_replaying_a_checkout_spends_once(buyer, active_user, product, earlier):
    give_coins(active_user, earlier, 115_000)
    body = coins_body(buyer, product, 115_000)

    first, again = submit(buyer, body), submit(buyer, body)

    assert (first.status_code, again.status_code) == (201, 200)
    assert ledger(first.json()["data"]["id"]) == [("order_payment", -115_000)]
    assert coin_balance(active_user) == 0


def test_a_guest_cannot_send_coins(product):
    body = {**guest_payload(product), "expected_coins_used": 1_000}

    response = APIClient().post("/api/v1/public/store-checkouts", body, format="json")

    assert response.status_code == 400
    assert not StoreOrder.objects.exists()


def test_the_database_keeps_coins_within_the_total_and_with_an_account(buyer, product, earlier):
    member_order = member_checkout(buyer, product)
    rows = StoreOrder.objects.filter(pk=member_order.pk)
    with rejected_by_check(rows, "store_order_coins_within_total"):
        rows.update(coins_used=TOTAL + 1)
    guest = StoreOrder.objects.filter(pk=earlier.pk)
    with rejected_by_check(guest, "store_order_coins_need_account"):
        guest.update(coins_used=1)


def edit(order, actor, quantity):
    line = order.lines.get()
    return edit_store_order_lines(
        order_id=order.pk,
        actor=actor,
        idempotency_key=uuid.uuid4(),
        lines=[{"line_id": line.pk, "quantity": quantity}],
        expected_updated_at=StoreOrder.objects.get(pk=order.pk).updated_at,
    )


def test_a_short_preparation_gives_the_surplus_back_and_settles(pay_with, admin):
    order = prepared(pay_with(TOTAL), admin, quantity=1)

    assert (order.total_vnd, order.coins_used, order.amount_due_vnd) == (130_000, 130_000, 0)
    assert (order.payment_status, order.payment_method) == ("received", "coins")
    assert order.payment_received_at == order.prepared_at
    assert order.payment_received_by is None
    assert ledger(order) == [("order_payment", -TOTAL), ("order_release", 300_000)]
    assert coin_balance(admin) == 300_000


def test_coins_within_the_prepared_total_all_stay(pay_with, admin):
    order = prepared(pay_with(115_000), admin, quantity=1)

    assert (order.coins_used, order.amount_due_vnd) == (115_000, 15_000)
    assert (order.payment_status, order.payment_method) == ("unconfirmed", "")
    assert coin_balance(admin) == 0


def test_a_smaller_edit_gives_the_surplus_back_but_waits_for_preparation(pay_with, admin):
    order = edit(confirm(pay_with(TOTAL), admin), admin, 3)

    assert (order.total_vnd, order.coins_used) == (330_000, 330_000)
    assert order.payment_status == "unconfirmed"
    assert coin_balance(admin) == 100_000


def test_a_bigger_total_does_not_take_more_coins(pay_with, admin):
    order = confirm(pay_with(TOTAL, balance=600_000), admin)

    order = edit(order, admin, 5)

    assert (order.coins_used, order.amount_due_vnd) == (TOTAL, 100_000)
    assert prepare(order, admin).payment_status == "unconfirmed"
    assert coin_balance(admin) == 170_000


def test_previewing_an_edit_moves_no_coins(pay_with, admin):
    order = confirm(pay_with(TOTAL), admin)

    shown = preview_store_order_line_edit(
        order_id=order.pk,
        actor=admin,
        lines=[{"line_id": order.lines.get().pk, "quantity": 1}],
        expected_updated_at=StoreOrder.objects.get(pk=order.pk).updated_at,
        render=lambda edited, _: edited.coins_used,
    )

    assert shown == 130_000
    assert ledger(order) == [("order_payment", -TOTAL)]
    assert coin_balance(admin) == 0


def test_an_order_left_with_nothing_to_pay_keeps_no_coins(pay_with, admin):
    order = pay_with(TOTAL)
    order.shipping_fee_vnd = 0

    store_orders.settle_order(order, [], actor=admin, prepared_at=timezone.now())

    assert (order.total_vnd, order.coins_used) == (0, 0)
    assert (order.payment_status, order.payment_method) == ("not_required", "")
    assert coin_balance(admin) == TOTAL


def test_editing_twice_then_cancelling_returns_each_coin_once(pay_with, admin):
    order = confirm(pay_with(TOTAL), admin)
    order = edit(edit(order, admin, 3), admin, 2)

    cancel(order, admin)

    assert [amount for _, amount in ledger(order)] == [-TOTAL, 100_000, 100_000, 230_000]
    assert coin_balance(admin) == TOTAL


def test_a_buyer_cancellation_returns_the_coins(pay_with, buyer, active_user):
    order = pay_with(115_000)

    for _ in range(2):
        response = buyer.post(
            f"/api/v1/public/store-orders/{order.pk}/cancel",
            {"idempotency_key": str(order.pk)},
            format="json",
        )
        assert response.status_code == 200, response.data

    # What the order used stays on it; the ledger shows it given back.
    assert response.json()["data"]["coins_used"] == "115000"
    assert ledger(order) == [("order_payment", -115_000), ("order_release", 115_000)]
    assert coin_balance(active_user) == 115_000


def test_cancelling_an_order_paid_only_in_coins_needs_no_cash_refund(pay_with, admin):
    order = prepared(pay_with(TOTAL), admin)

    order = cancel(order, admin)

    assert (order.status, order.payment_status) == ("cancelled", "refunded")
    assert coin_balance(admin) == TOTAL


def test_cancelling_an_order_paid_in_coins_and_cash_still_asks_for_the_cash(pay_with, admin):
    order = record_payment(prepared(pay_with(115_000), admin), admin)

    with pytest.raises(store_orders.StoreOrderError, match="store_refund_confirmation_required"):
        cancel(order, admin)
    assert coin_balance(admin) == 0
    store_orders.cancel_store_order(
        order_id=order.pk,
        actor=admin,
        idempotency_key=uuid.uuid4(),
        reason="Hết hàng",
        refund_confirmed=True,
    )

    assert coin_balance(admin) == 115_000


def test_payment_and_qr_ask_only_for_what_is_due(pay_with, admin):
    order = prepared(pay_with(115_000), admin)

    qr = store_orders.store_order_payment_qr(order)
    assert qr["amount_vnd"] == qr["qr_payload"]["amount"] == 315_000

    record_payment(order, admin)
    action = StoreOrderAction.objects.get(order=order, action="record_payment")
    assert action.context["amount_vnd"] == 315_000


def test_an_order_covered_by_coins_has_nothing_to_collect_and_completes(pay_with, admin):
    order = prepared(pay_with(TOTAL), admin)

    assert store_orders.store_order_payment_qr(order) is None
    assert "record_payment" not in store_orders.allowed_order_actions(order, admin=True)
    assert deliver(start_delivery(order, admin), admin).status == "completed"


def test_an_admin_cannot_record_coins_as_the_payment():
    assert not StoreRecordPaymentSerializer(
        data={"idempotency_key": uuid.uuid4(), "payment_method": "coins"}
    ).is_valid()


def test_returning_an_order_paid_in_coins_refunds_the_goods(pay_with, admin, approver):
    order = deliver(start_delivery(prepared(pay_with(TOTAL), admin), admin), admin)

    order = approve_store_return(
        order_id=order.pk,
        actor=approver,
        idempotency_key=uuid.uuid4(),
        lines=[{"line_id": order.lines.get().pk, "quantity": 4, "disposition": "restock"}],
        expected_refund_vnd=400_000,
        reason="Dập",
    )

    assert (order.status, order.payment_status) == ("returned", "refunded")
    assert coin_balance(admin) == 400_000


def test_editing_locks_the_order_without_its_buyer(pay_with, admin):
    """A joined lock takes the buyer before the products, the other way round from the rest."""
    order = confirm(pay_with(80_000), admin)

    with CaptureQueriesContext(connection) as queries:
        edit(order, admin, 1)

    # Quoted by the database's own rule: MySQL and SQLite use different marks.
    orders, users = (
        connection.ops.quote_name(model._meta.db_table) for model in (StoreOrder, User)
    )
    reads = [
        query["sql"]
        for query in queries
        if query["sql"].startswith("SELECT") and f"FROM {orders} " in query["sql"]
    ]
    assert reads
    assert not [sql for sql in reads if users in sql]


def test_coins_go_round_from_a_return_to_the_next_order(
    pay_with, buyer, active_user, admin, approver, product
):
    """Every step leaves the balance equal to its history."""

    def balance():
        rows = CoinTransaction.objects.filter(user=active_user).order_by("created_at")
        total = 0
        for row in rows:
            total += row.amount
            assert row.balance_after == total
        assert coin_balance(active_user) == total
        return total

    first = confirm(pay_with(115_000), admin)
    first = edit(first, admin, 3)
    first = deliver(start_delivery(prepare(first, admin), admin), admin)
    first = record_payment(first, admin)
    assert (first.status, balance()) == ("completed", 0)

    first = approve_store_return(
        order_id=first.pk,
        actor=approver,
        idempotency_key=uuid.uuid4(),
        lines=[{"line_id": first.lines.get().pk, "quantity": 2, "disposition": "restock"}],
        expected_refund_vnd=200_000,
        reason="Dập",
    )
    assert (first.status, balance()) == ("completed", 200_000)

    response = submit(buyer, coins_body(buyer, product, 200_000))
    assert response.status_code == 201, response.data
    second = StoreOrder.objects.get(pk=response.json()["data"]["id"])
    assert (second.amount_due_vnd, balance()) == (TOTAL - 200_000, 0)

    second = edit(confirm(second, admin), admin, 1)
    assert (second.total_vnd, second.coins_used, balance()) == (130_000, 130_000, 70_000)

    cancel(second, admin)
    assert balance() == 200_000
