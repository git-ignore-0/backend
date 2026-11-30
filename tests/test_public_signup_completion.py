"""Public OAuth signup uses native allauth completion only for a new identity."""

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from allauth.account import signals
from allauth.account.models import EmailAddress
from django.contrib.auth import HASH_SESSION_KEY
from django.db import IntegrityError
from django.urls import reverse
from oauth2_provider.models import AccessToken, Grant

from identity.forms import PASSWORD_LOGIN_SESSION_KEY, CoreSignupForm
from identity.models import IdentityEvent, User
from referrals.models import Referral
from tests.test_oauth_contract import authorization_request, exchange

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_auth_rate_limits")]
PASSWORD = "StrongPassword12"


@pytest.fixture
def public_application(oauth_application, settings):
    settings.PUBLIC_SITE_ORIGINS = ("https://public.example.com",)
    oauth_application.name = "Public website"
    oauth_application.redirect_uris = "https://public.example.com/api/auth/callback"
    oauth_application.save(update_fields=["name", "redirect_uris"])
    return oauth_application


def continuation(application, **overrides):
    return (
        reverse("authorize")
        + "?"
        + urlencode(
            {
                **authorization_request(application),
                "redirect_uri": application.redirect_uris.split()[0],
                "state": "original-state",
                "screen_hint": "signup",
                **overrides,
            }
        )
    )


def signup(**overrides):
    return {
        "phone": "0901234567",
        "name": "New gardener",
        "email": "",
        "password1": PASSWORD,
        "password2": PASSWORD,
        **overrides,
    }


@pytest.mark.parametrize("email", ["", "new@example.com"])
def test_public_signup_logs_in_new_identity_and_preserves_oauth_once(
    client, public_application, mailoutbox, email, settings
):
    signed_up, logged_in = [], []

    def on_signup(sender, user, **kwargs):
        signed_up.append(user.pk)

    def on_login(sender, user, **kwargs):
        logged_in.append(user.pk)

    signals.user_signed_up.connect(on_signup, weak=False)
    signals.user_logged_in.connect(on_login, weak=False)
    try:
        old_session = client.session
        old_session["pre_signup_marker"] = "kept"
        old_session.save()
        client.cookies[settings.SESSION_COOKIE_NAME] = old_session.session_key
        next_url = continuation(public_application)
        response = client.post(
            "/register", signup(email=email, next=next_url, note="private input")
        )
        user = User.objects.get(login_phone_number="+84901234567")
        assert response.status_code == 302
        assert urlsplit(response.url).path == reverse("authorize")
        query = parse_qs(urlsplit(response.url).query)
        original = parse_qs(urlsplit(next_url).query)
        assert query == {key: value for key, value in original.items() if key != "screen_hint"}
        assert client.session["_auth_user_id"] == str(user.pk)
        assert client.session[HASH_SESSION_KEY] == user.get_session_auth_hash()
        assert client.session.session_key != old_session.session_key
        assert client.session["pre_signup_marker"] == "kept"
        assert PASSWORD_LOGIN_SESSION_KEY not in client.session
        assert "nfv_login_next" not in client.session
        assert user.note == ""
        assert signed_up == logged_in == [user.pk]
        assert IdentityEvent.objects.filter(user=user, type="user.activated").count() == 1
        assert len(mailoutbox) == bool(email)
        if email:
            assert not EmailAddress.objects.get(user=user).verified
            assert user.email_verification_attempted_at is not None
        resumed = client.get(response.url)
        assert resumed.status_code == 200
        assert "oauth2_provider/signup_account_conflict.html" not in [
            template.name for template in resumed.templates
        ]
        assert "You can sign in to continue." not in resumed.content.decode()
        authorization_data = {key: values[0] for key, values in query.items()}
        authorized = client.post(reverse("authorize"), {**authorization_data, "allow": "Authorize"})
        assert authorized.status_code == 302
        callback = urlsplit(authorized.url)
        assert (callback.scheme, callback.netloc, callback.path) == (
            "https",
            "public.example.com",
            "/api/auth/callback",
        )
        callback_query = parse_qs(callback.query)
        assert callback_query["state"] == ["original-state"]
        code = callback_query["code"][0]
        grant = Grant.objects.get(code=code, application=public_application)
        assert grant.user_id == user.pk
        assert user.pk != public_application.user_id
        rejected = exchange(client, public_application, code, code_verifier="b" * 64)
        assert rejected.status_code == 400
        assert rejected.json()["error"] == "invalid_grant"
        assert not AccessToken.objects.filter(user=user).exists()
        token_response = exchange(client, public_application, code)
        assert token_response.status_code == 200
        tokens = token_response.json()
        assert set(tokens["scope"].split()) == {"profile", "email"}
        token = AccessToken.objects.get(token=tokens["access_token"])
        assert token.user_id == user.pk
        assert token.application_id == public_application.pk
        assert client.get("/api/v1/me").status_code == 401
        profile = client.get("/api/v1/me", HTTP_AUTHORIZATION=f"Bearer {tokens['access_token']}")
        assert profile.status_code == 200
        assert profile.json()["data"] == {
            "sub": str(user.pk),
            "name": user.name,
            "email": email or None,
            "email_verified": False,
            "login_phone_number": "+84901234567",
            "locale": user.locale,
            "status": "active",
            "roles": [],
            "phone_number": "+84901234567",
            "date_of_birth": None,
        }
        assert client.session["_auth_user_id"] == str(user.pk)
        assert PASSWORD_LOGIN_SESSION_KEY not in client.session
        assert signed_up == logged_in == [user.pk]
    finally:
        signals.user_signed_up.disconnect(on_signup)
        signals.user_logged_in.disconnect(on_login)


