import importlib
import re
from urllib.parse import parse_qs, urlparse

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken
from rest_framework.test import APIClient

from identity.models import AccountStatus, User
from identity.signup import SIGNUP_REFERRAL_SESSION_KEY
from members.models import MemberProfile
from memberships.models import Membership, MembershipPackage, MembershipPackagePriceOption
from referrals.models import PointTransaction, Referral, ReferralAccount
from referrals.services import (
    InvalidPointTransaction,
    ReferralAlreadyAssigned,
    ReferralCodeInvalid,
    SelfReferral,
    assign_referrer,
    create_point_transaction,
    point_balance,
)


def create_active_user(email, name="Member", phone=""):
    user = User.objects.create_user(
        email=email,
        name=name,
        password="StrongPassword12",
        status=AccountStatus.ACTIVE,
    )
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
    if phone:
        MemberProfile.objects.create(user=user, phone_number=phone)
    return user


def bearer_client(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
    return client


def start_referral_signup(client, code):
    response = client.get(
        "/oauth/authorize",
        {
            "client_id": "public-client",
            "response_type": "code",
            "screen_hint": "signup",
            "referral_code": code,
        },
    )
    assert response.status_code == 302
    return parse_qs(urlparse(response.url).query)["next"][0]


@pytest.fixture
def admin_api(active_user, access_token):
    group, _created = Group.objects.get_or_create(name="website_admin")
    active_user.groups.add(group)
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    return bearer_client(access_token)


@pytest.mark.django_db
def test_new_users_receive_unique_referral_codes():
    first = create_active_user("first@example.com")
    second = create_active_user("second@example.com")

    assert len(first.referral_account.code) == 10
    assert first.referral_account.code != second.referral_account.code


@pytest.mark.django_db
def test_backfill_allocates_code_for_existing_user():
    user = create_active_user("legacy@example.com")
    ReferralAccount.objects.filter(user=user).delete()
    migration = importlib.import_module("referrals.migrations.0001_initial")

    migration.backfill_referral_accounts(apps, None)

    assert ReferralAccount.objects.filter(user=user, code__isnull=False).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("signup_path", ["/register", reverse("account_signup")])
def test_regular_signup_does_not_render_referral_field(client, signup_path):
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "vi"
    response = client.get(signup_path, {"referral_code": "NFV2345678"})
    assert response.status_code == 200
    html = response.content.decode()
    assert 'name="referral_code"' not in html
    assert "<details" not in html
    assert "Mã giới thiệu" not in html


@pytest.mark.django_db
@pytest.mark.parametrize("signup_path", ["/register", reverse("account_signup")])
@pytest.mark.parametrize("code_kind", ["missing", "existing", "invalid", "too_long"])
def test_regular_signup_ignores_referral_without_invitation_session(client, signup_path, code_kind):
    referrer = create_active_user("referrer@example.com")
    code = referrer.referral_account.code
    payload = {
        "phone": "0901234567",
        "name": "New Member",
        "email": "new@example.com",
        "password1": "StrongPassword12",
        "password2": "StrongPassword12",
        "next": f"/oauth/authorize?screen_hint=signup&referral_code={code}",
    }
    if code_kind != "missing":
        payload["referral_code"] = {
            "existing": code,
            "invalid": "NOT-A-CODE",
            "too_long": "X" * 50,
        }[code_kind]
    response = client.post(
        f"{signup_path}?referral_code={code}",
        payload,
    )
    assert response.status_code == 302
    user = User.objects.get(email=payload["email"])
    assert not Referral.objects.filter(referee=user).exists()
    assert SIGNUP_REFERRAL_SESSION_KEY not in client.session


@pytest.mark.django_db
@pytest.mark.parametrize("signup_path", ["/register", reverse("account_signup")])
@pytest.mark.parametrize(
    ("language", "expected_help"),
    [
        (
            "en",
            "This referral code was applied from your invitation link and cannot be changed.",
        ),
        (
            "vi",
            "Mã giới thiệu này được áp dụng từ liên kết mời của bạn và không thể thay đổi.",
        ),
    ],
)
def test_locked_signup_referral_is_prefilled_readonly_on_both_routes(
    client, signup_path, language, expected_help
):
    referrer = create_active_user("locked-form-referrer@example.com")
    continuation = start_referral_signup(client, referrer.referral_account.code)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language

    response = client.get(signup_path, {"next": continuation})
    field = response.context["form"].fields["referral_code"]

    assert response.status_code == 200
    assert response.context["form"]["referral_code"].value() == referrer.referral_account.code
    assert field.widget.attrs["readonly"] is True
    assert str(field.help_text) == expected_help
    html = response.content.decode()
    assert expected_help in html
    field_html = re.search(r'<input\b[^>]*\bname="referral_code"[^>]*>', html)
    assert field_html
    assert 'type="text"' in field_html[0] and "readonly" in field_html[0]
    assert f'value="{referrer.referral_account.code}"' in field_html[0]


@pytest.mark.django_db
def test_locked_signup_uses_session_code_over_forged_post_and_clears_session(client):
    session_referrer = create_active_user("session-referrer@example.com")
    forged_referrer = create_active_user("forged-referrer@example.com")
    continuation = start_referral_signup(client, session_referrer.referral_account.code)

    payload = {
        "phone": "0901234567",
        "name": "Locked Referral Member",
        "email": "locked-referee@example.com",
        "password1": "StrongPassword12",
        "password2": "StrongPassword12",
        "referral_code": forged_referrer.referral_account.code,
        "next": continuation,
    }
    invalid = client.post("/register", {**payload, "phone": ""})
    assert invalid.status_code == 200
    assert "phone" in invalid.context["form"].errors
    field_html = re.search(rb'<input\b[^>]*\bname="referral_code"[^>]*>', invalid.content)
    assert field_html and b"readonly" in field_html[0]
    assert f'value="{session_referrer.referral_account.code}"'.encode() in field_html[0]
    assert client.session[SIGNUP_REFERRAL_SESSION_KEY] == session_referrer.referral_account.code

    response = client.post("/register", payload)

    assert response.status_code == 302
    referral = Referral.objects.get(referee__email="locked-referee@example.com")
    assert referral.referrer == session_referrer
    assert SIGNUP_REFERRAL_SESSION_KEY not in client.session


@pytest.mark.django_db
def test_locked_signup_keeps_session_and_does_not_create_user_when_code_is_gone(client):
    referrer = create_active_user("removed-referrer@example.com")
    code = referrer.referral_account.code
    continuation = start_referral_signup(client, code)
    ReferralAccount.objects.filter(user=referrer).delete()

    response = client.post(
        reverse("account_signup"),
        {
            "phone": "0901234567",
            "name": "Invalid Locked Referral",
            "email": "invalid-locked-referee@example.com",
            "password1": "StrongPassword12",
            "password2": "StrongPassword12",
            "referral_code": "NFV2345678",
            "next": continuation,
        },
    )

    assert response.status_code == 200
    assert not User.objects.filter(email="invalid-locked-referee@example.com").exists()
    assert SIGNUP_REFERRAL_SESSION_KEY in client.session
    assert response.context["form"].errors["referral_code"] == ["Hãy nhập mã giới thiệu hợp lệ."]


@pytest.mark.django_db
@pytest.mark.parametrize("signup_path", ["/register", reverse("account_signup")])
def test_generic_signup_clears_abandoned_referral_session(client, signup_path):
    referrer = create_active_user("abandoned-referrer@example.com")
    start_referral_signup(client, referrer.referral_account.code)
    assert SIGNUP_REFERRAL_SESSION_KEY in client.session

    response = client.get(signup_path)

    assert response.status_code == 200
    assert SIGNUP_REFERRAL_SESSION_KEY not in client.session
    assert b'name="referral_code"' not in response.content


@pytest.mark.django_db
def test_delayed_assignment_rejects_invalid_self_and_second_codes():
    first = create_active_user("first@example.com")
    second = create_active_user("second@example.com")
    referee = create_active_user("referee@example.com")

    with pytest.raises(ReferralCodeInvalid):
        assign_referrer(referee=referee, code="INVALID")
    assert not Referral.objects.filter(referee=referee).exists()
    with pytest.raises(SelfReferral):
        assign_referrer(referee=referee, code=referee.referral_account.code)

    relation = assign_referrer(referee=referee, code=first.referral_account.code)
    assert relation.referrer == first
    with pytest.raises(ReferralAlreadyAssigned):
        assign_referrer(referee=referee, code=second.referral_account.code)
    assert Referral.objects.get(referee=referee).referrer == first


@pytest.mark.django_db
def test_self_service_is_isolated_and_invitees_do_not_leak_private_data(
    access_token, active_user, oauth_application
):
    invitee = create_active_user("private@example.com", "Safe Name", "+84 900 000 000")
    assign_referrer(referee=invitee, code=active_user.referral_account.code)
    other = create_active_user("other@example.com")
    other_token = AccessToken.objects.create(
        user=other,
        application=oauth_application,
        token="other-user-token",
        expires=timezone.now() + timezone.timedelta(hours=1),
        scope="profile email",
    )

    response = bearer_client(access_token).get("/api/v1/referrals/invited-users")
    body = response.json()
    assert response.status_code == 200
    assert body["meta"]["page_size"] == 30
    assert body["data"][0]["name"] == "Safe Name"
    assert "email" not in body["data"][0]
    assert "phone" not in body["data"][0]
    assert bearer_client(other_token).get("/api/v1/referrals/invited-users").json()["data"] == []


@pytest.mark.django_db
def test_self_service_submit_code_and_pagination(access_token, active_user):
    referrer = create_active_user("referrer@example.com", "Referrer")
    client = bearer_client(access_token)

    invalid = client.post("/api/v1/referrals/submit-code", {"code": "INVALID"}, format="json")
    assert invalid.status_code == 400
    assert client.get("/api/v1/referrals/account").json()["data"]["can_submit_referral_code"]

    success = client.post(
        "/api/v1/referrals/submit-code",
        {"code": referrer.referral_account.code},
        format="json",
    )
    assert success.status_code == 200
    assert success.json()["data"]["referrer"]["name"] == "Referrer"
    assert success["Cache-Control"] == "private, no-store"


@pytest.mark.django_db
def test_self_service_requires_bearer_token_and_profile_email_scopes(
    client, active_user, oauth_application
):
    assert client.get("/api/v1/referrals/account").status_code == 401
    token = AccessToken.objects.create(
        user=active_user,
        application=oauth_application,
        token="profile-only-referral-token",
        expires=timezone.now() + timezone.timedelta(hours=1),
        scope="profile",
    )
    assert bearer_client(token).get("/api/v1/referrals/account").status_code == 403


@pytest.mark.django_db
def test_points_start_at_zero_credit_and_debit(active_user):
    actor = create_active_user("admin@example.com")
    assert point_balance(active_user) == 0

    _credit, balance = create_point_transaction(
        user=active_user,
        actor=actor,
        direction="credit",
        amount=100,
        message="Giới thiệu thành công",
    )
    assert balance == 100
    debit, balance = create_point_transaction(
        user=active_user,
        actor=actor,
        direction="debit",
        amount=100,
        message="Đổi rau củ theo mùa",
    )
    assert debit.message == "Đổi rau củ theo mùa"
    assert balance == 0
    assert point_balance(active_user) == 0


@pytest.mark.django_db
def test_debit_at_zero_or_over_balance_is_rejected(active_user):
    actor = create_active_user("admin@example.com")
    with pytest.raises(InvalidPointTransaction, match="Insufficient"):
        create_point_transaction(
            user=active_user,
            actor=actor,
            direction="debit",
            amount=100,
            message="Đổi rau củ theo mùa",
        )
    assert not PointTransaction.objects.filter(user=active_user).exists()

    create_point_transaction(
        user=active_user,
        actor=actor,
        direction="credit",
        amount=50,
        message="Thưởng giới thiệu",
    )
    with pytest.raises(InvalidPointTransaction, match="Insufficient"):
        create_point_transaction(
            user=active_user,
            actor=actor,
            direction="debit",
            amount=100,
            message="Đổi rau củ theo mùa",
        )
    assert point_balance(active_user) == 50


@pytest.mark.django_db
def test_point_transaction_requires_message(active_user):
    actor = create_active_user("admin@example.com")
    with pytest.raises(InvalidPointTransaction, match="Message"):
        create_point_transaction(
            user=active_user,
            actor=actor,
            direction="credit",
            amount=25,
            message=" ",
        )


@pytest.mark.django_db
def test_admin_authorization_search_pagination_detail_and_point_creation(admin_api):
    target = create_active_user("search-target@example.com", "Target", "+84 912 345 678")
    profile = target.member_profile
    profile.province_code = "01"
    profile.ward_code = "00004"
    profile.address = "No. 12"
    profile.save(update_fields=["province_code", "ward_code", "address"])
    package = MembershipPackage.objects.create(name="History", quota_policy="expire")
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=1, monthly_price_vnd=100_000
    )
    Membership.objects.create(
        user=target,
        package=package,
        price_option=option,
        package_name_snapshot=package.name,
        monthly_price_vnd_snapshot=100_000,
        total_price_vnd_snapshot=100_000,
        duration_months_snapshot=1,
        quota_policy_snapshot="expire",
        farmbrite_order_reference="REFERRAL-HISTORY",
        farmbrite_order_reference_key="referral-history",
        start_date="2020-01-01",
        end_date="2020-02-01",
        status="ended",
        current_slot=None,
    )
    for index in range(31):
        create_active_user(f"page-{index:02d}@example.com")

    searched = admin_api.get("/api/v1/admin/users", {"search": "912345", "page": 1})
    assert searched.status_code == 200
    assert searched.json()["data"][0]["id"] == str(target.pk)
    summary = searched.json()["data"][0]
    assert summary["province_code"] == "01"
    assert summary["ward_code"] == "00004"
    assert summary["address"] == "No. 12"
    assert summary["has_csa_membership"] is True
    assert searched.json()["meta"]["page_size"] == 30
    assert admin_api.get("/api/v1/admin/users?page=2").json()["data"]

    detail = admin_api.get(f"/api/v1/admin/users/{target.pk}").json()["data"]
    assert detail["source"] == "organic"
    assert detail["points_balance"] == 0
    assert detail["province_code"] == "01"
    assert detail["ward_code"] == "00004"
    assert detail["address"] == "No. 12"
    assert detail["has_csa_membership"] is True
    assert "password" not in detail

    created = admin_api.post(
        f"/api/v1/admin/users/{target.pk}/points",
        {"direction": "credit", "amount": 50, "message": "Thưởng giới thiệu"},
        format="json",
    )
    assert created.status_code == 201
    assert created.json()["data"]["balance"] == 50
    history = admin_api.get(f"/api/v1/admin/users/{target.pk}/points").json()
    assert history["meta"]["can_adjust_points"] is True
    assert history["meta"]["balance"] == 50
    too_large = admin_api.post(
        f"/api/v1/admin/users/{target.pk}/points",
        {
            "direction": "debit",
            "amount": 100,
            "message": "Đổi rau củ theo mùa",
        },
        format="json",
    )
    assert too_large.status_code == 400
    debit = admin_api.post(
        f"/api/v1/admin/users/{target.pk}/points",
        {"direction": "debit", "amount": 20, "message": "Đổi rau củ theo mùa"},
        format="json",
    )
    assert debit.status_code == 201, debit.data
    assert debit.json()["data"]["balance"] == 30
    listed = admin_api.get("/api/v1/admin/users", {"search": "912345"})
    assert listed.status_code == 200, listed.data
    assert listed.json()["data"][0]["points_balance"] == 30


