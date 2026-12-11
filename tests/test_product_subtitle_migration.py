import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_subtitle_migration_preserves_rows_and_supports_old_worker_inserts(
    empty_user_csa_schema_reverse,
):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    before = ("commerce", "0026_store_order_payment_anytime")
    after = ("commerce", "0027_producttranslation_subtitle")
    try:
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps
        category = old.get_model("commerce", "Category").objects.create(slug="subtitle-migration")
        product = old.get_model("commerce", "Product").objects.create(
            category=category,
            sku="SUBTITLE-MIGRATION",
            slug="subtitle-migration",
            unit_size=1,
            unit_label_vi="kg",
            unit_label_en="kg",
            retail_price_vnd=35000,
        )
        old_translation = old.get_model("commerce", "ProductTranslation")
        row = old_translation.objects.create(
            product=product, locale="vi", name="Rau", short_description="Ngắn", description="Đầy đủ"
        )
        executor = MigrationExecutor(connection)
        executor.migrate([after])
        current = executor.loader.project_state([after]).apps.get_model(
            "commerce", "ProductTranslation"
        )
        migrated = current.objects.get(pk=row.pk)
        assert (
            migrated.name,
            migrated.subtitle,
            migrated.short_description,
            migrated.description,
        ) == ("Rau", "", "Ngắn", "Đầy đủ")
        inserted = old_translation.objects.create(product=product, locale="en", name="Greens")
        assert current.objects.get(pk=inserted.pk).subtitle == ""
        migrated.subtitle = "Mới"
        migrated.save(update_fields=["subtitle"])
        MigrationExecutor(connection).migrate([before])
        assert old_translation.objects.get(pk=row.pk).description == "Đầy đủ"
        executor = MigrationExecutor(connection)
        executor.migrate([after])
        current = executor.loader.project_state([after]).apps.get_model(
            "commerce", "ProductTranslation"
        )
        assert current.objects.get(pk=row.pk).subtitle == ""
    finally:
        MigrationExecutor(connection).migrate(latest)
