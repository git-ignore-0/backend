"""Server-side list sorting with `<column>_<asc|desc>` values."""

from django.db.models import F


def sort_choices(columns):
    return [f"{column}_{direction}" for column in columns for direction in ("asc", "desc")]


def sort_ordering(sort, columns, *, nullable=()):
    """Order by the chosen column, then by id in the same direction so pages stay stable.

    `columns` maps public column names to fields. Name nullable ones to keep empty
    values last: forcing that elsewhere would stop MySQL from using an index.
    """
    column, _, direction = sort.rpartition("_")
    descending = direction == "desc"
    field = F(columns[column])
    tie_breaker = F("id")
    nulls_last = True if column in nullable else None
    if descending:
        return field.desc(nulls_last=nulls_last), tie_breaker.desc()
    return field.asc(nulls_last=nulls_last), tie_breaker.asc()
