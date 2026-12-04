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
    ShippingAddress,
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreStockAllocation,
    StoreStockMovement,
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
from tests.test_admin_store_order_creation import order_body, unified_body
from tests.test_product_lifecycle_locking import isolate_side_effects as isolate_side_effects
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


def admin_create_payload(actor, product, quantity, kind="new", buyer=None):
    if kind == "unified":
        body = unified_body(product, buyer=buyer)
        body["lines"][0]["quantity"] = quantity
    else:
        body = order_body(product, quantity=quantity, kind=kind, buyer=buyer)
    return confirmed_payload(actor, body)


def confirmed_payload(actor, body):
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


@pytest.mark.parametrize("kind", ["new", "historical", "unified"])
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
        lock_model=Product if kind == "historical" else CatalogTreeLock,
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
        assert StoreStockMovement.objects.count() == int(kind == "unified")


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
        lock_model=ShippingAddress,
    )
    winner, loser = (new, past) if new_first else (past, new)
    assert winner.result()[1] is True
    with pytest.raises(StoreOrderError) as caught:
        loser.result()
    assert caught.value.code == "store_idempotency_conflict"
    assert StoreOrder.objects.get().is_historical is not new_first
    assert AdminCreationReceipt.objects.count() == 1


@pytest.mark.parametrize("close_first", [True, False])
@pytest.mark.parametrize("kind", ["new", "unified"])
def test_close_creation_and_create_arbitrate_the_same_receipt(
    active_user,
    store_product,
    payment_settings,
    close_first,
    kind,
):
    payload = admin_create_payload(active_user, store_product, 2, kind)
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


def test_unified_concurrent_approval_competes_for_the_same_stock(
    active_user, store_product, payment_settings
):
    first_payload = admin_create_payload(active_user, store_product, 6, "unified")
    next_payload = admin_create_payload(active_user, store_product, 6, "unified")
    first, second = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=first_payload),
        partial(create_admin_store_order, actor=active_user, payload=next_payload),
        left_first=True,
        lock_model=CatalogTreeLock,
    )
    assert first.result()[1]
    with pytest.raises(StoreOrderError, match="store_allocation_stale"):
        second.result()
    assert StoreOrder.objects.get().status == "payment_pending"
    assert StoreStockMovement.objects.get().quantity == 6
    assert AdminCreationReceipt.objects.count() == 1


@pytest.mark.parametrize("phase", ["approve", "record_payment", "deliver"])
def test_unified_actions_and_stock_rollback_together(
    active_user, store_product, payment_settings, monkeypatch, phase
):
    payload = confirmed_payload(active_user, unified_body(store_product, status="delivered"))
    manager = StoreOrderAction.objects
    create_action = manager.create

    def fail_after_action(**kwargs):
        action = create_action(**kwargs)
        if kwargs["action"] == phase:
            assert StoreStockMovement.objects.count() == 1
            raise RuntimeError("failed after action")
        return action

    with monkeypatch.context() as patches:
        patches.setattr(manager, "create", fail_after_action)
        with pytest.raises(RuntimeError, match="failed after action"):
            create_admin_store_order(actor=active_user, payload=payload)

    for model in (
        AdminCreationReceipt,
        StoreOrder,
        StoreOrderLine,
        StoreOrderAction,
        StoreStockAllocation,
        StoreStockMovement,
        StoreStockReservation,
    ):
        assert not model.objects.exists()
    assert create_admin_store_order(actor=active_user, payload=payload)[1]
    assert not create_admin_store_order(actor=active_user, payload=payload)[1]
    assert StoreOrder.objects.get().status == "delivered"
    assert StoreStockMovement.objects.count() == 1


