"""Build the GitHub Actions matrix using pytest's own file selection options."""

import json
import shlex

# Approximate file timings from dev run 50707102211. Keep module fixtures together.
# New files and smaller migration tests stay in the default discovery job.
MIGRATION_GROUPS = {
    "migrations-a": (
        "tests/test_csa_delivery_date.py",
        "tests/test_fractional_csa_migrations.py",
        "tests/test_identity_phone_migration.py",
        "tests/test_memberships.py",
        "tests/test_product_status_migration.py",
        "tests/test_store_delivery.py",
        "tests/test_store_orders.py",
        "tests/test_user_csa_unification_migration.py",
        "tests/test_voucher_migrations.py",
    ),
    "migrations-b": (
        "tests/test_csa_contracts.py",
        "tests/test_csa_customers.py",
        "tests/test_farm_product_lifecycle_migration.py",
        "tests/test_farms_migration.py",
        "tests/test_legacy_supply_repair.py",
        "tests/test_product_rich_descriptions.py",
        "tests/test_stock_batch_snapshot_migration.py",
        "tests/test_user_csa_unification_preflight.py",
        "tests/test_weight_migration.py",
    ),
}


def build_matrix(groups):
    assigned = set()
    matrix = []
    for name, paths in groups.items():
        if not paths or name == "business":
            raise ValueError(f"Invalid pytest group: {name}")
        for path in paths:
            if path in assigned:
                raise ValueError(f"Duplicate pytest assignment: {path}")
            assigned.add(path)
        matrix.append({"name": name, "args": shlex.join(paths)})

    ignores = [f"--ignore={path}" for path in sorted(assigned)]
    return [{"name": "business", "args": shlex.join(ignores)}, *matrix]


if __name__ == "__main__":
    print(json.dumps(build_matrix(MIGRATION_GROUPS)))
