"""Customer endpoints are retired; assignment uses the canonical User directly."""

import uuid
from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from identity.models import AccountStatus
from memberships.models import Membership, MembershipStatus
from memberships.services import MembershipOverlap, assign_membership, revoke_membership
from tests.csa_helpers import prepare_csa_user
from tests.test_memberships import (
    admin_api as admin_api,
)
from tests.test_memberships import (
    bearer_client,
    create_package,
)
from tests.test_memberships import (
    manual_payment_settings as manual_payment_settings,
)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path",
    [
        "",
        "/lookup",
        "/from-user",
        "/00000000-0000-0000-0000-000000000001",
        "/00000000-0000-0000-0000-000000000001/link-user",
    ],
)
@pytest.mark.parametrize("method", ["get", "post", "patch"])
def test_customer_routes_are_removed(admin_api, path, method):
    response = getattr(admin_api, method)(f"/api/v1/admin/csa-customers{path}", {}, format="json")
    assert response.status_code == 404


@pytest.mark.django_db
def test_assignment_rejects_obsolete_customer_id(admin_api, active_user):
    package, _, option = create_package()
    response = admin_api.post(
        "/api/v1/admin/memberships",
        {
            "customer_id": str(active_user.pk),
            "package_id": str(package.pk),
            "price_option_id": str(option.pk),
            "farmbrite_order_reference": "OBSOLETE",
        },
        format="json",
    )
    assert response.status_code == 400
    assert "customer_id" in response.json()
    assert not Membership.objects.exists()


@pytest.mark.django_db
def test_direct_owner_schedule_uses_all_history_and_self_returns_active(
    admin_api, active_user, access_token, manual_payment_settings
):
    user = prepare_csa_user(active_user)
    package, _, option = create_package(duration=1)
    first = assign_membership(
        user_id=user.pk,
        package_id=package.pk,
        price_option_id=option.pk,
        farmbrite_order_reference="DIRECT-1",
        actor=user,
    )
    for index in range(31):
        assign_membership(
            user_id=user.pk,
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference=f"DIRECT-{index + 2}",
            actor=user,
        )
    history = admin_api.get("/api/v1/admin/memberships", {"user_id": str(user.pk), "page": 2})
    assert history.status_code == 200
    assert history.json()["meta"]["page_size"] == 30
    assert len(history.json()["data"]) == 2
    boundary = user.memberships.order_by("-end_date").first().end_date
    assert history.json()["meta"]["next_available_start_date"] == boundary.isoformat()
    assert bearer_client(access_token).get("/api/v1/memberships/current").json()["data"][
        "id"
    ] == str(first.pk)
    with pytest.raises(MembershipOverlap):
        assign_membership(
            user_id=user.pk,
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference="OVERLAP",
            actor=user,
            start_date=first.start_date,
        )


@pytest.mark.django_db
def test_owner_and_history_survive_revocation(active_user):
    user = prepare_csa_user(active_user)
    package, _, option = create_package(duration=1)
    member = assign_membership(
        user_id=user.pk,
        package_id=package.pk,
        price_option_id=option.pk,
        farmbrite_order_reference="REVOKED",
        actor=user,
    )
    revoke_membership(membership_id=member.pk, reason="Historical", actor=user)
    user.refresh_from_db()
    assert user.status == AccountStatus.ACTIVE
    assert user.memberships.get().status == MembershipStatus.REVOKED


