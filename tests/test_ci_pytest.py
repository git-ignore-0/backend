import shlex
from pathlib import Path

import pytest

from scripts.ci_pytest import MIGRATION_GROUPS, build_matrix


def test_business_excludes_exactly_the_files_run_in_migration_jobs():
    matrix = build_matrix(MIGRATION_GROUPS)
    jobs = {job["name"]: shlex.split(job["args"]) for job in matrix}
    assert len(matrix) == len(jobs) == 3
    excluded = jobs.pop("business")
    files = [path for group in jobs.values() for path in group]
    assert all(jobs.values())
    assert len(files) == len(set(files))
    assert sorted(excluded) == sorted(f"--ignore={path}" for path in files)
    root = Path(__file__).resolve().parents[1]
    assert all((root / path).is_file() for path in files)


def test_rejects_files_assigned_to_multiple_groups():
    with pytest.raises(ValueError, match="tests/test_orders.py"):
        build_matrix({"a": ["tests/test_orders.py"], "b": ["tests/test_orders.py"]})
