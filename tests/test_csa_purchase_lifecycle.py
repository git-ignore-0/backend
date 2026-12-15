import secrets
from datetime import timedelta
from decimal import Decimal

import pytest
from oauth2_provider.models import AccessToken
from rest_framework.test import APIClient

from identity.models import AuditLog
from memberships.expiry import expire_open_csa_purchase_requests_for_user
from memberships.models import (
    CouponUsage,
    CSAPurchasePaymentStatus,
    CSAPurchaseRequest,
    CSAPurchaseRequestStatus,
    MembershipPackage,
    MembershipPackagePriceOption,
)
from memberships.purchases import (
    confirm_csa_purchase_payment,
    create_csa_purchase_request,
    reject_csa_purchase_request,
    update_membership_payment_settings,
)
from tests.csa_purchase_helpers import make_coupon, make_plan, purchase_payload
from tests.csa_user_helpers import make_csa_user
from tests.csa_user_helpers import purchase_client as purchase_client
from tests.csa_user_helpers import purchase_user as purchase_user

BANK = {"bin": "970436", "name": "Vietcombank"}

CREATE_URL = "/api/v1/public/csa-purchase-requests"
OWN_URL = "/api/v1/csa-purchase-requests"


@pytest.fixture(autouse=True)
def voucher_purchase_isolation(monkeypatch, default_supported_shipping_area):
    monkeypatch.setattr("memberships.banks.get_transfer_banks", lambda: [BANK])


@pytest.fixture
def catalog():
    package = MembershipPackage.objects.create(name="CSA voucher package")
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=3, monthly_price_vnd=400_000
    )
    return package, option


@pytest.fixture
def payment_settings():
    return update_membership_payment_settings(
        bank_bin=BANK["bin"],
        bank_name=BANK["name"],
        account_number="123456789",
        account_name="NATURAL FARMING VIETNAM",
        direct_transfer_enabled=True,
    )


def confirm_url(request_id):
    return f"{CREATE_URL}/{request_id}/confirm-payment"


@pytest.mark.django_db
@pytest.mark.parametrize(
    (
        "payment_type",
        "discount_type",
        "value",
        "expected_discount",
        "expected_first",
        "expected_total",
    ),
    [
        ("full", "percent", "10", "110000", "990000", "990000"),
        ("full", "fixed", "1100000", "1100000", "0", "0"),
        ("installment", "percent", "10", "50000", "450000", "1250000"),
        ("installment", "fixed", "500000", "500000", "0", "800000"),
    ],
)
def test_direct_create_applies_voucher_and_holds_it_until_the_user_reports_payment(
    purchase_client,
    catalog,
    payment_settings,
    payment_type,
    discount_type,
    value,
    expected_discount,
    expected_first,
    expected_total,
):
    package, option = catalog
    plan = make_plan(option, payment_type=payment_type)
    coupon = make_coupon(discount_type=discount_type, value=value)

    created = purchase_client.post(
        CREATE_URL,
        {**purchase_payload(package, option, plan), "coupon_code": " tettrungthu2026 "},
        format="json",
    )

    assert created.status_code == 201, created.json()
    data = created.json()["data"]
    assert data["status"] == "pending"
    assert data["coupon"]["code"] == coupon.code
    assert data["coupon"]["discount_amount"] == expected_discount
    assert data["customer_payable_total"] == expected_total
    assert data["initial_payment_amount"] == expected_first
    assert data["qr_payload"]["amount"] == expected_first
    item = CSAPurchaseRequest.objects.get(pk=data["id"])
    assert item.coupon_id == coupon.pk
    assert item.coupon_snapshot["customer_payable_total"] == expected_total
    assert str(item.customer_payable_total_snapshot) == expected_total
    assert item.amount_snapshot == int(plan.total_amount)
    coupon.refresh_from_db()
    assert coupon.used_count == 1
    assert CouponUsage.objects.get(purchase_request=item).released_at is None

    confirmed = purchase_client.post(confirm_url(item.pk), {}, format="json")

    assert confirmed.status_code == 200, confirmed.json()
    first = item.payments.get(installment_sequence=1)
    assert first.amount_due == Decimal(expected_first)
    assert first.status == CSAPurchasePaymentStatus.REPORTED
    coupon.refresh_from_db()
    assert coupon.used_count == 1


@pytest.mark.django_db
def test_direct_create_without_a_voucher_is_unchanged(purchase_client, catalog, payment_settings):
    package, option = catalog
    plan = make_plan(option, payment_type="installment")

    created = purchase_client.post(
        CREATE_URL, purchase_payload(package, option, plan), format="json"
    )

    assert created.status_code == 201, created.json()
    item = CSAPurchaseRequest.objects.get(pk=created.json()["data"]["id"])
    assert item.coupon_id is None and item.coupon_snapshot is None
    assert item.payment_installments_snapshot[0]["amount"] == "500000"
    assert not CouponUsage.objects.exists()


