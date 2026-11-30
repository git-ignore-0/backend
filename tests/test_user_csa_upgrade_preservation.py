"""Exact pre-U03 upgrade preserves populated cross-domain historical ledgers."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.hashers import check_password, make_password
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.test_user_csa_unification_migration import OLD, legacy_membership, legacy_purchase
from tests.test_user_csa_unification_preflight import (
    _legacy_contract_history,
    _legacy_quota_reservation,
    _legacy_selection,
    _legacy_store_order,
)


def snapshot(apps, label):
    return list(apps.get_model(label).objects.order_by("pk").values())


@pytest.mark.django_db(transaction=True)
def test_actual_pre_u03_upgrade_preserves_cross_domain_ledgers(empty_user_csa_schema_reverse):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([OLD, ("identity", "0007_active_accounts_and_session_version")])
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
        customer = apps.get_model("memberships", "CSACustomer").objects.create(
            user=owner, name="Legacy contact", note=note, address="Legacy noncanonical address"
        )
        apps.get_model("commerce", "ShippingAddress").objects.create(
            user=owner,
            recipient_name="Canonical recipient",
            phone_number=owner.login_phone_number,
            province_code="66",
            ward_code="22015",
            address="Canonical address must survive",
        )
        member = legacy_membership(apps, customer)
        guest = legacy_purchase(apps, member, customer=customer)
        contract, version = _legacy_contract_history(apps, member, guest, confirmed_by=owner)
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
        now = datetime(2026, 1, 12, tzinfo=UTC)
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
        order = _legacy_store_order(apps, owner)
        reservation = _legacy_quota_reservation(apps, member, order)
        selection = _legacy_selection(apps, member, order)
        usage = apps.get_model("memberships", "MembershipUsageOrder").objects.create(
            membership=member,
            customer=customer,
            store_order=order,
            csa_selection=selection,
            idempotency_key=uuid4(),
            created_by=owner,
            status="reversed",
            reversed_at=now,
            note="Historical quota reversal",
        )
        apps.get_model("memberships", "CSASelection").objects.filter(pk=selection.pk).update(
            current_usage=usage
        )
        quota = reservation.cycle_quota
        line = apps.get_model("memberships", "MembershipUsageLine").objects.create(
            order=usage, product_snapshot=quota.product_snapshot, units="1.25"
        )
        apps.get_model("memberships", "MembershipUsageAllocation").objects.create(
            line=line, cycle_quota=quota, units="1.25"
        )
        apps.get_model("memberships", "MembershipUsageReversal").objects.create(
            order=usage, actor=owner, reason="Historical reversal proof"
        )
        apps.get_model("memberships", "CSAQuotaHold").objects.create(
            selection=selection, cycle_quota=quota, units="0.75"
        )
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
        # Snapshot every populated concrete table, including authorization through
        # tables and identity events. Only the four approved cutover shapes vary.
        labels = [
            model._meta.label
            for model in apps.get_models(include_auto_created=True)
            if model._meta.managed and snapshot(apps, model._meta.label)
        ]
        before = {label: snapshot(apps, label) for label in labels}
        assert guest.user_id is None
        assert before["memberships.CSAContractVersion"][0]["id"] == version.pk
        MigrationExecutor(connection).migrate(latest)
        final = (
            MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        )
        for label in labels:
            if label == "memberships.CSACustomer":
                continue
            expected = before[label]
            if label == "identity.User":
                expected = [
                    {**row, "note": note if row["id"] == owner.pk else ""} for row in expected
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
            assert snapshot(final, label) == expected, label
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
        MigrationExecutor(connection).migrate(latest)
