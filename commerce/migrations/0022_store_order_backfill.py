from django.db import migrations, models
from django.utils import timezone


def backfill_orders(apps, schema_editor):
    """Earlier orders were placed when created."""
    StoreOrder = apps.get_model("commerce", "StoreOrder")
    StoreOrder.objects.filter(placed_at__isnull=True).update(placed_at=models.F("created_at"))


class Migration(migrations.Migration):
    dependencies = [("commerce", "0021_store_order_recorded_fields")]

    operations = [
        migrations.RunPython(backfill_orders, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="storeorder",
            name="placed_at",
            field=models.DateTimeField(default=timezone.now, editable=False),
        ),
        migrations.AddConstraint(
            model_name="storeorder",
            constraint=models.CheckConstraint(
                condition=models.Q(transfer_content__isnull=True)
                | models.Q(payment_method="bank_transfer"),
                name="store_transfer_details_need_bank_transfer",
            ),
        ),
    ]
