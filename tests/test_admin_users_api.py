import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APIClient

from identity.models import AuditLog, IdentityEvent, User
from memberships.models import Membership, MembershipPackage, MembershipPackagePriceOption

pytestmark = pytest.mark.django_db
USERS = "/api/v1/admin/users"
INTERNAL_TEXT_FIELDS = ("note", "sales_rep", "customer_support")
PASSWORD = "  Secure-Harvest-42!  "


@pytest.fixture
def cms(active_user, access_token):
    active_user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


def payload(**fields):
    return {
        "name": "  Garden Member  ",
        "login_phone_number": "090 123 4567",
        "password1": PASSWORD,
        "password2": PASSWORD,
        **fields,
    }


def target(status="active", **fields):
    return User.objects.create_user(
        password="Previous-password-42!",
        name="Garden Member",
        login_phone_number="0912345678",
        status=status,
        is_active=status == "active",
        **fields,
    )


@pytest.mark.parametrize("email", [None, "", "  ", "  PERSON@Example.com  "])
def test_create_active_then_login(cms, active_user, client, mailoutbox, email):
    response = cms.post(USERS, payload(email=email), format="json")
    assert response.status_code == 201
    data = response.json()["data"]
    assert set(data) == {
        "id",
        "name",
        "login_phone_number",
        "email",
        "email_verified",
        "status",
        "locale",
        "date_joined",
    }
    user = User.objects.get(pk=data["id"])
    assert data["name"] == "Garden Member"
    assert data["login_phone_number"] == "+84901234567"
    assert data["locale"] == "vi"
    assert user.status == "active" and user.is_active
    assert not user.is_staff and not user.is_superuser and not user.groups.exists()
    assert user.check_password(PASSWORD) and not user.check_password(PASSWORD.strip())
    assert data["email"] == ("person@example.com" if email and email.strip() else None)
    addresses = EmailAddress.objects.filter(user=user)
    assert addresses.count() == bool(user.email)
    if user.email:
        assert addresses.get().primary and not addresses.get().verified
    assert not data["email_verified"]
    assert user.referral_account.code
    audit = AuditLog.objects.get(user=user, action="user.created")
    assert audit.context == {"actor_user_id": str(active_user.pk)}
    assert IdentityEvent.objects.filter(user=user, type="user.activated").count() == 1
    signed_in = client.post("/login", {"login": "0901234567", "password": PASSWORD})
    assert signed_in.status_code == 302 and signed_in.url == "/account"
    assert client.get("/account").status_code == 200
    assert not mailoutbox


@pytest.mark.parametrize(
    "fields",
    [
        {"name": " "},
        {"name": "x" * 151},
        {"login_phone_number": "123"},
        {"login_phone_number": None},
        {"locale": "fr"},
        {"email": "bad"},
        {"email": "member@" + ".".join(["İ" * 50] * 3) + ".com"},
        {"password2": "mismatch"},
        {"password1": "short", "password2": "short"},
        {
            "email": "gardening-member@example.com",
            "password1": "gardening-member",
            "password2": "gardening-member",
        },
        {"is_superuser": True},
        {"email_verified": True},
        {"status": "active"},
        {"roles": ["admin"]},
    ],
)
def test_create_rejects_invalid_fields(cms, fields):
    before = User.objects.count()
    assert cms.post(USERS, payload(**fields), format="json").status_code == 400
    assert User.objects.count() == before


@pytest.mark.parametrize(
    "duplicate",
    [
        {"login_phone_number": "84901234567"},
        {"login_phone_number": "0912345678", "email": "PERSON@example.com"},
    ],
)
def test_create_rejects_duplicate_identity(cms, duplicate):
    assert cms.post(USERS, payload(email="person@example.com"), format="json").status_code == 201
    assert cms.post(USERS, payload(**duplicate), format="json").status_code == 400


@pytest.mark.parametrize(
    ("action", "start", "end"),
    [
        ("suspend", "active", "suspended"),
        ("suspend", "suspended", "suspended"),
        ("reactivate", "suspended", "active"),
        ("reactivate", "active", "active"),
        *[
            (action, state, None)
            for action in ("suspend", "reactivate")
            for state in ("deletion_requested", "anonymized")
        ],
    ],
)
def test_state_matrix_and_retry(cms, active_user, action, start, end):
    user = target(start)
    url = f"{USERS}/{user.pk}/{action}"
    initial_events = IdentityEvent.objects.filter(user=user).count()
    initial_audit_ids = set(AuditLog.objects.filter(user=user).values_list("pk", flat=True))
    for _ in range(2):
        result = cms.post(url)
        assert result.status_code == (200 if end else 409)
        if not end:
            assert result.json()["errors"][0]["code"] == "account_state_conflict"
    user.refresh_from_db()
    assert user.status == (end or start) and not user.email_verified
    changed = bool(end and end != start)
    assert IdentityEvent.objects.filter(user=user).count() == initial_events + changed
    entries = AuditLog.objects.filter(user=user).exclude(pk__in=initial_audit_ids)
    assert AuditLog.objects.filter(user=user).count() == len(initial_audit_ids) + changed
    assert entries.count() == changed
    if changed:
        assert entries.get().context["actor_user_id"] == str(active_user.pk)


