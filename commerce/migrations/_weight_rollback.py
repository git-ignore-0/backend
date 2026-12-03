from django.db import connections
from django.db.migrations.loader import MigrationLoader

SALE_MODE_MIGRATION = ("commerce", "0019_product_sale_mode")
FARM_REQUEST_MIGRATION = ("farms", "0009_farmer_supply_requests")


def assert_weight_rollback_safe(apps, connection):
    def check(model, **condition):
        if model.objects.using(connection.alias).filter(**condition).exists():
            raise RuntimeError(f"WEIGHT data in {model._meta.label} requires the sale mode schema.")

    check(apps.get_model("commerce", "Product"), sale_mode="weight")
    check(apps.get_model("commerce", "StoreOrderLine"), sale_mode_snapshot="weight")
    check(apps.get_model("content", "AdminCreationReceipt"), resource_scope__sale_mode="weight")

    try:
        items = apps.get_model("farms", "FarmSupplyRequestItem")
    except LookupError:
        # Farm requests are independent of 0019 and may be absent from its historical state.
        if "farms_farmsupplyrequestitem" not in connection.introspection.table_names():
            items = None
        else:
            request_state = MigrationLoader(connection).project_state([FARM_REQUEST_MIGRATION])
            items = request_state.apps.get_model("farms", "FarmSupplyRequestItem")
    if items is not None:
        check(items, product_snapshot__sale_mode="weight")

    batch = apps.get_model("farms", "FarmProductStockBatch")
    if hasattr(batch, "sale_mode_snapshot"):
        check(batch, sale_mode_snapshot="weight")


def guard_weight_rollback_plan(sender, *, using, apps, plan, **kwargs):
    if any(
        backwards and (migration.app_label, migration.name) == SALE_MODE_MIGRATION
        for migration, backwards in plan
    ):
        # MySQL commits DDL implicitly. Check while all applied history is still readable.
        assert_weight_rollback_safe(apps, connections[using])
