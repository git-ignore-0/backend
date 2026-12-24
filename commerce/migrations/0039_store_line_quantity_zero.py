# A line removed while preparing stays with its ordered numbers and a zero quantity.
# Irreversible in practice once an order holds such a line.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("commerce", "0038_order_line_prepared_above_ordered")]

    operations = [
        migrations.RemoveConstraint(
            model_name="storeorderline",
            name="commerce_order_line_qty_positive",
        ),
        migrations.AddConstraint(
            model_name="storeorderline",
            constraint=models.CheckConstraint(
                condition=models.Q(quantity__gte=0),
                name="commerce_order_line_qty_positive",
            ),
        ),
    ]
