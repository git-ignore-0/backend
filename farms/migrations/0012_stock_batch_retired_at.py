from datetime import UTC, datetime

from django.db import migrations, models

LIFECYCLE_BACKFILL = "farm.product.lifecycle_backfill"
REMOVALS = ("farm.product.remove", LIFECYCLE_BACKFILL)


def record_removal_days(apps, schema_editor):
    """Date the batches of earlier supplies by the removal kept in the audit log.

    Re-adding a product cleared the day its earlier supply was removed. Each removal
    is audited with the supply generation it closed, so the day can be recovered: by
    ``farm.product.remove``, or by migration 0006 for sources disabled before removal
    existed. A context that is not an object is skipped.
    """
    Batch = apps.get_model("farms", "FarmProductStockBatch")
    AuditLog = apps.get_model("content", "ContentAuditLog")
    removed_at = {}
    for action, entity_id, context, created_at in (
        AuditLog.objects.filter(action__in=REMOVALS, entity_type="farmproduct")
        .values_list("action", "entity_id", "context", "created_at")
        .iterator()
    ):
        if not isinstance(context, dict):
            continue
        generation = context.get("supply_generation")
        if not isinstance(generation, int) or isinstance(generation, bool):
            continue
        day = created_at
        if action == LIFECYCLE_BACKFILL:
            # Migration 0006 dated sources disabled before removal existed; a rerun keeps
            # the first ``classified_at``, so that is the removal, not the row's own time.
            try:
                day = datetime.fromisoformat(context["classified_at"])
            except (KeyError, TypeError, ValueError):
                pass
            if day.tzinfo is None:
                day = day.replace(tzinfo=UTC)
        key = entity_id, generation
        # The last removal of a generation is the one re-adding ended.
        if key not in removed_at or removed_at[key] < day:
            removed_at[key] = day
    batches = (
        Batch.objects.filter(
            retired_at__isnull=True,
            supply_generation__lt=models.F("farm_product__supply_generation"),
        )
        .only("pk", "farm_product_id", "supply_generation")
        .iterator()
    )
    for batch in batches:
        day = removed_at.get((str(batch.farm_product_id), batch.supply_generation))
        if day is not None:
            Batch.objects.filter(pk=batch.pk).update(retired_at=day)


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0001_initial"),
        ("farms", "0011_stock_write_offs"),
    ]

    operations = [
        migrations.AddField(
            model_name="farmproductstockbatch",
            name="retired_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(record_removal_days, migrations.RunPython.noop),
    ]
