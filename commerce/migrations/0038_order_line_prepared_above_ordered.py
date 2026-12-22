# Preparation may give more than ordered: only the ordered split and totals stay fixed,
# and a CSA round order may owe cash for its extra units. Irreversible in practice once
# an order is prepared above what was ordered.

from django.db import migrations, models
from django.db.models.lookups import Exact


class Migration(migrations.Migration):
    dependencies = [("commerce", "0037_store_returns")]

    operations = [
        migrations.RemoveConstraint(
            model_name="storeorderline",
            name="commerce_order_line_within_ordered",
        ),
        migrations.AddConstraint(
            model_name="storeorderline",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ordered_cash_quantity=models.F("ordered_quantity")
                    - models.F("ordered_quota_quantity")
                ),
                name="commerce_order_line_ordered_split_exact",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="storeorder",
            name="store_csa_round_order_free",
        ),
        migrations.RemoveConstraint(
            model_name="storeorder",
            name="store_order_ordered_total_exact",
        ),
        migrations.AddConstraint(
            model_name="storeorder",
            constraint=models.CheckConstraint(
                condition=Exact(
                    models.F("ordered_total_vnd") + models.F("ordered_discount_amount_vnd"),
                    models.F("ordered_subtotal_vnd") + models.F("shipping_fee_vnd"),
                ),
                name="store_order_ordered_total_exact",
            ),
        ),
    ]
