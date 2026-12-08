"""Migration helpers for tests that write Store orders on an older schema.

commerce 0024 (deliver, then pay) runs on an empty order table: orders written on
an older schema break its payment rules (0021 gave every order a payment method).
Tests check old orders on the schema just before 0024, then drop them to reach the
latest schema.
"""

from django.db.migrations.executor import MigrationExecutor

BEFORE_PAYMENT_AFTER_DELIVERY = ("commerce", "0023_store_order_soft_delete")
PAYMENT_AFTER_DELIVERY = ("commerce", "0024_payment_after_delivery")
# Deleted children first: every link to an order or its lines is PROTECT.
ORDER_MODELS = (
    "StoreStockMovement",
    "StoreStockAllocation",
    "StoreStockReservation",
    "StoreQuotaReservation",
    "StoreOrderAction",
    "StoreGuestLookupSession",
    "StoreOrderLine",
    "StoreOrder",
)


def before_payment_after_delivery(executor):
    """Every app at its latest migration, except commerce just before 0024."""
    return [
        BEFORE_PAYMENT_AFTER_DELIVERY if app == "commerce" else (app, name)
        for app, name in executor.loader.graph.leaf_nodes()
    ]


def migrate_before_payment_after_delivery(connection):
    """Migrate to the schema just before 0024 and return its historical apps."""
    executor = MigrationExecutor(connection)
    target = before_payment_after_delivery(executor)
    executor.migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


def migrate_to_latest(connection):
    """Migrate every app to its latest migration, dropping orders written before 0024."""
    executor = MigrationExecutor(connection)
    if PAYMENT_AFTER_DELIVERY not in executor.loader.applied_migrations:
        apps = migrate_before_payment_after_delivery(connection)
        for name in ORDER_MODELS:
            apps.get_model("commerce", name).objects.all().delete()
        executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