@pytest.mark.parametrize(
    "changes",
    [
        {"client_id": "unknown"},
        {"redirect_uri": "https://attacker.example/api/auth/callback"},
        {"scope": "profile"},
        {"scope": "profile email content:manage"},
        {"scope": "profile email unknown"},
        {"code_challenge": ""},
        {"code_challenge_method": "plain"},
        {"response_type": "token"},
    ],
)
def test_untrusted_or_invalid_oauth_signup_never_autologs_in(client, public_application, changes):
    response = client.post("/register", signup(next=continuation(public_application, **changes)))
    assert response.status_code == 302
    assert urlsplit(response.url).path == reverse("account_login")
    assert "_auth_user_id" not in client.session


@pytest.mark.parametrize(
    "callbacks",
    [
        "https://admin.example.com/api/auth/callback",
        "https://forum.example.com/auth/nfv",
        "https://public.example.com/api/auth/callback https://admin.example.com/api/auth/callback",
    ],
)
def test_other_applications_do_not_gain_public_signup_login(client, public_application, callbacks):
    public_application.redirect_uris = callbacks
    public_application.save(update_fields=["redirect_uris"])
    response = client.post("/register", signup(next=continuation(public_application)))
    assert urlsplit(response.url).path == reverse("account_login")
    assert "_auth_user_id" not in client.session


@pytest.mark.parametrize(
    "next_url", ["", "//attacker.example/", "https://attacker.example/", "/account"]
)
def test_direct_core_signup_retains_login_requirement(client, next_url):
    response = client.post("/register", signup(next=next_url))
    assert urlsplit(response.url).path == reverse("account_login")
    assert "_auth_user_id" not in client.session


@pytest.mark.parametrize("duplicate", ["phone", "email"])
def test_public_duplicate_signup_does_not_login_existing_identity(
    client, public_application, duplicate, mailoutbox
):
    existing = User.objects.create_user(
        name="Existing", login_phone_number="0901234567", email="used@example.com"
    )
    fields = (
        {"email": "other@example.com"}
        if duplicate == "phone"
        else {"phone": "0912345678", "email": "used@example.com"}
    )
    response = client.post("/register", signup(next=continuation(public_application), **fields))
    assert urlsplit(response.url).path == reverse("account_login")
    assert "_auth_user_id" not in client.session
    assert User.objects.filter(login_phone_number=existing.login_phone_number).count() == 1
    assert not mailoutbox


@pytest.mark.parametrize("duplicate", [True, False])
def test_public_creation_write_failure_never_logs_in_a_rolled_back_user(
    client, public_application, monkeypatch, mailoutbox, duplicate
):
    original_clean = CoreSignupForm.clean
    original_save = CoreSignupForm.save
    if duplicate:
        User.objects.create_user(name="Existing", login_phone_number="0901234567")

        def clean_without_preflight_match(form):
            result = original_clean(form)
            form.account_already_exists = False
            return result

        monkeypatch.setattr(CoreSignupForm, "clean", clean_without_preflight_match)
    else:

        def fail_after_creation(form, request):
            original_save(form, request)
            raise IntegrityError("unrelated failure after creation")

        monkeypatch.setattr(CoreSignupForm, "save", fail_after_creation)
        client.raise_request_exception = False
    response = client.post("/register", signup(next=continuation(public_application)))
    assert response.status_code == (302 if duplicate else 500)
    assert "_auth_user_id" not in client.session
    assert not mailoutbox
    assert User.objects.filter(login_phone_number="+84901234567").count() == int(duplicate)


