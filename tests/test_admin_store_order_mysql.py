"""Verify checkout and receipt races against real MySQL row locks."""

from concurrent.futures import ThreadPoolExecutor
from copy import copy
from functools import partial
from threading import Event
from uuid import uuid4

import pytest
from django.db import connection, transaction
from django.utils import timezone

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
from commerce.store_orders import StoreOrderError, cancel_store_order, create_store_checkout
from content.models import AdminCreationReceipt
from farms.models import FarmProduct, FarmProductStockBatch
from memberships.csa_rounds import CSARoundError
from tests.test_admin_store_order_creation import ORDERS, order_body, unified_body
from tests.test_admin_store_order_creation import buyer as buyer
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save as save_csa_selection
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
    if kind in {"unified", "recorded"}:
        body = unified_body(product, managed=kind == "unified", buyer=buyer)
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
@pytest.mark.parametrize("kind", ["new", "unified"])
def test_admin_and_public_checkout_cannot_oversell(
    active_user,
    store_product,
    payment_settings,
    admin_first,
    kind,
):
    admin_payload = admin_create_payload(active_user, store_product, 6, kind)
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
    assert caught.value.code in {
        "store_stock_changed",
        "store_requote_required",
        "store_allocation_stale",
    }
    assert StoreOrder.objects.count() == 1
    sold = admin_first and kind == "unified"
    if sold:
        assert StoreStockMovement.objects.get().quantity == 6
        assert not StoreStockReservation.objects.exists()
    else:
        assert StoreStockReservation.objects.get().quantity == 6
        assert not StoreStockMovement.objects.exists()
    assert AdminCreationReceipt.objects.count() == int(admin_first)


@pytest.mark.parametrize("kind", ["new", "historical", "unified", "recorded"])
def test_concurrent_admin_replays_commit_one_receipt(
    active_user,
    store_product,
    payment_settings,
    buyer,
    settings,
    kind,
):
    from referrals.models import StoreReferralReward
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    assign_referrer(referee=buyer, code=active_user.referral_account.code)
    if kind in {"unified", "recorded"}:
        body = unified_body(
            store_product, buyer=buyer, managed=kind == "unified", status="delivered"
        )
        body["lines"][0]["unit_price_vnd"] = 150_000
        payload = confirmed_payload(active_user, body)
    else:
        payload = admin_create_payload(active_user, store_product, 2, kind, buyer=buyer)
    operation = partial(create_admin_store_order, actor=active_user, payload=payload)
    first, second = run_in_lock_order(
        operation,
        operation,
        left_first=True,
        lock_model=Product if kind in {"historical", "recorded"} else CatalogTreeLock,
    )
    results = [first.result(), second.result()]
    assert [created for _, created in results] == [True, False]
    resource = StoreOrder.objects.get()
    assert all(receipt.resource_id == resource.pk for receipt, _ in results)
    assert AdminCreationReceipt.objects.count() == 1
    assert StoreReferralReward.objects.count() == int(kind == "unified")
    assert StoreOrderAction.objects.count() == (3 if kind in {"unified", "recorded"} else 0)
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


def _race_receipt_insert(leader, follower):
    receipt_written = Event()
    competing_insert = Event()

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
    return first, second


