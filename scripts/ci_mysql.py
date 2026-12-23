"""MySQL checks loaded only by CI via pytest -p scripts.ci_mysql."""

import pytest
from django.conf import settings
from django.db import connection
from mysql.connector import __version__ as connector_version

TARGET = {
    "ENGINE": "config.db.backends.mysql_connector",
    "HOST": "127.0.0.1",
    "NAME": "nfv_ci",
    "USER": "nfv_ci",
}
EXPECTED = {
    "version": "8.0.46",
    "connector": "9.7.0",
    "db_name": "test_nfv_ci",
    "storage": "InnoDB",
    "charset": "utf8mb4",
    "db_collation": "utf8mb4_0900_ai_ci",
    "connection_collation": "utf8mb4_0900_ai_ci",
    "isolation_level": "READ-COMMITTED",
    "sql_mode": "STRICT_TRANS_TABLES",
    "autocommit": 1,
    "row_locks": True,
    "nowait": True,
}
SQLITE_SKIPS = {
    (
        "tests/test_identity_phones.py::"
        "test_simultaneous_equivalent_phones_hit_database_unique_constraint"
    ): "SQLite schema race",
    (
        "tests/test_shipping_api.py::test_concurrent_sqlite_admin_shipping_writes_retry_transaction"
    ): "SQLite read-to-write upgrade contention",
    (
        "tests/test_identity_phone_migration.py::"
        "test_email_preflight_respects_database_collation_before_ddl"
    ): "Portable collation simulation uses SQLite; actual MySQL metadata needs MySQL",
}


def check_target(database, test_name):
    for key, expected in TARGET.items():
        if database.get(key) != expected:
            raise pytest.UsageError(f"CI requires database {key}={expected}")

    port = str(database.get("PORT"))
    if not (port.isascii() and port.isdecimal() and len(port) <= 5 and 1 <= int(port) <= 65535):
        raise pytest.UsageError("CI requires a valid database PORT")
    if test_name == database["NAME"] or test_name != EXPECTED["db_name"]:
        raise pytest.UsageError(f"CI requires a separate test database {EXPECTED['db_name']}")


def pytest_sessionstart():
    # Resolve TEST.NAME exactly as Django will before it can create or drop a schema.
    check_target(settings.DATABASES["default"], connection.creation._get_test_db_name())


def check_session(actual):
    for key, expected in EXPECTED.items():
        value = actual[key]
        if key == "version":
            value = value.partition("-")[0]
        if value != expected:
            raise pytest.UsageError(f"MySQL {key}: expected {expected!r}, got {value!r}")


def check_tables(tables):
    if tables != [(EXPECTED["storage"], EXPECTED["db_collation"])]:
        raise pytest.UsageError(f"Unexpected MySQL table engines or collations: {tables}")


@pytest.fixture(scope="session", autouse=True)
def verify_mysql(django_db_setup, django_db_blocker):
    # Inspect the connection pytest will use after Django has created and migrated the schema.
    with django_db_blocker.unblock(), connection.cursor() as cursor:
        cursor.execute("""
            SELECT VERSION() AS version, DATABASE() AS db_name,
                   @@default_storage_engine AS storage, @@character_set_database AS charset,
                   @@collation_database AS db_collation,
                   @@collation_connection AS connection_collation,
                   @@session.transaction_isolation AS isolation_level,
                   @@session.sql_mode AS sql_mode, @@session.autocommit AS autocommit
        """)
        actual = dict(zip(cursor.column_names, cursor.fetchone(), strict=True))
        actual.update(
            connector=connector_version,
            row_locks=connection.features.has_select_for_update,
            nowait=connection.features.has_select_for_update_nowait,
        )
        cursor.execute("""
            SELECT DISTINCT ENGINE, TABLE_COLLATION FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'
        """)
        tables = cursor.fetchall()
    try:
        check_session(actual)
        check_tables(tables)
    except pytest.UsageError as error:
        pytest.exit(str(error), returncode=1)


def check_skip(report):
    if report.skipped:
        reason = report.longrepr
        if isinstance(reason, tuple):
            reason = reason[2].removeprefix("Skipped: ")
        if (
            getattr(report, "when", None) != "setup"
            or report.nodeid not in SQLITE_SKIPS
            or SQLITE_SKIPS[report.nodeid] != reason
        ):
            report.outcome = "failed"
            report.longrepr = f"Unexpected MySQL skip: {report.nodeid}: {reason}"


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport():
    report = yield
    check_skip(report)
    return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report():
    report = yield
    check_skip(report)
    return report


def pytest_runtest_logreport(report):
    # Emit phase timings as they finish, even if a later timeout prevents JUnit output.
    if report.duration >= 5:
        print(f"\n{report.when} {report.duration:.2f}s {report.nodeid}", flush=True)
