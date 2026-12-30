"""Orders paid with coins at real database locks."""

from functools import partial

import pytest
from django.contrib.auth.models import Group
from django.db import connection

from commerce.coins import coin_balance
from commerce.models import CatalogTreeLock, StoreOrder
from commerce.serializers import StoreCheckoutSerializer
from commerce.store_orders import StoreOrderError, create_store_checkout
from identity.models import AccountStatus
from tests.admin_user_helpers import user_row
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_order_coins import coins_body, give_coins
from tests.test_store_order_coins import earlier as earlier
from tests.test_store_order_coins import pay_with as pay_with
from tests.test_store_orders import attach_active_membership, make_store_product
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_returns_mysql import run_against_a_csa_purchase
from tests.test_store_vouchers import buyer as buyer
from tests.test_store_vouchers import member as member
from tests.test_store_vouchers import prepared
from tests.test_store_vouchers import product as product
from tests.test_store_workflow import cancel

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="Requires real MySQL row locks"),
]


def test_two_checkouts_at_once_share_one_balance(buyer, active_user, product, earlier):
    give_coins(active_user, earlier, 80_000)

    def payload(goods):
        serializer = StoreCheckoutSerializer(data=coins_body(buyer, goods, 80_000, quantity=2))
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    # Separate goods: shared stock would refuse the loser before its coins are counted.
    first, second = (
        partial(create_store_checkout, user=active_user, payload=payload(goods))
        for goods in (product, make_store_product(slug="cabbage"))
    )
    # The catalog lock orders the two requests before either reads the balance.
    placed, refused = run_in_lock_order(first, second, left_first=True, lock_model=CatalogTreeLock)

    assert placed.result()[0].coins_used == 80_000
    with pytest.raises(StoreOrderError) as error:
        refused.result()
    assert error.value.code == "store_requote_required"
    assert error.value.context == {"reason": "coins_changed"}
    assert coin_balance(active_user) == 0
    assert StoreOrder.objects.filter(coins_used__gt=0).count() == 1


def test_a_cancellation_waits_for_a_csa_purchase_before_it_holds_stock(
    pay_with, active_user, product
):
    """Another Admin cancels, so the buyer is locked only for the coins that go back."""
    order = pay_with(80_000, quantity=2)
    admin = user_row(name="Admin", status=AccountStatus.ACTIVE)
    admin.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    prepared(order, admin)
    attach_active_membership(active_user, product)
    batch_id = order.lines.get().stock_allocations.get().batch_id

    cancelled = run_against_a_csa_purchase(
        lambda: cancel(order, admin), buyer=active_user, batch_id=batch_id
    )

    assert cancelled.status == "cancelled"
    assert coin_balance(active_user) == 80_000
