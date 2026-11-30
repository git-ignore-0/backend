"""Exact linkage only. No user lifecycle or financial services are invoked."""

from importlib import import_module

from django.db import migrations, transaction
from django.db.models import F

policy = import_module("memberships.migrations.0046_user_csa_expand")


def batches(queryset):
    """Keyset batches, without materializing a table or using OFFSET."""
    last_pk = None
    while True:
        page = queryset.order_by("pk")
        if last_pk is not None:
            page = page.filter(pk__gt=last_pk)
        rows = list(page[: policy.BATCH_SIZE])
        if not rows:
            return
        yield rows
        last_pk = rows[-1].pk


def validate_backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    policy.guard(apps, schema_editor)
    Membership = apps.get_model("memberships", "Membership")
    bad = Membership.objects.using(alias).filter(user_id=None)
    mismatch = Membership.objects.using(alias).exclude(user_id=F("customer__user_id"))
    if bad.exists() or mismatch.exists():
        raise RuntimeError(
            "U03 migration blocked: membership backfill is incomplete or conflicting"
        )
    Customer = apps.get_model("memberships", "CSACustomer")
    for source, target in (
        Customer.objects.using(alias)
        .order_by("pk")
        .values_list("note", "user__note")
        .iterator(chunk_size=policy.BATCH_SIZE)
    ):
        if source != "" and source != target:
            raise RuntimeError("U03 migration blocked: historical note was not preserved")


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    # Validate ALL relationships/notes before the first update. The transaction
    # rolls back every batch if post-validation fails. Cutover runs offline.
    with transaction.atomic(using=alias):
        policy.guard(apps, schema_editor)
        Membership = apps.get_model("memberships", "Membership")
        Customer = apps.get_model("memberships", "CSACustomer")
        User = apps.get_model("identity", "User")
        existing = Membership.objects.using(alias).filter(user_id__isnull=False)
        if existing.exclude(user_id=F("customer__user_id")).exists():
            raise RuntimeError("U03 migration blocked: expanded membership owner conflicts")
        for rows in batches(Membership.objects.using(alias).select_related("customer")):
            for row in rows:
                row.user_id = row.customer.user_id
            Membership.objects.using(alias).bulk_update(
                rows, ["user"], batch_size=policy.BATCH_SIZE
            )
        for rows in batches(Customer.objects.using(alias).select_related("user")):
            users = []
            for row in rows:
                # Non-empty identical notes are idempotent; never normalize,
                # truncate or overwrite a different value.
                if row.note != "" and not row.user.note:
                    row.user.note = row.note
                    users.append(row.user)
            if users:
                User.objects.using(alias).bulk_update(users, ["note"], batch_size=policy.BATCH_SIZE)
        validate_backfill(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("memberships", "0046_user_csa_expand")]

    # Exact reversal cannot recreate removed Customer profiles. Restore the
    # approved pre-cutover backup for rollback; never synthesize legacy rows.
    operations = [migrations.RunPython(backfill)]