@pytest.mark.django_db
@pytest.mark.parametrize("protected_as", ["self", "staff", "superuser", "website_admin"])
def test_admin_point_history_is_read_only_for_protected_targets(
    admin_api, active_user, protected_as
):
    target = active_user
    if protected_as != "self":
        target = create_active_user("protected@example.com")
        if protected_as == "website_admin":
            target.groups.add(Group.objects.get(name="website_admin"))
        else:
            field = f"is_{protected_as}"
            setattr(target, field, True)
            target.save(update_fields=[field])
    existing, _ = create_point_transaction(
        user=target, actor=active_user, direction="credit", amount=25, message="Existing points"
    )
    url = f"/api/v1/admin/users/{target.pk}/points"
    rejected = admin_api.post(
        url, {"direction": "debit", "amount": 10, "message": "Adjust points"}, format="json"
    )
    assert rejected.status_code == 409
    assert rejected.json()["errors"][0]["code"] == "account_target_protected"
    assert point_balance(target) == 25
    assert PointTransaction.objects.filter(user=target).count() == 1

    history = admin_api.get(url)
    assert history.status_code == 200
    assert history.json()["meta"]["can_adjust_points"] is False
    assert history.json()["meta"]["balance"] == 25
    assert [item["id"] for item in history.json()["data"]] == [str(existing.pk)]


