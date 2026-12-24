from django.db import migrations


def add_tracker_profile_revision_if_missing(apps, schema_editor):
    Farm = apps.get_model("farms", "Farm")
    field = Farm._meta.get_field("tracker_profile_revision")
    connection = schema_editor.connection

    table = Farm._meta.db_table

    def revision_column():
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(cursor, table)
        return next((column for column in columns if column.name == field.column), None)

    column = revision_column()
    if column is None:
        schema_editor.add_field(Farm, field)
        column = revision_column()

    # MySQL adds DEFAULT 0 and drops it in a separate ALTER. Never silently
    # accept an interrupted repair or change an existing column on retry.
    if column is None or column.null_ok or column.default is not None:
        raise RuntimeError(
            f"Invalid {table}.{field.column}: expected NOT NULL without a database default. "
            "Inspect the schema before retrying farms.0002."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0020_tracker_farm_canonical_farm"),
        ("farms", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(
            add_tracker_profile_revision_if_missing,
            migrations.RunPython.noop,
            atomic=False,  # MySQL cannot roll back ADD COLUMN.
        ),
    ]
