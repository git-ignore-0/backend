from django.db import transaction

from identity.models import AccountStatus, AuditLog, IdentityEvent, User
from identity.passwords import revoke_core_credentials

EVENT_BY_STATUS = {
    AccountStatus.ACTIVE: "user.activated",
    AccountStatus.SUSPENDED: "user.suspended",
    AccountStatus.DELETION_REQUESTED: "user.deletion_requested",
    AccountStatus.ANONYMIZED: "user.anonymized",
}


class InvalidAccountTransition(ValueError):
    pass


def create_active_account(user: User, *, using=None) -> User:
    """Persist a new identity and its activation outbox/audit as one write."""
    if not user._state.adding:
        raise InvalidAccountTransition("Account creation requires a new identity")
    alias = using or user._state.db or "default"
    with transaction.atomic(using=alias):
        user.status = AccountStatus.ACTIVE
        user.is_active = True
        user.save(force_insert=True, using=alias)
        IdentityEvent.objects.using(alias).create(
            user=user,
            type="user.activated",
            payload={"user_id": str(user.pk), "status": "active"},
        )
        AuditLog.objects.using(alias).create(
            user=user,
            action="user.activated",
            context={"source": "account_creation"},
        )
    return user


def _write_transition(user: User, status: AccountStatus, *, activation_context=None) -> User:
    user.status = status
    user.is_active = status == AccountStatus.ACTIVE
    user.save(update_fields=["status", "is_active", "updated_at"])
    event_type = EVENT_BY_STATUS.get(status)
    if event_type:
        IdentityEvent.objects.create(
            user=user,
            type=event_type,
            payload={"user_id": str(user.pk), "status": status},
        )
    if activation_context is not None:
        AuditLog.objects.create(user=user, action="user.activated", context=activation_context)
    return user


@transaction.atomic
def transition_account(
    user: User, status: AccountStatus, *, source: str | None = None, actor: User | None = None
) -> User:
    try:
        status = AccountStatus(status)
    except ValueError as error:
        raise InvalidAccountTransition(f"Unknown account status: {status}") from error

    locked_user = User.objects.select_for_update().get(pk=user.pk)
    if locked_user.status == AccountStatus.ANONYMIZED and status != locked_user.status:
        raise InvalidAccountTransition("An anonymized identity cannot change status")
    if locked_user.status == status:
        return locked_user
    if status == AccountStatus.ACTIVE:
        admin = User.objects.filter(pk=actor.pk).first() if actor is not None else None
        if (
            locked_user.status != AccountStatus.SUSPENDED
            or source != "admin"
            or admin is None
            or not admin.can_access_core()
            or not (admin.is_superuser or admin.groups.filter(name="website_admin").exists())
        ):
            raise InvalidAccountTransition("An authorized admin must reactivate suspended accounts")
        revoke_core_credentials(user=locked_user)
        return _write_transition(
            locked_user,
            status,
            activation_context={"source": "admin", "actor_user_id": str(admin.pk)},
        )
    if (
        locked_user.status == AccountStatus.DELETION_REQUESTED
        and status != AccountStatus.ANONYMIZED
    ):
        raise InvalidAccountTransition("A deletion-requested identity can only be anonymized")
    if status == AccountStatus.SUSPENDED:
        revoke_core_credentials(user=locked_user)
        locked_user.session_auth_version += 1
        locked_user.save(update_fields=["session_auth_version"])
    return _write_transition(locked_user, status)