@pytest.mark.django_db
def test_admin_point_write_locks_the_ledger_account_before_the_target_user(admin_api, monkeypatch):
    target = create_active_user("point-target@example.com")
    locking_queries = []

    def capture(execute, sql, params, many, context):
        if "FOR UPDATE" in sql:
            locking_queries.append(sql)
            if connection.vendor == "sqlite":
                sql = sql.replace(" FOR UPDATE", "")
        return execute(sql, params, many, context)

    monkeypatch.setattr(connection.features, "has_select_for_update", True)
    with connection.execute_wrapper(capture):
        response = admin_api.post(
            f"/api/v1/admin/users/{target.pk}/points",
            {"direction": "credit", "amount": 20, "message": "Adjust points"},
            format="json",
        )

    assert response.status_code == 201
    assert ReferralAccount._meta.db_table in locking_queries[0]
    assert User._meta.db_table in locking_queries[1]


@pytest.mark.django_db
def test_admin_endpoints_require_scope_and_group(access_token):
    client = bearer_client(access_token)
    assert client.get("/api/v1/admin/users").status_code == 403


@pytest.mark.django_db
def test_referral_and_admin_user_projections_accept_user_without_email(admin_api, access_token):
    owner = access_token.user
    invitee = User.objects.create_user(
        login_phone_number="0912345678",
        name="Phone-only referral",
        status=AccountStatus.ACTIVE,
    )
    assign_referrer(referee=invitee, code=owner.referral_account.code)
    invitee_token = AccessToken.objects.create(
        user=invitee,
        application=access_token.application,
        token="phone-only-referral-fixture",
        scope="profile email",
        expires=timezone.now() + timezone.timedelta(hours=1),
    )

    referral_account = bearer_client(invitee_token).get("/api/v1/referrals/account")
    assert referral_account.status_code == 200
    assert referral_account.json()["data"]["referrer"]["id"] == str(owner.pk)

    public_invitees = admin_api.get("/api/v1/referrals/invited-users").json()["data"]
    assert public_invitees[0]["id"] == str(invitee.pk)
    assert {"email", "phone", "login_phone_number"}.isdisjoint(public_invitees[0])

    listed = admin_api.get("/api/v1/admin/users", {"search": "0912345678"}).json()["data"]
    detail = admin_api.get(f"/api/v1/admin/users/{invitee.pk}").json()["data"]
    for row in (listed[0], detail):
        assert row["id"] == str(invitee.pk)
        assert row["email"] is None and row["email_verified"] is False
        assert row["phone"] == row["login_phone_number"] == "+84912345678"


