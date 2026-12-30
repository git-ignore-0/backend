"""Admin user and order data shared by list, summary and Dashboard tests."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from rest_framework.test import APIClient

from commerce.models import StoreOrder
from identity.models import AccountStatus, User
from memberships.models import Membership, MembershipPackage, MembershipPackagePriceOption

USERS = "/api/v1/admin/users"
ORDERS = "/api/v1/admin/store-orders"


@pytest.fixture
def cms(active_user, access_token):
    active_user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


@pytest.fixture
def member_row(as_of):
    package = MembershipPackage.objects.create(name="Mutable catalog")
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=1, monthly_price_vnd=1000
    )

    def create(user, *, status="active", start=-10, end=20, extension=None, **fields):
        reference = str(uuid4())
        return Membership.objects.create(
            user=user,
            package=package,
            price_option=option,
            package_name_snapshot="Legacy snapshot",
            package_name_vi_snapshot="Gói đã mua",
            package_name_en_snapshot="Purchased package",
            duration_months_snapshot=1,
            monthly_price_vnd_snapshot=1000,
            total_price_vnd_snapshot=1000,
            farmbrite_order_reference=reference,
            farmbrite_order_reference_key=reference,
            status=status,
            current_slot=True if status in {"active", "scheduled"} else None,
            start_date=as_of + timedelta(days=start),
            end_date=as_of + timedelta(days=end),
            extension_end_date=as_of + timedelta(days=extension) if extension is not None else None,
            **fields,
        )

    return create


def admin_client(user):
    """Signed in to the CMS as ``user``, who becomes an Admin."""
    user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    client = APIClient()
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email content:manage"))
    return client


def second_admin():
    """For what an Admin may not do on an order of their own."""
    user = user_row(name="Second Admin", status=AccountStatus.ACTIVE)
    user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    return user


def user_row(**fields):
    return User.objects.create_user(email=f"{uuid4().hex}@example.com", **fields)


def order_row(user, **fields):
    key = uuid4()
    return StoreOrder.objects.create(
        buyer_user=user,
        reference_code=f"NFV-{key.hex[:16]}",
        create_idempotency_key=key,
        request_fingerprint=key.hex,
        locale="vi",
        recipient_name_snapshot="Snapshot",
        phone_e164_snapshot="+84912345678",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="Snapshot address",
        subtotal_vnd=1000,
        shipping_fee_vnd=0,
        total_vnd=1000,
        **fields,
        source="admin" if "admin_creation_receipt" in fields else "customer",
        ordered_subtotal_vnd=1000,
        ordered_total_vnd=1000,
    )