@pytest.mark.parametrize(
    "mode", ["missing", "invalid", "session", "scope", "group", "superuser", "locked"]
)
def test_mutation_requires_bearer_group_scope_and_active_actor(
    cms, active_user, access_token, mode
):
    expected = 401
    if mode in {"missing", "session"}:
        cms.credentials()
        if mode == "session":
            cms.force_login(active_user)
    elif mode == "invalid":
        cms.credentials(HTTP_AUTHORIZATION="Bearer invalid")
    elif mode == "locked":
        User.objects.filter(pk=active_user.pk).update(status="suspended", is_active=False)
    elif mode == "scope":
        access_token.scope = "profile email"
        access_token.save(update_fields=["scope"])
        expected = 403
    else:
        active_user.groups.clear()
        if mode == "superuser":
            User.objects.filter(pk=active_user.pk).update(is_superuser=True)
        expected = 403
    user = target("active")
    assert cms.post(USERS, payload(), format="json").status_code == expected
    assert cms.post(f"{USERS}/{user.pk}/suspend").status_code == expected


@pytest.mark.parametrize("action", ["suspend", "reset-password"])
@pytest.mark.parametrize("protected", ["self", "superuser"])
def test_protected_target(cms, active_user, action, protected):
    user = active_user if protected == "self" else target("suspended", is_superuser=True)
    body = {"password1": PASSWORD, "password2": PASSWORD} if action == "reset-password" else {}
    initial_audits = list(AuditLog.objects.order_by("pk").values())
    initial_events = list(IdentityEvent.objects.order_by("pk").values())
    result = cms.post(f"{USERS}/{user.pk}/{action}", body, format="json")
    assert result.status_code == 409
    assert result.json()["errors"][0]["code"] == "account_target_protected"
    assert list(AuditLog.objects.order_by("pk").values()) == initial_audits
    assert list(IdentityEvent.objects.order_by("pk").values()) == initial_events


@pytest.mark.parametrize("state", ["active", "suspended", "deletion_requested", "anonymized"])
@pytest.mark.parametrize("evidence", ["missing", "unverified", "verified"])
def test_reset_eligibility_preserves_status(cms, mailoutbox, state, evidence):
    email = None if evidence == "missing" else "reset@example.com"
    user = target(state, email=email)
    if email:
        EmailAddress.objects.create(user=user, email=email, verified=evidence == "verified")
    result = cms.post(
        f"{USERS}/{user.pk}/reset-password",
        {"password1": PASSWORD, "password2": PASSWORD},
        format="json",
    )
    user.refresh_from_db()
    if state in {"deletion_requested", "anonymized"}:
        assert result.status_code == 409
        assert result.json()["errors"][0]["code"] == "account_state_conflict"
    elif evidence == "verified":
        assert result.status_code == 409
        assert result.json()["errors"][0]["code"] == "email_recovery_required"
    else:
        assert result.status_code == 200
        assert result.json() == {"data": {"id": str(user.pk), "status": state}}
        assert user.check_password(PASSWORD)
        assert AuditLog.objects.filter(user=user, action="user.password_reset").count() == 1
    assert user.status == state and user.email == email
    assert user.email_verified == (evidence == "verified")
    assert not mailoutbox


def test_list_filters_status_before_pagination_and_combines_search(cms):
    suspended = User.objects.create_user(
        "locked@example.com",
        name="Garden Locked",
        status="suspended",
        is_active=False,
        date_joined=timezone.now() - timezone.timedelta(days=1),
    )
    User.objects.bulk_create(
        [User(email=f"member-{index}@example.com", name="Garden Member") for index in range(30)]
    )
    User.objects.create_user("other@example.com", name="Other", status="suspended", is_active=False)
    unfiltered = cms.get(USERS, {"search": "Garden"}).json()
    assert len(unfiltered["data"]) == 30
    assert str(suspended.pk) not in [row["id"] for row in unfiltered["data"]]

    response = cms.get(USERS, {"status": "suspended", "search": "Garden"})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["data"]] == [str(suspended.pk)]
    assert response.json()["meta"]["total"] == 1
    assert cms.get(USERS, {"status": "invalid"}).status_code == 400


def test_admin_users_filters_csa_membership_history_before_pagination(cms):
    User.objects.bulk_create(
        [User(email=f"csa-{index}@example.com", name="CSA Garden") for index in range(31)]
    )
    linked = User.objects.create_user(
        "csa-linked@example.com", name="CSA Garden linked", login_phone_number="0912345678"
    )
    package = MembershipPackage.objects.create(name="Historical")
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=1, monthly_price_vnd=100_000
    )
    Membership.objects.create(
        user=linked,
        package=package,
        price_option=option,
        package_name_snapshot=package.name,
        monthly_price_vnd_snapshot=100_000,
        total_price_vnd_snapshot=100_000,
        duration_months_snapshot=1,
        farmbrite_order_reference="HISTORY-INDICATOR",
        farmbrite_order_reference_key="history-indicator",
        start_date="2020-01-01",
        end_date="2020-02-01",
        status="ended",
        current_slot=None,
    )

    for page, size in ((1, 30), (2, 1)):
        response = cms.get(
            USERS, {"search": "CSA Garden", "has_csa_membership": "false", "page": page}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["meta"] == {"page": page, "page_size": 30, "total": 31}
        assert len(data["data"]) == size
        assert all(row["has_csa_membership"] is False for row in data["data"])

    for search in ("CSA Garden", "csa-linked@example.com", "0912345678"):
        response = cms.get(USERS, {"search": search, "has_csa_membership": "true"})
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["data"]] == [str(linked.pk)]

    assert cms.get(USERS, {"search": "CSA Garden"}).json()["meta"]["total"] == 32
    assert cms.get(USERS, {"has_csa_membership": "invalid"}).status_code == 400
    assert cms.get(f"{USERS}/{linked.pk}").json()["data"]["has_csa_membership"] is True