def test_unified_delivered_reward_does_not_invert_referrer_and_payment_settings_locks(
    active_user, buyer, store_product, payment_settings, settings
):
    from identity.models import AccountStatus, User
    from memberships.models import MembershipPaymentSettings
    from referrals.models import StoreReferralReward
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referrer = User.objects.create_user(
        email="store-referrer@example.com", name="Referrer", status=AccountStatus.ACTIVE
    )
    referral = assign_referrer(referee=buyer, code=referrer.referral_account.code)
    body = unified_body(store_product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    payload = confirmed_payload(active_user, body)
    user_locked = Event()
    ledger_writing = Event()

    def membership_lock_order():
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=referrer.pk)
                user_locked.set()
                assert ledger_writing.wait(timeout=10)
                MembershipPaymentSettings.objects.select_for_update().get(pk="default")
        finally:
            connection.close()

    def mark_ledger_write(execute, sql, params, many, context):
        if sql.startswith("INSERT INTO `referrals_pointtransaction`"):
            ledger_writing.set()
        return execute(sql, params, many, context)

    def create():
        try:
            assert user_locked.wait(timeout=10)
            with connection.execute_wrapper(mark_ledger_write):
                return create_admin_store_order(actor=active_user, payload=payload)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assignment = executor.submit(membership_lock_order)
        creation = executor.submit(create)
        assignment.result(timeout=20)
        receipt, created = creation.result(timeout=20)
    assert created
    assert StoreReferralReward.objects.get(referral=referral).order_id == receipt.resource_id


def test_unified_delivered_actor_referrer_rolls_back_when_ledger_is_busy(
    active_user, buyer, store_product, payment_settings, settings
):
    from identity.models import User
    from referrals.models import ReferralAccount, StoreReferralReward
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=active_user.referral_account.code)
    body = unified_body(store_product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    payload = confirmed_payload(active_user, body)
    account_locked = Event()
    creator_waiting = Event()

    def ledger_lock_order():
        try:
            with transaction.atomic():
                ReferralAccount.objects.select_for_update().get(user=active_user)
                account_locked.set()
                assert creator_waiting.wait(timeout=10)
                User.objects.select_for_update().get(pk=active_user.pk)
        finally:
            connection.close()

    def mark_account_lock(execute, sql, params, many, context):
        if "referrals_referralaccount" in sql and sql.endswith("FOR UPDATE NOWAIT"):
            creator_waiting.set()
        return execute(sql, params, many, context)

    def create():
        try:
            assert account_locked.wait(timeout=10)
            with connection.execute_wrapper(mark_account_lock):
                return create_admin_store_order(actor=active_user, payload=payload)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        adjustment = executor.submit(ledger_lock_order)
        creation = executor.submit(create)
        adjustment.result(timeout=20)
        with pytest.raises(StoreOrderError, match="store_creation_busy"):
            creation.result(timeout=20)
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()
    assert not StoreStockMovement.objects.exists()
    receipt, created = create_admin_store_order(actor=active_user, payload=payload)
    assert created
    assert StoreReferralReward.objects.get(referral=referral).order_id == receipt.resource_id


def test_unified_reward_write_and_creating_order_roll_back_together(
    active_user, buyer, store_product, payment_settings, settings, monkeypatch
):
    from commerce import store_orders
    from referrals.models import PointTransaction, StoreReferralReward
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=active_user.referral_account.code)
    body = unified_body(store_product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    payload = confirmed_payload(active_user, body)
    evaluate = store_orders.evaluate_store_referral_reward

    def fail_after_reward(**kwargs):
        reward = evaluate(**kwargs)
        assert reward.milestone == 100
        assert reward.point_transaction_id is not None
        raise RuntimeError("failed after awarding points")

    with monkeypatch.context() as patches:
        patches.setattr(store_orders, "evaluate_store_referral_reward", fail_after_reward)
        with pytest.raises(RuntimeError, match="failed after awarding points"):
            create_admin_store_order(actor=active_user, payload=payload)
    for model in (
        StoreReferralReward,
        PointTransaction,
        StoreOrder,
        StoreStockMovement,
        AdminCreationReceipt,
    ):
        assert not model.objects.exists()
    assert create_admin_store_order(actor=active_user, payload=payload)[1]
    assert StoreReferralReward.objects.filter(referral=referral).count() == 1
