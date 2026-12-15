from django.db import migrations, models


def refuse_rollback_with_customer_note(apps, schema_editor):
    orders = apps.get_model("commerce", "StoreOrder")
    if orders.objects.using(schema_editor.connection.alias).exclude(customer_note="").exists():
        raise RuntimeError("Order notes would be lost: stop writing them, keep the column.")


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0033_dashboard_receipt_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="storeorder",
            name="customer_note",
            field=models.CharField(
                blank=True, db_default="", default="", editable=False, max_length=120
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_rollback_with_customer_note),
    ]