def test_projection_search_and_batch_verification(cms, django_assert_max_num_queries):
    from members.models import MemberProfile

    user = target("active", email="projected@example.com")
    EmailAddress.objects.create(user=user, email=user.email, verified=True)
    MemberProfile.objects.create(user=user, phone_number="0987654321")
    for query in ("0912345678", "091234", "091", "123456", "5678", "projected"):
        result = cms.get(USERS, {"search": query}).json()
        row = next(item for item in result["data"] if item["id"] == str(user.pk))
        assert row["phone"] == row["login_phone_number"] == "+84912345678"
        assert row["email_verified"] is True
        assert "points_balance" in row and "has_csa_membership" in row
    details = cms.get(f"{USERS}/{user.pk}").json()["data"]
    assert details["login_phone_number"] == "+84912345678" and details["email_verified"]
    assert details["phone"] == details["login_phone_number"] and "referral_code" in details
    for query in ("0987654321", "+84912345678", "84912345678", "091 234 5678", "84"):
        assert cms.get(USERS, {"search": query}).json()["data"] == []
    for i in range(10):
        member = User.objects.create_user(f"batch{i}@example.com", name="Batch")
        EmailAddress.objects.create(user=member, email=member.email, verified=True)
    with django_assert_max_num_queries(6):
        response = cms.get(USERS)
    assert response.status_code == 200
    assert response.json()["meta"] == {"page": 1, "page_size": 30, "total": 12}


def test_phone_search_uses_the_domestic_prefix_and_never_searches_country_digits(cms):
    from members.models import MemberProfile

    user = User.objects.create_user(name="Prefix", login_phone_number="0981234567")
    middle = User.objects.create_user(name="Middle", login_phone_number="0909814567")
    legacy = User.objects.create_user(email="legacy@example.com", name="Legacy")
    User.objects.filter(pk=legacy.pk).update(login_phone_number="")
    MemberProfile.objects.create(user=legacy, phone_number="(+84) 982-345.678")
    blank = User.objects.create_user(email="blank@example.com", name="Blank")
    MemberProfile.objects.create(user=blank, phone_number="")

    def ids(query):
        result = cms.get(USERS, {"search": query})
        assert result.status_code == 200
        return {item["id"] for item in result.json()["data"]}

    assert ids("098") == {str(user.pk), str(legacy.pk)}
    assert ids("4567") == {str(user.pk), str(middle.pk), str(legacy.pk)}
    assert ids("8498") == set()
    assert ids("84") == set()


def test_phone_search_matches_domestic_landline_prefix_in_canonical_and_legacy_fields(cms):
    from members.models import MemberProfile

    canonical = User.objects.create_user(name="Landline", login_phone_number="+842412345678")
    legacy = User.objects.create_user(email="landline@example.com", name="Legacy")
    MemberProfile.objects.create(user=legacy, phone_number="(+84) 241-234.6789")
    for query, expected in (
        ("0241234567", {canonical.pk}),
        ("024123456", {canonical.pk}),
        ("02412345678", {canonical.pk}),
        ("0241234678", {legacy.pk}),
        ("02412346789", {legacy.pk}),
        ("024", {canonical.pk, legacy.pk}),
        ("8424", set()),
    ):
        response = cms.get(USERS, {"search": query})
        assert response.status_code == 200
        assert {row["id"] for row in response.json()["data"]} == {str(pk) for pk in expected}


@pytest.mark.parametrize("action", ["suspend", "reactivate", "reset-password"])
def test_actions_validate_body_and_missing_target(cms, action):
    from uuid import uuid4

    user = target()
    path = f"{USERS}/{user.pk}/{action}"
    assert cms.post(path, {"is_active": True}, format="json").status_code == 400
    assert cms.post(path, [], format="json").status_code == 400
    body = {"password1": PASSWORD, "password2": PASSWORD} if action == "reset-password" else {}
    assert cms.post(f"{USERS}/{uuid4()}/{action}", body, format="json").status_code == 404
    if action == "reset-password":
        assert (
            cms.post(path, {"password1": "short", "password2": "short"}, format="json").status_code
            == 400
        )
        assert (
            cms.post(
                path, {"password1": PASSWORD, "password2": "different"}, format="json"
            ).status_code
            == 400
        )


def test_create_omitted_email_and_selected_locale(cms):
    data = cms.post(USERS, payload(locale="en"), format="json").json()["data"]
    assert data["locale"] == "en" and data["email"] is None


@pytest.mark.parametrize("stage", ["email", "audit"])
def test_create_rolls_back_partial_records(cms, monkeypatch, settings, access_token, stage):
    from django.views.debug import ExceptionReporter

    from referrals.models import ReferralAccount

    def fail(*args, **kwargs):
        raise RuntimeError("Synthetic write error")

    before = ReferralAccount.objects.count()
    settings.DEBUG = False
    cms.raise_request_exception = False
    monkeypatch.setattr(
        EmailAddress.objects if stage == "email" else AuditLog.objects, "create", fail
    )
    result = cms.post(USERS, payload(email="transaction@example.com"), format="json")
    assert result.status_code == 500 and result.exc_info[0] is RuntimeError
    report = ExceptionReporter(result.wsgi_request, *result.exc_info).get_traceback_text()
    assert PASSWORD.strip() not in report
    assert access_token.token not in report
    assert not User.objects.filter(email="transaction@example.com").exists()
    assert not EmailAddress.objects.filter(email="transaction@example.com").exists()
    assert ReferralAccount.objects.count() == before


