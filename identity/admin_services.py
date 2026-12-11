"""Transactional account management for CMS administrators."""

from time import sleep

from allauth.account.models import EmailAddress
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction

from identity.locks import lock_user_for_shared_read
from identity.models import AccountStatus, AuditLog, User
from identity.passwords import revoke_core_credentials
from identity.services import transition_account


class AccountConflict(Exception):
    pass


def lock_admin_accounts(*, actor, user_id=None, shared_actor=False):
    ids = {actor.pk} if user_id is None else {actor.pk, user_id}
    if shared_actor:
        # Keep UUID order across CMS writers. The actor is read-only in this transaction.
        accounts = {}
        for account_id in sorted(ids):
            try:
                if account_id == actor.pk:
                    lock_user_for_shared_read(account_id)
                    accounts[account_id] = User.objects.get(pk=account_id)
                else:
                    accounts[account_id] = User.objects.select_for_update().get(pk=account_id)
            except User.DoesNotExist:
                continue
    else:
        accounts = {
            user.pk: user
            for user in User.objects.select_for_update().filter(pk__in=ids).order_by("pk")
        }
    current_actor = accounts.get(actor.pk)
    if (
        current_actor is None
        or not current_actor.can_access_core()
        or not current_actor.groups.filter(name="website_admin").exists()
    ):
        raise PermissionDenied("Website administrator access is required.")
    if user_id is not None and user_id not in accounts:
        raise User.DoesNotExist
    return current_actor, accounts.get(user_id)


def _audit(user, action, actor):
    AuditLog.objects.create(user=user, action=action, context={"actor_user_id": str(actor.pk)})


def _duplicate_identifiers(*, email, phone):
    errors = {}
    if User.objects.filter(login_phone_number=phone).exists():
        errors["login_phone_number"] = "This identifier is already in use."
    if email and (
        User.objects.filter(email__iexact=email).exists()
        or EmailAddress.objects.filter(email__iexact=email).exists()
    ):
        errors["email"] = "This identifier is already in use."
    return errors


def _validate_password(password, user):
    try:
        validate_password(password, user=user)
    except ValidationError as error:
        raise ValidationError({"password1": error.messages}) from error


def _clean_internal_texts(texts):
    return {field: User._meta.get_field(field).clean(value, None) for field, value in texts.items()}


def create_account(
    *,
    actor,
    name,
    login_phone_number,
    password,
    email=None,
    locale=None,
    note="",
    sales_rep="",
    customer_support="",
):
    fields = {
        "name": name,
        "login_phone_number": login_phone_number,
        "email": email,
        **_clean_internal_texts(
            {"note": note, "sales_rep": sales_rep, "customer_support": customer_support}
        ),
    }
    if locale is not None:
        fields["locale"] = locale

    for attempt in range(5):
        try:
            with transaction.atomic():
                current_actor, _ = lock_admin_accounts(actor=actor)
                duplicates = _duplicate_identifiers(email=email, phone=login_phone_number)
                if duplicates:
                    raise ValidationError(duplicates)
                _validate_password(password, User(**fields))
                user = User.objects.create_user(password=password, **fields)
                if email:
                    EmailAddress.objects.create(
                        user=user, email=email, primary=True, verified=False
                    )
                _audit(user, "user.created", current_actor)
                return user
        except IntegrityError as error:
            # Look up the winner after rollback. Do not mask unrelated write failures.
            duplicates = _duplicate_identifiers(email=email, phone=login_phone_number)
            if not duplicates:
                raise
            raise ValidationError(duplicates) from error
        except OperationalError as error:
            # SQLite cannot upgrade concurrent read transactions to writers. Retry
            # the entire operation after rollback so the next read sees the winner.
            sqlite_code = getattr(error.__cause__, "sqlite_errorcode", 0)
            if connection.vendor != "sqlite" or sqlite_code & 0xFF not in {5, 6} or attempt == 4:
                raise
            sleep(0.025 * (attempt + 1))


def is_protected_account_target(user, *, actor):
    return (
        user.pk == actor.pk
        or user.is_superuser
        or user.is_staff
        or user.groups.filter(name="website_admin").exists()
    )


def _has_custom_django_permissions(user):
    # Inactive users can still hold grants even when Django reports no effective permissions.
    return user.user_permissions.exists() or user.groups.filter(permissions__isnull=False).exists()


def can_edit_account_details(user, *, actor):
    return user.status not in {
        AccountStatus.DELETION_REQUESTED,
        AccountStatus.ANONYMIZED,
    } and not is_protected_account_target(user, actor=actor)


@transaction.atomic
def update_account_internal_texts(*, actor, user_id, texts, expected):
    current_actor, user = lock_admin_accounts(actor=actor, user_id=user_id)
    if not can_edit_account_details(user, actor=current_actor):
        raise AccountConflict("account_target_protected")
    texts = _clean_internal_texts(texts)
    current = {field: getattr(user, field) for field in texts}
    # A retry of a saved request succeeds; any other difference means the draft is stale.
    if current == texts:
        return user
    if current != expected:
        raise AccountConflict("internal_texts_changed")
    for field, value in texts.items():
        setattr(user, field, value)
    user.save(update_fields=[*texts, "updated_at"])
    _audit(user, "user.internal_texts_updated", current_actor)
    return user


STATE_ACTIONS = {
    "suspend": (AccountStatus.ACTIVE, AccountStatus.SUSPENDED),
    "reactivate": (AccountStatus.SUSPENDED, AccountStatus.ACTIVE),
}
PASSWORD_RESET_STATUSES = {
    AccountStatus.ACTIVE,
    AccountStatus.SUSPENDED,
}


def admin_account_actions(user, *, actor, email_verified):
    if is_protected_account_target(user, actor=actor):
        return []

    actions = [action for action, (start, _) in STATE_ACTIONS.items() if user.status == start]
    if (
        user.status in PASSWORD_RESET_STATUSES
        and not email_verified
        and not _has_custom_django_permissions(user)
    ):
        actions.append("reset-password")
    return actions


@transaction.atomic
def change_account_state(*, actor, user_id, action):
    current_actor, user = lock_admin_accounts(actor=actor, user_id=user_id)
    if is_protected_account_target(user, actor=current_actor):
        raise AccountConflict("account_target_protected")
    start, end = STATE_ACTIONS[action]
    if user.status == end:
        return user
    if user.status != start:
        raise AccountConflict("account_state_conflict")
    if action == "reactivate":
        return transition_account(user, end, source="admin", actor=current_actor)
    user = transition_account(user, end)
    _audit(user, "user.suspended", current_actor)
    return user


@transaction.atomic
def reset_account_password(*, actor, user_id, password):
    current_actor, user = lock_admin_accounts(actor=actor, user_id=user_id)
    if is_protected_account_target(user, actor=current_actor) or _has_custom_django_permissions(
        user
    ):
        raise AccountConflict("account_target_protected")
    if user.status not in PASSWORD_RESET_STATUSES:
        raise AccountConflict("account_state_conflict")
    if user.email_verified:
        raise AccountConflict("email_recovery_required")
    _validate_password(password, user)
    user.set_password(password)
    user.save(update_fields=["password", "updated_at"])
    revoke_core_credentials(user=user)
    _audit(user, "user.password_reset", current_actor)
    return user
