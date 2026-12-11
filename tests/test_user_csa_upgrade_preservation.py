"""Exact pre-U03 upgrade preserves populated cross-domain historical ledgers."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.hashers import check_password, make_password
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from tests.historical_csa_helpers import (
    legacy_cancel_order,
    legacy_membership,
    legacy_selection,
    legacy_store_history,
)
from tests.store_order_migrations import (
    PAYMENT_AFTER_DELIVERY,
    before_order_lifecycle,
    migrate_to_latest,
)
from tests.test_store_orders import store_product as store_product
from tests.test_user_csa_unification_migration import OLD, legacy_purchase
from tests.test_user_csa_unification_preflight import _legacy_contract_history


def snapshot(apps, label):
    return list(apps.get_model(label).objects.order_by("pk").values())


@pytest.mark.django_db(transaction=True)
def test_actual_pre_u03_upgrade_preserves_cross_domain_ledgers(
    empty_user_csa_schema_reverse, store_product, monkeypatch
):
    clock = timezone.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(timezone, "now", lambda: clock)
    executor = MigrationExecutor(connection)
    try:
        executor.migrate(
            [OLD, ("identity", "0007_active_accounts_and_session_version"), PAYMENT_AFTER_DELIVERY]
        )
        apps = (
            MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        )
        User = apps.get_model("identity", "User")
        assert "note" not in {field.name for field in User._meta.fields}
        owner = User.objects.create(
            name="Canonical owner",
            email="historical-owner@example.com",
            login_phone_number="+84902345678",
            password=make_password("HistoricalOwnerPassword12"),
            status="active",
            is_active=True,
            is_staff=True,
            session_auth_version=7,
            date_joined=datetime(2025, 12, 1, tzinfo=UTC),
        )
        suspended = User.objects.create(
            name="Suspended referrer",
            email="historical-suspended@example.com",
            login_phone_number="+84902345679",
            password=make_password("HistoricalSuspendedPassword12"),
            status="suspended",
            is_active=False,
            is_superuser=True,
            session_auth_version=11,
            date_joined=datetime(2025, 12, 1, tzinfo=UTC),
        )
        for user, verified in ((owner, True), (suspended, False)):
            apps.get_model("account", "EmailAddress").objects.create(
                user=user, email=user.email, primary=True, verified=verified
            )
        apps.get_model("identity", "IdentityEvent").objects.create(
            user=suspended,
            type="user.suspended",
            payload={"user_id": str(suspended.pk), "source": "historical"},
            status="processed",
            attempts=1,
            processed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        content_type, _ = apps.get_model("contenttypes", "ContentType").objects.get_or_create(
            app_label="identity", model="user"
        )
        permission = apps.get_model("auth", "Permission").objects.create(
            content_type=content_type,
            codename="historical_preservation_permission",
            name="Historical preservation permission",
        )
        group = apps.get_model("auth", "Group").objects.create(name="Historical operators")
        group.permissions.add(permission)
        owner.groups.add(group)
        suspended.user_permissions.add(permission)
        note = "  Ghi chú gốc\nGiữ nguyên dấu và khoảng trắng  "
        apps.get_model("commerce", "ShippingAddress").objects.create(
            user=owner,
            recipient_name="Canonical recipient",
            phone_number=owner.login_phone_number,
            province_code="66",
            ward_code="22015",
            address="Canonical address must survive",
        )
        member, quota = legacy_membership(
            apps, user=owner, product=store_product, monthly_price_vnd=100_000
        )
        apps.get_model("memberships", "CSACustomer").objects.filter(pk=member.customer_id).update(
            note=note
        )
        customer = member.customer
        # Eight granted units cover two committed usages plus an independent hold.
        type(quota).objects.filter(pk=quota.pk).update(granted_units=8, remaining_units=8)
        quota.product_snapshot.quota_units_per_cycle = 8
        quota.product_snapshot.save(update_fields=["quota_units_per_cycle"])
        guest = legacy_purchase(apps, member, customer=customer)
        contract, version = _legacy_contract_history(apps, member, guest, confirmed_by=owner)
        assert member.total_price_vnd_snapshot == guest.amount_snapshot == contract.amount_snapshot
        apps.get_model("memberships", "CSAContract").objects.filter(pk=contract.pk).update(
            pdf_vi_storage_key="contracts/current-vi.pdf",
            pdf_en_storage_key="contracts/current-en.pdf",
            pdf_vi_sha256="c" * 64,
            pdf_en_sha256="d" * 64,
            original_pdf_vi_storage_key="contracts/original-vi.pdf",
            original_pdf_en_storage_key="contracts/original-en.pdf",
            original_pdf_vi_sha256="e" * 64,
            original_pdf_en_sha256="f" * 64,
            pdf_generated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        now = timezone.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        refunded = legacy_purchase(
            apps, member, user=owner, customer=customer, status="rejected", phone="+84902345678"
        )
        apps.get_model("memberships", "CSAPurchaseRequest").objects.filter(pk=refunded.pk).update(
            rejected_at=now,
            rejected_by=owner,
            rejection_reason="Historical rejection",
            payment_confirmed_at=now - timedelta(days=1),
            refund_status="completed",
            refund_marked_at=now,
            refund_marked_by=owner,
            refund_note="Historical refund proof",
        )
        order, _ = legacy_store_history(apps, user=owner, product=store_product, quota=quota)
        apps.get_model("commerce", "Product").objects.filter(pk=store_product.pk).update(
            csa_quota_cost=1
        )
        applied = legacy_selection(apps, membership=member, quota=quota, product=store_product)
        legacy_store_history(
            apps,
            user=owner,
            product=store_product,
            quota=quota,
            native_selection=applied,
        )
        reversed_selection = legacy_selection(
            apps,
            membership=member,
            quota=quota,
            product=store_product,
            sequence=2,
        )
        reversed_order, _ = legacy_store_history(
            apps,
            user=owner,
            product=store_product,
            quota=quota,
            native_selection=reversed_selection,
        )
        reversed_usage = legacy_cancel_order(
            apps,
            order=reversed_order,
            actor=owner,
            reason="Historical quota reversal",
        )
        held = legacy_selection(
            apps,
            membership=member,
            quota=quota,
            product=store_product,
            sequence=3,
        )
        applied.refresh_from_db()
        reversed_selection.refresh_from_db()
        quota.refresh_from_db()
        assert applied.current_usage.status == "applied"
        assert applied.current_usage.membership_id == member.pk
        assert reversed_selection.state == "cancelled"
        assert reversed_selection.current_usage_id is None
        assert reversed_usage.reversal.reason == "Historical quota reversal"
        assert held.state == "selecting" and held.quota_holds.get().units == 2
        assert held.stock_holds.get().quantity == held.lines.get().quantity == 2
        assert quota.remaining_units == 4
        from farms.migrations._lifecycle_preflight import validate_lifecycle_preflight

        coupon = apps.get_model("memberships", "CSACoupon").objects.create(
            code="HISTORY",
            application_scope="both",
            discount_type="fixed",
            discount_value=1000,
            starts_at=now - timedelta(days=30),
            expires_at=now + timedelta(days=30),
            usage_limit=3,
            used_count=1,
        )
        Usage = apps.get_model("memberships", "CouponUsage")
        Usage.objects.create(coupon=coupon, user=owner, store_order=order)
        Usage.objects.create(
            coupon=coupon,
            user=owner,
            purchase_request=refunded,
            active_slot=None,
            released_at=now,
            release_reason="rejected",
        )
        referral = apps.get_model("referrals", "Referral").objects.create(
            referrer=suspended, referee=owner, store_rewards_eligible=True
        )
        apps.get_model("referrals", "ReferralAccount").objects.create(
            user=suspended, code="HISTORY01"
        )
        for direction, amount in (("credit", 100), ("debit", 25)):
            apps.get_model("referrals", "PointTransaction").objects.create(
                user=suspended,
                direction=direction,
                amount=amount,
                template="manual_adjustment",
                message="Historical points",
                related_referral=referral,
                actor=owner,
                manual_idempotency_key=uuid4(),
            )
        validate_lifecycle_preflight(apps, connection, now=now)
        connection.check_constraints()
        # Include empty tables and authorization through tables. Each table is
        # read once per side; only the explicitly approved cutover shapes vary.
        models = [
            model for model in apps.get_models(include_auto_created=True) if model._meta.managed
        ]
        before = {model._meta.label: snapshot(apps, model._meta.label) for model in models}
        business_apps = {
            "identity",
            "members",
            "memberships",
            "commerce",
            "farms",
            "referrals",
            "content",
        }
        empty_business = {
            model._meta.label
            for model in models
            if model._meta.app_label in business_apps and not before[model._meta.label]
        }
        assert "identity.AuditLog" in empty_business
        assert any(before.values()) and empty_business
        assert guest.user_id is None
        assert before["memberships.CSAContractVersion"][0]["id"] == version.pk
        # commerce 0025 needs an empty order table, so the upgrade stops just before it.
        upgrade = MigrationExecutor(connection)
        upgrade.migrate(before_order_lifecycle(upgrade))
        final = (
            MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        )
        final_labels = {
            model._meta.label
            for model in final.get_models(include_auto_created=True)
            if model._meta.managed
        }
        assert final_labels == set(before) - {"memberships.CSACustomer"}
        after = {label: snapshot(final, label) for label in sorted(final_labels)}
        assert all(after[label] == [] for label in empty_business)
        for label in before:
            if label == "memberships.CSACustomer":
                continue
            expected = before[label]
            if label == "identity.User":
                expected = [
                    {
                        **row,
                        "note": note if row["id"] == owner.pk else "",
                        "sales_rep": "",
                        "customer_support": "",
                    }
                    for row in expected
                ]
            elif label == "memberships.Membership":
                expected = [
                    {
                        **{key: value for key, value in row.items() if key != "customer_id"},
                        "user_id": owner.pk,
                    }
                    for row in expected
                ]
            elif label in {"memberships.MembershipUsageOrder", "memberships.CSAPurchaseRequest"}:
                expected = [
                    {
                        key: value
                        for key, value in row.items()
                        if key not in {"customer_id", "guest_token_hash"}
                    }
                    for row in expected
                ]
            assert after[label] == expected, label
        connection.check_constraints()
        with pytest.raises(LookupError):
            final.get_model("memberships", "CSACustomer")
        FinalUser = final.get_model("identity", "User")
        assert check_password(
            "HistoricalOwnerPassword12", FinalUser.objects.get(pk=owner.pk).password
        )
        assert check_password(
            "HistoricalSuspendedPassword12", FinalUser.objects.get(pk=suspended.pk).password
        )
        assert "memberships_csacustomer" not in connection.introspection.table_names()
        assert not final.get_model("memberships", "Membership")._meta.get_field("user").null
    finally:
        migrate_to_latest(connection)
