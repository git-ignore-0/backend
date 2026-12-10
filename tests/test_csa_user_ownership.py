"""CSA mutations bind to authenticated User ownership after U03."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import ShippingAddress
from memberships.models import (
    CouponUsage,
    CSAPurchasePayment,
    CSAPurchaseRequest,
    Membership,
    MembershipPackage,
    MembershipPackagePriceOption,
)
from memberships.purchases import (
    AuthAccountInactive,
    confirm_csa_purchase_payment,
    create_csa_purchase_request,
    update_membership_payment_settings,
)
from memberships.serializers import MembershipAssignSerializer
from memberships.terms import get_current_csa_terms
from tests.csa_helpers import ensure_published_csa_terms

PURCHASE_URLS = [
    "/api/v1/public/csa-purchase-requests",
    "/api/v1/public/csa-purchase-requests/00000000-0000-0000-0000-000000000001/confirm-payment",
]


def purchase_mutation_counts():
    return tuple(
        model.objects.count()
        for model in (CSAPurchaseRequest, CSAPurchasePayment, Membership, CouponUsage)
    )


@pytest.fixture
def valid_user_catalog(active_user, default_supported_shipping_area, monkeypatch):
    active_user.login_phone_number = "0912345678"
    active_user.save(update_fields=["login_phone_number"])
    ShippingAddress.objects.create(
        user=active_user, province_code="66", ward_code="22015", address="Số 12, ngõ 5"
    )
    bank = {"bin": "970436", "name": "Vietcombank"}
    monkeypatch.setattr("memberships.banks.get_transfer_banks", lambda: [bank])
    update_membership_payment_settings(
        bank_bin=bank["bin"],
        bank_name=bank["name"],
        account_number="123456789",
        account_name="NATURAL FARMING VIETNAM",
        direct_transfer_enabled=True,
    )
    package = MembershipPackage.objects.create(name="Ownership package")
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=3, monthly_price_vnd=400_000
    )
    ensure_published_csa_terms()
    return package, option


@pytest.mark.django_db
@pytest.mark.parametrize("user", [None, AnonymousUser()])
@pytest.mark.parametrize("operation", ["direct", "confirm_payment"])
def test_purchase_services_require_authenticated_identity_before_any_lookup(user, operation):
    with pytest.raises(AuthAccountInactive):
        if operation == "direct":
            create_csa_purchase_request(user=user, package_id=None, price_option_id=None)
        else:
            confirm_csa_purchase_payment(user=user, request_id=None)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/public/csa-purchase-requests",
        "/api/v1/public/csa-purchase-requests/00000000-0000-0000-0000-000000000001/confirm-payment",
    ],
)
def test_anonymous_csa_mutations_require_authentication(url):
    assert APIClient().post(url, {}, format="json").status_code in {401, 403}


def test_assignment_rejects_obsolete_customer_identity():
    serializer = MembershipAssignSerializer(
        data={"customer_id": "00000000-0000-0000-0000-000000000001"}
    )
    assert not serializer.is_valid()
    assert "customer_id" in serializer.errors


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["profile", "email", ""])
@pytest.mark.parametrize("url", PURCHASE_URLS)
def test_purchase_scope_errors_preserve_authenticated_api_contract(access_token, scope, url):
    access_token.scope = scope
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    before = purchase_mutation_counts()
    response = client.post(url, {}, format="json")
    assert response.status_code == 403
    assert response.json() == {"errors": [{"code": "insufficient_scope"}]}
    assert response["WWW-Authenticate"] == (
        'Bearer error="insufficient_scope", scope="profile email"'
    )
    assert response["Cache-Control"] == "private, no-store"
    assert response["Pragma"] == "no-cache"
    assert purchase_mutation_counts() == before


@pytest.mark.django_db
@pytest.mark.parametrize("credential", ["anonymous", "invalid", "revoked", "expired"])
@pytest.mark.parametrize("url", PURCHASE_URLS)
def test_purchase_invalid_credentials_cannot_mutate(access_token, credential, url):
    client = APIClient()
    if credential != "anonymous":
        token = access_token.token
        if credential == "invalid":
            token = "invalid-token"
        elif credential == "revoked":
            access_token.delete()
        elif credential == "expired":
            access_token.expires = timezone.now() - timedelta(seconds=1)
            access_token.save(update_fields=["expires"])
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    before = purchase_mutation_counts()
    response = client.post(url, {}, format="json")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == "Bearer"
    assert "detail" in response.json()
    assert purchase_mutation_counts() == before


@pytest.mark.django_db
def test_both_self_scopes_keep_successful_create_and_confirmation_contract(
    access_token, valid_user_catalog
):
    package, option = valid_user_catalog
    terms = get_current_csa_terms("vi")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    before = purchase_mutation_counts()
    created = client.post(
        PURCHASE_URLS[0],
        {
            "package_id": str(package.pk),
            "price_option_id": str(option.pk),
            "terms_accepted": True,
            "terms_locale": terms["locale"],
            "terms_version": terms["version"],
            "terms_hash": terms["hash"],
        },
        format="json",
    )
    assert created.status_code == 201, created.json()
    assert created["Cache-Control"] == "private, no-store"
    assert "WWW-Authenticate" not in created
    purchase = CSAPurchaseRequest.objects.get(user=access_token.user)
    assert created.json()["data"]["id"] == str(purchase.pk)
    assert purchase_mutation_counts() == (before[0] + 1, before[1], before[2], before[3])
    confirmed = client.post(
        f"/api/v1/public/csa-purchase-requests/{purchase.pk}/confirm-payment", {}, format="json"
    )
    assert confirmed.status_code == 200, confirmed.json()
    assert confirmed["Cache-Control"] == "private, no-store"
    assert "WWW-Authenticate" not in confirmed
    assert confirmed.json()["data"]["id"] == str(purchase.pk)
    assert purchase_mutation_counts() == (before[0] + 1, before[1] + 1, before[2], before[3])


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["profile", "email", ""])
@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/public/csa-purchase-requests",
        "/api/v1/public/csa-purchase-requests/00000000-0000-0000-0000-000000000001/confirm-payment",
        "/api/v1/csa-voucher-preview",
    ],
)
def test_every_csa_mutation_requires_both_self_scopes(access_token, scope, url):
    access_token.scope = scope
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    assert client.post(url, {}, format="json").status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "/lookup",
        "/from-user",
        "/00000000-0000-0000-0000-000000000001",
        "/00000000-0000-0000-0000-000000000001/link-user",
    ],
)
def test_retired_customer_routes_do_not_resolve(method, suffix):
    client = APIClient()
    response = getattr(client, method)(f"/api/v1/admin/csa-customers{suffix}", {}, format="json")
    assert response.status_code == 404
