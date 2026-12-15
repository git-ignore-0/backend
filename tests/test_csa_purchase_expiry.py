import uuid
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from identity.models import AuditLog
from memberships.expiry import (
    EXPIRED_REASON,
    MAX_EXPIRY_SECONDS,
    MIN_EXPIRY_SECONDS,
    expire_csa_purchase_request_if_due,
    expire_csa_purchase_requests,
    purchase_request_expiry_seconds,
)
from memberships.models import (
    CSAContract,
    CSAPurchaseRequest,
    CSAPurchaseRequestStatus,
    Membership,
    MembershipPackage,
    MembershipPackagePriceOption,
    MembershipPaymentSettings,
)
from memberships.purchases import (
    PurchaseRequestExpired,
    approve_csa_purchase_request,
    confirm_csa_purchase_payment,
    create_csa_purchase_request,
    mark_csa_purchase_request_refunded,
    reject_csa_purchase_request,
)
from memberships.terms import get_current_csa_terms
from memberships.views import admin_csa_purchase_payload
from tests.csa_purchase_helpers import race_purchases
from tests.csa_user_helpers import make_csa_user
from tests.csa_user_helpers import purchase_client as purchase_client
from tests.csa_user_helpers import purchase_user as purchase_user

CREATE_URL = "/api/v1/public/csa-purchase-requests"
LOOKUP_URL = "/api/v1/public/csa-contract-tracker/lookup"
CONTRACT_URL = "/api/v1/public/csa-contract-tracker/contract"
PDF_URL = f"{CONTRACT_URL}/pdf"
TEST_BANK = {"bin": "970436", "name": "Vietcombank"}


@pytest.fixture(autouse=True)
def expiry_environment(monkeypatch, settings, tmp_path, default_supported_shipping_area):
    monkeypatch.setattr("memberships.banks.get_transfer_banks", lambda: [TEST_BANK])
    settings.CSA_CONTRACT_PRIVATE_STORAGE_ROOT = tmp_path / "contracts"


@pytest.fixture
def package_and_option():
    package = MembershipPackage.objects.create(
        name="Expiry package",
        description="Seasonal vegetables",
    )
    option = MembershipPackagePriceOption.objects.create(
        package=package,
        duration_months=3,
        monthly_price_vnd=500_000,
    )
    return package, option


@pytest.fixture
def payment_settings():
    return MembershipPaymentSettings.objects.create(
        direct_transfer_enabled=True,
        bank_bin=TEST_BANK["bin"],
        bank_name=TEST_BANK["name"],
        account_number="123456789",
        account_name="NATURAL FARMING VIETNAM",
    )


@pytest.fixture
def request_factory(package_and_option, payment_settings, csa_terms_documents):
    package, option = package_and_option

    def create(*, phone="0912345678", status=CSAPurchaseRequestStatus.PENDING, user=None):
        owner = user or make_csa_user(
            phone=phone, name="Expiry purchaser", address="12 Orchard Road"
        )
        item = create_csa_purchase_request(
            user=owner,
            package_id=package.pk,
            price_option_id=option.pk,
        )
        if status == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED:
            item.status = status
            item.payment_confirmed_at = timezone.now()
            item.save(update_fields=["status", "payment_confirmed_at", "updated_at"])
        return item, owner

    return create


def make_due(item, *, now=None):
    now = now or timezone.now()
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(expires_at=now - timedelta(seconds=1))
    item.refresh_from_db()
    return now


@override_settings(CSA_PURCHASE_REQUEST_EXPIRY_SECONDS=3600)
@pytest.mark.django_db
def test_new_request_uses_server_time_for_expiry(request_factory):
    before = timezone.now()
    item, _owner = request_factory()
    after = timezone.now()

    assert item.expires_at is not None
    assert before + timedelta(seconds=3600) <= item.expires_at
    assert item.expires_at <= after + timedelta(seconds=3600)
    assert item.expires_at - item.terms_accepted_at == timedelta(seconds=3600)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(0, MIN_EXPIRY_SECONDS), (10**9, MAX_EXPIRY_SECONDS)],
)
def test_runtime_expiry_setting_is_bounded(settings, configured, expected):
    settings.CSA_PURCHASE_REQUEST_EXPIRY_SECONDS = configured

    assert purchase_request_expiry_seconds() == expected


