import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import ci_mysql


def test_rejects_sqlite_or_wrong_database_before_setup():
    for field, value in (
        ("ENGINE", "django.db.backends.sqlite3"),
        ("NAME", "other"),
        ("HOST", "db"),
        ("USER", "root"),
        ("PORT", ""),
        ("PORT", "0"),
        ("PORT", "65536"),
        ("PORT", "mysql"),
        ("PORT", None),
    ):
        with pytest.raises(pytest.UsageError, match=field):
            ci_mysql.check_target({**ci_mysql.TARGET, "PORT": "3306", field: value}, "test_nfv_ci")


def test_mysql_contract_accepts_host_suffix_and_rejects_drift():
    actual = dict(ci_mysql.EXPECTED, version="8.0.46-0ubuntu0.24.04.6")
    ci_mysql.check_session(actual)
    for key in actual:
        with pytest.raises(pytest.UsageError, match=key):
            ci_mysql.check_session({**actual, key: "wrong"})


@pytest.mark.parametrize(("node", "reason"), ci_mysql.SQLITE_SKIPS.items())
def test_only_the_expected_node_and_skip_reason_are_allowed(node, reason):
    report = SimpleNamespace(
        nodeid=node, when="setup", skipped=True, longrepr=("file", 1, f"Skipped: {reason}")
    )
    ci_mysql.check_skip(report)
    assert report.skipped and not hasattr(report, "outcome")
    for phase in ("call", "teardown"):
        late_skip = SimpleNamespace(**vars(report))
        late_skip.when = phase
        ci_mysql.check_skip(late_skip)
        assert late_skip.outcome == "failed"
    report.longrepr = ("file", 1, "Skipped: missing row locks")
    ci_mysql.check_skip(report)
    assert report.outcome == "failed"
    assert "missing row locks" in report.longrepr


def test_new_or_module_level_skip_fails():
    report = SimpleNamespace(
        nodeid="tests/new.py", skipped=True, longrepr=("file", 1, "Skipped: SQLite schema race")
    )
    ci_mysql.check_skip(report)
    assert report.outcome == "failed"


@pytest.mark.parametrize("name", ["nfv_ci", "test_other", ""])
def test_wrong_test_database_rejected_before_creation(name):
    with pytest.raises(pytest.UsageError, match="test_nfv_ci"):
        ci_mysql.check_target({**ci_mysql.TARGET, "PORT": "3306"}, name)


def test_migrated_tables_must_exist_and_match_mysql_defaults():
    valid = ("InnoDB", "utf8mb4_0900_ai_ci")
    ci_mysql.check_tables([valid])
    for rows in ([], [valid, ("MyISAM", valid[1])], [("InnoDB", "utf8mb4_bin")]):
        with pytest.raises(pytest.UsageError, match="table"):
            ci_mysql.check_tables(rows)


def run_plugin(tmp_path, source, **overrides):
    path = tmp_path / "test_probe.py"
    path.write_text(source)
    env = dict(
        os.environ,
        DB_ENGINE="mysql",
        DB_NAME="nfv_ci",
        DB_USER="nfv_ci",
        DB_PASSWORD="unused",
        DB_HOST="127.0.0.1",
        DB_PORT="1",
    )
    env.pop("PYTEST_ADDOPTS", None)
    env.update(overrides)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.ci_mysql",
            "-p",
            "no:cacheprovider",
            "-W",
            "error",
            "-q",
            "-c",
            "pyproject.toml",
            str(path),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("DB_PORT", "", "PORT"),
        ("DB_ENGINE", "sqlite", "ENGINE"),
    ],
)
def test_cli_invalid_target_aborts_before_collection(tmp_path, key, value, error):
    result = run_plugin(tmp_path, "raise AssertionError('collected')", **{key: value})
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert error in result.stdout and "collected" not in result.stdout


def test_cli_unexpected_collection_skip_fails(tmp_path):
    result = run_plugin(tmp_path, 'import pytest\npytest.skip("module", allow_module_level=True)')
    assert result.returncode == pytest.ExitCode.INTERRUPTED, result.stdout
    assert "Unexpected MySQL skip" in result.stdout


def test_cli_unexpected_skips_fail_in_all_test_phases(tmp_path):
    # Keep the report hooks active while avoiding any database access in this subprocess.
    result = run_plugin(
        tmp_path,
        """
import pytest

@pytest.fixture(scope="session", autouse=True)
def verify_mysql():
    pass

@pytest.mark.skip(reason="unexpected setup")
def test_setup():
    pass

def test_call():
    pytest.skip("unexpected call")

@pytest.fixture
def cleanup():
    yield
    pytest.skip("unexpected teardown")

def test_teardown(cleanup):
    pass
""",
    )
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout
    for phase in ("setup", "call", "teardown"):
        assert f"unexpected {phase}" in result.stdout
    assert "1 failed" in result.stdout and "2 errors" in result.stdout
