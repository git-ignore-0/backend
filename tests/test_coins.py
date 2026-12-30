"""The coin ledger: one balance per account, changed in one place."""

import uuid

import pytest

from commerce.coins import CoinConflict, InsufficientCoins, change_coins, coin_balance
from commerce.models import CoinAccount, CoinTransaction
from tests.db_assertions import rejected_by_check
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow import checkout

pytestmark = pytest.mark.django_db


@pytest.fixture
def order(store_product, payment_settings):
    return checkout(store_product)[0]


def change(user, order, kind, amount, *, key=None):
    return change_coins(
        user=user,
        kind=kind,
        amount=amount,
        order=order,
        actor=None,
        idempotency_key=key or uuid.uuid4(),
    )


def test_a_user_without_coins_has_zero_and_no_account(active_user):
    assert coin_balance(active_user) == 0
    assert not CoinAccount.objects.exists()


def test_coins_are_added_then_spent(active_user, order):
    first = change(active_user, order, "return_refund", 115_000)
    second = change(active_user, order, "order_payment", -80_000)
    assert (first.balance_after, second.balance_after) == (115_000, 35_000)
    assert coin_balance(active_user) == 35_000


def test_spending_more_than_the_balance_changes_nothing(active_user, order):
    change(active_user, order, "return_refund", 1_000)
    with pytest.raises(InsufficientCoins) as error:
        change(active_user, order, "order_payment", -1_001)
    assert error.value.balance == 1_000
    assert coin_balance(active_user) == 1_000
    assert CoinTransaction.objects.count() == 1


def test_the_same_key_counts_once(active_user, order):
    key = uuid.uuid4()
    first = change(active_user, order, "return_refund", 5_000, key=key)
    assert change(active_user, order, "return_refund", 5_000, key=key).pk == first.pk
    assert coin_balance(active_user) == 5_000


def test_a_payment_sent_again_counts_once_even_when_the_balance_is_used_up(active_user, order):
    key = uuid.uuid4()
    change(active_user, order, "return_refund", 5_000)
    first = change(active_user, order, "order_payment", -5_000, key=key)
    assert change(active_user, order, "order_payment", -5_000, key=key).pk == first.pk
    assert coin_balance(active_user) == 0


def test_the_same_key_with_other_content_is_refused(active_user, order):
    key = uuid.uuid4()
    change(active_user, order, "return_refund", 5_000, key=key)
    with pytest.raises(CoinConflict):
        change(active_user, order, "return_refund", 6_000, key=key)
    assert coin_balance(active_user) == 5_000


@pytest.mark.parametrize(
    "kind,amount",
    [("return_refund", -1), ("order_release", -1), ("order_payment", 1), ("return_refund", 0)],
)
def test_the_database_refuses_a_wrong_sign(active_user, order, kind, amount):
    with rejected_by_check(CoinTransaction.objects.all(), "store_coin_amount_sign"):
        CoinTransaction.objects.create(
            user=active_user,
            order=order,
            kind=kind,
            amount=amount,
            balance_after=0,
            idempotency_key=uuid.uuid4(),
        )