@pytest.mark.parametrize("close_first", [True, False])
@pytest.mark.parametrize("kind", ["new", "unified", "recorded"])
def test_close_creation_and_create_arbitrate_the_same_receipt(
    admin,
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
    leader, follower = (close, create) if close_first else (create, close)
    first, second = _race_receipt_insert(leader, follower)
    result = first.result(timeout=20)
    if close_first:
        assert result.resource_id is None
        with pytest.raises(StoreOrderError, match="store_creation_closed"):
            second.result(timeout=20)
        assert StoreOrder.objects.count() == 0
        with pytest.raises(StoreOrderError, match="store_creation_closed"):
            create()
        expected = {"closed": True}
    else:
        assert second.result(timeout=20).resource_id == result[0].resource_id
        assert StoreOrder.objects.count() == 1
        replay, created = create()
        assert not created and replay.resource_id == result[0].resource_id
        assert close().resource_id == replay.resource_id
        expected = {"id": str(replay.resource_id)}
    recovery = admin.get(ORDERS, {"creation_key": str(payload["idempotency_key"])})
    assert recovery.status_code == 200, recovery.data
    assert recovery.data["meta"]["idempotent_replay"] is True
    assert {field: recovery.data["data"][field] for field in expected} == expected
    assert AdminCreationReceipt.objects.count() == 1


@pytest.mark.parametrize("other_kind", ["unified", "new"])
@pytest.mark.parametrize("unified_first", [True, False])
def test_unified_concurrent_approval_competes_for_the_same_stock(
    active_user, store_product, payment_settings, other_kind, unified_first
):
    first_payload = admin_create_payload(active_user, store_product, 6, "unified")
    next_payload = admin_create_payload(active_user, store_product, 6, other_kind)
    first, second = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=first_payload),
        partial(create_admin_store_order, actor=active_user, payload=next_payload),
        left_first=unified_first,
        lock_model=CatalogTreeLock,
    )
    winner, loser = (first, second) if unified_first else (second, first)
    assert winner.result()[1]
    with pytest.raises(StoreOrderError) as error:
        loser.result()
    assert error.value.code in {"store_allocation_stale", "store_stock_changed"}
    sold = unified_first or other_kind == "unified"
    assert StoreOrder.objects.get().status == ("payment_pending" if sold else "pending_review")
    if sold:
        assert StoreStockMovement.objects.get().quantity == 6
    else:
        assert StoreStockReservation.objects.get().quantity == 6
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
    referrer_lock_attempted = Event()

    def membership_lock_order():
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=referrer.pk)
                user_locked.set()
                assert referrer_lock_attempted.wait(timeout=10)
                MembershipPaymentSettings.objects.select_for_update().get(pk="default")
        finally:
            connection.close()

    def mark_referrer_lock(execute, sql, params, many, context):
        if "FROM `identity_user`" in sql and sql.endswith("FOR SHARE NOWAIT"):
            try:
                return execute(sql, params, many, context)
            finally:
                referrer_lock_attempted.set()
        return execute(sql, params, many, context)

    def create():
        try:
            assert user_locked.wait(timeout=10)
            with connection.execute_wrapper(mark_referrer_lock):
                return create_admin_store_order(actor=active_user, payload=payload)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assignment = executor.submit(membership_lock_order)
        creation = executor.submit(create)
        assignment.result(timeout=20)
        with pytest.raises(StoreOrderError, match="store_creation_busy"):
            creation.result(timeout=20)
    assert not StoreOrder.objects.exists()
    assert not AdminCreationReceipt.objects.exists()
    assert not StoreStockMovement.objects.exists()
    assert not StoreReferralReward.objects.exists()
    receipt, created = create_admin_store_order(actor=active_user, payload=payload)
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


def _additional_product(product):
    extra = copy(product)
    extra.pk, extra.slug, extra.sku = uuid4(), "additional", "ADDITIONAL"
    extra.save(force_insert=True)
    offer = FarmProduct.objects.create(farm=product.farm_offers.get().farm, product=extra)
    today = timezone.localdate()
    return FarmProductStockBatch.objects.create(
        farm_product=offer,
        start_date=today,
        end_date=today,
        quantity_units=10,
    ), extra


@pytest.mark.parametrize(
    ("left_kind", "right_kind"),
    [
        ("unified", "recorded"),
        ("recorded", "historical"),
        ("unified", "new"),
    ],
)
@pytest.mark.parametrize("left_first", [True, False])
def test_mixed_creation_intents_serialize_on_one_receipt(
    active_user, buyer, store_product, payment_settings, left_kind, right_kind, left_first
):
    _, extra = _additional_product(store_product)
    left = admin_create_payload(active_user, store_product, 2, left_kind, buyer)
    right = admin_create_payload(active_user, extra, 3, right_kind, buyer)
    right["idempotency_key"] = left["idempotency_key"]
    futures = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=left),
        partial(create_admin_store_order, actor=active_user, payload=right),
        lock_model=CatalogTreeLock if right_kind == "new" else ShippingAddress,
        left_first=left_first,
    )
    winner_index = 0 if left_first else 1
    receipt, created = futures[winner_index].result()
    assert created
    with pytest.raises(StoreOrderError, match="store_idempotency_conflict"):
        futures[1 - winner_index].result()
    order = StoreOrder.objects.get()
    assert order.pk == receipt.resource_id == AdminCreationReceipt.objects.get().resource_id
    assert order.lines.get().product_id == (store_product.pk if left_first else extra.pk)
    winning_kind = left_kind if left_first else right_kind
    assert StoreStockMovement.objects.count() == int(winning_kind == "unified")
    assert StoreStockReservation.objects.count() == int(winning_kind == "new")
    assert StoreOrderAction.objects.count() == int(winning_kind in {"unified", "recorded"})