@pytest.mark.parametrize(
    "action,start",
    [("suspend", "active"), ("reactivate", "suspended")],
)
@pytest.mark.parametrize("stage", ["revoke", "event", "audit"])
def test_state_rolls_back_if_revocation_event_or_audit_fails(
    cms, oauth_application, monkeypatch, action, start, stage
):
    from identity.passwords import revoke_core_credentials

    def fail(*args, **kwargs):
        if stage == "revoke":
            revoke_core_credentials(**kwargs)
        raise RuntimeError("Synthetic write error")

    user = target(start)
    password, session_version = user.password, user.session_auth_version
    access, refresh, grant = credentials(user, oauth_application)
    initial_events = list(IdentityEvent.objects.filter(user=user).values())
    initial_audits = list(AuditLog.objects.filter(user=user).values())
    cms.raise_request_exception = False
    if stage == "revoke":
        monkeypatch.setattr("identity.services.revoke_core_credentials", fail)
    else:
        monkeypatch.setattr(
            IdentityEvent.objects if stage == "event" else AuditLog.objects, "create", fail
        )
    result = cms.post(f"{USERS}/{user.pk}/{action}")
    assert result.status_code == 500 and result.exc_info[0] is RuntimeError
    user.refresh_from_db()
    access.refresh_from_db()
    refresh.refresh_from_db()
    grant.refresh_from_db()
    assert (user.status, user.password, user.session_auth_version) == (
        start,
        password,
        session_version,
    )
    assert refresh.revoked is None
    assert access.expires > timezone.now() and grant.expires > timezone.now()
    assert list(IdentityEvent.objects.filter(user=user).values()) == initial_events
    assert list(AuditLog.objects.filter(user=user).values()) == initial_audits


def credentials(user, application, *, suffix=""):
    from oauth2_provider.models import AccessToken, Grant, RefreshToken

    expires = timezone.now() + timezone.timedelta(minutes=5)
    access = AccessToken.objects.create(
        user=user, application=application, token=f"access-{user.pk}{suffix}", expires=expires
    )
    refresh = RefreshToken.objects.create(
        user=user, application=application, token=f"refresh-{user.pk}{suffix}", access_token=access
    )
    grant = Grant.objects.create(
        user=user, application=application, code=f"code-{user.pk}{suffix}", expires=expires
    )
    return access, refresh, grant


def test_verified_email_recovery_preserves_existing_credentials(cms, client, oauth_application):
    user = target("active", email="reset-verified@example.com")
    EmailAddress.objects.create(user=user, email=user.email, verified=True)
    original_hash = user.password
    access, refresh, grant = credentials(user, oauth_application)
    client.force_login(user, backend="identity.backends.CoreAuthenticationBackend")

    response = cms.post(
        f"{USERS}/{user.pk}/reset-password",
        {"password1": PASSWORD, "password2": PASSWORD},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "email_recovery_required"
    user.refresh_from_db()
    assert user.password == original_hash
    assert client.get("/account").status_code == 200
    access.refresh_from_db()
    refresh.refresh_from_db()
    grant.refresh_from_db()
    assert refresh.revoked is None
    assert not AuditLog.objects.filter(user=user, action="user.password_reset").exists()


@pytest.mark.parametrize("failure", [None, "revoke", "audit"])
def test_reset_credential_boundary_and_json_error_reporting(
    cms,
    client,
    active_user,
    oauth_application,
    monkeypatch,
    settings,
    access_token,
    failure,
):
    from django.views.debug import ExceptionReporter

    from identity.passwords import revoke_core_credentials

    user = target("active")
    original_hash = user.password
    access, refresh, grant = credentials(user, oauth_application)
    other_access, other_refresh, other_grant = credentials(active_user, oauth_application)
    client.force_login(user, backend="identity.backends.CoreAuthenticationBackend")
    assert client.get("/account").status_code == 200

    def fail(*args, **kwargs):
        if failure == "revoke":
            revoke_core_credentials(**kwargs)
        raise RuntimeError("Synthetic write error")

    if failure == "revoke":
        monkeypatch.setattr("identity.admin_services.revoke_core_credentials", fail)
    elif failure == "audit":
        monkeypatch.setattr(AuditLog.objects, "create", fail)
    settings.DEBUG = False
    cms.raise_request_exception = False
    response = cms.post(
        f"{USERS}/{user.pk}/reset-password",
        {"password1": PASSWORD, "password2": PASSWORD},
        format="json",
    )
    user.refresh_from_db()
    if failure:
        assert response.status_code == 500 and response.exc_info[0] is RuntimeError
        report = ExceptionReporter(response.wsgi_request, *response.exc_info).get_traceback_text()
        assert "Secure-Harvest-42!" not in report
        assert access_token.token not in report
        assert user.password == original_hash
        access.refresh_from_db()
        refresh.refresh_from_db()
        grant.refresh_from_db()
        assert refresh.revoked is None
        assert not AuditLog.objects.filter(user=user, action="user.password_reset").exists()
    else:
        assert response.status_code == 200
        assert (
            PASSWORD.encode() not in response.content
            and user.password.encode() not in response.content
        )
        assert not user.check_password("Previous-password-42!") and user.check_password(PASSWORD)
        assert client.get("/account").status_code == 302
        assert not type(access).objects.filter(pk=access.pk).exists()
        assert not type(grant).objects.filter(pk=grant.pk).exists()
        assert not type(refresh).objects.filter(pk=refresh.pk, revoked__isnull=True).exists()
        assert AuditLog.objects.get(user=user, action="user.password_reset").context == {
            "actor_user_id": str(active_user.pk)
        }
    other_access.refresh_from_db()
    other_refresh.refresh_from_db()
    other_grant.refresh_from_db()
    assert other_refresh.revoked is None


def test_domain_checks_persisted_actor_and_target(cms, active_user):
    from django.core.exceptions import PermissionDenied

    from identity.admin_services import AccountConflict, change_account_state
    from identity.services import transition_account

    user = target("active")
    transition_account(user, "deletion_requested")
    assert user.status == "active"  # The caller still holds a stale target instance.
    with pytest.raises(AccountConflict, match="account_state_conflict"):
        change_account_state(actor=active_user, user_id=user.pk, action="suspend")
    active_user.groups.clear()
    with pytest.raises(PermissionDenied):
        change_account_state(actor=active_user, user_id=user.pk, action="suspend")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("shared", ["phone", "email"])
def test_concurrent_creates_keep_at_most_one_identity(cms, access_token, shared, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from django.db import close_old_connections, connection

    from identity import admin_services

    token = access_token.token
    barrier = Barrier(2)
    sqlite = connection.vendor == "sqlite"
    rolled_back = Event()
    committed = Event()

    def wait_for_winner(_delay):
        # The native lock error has already rolled back the losing transaction.
        rolled_back.set()
        assert committed.wait(timeout=5)

    if sqlite:
        monkeypatch.setattr(admin_services, "sleep", wait_for_winner)

    def create(index):
        close_old_connections()
        try:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            email = "same@example.com" if shared == "email" else f"same{index}@example.com"
            phone = f"090123456{index}" if shared == "email" else "0901234567"

            def post():
                return client.post(
                    USERS, payload(email=email, login_phone_number=phone), format="json"
                ).status_code

            if not sqlite:
                barrier.wait(timeout=5)
                return post()

            def order_inserts(execute, sql, params, many, context):
                if sql.startswith('INSERT INTO "identity_user"'):
                    # Both contenders hold a SQLite read lock. Let the second
                    # request hit the upgrade failure and release its read before
                    # the first request writes. The retry then sees the winner.
                    barrier.wait(timeout=5)
                    if index == 0:
                        assert rolled_back.wait(timeout=5)
                return execute(sql, params, many, context)

            with connection.execute_wrapper(order_inserts):
                status = post()
            if index == 0:
                committed.set()
            return status
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, range(2))) == [201, 400]
    if sqlite:
        assert rolled_back.is_set()
    assert User.objects.exclude(pk=access_token.user_id).count() == 1
    assert AuditLog.objects.filter(action="user.created").count() == 1