@override_settings(CSA_PURCHASE_REQUEST_EXPIRY_SECONDS=3600)
@pytest.mark.django_db
def test_public_create_rejects_client_expiry_and_returns_server_expiry(
    purchase_client, package_and_option, payment_settings
):
    package, option = package_and_option
    terms = get_current_csa_terms("vi")
    payload = {
        "package_id": str(package.pk),
        "price_option_id": str(option.pk),
        "terms_accepted": True,
        "terms_version": terms["version"],
        "terms_hash": terms["hash"],
    }
    rejected = purchase_client.post(
        CREATE_URL,
        {**payload, "expires_at": "2099-01-01T00:00:00Z"},
        format="json",
    )
    response = purchase_client.post(CREATE_URL, payload, format="json")

    assert rejected.status_code == 400
    assert response.status_code == 201
    item = CSAPurchaseRequest.objects.get(pk=response.json()["data"]["id"])
    assert response.json()["data"]["expires_at"] == item.expires_at.isoformat()
    assert item.expires_at.year != 2099


@pytest.mark.parametrize(
    "initial_status",
    [CSAPurchaseRequestStatus.PENDING, CSAPurchaseRequestStatus.PAYMENT_CONFIRMED],
)
@pytest.mark.django_db
def test_overdue_open_request_expires_once(initial_status, request_factory):
    item, _owner = request_factory(status=initial_status)
    now = make_due(item)

    assert expire_csa_purchase_requests(now=now, batch_size=1) == 1
    assert expire_csa_purchase_requests(now=now, batch_size=1) == 0

    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    assert item.expired_at == now
    assert item.expired_reason == EXPIRED_REASON
    assert item.membership_id is None
    logs = AuditLog.objects.filter(action="csa_purchase_request.expired")
    assert logs.count() == 1
    assert logs.get().context == {
        "request_id": str(item.pk),
        "expired_at": now.isoformat(),
        "expired_reason": EXPIRED_REASON,
    }


@pytest.mark.django_db
def test_not_due_and_existing_terminal_requests_are_not_expired(request_factory):
    not_due, _owner = request_factory(phone="0912345678")
    approved, _owner = request_factory(phone="0922345678")
    rejected, _owner = request_factory(phone="0932345678")
    approved.status = CSAPurchaseRequestStatus.APPROVED
    approved.save(update_fields=["status", "updated_at"])
    rejected.status = CSAPurchaseRequestStatus.REJECTED
    rejected.save(update_fields=["status", "updated_at"])
    CSAPurchaseRequest.objects.filter(pk__in=[approved.pk, rejected.pk]).update(
        expires_at=timezone.now() - timedelta(days=1)
    )

    assert expire_csa_purchase_requests() == 0
    assert CSAPurchaseRequest.objects.get(pk=not_due.pk).status == CSAPurchaseRequestStatus.PENDING
    assert (
        CSAPurchaseRequest.objects.get(pk=approved.pk).status == CSAPurchaseRequestStatus.APPROVED
    )
    assert (
        CSAPurchaseRequest.objects.get(pk=rejected.pk).status == CSAPurchaseRequestStatus.REJECTED
    )


@pytest.mark.django_db
def test_expired_request_cannot_confirm_approve_or_reject(request_factory, active_user):
    item, owner = request_factory(status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED)
    now = make_due(item)
    assert expire_csa_purchase_requests(now=now) == 1

    with pytest.raises(PurchaseRequestExpired):
        confirm_csa_purchase_payment(
            request_id=item.pk,
            user=owner,
        )
    with pytest.raises(PurchaseRequestExpired):
        approve_csa_purchase_request(
            request_id=item.pk,
            start_date=timezone.localdate(),
            actor=active_user,
        )
    with pytest.raises(PurchaseRequestExpired):
        reject_csa_purchase_request(
            request_id=item.pk,
            reason="Must remain expired",
            actor=active_user,
        )
    with pytest.raises(PurchaseRequestExpired):
        mark_csa_purchase_request_refunded(
            request_id=item.pk,
            actor=active_user,
            note="Must remain expired",
        )

    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert not Membership.objects.exists()
    assert not CSAContract.objects.exists()


