"""Real User-lock races for lifecycle, canonical address and CSA mutations."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.db import close_old_connections, connection, transaction
from django.utils import timezone
from oauth2_provider.models import AccessToken

from commerce.models import ShippingAddress
from commerce.shipping import save_shipping_address, shipping_address_version
from identity.models import AccountStatus, AuditLog, IdentityEvent, User
from identity.services import transition_account
from memberships.models import (
    CouponUsage,
    CSAContract,
    CSAContractVersion,
    CSACoupon,
    CSAPurchasePayment,
    CSAPurchasePaymentStatus,
    CSAPurchaseRequest,
    Membership,
)
from memberships.purchases import (
    AuthAccountInactive,
    PaymentQuoteIdentityMismatch,
    confirm_csa_payment_quote,
    confirm_csa_purchase_payment,
    create_csa_purchase_request,
)
from tests.csa_helpers import ensure_published_csa_terms
from tests.csa_user_helpers import purchase_user as purchase_user
from tests.test_csa_payment_quotes import catalog as catalog
from tests.test_csa_payment_quotes import make_coupon
from tests.test_csa_payment_quotes import payment_settings as payment_settings
from tests.test_csa_payment_quotes import quote_test_isolation as quote_test_isolation
from tests.test_voucher_lifecycle import csa_quote

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="Requires real MySQL row locks"),
]


def financial_history():
    """Persisted domain state; lifecycle events are asserted separately."""
    models = (
        CSAPurchaseRequest,
        CSAPurchasePayment,
        Membership,
        CSAContract,
        CSAContractVersion,
        CouponUsage,
        CSACoupon,
    )
    result = {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
    result["audit"] = list(
        AuditLog.objects.filter(action__startswith="csa_").order_by("pk").values()
    )
    return result


def run_ordered_user_race(*, winner, operations):
    """Gate both real transactions at their first exclusive User lock.

    The winner pauses after acquiring the lock; the contender signals immediately
    before sending its competing lock SQL. The winner then completes its real
    service inside an outer transaction, and only commit can release that lock.
    """
    locked, contender_attempted, winner_finished = Event(), Event(), Event()
    user_table = connection.ops.quote_name(User._meta.db_table)

    def run(label):
        close_old_connections()
        first_lock = True

        def coordinate(execute, sql, params, many, context):
            nonlocal first_lock
            if not first_lock or f"FROM {user_table}" not in sql or "FOR UPDATE" not in sql:
                return execute(sql, params, many, context)
            first_lock = False
            if label == winner:
                result = execute(sql, params, many, context)
                locked.set()
                assert contender_attempted.wait(timeout=10)
            else:
                assert locked.wait(timeout=10)
                contender_attempted.set()
                result = execute(sql, params, many, context)
                # No mocked lock result: the DB must keep this SELECT blocked
                # until the winner's service finished under its transaction.
                assert winner_finished.is_set()
            return result

        try:
            with connection.cursor() as cursor:
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 5")
                cursor.execute("SELECT CONNECTION_ID()")
                session_id = cursor.fetchone()[0]
            if label != winner:
                assert locked.wait(timeout=10)
            with connection.execute_wrapper(coordinate), transaction.atomic():
                result = operations[label]()
                assert not first_lock, f"{label} did not acquire the authoritative User lock"
                if label == winner:
                    winner_finished.set()
            return session_id, result
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {label: pool.submit(run, label) for label in operations}
        try:
            results = {label: future.result(timeout=25) for label, future in futures.items()}
        finally:
            # Failure paths still release Python coordination gates; SQL waits
            # are independently bounded by the isolated connection's timeout.
            locked.set()
            contender_attempted.set()
        assert len({session for session, _ in results.values()}) == 2
        return {label: result for label, (_, result) in results.items()}


@pytest.mark.parametrize("operation", ["create", "confirm_payment", "confirm_quote"])
@pytest.mark.parametrize("winner", ["suspend", "purchase"])
def test_suspension_races_with_csa_purchase_under_real_user_lock(
    catalog, payment_settings, purchase_user, oauth_application, operation, winner
):
    ensure_published_csa_terms()
    user = purchase_user
    package, option = catalog
    coupon = make_coupon(value="100000")
    quote_token = csa_quote(catalog, user, coupon) if operation == "confirm_quote" else None
    pending = (
        create_csa_purchase_request(package_id=package.pk, price_option_id=option.pk, user=user)
        if operation == "confirm_payment"
        else None
    )
    credential = AccessToken.objects.create(
        user=user,
        application=oauth_application,
        token="before-native-race",
        expires=timezone.now() + timedelta(hours=1),
        scope="profile email",
    )
    initial_version = user.session_auth_version
    before = financial_history()

    def mutate():
        if operation == "create":
            return create_csa_purchase_request(
                package_id=package.pk,
                price_option_id=option.pk,
                user=user,
            )
        if operation == "confirm_payment":
            return confirm_csa_purchase_payment(request_id=pending.pk, user=user)
        return confirm_csa_payment_quote(quote_token=quote_token, user=user)

    def purchase():
        try:
            item = mutate()
        except AuthAccountInactive as error:
            return {"outcome": error.code}
        return {"outcome": "committed", "id": item.pk, "history": financial_history()}

    results = run_ordered_user_race(
        winner=winner,
        operations={
            "suspend": lambda: transition_account(user, AccountStatus.SUSPENDED).pk,
            "purchase": purchase,
        },
    )
    user.refresh_from_db()
    assert user.status == AccountStatus.SUSPENDED and not user.is_active
    assert user.session_auth_version == initial_version + 1
    assert not AccessToken.objects.filter(pk=credential.pk).exists()
    assert IdentityEvent.objects.filter(user=user, type="user.suspended").count() == 1
    if winner == "suspend":
        assert results["purchase"]["outcome"] == AuthAccountInactive.code
        assert financial_history() == before
        assert coupon.__class__.objects.get(pk=coupon.pk).used_count == 0
    else:
        assert results["purchase"]["outcome"] == "committed"
        assert financial_history() == results["purchase"]["history"]
        item = CSAPurchaseRequest.objects.get(pk=results["purchase"]["id"])
        assert item.user_id == user.pk
        assert item.status == ("pending" if operation == "create" else "payment_confirmed")
        assert item.payments.count() == (0 if operation == "create" else 1)
        if operation != "create":
            assert item.payments.get().status == CSAPurchasePaymentStatus.REPORTED
        assert not Membership.objects.exists() and not CSAContract.objects.exists()
        coupon.refresh_from_db()
        assert coupon.used_count == (1 if operation == "confirm_quote" else 0)
        assert CouponUsage.objects.filter(purchase_request=item).count() == coupon.used_count
    committed = financial_history()
    with pytest.raises(AuthAccountInactive):
        mutate()
    assert financial_history() == committed
    user.refresh_from_db()
    assert user.status == AccountStatus.SUSPENDED and not user.is_active


@pytest.mark.parametrize("winner", ["address", "confirm"])
def test_canonical_address_write_races_with_quote_confirmation(
    catalog, payment_settings, purchase_user, winner
):
    user = purchase_user
    coupon = make_coupon(value="100000")
    token = csa_quote(catalog, user, coupon)
    original = ShippingAddress.objects.get(user=user)
    version_before = shipping_address_version(
        original, recipient_name=user.name, phone_number=user.login_phone_number
    )
    address_before = original.address
    new_address = {
        "province_code": original.province_code,
        "ward_code": original.ward_code,
        "address": "New canonical address",
    }
    before = financial_history()

    def confirm():
        try:
            item = confirm_csa_payment_quote(quote_token=token, user=user)
        except PaymentQuoteIdentityMismatch as error:
            return {"outcome": error.code}
        return {"outcome": "committed", "id": item.pk, "history": financial_history()}

    results = run_ordered_user_race(
        winner=winner,
        operations={
            "address": lambda: save_shipping_address(user=user, data=new_address).pk,
            "confirm": confirm,
        },
    )
    current = ShippingAddress.objects.get(user=user)
    assert current.address == new_address["address"]
    assert (
        shipping_address_version(
            current, recipient_name=user.name, phone_number=user.login_phone_number
        )
        != version_before
    )
    coupon.refresh_from_db()
    if winner == "address":
        assert results["confirm"]["outcome"] == "csa_payment_quote_identity_mismatch"
        assert financial_history() == before
        assert coupon.used_count == 0
        assert not CouponUsage.objects.exists()
        with pytest.raises(PaymentQuoteIdentityMismatch):
            confirm_csa_payment_quote(quote_token=token, user=user)
    else:
        assert results["confirm"]["outcome"] == "committed"
        item = CSAPurchaseRequest.objects.get(pk=results["confirm"]["id"])
        assert item.address_snapshot == address_before
        assert item.user_id == user.pk and item.status == "payment_confirmed"
        assert financial_history() == results["confirm"]["history"]
        replay = confirm_csa_payment_quote(quote_token=token, user=user)
        assert replay.pk == item.pk
        assert financial_history() == results["confirm"]["history"]
        assert CSAPurchaseRequest.objects.count() == CSAPurchasePayment.objects.count() == 1
        assert CouponUsage.objects.get().purchase_request_id == item.pk
        assert coupon.used_count == 1
        assert item.payments.get().status == "reported"
        assert ShippingAddress.objects.get(pk=current.pk).address == new_address["address"]