@pytest.mark.parametrize(
    "privilege",
    ["self", "superuser", "staff", "website_admin", "direct_permission", "group_permission"],
)
def test_cms_reset_protects_privileged_targets_and_leaves_credentials_intact(
    cms, active_user, oauth_application, privilege
):
    from django.contrib.auth.models import Permission

    user = active_user if privilege == "self" else target("suspended")
    if privilege in {"superuser", "staff"}:
        field = f"is_{privilege}"
        setattr(user, field, True)
        user.save(update_fields=[field])
    elif privilege == "website_admin":
        user.groups.add(Group.objects.get(name="website_admin"))
    elif privilege in {"direct_permission", "group_permission"}:
        permission = Permission.objects.get(
            content_type__app_label="identity", codename="change_user"
        )
        if privilege == "direct_permission":
            user.user_permissions.add(permission)
        else:
            group = Group.objects.create(name="identity operators")
            group.permissions.add(permission)
            user.groups.add(group)

    access, refresh, grant = credentials(user, oauth_application)
    original_hash = user.password
    response = cms.post(
        f"{USERS}/{user.pk}/reset-password",
        {"password1": PASSWORD, "password2": PASSWORD},
        format="json",
    )

    assert response.status_code == 409
    assert response.json() == {"errors": [{"code": "account_target_protected"}]}
    user.refresh_from_db()
    access.refresh_from_db()
    refresh.refresh_from_db()
    grant.refresh_from_db()
    assert user.password == original_hash
    assert refresh.revoked is None
    assert not AuditLog.objects.filter(user=user, action="user.password_reset").exists()
    detail = cms.get(f"{USERS}/{user.pk}").json()["data"]
    assert "reset-password" not in detail["account_actions"]


@pytest.mark.parametrize("role", ["website_admin", "staff", "superuser"])
@pytest.mark.parametrize(
    ("action", "state"),
    [
        ("suspend", "active"),
        ("reactivate", "suspended"),
        ("reset-password", "active"),
    ],
)
def test_admin_targets_are_read_only(cms, role, action, state):
    user = target(state, **({f"is_{role}": True} if role != "website_admin" else {}))
    if role == "website_admin":
        user.groups.add(Group.objects.get(name="website_admin"))
    original_hash = user.password
    endpoint = f"{USERS}/{user.pk}"
    body = {"password1": PASSWORD, "password2": PASSWORD} if action == "reset-password" else {}
    initial_audits = list(AuditLog.objects.order_by("pk").values())
    initial_events = list(IdentityEvent.objects.order_by("pk").values())
    response = cms.post(f"{endpoint}/{action}", body, format="json")
    assert response.status_code == 409
    assert response.json() == {"errors": [{"code": "account_target_protected"}]}
    user.refresh_from_db()
    assert (user.status, user.password) == (state, original_hash)
    assert list(AuditLog.objects.order_by("pk").values()) == initial_audits
    assert list(IdentityEvent.objects.order_by("pk").values()) == initial_events
    detail = cms.get(endpoint)
    assert detail.status_code == 200
    assert detail.json()["data"]["account_actions"] == []
    assert detail.json()["data"]["status"] == state


