import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("farms", "0010_stock_batch_unit_snapshots"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="FarmStockWriteOff",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("expired", "Expired"),
                            ("cancelled", "Cancelled"),
                            ("damaged", "Damaged"),
                            ("lost", "Lost"),
                        ],
                        max_length=10,
                    ),
                ),
                ("quantity", models.PositiveIntegerField()),
                ("effective_date", models.DateField()),
                ("reason", models.CharField(blank=True, default="", max_length=500)),
                ("idempotency_key", models.UUIDField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="farm_stock_write_offs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "batch",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="write_offs",
                        to="farms.farmproductstockbatch",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "id"],
                "indexes": [
                    models.Index(fields=["batch", "kind"], name="farms_writeoff_batch_kind_idx"),
                    models.Index(fields=["effective_date"], name="farms_writeoff_date_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("batch", "idempotency_key"), name="farms_writeoff_idempotent"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("quantity__gt", 0)),
                        name="farms_writeoff_quantity_positive",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("kind__in", ["expired", "cancelled"]),
                            models.Q(
                                ("kind__in", ["damaged", "lost"]),
                                models.Q(("reason", ""), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="farms_writeoff_kind_reason",
                    ),
                ],
            },
        ),
    ]
