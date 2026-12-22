"""Verify checkout and receipt races against real MySQL row locks."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from uuid import uuid4

import pytest
from django.db import connection, transaction

from commerce.admin_store_orders import (
    close_admin_store_order_creation,
    create_admin_store_order,
    quote_admin_store_order,
)
from commerce.models import (
    CatalogTreeLock,
    Product,
    StoreOrder,
    StoreStockReservation,
)
from commerce.serializers import (
    AdminStoreOrderCreateSerializer,
    AdminStoreOrderQuoteSerializer,
    StoreCheckoutSerializer,
)
from commerce.store_orders import StoreOrderError, create_store_checkout
from content.models import AdminCreationReceipt
from tests.test_admin_store_order_creation import buyer as buyer
from tests.test_admin_store_order_creation import order_body
from tests.test_admin_store_order_quota import member as member
from tests.test_product_lifecycle_locking import isolate_side_effects as isolate_side_effects
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import admin as admin

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


def admin_create_payload(actor, product, quantity, kind="new", buyer=None):
    body = order_body(product, quantity=quantity, kind=kind, buyer=buyer)
    quote_request = AdminStoreOrderQuoteSerializer(data=body)
    quote_request.is_valid(raise_exception=True)
    quote = quote_admin_store_order(actor=actor, payload=quote_request.validated_data)
    request = AdminStoreOrderCreateSerializer(
        data={
            **body,
            "confirmation": quote["confirmation"],
            "idempotency_key": str(uuid4()),
        }
    )
    request.is_valid(raise_exception=True)
    return request.validated_data


@pytest.mark.parametrize("admin_first", [True, False])
def test_admin_and_public_checkout_cannot_oversell(
    active_user,
    store_product,
    payment_settings,
    admin_first,
):
    admin_payload = admin_create_payload(active_user, store_product, 6)
    public_request = StoreCheckoutSerializer(data=guest_payload(store_product, quantity=6))
    public_request.is_valid(raise_exception=True)
    admin, public = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=admin_payload),
        partial(create_store_checkout, user=None, payload=public_request.validated_data),
        left_first=admin_first,
        lock_model=CatalogTreeLock,
    )
    winner, loser = (admin, public) if admin_first else (public, admin)
    assert winner.result()[-1] is True
    with pytest.raises(StoreOrderError) as caught:
        loser.result()
    assert caught.value.code in {"store_stock_changed", "store_requote_required"}
    assert StoreOrder.objects.count() == 1
    assert StoreStockReservation.objects.get().quantity == 6
    assert AdminCreationReceipt.objects.count() == int(admin_first)


@pytest.mark.parametrize("kind", ["new", "historical"])
def test_concurrent_admin_replays_commit_one_receipt(
    active_user,
    store_product,
    payment_settings,
    kind,
):
    payload = admin_create_payload(active_user, store_product, 2, kind)
    operation = partial(create_admin_store_order, actor=active_user, payload=payload)
    first, second = run_in_lock_order(
        operation,
        operation,
        left_first=True,
        lock_model=CatalogTreeLock,
    )
    results = [first.result(), second.result()]
    assert [created for _, created in results] == [True, False]
    resource = StoreOrder.objects.get()
    assert all(receipt.resource_id == resource.pk for receipt, _ in results)
    assert AdminCreationReceipt.objects.count() == 1
    if kind == "new":
        assert StoreStockReservation.objects.get().quantity == 2
    else:
        assert not StoreStockReservation.objects.exists()


@pytest.mark.parametrize("new_first", [True, False])
def test_cross_kind_key_conflict_with_a_shared_address(
    active_user, buyer, store_product, payment_settings, new_first
):
    past_product = Product.objects.create(
        category=store_product.category,
        sku="FORMER",
        slug="former",
        unit_size=1,
        unit_label_vi="kg",
        unit_label_en="kg",
        retail_price_vnd=1,
        status="discontinued",
        is_active=False,
    )
    retail = admin_create_payload(active_user, store_product, 2, buyer=buyer)
    historical = admin_create_payload(active_user, past_product, 2, "historical", buyer=buyer)
    historical["idempotency_key"] = retail["idempotency_key"]
    new, past = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=retail),
        partial(create_admin_store_order, actor=active_user, payload=historical),
        left_first=new_first,
        # Both paths serialize on the catalog before either can reach the address.
        lock_model=CatalogTreeLock,
    )
    winner, loser = (new, past) if new_first else (past, new)
    assert winner.result()[1] is True
    with pytest.raises(StoreOrderError) as caught:
        loser.result()
    assert caught.value.code == "store_idempotency_conflict"
    assert (StoreOrder.objects.get().admin_initial_status == "delivered") is not new_first
    assert AdminCreationReceipt.objects.count() == 1


@pytest.mark.parametrize("close_first", [True, False])
def test_close_creation_and_create_arbitrate_the_same_receipt(
    active_user,
    store_product,
    payment_settings,
    close_first,
):
    payload = admin_create_payload(active_user, store_product, 2)
    create = partial(create_admin_store_order, actor=active_user, payload=payload)
    close = partial(
        close_admin_store_order_creation,
        actor=active_user,
        idempotency_key=payload["idempotency_key"],
    )
    receipt_written = Event()
    competing_insert = Event()
    leader, follower = (close, create) if close_first else (create, close)

    def hold_receipt_until_competitor_writes():
        try:
            with transaction.atomic():
                result = leader()
                receipt_written.set()
                assert competing_insert.wait(timeout=10)
            return result
        finally:
            connection.close()

    def watch_insert(execute, sql, params, many, context):
        if sql.startswith("INSERT INTO `content_admincreationreceipt`"):
            competing_insert.set()
        return execute(sql, params, many, context)

    def compete():
        assert receipt_written.wait(timeout=10)
        try:
            with connection.execute_wrapper(watch_insert):
                return follower()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(hold_receipt_until_competitor_writes)
        second = executor.submit(compete)
        result = first.result(timeout=20)
        if close_first:
            assert result.resource_id is None
            with pytest.raises(StoreOrderError, match="store_creation_closed"):
                second.result(timeout=20)
            assert StoreOrder.objects.count() == 0
        else:
            assert second.result(timeout=20).resource_id == result[0].resource_id
            assert StoreOrder.objects.count() == 1
    assert AdminCreationReceipt.objects.count() == 1


def test_concurrent_raised_prepares_never_overspend_points(
    admin, member, store_product, payment_settings
):
    """Two orders of one member raise a line at once; the one free unit of points goes once."""
    from threading import Barrier

    from django.db import close_old_connections

    from commerce import store_orders as services
    from memberships.models import MembershipCycleQuota
    from tests.test_admin_store_order_quota import body_for, create_recorded, grant

    # Three units of points (two each): each order holds one, one unit stays free.
    grant(6)
    orders = [
        StoreOrder.objects.get(
            pk=create_recorded(admin, body_for(store_product, member, quantity=1))["id"]
        )
        for _ in range(2)
    ]
    farm_id = store_product.farm_offers.get().farm_id
    barrier = Barrier(2)

    def invoke(order):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return services.prepare_store_order(
                order_id=order.pk,
                actor=member,
                idempotency_key=uuid4(),
                lines=[{"line_id": order.lines.get().pk, "quantity": 2, "farm_id": farm_id}],
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(invoke, orders))
    assert sorted(order.lines.get().quota_quantity for order in orders) == [1, 2]
    assert MembershipCycleQuota.objects.get().remaining_units == 0
