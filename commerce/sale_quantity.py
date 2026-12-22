from django.db import models

STORE_CHECKOUT_MAX_QUANTITY = 999
MAX_BASE_QUANTITY = 2_147_483_647
DEFAULT_WEIGHT_MINIMUM = 100
GRAMS_PER_KILOGRAM = 1_000


class SaleMode(models.TextChoices):
    UNIT = "unit", "Unit"
    WEIGHT = "weight", "Weight"


def price_basis_quantity(sale_mode):
    return GRAMS_PER_KILOGRAM if sale_mode == SaleMode.WEIGHT else 1


def _half_up_numerator(quantity, price_vnd, basis):
    return quantity * price_vnd + basis // 2


def line_subtotal_vnd(sale_mode, quantity, price_vnd):
    basis = price_basis_quantity(sale_mode)
    return _half_up_numerator(quantity, price_vnd, basis) // basis


def maximum_line_quantity(sale_mode):
    """The most one line may hold: a sanity cap, since stock usually binds first."""
    return MAX_BASE_QUANTITY if sale_mode == SaleMode.WEIGHT else STORE_CHECKOUT_MAX_QUANTITY


def purchase_quantity_bounds(product):
    minimum = product.min_order_quantity if product.sale_mode == SaleMode.WEIGHT else 1
    return minimum, maximum_line_quantity(product.sale_mode)


class _IntegerDivision(models.Func):
    output_field = models.BigIntegerField()
    arg_joiner = " / "
    template = "(%(expressions)s)"

    def as_mysql(self, compiler, connection, **extra_context):
        return self.as_sql(compiler, connection, arg_joiner=" DIV ", **extra_context)


def minimum_order_price_expression():
    # The numerator fits in signed 64-bit within public catalog price and quantity bounds.
    rounded_weight_numerator = _half_up_numerator(
        models.F("min_order_quantity"), models.F("retail_price_vnd"), GRAMS_PER_KILOGRAM
    )
    return models.Case(
        models.When(
            sale_mode=SaleMode.WEIGHT,
            then=_IntegerDivision(rounded_weight_numerator, GRAMS_PER_KILOGRAM),
        ),
        default=models.F("retail_price_vnd"),
        output_field=models.BigIntegerField(),
    )
