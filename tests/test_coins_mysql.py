"""Two changes of one account's coins at real database locks."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier

import pytest
from django.db import connection

from commerce.coins import InsufficientCoins, change_coins, coin_balance
from commerce.models import CoinAccount, CoinTransaction
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow import checkout

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


def change(user, order, kind, amount):
    return change_coins(
        user=user,
        kind=kind,
        amount=amount,
        order=order,
        actor=None,
        idempotency_key=uuid.uuid4(),
    )


def test_two_payments_at_once_spend_the_balance_once(store_product, payment_settings, active_user):
    order, _ = checkout(store_product)
    change(active_user, order, "return_refund", 100_000)
    pay = partial(change, active_user, order, "order_payment", -80_000)

    paid, refused = run_in_lock_order(pay, pay, left_first=True, lock_model=CoinAccount)

    assert paid.result().balance_after == 20_000
    with pytest.raises(InsufficientCoins) as error:
        refused.result()
    assert error.value.balance == 20_000
    assert coin_balance(active_user) == 20_000


def test_first_two_refunds_at_once_share_one_account(store_product, payment_settings, active_user):
    order, _ = checkout(store_product)
    together = Barrier(2)

    def refund(_):
        try:
            together.wait(timeout=10)
            return change(active_user, order, "return_refund", 1_000).balance_after
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        balances = sorted(pool.map(refund, range(2)))

    assert balances == [1_000, 2_000]
    assert CoinAccount.objects.count() == 1
    assert CoinTransaction.objects.count() == 2
