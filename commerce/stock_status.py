"""The ``stock_status`` filter shared by the Admin stock reports and pickers."""

from django.db import models


class StockStatus(models.TextChoices):
    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    ALL = "all"


def matches_stock_status(status: str, quantity: int) -> bool:
    """Whether ``quantity``, in base units, belongs to the chosen ``status``."""
    if status == StockStatus.IN_STOCK:
        return quantity > 0
    if status == StockStatus.OUT_OF_STOCK:
        return quantity <= 0
    return True
