"""Capture native pytest node IDs, including parameter IDs and setup skips."""

import json
import os
from collections import defaultdict
from contextlib import redirect_stdout
from io import StringIO
from time import perf_counter

import pytest

from scripts.ci_pytest import check_nodes, paths, test_file


class Reports:
    def __init__(self, expected=None):
        self.expected = expected
        self.collected = []
        self.database_files = set()
        self.finished = []
        self.seconds = defaultdict(float)
        self.database_setup = 0.0

    def pytest_collection_finish(self, session):
        # Use the same database selection as django_db_setup in pinned pytest-django.
        from pytest_django.fixtures import _get_databases_for_test

        self.collected = [item.nodeid for item in session.items]
        if self.expected is not None:
            check_nodes(self.expected, self.collected)
        self.database_files = {
            test_file(item.nodeid)
            for item in session.items
            if "default" in _get_databases_for_test(item)[0]
        }
        if self.expected is not None and not self.database_files:
            raise pytest.UsageError("Shard has no database tests")

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef):
        if fixturedef.argname != "django_db_setup":
            return (yield)
        # Database creation is a per-runner cost, not work belonging to the first file.
        start = perf_counter()
        result = yield
        self.database_setup = perf_counter() - start
        return result

    def pytest_runtest_logreport(self, report):
        seconds = report.duration
        if report.when == "setup":
            seconds = max(0, seconds - self.database_setup)
            self.database_setup = 0.0
        self.seconds[test_file(report.nodeid)] += seconds
        if report.when == "call" or (report.when == "setup" and report.skipped):
            self.finished.append(report.nodeid)


def collect_tests(files, output):
    reports = Reports()
    args = ["-W", "error", "--collect-only", "-q", "--color=no"]
    if os.getenv("DB_ENGINE") == "mysql":
        args.extend(["-p", "scripts.ci_mysql"])
    with redirect_stdout(StringIO()) as stdout:
        status = pytest.main([*args, "--", *files], plugins=[reports])
    if status:
        raise SystemExit(stdout.getvalue() or "pytest collection failed")
    output.write_text(
        json.dumps({"nodes": reports.collected, "database_files": sorted(reports.database_files)})
    )


def run_tests(expected, directory):
    check_nodes(expected, expected)
    directory.mkdir(parents=True, exist_ok=True)
    reports = Reports(expected)
    status = pytest.main(
        [
            "-p",
            "scripts.ci_mysql",
            "-W",
            "error",
            "-v",
            "-rs",
            "-o",
            "faulthandler_timeout=120",
            "--durations=30",
            "--durations-min=1",
            f"--junitxml={directory / 'pytest.xml'}",
            "--",
            *paths(expected),
        ],
        plugins=[reports],
    )
    if status:
        raise SystemExit(status)
    check_nodes(expected, reports.finished)
    (directory / "results.json").write_text(
        json.dumps({"nodes": reports.finished, "seconds": reports.seconds})
    )
