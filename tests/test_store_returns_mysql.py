"""Approving a return at real database locks."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from django.db import connection, transaction

from commerce.coins import coin_balance
from commerce.models import CoinTransaction, StoreStockMovement
from commerce.store_orders import StoreOrderError
from commerce.store_returns import approve_store_return
from farms.models import FarmProductStockBatch
from identity.models import User
from memberships.models import Membership
from tests.test_store_orders import attach_active_membership
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_returns import actor as actor
from tests.test_store_returns import buyer_order

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="Requires real MySQL row locks"),
]
LOCK_TIMEOUT = 10


def approve(order, actor):
    return approve_store_return(
        order_id=order.pk,
        actor=actor,
        idempotency_key=uuid.uuid4(),
        lines=[{"line_id": order.lines.get().pk, "quantity": 2, "disposition": "restock"}],
        expected_refund_vnd=90_000,
        reason="Dập",
    )


def test_two_admins_approving_at_once_return_the_order_once(store_product, actor):
    order, buyer = buyer_order(store_product, actor)

    def decide(_):
        try:
            approve(order, actor)
            return "approved"
        except StoreOrderError as error:
            return error.code
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(decide, range(2)))

    assert results == ["approved", "store_order_state_conflict"]
    assert StoreStockMovement.objects.filter(kind="restock").count() == 1
    assert CoinTransaction.objects.count() == 1
    assert coin_balance(buyer) == 90_000


def run_against_a_csa_purchase(operation, *, buyer, batch_id):
    """Run ``operation`` while a purchase holds the buyer's row and then wants the memberships.

    The operation must wait for the buyer before it holds any stock; otherwise the two cross.
    """
    buyer_locked, operation_waits = Event(), Event()

    def purchase():
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=buyer.pk)
                buyer_locked.set()
                assert operation_waits.wait(LOCK_TIMEOUT), "the operation never asked for the buyer"
                assert Membership.objects.select_for_update().filter(user=buyer).get()
                # Fails at once when the waiting operation already holds the stock.
                FarmProductStockBatch.objects.select_for_update(nowait=True).get(pk=batch_id)
        finally:
            buyer_locked.set()
            connection.close()

    def watched():
        def watch(execute, sql, params, many, context):
            asked = {str(value).replace("-", "") for value in params or ()}
            if "LOCK IN SHARE MODE" in sql and buyer.pk.hex in asked:
                operation_waits.set()
            return execute(sql, params, many, context)

        try:
            assert buyer_locked.wait(LOCK_TIMEOUT)
            with connection.execute_wrapper(watch):
                return operation()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        bought, done = pool.submit(purchase), pool.submit(watched)
        bought.result()
        return done.result()


def test_an_approval_waits_for_a_csa_purchase_before_it_holds_stock(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    attach_active_membership(buyer, store_product)
    batch_id = order.lines.get().stock_allocations.get().batch_id

    approved = run_against_a_csa_purchase(
        lambda: approve(order, actor), buyer=buyer, batch_id=batch_id
    )

    assert approved.status == "returned"
    assert coin_balance(buyer) == 90_000
