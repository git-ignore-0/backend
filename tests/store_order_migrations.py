"""Migration helpers for tests that write Store orders on an older schema.

commerce 0024 (deliver, then pay), 0025 (order lifecycle) and memberships 0049 (no Store
vouchers) run with no Store orders: orders written on an older schema break their rules
(0021 gave every order a payment method; 0025 adds the order source and the ordered
amounts; 0049 drops the voucher usage of orders). Tests check old orders on an older
schema, then drop them to reach the latest schema.
"""

from django.db.migrations.executor import MigrationExecutor

BEFORE_PAYMENT_AFTER_DELIVERY = ("commerce", "0023_store_order_soft_delete")
PAYMENT_AFTER_DELIVERY = ("commerce", "0024_payment_after_delivery")
ORDER_LIFECYCLE = ("commerce", "0025_store_order_lifecycle")
BEFORE_STORE_COUPONS_REMOVED = ("memberships", "0048_user_csa_finalize")
STORE_COUPONS_REMOVED = ("memberships", "0049_remove_store_coupon_usage")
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


def _with_commerce_at(executor, commerce):
    """Every app at its latest migration, except commerce at ``commerce``.

    memberships stops before 0049, which needs the Store orders gone as well.
    """
    pinned = {"commerce": commerce, "memberships": BEFORE_STORE_COUPONS_REMOVED}
    return [pinned.get(app, (app, name)) for app, name in executor.loader.graph.leaf_nodes()]


def before_payment_after_delivery(executor):
    """Every app at its latest migration, except commerce just before 0024."""
    return _with_commerce_at(executor, BEFORE_PAYMENT_AFTER_DELIVERY)


def before_order_lifecycle(executor):
    """Every app at its latest migration, except commerce just before 0025 (and memberships
    before 0049)."""
    return _with_commerce_at(executor, PAYMENT_AFTER_DELIVERY)


def _migrate_commerce_to(connection, commerce):
    # Django runs a plan in one direction only: step back first, then forward.
    if STORE_COUPONS_REMOVED in MigrationExecutor(connection).loader.applied_migrations:
        MigrationExecutor(connection).migrate([BEFORE_STORE_COUPONS_REMOVED])
    MigrationExecutor(connection).migrate([commerce])
    executor = MigrationExecutor(connection)
    target = _with_commerce_at(executor, commerce)
    executor.migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


def migrate_before_payment_after_delivery(connection):
    """Migrate to the schema just before 0024 and return its historical apps."""
    return _migrate_commerce_to(connection, BEFORE_PAYMENT_AFTER_DELIVERY)


def _drop_orders(apps):
    """Delete the test's orders, with the voucher and CSA usage that points at them."""
    coupon_usage = apps.get_model("memberships", "CouponUsage")
    if any(field.name == "store_order" for field in coupon_usage._meta.fields):
        coupon_usage.objects.filter(store_order__isnull=False).delete()
    usage = apps.get_model("memberships", "MembershipUsageOrder").objects.filter(
        store_order__isnull=False
    )
    for name, link in (
        ("MembershipUsageReversal", "order__in"),
        ("MembershipUsageAllocation", "line__order__in"),
        ("MembershipUsageLine", "order__in"),
    ):
        apps.get_model("memberships", name).objects.filter(**{link: usage}).delete()
    usage.delete()
    apps.get_model("memberships", "CSASelection").objects.update(order=None)
    for name in ORDER_MODELS:
        apps.get_model("commerce", name).objects.all().delete()


def migrate_to_latest(connection):
    """Migrate every app to its latest migration, dropping orders written on an older schema."""
    applied = MigrationExecutor(connection).loader.applied_migrations
    if ORDER_LIFECYCLE not in applied or STORE_COUPONS_REMOVED not in applied:
        # Each step only goes back, so it never mixes directions in one plan.
        if ORDER_LIFECYCLE in applied:
            MigrationExecutor(connection).migrate([PAYMENT_AFTER_DELIVERY])
        if STORE_COUPONS_REMOVED in applied:
            MigrationExecutor(connection).migrate([BEFORE_STORE_COUPONS_REMOVED])
        executor = MigrationExecutor(connection)
        _drop_orders(executor._create_project_state(with_applied_migrations=True).apps)
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
