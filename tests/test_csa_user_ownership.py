"""CSA mutations bind to authenticated User ownership after U03."""

import pytest
from django.contrib.auth.models import AnonymousUser
from rest_framework.test import APIClient

from memberships.purchases import (
    AuthAccountInactive,
    PaymentQuoteUnavailable,
    _quote_token,
    confirm_csa_payment_quote,
    confirm_csa_purchase_payment,
    create_csa_payment_quote,
    create_csa_purchase_request,
)
from memberships.serializers import MembershipAssignSerializer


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
    serializer = MembershipAssignSerializer(data={"customer_id": "00000000-0000-0000-0000-000000000001"})
    assert not serializer.is_valid()
    assert "customer_id" in serializer.errors


@pytest.mark.django_db
def test_old_signed_guest_quote_is_rejected_even_for_authenticated_user(active_user):
    # Guest subject validation occurs before nonce replay or purchase lookup.
    from datetime import timedelta

    from django.utils import timezone

    quote = {
        "v": 2,
        "nonce": "a" * 64,
        "request_code": "CSA-LEGACY-GUEST",
        "expires_at": (timezone.now() + timedelta(minutes=2)).isoformat(),
        "subject": {"kind": "guest", "fingerprint": "b" * 64},
        "selection": {},
        "payment": {},
        "terms": {},
    }
    with pytest.raises(PaymentQuoteUnavailable):
        confirm_csa_payment_quote(user=active_user, quote_token=_quote_token(quote))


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
@pytest.mark.parametrize("suffix", ["", "/lookup", "/from-user", "/00000000-0000-0000-0000-000000000001", "/00000000-0000-0000-0000-000000000001/link-user"])
def test_retired_customer_routes_do_not_resolve(method, suffix):
    client = APIClient()
    response = getattr(client, method)(f"/api/v1/admin/csa-customers{suffix}", {}, format="json")
    assert response.status_code == 404
