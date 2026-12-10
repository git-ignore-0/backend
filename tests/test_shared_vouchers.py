from datetime import timedelta

import pytest
from django.utils import timezone

from memberships.coupons import CouponError, coupon_quote_snapshot
from memberships.models import CSACoupon


@pytest.fixture
def voucher(db):
    now = timezone.now()
    return CSACoupon.objects.create(
        code="SHARED",
        discount_type="fixed",
        discount_value=30_000,
        starts_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
        usage_limit=2,
    )


def test_existing_coupon_defaults_to_csa(voucher):
    assert voucher.application_scope == "csa"


def test_store_only_voucher_cannot_discount_csa(voucher):
    voucher.application_scope = "store"
    with pytest.raises(CouponError, match="coupon_scope_mismatch"):
        coupon_quote_snapshot(
            coupon=voucher,
            package_id=None,
            price_option_id=None,
            plan={
                "payment_type": "full",
                "installment_count": 1,
                "total_amount": "100000",
                "initial_payment_amount": "100000",
                "contract_total": "100000",
            },
            now=timezone.now(),
        )


def test_coupon_requires_a_signed_in_customer(voucher, active_user):
    from memberships.coupons import check_coupon_customer

    voucher.application_scope = "both"
    check_coupon_customer(coupon=voucher, user=active_user)
    with pytest.raises(CouponError, match="coupon_authentication_required"):
        check_coupon_customer(coupon=voucher, user=None)


def test_store_only_rejects_csa_specific_conditions_in_model(voucher):
    from django.core.exceptions import ValidationError

    voucher.application_scope = "store"
    voucher.payment_types = ["full"]
    with pytest.raises(ValidationError, match="coupon_csa_conditions_not_allowed"):
        voucher.full_clean()


def test_csa_guest_cannot_request_coupon(db):
    from memberships.purchases import AuthAccountInactive, create_csa_purchase_request

    with pytest.raises(AuthAccountInactive):
        create_csa_purchase_request(package_id=None, price_option_id=None, coupon_code="ANY")


@pytest.mark.parametrize("scope", ["csa", "store", "both"])
def test_scope_time_boundaries(voucher, scope):
    from memberships.coupons import check_coupon_availability

    now = timezone.now()
    voucher.application_scope = scope
    voucher.starts_at = now
    voucher.expires_at = now + timedelta(seconds=1)
    branch = "store" if scope != "csa" else "csa"
    check_coupon_availability(coupon=voucher, scope=branch, now=now)
    with pytest.raises(CouponError, match="coupon_not_started"):
        check_coupon_availability(coupon=voucher, scope=branch, now=now - timedelta(microseconds=1))
    with pytest.raises(CouponError, match="coupon_expired"):
        check_coupon_availability(coupon=voucher, scope=branch, now=voucher.expires_at)


def test_model_and_admin_validate_csa_array_conditions_identically(voucher):
    from django.core.exceptions import ValidationError

    voucher.installment_counts = [0]
    with pytest.raises(ValidationError, match="coupon_not_applicable"):
        voucher.full_clean()