@pytest.mark.django_db(transaction=True)
def test_customer_migration_backfills_only_membership_users_without_losing_history(
    empty_user_csa_schema_reverse,
):
    migrate_from = ("memberships", "0009_revoke_membership_fields")
    migrate_to = ("memberships", "0011_csa_customer_finalize")
    members_target = ("members", "0002_member_profile_administrative_codes")
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([migrate_from, members_target])
        # Identity stays at its applied schema while only the related apps move back.
        old = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        OldUser = old.get_model("identity", "User")
        OldProfile = old.get_model("members", "MemberProfile")
        OldProduct = old.get_model("memberships", "Product")
        OldPackage = old.get_model("memberships", "MembershipPackage")
        OldOption = old.get_model("memberships", "MembershipPackagePriceOption")
        OldMembership = old.get_model("memberships", "Membership")
        OldSnapshot = old.get_model("memberships", "MembershipProductSnapshot")
        OldCycle = old.get_model("memberships", "MembershipCycle")
        OldQuota = old.get_model("memberships", "MembershipCycleQuota")
        OldUsage = old.get_model("memberships", "MembershipUsageOrder")

        buyer = OldUser.objects.create(
            email="migration-buyer@example.com",
            name="Migration Buyer",
            password="!",
            status=AccountStatus.ACTIVE,
            is_active=True,
        )
        no_phone = OldUser.objects.create(
            email="migration-no-phone@example.com",
            name="No Phone",
            password="!",
            status=AccountStatus.ACTIVE,
            is_active=True,
        )
        non_buyer = OldUser.objects.create(
            email="migration-non-buyer@example.com",
            name="Non Buyer",
            password="!",
            status=AccountStatus.ACTIVE,
            is_active=True,
        )
        OldProfile.objects.create(
            user=buyer,
            phone_number="0901234567",
            province_code="66",
            ward_code="22015",
            address="Địa chỉ lịch sử",
        )
        product = OldProduct.objects.create(
            name="Basket",
            unit_size="0.500",
            unit_label_vi="kg",
            unit_label_en="kg",
        )
        package = OldPackage.objects.create(name="CSA", quota_policy="rollover")
        option = OldOption.objects.create(
            package=package,
            duration_months=1,
            monthly_price_vnd=100000,
            active_duration_key=1,
        )

        def old_membership(user, reference, current_slot):
            return OldMembership.objects.create(
                user=user,
                package=package,
                price_option=option,
                package_name_snapshot="CSA",
                monthly_price_vnd_snapshot=100000,
                total_price_vnd_snapshot=100000,
                duration_months_snapshot=1,
                quota_policy_snapshot="rollover",
                farmbrite_order_reference=reference,
                farmbrite_order_reference_key=reference.lower(),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 2, 1),
                status="active" if current_slot else "ended",
                current_slot=current_slot,
                activated_by=buyer,
            )

        first = old_membership(buyer, "MIG-1", True)
        second = old_membership(buyer, "MIG-2", None)
        # Keep this historical Customer migration fixture valid for the later
        # User cutover: half-open memberships may be adjacent, never overlap.
        OldMembership.objects.filter(pk=second.pk).update(
            start_date=date(2026, 2, 1), end_date=date(2026, 3, 1)
        )
        old_membership(no_phone, "MIG-3", True)
        snapshot = OldSnapshot.objects.create(
            membership=first,
            product=product,
            product_name="Basket",
            unit_size="0.500",
            unit_label_vi="kg",
            unit_label_en="kg",
            quota_units_per_cycle=2,
        )
        cycle = OldCycle.objects.create(
            membership=first,
            sequence=1,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 1),
        )
        OldQuota.objects.create(
            cycle=cycle,
            product_snapshot=snapshot,
            granted_units=2,
            remaining_units=1,
        )
        OldUsage.objects.create(
            membership=first,
            user=buyer,
            idempotency_key=uuid.uuid4(),
            created_by=buyer,
        )

        executor = MigrationExecutor(connection)
        executor.migrate([migrate_to])
        new = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        Customer = new.get_model("memberships", "CSACustomer")
        NewMembership = new.get_model("memberships", "Membership")
        NewUsage = new.get_model("memberships", "MembershipUsageOrder")
        assert Customer.objects.count() == 2
        buyer_customer = Customer.objects.get(user_id=buyer.pk)
        assert buyer_customer.phone_e164 == "+84901234567"
        assert buyer_customer.province_code == "66"
        assert buyer_customer.ward_code == "22015"
        assert buyer_customer.address == "Địa chỉ lịch sử"
        assert Customer.objects.get(user_id=no_phone.pk).phone_e164 is None
        assert not Customer.objects.filter(user_id=non_buyer.pk).exists()
        assert set(
            NewMembership.objects.filter(pk__in=[first.pk, second.pk]).values_list(
                "customer_id", flat=True
            )
        ) == {buyer_customer.pk}
        assert NewUsage.objects.get(membership_id=first.pk).customer_id == buyer_customer.pk
        assert new.get_model("memberships", "MembershipCycleQuota").objects.count() == 1
    finally:
        MigrationExecutor(connection).migrate(latest)