@pytest.mark.django_db
def test_confirm_endpoint_returns_stable_expired_error(
    purchase_client, purchase_user, request_factory
):
    item, owner = request_factory(user=purchase_user)
    make_due(item)

    response = purchase_client.post(
        f"{CREATE_URL}/{item.pk}/confirm-payment",
        {},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "csa_purchase_request_expired"}]


@pytest.mark.django_db
def test_new_request_with_same_phone_is_allowed_after_automatic_expiry(request_factory):
    previous, owner = request_factory()
    make_due(previous)

    current, _owner = request_factory(user=owner)

    previous.refresh_from_db()
    assert previous.status == CSAPurchaseRequestStatus.EXPIRED
    assert previous.open_slot is None
    assert current.status == CSAPurchaseRequestStatus.PENDING
    assert current.open_slot is True
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1


@pytest.mark.django_db
def test_tracker_auto_expires_request_and_denies_contract_and_pdf(request_factory):
    item, _owner = request_factory()
    make_due(item)
    client = APIClient()

    lookup = client.post(
        LOOKUP_URL,
        {"reference_code": item.request_code, "phone": "0912345678"},
        format="json",
    )

    assert lookup.status_code == 200
    data = lookup.json()["data"]
    assert data["reference_code"] == item.request_code
    assert data["status"] == CSAPurchaseRequestStatus.EXPIRED
    assert data["expires_at"] is not None
    assert data["contract"] is None
    assert data["pdf_available"] is False
    assert "membership_start_date" not in data
    assert client.get(CONTRACT_URL).status_code == 404
    assert client.get(PDF_URL).status_code == 404


@pytest.mark.django_db
def test_admin_payload_exposes_expiry_state_without_guest_fields(request_factory):
    item, owner = request_factory()
    now = make_due(item)
    expire_csa_purchase_requests(now=now)
    item.refresh_from_db()

    data = admin_csa_purchase_payload(item)

    assert data["status"] == CSAPurchaseRequestStatus.EXPIRED
    assert data["expires_at"] == item.expires_at.isoformat()
    assert data["expired_at"] == now.isoformat()
    assert data["expired_reason"] == EXPIRED_REASON


@pytest.mark.django_db
def test_legacy_request_without_expiry_remains_readable_and_confirmable(request_factory):
    item, owner = request_factory()
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(expires_at=None)

    assert expire_csa_purchase_requests() == 0
    confirmed = confirm_csa_purchase_payment(
        request_id=item.pk,
        user=owner,
    )

    assert confirmed.status == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED
    assert confirmed.expires_at is None


@pytest.mark.django_db
def test_command_batches_is_idempotent_and_does_not_output_sensitive_data(request_factory):
    items = [
        request_factory(phone=phone)[0] for phone in ("0912345678", "0922345678", "0932345678")
    ]
    for item in items:
        make_due(item)
    output = StringIO()

    call_command("expire_csa_purchase_requests", batch_size=1, stdout=output)

    assert output.getvalue().strip() == "Expired 3 CSA purchase request(s)."
    assert not any(item.phone_e164 in output.getvalue() for item in items)
    assert not any(str(item.pk) in output.getvalue() for item in items)
    second_output = StringIO()
    call_command("expire_csa_purchase_requests", batch_size=2, stdout=second_output)
    assert second_output.getvalue().strip() == "Expired 0 CSA purchase request(s)."
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 3