@pytest.mark.django_db
def test_manual_point_adjustment_confirms_key_without_reapplying_and_rechecks_permissions(
    admin_api, active_user
):
    import uuid

    target = create_active_user("adjustment-target@example.com")
    url = f"/api/v1/admin/users/{target.pk}/points"
    payload = {
        "direction": "credit",
        "amount": 25,
        "message": "Test adjustment",
        "idempotency_key": str(uuid.uuid4()),
    }
    created = admin_api.post(url, payload, format="json")
    assert created.status_code == 201
    txn = created.json()["data"]["transaction"]
    receipt = {
        "action": "adjust_points",
        "user_id": str(target.pk),
        "transaction_id": txn["id"],
        "idempotency_key": payload["idempotency_key"],
    }
    assert created.json()["meta"] == {"idempotent_replay": False, "action_receipt": receipt}
    create_point_transaction(
        user=target, actor=active_user, direction="debit", amount=15, message="Another adjustment"
    )
    replay = admin_api.post(url, payload, format="json")
    assert replay.status_code == 200
    assert replay.json() == {
        "data": {"transaction": txn, "balance": 10},
        "meta": {"idempotent_replay": True, "action_receipt": receipt},
    }
    conflict = admin_api.post(url, {**payload, "amount": 26}, format="json")
    assert conflict.status_code == 409
    assert conflict.json()["errors"][0]["code"] == "idempotency_conflict"
    target.groups.add(Group.objects.get(name="website_admin"))
    protected = admin_api.post(url, payload, format="json")
    assert protected.status_code == 409
    assert protected.json()["errors"][0]["code"] == "account_target_protected"
    active_user.groups.clear()
    assert admin_api.post(url, payload, format="json").status_code == 403
    assert PointTransaction.objects.filter(user=target).count() == 2
    assert point_balance(target) == 10
