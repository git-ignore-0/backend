from django.db import migrations, models


def activate_pending_accounts(apps, schema_editor):
    alias = schema_editor.connection.alias
    User = apps.get_model("identity", "User")
    Event = apps.get_model("identity", "IdentityEvent")
    Audit = apps.get_model("identity", "AuditLog")
    # This migration runs offline during the coordinated rollout. Preserve every
    # identifier, credential, verification flag and relationship on the same UUID.
    for user in User.objects.using(alias).filter(status="pending_activation").iterator():
        payload = {"user_id": str(user.pk), "status": "active"}
        if not Event.objects.using(alias).filter(
            user_id=user.pk, type="user.activated", payload=payload
        ).exists():
            Event.objects.using(alias).create(
                user_id=user.pk, type="user.activated", payload=payload
            )
        if not Audit.objects.using(alias).filter(
            user_id=user.pk, action="user.activated", context={"source": "legacy_migration"}
        ).exists():
            Audit.objects.using(alias).create(
                user_id=user.pk, action="user.activated", context={"source": "legacy_migration"}
            )
        User.objects.using(alias).filter(pk=user.pk, status="pending_activation").update(
            status="active", is_active=True
        )


class Migration(migrations.Migration):
    dependencies = [("identity", "0006_email_verification_attempted_at")]

    operations = [
        migrations.AddField(
            model_name="user", name="session_auth_version",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
        # Exact reversal cannot identify accounts subsequently changed by users or
        # admins. Restore the coordinated pre-rollout database backup to roll back.
        migrations.RunPython(activate_pending_accounts, atomic=True),
        migrations.RemoveConstraint(
            model_name="user", name="identity_user_status_matches_is_active",
        ),
        migrations.AlterField(
            model_name="user", name="status",
            field=models.CharField(
                choices=[("active", "Active"), ("suspended", "Suspended"),
                         ("deletion_requested", "Deletion requested"), ("anonymized", "Anonymized")],
                db_index=True, default="active", max_length=32,
            ),
        ),
        migrations.AddConstraint(
            model_name="user",
            constraint=models.CheckConstraint(
                condition=(models.Q(status="active", is_active=True) | models.Q(
                    status__in=["suspended", "deletion_requested", "anonymized"], is_active=False
                )),
                name="identity_user_status_matches_is_active",
            ),
        ),
    ]
