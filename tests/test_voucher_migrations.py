from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone


@pytest.fixture(autouse=True)
def voucher_schema(transactional_db):
    # Legacy migration tests restore only their own historical target. Establish
    # the schema explicitly before any current-model fixtures in this module.
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.fixture(autouse=True)
def supported_area(voucher_schema):
    from commerce.models import ShippingArea

    return ShippingArea.objects.create(
        province_code="66", ward_code="22015", shipping_fee_vnd=30_000, is_active=True
    )


@pytest.mark.django_db(transaction=True)
def test_voucher_migration_preserves_coupon_ids_counts_without_inventing_usage(
    empty_user_csa_schema_reverse,
):
    # Historical state is used so this also detects accidental table/model renames.
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    old = [
        ("memberships", "0032_fractional_csa_points"),
        ("commerce", "0006_fractional_csa_points"),
    ]
    try:
        executor.migrate(old)
        apps = executor.loader.project_state(old).apps
        Coupon = apps.get_model("memberships", "CSACoupon")
        now = timezone.now()
        coupon = Coupon.objects.create(
            code="LEGACY",
            discount_type="percent",
            discount_value=Decimal("12.50"),
            usage_limit=7,
            used_count=3,
            starts_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=1),
            package_ids=[],
            price_option_ids=[],
            payment_types=[],
            installment_counts=[],
        )
        old_id = coupon.pk
        executor = MigrationExecutor(connection)
        executor.migrate(latest)
        apps = executor.loader.project_state(latest).apps
        migrated = apps.get_model("memberships", "CSACoupon").objects.get(pk=old_id)
        assert migrated.application_scope == "csa"
        assert migrated.code == "LEGACY"
        assert migrated.discount_value == Decimal("12.50")
        assert migrated.used_count == 3
        assert migrated.usage_limit == 7
        assert not apps.get_model("memberships", "CouponUsage").objects.exists()
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db(transaction=True)
def test_usage_backfill_uses_exact_request_fk_without_inferring_guest_uuid(
    active_user,
    empty_user_csa_schema_reverse,
):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    old = [
        ("memberships", "0032_fractional_csa_points"),
        ("commerce", "0006_fractional_csa_points"),
    ]
    try:
        executor.migrate(old)
        old_apps = executor.loader.project_state(old).apps
        # Create the guest's settled historical request after the empty U03
        # downgrade. A live guest request would correctly block the final cutover.
        package = old_apps.get_model("memberships", "MembershipPackage").objects.create(
            name="Legacy CSA",
            quota_policy="rollover",
        )
        option = old_apps.get_model("memberships", "MembershipPackagePriceOption").objects.create(
            package=package,
            duration_months=1,
            monthly_price_vnd=100_000,
            active_duration_key=1,
        )
        now = timezone.now()
        coupon = old_apps.get_model("memberships", "CSACoupon").objects.create(
            code="GUEST-HISTORY",
            discount_type="fixed",
            discount_value=30_000,
            usage_limit=3,
            used_count=1,
            starts_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=1),
            package_ids=[],
            price_option_ids=[],
            payment_types=[],
            installment_counts=[],
        )
        snapshot = {
            "coupon_code": coupon.code,
            "discount_type": "fixed",
            "discount_value": "30000",
            "discount_amount": "30000",
            "payment_plan_total_before_discount": "100000",
            "initial_payment_before_discount": "100000",
            "initial_payment_after_discount": "70000",
            "customer_payable_total": "70000",
        }
        Request = old_apps.get_model("memberships", "CSAPurchaseRequest")
        active_user.login_phone_number = "+84901234567"
        active_user.save(update_fields=["login_phone_number"])
        item = Request.objects.create(
            user_id=None,
            request_code="CSA-GUEST-HISTORY",
            phone_e164="+84901234567",
            name_snapshot="Legacy guest",
            province_code_snapshot="66",
            ward_code_snapshot="22015",
            address_snapshot="12 Nguyen Hue",
            package=package,
            price_option=option,
            package_name_snapshot=package.name,
            price_option_name_snapshot="1 month",
            duration_months_snapshot=1,
            amount_snapshot=100_000,
            coupon=coupon,
            coupon_snapshot=snapshot,
            customer_payable_total_snapshot=70_000,
            currency_snapshot="VND",
            bank_bin_snapshot="970436",
            bank_name_snapshot="Old bank",
            account_number_snapshot="123456789",
            account_name_snapshot="NFV",
            transfer_content="CSA-GUEST-HISTORY",
            payment_config_version=1,
            status="expired",
            open_slot=None,
            expires_at=now - timedelta(hours=1),
            expired_at=now,
            expired_reason="request_expiry_elapsed",
        )
        item_id, coupon_id = item.pk, coupon.pk
        executor = MigrationExecutor(connection)
        executor.migrate(latest)
        apps = executor.loader.project_state(latest).apps
        restored = apps.get_model("memberships", "CSAPurchaseRequest").objects.get(pk=item_id)
        usage = apps.get_model("memberships", "CouponUsage").objects.get(
            purchase_request_id=item_id
        )
        assert restored.coupon_id == coupon_id
        assert restored.user_id is None
        assert restored.coupon_snapshot == snapshot
        assert usage.coupon_id == coupon_id
        assert usage.user_id is None
        assert usage.active_slot is True
        assert apps.get_model("memberships", "CSACoupon").objects.get(pk=coupon_id).used_count == 1
    finally:
        MigrationExecutor(connection).migrate(latest)