@pytest.mark.parametrize(
    ("state", "verified", "actions"),
    [
        ("active", False, ["suspend", "reset-password"]),
        ("suspended", False, ["reactivate", "reset-password"]),
        ("active", True, ["suspend"]),
        ("deletion_requested", False, []),
        ("anonymized", False, []),
    ],
)
def test_detail_reports_account_actions_for_regular_users(cms, state, verified, actions):
    user = target(state, email="capabilities@example.com" if verified else None)
    if verified:
        EmailAddress.objects.create(user=user, email=user.email, verified=True)

    detail = cms.get(f"{USERS}/{user.pk}")
    assert detail.status_code == 200
    assert detail.json()["data"]["account_actions"] == actions


def test_verification_projection_matches_only_the_current_email(cms):
    user = target("active", email="current@example.com")
    EmailAddress.objects.create(user=user, email="previous@example.com", verified=True)
    result = cms.get(USERS, {"search": user.email})
    assert result.status_code == 200
    row = result.json()["data"][0]
    assert row["id"] == str(user.pk)
    assert row["email_verified"] is user.email_verified is False


@pytest.mark.parametrize("read_before_reactivate", [False, True])
def test_suspend_reactivate_never_restores_old_credentials_or_browser_session(
    cms, client, oauth_application, read_before_reactivate
):
    from oauth2_provider.models import AccessToken, Grant

    user = target("active")
    password = user.password
    access, refresh, grant = credentials(user, oauth_application)
    client.force_login(user, backend="identity.backends.CoreAuthenticationBackend")
    assert cms.post(f"{USERS}/{user.pk}/suspend").status_code == 200
    if read_before_reactivate:
        assert client.get("/account").status_code == 302
    assert cms.post(f"{USERS}/{user.pk}/reactivate").status_code == 200
    user.refresh_from_db()
    refresh.refresh_from_db()
    assert user.password == password
    assert user.session_auth_version == 1
    assert refresh.revoked is not None
    assert not AccessToken.objects.filter(pk=access.pk).exists()
    assert not Grant.objects.filter(pk=grant.pk).exists()
    assert client.get("/account").status_code == 302
    assert client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {access.token}").status_code == 401
    assert (
        client.post(
            "/login", {"login": "0912345678", "password": "Previous-password-42!"}
        ).status_code
        == 302
    )
    assert client.get("/account").status_code == 200


def test_retired_activation_endpoint_is_absent(cms):
    user = target()
    assert cms.post(f"{USERS}/{user.pk}/activate").status_code == 404


def test_suspend_revokes_refresh_and_code_exchange_even_after_reactivation(
    cms, client, oauth_application
):
    user = target()
    access, refresh, grant = credentials(user, oauth_application)
    assert cms.post(f"{USERS}/{user.pk}/suspend").status_code == 200
    assert cms.post(f"{USERS}/{user.pk}/reactivate").status_code == 200
    for grant_type, fields in [
        ("refresh_token", {"refresh_token": refresh.token}),
        (
            "authorization_code",
            {
                "code": grant.code,
                "redirect_uri": oauth_application.redirect_uris,
                "code_verifier": "a" * 64,
            },
        ),
    ]:
        response = client.post(
            "/oauth/token",
            {
                "grant_type": grant_type,
                "client_id": oauth_application.client_id,
                "client_secret": "test-forum-secret",
                **fields,
            },
        )
        assert response.status_code == 400


