from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

PREVIOUS = ("farms", "0009_farmer_supply_requests")
SNAPSHOTS = ("farms", "0010_stock_batch_unit_snapshots")
PRODUCTS = ("commerce", "0019_product_sale_mode")

pytestmark = pytest.mark.django_db(transaction=True)


def old_schema():
    executor = MigrationExecutor(connection)
    executor.migrate([PREVIOUS, PRODUCTS])
    return MigrationExecutor(connection).loader.project_state([PREVIOUS, PRODUCTS]).apps


def make_old_batch(apps, *, mode, version, removed=False, generation=1):
    category = apps.get_model("commerce", "Category").objects.create(slug="veg")
    product = apps.get_model("commerce", "Product").objects.create(
        category=category,
        sku="VEG",
        slug="veg",
        sale_mode=mode,
        min_order_quantity=100 if mode == "weight" else None,
        unit_size=1 if mode == "weight" else Decimal("0.500"),
        unit_label_vi="kg" if mode == "weight" else "gói",
        unit_label_en="kg" if mode == "weight" else "pack",
        retail_price_vnd=12000,
        version=version,
    )
    farm = apps.get_model("farms", "Farm").objects.create(name_vi="Vườn", name_en="Farm")
    source = apps.get_model("farms", "FarmProduct").objects.create(
        farm=farm,
        product=product,
        is_active=not removed,
        removed_at=timezone.now() if removed else None,
        supply_generation=generation,
    )
    today = timezone.localdate()
    batch = apps.get_model("farms", "FarmProductStockBatch").objects.create(
        farm_product=source,
        quantity_units=37,
        start_date=today,
        end_date=today,
    )
    return product, source, batch


@pytest.mark.parametrize(
    ("mode", "case"),
    [
        ("unit", "current"),
        ("weight", "never_edited"),
        ("unit", "updated_before_batch"),
        ("weight", "updated_before_removal"),
    ],
)
def test_backfills_proven_configuration_and_keeps_batch_data(mode, case):
    apps = old_schema()
    try:
        version = 1 if case == "never_edited" else 3
        product, source, batch = make_old_batch(
            apps,
            mode=mode,
            version=version,
            generation=2 if case in {"never_edited", "updated_before_batch"} else 1,
            removed=case == "updated_before_removal",
        )
        products = type(product).objects.filter(pk=product.pk)
        if case in {"current", "never_edited"}:
            products.update(updated_at=batch.created_at + timedelta(days=1))
        if case == "updated_before_removal":
            type(batch).objects.filter(pk=batch.pk).update(
                created_at=product.created_at - timedelta(days=1)
            )
            products.update(updated_at=source.removed_at - timedelta(microseconds=1))
        before = type(batch).objects.values().get(pk=batch.pk)
        executor = MigrationExecutor(connection)
        executor.migrate([SNAPSHOTS])
        new_apps = executor.loader.project_state([SNAPSHOTS]).apps
        saved = (
            new_apps.get_model("farms", "FarmProductStockBatch").objects.values().get(pk=batch.pk)
        )
        assert {key: saved[key] for key in before} == before
        assert saved["sale_mode_snapshot"] == mode
        assert saved["unit_size_snapshot"] == product.unit_size
        assert saved["unit_label_vi_snapshot"] == product.unit_label_vi
        assert saved["unit_label_en_snapshot"] == product.unit_label_en
        if case == "never_edited":
            products.update(sale_mode="unit", min_order_quantity=None)
            try:
                with pytest.raises(RuntimeError, match="Rollback would lose history"):
                    MigrationExecutor(connection).migrate([PREVIOUS, PRODUCTS])
            finally:
                products.update(sale_mode=mode, min_order_quantity=product.min_order_quantity)
    finally:
        MigrationExecutor(connection).migrate([SNAPSHOTS])


@pytest.mark.parametrize("removed", [True, False])
def test_refuses_ambiguous_historical_batch_before_creating_columns(removed):
    apps = old_schema()
    product, source, batch = make_old_batch(
        apps,
        mode="weight",
        version=2,
        removed=removed,
        generation=1 if removed else 2,
    )
    products = type(product).objects.filter(pk=product.pk)
    products.update(updated_at=batch.created_at + timedelta(days=1))
    before = type(batch).objects.values().get(pk=batch.pk)
    try:
        with pytest.raises(RuntimeError, match=f"Original stock batch units.*{batch.pk}"):
            MigrationExecutor(connection).migrate([SNAPSHOTS])
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(
                cursor, type(batch)._meta.db_table
            )
        assert "sale_mode_snapshot" not in {col.name for col in columns}
        assert type(batch).objects.values().get(pk=batch.pk) == before
        assert SNAPSHOTS not in MigrationExecutor(connection).loader.applied_migrations
    finally:
        products.update(
            updated_at=min(batch.created_at, source.removed_at or batch.created_at)
            - timedelta(seconds=1)
        )
        MigrationExecutor(connection).migrate([SNAPSHOTS])