def test_public_signup_keeps_referral_attribution_exactly_once(client, public_application):
    referrer = User.objects.create_user(name="Referrer", email="referrer@example.com")
    code = referrer.referral_account.code
    invite = client.get(continuation(public_application, referral_code=code))
    next_url = parse_qs(urlsplit(invite.url).query)["next"][0]
    response = client.post("/register", signup(next=next_url, referral_code="TAMPERED1234"))
    user = User.objects.get(login_phone_number="+84901234567")
    assert client.session["_auth_user_id"] == str(user.pk)
    assert Referral.objects.filter(referrer=referrer, referee=user).count() == 1
    assert "referral_code" not in parse_qs(urlsplit(response.url).query)
    assert "identity_signup_referral_code" not in client.session


def test_signup_login_requires_password_again_for_sensitive_email_completion(
    client, public_application
):
    response = client.post("/register", signup(next=continuation(public_application)))
    assert response.status_code == 302
    user = User.objects.get(login_phone_number="+84901234567")
    denied = client.post(reverse("account_email_add"), {"email": "new@example.com"})
    assert denied.status_code == 200
    assert "current_password" in denied.context["email_form"].errors
    user.refresh_from_db()
    assert user.email is None
    assert PASSWORD_LOGIN_SESSION_KEY not in client.session
    accepted = client.post(
        reverse("account_email_add"), {"email": "new@example.com", "current_password": PASSWORD}
    )
    assert accepted.status_code == 302
    user.refresh_from_db()
    assert user.email == "new@example.com" and not user.email_verified


def test_public_signup_referral_failure_rolls_back_before_native_login(
    client, public_application, monkeypatch, mailoutbox
):
    from referrals.services import ReferralCodeInvalid

    referrer = User.objects.create_user(name="Referrer", email="referrer@example.com")
    invite = client.get(
        continuation(public_application, referral_code=referrer.referral_account.code)
    )
    next_url = parse_qs(urlsplit(invite.url).query)["next"][0]

    def unavailable(**kwargs):
        raise ReferralCodeInvalid("Referral changed after validation")

    monkeypatch.setattr("referrals.services.assign_referrer", unavailable)
    response = client.post("/register", signup(next=next_url, email="new@example.com"))
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session
    assert not User.objects.filter(login_phone_number="+84901234567").exists()
    assert not Referral.objects.exists() and not mailoutbox


def test_invalid_public_signup_never_creates_or_logs_in_identity(client, public_application):
    response = client.post(
        "/register", signup(next=continuation(public_application), password2="mismatch")
    )
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session
    assert not User.objects.filter(login_phone_number="+84901234567").exists()


def test_authenticated_public_signup_keeps_existing_conflict_screen(
    client, public_application, active_user
):
    client.force_login(active_user)
    response = client.get(continuation(public_application))
    assert response.status_code == 200
    assert "oauth2_provider/signup_account_conflict.html" in [
        template.name for template in response.templates
    ]
    assert client.session["_auth_user_id"] == str(active_user.pk)


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("en", "Your account has been created. You are now signed in."),
        ("vi", "Tài khoản đã được tạo. Bạn đã đăng nhập."),
    ],
)
def test_public_signup_success_copy_matches_authenticated_flow(
    client, public_application, settings, locale, expected
):
    from django.contrib.messages import get_messages

    client.cookies[settings.LANGUAGE_COOKIE_NAME] = locale
    response = client.post(
        "/register", signup(next=continuation(public_application, ui_locales=locale))
    )
    messages = [str(item) for item in get_messages(response.wsgi_request)]
    assert expected in messages
    assert not any("You can sign in to continue." in message for message in messages)


@pytest.mark.django_db(transaction=True)
def test_concurrent_public_signups_login_only_the_successfully_created_identity(
    public_application, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from django.db import close_old_connections
    from django.test import Client

    validated = Barrier(2)
    winner_finished = Event()
    original_clean = CoreSignupForm.clean
    original_save = CoreSignupForm.save
    next_url = continuation(public_application)

    def both_validated_before_creation(form):
        data = original_clean(form)
        validated.wait(timeout=5)
        return data

    def save_after_winner_commit(form, request):
        if request.headers.get("X-Signup-Contender") == "1":
            assert winner_finished.wait(timeout=10)
        return original_save(form, request)

    monkeypatch.setattr(CoreSignupForm, "clean", both_validated_before_creation)
    monkeypatch.setattr(CoreSignupForm, "save", save_after_winner_commit)

    def submit(index):
        close_old_connections()
        try:
            browser = Client()
            response = browser.post(
                "/register", signup(next=next_url), HTTP_X_SIGNUP_CONTENDER=str(index)
            )
            return (
                response.status_code,
                urlsplit(response.url).path,
                browser.session.get("_auth_user_id"),
            )
        finally:
            if index == 0:
                winner_finished.set()
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, duplicate = list(pool.map(submit, range(2)))
    user = User.objects.get(login_phone_number="+84901234567")
    assert winner == (302, reverse("authorize"), str(user.pk))
    assert duplicate == (302, reverse("account_login"), None)
    assert IdentityEvent.objects.filter(user=user, type="user.activated").count() == 1
