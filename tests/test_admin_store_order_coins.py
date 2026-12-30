"""Coins on orders an Admin records for a member: the buyer's own coins, once they agree."""

import pytest

from commerce.coins import change_coins, coin_balance
from commerce.models import CoinTransaction, StoreOrder
from memberships.models import MembershipCycleQuota
from tests.admin_user_helpers import admin_client
from tests.test_admin_store_order_creation import ORDERS, QUOTE, confirm, recorded_body
from tests.test_admin_store_order_creation import buyer as buyer
from tests.test_admin_store_order_creation import create_recorded as create
from tests.test_store_order_coins import earlier as earlier
from tests.test_store_order_coins import give_coins, ledger
from tests.test_store_orders import attach_active_membership
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_vouchers import error_code
from tests.test_store_workflow_api import act, prepare
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

# 2 x 40,000 of goods and 25,000 shipping.
TOTAL = 105_000


def coins_body(product, buyer, **changes):
    return recorded_body(product, buyer=buyer, use_coins=True, **changes)


@pytest.mark.parametrize("balance,used", [(0, 0), (50_000, 50_000), (500_000, TOTAL)])
def test_the_quote_reports_coins_only_when_asked(
    admin, buyer, store_product, earlier, balance, used
):
    if balance:
        give_coins(buyer, earlier, balance)

    asked = admin.post(QUOTE, coins_body(store_product, buyer), format="json")
    plain = admin.post(QUOTE, recorded_body(store_product, buyer=buyer), format="json")

    assert asked.data["data"]["coins_used"] == str(used)
    assert asked.data["data"]["total_vnd"] == str(TOTAL)
    # An older CMS refuses fields it does not know.
    assert "coins_used" not in plain.data["data"]
    assert coin_balance(buyer) == balance


def test_a_quote_without_a_total_has_no_coins_yet(admin, buyer, store_product, earlier):
    give_coins(buyer, earlier, 50_000)
    store_product.status = "discontinued"
    store_product.is_published = False
    store_product.is_active = False
    store_product.save(update_fields=["status", "is_published", "is_active"])
    body = coins_body(store_product, buyer, status="delivered")
    del body["lines"][0]["unit_price_vnd"]

    data = admin.post(QUOTE, body, format="json").data["data"]

    assert data["total_vnd"] is None
    assert data["coins_used"] is None


@pytest.mark.parametrize("status", ["preparing", "delivered"])
def test_the_order_spends_the_buyers_coins(admin, buyer, store_product, earlier, status):
    give_coins(buyer, earlier, 50_000)

    data = create(admin, coins_body(store_product, buyer, status=status))

    assert (data["status"], data["payment_status"]) == (status, "unconfirmed")
    assert (data["coins_used"], data["amount_due_vnd"]) == ("50000", "55000")
    assert ledger(data["id"]) == [("order_payment", -50_000)]
    assert coin_balance(buyer) == 0
    history = admin.get(f"/api/v1/admin/users/{buyer.pk}/coins").json()["data"][0]
    assert history["by_shop"] is True


def test_a_preparing_order_covered_by_coins_waits_for_its_quantities(
    admin, buyer, store_product, earlier
):
    give_coins(buyer, earlier, TOTAL)

    data = create(admin, coins_body(store_product, buyer))

    assert (data["status"], data["payment_status"]) == ("preparing", "unconfirmed")
    done = prepare(admin, data).data["data"]
    assert (done["payment_status"], done["payment_method"]) == ("received", "coins")


def test_a_delivered_order_covered_by_coins_is_completed(admin, buyer, store_product, earlier):
    give_coins(buyer, earlier, TOTAL)

    data = create(admin, coins_body(store_product, buyer, status="delivered"))

    assert (data["status"], data["payment_status"]) == ("completed", "received")
    assert (data["payment_method"], data["payment_received_by"]) == ("coins", None)
    assert data["payment_received_at"] is not None
    assert coin_balance(buyer) == 0


@pytest.mark.parametrize("change", [-20_000, 20_000])
def test_a_changed_balance_asks_the_admin_to_review_again(
    admin, buyer, store_product, earlier, change
):
    give_coins(buyer, earlier, 50_000)
    payload = confirm(admin, coins_body(store_product, buyer))
    if change > 0:
        give_coins(buyer, earlier, change)
    else:
        other = create(admin, recorded_body(store_product, buyer=buyer, quantity=1))
        change_coins(
            user=buyer,
            kind="order_payment",
            amount=change,
            order=StoreOrder.objects.get(pk=other["id"]),
            actor=None,
            idempotency_key=other["id"],
        )
    before = StoreOrder.objects.count()

    response = admin.post(ORDERS, payload, format="json")

    assert (response.status_code, error_code(response)) == (409, "store_requote_required")
    assert StoreOrder.objects.count() == before
    assert coin_balance(buyer) == 50_000 + change


def test_a_guest_order_cannot_use_coins(admin, store_product, payment_settings):
    response = admin.post(QUOTE, recorded_body(store_product, use_coins=True), format="json")
    assert response.status_code == 400


def test_creating_twice_with_one_key_spends_once(admin, buyer, store_product, earlier):
    give_coins(buyer, earlier, 50_000)
    payload = confirm(admin, coins_body(store_product, buyer))

    first = admin.post(ORDERS, payload, format="json")
    again = admin.post(ORDERS, payload, format="json")

    assert (first.status_code, again.status_code) == (201, 200)
    assert CoinTransaction.objects.filter(kind="order_payment").count() == 1
    assert coin_balance(buyer) == 0


