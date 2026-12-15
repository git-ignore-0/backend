from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

backfill = import_module("memberships.migrations.0047_user_csa_backfill")


class Migration(migrations.Migration):
    dependencies = [("memberships", "0047_user_csa_backfill")]

    operations = [
        # MySQL cannot roll back DDL. Refuse BEFORE the first destructive step;
        # after any DDL failure stop and restore/reconcile the approved backup.
        # Never --fake this migration or automatically retry partial DDL.
        migrations.RunPython(backfill.validate_backfill),
        migrations.AlterField(
            model_name="membership",
            name="user",
            field=models.ForeignKey(
                settings.AUTH_USER_MODEL,
                related_name="memberships",
                on_delete=django.db.models.deletion.PROTECT,
            ),
        ),
        migrations.AddConstraint(
            model_name="csapurchaserequest",
            constraint=models.UniqueConstraint(
                fields=["user", "open_slot"],
                name="memberships_csa_purchase_one_open_user",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="csapurchaserequest",
            name="memberships_csa_purchase_expiry_consistent",
        ),
        migrations.AddConstraint(
            model_name="csapurchaserequest",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        status="expired",
                        expires_at__isnull=False,
                        expired_at__isnull=False,
                        expired_reason="request_expiry_elapsed",
                        membership__isnull=True,
                        approved_at__isnull=True,
                        approved_by__isnull=True,
                        rejected_at__isnull=True,
                        rejected_by__isnull=True,
                        rejection_reason="",
                    )
                    | models.Q(
                        ~models.Q(status="expired"),
                        expired_at__isnull=True,
                        expired_reason="",
                    )
                ),
                name="memberships_csa_purchase_expiry_consistent",
            ),
        ),
        migrations.RemoveIndex(
            model_name="membershipusageorder", name="memberships_custome_259d19_idx"
        ),
        migrations.RemoveField(model_name="membershipusageorder", name="customer"),
        migrations.RemoveField(model_name="csapurchaserequest", name="customer"),
        migrations.RemoveField(model_name="csapurchaserequest", name="guest_token_hash"),
        migrations.RemoveField(model_name="membership", name="customer"),
        migrations.DeleteModel(name="CSACustomer"),
    ]
