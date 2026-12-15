from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.core.cache import cache
from django.db import connection, connections
from django.utils import timezone

from commerce.models import ShippingAddress, ShippingArea
from memberships.models import (
    CSACoupon,
    MembershipPackage,
    MembershipPackagePriceOption,
    MembershipPaymentPlan,
    MembershipPaymentPlanInstallment,
    MembershipPaymentType,
)
from memberships.purchases import (
    confirm_csa_purchase_payment,
    create_csa_purchase_request,
    update_membership_payment_settings,
)
from memberships.terms import get_current_csa_terms
from tests.csa_helpers import ensure_published_csa_terms

BANK = {"bin": "970436", "name": "Vietcombank"}


@pytest.fixture(autouse=True)
def purchase_test_isolation(monkeypatch, db):
    cache.clear()
    monkeypatch.setattr("memberships.banks.get_transfer_banks", lambda: [BANK])
    ShippingArea.objects.update_or_create(
        ward_code="22015",
        defaults={
            "province_code": "66",
            "shipping_fee_vnd": 30_000,
            "is_active": True,
        },
    )
    yield
    cache.clear()


@pytest.fixture
def catalog():
    package = MembershipPackage.objects.create(name="CSA purchase package")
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


@pytest.fixture
def identity_data():
    return {
        "name": "Nguyễn Văn An",
        "phone": "0912345678",
        "province_code": "66",
        "ward_code": "22015",
        "address": "Số 12, ngõ 5",
    }


@pytest.fixture
def legacy_member_address(active_user):
    active_user.login_phone_number = "0987654321"
    active_user.save(update_fields=["login_phone_number"])
    return ShippingAddress.objects.create(
        user=active_user,
        recipient_name="Previous recipient",
        phone_number="+84901234567",
        province_code="66",
        ward_code="22015",
        address="Delivery address",
    )


def make_plan(option, *, payment_type):
    if payment_type == MembershipPaymentType.FULL:
        total = Decimal("1100000")
        rows = [(1, total, 3)]
    else:
        total = Decimal("1300000")
        rows = [(1, Decimal("500000"), 1), (2, Decimal("800000"), 2)]
    plan = MembershipPaymentPlan.objects.create(
        price_option=option,
        name=f"{payment_type} plan",
        payment_type=payment_type,
        total_amount=total,
        installment_count=len(rows),
        is_active=True,
    )
    for sequence, amount, cycles in rows:
        MembershipPaymentPlanInstallment.objects.create(
            payment_plan=plan,
            sequence=sequence,
            amount=amount,
            cycle_count=cycles,
        )
    return plan


def purchase_payload(package, option, plan):
    terms = get_current_csa_terms("vi")
    return {
        "package_id": str(package.pk),
        "price_option_id": str(option.pk),
        "payment_plan_id": str(plan.pk),
        "terms_accepted": True,
        "terms_locale": "vi",
        "terms_version": terms["version"],
        "terms_hash": terms["hash"],
    }


def make_coupon(*, code="TETTRUNGTHU2026", discount_type="fixed", value="600000", **kwargs):
    now = timezone.now()
    return CSACoupon.objects.create(
        code=code,
        discount_type=discount_type,
        discount_value=Decimal(value),
        starts_at=kwargs.pop("starts_at", now - timedelta(days=1)),
        expires_at=kwargs.pop("expires_at", now + timedelta(days=1)),
        **kwargs,
    )


def open_purchase(user, package, option, *, plan=None, coupon_code=None):
    """Create the pending request a customer gets when proceeding to payment."""
    ensure_published_csa_terms()
    return create_csa_purchase_request(
        package_id=package.pk,
        price_option_id=option.pk,
        payment_plan_id=plan.pk if plan is not None else None,
        coupon_code=coupon_code,
        user=user,
    )


def confirmed_purchase(user, package, option, *, plan=None, coupon_code=None):
    """Create a request and report the customer's transfer."""
    item = open_purchase(user, package, option, plan=plan, coupon_code=coupon_code)
    return confirm_csa_purchase_payment(request_id=item.pk, user=user)


def race_purchases(*operations):
    barrier = Barrier(len(operations), timeout=10)

    def run(operation):
        try:
            if connection.vendor == "mysql":
                with connection.cursor() as cursor:
                    cursor.execute("SET SESSION innodb_lock_wait_timeout = 10")
            barrier.wait()
            return operation()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        futures = [pool.submit(run, operation) for operation in operations]
        errors = [error for future in futures if (error := future.exception(timeout=30))]
        if errors:
            raise BaseExceptionGroup("Purchase workers failed", errors)
        return [future.result() for future in futures]