@pytest.mark.parametrize("status", ["preparing", "delivered"])
def test_deleting_an_order_paid_in_coins_returns_them(admin, buyer, store_product, earlier, status):
    give_coins(buyer, earlier, TOTAL)
    data = create(admin, coins_body(store_product, buyer, status=status))
    if status == "preparing":
        data = prepare(admin, data).data["data"]
    assert data["payment_status"] == "received"
    assert "delete" in data["allowed_actions"]

    assert act(admin, data, "delete").status_code == 200

    order = StoreOrder.all_objects.get(pk=data["id"])
    assert (order.status, order.payment_status) == ("cancelled", "refunded")
    assert coin_balance(buyer) == TOTAL


def moved_to(admin, data, status):
    """An order recorded as ``preparing``, walked on to ``status``."""
    steps = ["pending_delivery", "shipping", "delivered"]
    if status in steps:
        data = prepare(admin, data).data["data"]
        for step in ["start-delivery", "deliver"][: steps.index(status)]:
            data = act(admin, data, step).data["data"]
    return data


@pytest.mark.parametrize("paid_with", ["coins", "part_coins", "points"])
@pytest.mark.parametrize(
    "status,action", [("shipping", "cancel"), ("shipping", "delete"), ("delivered", "delete")]
)
def test_a_buyer_cannot_take_back_what_paid_for_goods_that_left(
    admin, buyer, store_product, earlier, status, action, paid_with
):
    if paid_with == "points":
        attach_active_membership(buyer, store_product)
        body = recorded_body(store_product, buyer=buyer, quantity=1)
        body["lines"][0]["use_quota"] = True
    else:
        give_coins(buyer, earlier, TOTAL if paid_with == "coins" else 50_000)
        body = coins_body(store_product, buyer)

    def held():
        points = MembershipCycleQuota.objects.filter(cycle__membership__user=buyer).first()
        return coin_balance(buyer), points and points.remaining_units

    before = held()
    data = moved_to(admin, create(admin, body), status)
    spent = held()
    assert spent != before
    own = admin_client(buyer)
    extra = {"reason": "Đổi ý"} if action == "cancel" else {}

    shown = own.get(f"{ORDERS}/{data['id']}").json()["data"]["allowed_actions"]
    listed = {row["id"]: row for row in own.get(ORDERS).json()["data"]}[data["id"]]
    assert action not in shown and action not in listed["allowed_actions"]
    refused = act(own, data, action, **extra)
    assert (refused.status_code, error_code(refused)) == (409, f"store_order_{action}_own")
    assert held() == spent

    assert act(admin, data, action, **extra).status_code == 200
    assert held() == before


@pytest.mark.parametrize("action", ["cancel", "delete"])
@pytest.mark.parametrize("status,coins", [("pending_delivery", TOTAL), ("shipping", 0)])
def test_a_buyer_may_otherwise_undo_their_own_order(
    admin, buyer, store_product, earlier, status, coins, action
):
    """Before the goods leave, or with nothing in the shop's books to hand back."""
    if coins:
        give_coins(buyer, earlier, coins)
    # With nothing in the balance the order simply uses no coins.
    data = moved_to(admin, create(admin, coins_body(store_product, buyer)), status)
    own = admin_client(buyer)

    assert action in own.get(f"{ORDERS}/{data['id']}").json()["data"]["allowed_actions"]
    extra = {"reason": "Đổi ý"} if action == "cancel" else {}
    assert act(own, data, action, **extra).status_code == 200
    assert coin_balance(buyer) == coins


def test_an_order_that_also_took_cash_keeps_its_trail(admin, buyer, store_product, earlier):
    give_coins(buyer, earlier, 50_000)
    data = create(admin, coins_body(store_product, buyer, status="delivered"))
    paid = act(admin, data, "record-payment", payment_method="cash").data["data"]

    assert "delete" not in paid["allowed_actions"]
    assert error_code(act(admin, data, "delete")) == "store_order_delete_paid"
    assert coin_balance(buyer) == 0


def test_coin_payments_count_as_store_revenue_until_cancelled(admin, buyer, store_product, earlier):
    give_coins(buyer, earlier, TOTAL)
    data = create(admin, coins_body(store_product, buyer))
    prepare(admin, data)

    def today():
        row = admin.get("/api/v1/admin/dashboard").json()["data"]["receipts"]["days"][-1]
        return row["store_vnd"], row["store_refund_vnd"]

    # Shipping is never revenue.
    assert today() == ("80000", "0")
    assert act(admin, data, "cancel", reason="Khách đổi ý").status_code == 200
    assert today() == ("80000", "80000")


def test_a_deleted_coin_order_leaves_the_revenue(admin, buyer, store_product, earlier):
    """It was created by mistake, so it counts neither as received nor as refunded."""
    give_coins(buyer, earlier, TOTAL)
    data = create(admin, coins_body(store_product, buyer, status="delivered"))

    assert act(admin, data, "delete").status_code == 200

    row = admin.get("/api/v1/admin/dashboard").json()["data"]["receipts"]["days"][-1]
    assert (row["store_vnd"], row["store_refund_vnd"]) == ("0", "0")