@pytest.mark.parametrize("admin_first", [True, False])
def test_unified_managed_competes_with_csa_hold(context, payment_settings, admin_first):
    actor, product, *_ = context
    product.farm_offers.get().stock_batches.update(quantity_units=5)
    payload = admin_create_payload(actor, product, 3, "unified")
    admin_result, csa_result = run_in_lock_order(
        partial(create_admin_store_order, actor=actor, payload=payload),
        partial(save_csa_selection, context, quantity=3),
        left_first=admin_first,
        lock_model=Product,
    )
    from memberships.models import CSAStockHold

    if admin_first:
        assert admin_result.result()[1]
        with pytest.raises(CSARoundError) as error:
            csa_result.result()
        assert error.value.code == "csa_stock_insufficient"
        assert StoreStockMovement.objects.get().quantity == 3
        assert not CSAStockHold.objects.exists()
    else:
        selection = csa_result.result()
        assert CSAStockHold.objects.get(selection=selection).quantity == 3
        with pytest.raises(StoreOrderError, match="store_allocation_stale"):
            admin_result.result()
        assert not AdminCreationReceipt.objects.exists()
        assert not StoreStockMovement.objects.exists()


@pytest.mark.parametrize("second_line_stale", [False, True])
def test_multiline_fefo_allocation_rollback_and_cancel_replay(
    active_user, store_product, payment_settings, second_line_stale
):
    second_batch, second_product = _additional_product(store_product)
    offer = store_product.farm_offers.get()
    late = offer.stock_batches.get()
    early = FarmProductStockBatch.objects.create(
        farm_product=offer,
        start_date=timezone.localdate(),
        end_date=timezone.localdate(),
        quantity_units=2,
    )
    body = unified_body(store_product, status="pending_delivery")
    body["lines"][0]["quantity"] = 5
    body["lines"].append(
        {
            "product_id": str(second_product.pk),
            "quantity": 2,
            "farm_id": str(offer.farm_id),
        }
    )
    payload = confirmed_payload(active_user, body)
    if second_line_stale:
        FarmProductStockBatch.objects.filter(pk=second_batch.pk).update(quantity_units=1)
        with pytest.raises(StoreOrderError, match="store_allocation_stale"):
            create_admin_store_order(actor=active_user, payload=payload)
        for model in (
            StoreOrder,
            StoreOrderLine,
            StoreStockAllocation,
            StoreStockMovement,
            StoreOrderAction,
            AdminCreationReceipt,
        ):
            assert not model.objects.exists()
        FarmProductStockBatch.objects.filter(pk=second_batch.pk).update(quantity_units=10)
    receipt, created = create_admin_store_order(actor=active_user, payload=payload)
    assert created
    assert not create_admin_store_order(actor=active_user, payload=payload)[1]
    expected = {early.pk: 2, late.pk: 3, second_batch.pk: 2}
    assert dict(StoreStockAllocation.objects.values_list("batch_id", "quantity")) == expected
    assert (
        dict(StoreStockMovement.objects.filter(kind="sale").values_list("batch_id", "quantity"))
        == expected
    )
    order = StoreOrder.objects.get(pk=receipt.resource_id)
    assert order.status == "pending_delivery"
    key = uuid4()
    for _ in range(2):
        cancel_store_order(
            order_id=order.pk,
            actor=active_user,
            idempotency_key=key,
            reason="Cancel complete order",
        )
    assert (
        dict(StoreStockMovement.objects.filter(kind="restock").values_list("batch_id", "quantity"))
        == expected
    )
    assert StoreStockMovement.objects.count() == 6
    assert set(order.actions.values_list("action", flat=True)) == {
        "approve",
        "record_payment",
        "cancel",
    }
    assert order.actions.count() == 3


