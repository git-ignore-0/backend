"""Cross-domain lock regressions for inline Store delivery on MySQL."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import partial
from threading import Event
from time import monotonic
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import Group
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from commerce import store_orders
from commerce.admin_store_orders import create_admin_store_order
from commerce.models import (
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockReservation,
)
from commerce.store_orders import StoreOrderError, deliver_store_order, record_store_payment
from content.models import AdminCreationReceipt
from identity.admin_services import change_account_state, reset_account_password
from identity.models import AccountStatus, AuditLog, User
from memberships.models import CSAPurchaseRequestStatus, Membership
from memberships.purchases import (
    approve_csa_purchase_request,
    confirm_csa_purchase_payment,
    create_csa_purchase_request,
)
from memberships.services import assign_membership_with_contract
from referrals.models import (
    PointTransaction,
    RedemptionStatus,
    Referral,
    ReferralAccount,
    StoreReferralReward,
)
from referrals.services import assign_referrer, point_balance, reject_redemption
from tests.csa_helpers import prepare_csa_user
from tests.test_admin_store_order_creation import buyer as buyer
from tests.test_admin_store_order_creation import unified_body
from tests.test_admin_store_order_mysql import confirmed_payload
from tests.test_memberships import create_package
from tests.test_product_lifecycle_locking import isolate_side_effects as isolate_side_effects
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_redemptions import create_open_redemption, create_reward
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import admin as admin

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql"
        or connection.mysql_is_mariadb
        or not connection.features.has_select_for_update_nowait,
        reason="requires MySQL with native NOWAIT and row locks",
    ),
]

WAIT = 10
RESET_PASSWORD = "Fresh-Orchard-42!"


def _mysql_worker(operation, wrapper=None):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION innodb_lock_wait_timeout = %s", [WAIT + 2])
        with connection.execute_wrapper(wrapper) if wrapper else nullcontext():
            return operation()
    finally:
        connection.close()


def _await_database(predicate, message):
    deadline = monotonic() + WAIT
    tick = Event()
    while monotonic() < deadline:
        if predicate():
            return
        # Wait for an observed database state instead of assuming a sleep is
        # long enough for the other transaction to reach its SQL statement.
        tick.wait(0.01)
    pytest.fail(message)


def _executing(thread_id, table, sql_pattern):
    # MySQL accounts can inspect their own connections without PROCESS grants.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM information_schema.PROCESSLIST WHERE ID = %s AND INFO LIKE %s",
            [thread_id, sql_pattern.format(table=table)],
        )
        return cursor.fetchone() is not None


def _has_conflicting_user_lock(user):
    # A shared probe conflicts with the real target X lock, not other FK readers.
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM identity_user WHERE id = %s FOR SHARE NOWAIT",
                [user.pk.hex],
            )
            assert cursor.fetchone() is not None
    except DatabaseError as error:
        if error.args[:1] != (3572,):
            raise
        return True
    return False


@pytest.fixture
def order_actor():
    actor = User.objects.create_user(
        id=UUID(int=10),
        email="store-actor@example.com",
        name="Store Admin",
        status=AccountStatus.ACTIVE,
    )
    actor.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    return actor


def _reward_payload(actor, buyer, product, referrer, settings):
    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=referrer.referral_account.code)
    body = unified_body(product, buyer=buyer, status="delivered")
    body["lines"][0]["unit_price_vnd"] = 150_000
    return referral, confirmed_payload(actor, body)


def _assert_committed_once(create, receipt, referral, *, active_referrer=True):
    order = StoreOrder.objects.get()
    assert order.pk == receipt.resource_id == AdminCreationReceipt.objects.get().resource_id
    assert order.status == "delivered"
    assert order.payment_status == "received"
    assert order.payment_received_at is not None and order.delivered_at is not None
    assert StoreStockMovement.objects.get(kind="sale").quantity == 2
    assert tuple(order.actions.order_by("created_at", "pk").values_list("action", flat=True)) == (
        "approve",
        "record_payment",
        "deliver",
    )
    reward = StoreReferralReward.objects.get(referral=referral, order=order)
    if active_referrer:
        assert reward.milestone == 100
        assert (
            reward.point_transaction_id == PointTransaction.objects.get(user=referral.referrer).pk
        )
    else:
        assert reward.skip_reason == "inactive_account"
        assert reward.milestone is None and reward.point_transaction_id is None
    replay, created = create()
    assert not created and replay.resource_id == order.pk
    assert StoreStockMovement.objects.count() == 1
    assert PointTransaction.objects.count() == int(active_referrer)


def _assert_creation_rolled_back():
    for model in (
        AdminCreationReceipt,
        StoreOrder,
        StoreOrderLine,
        StoreOrderAction,
        StoreStockAllocation,
        StoreStockMovement,
        StoreStockReservation,
        StoreReferralReward,
        PointTransaction,
    ):
        assert not model.objects.exists()


@pytest.mark.parametrize("assignment_route", ["manual", "csa_approval"])
@pytest.mark.parametrize(
    "checkout_quota_first", [False, True], ids=["membership-first", "checkout-first"]
)
def test_inline_delivery_and_membership_assignment_use_real_quota_locks(
    order_actor,
    buyer,
    store_product,
    payment_settings,
    csa_terms_documents,
    settings,
    tmp_path,
    assignment_route,
    checkout_quota_first,
):
    settings.CSA_CONTRACT_PRIVATE_STORAGE_ROOT = tmp_path / "contracts"
    referrer = prepare_csa_user(
        User.objects.create_user(
            email="membership-referrer@example.com",
            name="Membership Referrer",
            status=AccountStatus.ACTIVE,
        )
    )
    package, quota_group, option = create_package()
    store_product.csa_quota_group = quota_group
    store_product.csa_quota_cost = 1
    store_product.save(update_fields=["csa_quota_group", "csa_quota_cost"])
    referral, payload = _reward_payload(order_actor, buyer, store_product, referrer, settings)
    create = partial(create_admin_store_order, actor=order_actor, payload=payload)

    if assignment_route == "manual":
        assign = partial(
            assign_membership_with_contract,
            user_id=referrer.pk,
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference="FIX02-A",
            actor=order_actor,
        )
    else:
        request = create_csa_purchase_request(
            package_id=package.pk,
            price_option_id=option.pk,
            user=referrer,
        )
        confirm_csa_purchase_payment(request_id=request.pk, user=referrer)
        assign = partial(
            approve_csa_purchase_request,
            request_id=request.pk,
            start_date=timezone.localdate(),
            actor=order_actor,
        )

    checkout_holds = Event()
    let_checkout_continue = Event()
    assignment_ready = Event()
    let_assignment_commit = Event()
    participants = {}

    def checkout_sql(execute, sql, params, many, context):
        if sql.startswith("INSERT INTO `commerce_storeorderline`"):
            participants["checkout"] = connection.connection.connection_id
            assignment_boundary = checkout_quota_first
        else:
            assignment_boundary = not checkout_quota_first and (
                "FROM `commerce_product`" in sql and "FOR UPDATE" in sql
            )
        result = execute(sql, params, many, context)
        if assignment_boundary and not checkout_holds.is_set():
            checkout_holds.set()
            assert let_checkout_continue.wait(WAIT)
        return result

    def assignment_sql(execute, sql, params, many, context):
        if "FROM `memberships_product`" in sql and "FOR UPDATE" in sql:
            participants["membership"] = connection.connection.connection_id
            if checkout_quota_first:
                assignment_ready.set()
        return execute(sql, params, many, context)

    def assign_with_open_transaction():
        with transaction.atomic():
            result = assign()
            if not checkout_quota_first:
                assignment_ready.set()
                assert let_assignment_commit.wait(WAIT)
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        created_future = pool.submit(_mysql_worker, create, checkout_sql)
        try:
            assert checkout_holds.wait(WAIT), "checkout did not acquire its real row lock"
            assigned_future = pool.submit(
                _mysql_worker, assign_with_open_transaction, assignment_sql
            )
            assert assignment_ready.wait(WAIT), "assignment did not reach the real quota group lock"
            assert _has_conflicting_user_lock(referrer)
            if checkout_quota_first:
                _await_database(
                    lambda: _executing(
                        participants["membership"],
                        "memberships_product",
                        "SELECT%FROM `{table}`%FOR UPDATE",
                    ),
                    "assignment did not wait for the line's quota group FK lock",
                )
                let_checkout_continue.set()
            else:
                let_checkout_continue.set()
                _await_database(
                    lambda: (
                        "checkout" in participants
                        and _executing(
                            participants["checkout"],
                            "commerce_storeorderline",
                            "INSERT INTO `{table}`%",
                        )
                    ),
                    "checkout line insert did not wait for the assignment's quota group lock",
                )
                let_assignment_commit.set()
            assigned = assigned_future.result(timeout=WAIT + 2)
            if checkout_quota_first:
                with pytest.raises(StoreOrderError, match="store_creation_busy") as busy:
                    created_future.result(timeout=WAIT + 2)
                assert busy.value.__cause__.args[0] == 3572
        finally:
            let_checkout_continue.set()
            let_assignment_commit.set()
    if assignment_route == "csa_approval":
        item, membership = assigned
        assert item.status == CSAPurchaseRequestStatus.APPROVED
        assert item.membership_id == membership.pk
    assert (
        Membership.objects.get(user=referrer).product_snapshots.get().product_id == quota_group.pk
    )
    if checkout_quota_first:
        _assert_creation_rolled_back()
        receipt, created = create()
    else:
        receipt, created = created_future.result()
    assert created
    _assert_committed_once(create, receipt, referral)


@pytest.mark.parametrize(
    "referrer_first", [False, True], ids=["actor-before-referrer", "referrer-before-actor"]
)
@pytest.mark.parametrize("account_action", ["password-reset", "suspend"])
def test_inline_delivery_and_account_mutation_order_the_referrer_user_lock(
    order_actor,
    buyer,
    store_product,
    payment_settings,
    settings,
    referrer_first,
    account_action,
):
    referrer = User.objects.create_user(
        id=UUID(int=5 if referrer_first else 20),
        email="reset-referrer@example.com",
        name="Reset Referrer",
        status=AccountStatus.ACTIVE,
    )
    referral, payload = _reward_payload(order_actor, buyer, store_product, referrer, settings)
    create = partial(create_admin_store_order, actor=order_actor, payload=payload)
    if account_action == "password-reset":
        mutate = partial(
            reset_account_password,
            actor=order_actor,
            user_id=referrer.pk,
            password=RESET_PASSWORD,
        )
    else:
        mutate = partial(
            change_account_state, actor=order_actor, user_id=referrer.pk, action="suspend"
        )
    reward_ready = Event()
    let_reward_proceed = Event()
    reward_attempted = Event()
    reset_at_user_lock = Event()
    participants = {}

    def checkout_sql(execute, sql, params, many, context):
        locks_referrer = (
            "FROM `identity_user`" in sql
            and "FOR SHARE NOWAIT" in sql
            and referrer.pk.hex in (params or ())
        )
        if not reward_ready.is_set() and (
            locks_referrer or sql.startswith("INSERT INTO `referrals_pointtransaction`")
        ):
            reward_ready.set()
            assert let_reward_proceed.wait(WAIT)
            reward_attempted.set()
        return execute(sql, params, many, context)

    def reset_sql(execute, sql, params, many, context):
        target_lock = (
            "FROM `identity_user`" in sql
            and "FOR UPDATE" in sql
            and referrer.pk.hex in (params or ())
        )
        if target_lock:
            participants["reset"] = connection.connection.connection_id
            reset_at_user_lock.set()
        result = execute(sql, params, many, context)
        if target_lock and referrer_first:
            # After a successful target lock, hold it until checkout is allowed
            # to request the referrer FK, even if the actor lock is compatible.
            assert reward_attempted.wait(WAIT)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        created_future = pool.submit(_mysql_worker, create, checkout_sql)
        try:
            assert reward_ready.wait(WAIT)
            reset_future = pool.submit(_mysql_worker, mutate, reset_sql)
            assert reset_at_user_lock.wait(WAIT)
            _await_database(
                lambda: _executing(
                    participants["reset"], "identity_user", "SELECT%FROM `{table}`%FOR UPDATE"
                ),
                "password reset did not wait for the checkout's shared actor lock",
            )
            if referrer_first:
                _await_database(
                    lambda: _has_conflicting_user_lock(referrer),
                    "the real password reset did not acquire the referrer X lock",
                )
            else:
                assert not _has_conflicting_user_lock(referrer)
            let_reward_proceed.set()
            reset_future.result(timeout=WAIT + 2)
            if referrer_first:
                with pytest.raises(StoreOrderError, match="store_creation_busy") as busy:
                    created_future.result(timeout=WAIT + 2)
                assert busy.value.__cause__.args[0] == 3572
            else:
                receipt, created = created_future.result(timeout=WAIT + 2)
        finally:
            let_reward_proceed.set()
            reward_attempted.set()
    referrer.refresh_from_db()
    if account_action == "password-reset":
        assert referrer.check_password(RESET_PASSWORD)
        assert AuditLog.objects.filter(user=referrer, action="user.password_reset").count() == 1
    else:
        assert referrer.status == AccountStatus.SUSPENDED
        assert AuditLog.objects.filter(user=referrer, action="user.suspended").count() == 1
    if referrer_first:
        _assert_creation_rolled_back()
        receipt, created = create()
    assert created
    _assert_committed_once(
        create, receipt, referral, active_referrer=account_action != "suspend" or not referrer_first
    )


def _managed_payment_order(actor, buyer, product, workflow_version):
    body = unified_body(product, buyer=buyer, status="payment_pending")
    body["lines"][0]["unit_price_vnd"] = 150_000
    receipt, created = create_admin_store_order(actor=actor, payload=confirmed_payload(actor, body))
    assert created
    if workflow_version == 1:
        # Recreate the persisted state of a v1 order that can be delivered before payment.
        StoreOrder.objects.filter(pk=receipt.resource_id).update(
            workflow_version=1, status="pending_delivery"
        )
        delivered = deliver_store_order(
            order_id=receipt.resource_id, actor=actor, idempotency_key=uuid4()
        )
        assert delivered.payment_received_at is None
    return receipt.resource_id


@pytest.mark.parametrize("case", ["eligible", "created-after-order", "contended"])
def test_legacy_payment_evaluates_referral_committed_after_first_lookup(
    order_actor, admin, buyer, store_product, payment_settings, settings, monkeypatch, case
):
    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    eligible = case != "created-after-order"
    contended = case == "contended"
    inserted, commit_referral, referral_committed = Event(), Event(), Event()
    first_lookup, payment_written, commit_payment = Event(), Event(), Event()
    ledger_held, release_ledger, payment_waiting = Event(), Event(), Event()
    payment_thread = {}

    def assign():
        with transaction.atomic():
            referral = assign_referrer(referee=buyer, code=order_actor.referral_account.code)
            inserted.set()
            assert commit_referral.wait(WAIT)
        referral_committed.set()
        return referral

    def observe_payment(execute, sql, params, many, context):
        if "FROM `referrals_referralaccount`" in sql and "FOR UPDATE" in sql:
            payment_thread["id"] = connection.connection.connection_id
            payment_waiting.set()
        return execute(sql, params, many, context)

    def pause_points(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if "FROM `referrals_referralaccount`" in sql and "FOR UPDATE" in sql:
            ledger_held.set()
            assert release_ledger.wait(WAIT)
        return result

    def seed_orders():
        return [
            StoreOrder.objects.get(
                pk=_managed_payment_order(order_actor, buyer, store_product, workflow_version=1)
            )
            for _ in range(2)
        ]

    if not eligible:
        orders = seed_orders()
    real_lookup = store_orders.lock_store_referral_referrer
    key = uuid4()

    def first_payment_lookup(order, **kwargs):
        found = real_lookup(order, **kwargs)
        if not first_lookup.is_set():
            assert found is None and order.payment_received_at is None
            first_lookup.set()
            assert referral_committed.wait(WAIT)
            if contended:
                assert ledger_held.wait(WAIT)
        return found

    def record_with_commit_barrier():
        with transaction.atomic():
            result = record()
            payment_written.set()
            assert commit_payment.wait(WAIT)
            return result

    with ThreadPoolExecutor(max_workers=3) as pool:
        assignment = pool.submit(_mysql_worker, assign)
        try:
            assert inserted.wait(WAIT)
            if eligible:
                orders = seed_orders()
            first, second = orders
            assert not Referral.objects.filter(referee=buyer).exists()
            record = partial(
                record_store_payment, order_id=first.pk, actor=order_actor, idempotency_key=key
            )
            with monkeypatch.context() as patch:
                patch.setattr(store_orders, "lock_store_referral_referrer", first_payment_lookup)
                payment = pool.submit(_mysql_worker, record_with_commit_barrier, observe_payment)
                assert first_lookup.wait(WAIT)
                assert not Referral.objects.filter(referee=buyer).exists()
                commit_referral.set()
                referral = assignment.result(timeout=WAIT)
                assert referral.store_rewards_eligible
                assert all((referral.created_at < order.created_at) == eligible for order in orders)
                if contended:
                    adjust = partial(
                        admin.post,
                        f"/api/v1/admin/users/{order_actor.pk}/points",
                        {"direction": "credit", "amount": 25, "message": "Protected adjustment"},
                        format="json",
                    )
                    points = pool.submit(_mysql_worker, adjust, pause_points)
                    assert payment_waiting.wait(WAIT)
                    _await_database(
                        lambda: _executing(
                            payment_thread["id"],
                            "referrals_referralaccount",
                            "SELECT%FROM `{table}`%FOR UPDATE",
                        ),
                        "legacy payment must wait for the contended referral ledger row",
                    )
                    release_ledger.set()
                    response = points.result(timeout=WAIT)
                    assert response.status_code == 409
                    assert response.data["errors"][0]["code"] == "account_target_protected"
                assert payment_written.wait(WAIT)
                first.refresh_from_db()
                assert first.payment_status == "unconfirmed" and first.payment_received_at is None
                assert not first.actions.filter(action="record_payment").exists()
                assert not StoreReferralReward.objects.exists()
                assert not PointTransaction.objects.exists()
                commit_payment.set()
                paid = payment.result(timeout=WAIT)
        finally:
            commit_referral.set()
            release_ledger.set()
            commit_payment.set()

    assert paid.status == "delivered" and paid.payment_status == "received"
    assert paid.payment_received_by_id == order_actor.pk
    assert paid.payment_received_at > referral.created_at
    if eligible:
        reward = StoreReferralReward.objects.get(order=first, referral=referral)
        assert reward.milestone == 100
        assert reward.completed_at == paid.payment_received_at
    else:
        assert not StoreReferralReward.objects.filter(order=first).exists()
    assert record().payment_received_at == paid.payment_received_at
    assert first.actions.filter(action="record_payment").count() == 1

    paid_second = record_store_payment(
        order_id=second.pk, actor=order_actor, idempotency_key=uuid4()
    )
    assert paid_second.payment_received_at > paid.payment_received_at
    expected = [(first.pk, 100), (second.pk, 50)] if eligible else []
    assert (
        list(
            StoreReferralReward.objects.order_by("completed_at").values_list(
                "order_id", "milestone"
            )
        )
        == expected
    )
    assert PointTransaction.objects.count() == len(expected)
    assert point_balance(order_actor) == (150 if eligible else 0)
    assert StoreStockMovement.objects.filter(kind="sale").count() == 2
    assert StoreStockAllocation.objects.count() == 2


@pytest.mark.parametrize("workflow_version", [1, 2], ids=["legacy", "v2"])
@pytest.mark.parametrize("payment_first", [True, False], ids=["payment-first", "points-first"])
def test_record_payment_and_protected_points_adjustment_complete(
    order_actor,
    admin,
    buyer,
    store_product,
    payment_settings,
    settings,
    workflow_version,
    payment_first,
):
    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=order_actor.referral_account.code)
    order_id = _managed_payment_order(order_actor, buyer, store_product, workflow_version)
    adjust = partial(
        admin.post,
        f"/api/v1/admin/users/{order_actor.pk}/points",
        {"direction": "credit", "amount": 25, "message": "Protected adjustment"},
        format="json",
    )
    record = partial(
        record_store_payment,
        order_id=order_id,
        actor=order_actor,
        idempotency_key=uuid4(),
    )
    if payment_first and workflow_version == 1:
        payment, points = run_in_lock_order(
            record, adjust, left_first=True, lock_model=ReferralAccount
        )
    else:
        first_lock_held, second_attempted = Event(), Event()

        def payment_sql(execute, sql, params, many, context):
            if not payment_first:
                if (
                    "FROM `referrals_referralaccount`" in sql and "FOR UPDATE" in sql
                ) or sql.startswith("UPDATE `commerce_storeorder`"):
                    second_attempted.set()
                return execute(sql, params, many, context)
            result = execute(sql, params, many, context)
            if "FROM `identity_user`" in sql and "LOCK IN SHARE MODE" in sql:
                first_lock_held.set()
                assert second_attempted.wait(WAIT)
            return result

        def points_sql(execute, sql, params, many, context):
            if payment_first and "FROM `identity_user`" in sql and "FOR UPDATE" in sql:
                assert order_actor.pk.hex in params
                second_attempted.set()
            result = execute(sql, params, many, context)
            if (
                not payment_first
                and "FROM `referrals_referralaccount`" in sql
                and "FOR UPDATE" in sql
            ):
                first_lock_held.set()
                assert second_attempted.wait(WAIT)
            return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            if payment_first:
                payment = pool.submit(_mysql_worker, record, payment_sql)
                assert first_lock_held.wait(WAIT)
                points = pool.submit(_mysql_worker, adjust, points_sql)
            else:
                points = pool.submit(_mysql_worker, adjust, points_sql)
                assert first_lock_held.wait(WAIT)
                payment = pool.submit(_mysql_worker, record, payment_sql)
        assert second_attempted.is_set()

    for future in (payment, points):
        future.result()  # Surface a database failure regardless of the chosen victim.
    response = points.result()
    assert response.status_code == 409 and response.data["errors"][0]["code"] == (
        "account_target_protected"
    )
    order = StoreOrder.objects.get(pk=order_id)
    assert order.status == ("delivered" if workflow_version == 1 else "pending_delivery")
    assert order.payment_status == "received" and order.payment_received_by_id == order_actor.pk
    assert order.payment_received_at == payment.result().payment_received_at
    assert order.payment_received_at is not None
    assert record().payment_received_at == order.payment_received_at
    assert order.actions.filter(action="record_payment").count() == 1
    assert StoreStockMovement.objects.get(kind="sale").quantity == 2
    assert StoreStockAllocation.objects.get().quantity == 2
    if workflow_version == 1:
        reward = StoreReferralReward.objects.get(order=order, referral=referral)
        assert reward.milestone == 100 and reward.completed_at == order.payment_received_at
        assert reward.point_transaction_id == PointTransaction.objects.get().pk
        assert point_balance(order_actor) == 100
    else:
        assert not StoreReferralReward.objects.exists()
        assert not PointTransaction.objects.exists()
        assert point_balance(order_actor) == 0


@pytest.mark.parametrize(
    ("workflow_version", "referrer_first"),
    [(2, True), (1, True), (1, False)],
    ids=["v2", "legacy-referrer-first", "legacy-actor-first"],
)
@pytest.mark.parametrize("ledger_action", ["adjust", "reject"])
def test_managed_record_payment_and_referral_ledger(
    order_actor,
    admin,
    buyer,
    store_product,
    payment_settings,
    settings,
    ledger_action,
    workflow_version,
    referrer_first,
):
    referrer = User.objects.create_user(
        id=UUID(int=5 if referrer_first else 20),
        email="payment-referrer@example.com",
        name="Payee",
        status=AccountStatus.ACTIVE,
    )
    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referral = assign_referrer(referee=buyer, code=referrer.referral_account.code)
    order_id = _managed_payment_order(order_actor, buyer, store_product, workflow_version)
    if ledger_action == "adjust":
        ledger_write = partial(
            admin.post,
            f"/api/v1/admin/users/{referrer.pk}/points",
            {"direction": "credit", "amount": 25, "message": "Verified adjustment"},
            format="json",
        )
    else:
        redemption, _ = create_open_redemption(referrer, create_reward())
        ledger_write = partial(
            reject_redemption,
            redemption_id=redemption.pk,
            actor=order_actor,
            rejection_message="Reward no longer available",
        )
    payment_key = uuid4()
    record = partial(
        record_store_payment,
        order_id=order_id,
        actor=order_actor,
        idempotency_key=payment_key,
    )
    user_locks = []

    def observe(execute, sql, params, many, context):
        if "FROM `identity_user`" in sql and "LOCK IN SHARE MODE" in sql:
            user_locks.append(params[0])
        return execute(sql, params, many, context)

    def capture_payment_locks():
        with connection.execute_wrapper(observe):
            return record()

    if workflow_version == 1:
        ledger, payment = run_in_lock_order(
            ledger_write, capture_payment_locks, left_first=True, lock_model=ReferralAccount
        )
        assert user_locks == sorted([order_actor.pk.hex, referrer.pk.hex])
    else:
        ledger_locked, release_ledger = Event(), Event()

        def pause_ledger(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if "FROM `referrals_referralaccount`" in sql and "FOR UPDATE" in sql:
                ledger_locked.set()
                assert release_ledger.wait(WAIT)
            return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            ledger = pool.submit(_mysql_worker, ledger_write, pause_ledger)
            try:
                assert ledger_locked.wait(WAIT)
                payment = pool.submit(_mysql_worker, record, observe)
                # V2 must commit while the unrelated ledger writer still holds its lock.
                assert payment.result(timeout=WAIT).status == "pending_delivery"
            finally:
                release_ledger.set()
    ledger_result = ledger.result()
    if ledger_action == "adjust":
        assert ledger_result.status_code == 201, ledger_result.data
        balance, entries = 25, 1
    else:
        assert ledger_result[0].status == RedemptionStatus.REJECTED
        balance, entries = 100, 3
    order = payment.result()
    assert order.workflow_version == workflow_version and order.payment_status == "received"
    assert order.payment_received_at is not None and order.payment_received_by_id == order_actor.pk
    if workflow_version == 1:
        assert order.status == "delivered" and order.delivered_at is not None
        reward = StoreReferralReward.objects.get(order=order, referral=referral)
        assert reward.milestone == 100 and reward.completed_at == order.payment_received_at
        balance += 100
        entries += 1
    else:
        assert order.status == "pending_delivery" and order.delivered_at is None
        assert not StoreReferralReward.objects.exists()
    assert point_balance(referrer) == balance
    assert PointTransaction.objects.count() == entries
    assert record().payment_received_at == order.payment_received_at
    assert order.actions.filter(action="record_payment").count() == 1
    assert StoreStockMovement.objects.get(kind="sale").quantity == 2
    assert StoreStockAllocation.objects.get().quantity == 2
