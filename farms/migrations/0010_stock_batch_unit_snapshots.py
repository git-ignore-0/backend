from django.db import migrations, models
from django.db.models import F, Func, OuterRef, Q, Subquery

SNAPSHOTS = {
    "sale_mode_snapshot": "sale_mode",
    "unit_size_snapshot": "unit_size",
    "unit_label_vi_snapshot": "unit_label_vi",
    "unit_label_en_snapshot": "unit_label_en",
}


def verify_batch_configuration(apps, schema_editor):
    batches = apps.get_model("farms", "FarmProductStockBatch").objects.using(
        schema_editor.connection.alias
    )
    same_generation = Q(supply_generation=F("farm_product__supply_generation"))
    # Normal Product updates lock unit identity when any batch exists. A conversion
    # requires the batch to have already become historical and increments Product.version.
    known = (
        (same_generation & Q(farm_product__removed_at__isnull=True))
        | Q(farm_product__product__version=1)
        | Q(farm_product__product__updated_at__lt=F("created_at"))
        | (
            same_generation
            & Q(farm_product__removed_at__isnull=False)
            & Q(farm_product__product__updated_at__lt=F("farm_product__removed_at"))
        )
    )
    ambiguous = batches.exclude(known).order_by("pk")
    sample = list(ambiguous.values_list("pk", flat=True)[:10])
    if sample:
        raise RuntimeError(
            "Original stock batch units cannot be verified for "
            f"{ambiguous.count()} batches. Restore or verify the original configuration "
            f"from authoritative records before backfill. Sample batch IDs: "
            f"{', '.join(map(str, sample))}"
        )


def snapshot_batch_units(apps, schema_editor):
    database = schema_editor.connection.alias
    source = (
        apps.get_model("farms", "FarmProduct")
        .objects.using(database)
        .filter(pk=OuterRef("farm_product_id"))
        .order_by()
    )
    apps.get_model("farms", "FarmProductStockBatch").objects.using(database).update(
        **{
            snapshot: Subquery(source.values(f"product__{field}")[:1])
            for snapshot, field in SNAPSHOTS.items()
        }
    )


def verify_snapshot_rollback(apps, schema_editor):
    batches = apps.get_model("farms", "FarmProductStockBatch").objects.using(
        schema_editor.connection.alias
    )
    # Compare stored bytes regardless of the database's case/accent collation.
    batches = batches.alias(
        sale_mode_hex=Func("sale_mode_snapshot", function="HEX"),
        unit_label_vi_hex=Func("unit_label_vi_snapshot", function="HEX"),
        unit_label_en_hex=Func("unit_label_en_snapshot", function="HEX"),
    )
    matches_product = Q(
        sale_mode_hex=Func("farm_product__product__sale_mode", function="HEX"),
        unit_size_snapshot=F("farm_product__product__unit_size"),
        unit_label_vi_hex=Func("farm_product__product__unit_label_vi", function="HEX"),
        unit_label_en_hex=Func("farm_product__product__unit_label_en", function="HEX"),
    )
    if batches.exclude(matches_product).exists():
        raise RuntimeError(
            "Stock batch snapshots differ from Product units. Rollback would lose history."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0019_product_sale_mode"),
        ("farms", "0009_farmer_supply_requests"),
    ]

    operations = [
        migrations.RunPython(verify_batch_configuration, migrations.RunPython.noop),
        migrations.AddField(
            model_name="farmproductstockbatch",
            name="sale_mode_snapshot",
            field=models.CharField(
                choices=[("unit", "Unit"), ("weight", "Weight")],
                editable=False,
                max_length=6,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="farmproductstockbatch",
            name="unit_size_snapshot",
            field=models.DecimalField(decimal_places=3, editable=False, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="farmproductstockbatch",
            name="unit_label_vi_snapshot",
            field=models.CharField(editable=False, max_length=40, null=True),
        ),
        migrations.AddField(
            model_name="farmproductstockbatch",
            name="unit_label_en_snapshot",
            field=models.CharField(editable=False, max_length=40, null=True),
        ),
        migrations.RunPython(snapshot_batch_units, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="farmproductstockbatch",
            name="sale_mode_snapshot",
            field=models.CharField(
                choices=[("unit", "Unit"), ("weight", "Weight")], editable=False, max_length=6
            ),
        ),
        migrations.AlterField(
            model_name="farmproductstockbatch",
            name="unit_size_snapshot",
            field=models.DecimalField(decimal_places=3, editable=False, max_digits=10),
        ),
        migrations.AlterField(
            model_name="farmproductstockbatch",
            name="unit_label_vi_snapshot",
            field=models.CharField(editable=False, max_length=40),
        ),
        migrations.AlterField(
            model_name="farmproductstockbatch",
            name="unit_label_en_snapshot",
            field=models.CharField(editable=False, max_length=40),
        ),
        migrations.RunPython(migrations.RunPython.noop, verify_snapshot_rollback),
    ]
