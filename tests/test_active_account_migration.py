from importlib import import_module

import pytest
from django.contrib.auth.hashers import make_password
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

OLD = ("identity", "0006_email_verification_attempted_at")
NEW = ("identity", "0007_active_accounts_and_session_version")


@pytest.mark.django_db(transaction=True)
def test_pending_conversion_preserves_identity_permissions_email_and_event_history(
    empty_identity_schema_reverse,
    empty_user_csa_schema_reverse,
):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    state = executor.migrate([OLD])
    User = state.apps.get_model("identity", "User")
    Email = state.apps.get_model("account", "EmailAddress")
    Event = state.apps.get_model("identity", "IdentityEvent")
    Group = state.apps.get_model("auth", "Group")
    group = Group.objects.create(name="migration-admin")
    password = make_password("Migration-Password-42!")
    users = []
    try:
        for index, status in enumerate(
            [
                "pending_activation",
                "pending_activation",
                "active",
                "suspended",
                "deletion_requested",
                "anonymized",
            ]
        ):
            user = User.objects.create(
                email=f"member-{index}@example.com",
                name="Member",
                password=password,
                status=status,
                is_active=status in {"pending_activation", "active"},
                is_staff=index == 1,
                is_superuser=index == 1,
            )
            user.groups.add(group)
            Email.objects.create(
                user_id=user.pk, email=user.email, primary=True, verified=index == 0
            )
            users.append(user)
        historical_event = Event.objects.create(
            user_id=users[1].pk,
            type="user.activated",
            payload={"user_id": str(users[1].pk), "status": "active"},
            status="processed",
        )
        MigrationExecutor(connection).migrate([NEW])
        state = MigrationExecutor(connection).loader.project_state([NEW])
        User = state.apps.get_model("identity", "User")
        Event = state.apps.get_model("identity", "IdentityEvent")
        Audit = state.apps.get_model("identity", "AuditLog")
        for index, original in enumerate(users):
            user = User.objects.get(pk=original.pk)
            assert user.status == ("active" if index < 2 else original.status)
            assert user.password == password and user.email == original.email
            assert user.is_active == (index < 3)
            assert user.is_staff == user.is_superuser == (index == 1)
            assert list(user.groups.values_list("pk", flat=True)) == [group.pk]
            assert Email.objects.get(user_id=user.pk).verified == (index == 0)
        assert Event.objects.get(pk=historical_event.pk).status == "processed"
        assert Event.objects.filter(type="user.activated").count() == 2
        assert Audit.objects.filter(context={"source": "legacy_migration"}).count() == 2
        migration = import_module("identity.migrations.0007_active_accounts_and_session_version")
        with connection.schema_editor() as editor:
            migration.activate_pending_accounts(state.apps, editor)
        assert Event.objects.filter(type="user.activated").count() == 2
        assert Audit.objects.filter(context={"source": "legacy_migration"}).count() == 2
        assert not User.objects.filter(status="pending_activation").exists()
    finally:
        MigrationExecutor(connection).migrate(latest)
