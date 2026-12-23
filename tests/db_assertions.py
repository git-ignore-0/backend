from contextlib import contextmanager

import pytest
from django.db import DatabaseError, DataError, IntegrityError, connection, transaction


@contextmanager
def rejected_by_check(rows, constraint):
    before = list(rows.values())
    # Connector/Python maps MySQL CHECK failures (3819) to DatabaseError.
    mysql = connection.vendor == "mysql"
    expected = DatabaseError if mysql else IntegrityError
    with pytest.raises(expected, match=constraint) as caught, transaction.atomic():
        yield
    if mysql:
        assert type(caught.value) is DatabaseError
        assert caught.value.args[0] == 3819
        assert caught.value.args[2] == "HY000"
    assert list(rows.values()) == before


@contextmanager
def rejected_negative_value(rows, column):
    before = list(rows.values())
    # MySQL rejects negative values in unsigned columns before evaluating CHECKs.
    mysql = connection.vendor == "mysql"
    expected = DataError if mysql else IntegrityError
    message = (
        f"Out of range value for column '{column}'"
        if mysql
        else f"CHECK constraint failed: {column}"
    )
    with pytest.raises(expected, match=message) as caught, transaction.atomic():
        yield
    if mysql:
        assert caught.value.args[0] == 1264
        assert caught.value.args[2] == "22003"
    assert list(rows.values()) == before