@pytest.mark.django_db
def test_command_dry_run_does_not_change_requests(request_factory):
    item, _owner = request_factory()
    make_due(item)
    output = StringIO()

    call_command("expire_csa_purchase_requests", dry_run=True, stdout=output)

    item.refresh_from_db()
    assert output.getvalue().strip() == "Would expire 1 CSA purchase request(s)."
    assert item.status == CSAPurchaseRequestStatus.PENDING
    assert not AuditLog.objects.filter(action="csa_purchase_request.expired").exists()


@pytest.mark.django_db(transaction=True)
def test_single_expiry_owns_transaction_and_respects_outer_rollback(
    request_factory, csa_terms_documents
):
    item, _ = request_factory()
    deadline = item.expires_at
    with transaction.atomic():
        assert expire_csa_purchase_request_if_due(request_id=item.pk, now=deadline)
        transaction.set_rollback(True)
    item.refresh_from_db()
    assert item.open_slot is True
    assert not AuditLog.objects.filter(action="csa_purchase_request.expired").exists()
    assert expire_csa_purchase_request_if_due(request_id=item.pk, now=deadline)
    assert not expire_csa_purchase_request_if_due(request_id=item.pk, now=deadline)
    item.refresh_from_db()
    assert item.expired_at == deadline
    assert item.open_slot is None
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1


@pytest.mark.django_db
def test_worker_locks_owners_before_requests(request_factory, monkeypatch, csa_terms_documents):
    from django.db.models import QuerySet

    from identity.models import User

    for phone in ("0912345678", "0912345679"):
        item, _ = request_factory(phone=phone)
        make_due(item)
    locks = []
    fetch = QuerySet._fetch_all

    def observe(queryset):
        if queryset.query.select_for_update and queryset.model in {User, CSAPurchaseRequest}:
            if queryset._result_cache is None:
                locks.append(queryset.model)
        return fetch(queryset)

    monkeypatch.setattr(QuerySet, "_fetch_all", observe)
    assert expire_csa_purchase_requests(batch_size=2) == 2
    assert locks == [User, CSAPurchaseRequest]


@pytest.mark.django_db
def test_reject_rechecks_deadline_after_request_lock(
    request_factory, active_user, monkeypatch, csa_terms_documents
):
    from django.db.models import QuerySet

    item, _ = request_factory()
    now = [timezone.now()]
    get = QuerySet.get

    def after_wait(queryset, *args, **kwargs):
        result = get(queryset, *args, **kwargs)
        if queryset.model is CSAPurchaseRequest and queryset.query.select_for_update:
            now[0] = item.expires_at
        return result

    monkeypatch.setattr(timezone, "now", lambda: now[0])
    monkeypatch.setattr(QuerySet, "get", after_wait)
    with pytest.raises(PurchaseRequestExpired):
        reject_csa_purchase_request(request_id=item.pk, actor=active_user, reason="Declined")
    item.refresh_from_db()
    assert item.expired_at == item.expires_at
    assert item.rejected_at is None
    assert item.open_slot is None


def assert_expiry_race(item, operation):
    before = list(item.payments.values())

    def attempt():
        with pytest.raises(PurchaseRequestExpired):
            operation()

    count, _ = race_purchases(lambda: expire_csa_purchase_requests(batch_size=1), attempt)
    assert count in (0, 1)
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    assert item.rejected_at is None and item.approved_at is None
    assert list(item.payments.values()) == before
    assert not Membership.objects.exists()
    assert not CSAContract.objects.exists()
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1
    assert not AuditLog.objects.filter(
        action__in=[
            "csa_payment.confirmed",
            "csa_purchase_request.rejected",
            "csa_purchase_request.approved",
        ]
    ).exists()


@pytest.mark.skipif(
    not connection.features.has_select_for_update,
    reason="SQLite does not provide row-level SELECT FOR UPDATE semantics",
)
@pytest.mark.django_db(transaction=True)
def test_concurrent_expire_and_confirm_have_one_terminal_winner(
    request_factory, csa_terms_documents
):
    item, owner = request_factory()
    make_due(item)
    assert_expiry_race(item, lambda: confirm_csa_purchase_payment(request_id=item.pk, user=owner))


