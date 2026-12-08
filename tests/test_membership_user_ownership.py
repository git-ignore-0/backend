"""Direct ownership and canonical identity regressions (source-only checkpoint)."""

import uuid

import pytest
from django.db.models.deletion import ProtectedError

from commerce.models import ShippingAddress
from identity.models import AccountStatus
from memberships.models import Membership
from memberships.services import (
    MembershipShippingAddressUnavailable,
    MembershipUserRequired,
    MembershipUserUnavailable,
    assign_membership,
)
from tests.test_memberships import create_package
from tests.test_memberships import manual_payment_settings as manual_payment_settings
from tests.test_store_orders import store_product as store_product


@pytest.mark.django_db
def test_assignment_requires_canonical_address(active_user, default_supported_shipping_area):
    package, _, option = create_package()
    with pytest.raises(MembershipShippingAddressUnavailable):
        assign_membership(
            user_id=active_user.pk,
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference="MISSING-ADDRESS",
            actor=active_user,
        )
    assert not Membership.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("status", [AccountStatus.SUSPENDED, AccountStatus.ANONYMIZED])
def test_assignment_does_not_reactivate_owner(active_user, status):
    active_user.status = status
    active_user.is_active = False
    active_user.save(update_fields=["status", "is_active"])
    package, _, option = create_package()
    with pytest.raises(MembershipUserUnavailable):
        assign_membership(
            user_id=active_user.pk,
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference=f"INELIGIBLE-{uuid.uuid4()}",
            actor=active_user,
        )
    active_user.refresh_from_db()
    assert active_user.status == status
    assert not Membership.objects.exists()


@pytest.mark.django_db
def test_assignment_preserves_canonical_identity_and_protects_owner(
    active_user, default_supported_shipping_area
):
    active_user.login_phone_number = "+84901234567"
    active_user.save(update_fields=["login_phone_number"])
    address = ShippingAddress.objects.create(
        user=active_user,
        province_code="66",
        ward_code="22015",
        address="Canonical address",
        recipient_name="Legacy recipient",
        phone_number="+84909999999",
    )
    before = (active_user.name, active_user.password, active_user.status, address.updated_at)
    package, _, option = create_package()
    membership = assign_membership(
        user_id=active_user.pk,
        package_id=package.pk,
        price_option_id=option.pk,
        farmbrite_order_reference="DIRECT-USER",
        actor=active_user,
    )
    assert membership.user_id == active_user.pk
    active_user.refresh_from_db()
    address.refresh_from_db()
    assert (
        active_user.name,
        active_user.password,
        active_user.status,
        address.updated_at,
    ) == before
    with pytest.raises(ProtectedError):
        active_user.delete()


@pytest.mark.django_db
def test_quote_cannot_create_request_when_deadline_passes_during_resource_wait(
    active_user, monkeypatch, manual_payment_settings
):
    from datetime import timedelta

    from django.utils import timezone

    import memberships.purchases as purchases
    from memberships.models import CSAPurchaseRequest
    from tests.csa_helpers import prepare_csa_user

    prepare_csa_user(active_user)
    manual_payment_settings.direct_transfer_enabled = True
    manual_payment_settings.save(update_fields=["direct_transfer_enabled"])
    package, _, option = create_package()
    current = timezone.now()
    clock = [current]
    monkeypatch.setattr(purchases.timezone, "now", lambda: clock[0])
    token, _ = purchases.create_csa_payment_quote(
        user=active_user, package_id=package.pk, price_option_id=option.pk
    )
    original = purchases._purchase_identity_from_locked_user

    def identity_after_wait(*args, **kwargs):
        identity = original(*args, **kwargs)
        clock[0] = current + purchases.PAYMENT_QUOTE_TTL + timedelta(seconds=1)
        return identity

    monkeypatch.setattr(purchases, "_purchase_identity_from_locked_user", identity_after_wait)
    with pytest.raises(purchases.PaymentQuoteExpired):
        purchases.confirm_csa_payment_quote(user=active_user, quote_token=token)
    assert not CSAPurchaseRequest.objects.exists()


