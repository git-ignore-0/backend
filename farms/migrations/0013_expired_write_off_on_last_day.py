from datetime import timedelta

from django.db import migrations


def _move_expired(apps, *, from_day, to_day):
    """Re-date expired write-offs from one offset of the batch's last day to another."""
    WriteOff = apps.get_model("farms", "FarmStockWriteOff")
    rows = WriteOff.objects.filter(kind="expired").select_related("batch")
    moved = []
    for row in rows.only("pk", "effective_date", "batch__end_date").iterator():
        end = row.batch.end_date
        if row.effective_date == end + timedelta(days=from_day):
            row.effective_date = end + timedelta(days=to_day)
            moved.append(row)
    WriteOff.objects.bulk_update(moved, ["effective_date"], batch_size=500)


def to_last_day(apps, schema_editor):
    """Expired stock leaves on the batch's last selling day, not the day after it.

    Rows dated the day after are the closing run's own. A late return is dated the day a
    run found it, so it can match only in the minutes after the first run, and moving it
    keeps opening + received - sold + returned - write-offs = closing.
    """
    _move_expired(apps, from_day=1, to_day=0)


def to_next_day(apps, schema_editor):
    _move_expired(apps, from_day=0, to_day=1)


class Migration(migrations.Migration):
    dependencies = [("farms", "0012_stock_batch_retired_at")]

    operations = [migrations.RunPython(to_last_day, to_next_day)]
