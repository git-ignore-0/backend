from django.db import migrations, models
from django.db.models import F
from django.utils import timezone


def backfill_order_policies(apps, schema_editor):
    order = apps.get_model("commerce", "StoreOrder")
    rows = order.objects.using(schema_editor.connection.alias)
    rows.update(ordered_at=F("created_at"))
    rows.filter(is_historical=True).update(inventory_managed=False)
    rows.filter(
        admin_creation_receipt__isnull=False,
        status__in=["pending_review", "payment_pending", "payment_review"],
        expires_at__isnull=False,
    ).update(expires_at=None)


class Migration(migrations.Migration):
    dependencies = [("commerce", "0020_store_order_share_token")]

    operations = [
        migrations.AddField(
            model_name="storeorder",
            name="ordered_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="storeorder",
            name="inventory_managed",
            field=models.BooleanField(default=True, editable=False),
        ),
        migrations.RunPython(backfill_order_policies, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="storeorder",
            name="ordered_at",
            field=models.DateTimeField(default=timezone.now, editable=False),
        ),
    ]
