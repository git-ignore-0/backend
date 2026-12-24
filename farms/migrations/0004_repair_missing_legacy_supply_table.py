from django.db import migrations


def create_legacy_supply_table_if_missing(apps, schema_editor):
    """Restore a missing archive schema; never infer history from current stock."""
    legacy_supply = apps.get_model("farms", "LegacyFarmWeeklySupply")
    table = legacy_supply._meta.db_table
    connection = schema_editor.connection
    if table not in connection.introspection.table_names():
        # Django runs the deferred MySQL foreign key SQL on schema editor exit.
        schema_editor.create_model(legacy_supply)
        return

    # A previous CREATE TABLE may have committed before ADD CONSTRAINT failed.
    field = legacy_supply._meta.get_field("farm_product")
    target = (field.related_model._meta.db_table, field.target_field.column)
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, table)
    if not any(
        key["columns"] == [field.column] and key["foreign_key"] == target
        for key in constraints.values()
    ):
        raise RuntimeError(
            f"Invalid {table}.{field.column}: expected foreign key to {target[0]}.{target[1]}. "
            "Inspect the archive before retrying farms.0004."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("farms", "0003_replace_weekly_supply_with_stock_batches"),
    ]

    operations = [
        migrations.RunPython(
            create_legacy_supply_table_if_missing,
            migrations.RunPython.noop,
            atomic=False,  # MySQL cannot roll back CREATE TABLE.
        ),
    ]