def test_legacy_suspended_credentials_are_revoked_before_reactivation(
    cms, client, active_user, oauth_application
):
    import base64
    import hashlib

    from identity.services import transition_account

    user = target("suspended")  # Legacy state bypasses the new suspension service.
    password = user.password
    session_version = user.session_auth_version
    access, refresh, grant = credentials(user, oauth_application)
    access.scope = "profile email"
    access.save(update_fields=["scope"])
    verifier = "a" * 64
    grant.redirect_uri = oauth_application.redirect_uris
    grant.scope = access.scope
    grant.code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    grant.code_challenge_method = "S256"
    grant.save(update_fields=["redirect_uri", "scope", "code_challenge", "code_challenge_method"])
    assert access.is_valid(scopes=["profile", "email"])
    assert refresh.revoked is None and grant.expires > timezone.now()
    before_events = IdentityEvent.objects.filter(user=user).count()
    before_audits = AuditLog.objects.filter(user=user).count()
    endpoint = f"{USERS}/{user.pk}/reactivate"

    response = cms.post(endpoint)
    assert response.status_code == 200 and response.json()["data"]["status"] == "active"
    user.refresh_from_db()
    refresh.refresh_from_db()
    assert user.password == password and user.session_auth_version == session_version
    assert refresh.revoked is not None
    assert not type(access).objects.filter(pk=access.pk).exists()
    assert not type(grant).objects.filter(pk=grant.pk).exists()
    assert client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {access.token}").status_code == 401
    for grant_type, fields in [
        ("refresh_token", {"refresh_token": refresh.token}),
        (
            "authorization_code",
            {
                "code": grant.code,
                "redirect_uri": oauth_application.redirect_uris,
                "code_verifier": verifier,
            },
        ),
    ]:
        exchanged = client.post(
            "/oauth/token",
            {
                "grant_type": grant_type,
                "client_id": oauth_application.client_id,
                "client_secret": "test-forum-secret",
                **fields,
            },
        )
        assert exchanged.status_code == 400
    assert IdentityEvent.objects.filter(user=user).count() == before_events + 1
    assert IdentityEvent.objects.get(user=user, type="user.activated").payload == {
        "user_id": str(user.pk),
        "status": "active",
    }
    assert AuditLog.objects.filter(user=user).count() == before_audits + 1
    assert AuditLog.objects.get(user=user, action="user.activated").context == {
        "source": "admin",
        "actor_user_id": str(active_user.pk),
    }
    assert (
        client.post(
            "/login", {"login": "0912345678", "password": "Previous-password-42!"}
        ).status_code
        == 302
    )
    assert client.get("/account").status_code == 200
    assert AuditLog.objects.filter(user=user, action="auth.login").count() == 1

    new_access, new_refresh, new_grant = credentials(user, oauth_application, suffix="-new")
    new_access.scope = "profile email"
    new_access.save(update_fields=["scope"])
    before_repeat_audits = list(AuditLog.objects.filter(user=user).order_by("pk").values())
    before_repeat_events = list(IdentityEvent.objects.filter(user=user).order_by("pk").values())
    assert transition_account(user, "active", source="admin", actor=active_user).status == "active"
    assert cms.post(endpoint).status_code == 200
    new_access.refresh_from_db()
    new_refresh.refresh_from_db()
    new_grant.refresh_from_db()
    assert new_refresh.revoked is None
    assert (
        client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {new_access.token}").status_code == 200
    )
    assert (
        list(IdentityEvent.objects.filter(user=user).order_by("pk").values())
        == before_repeat_events
    )
    assert list(AuditLog.objects.filter(user=user).order_by("pk").values()) == before_repeat_audits


@pytest.mark.parametrize("field", INTERNAL_TEXT_FIELDS)
@pytest.mark.parametrize(
    "value", ["", "  Internal delivery instructions\nSecond line  ", "x" * 1000]
)
def test_admin_create_internal_text_is_private_to_authorized_detail(cms, active_user, field, value):
    response = cms.post(USERS, payload(**{field: value}), format="json")
    assert response.status_code == 201
    user = User.objects.get(pk=response.json()["data"]["id"])
    assert getattr(user, field) == value
    assert field not in response.json()["data"]
    assert cms.get(f"{USERS}/{user.pk}").json()["data"][field] == value
    row = next(row for row in cms.get(USERS).json()["data"] if row["id"] == str(user.pk))
    assert field not in row
    audit = AuditLog.objects.get(user=user, action="user.created")
    assert audit.context == {"actor_user_id": str(active_user.pk)}
    suspended = cms.post(f"{USERS}/{user.pk}/suspend", {}, format="json")
    assert suspended.status_code == 200 and field not in suspended.json()["data"]


def test_admin_create_stores_each_internal_text_separately(cms):
    texts = {field: f"Value of {field}" for field in INTERNAL_TEXT_FIELDS}
    response = cms.post(USERS, payload(**texts), format="json")
    assert response.status_code == 201
    data = cms.get(f"{USERS}/{response.json()['data']['id']}").json()["data"]
    assert {field: data[field] for field in INTERNAL_TEXT_FIELDS} == texts


def test_admin_create_without_internal_texts_uses_empty_default(cms):
    response = cms.post(USERS, payload(), format="json")
    assert response.status_code == 201
    user = User.objects.get(pk=response.json()["data"]["id"])
    assert [getattr(user, field) for field in INTERNAL_TEXT_FIELDS] == ["", "", ""]


@pytest.mark.parametrize("field", INTERNAL_TEXT_FIELDS)
@pytest.mark.parametrize("value", ["x" * 1001, None, 123])
def test_admin_create_invalid_internal_text_cannot_leave_partial_user(cms, field, value):
    before = User.objects.count()
    response = cms.post(USERS, payload(**{field: value}), format="json")
    assert response.status_code == 400
    assert User.objects.count() == before


@pytest.mark.parametrize("field", INTERNAL_TEXT_FIELDS)
@pytest.mark.parametrize("action", ["suspend", "reactivate", "reset-password"])
def test_account_actions_reject_unexpected_internal_text(cms, action, field):
    user = target()
    fields = {field: "Do not update"}
    if action == "reset-password":
        fields.update(password1=PASSWORD, password2=PASSWORD)
    response = cms.post(f"{USERS}/{user.pk}/{action}", fields, format="json")
    assert response.status_code == 400
    user.refresh_from_db()
    assert getattr(user, field) == ""


def test_admin_create_preserves_existing_browser_session(cms, active_user):
    cms.force_login(active_user)
    response = cms.post(USERS, payload(note="Internal"), format="json")
    assert response.status_code == 201
    assert cms.session["_auth_user_id"] == str(active_user.pk)
    assert cms.session["_auth_user_id"] != response.json()["data"]["id"]


@pytest.mark.parametrize("field", INTERNAL_TEXT_FIELDS)
def test_internal_text_is_unavailable_to_unauthorized_detail(client, field):
    user = target(**{field: "Private administrative information"})
    response = client.get(f"{USERS}/{user.pk}")
    assert response.status_code in {401, 403}
    assert b"Private administrative information" not in response.content