@pytest.mark.django_db
def test_direct_create_rejects_an_unknown_voucher_without_creating_a_request(
    purchase_client, catalog, payment_settings
):
    package, option = catalog
    plan = make_plan(option, payment_type="full")

    response = purchase_client.post(
        CREATE_URL,
        {**purchase_payload(package, option, plan), "coupon_code": "NOSUCHCODE"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "coupon_invalid"
    assert not CSAPurchaseRequest.objects.exists()


@pytest.mark.django_db
def test_direct_create_rejects_an_exhausted_voucher(purchase_client, catalog, payment_settings):
    package, option = catalog
    plan = make_plan(option, payment_type="full")
    make_coupon(usage_limit=1, used_count=1)

    response = purchase_client.post(
        CREATE_URL,
        {**purchase_payload(package, option, plan), "coupon_code": "TETTRUNGTHU2026"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "coupon_usage_exhausted"
    assert not CSAPurchaseRequest.objects.exists()


@pytest.mark.django_db
def test_a_rejected_open_request_attempt_does_not_hold_the_voucher(
    purchase_user, catalog, payment_settings
):
    package, option = catalog
    plan = make_plan(option, payment_type="full")
    coupon = make_coupon(value="100000")
    create_csa_purchase_request(
        package_id=package.pk,
        price_option_id=option.pk,
        payment_plan_id=plan.pk,
        user=purchase_user,
    )

    with pytest.raises(Exception) as error:
        create_csa_purchase_request(
            package_id=package.pk,
            price_option_id=option.pk,
            payment_plan_id=plan.pk,
            coupon_code=coupon.code,
            user=purchase_user,
        )

    assert error.value.code == "csa_purchase_request_open_exists"
    coupon.refresh_from_db()
    assert coupon.used_count == 0


@pytest.mark.django_db
def test_an_expired_pending_request_releases_its_voucher(purchase_user, catalog, payment_settings):
    package, option = catalog
    plan = make_plan(option, payment_type="full")
    coupon = make_coupon(value="100000")
    item = create_csa_purchase_request(
        package_id=package.pk,
        price_option_id=option.pk,
        payment_plan_id=plan.pk,
        coupon_code=coupon.code,
        user=purchase_user,
    )
    coupon.refresh_from_db()
    assert coupon.used_count == 1

    expired = expire_open_csa_purchase_requests_for_user(
        user_id=purchase_user.pk, now=item.expires_at + timedelta(seconds=1)
    )

    assert expired == 1
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    coupon.refresh_from_db()
    assert coupon.used_count == 0
    assert CouponUsage.objects.get(purchase_request=item).released_at is not None


def create_request(user, catalog, plan, **extra):
    package, option = catalog
    return create_csa_purchase_request(
        package_id=package.pk,
        price_option_id=option.pk,
        payment_plan_id=plan.pk,
        user=user,
        **extra,
    )


@pytest.fixture
def other_client(access_token):
    other = make_csa_user(phone="0987654321", name="Trần Thị Bình")
    token = AccessToken.objects.create(
        user=other,
        application=access_token.application,
        token=secrets.token_urlsafe(32),
        expires=access_token.expires,
        scope="profile email",
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
    return client


@pytest.mark.django_db
def test_owner_detail_of_a_pending_request_shows_how_to_pay_and_the_open_actions(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="installment")
    item = create_request(purchase_user, catalog, plan)

    response = purchase_client.get(f"{OWN_URL}/{item.request_code}")

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["id"] == str(item.pk)
    assert data["status"] == "pending"
    assert data["allowed_actions"] == ["confirm_payment", "cancel"]
    assert data["payment"]["transfer_content"] == item.request_code
    assert data["payment"]["bank_name"] == "Vietcombank"
    assert data["payment"]["qr_payload"]["amount"] == "500000"
    assert data["initial_payment_amount"] == "500000"


@pytest.mark.django_db
def test_owner_detail_after_reporting_a_payment_keeps_the_instructions_but_no_actions(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)
    confirm_csa_purchase_payment(request_id=item.pk, user=purchase_user)

    data = purchase_client.get(f"{OWN_URL}/{item.request_code}").json()["data"]

    assert data["status"] == "payment_confirmed"
    assert data["allowed_actions"] == []
    assert data["payment"]["transfer_content"] == item.request_code


@pytest.mark.django_db
def test_owner_detail_of_a_rejected_request_shows_the_reason_and_no_payment(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)
    reject_csa_purchase_request(request_id=item.pk, reason="Sai số tiền", actor=None)

    data = purchase_client.get(f"{OWN_URL}/{item.request_code}").json()["data"]

    assert data["status"] == "rejected"
    assert data["rejection_reason"] == "Sai số tiền"
    assert data["allowed_actions"] == []
    assert "payment" not in data


@pytest.mark.django_db
def test_cancel_closes_a_pending_request_frees_the_slot_and_releases_the_voucher(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    coupon = make_coupon(value="100000")
    item = create_request(purchase_user, catalog, plan, coupon_code=coupon.code)
    coupon.refresh_from_db()
    assert coupon.used_count == 1

    response = purchase_client.post(f"{OWN_URL}/{item.request_code}/cancel", {}, format="json")

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["status"] == "expired"
    assert data["expired_reason"] == "customer_cancelled"
    assert data["allowed_actions"] == []
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.EXPIRED
    assert item.open_slot is None
    coupon.refresh_from_db()
    assert coupon.used_count == 0
    assert CouponUsage.objects.get(purchase_request=item).release_reason == "cancelled"
    assert AuditLog.objects.filter(
        action="csa_purchase_request.cancelled", user=purchase_user
    ).exists()
    assert create_request(purchase_user, catalog, plan, coupon_code=coupon.code).status == (
        CSAPurchaseRequestStatus.PENDING
    )


@pytest.mark.django_db
def test_cancel_is_idempotent_and_the_cancelled_request_keeps_its_reason(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)
    url = f"{OWN_URL}/{item.request_code}/cancel"

    first = purchase_client.post(url, {}, format="json")
    again = purchase_client.post(url, {}, format="json")

    assert first.status_code == again.status_code == 200
    assert again.json()["data"]["expired_reason"] == "customer_cancelled"
    assert AuditLog.objects.filter(action="csa_purchase_request.cancelled").count() == 1
    detail = purchase_client.get(f"{OWN_URL}/{item.request_code}").json()["data"]
    assert detail["status"] == "expired" and detail["expired_reason"] == "customer_cancelled"
    assert "payment" not in detail


@pytest.mark.django_db
def test_cancel_is_refused_once_the_payment_was_reported(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)
    confirm_csa_purchase_payment(request_id=item.pk, user=purchase_user)

    response = purchase_client.post(f"{OWN_URL}/{item.request_code}/cancel", {}, format="json")

    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "csa_purchase_request_not_pending"
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED


@pytest.mark.django_db
def test_cancel_of_an_overdue_request_reports_it_as_expired_not_cancelled(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(
        expires_at=item.created_at - timedelta(seconds=1)
    )

    response = purchase_client.post(f"{OWN_URL}/{item.request_code}/cancel", {}, format="json")

    assert response.status_code == 200
    assert response.json()["data"]["expired_reason"] == "request_expiry_elapsed"


@pytest.mark.django_db
def test_cancel_and_detail_hide_another_users_request(
    other_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)

    cancel = other_client.post(f"{OWN_URL}/{item.request_code}/cancel", {}, format="json")
    detail = other_client.get(f"{OWN_URL}/{item.request_code}")

    assert cancel.status_code == detail.status_code == 404
    item.refresh_from_db()
    assert item.status == CSAPurchaseRequestStatus.PENDING


@pytest.mark.django_db
def test_cancel_requires_a_signed_in_user(catalog, payment_settings):
    response = APIClient().post(f"{OWN_URL}/CSA-ABC/cancel", {}, format="json")

    assert response.status_code in {401, 403}


@pytest.mark.django_db
def test_owner_list_shows_only_own_requests_newest_first_with_paging_meta(
    purchase_client, other_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    first = create_request(purchase_user, catalog, plan)
    purchase_client.post(f"{OWN_URL}/{first.request_code}/cancel", {}, format="json")
    second = create_request(purchase_user, catalog, plan)
    other_client.post(CREATE_URL, purchase_payload(catalog[0], catalog[1], plan), format="json")

    response = purchase_client.get(OWN_URL)

    assert response.status_code == 200, response.json()
    body = response.json()
    assert [row["reference_code"] for row in body["data"]] == [
        second.request_code,
        first.request_code,
    ]
    assert body["meta"] == {"page": 1, "page_size": 30, "total": 2}
    assert body["data"][0]["allowed_actions"] == ["confirm_payment", "cancel"]
    assert body["data"][1]["expired_reason"] == "customer_cancelled"
    assert all("payment" not in row for row in body["data"])


@pytest.mark.django_db
def test_owner_list_marks_an_overdue_request_as_expired(
    purchase_client, purchase_user, catalog, payment_settings
):
    plan = make_plan(catalog[1], payment_type="full")
    item = create_request(purchase_user, catalog, plan)
    CSAPurchaseRequest.objects.filter(pk=item.pk).update(
        expires_at=item.created_at - timedelta(seconds=1)
    )

    rows = purchase_client.get(OWN_URL).json()["data"]

    assert rows[0]["status"] == "expired"
    assert rows[0]["expired_reason"] == "request_expiry_elapsed"