@pytest.mark.parametrize("recorded_first", [True, False])
def test_recorded_and_historical_arbitrate_directly_on_unique_receipt(
    active_user, store_product, payment_settings, recorded_first
):
    _, other_product = _additional_product(store_product)
    recorded = admin_create_payload(active_user, store_product, 2, "recorded")
    historical = admin_create_payload(active_user, other_product, 2, "historical")
    historical["idempotency_key"] = recorded["idempotency_key"]
    ordered = (recorded, historical) if recorded_first else (historical, recorded)
    winner, loser = _race_receipt_insert(
        *(
            partial(create_admin_store_order, actor=active_user, payload=payload)
            for payload in ordered
        )
    )
    receipt, created = winner.result()
    assert created
    with pytest.raises(StoreOrderError, match="store_idempotency_conflict"):
        loser.result()
    order = StoreOrder.objects.get()
    assert order.pk == receipt.resource_id == AdminCreationReceipt.objects.get().resource_id
    assert order.is_historical is not recorded_first
    assert StoreOrderAction.objects.count() == int(recorded_first)
    assert not StoreStockReservation.objects.exists()
    assert not StoreStockMovement.objects.exists()


@pytest.mark.parametrize("recorded_first", [True, False])
def test_concurrent_recorded_order_does_not_consume_stock(
    active_user, store_product, payment_settings, recorded_first
):
    product_batch = store_product.farm_offers.get().stock_batches.get()
    product_batch.quantity_units = 5
    product_batch.save(update_fields=["quantity_units"])
    recorded = admin_create_payload(active_user, store_product, 9, "recorded")
    managed = admin_create_payload(active_user, store_product, 5, "unified")
    results = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=recorded),
        partial(create_admin_store_order, actor=active_user, payload=managed),
        left_first=recorded_first,
        lock_model=Product,
    )
    assert all(result.result()[1] for result in results)
    assert StoreStockMovement.objects.get().quantity == 5
    assert StoreStockAllocation.objects.get().quantity == 5
    assert not StoreStockReservation.objects.exists()
    assert StoreOrder.objects.count() == AdminCreationReceipt.objects.count() == 2


@pytest.mark.parametrize("counterpart", ["deliver", "adjust", "reject_redemption"])
@pytest.mark.parametrize("create_first", [True, False])
def test_delivered_creation_and_existing_operations_share_referrer_ledger(
    admin, active_user, buyer, store_product, payment_settings, settings, counterpart, create_first
):
    from commerce.store_orders import deliver_store_order
    from identity.models import AccountStatus, User
    from referrals.models import RedemptionStatus, ReferralAccount, StoreReferralReward
    from referrals.services import assign_referrer, point_balance, reject_redemption
    from tests.test_redemptions import create_open_redemption, create_reward

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referrer = User.objects.create_user(
        email="ledger-referrer@example.com",
        name="Referrer",
        status=AccountStatus.ACTIVE,
    )
    referral = assign_referrer(referee=buyer, code=referrer.referral_account.code)
    body = unified_body(store_product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    payload = confirmed_payload(active_user, body)
    if counterpart == "deliver":
        existing, created = create_admin_store_order(
            actor=active_user,
            payload=confirmed_payload(active_user, {**body, "initial_status": "pending_delivery"}),
        )
        assert created
        operation = partial(
            deliver_store_order,
            order_id=existing.resource_id,
            actor=active_user,
            idempotency_key=uuid4(),
        )
    elif counterpart == "adjust":
        operation = partial(
            admin.post,
            f"/api/v1/admin/users/{referrer.pk}/points",
            {"direction": "credit", "amount": 25, "message": "Verified adjustment"},
            format="json",
        )
    else:
        redemption, _ = create_open_redemption(referrer, create_reward())
        operation = partial(
            reject_redemption,
            redemption_id=redemption.pk,
            actor=active_user,
            rejection_message="Reward no longer available",
        )
    creation, concurrent = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=payload),
        operation,
        left_first=create_first,
        lock_model=ReferralAccount,
    )
    receipt, created = creation.result()
    assert created
    result = concurrent.result()
    earned = StoreReferralReward.objects.filter(referral=referral)
    if counterpart == "deliver":
        assert result.status == "delivered"
        first_order_id = receipt.resource_id if create_first else existing.resource_id
        assert earned.get(milestone=100).order_id == first_order_id
        assert earned.get(milestone=50).order_id != first_order_id
        assert point_balance(referrer) == 150
    elif counterpart == "adjust":
        assert result.status_code == 201, result.data
        assert earned.get().order_id == receipt.resource_id
        assert point_balance(referrer) == 125
    else:
        assert result[0].status == RedemptionStatus.REJECTED
        assert earned.get().order_id == receipt.resource_id
        assert point_balance(referrer) == 200