@pytest.mark.skipif(
    not connection.features.has_select_for_update,
    reason="SQLite does not provide row-level SELECT FOR UPDATE semantics",
)
@pytest.mark.django_db(transaction=True)
def test_concurrent_expire_and_approve_create_no_domain_objects(
    request_factory, active_user, csa_terms_documents
):
    item, _ = request_factory(status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED)
    make_due(item)
    assert_expiry_race(
        item,
        lambda: approve_csa_purchase_request(
            request_id=item.pk, start_date=timezone.localdate(), actor=active_user
        ),
    )


@pytest.mark.django_db(transaction=True)
def test_expiry_and_rejection_release_once(request_factory, active_user, csa_terms_documents):
    item, owner = request_factory(status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED)
    coupon, usage = reserve_coupon(item, owner)
    make_due(item)

    def reject():
        reject_csa_purchase_request(request_id=item.pk, actor=active_user, reason="Declined")

    if connection.features.has_select_for_update:
        assert_expiry_race(item, reject)
    else:
        with pytest.raises(PurchaseRequestExpired):
            reject()
    item.refresh_from_db()
    coupon.refresh_from_db()
    usage.refresh_from_db()
    assert coupon.used_count == 0
    assert usage.release_reason == "expired"
    assert usage.active_slot is None
    assert item.refund_status == "not_applicable"
    assert item.open_slot is None
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("attempts", [1, 2])
def test_owner_confirmation_commits_new_expiry_before_business_error(request_factory, attempts):
    item, owner = request_factory()
    make_due(item)
    for _ in range(attempts):
        with pytest.raises(PurchaseRequestExpired):
            confirm_csa_purchase_payment(request_id=item.pk, user=owner)
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    assert item.expired_at is not None
    assert item.expired_reason == EXPIRED_REASON
    assert (
        AuditLog.objects.filter(
            action="csa_purchase_request.expired", context__request_id=str(item.pk)
        ).count()
        == 1
    )
    assert not Membership.objects.exists()
    assert not CSAContract.objects.exists()


@pytest.mark.django_db
def test_foreign_confirmation_does_not_expire_or_disclose_target(request_factory, active_user):
    from memberships.purchases import PurchaseConfirmationDenied

    item, _owner = request_factory()
    make_due(item)
    before = CSAPurchaseRequest.objects.filter(pk=item.pk).values().get()
    with pytest.raises(PurchaseConfirmationDenied) as foreign:
        confirm_csa_purchase_payment(request_id=item.pk, user=active_user)
    with pytest.raises(PurchaseConfirmationDenied) as missing:
        confirm_csa_purchase_payment(request_id=uuid.uuid4(), user=active_user)
    assert foreign.value.code == missing.value.code
    assert CSAPurchaseRequest.objects.filter(pk=item.pk).values().get() == before
    assert not AuditLog.objects.filter(action="csa_purchase_request.expired").exists()


def reserve_coupon(item, owner):
    from memberships.models import CouponUsage, CSACoupon

    now = timezone.now()
    coupon = CSACoupon.objects.create(
        code="CONFIRM-EXPIRY",
        discount_type="fixed",
        discount_value=100,
        used_count=1,
        usage_limit=2,
        starts_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
    )
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(
        coupon=coupon,
        coupon_snapshot={"coupon_code": coupon.code},
        customer_payable_total_snapshot=item.amount_snapshot - 100,
    )
    usage = CouponUsage.objects.create(coupon=coupon, user=owner, purchase_request=item)
    return coupon, usage


@pytest.mark.django_db
def test_expiring_confirmation_releases_coupon_once(request_factory):
    item, owner = request_factory()
    coupon, usage = reserve_coupon(item, owner)
    make_due(item)
    for _ in range(2):
        with pytest.raises(PurchaseRequestExpired):
            confirm_csa_purchase_payment(request_id=item.pk, user=owner)
    usage.refresh_from_db()
    coupon.refresh_from_db()
    assert usage.active_slot is None
    assert usage.released_at is not None
    assert usage.release_reason == "expired"
    assert coupon.used_count == 0
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1


