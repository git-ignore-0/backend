"""Authenticated CSA buyer fixtures shared by purchase regression tests."""

import secrets

import pytest
from oauth2_provider.models import AccessToken
from rest_framework.test import APIClient

from commerce.models import ShippingAddress
from config.phones import normalize_vietnam_phone
from identity.models import AccountStatus, User


def make_csa_user(
    *,
    phone="0912345678",
    name="Nguyễn Văn An",
    province_code="66",
    ward_code="22015",
    address="Số 12, ngõ 5",
):
    """Create a distinct owner; callers must pass existing Users explicitly."""
    phone = normalize_vietnam_phone(phone)
    user = User.objects.create_user(
        login_phone_number=phone,
        name=name,
        status=AccountStatus.ACTIVE,
    )
    ShippingAddress.objects.create(
        user=user,
        province_code=province_code,
        ward_code=ward_code,
        address=address,
    )
    return user


@pytest.fixture
def purchase_user(db):
    return make_csa_user()


@pytest.fixture
def purchase_client(purchase_user, access_token):
    purchaser_token = AccessToken.objects.create(
        user=purchase_user,
        application=access_token.application,
        token=secrets.token_urlsafe(32),
        expires=access_token.expires,
        scope="profile email",
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {purchaser_token.token}")
    return client
