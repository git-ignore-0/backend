import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.hashers import make_password
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from identity.models import User
from identity.services import create_active_account


@pytest.fixture
def default_supported_shipping_area(db):
    """Create the supported ward explicitly for CSA purchase tests that need it."""
    from commerce.models import ShippingArea

    return ShippingArea.objects.create(
        ward_code="22015",
        province_code="66",
        shipping_fee_vnd=30_000,
        is_active=True,
    )


@pytest.fixture
def csa_terms_documents(db):
    from tests.csa_helpers import ensure_published_csa_terms

    ensure_published_csa_terms()


@pytest.fixture(scope="session")
def active_user_password_hash():
    # Reuse only the encoded fixture password. Authentication still uses Django's real hasher.
    return make_password("StrongPassword12")


@pytest.fixture
def active_user(db, active_user_password_hash):
    user = User(
        email="member@example.com",
        name="Nông Dân Xanh",
        password=active_user_password_hash,
    )
    user.full_clean(exclude={"password"})
    create_active_account(user)
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    return user


@pytest.fixture
def oauth_application(db, active_user):
    return Application.objects.create(
        name="NFV Forum",
        user=active_user,
        client_id="test-forum-client",
        client_secret="test-forum-secret",
        hash_client_secret=False,
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris="https://forum.example.com/auth/nfv",
    )


@pytest.fixture
def access_token(db, active_user, oauth_application):
    return AccessToken.objects.create(
        user=active_user,
        application=oauth_application,
        token="valid-test-token",
        expires=timezone.now() + timezone.timedelta(hours=1),
        scope="profile email",
    )


@pytest.fixture
def empty_identity_schema_reverse(monkeypatch):
    """Permit schema-only downgrade on an empty test DB, never reverse converted data."""
    from importlib import import_module

    migration = import_module("identity.migrations.0007_active_accounts_and_session_version")

    def reverse_empty_database(apps, schema_editor):
        historical_user = apps.get_model("identity", "User")
        assert not historical_user.objects.using(schema_editor.connection.alias).exists()

    monkeypatch.setattr(migration.Migration.operations[1], "reverse_code", reverse_empty_database)


@pytest.fixture
def empty_user_csa_schema_reverse(monkeypatch):
    """Permit historical test setup on empty CSA tables, never reverse real data."""
    from importlib import import_module

    def reverse_empty_csa_database(apps, schema_editor):
        alias = schema_editor.connection.alias
        for name in ("Membership", "CSAPurchaseRequest", "CSACustomer"):
            try:
                model = apps.get_model("memberships", name)
            except LookupError:
                continue
            assert not model.objects.using(alias).exists()

    for name in ("0047_user_csa_backfill", "0048_user_csa_finalize"):
        migration = import_module(f"memberships.migrations.{name}")
        monkeypatch.setattr(
            migration.Migration.operations[0], "reverse_code", reverse_empty_csa_database
        )


@pytest.fixture
def isolated_auth_rate_limits():
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


# Store lifecycle services re-check that the acting user is still a website administrator
# once they hold the order lock. These modules call them directly with ``active_user``.
SERVICE_ADMIN_MODULES = {
    "test_store_workflow",
    "test_referral_store_revoke",
    "test_store_referral_rewards",
    "test_csa_rounds",
    "test_fractional_csa",
    "test_voucher_lifecycle",
    "test_single_farm_inventory",
    "test_single_farm_mysql",
    "test_farm_lifecycle_approval",
    "test_farm_source_lifecycle",
    "test_farm_deletion_locking",
    "test_farm_lifecycle_locking",
    "test_farm_source_lifecycle_settlement_mysql",
    "test_store_orders",
    "test_csa_single_farm",
    "test_farm_lifecycle_preflight",
}


@pytest.fixture(autouse=True)
def service_actor_is_admin(request):
    if request.module.__name__.rsplit(".", 1)[-1] in SERVICE_ADMIN_MODULES:
        if "active_user" in request.fixturenames:
            from django.contrib.auth.models import Group

            request.getfixturevalue("active_user").groups.add(
                Group.objects.get_or_create(name="website_admin")[0]
            )