@pytest.mark.django_db
def test_owner_confirmation_keeps_normal_payment_atomic(request_factory):
    from memberships.models import CSAPurchasePayment, CSAPurchasePaymentStatus

    item, owner = request_factory()
    with CaptureQueriesContext(connection) as queries:
        result = confirm_csa_purchase_payment(request_id=item.pk, user=owner)
    assert result.status == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED
    payment_reads = [
        query["sql"]
        for query in queries
        if query["sql"].startswith("SELECT") and CSAPurchasePayment._meta.db_table in query["sql"]
    ]
    # Legacy schedule lookup, materialized rows, and the immutable-field check on save.
    assert len(payment_reads) <= 3
    payment = CSAPurchasePayment.objects.get(purchase_request=item)
    assert payment.status == CSAPurchasePaymentStatus.REPORTED
    assert not AuditLog.objects.filter(action="csa_purchase_request.expired").exists()


@pytest.mark.django_db
def test_failed_nonexpired_confirmation_rolls_back_reported_payment(request_factory, monkeypatch):
    from memberships.models import CSAPurchasePayment

    item, owner = request_factory()
    before = CSAPurchaseRequest.objects.filter(pk=item.pk).values().get()
    existing_payments = list(CSAPurchasePayment.objects.order_by("pk").values())
    original = CSAPurchaseRequest.save

    def fail_after_payment_report(instance, *args, **kwargs):
        if instance.pk == item.pk and instance.status == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED:
            raise RuntimeError("confirmation write failure")
        return original(instance, *args, **kwargs)

    monkeypatch.setattr(CSAPurchaseRequest, "save", fail_after_payment_report)
    with pytest.raises(RuntimeError, match="confirmation write failure"):
        confirm_csa_purchase_payment(request_id=item.pk, user=owner)
    assert CSAPurchaseRequest.objects.filter(pk=item.pk).values().get() == before
    assert list(CSAPurchasePayment.objects.order_by("pk").values()) == existing_payments


@pytest.mark.skipif(
    not connection.features.has_select_for_update,
    reason="Requires native row locks; SQLite cannot prove expiry concurrency",
)
@pytest.mark.django_db(transaction=True)
def test_two_owner_confirmations_persist_one_expiry_transition(
    request_factory, csa_terms_documents
):
    item, owner = request_factory()
    make_due(item)

    def confirm():
        with pytest.raises(PurchaseRequestExpired):
            confirm_csa_purchase_payment(request_id=item.pk, user=owner)

    race_purchases(confirm, confirm)
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1


@pytest.mark.django_db
def test_approval_rechecks_deadline_after_owner_wait_and_commits_expiry(
    request_factory, active_user, monkeypatch
):
    import memberships.purchases as purchases

    item, _owner = request_factory(status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED)
    start = timezone.now()
    deadline = start + timedelta(minutes=1)
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(expires_at=deadline)
    from django.db.models import QuerySet

    from identity.models import User

    clock = [start]
    original_first = QuerySet.first

    def after_owner_wait(queryset, *args, **kwargs):
        result = original_first(queryset, *args, **kwargs)
        if queryset.model is User:
            clock[0] = deadline + timedelta(seconds=1)
        return result

    monkeypatch.setattr(purchases.timezone, "now", lambda: clock[0])
    monkeypatch.setattr(QuerySet, "first", after_owner_wait)
    with pytest.raises(PurchaseRequestExpired):
        approve_csa_purchase_request(
            request_id=item.pk,
            start_date=start.date(),
            actor=active_user,
        )
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1
    assert not Membership.objects.exists()
    assert not CSAContract.objects.exists()


