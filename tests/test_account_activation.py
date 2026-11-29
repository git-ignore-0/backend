import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction

from identity.models import AccountStatus, AuditLog, IdentityEvent, User
from identity.services import InvalidAccountTransition, transition_account


@pytest.mark.django_db
@pytest.mark.parametrize("email", [None, "unverified@example.com"])
def test_creation_is_active_with_one_atomic_activation_event(email):
    user = User.objects.create_user(
        email=email, login_phone_number="0901234567", name="Member"
    )
    assert user.can_access_core() and user.can_authenticate()
    assert not user.email_verified
    assert IdentityEvent.objects.get(user=user).payload == {
        "user_id": str(user.pk), "status": "active"
    }
    assert AuditLog.objects.get(user=user, action="user.activated").context == {
        "source": "account_creation"
    }


@pytest.mark.django_db
def test_creation_rolls_back_user_and_event_on_audit_failure(monkeypatch):
    def fail(*args, **kwargs):
        raise IntegrityError("audit failed")

    monkeypatch.setattr(AuditLog, "save", fail)
    with pytest.raises(IntegrityError):
        User.objects.create_user(email="member@example.com", name="Member")
    assert not User.objects.exists()
    assert not IdentityEvent.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["active", "suspended", "deletion_requested", "anonymized"])
def test_confirmation_only_verifies_email_without_lifecycle_side_effects(status):
    user = User.objects.create_user(email="member@example.com", name="Member")
    if status != "active":
        transition_account(user, status)
    before = IdentityEvent.objects.filter(user=user).count()
    address = EmailAddress.objects.create(user=user, email=user.email, verified=True)
    email_confirmed.send(sender=EmailAddress, request=None, email_address=address)
    user.refresh_from_db()
    assert user.status == status
    assert IdentityEvent.objects.filter(user=user).count() == before


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["pending_activation", "pending_verification"])
def test_database_rejects_retired_statuses(status):
    user = User.objects.create_user(email="member@example.com", name="Member")
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.filter(pk=user.pk).update(status=status)
    assert status not in AccountStatus.values


@pytest.mark.django_db
def test_suspend_reactivate_invalidates_old_session_hash_without_changing_password():
    user = User.objects.create_user(email="member@example.com", name="Member", password="Secret42!")
    operator = User.objects.create_superuser("root@example.com", "Secret42!")
    old_hash, password = user.get_session_auth_hash(), user.password
    transition_account(user, "suspended")
    with pytest.raises(InvalidAccountTransition):
        transition_account(user, "active")
    restored = transition_account(user, "active", source="admin", actor=operator)
    assert restored.password == password
    assert restored.get_session_auth_hash() != old_hash
    assert restored.session_auth_version == 1
    assert restored.can_authenticate()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("invalid", "is_active"),
    [("active", False), ("suspended", True), ("deletion_requested", True), ("anonymized", True)],
)
def test_database_checks_remaining_status_matrix(invalid, is_active):
    user = User.objects.create_user(email="member@example.com", name="Member")
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.filter(pk=user.pk).update(status=invalid, is_active=is_active)


@pytest.mark.django_db(transaction=True)
def test_email_verification_requires_exact_address_even_with_accent_insensitive_database(
    monkeypatch,
):
    import sqlite3
    import unicodedata

    user = User.objects.create_user(email="person@café.vn", name="Member")
    EmailAddress.objects.create(user=user, email="person@cafe.vn", verified=True)
    # Patch the wrapper that owns the attribute so monkeypatch can restore it.
    db = connections[DEFAULT_DB_ALIAS]
    if db.vendor == "sqlite":
        # A separate handle models MySQL accent-insensitive LIKE without changing the
        # test connection's built-in LIKE or its schema/data.
        def equivalent(pattern, value):
            def key(text):
                return "".join(
                    char
                    for char in unicodedata.normalize("NFD", text.casefold())
                    if not unicodedata.combining(char)
                )

            return key(pattern) == key(value)

        raw = sqlite3.connect(db.settings_dict["NAME"], uri=True)
        try:
            raw.create_function(
                "like", 3, lambda pattern, value, escape: equivalent(pattern, value)
            )
            with monkeypatch.context() as context:
                context.setattr(db, "connection", raw)
                assert not user.email_verified
        finally:
            raw.close()
    else:
        assert not user.email_verified


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["none", "regular", "staff", "suspended", "unsaved", "stale"])
def test_reactivation_requires_a_current_authorized_actor(kind):
    from django.contrib.auth.models import Group

    user = User.objects.create_user(email="target@example.com", name="Member")
    transition_account(user, "suspended")
    actor = None
    if kind == "unsaved":
        actor = User(is_superuser=True)
    elif kind != "none":
        actor = User.objects.create_user(
            email="actor@example.com", name="Actor", is_staff=kind == "staff"
        )
        if kind in {"suspended", "stale"}:
            actor.groups.add(Group.objects.get_or_create(name="website_admin")[0])
            if kind == "stale":
                actor.groups.clear()
            else:
                transition_account(actor, "suspended")
    with pytest.raises(InvalidAccountTransition):
        transition_account(user, "active", source="admin", actor=actor)
    user.refresh_from_db()
    assert user.status == "suspended"
    assert IdentityEvent.objects.filter(user=user, type="user.activated").count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["deletion_requested", "anonymized"])
def test_reactivation_cannot_restore_deleted_accounts(status):
    user = User.objects.create_user(email="target@example.com", name="Member")
    actor = User.objects.create_superuser("actor@example.com", "StrongPassword12")
    transition_account(user, status)
    with pytest.raises(InvalidAccountTransition):
        transition_account(user, "active", source="admin", actor=actor)


@pytest.mark.django_db(transaction=True)
def test_concurrent_suspensions_revoke_once_and_emit_one_event():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if not connection.features.has_select_for_update:
        pytest.skip("Requires database row-level locks")
    user = User.objects.create_user(email="race@example.com", name="Member")
    start = Barrier(2)

    def suspend():
        close_old_connections()
        try:
            start.wait(timeout=10)
            return transition_account(user, "suspended").status
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(suspend)
        second = executor.submit(suspend)
        assert first.result(timeout=15) == second.result(timeout=15) == "suspended"
    user.refresh_from_db()
    assert user.session_auth_version == 1
    assert IdentityEvent.objects.filter(user=user, type="user.suspended").count() == 1
