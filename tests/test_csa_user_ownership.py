"""CSA mutations bind to authenticated User ownership after U03."""

import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core import signing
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
    QuotaPolicy,
)
from memberships.purchases import (
    AuthAccountInactive,
    PaymentQuoteUnavailable,
    _load_payment_quote,
    _quote_token,
    confirm_csa_payment_quote,
    confirm_csa_purchase_payment,
    create_csa_payment_quote,
    create_csa_purchase_request,
    update_membership_payment_settings,
)
from memberships.serializers import MembershipAssignSerializer

QUOTE_URLS = [
    "/api/v1/public/csa-payment-quotes",
    "/api/v1/public/csa-purchase-requests/confirm-transfer",
]


def purchase_mutation_counts():
    return tuple(
        model.objects.count()
        for model in (CSAPurchaseRequest, CSAPurchasePayment, Membership, CouponUsage)
    )


@pytest.fixture
def valid_user_quote(active_user, default_supported_shipping_area, monkeypatch):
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
    package = MembershipPackage.objects.create(
        name="Legacy quote package", quota_policy=QuotaPolicy.ROLLOVER
    )
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=3, monthly_price_vnd=400_000
    )
    return create_csa_payment_quote(
        user=active_user,
        package_id=package.pk,
        price_option_id=option.pk,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("user", [None, AnonymousUser()])
@pytest.mark.parametrize("operation", ["direct", "quote", "confirm_quote", "confirm_payment"])
def test_purchase_services_require_authenticated_identity_before_any_lookup(user, operation):
    with pytest.raises(AuthAccountInactive):
        if operation == "direct":
            create_csa_purchase_request(user=user, package_id=None, price_option_id=None)
        elif operation == "quote":
            create_csa_payment_quote(user=user, package_id=None, price_option_id=None)
        elif operation == "confirm_quote":
            confirm_csa_payment_quote(user=user, quote_token="invalid")
        else:
            confirm_csa_purchase_payment(user=user, request_id=None)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/public/csa-payment-quotes",
        "/api/v1/public/csa-purchase-requests/confirm-transfer",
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
def test_old_signed_guest_quote_is_rejected_even_for_authenticated_user(
    active_user, access_token, valid_user_quote
):
    user_token, user_quote = valid_user_quote
    now = timezone.now()
    # The pre-U03 validator differs only in accepting kind=guest + a 64-char
    # fingerprint. Use real catalog, bank, terms, nonce and deadline snapshots;
    # the baseline guest fingerprint algorithm hashes these same contact fields.
    assert _load_payment_quote(quote_token=user_token, now=now) == user_quote
    legacy_identity = {
        "name": active_user.name,
        "phone": "+84912345678",
        "province_code": "66",
        "ward_code": "22015",
        "address": "Số 12, ngõ 5",
    }
    canonical = json.dumps(
        legacy_identity, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    fingerprint = hmac.new(
        settings.SECRET_KEY.encode("utf-8"), canonical, hashlib.sha256
    ).hexdigest()
    assert fingerprint == user_quote["subject"]["fingerprint"]
    quote = {
        **user_quote,
        "subject": {"kind": "guest", "fingerprint": fingerprint},
    }
    token = signing.dumps(quote, salt="memberships.csa-payment-quote.v1", compress=True)
    assert (
        signing.loads(token, salt="memberships.csa-payment-quote.v1", max_age=timedelta(minutes=5))
        == quote
    )
    # Holding every other field fixed proves the retired subject is the rejection,
    # rather than an empty or malformed selection/payment/terms snapshot.
    assert (
        _load_payment_quote(
            quote_token=_quote_token({**quote, "subject": user_quote["subject"]}), now=now
        )
        == user_quote
    )
    before = purchase_mutation_counts()
    with pytest.raises(PaymentQuoteUnavailable):
        _load_payment_quote(quote_token=token, now=now)
    with pytest.raises(PaymentQuoteUnavailable):
        confirm_csa_payment_quote(user=active_user, quote_token=token)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    response = client.post(QUOTE_URLS[1], {"quote_token": token}, format="json")
    assert response.status_code == 404
    assert response.json() == {"errors": [{"code": "csa_payment_quote_unavailable"}]}
    assert purchase_mutation_counts() == before


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["profile", "email", ""])
@pytest.mark.parametrize("url", QUOTE_URLS)
def test_quote_scope_errors_preserve_authenticated_api_contract(access_token, scope, url):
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
@pytest.mark.parametrize("url", QUOTE_URLS)
def test_quote_invalid_credentials_cannot_mutate(access_token, credential, url):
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
def test_both_self_scopes_keep_successful_quote_and_confirmation_contract(
    access_token, valid_user_quote
):
    _, quote = valid_user_quote
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    before = purchase_mutation_counts()
    response = client.post(
        QUOTE_URLS[0],
        {
            "package_id": quote["selection"]["package_id"],
            "price_option_id": quote["selection"]["price_option_id"],
            "terms_accepted": True,
            "terms_locale": quote["terms"]["locale"],
            "terms_version": quote["terms"]["version"],
            "terms_hash": quote["terms"]["hash"],
        },
        format="json",
    )
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    assert "WWW-Authenticate" not in response
    data = response.json()["data"]
    assert data["payment"]["amount"] == quote["selection"]["plan"]["total_amount"]
    assert data["terms"] == quote["terms"]
    assert purchase_mutation_counts() == before
    confirmed = client.post(QUOTE_URLS[1], {"quote_token": data["quote_token"]}, format="json")
    assert confirmed.status_code == 200
    assert confirmed["Cache-Control"] == "private, no-store"
    assert "WWW-Authenticate" not in confirmed
    purchase = CSAPurchaseRequest.objects.get(user=access_token.user)
    assert confirmed.json()["data"]["id"] == str(purchase.pk)
    assert confirmed.json()["data"]["recipient_phone"] == "+84912345678"
    assert purchase_mutation_counts() == (before[0] + 1, before[1] + 1, before[2], before[3])


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["profile", "email", ""])
@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/public/csa-payment-quotes",
        "/api/v1/public/csa-purchase-requests/confirm-transfer",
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