def internal_text_update(user, **changes):
    current = {field: getattr(user, field) for field in INTERNAL_TEXT_FIELDS}
    return {
        **current,
        **changes,
        **{f"expected_{field}": value for field, value in current.items()},
    }


def stored_internal_texts(user):
    user.refresh_from_db()
    return {field: getattr(user, field) for field in INTERNAL_TEXT_FIELDS}


@pytest.mark.parametrize("status", ["active", "suspended"])
def test_admin_updates_internal_texts(cms, active_user, status):
    user = target(status, note="Old note", sales_rep="Old rep")
    texts = {"note": "", "sales_rep": "  New rep\nHanoi ", "customer_support": "x" * 1000}
    events = IdentityEvent.objects.filter(user=user).count()
    response = cms.put(
        f"{USERS}/{user.pk}/internal-texts", internal_text_update(user, **texts), format="json"
    )
    assert response.status_code == 200
    assert response.json() == {"data": texts}
    assert response["Cache-Control"] == "private, no-store"
    assert stored_internal_texts(user) == texts
    detail = cms.get(f"{USERS}/{user.pk}").json()["data"]
    assert {field: detail[field] for field in INTERNAL_TEXT_FIELDS} == texts
    assert detail["can_edit_internal_texts"] is True
    audit = AuditLog.objects.get(user=user, action="user.internal_texts_updated")
    assert audit.context == {"actor_user_id": str(active_user.pk)}
    assert IdentityEvent.objects.filter(user=user).count() == events


def test_admin_internal_text_update_replays_without_a_second_write(cms):
    user = target()
    body = internal_text_update(user, sales_rep="Lan")
    for _ in range(2):
        response = cms.put(f"{USERS}/{user.pk}/internal-texts", body, format="json")
        assert response.status_code == 200
    assert AuditLog.objects.filter(user=user, action="user.internal_texts_updated").count() == 1


def test_admin_internal_text_update_rejects_a_stale_draft(cms):
    user = target()
    stale = internal_text_update(user, note="Mine")
    User.objects.filter(pk=user.pk).update(sales_rep="Someone else")
    response = cms.put(f"{USERS}/{user.pk}/internal-texts", stale, format="json")
    assert response.status_code == 409
    assert response.json() == {"errors": [{"code": "internal_texts_changed"}]}
    assert stored_internal_texts(user) == {
        "note": "",
        "sales_rep": "Someone else",
        "customer_support": "",
    }


@pytest.mark.parametrize(
    "change",
    [
        {"note": "x" * 1001},
        {"sales_rep": None},
        {"customer_support": 123},
        {"name": "Other"},
        {"expected_note": None},
    ],
)
def test_admin_internal_text_update_rejects_invalid_input(cms, change):
    user = target()
    body = {**internal_text_update(user, note="Valid"), **change}
    response = cms.put(f"{USERS}/{user.pk}/internal-texts", body, format="json")
    assert response.status_code == 400
    assert stored_internal_texts(user) == dict.fromkeys(INTERNAL_TEXT_FIELDS, "")


@pytest.mark.parametrize("missing", ["note", "expected_sales_rep"])
def test_admin_internal_text_update_requires_every_field(cms, missing):
    user = target()
    body = internal_text_update(user, note="Valid")
    del body[missing]
    response = cms.put(f"{USERS}/{user.pk}/internal-texts", body, format="json")
    assert response.status_code == 400


@pytest.mark.parametrize("kind", ["self", "staff", "admin", "anonymized", "deletion_requested"])
def test_admin_internal_texts_are_read_only_for_protected_accounts(cms, active_user, kind):
    if kind == "self":
        user = active_user
    elif kind == "admin":
        user = target()
        user.groups.add(Group.objects.get(name="website_admin"))
    elif kind == "staff":
        user = target(is_staff=True)
    else:
        user = target(kind)
    assert cms.get(f"{USERS}/{user.pk}").json()["data"]["can_edit_internal_texts"] is False
    response = cms.put(
        f"{USERS}/{user.pk}/internal-texts",
        internal_text_update(user, note="Changed"),
        format="json",
    )
    assert response.status_code == 409
    assert response.json() == {"errors": [{"code": "account_target_protected"}]}
    assert stored_internal_texts(user)["note"] == ""


def test_admin_internal_text_update_requires_authorization(client):
    user = target()
    response = client.put(
        f"{USERS}/{user.pk}/internal-texts",
        internal_text_update(user, note="Changed"),
        content_type="application/json",
    )
    assert response.status_code in {401, 403}
    assert stored_internal_texts(user)["note"] == ""


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({}, ["Binh", "Cuc", "An"]),
        ({"sort": "created_asc"}, ["An", "Cuc", "Binh"]),
        ({"sort": "name_asc"}, ["An", "Binh", "Cuc"]),
        ({"sort": "name_desc", "include_csa": "true"}, ["Cuc", "Binh", "An"]),
    ],
)
def test_admin_users_sort_before_pagination(cms, query, expected):
    now = timezone.now()
    for name, joined_days_ago in (("An", 3), ("Binh", 1), ("Cuc", 2)):
        User.objects.create_user(
            f"{name.lower()}@example.com",
            name=name,
            date_joined=now - timezone.timedelta(days=joined_days_ago),
        )
    response = cms.get(USERS, {"search": "@example.com", **query})
    assert response.status_code == 200, response.json()
    assert [row["name"] for row in response.json()["data"] if row["name"] in expected] == expected


def test_admin_users_reject_unknown_sort(cms):
    assert cms.get(USERS, {"sort": "email_asc"}).status_code == 400