@pytest.mark.parametrize("create_first", [True, False])
def test_create_and_account_suspension_follow_the_buyer_user_lock(
    admin, active_user, buyer, store_product, payment_settings, create_first
):
    from identity.admin_services import change_account_state
    from identity.models import AccountStatus, User

    payload = admin_create_payload(active_user, store_product, 2, "unified", buyer)
    creation, suspension = run_in_lock_order(
        partial(create_admin_store_order, actor=active_user, payload=payload),
        partial(change_account_state, actor=active_user, user_id=buyer.pk, action="suspend"),
        left_first=create_first,
        lock_model=User,
        shared_locks=True,
    )
    assert suspension.result().status == AccountStatus.SUSPENDED
    if create_first:
        assert creation.result()[1]
        assert StoreStockMovement.objects.count() == 1
    else:
        with pytest.raises(StoreOrderError, match="store_buyer_ineligible"):
            creation.result()
        assert not StoreOrder.objects.exists()
        assert not AdminCreationReceipt.objects.exists()
        assert not StoreStockMovement.objects.exists()


def test_inline_delivery_keeps_ledger_guard_when_referral_commits_between_reads(
    active_user, buyer, store_product, payment_settings, settings, monkeypatch
):
    from commerce import store_orders
    from identity.models import User
    from referrals.models import PointTransaction, ReferralAccount, StoreReferralReward
    from referrals.services import assign_referrer

    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    body = unified_body(store_product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    payload = confirmed_payload(active_user, body)
    referral_inserted, first_read, referral_committed = Event(), Event(), Event()
    ledger_locked, reward_waiting = Event(), Event()
    initial_lookup = store_orders.lock_store_referral_referrer

    def assign():
        try:
            with transaction.atomic():
                referral = assign_referrer(referee=buyer, code=active_user.referral_account.code)
                referral_inserted.set()
                assert first_read.wait(timeout=10)
            referral_committed.set()
            return referral
        finally:
            connection.close()

    def initial_delivery_read(order, **kwargs):
        result = initial_lookup(order, **kwargs)
        if first_read.is_set():
            return result
        assert result is None
        first_read.set()
        assert referral_committed.wait(timeout=10)
        assert ledger_locked.wait(timeout=10)
        return result

    def adjustment_lock_order():
        try:
            with transaction.atomic():
                ReferralAccount.objects.select_for_update().get(user=active_user)
                ledger_locked.set()
                assert reward_waiting.wait(timeout=10)
                User.objects.select_for_update().get(pk=active_user.pk)
        finally:
            connection.close()

    def observe_ledger_lock(execute, sql, params, many, context):
        if "referrals_referralaccount" in sql and "FOR UPDATE" in sql:
            reward_waiting.set()
        return execute(sql, params, many, context)

    def create():
        try:
            assert referral_inserted.wait(timeout=10)
            with connection.execute_wrapper(observe_ledger_lock):
                return create_admin_store_order(actor=active_user, payload=payload)
        finally:
            connection.close()

    monkeypatch.setattr(store_orders, "lock_store_referral_referrer", initial_delivery_read)
    with ThreadPoolExecutor(max_workers=3) as pool:
        assignment = pool.submit(assign)
        adjustment = pool.submit(adjustment_lock_order)
        creation = pool.submit(create)
        referral = assignment.result(timeout=20)
        adjustment.result(timeout=20)
        with pytest.raises(StoreOrderError, match="store_creation_busy"):
            creation.result(timeout=20)
    for model in (
        StoreOrder,
        AdminCreationReceipt,
        StoreStockMovement,
        StoreOrderAction,
        StoreReferralReward,
        PointTransaction,
    ):
        assert not model.objects.exists()
    receipt, created = create_admin_store_order(actor=active_user, payload=payload)
    assert created
    reward = StoreReferralReward.objects.get(referral=referral)
    assert reward.order_id == receipt.resource_id and reward.milestone == 100