@pytest.mark.django_db
def test_ineligible_owner_cannot_mutate_due_purchase(request_factory):
    from identity.models import AccountStatus
    from identity.services import transition_account
    from memberships.purchases import AuthAccountInactive

    item, owner = request_factory()
    make_due(item)
    owner = transition_account(owner, AccountStatus.SUSPENDED)
    before = CSAPurchaseRequest.objects.filter(pk=item.pk).values().get()
    with pytest.raises(AuthAccountInactive):
        confirm_csa_purchase_payment(request_id=item.pk, user=owner)
    assert CSAPurchaseRequest.objects.filter(pk=item.pk).values().get() == before
    assert not AuditLog.objects.filter(action="csa_purchase_request.expired").exists()


@pytest.mark.django_db(transaction=True)
def test_reject_and_refund_replays_preserve_one_release(
    request_factory, active_user, csa_terms_documents
):
    item, owner = request_factory(status=CSAPurchaseRequestStatus.PAYMENT_CONFIRMED)
    coupon, usage = reserve_coupon(item, owner)
    for _ in range(2):
        rejected = reject_csa_purchase_request(
            request_id=item.pk, actor=active_user, reason="Declined"
        )
        assert rejected.refund_status == "pending"
        assert rejected.open_slot is None
    for _ in range(2):
        result = mark_csa_purchase_request_refunded(request_id=item.pk, actor=active_user)
        assert result.refund_status == "completed"
    coupon.refresh_from_db()
    usage.refresh_from_db()
    assert coupon.used_count == 0
    assert usage.active_slot is None
    assert usage.release_reason == "rejected"
    assert AuditLog.objects.filter(action="csa_purchase_request.rejected").count() == 1
    assert AuditLog.objects.filter(action="csa_purchase_request.refund_completed").count() == 1
    assert not Membership.objects.exists()
    assert not CSAContract.objects.exists()


@pytest.mark.django_db
def test_reassigned_phone_locks_both_owners_before_catalog(
    request_factory, monkeypatch, csa_terms_documents
):
    from django.db.models import QuerySet

    from identity.models import User

    old, previous = request_factory()
    make_due(old)
    previous.login_phone_number = "0912345679"
    previous.save(update_fields=["login_phone_number"])
    buyer = make_csa_user()
    locked = []
    fetch = QuerySet._fetch_all

    def observe(queryset):
        fresh = queryset._result_cache is None
        fetch(queryset)
        if fresh and queryset.query.select_for_update and queryset.model is User:
            locked.append([row.pk for row in queryset._result_cache if isinstance(row, User)])

    monkeypatch.setattr(QuerySet, "_fetch_all", observe)
    current, _ = request_factory(user=buyer)
    old.refresh_from_db()
    assert old.open_slot is None
    assert current.open_slot is True
    assert locked[0] == sorted([previous.pk, buyer.pk])


@pytest.mark.django_db
@pytest.mark.parametrize("standalone", [True, False])
def test_expiry_uses_open_status_even_with_null_legacy_slot(
    request_factory, standalone, csa_terms_documents
):
    item, _ = request_factory()
    now = make_due(item)
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(open_slot=None)
    assert expire_csa_purchase_requests(now=now, dry_run=True) == 1
    if standalone:
        assert expire_csa_purchase_request_if_due(request_id=item.pk, now=now)
    else:
        assert expire_csa_purchase_requests(now=now) == 1
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1


@pytest.mark.django_db(transaction=True)
def test_two_expiry_workers_release_one_voucher(request_factory, csa_terms_documents):
    item, owner = request_factory()
    coupon, usage = reserve_coupon(item, owner)
    make_due(item)

    def worker():
        return expire_csa_purchase_requests(batch_size=1)

    results = (
        race_purchases(worker, worker)
        if connection.features.has_select_for_update
        else (worker(), worker())
    )
    assert sorted(results) == [0, 1]
    coupon.refresh_from_db()
    usage.refresh_from_db()
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    assert coupon.used_count == 0
    assert usage.released_at is not None and usage.release_reason == "expired"
    assert AuditLog.objects.filter(action="csa_purchase_request.expired").count() == 1
