from django.db import migrations, models


class Migration(migrations.Migration):
    """Orders an Admin records for a member may carry a discount code, like checkout orders."""

    dependencies = [
        ("commerce", "0034_storeorder_customer_note"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="storeorder",
            name="store_coupon_snapshot_complete",
        ),
        migrations.AddConstraint(
            model_name="storeorder",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("coupon__isnull", True),
                        ("coupon_snapshot__isnull", True),
                        ("discount_amount_vnd", 0),
                        ("ordered_discount_amount_vnd", 0),
                    ),
                    models.Q(
                        ("buyer_user__isnull", False),
                        ("coupon__isnull", False),
                        ("coupon_snapshot__isnull", False),
                        ("source__in", ["customer", "admin"]),
                    ),
                    _connector="OR",
                ),
                name="store_coupon_snapshot_complete",
            ),
        ),
    ]