@pytest.mark.django_db
def test_assignment_without_owner_fails_closed(active_user):
    package, _, option = create_package()
    with pytest.raises(MembershipUserRequired):
        assign_membership(
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference="NO-OWNER",
            actor=active_user,
        )
    assert not Membership.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_store_entitlement_does_not_upgrade_owner_lock_behind_membership(active_user):
    """Store entitlement must coexist with operations that lock the owner first."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, connection, transaction

    from commerce.store_orders import _active_membership_for_user
    from identity.locks import lock_user_for_shared_read
    from tests.csa_helpers import prepare_csa_user

    if not connection.features.has_select_for_update:
        pytest.skip("Requires native shared User and row-level Membership locks")
    user = prepare_csa_user(active_user)
    package, _, option = create_package()
    member = assign_membership(
        user_id=user.pk,
        package_id=package.pk,
        price_option_id=option.pk,
        farmbrite_order_reference="MIXED-LOCKS",
        actor=user,
    )
    membership_held, owner_shared = Event(), Event()

    def store_reader():
        close_old_connections()
        try:
            with transaction.atomic():
                Membership.objects.select_for_update().get(pk=member.pk)
                membership_held.set()
                assert owner_shared.wait(5)
                result = _active_membership_for_user(user, lock=True)
                assert result.pk == member.pk
            return "store"
        finally:
            connection.close()

    def lock_owner_then_membership():
        close_old_connections()
        try:
            assert membership_held.wait(5)
            with transaction.atomic():
                lock_user_for_shared_read(user.pk)
                owner_shared.set()
                Membership.objects.select_for_update().get(pk=member.pk)
            return "owner_first"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(store_reader), workers.submit(lock_owner_then_membership)]
        assert sorted(future.result(timeout=10) for future in futures) == ["owner_first", "store"]


@pytest.mark.django_db
def test_payment_settings_actor_lock_precedes_singleton_lock(
    active_user, manual_payment_settings, monkeypatch
):
    from django.db.models import QuerySet

    import memberships.purchases as purchases
    from memberships.models import MembershipPaymentSettings

    acquired = []
    original_shared = purchases.lock_user_for_shared_read
    original_update = QuerySet.select_for_update

    def shared_owner(pk):
        acquired.append(("actor", pk))
        return original_shared(pk)

    def singleton(queryset, *args, **kwargs):
        if queryset.model is MembershipPaymentSettings:
            acquired.append(("settings", "default"))
        return original_update(queryset, *args, **kwargs)

    monkeypatch.setattr(purchases, "lock_user_for_shared_read", shared_owner)
    monkeypatch.setattr(QuerySet, "select_for_update", singleton)
    purchases.update_membership_payment_settings(
        bank_bin=manual_payment_settings.bank_bin,
        bank_name=manual_payment_settings.bank_name,
        account_number=manual_payment_settings.account_number,
        account_name=manual_payment_settings.account_name,
        direct_transfer_enabled=False,
        actor=active_user,
    )
    assert acquired[:2] == [("actor", active_user.pk), ("settings", "default")]


@pytest.mark.django_db
def test_retail_transition_locks_audit_actor_before_legacy_quota_group(
    active_user, store_product, monkeypatch
):
    import commerce.services as catalog_services
    from commerce.models import Product, ProductStatus

    _, group, _ = create_package()
    Product.objects.filter(pk=store_product.pk).update(
        status=ProductStatus.DISCONTINUED,
        **catalog_services.legacy_product_flags(ProductStatus.DISCONTINUED),
        csa_quota_group_id=group.pk,
        csa_quota_cost=1,
    )
    acquired = []
    original_shared = catalog_services.lock_user_for_shared_read
    original_group = catalog_services._get_quota_group

    def shared_actor(pk):
        acquired.append(("actor", pk))
        return original_shared(pk)

    def quota_group(pk):
        acquired.append(("group", pk))
        return original_group(pk)

    monkeypatch.setattr(catalog_services, "lock_user_for_shared_read", shared_actor)
    monkeypatch.setattr(catalog_services, "_get_quota_group", quota_group)
    monkeypatch.setattr(catalog_services, "schedule_store_revalidation", lambda **kwargs: None)
    catalog_services.transition_product(
        actor=active_user,
        product_id=store_product.pk,
        expected_status=ProductStatus.DISCONTINUED,
        target_status=ProductStatus.ACTIVE,
    )
    assert acquired[:2] == [("actor", active_user.pk), ("group", group.pk)]
