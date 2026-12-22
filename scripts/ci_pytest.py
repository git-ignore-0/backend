"""Build the GitHub Actions matrix using pytest's own file selection options."""

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections import Counter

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


def collect_node_ids(args):
    # A fresh process per group mirrors the workflow and avoids sharing pytest state.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-W", "error", "--collect-only", "-q", "--color=no"],
        env={**os.environ, "PYTEST_ADDOPTS": args},
        text=True,
        stdout=subprocess.PIPE,
    )
    if result.returncode:
        raise SystemExit(result.stdout or "pytest collection failed")
    nodes = [line for line in result.stdout.splitlines() if "::" in line]
    if not nodes:
        raise SystemExit("No pytest node IDs collected")
    return nodes


def verify_collection(matrix):
    full = Counter(collect_node_ids(""))
    grouped = Counter()
    for job in matrix:
        nodes = collect_node_ids(job["args"])
        print(f"{job['name']}: {len(nodes)}")
        grouped.update(nodes)
    duplicates = [node for node, count in grouped.items() if count > 1]
    if full != grouped or duplicates:
        raise SystemExit(
            f"Missing: {list(full - grouped)}, extra: {list(grouped - full)}, "
            f"duplicates: {duplicates}"
        )
    print(f"Verified {len(full)} unique tests")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-collection", action="store_true")
    matrix = build_matrix(MIGRATION_GROUPS)
    if parser.parse_args().verify_collection:
        verify_collection(matrix)
    else:
        print(json.dumps(matrix))
