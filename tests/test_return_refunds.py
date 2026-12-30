"""What each returned product is worth: spec section 3.4."""

import uuid
from types import SimpleNamespace

import pytest

from commerce.return_refunds import line_refunds


def line(price, points, cash, subtotal):
    return SimpleNamespace(
        pk=uuid.uuid4(),
        unit_price_vnd_snapshot=price,
        quota_quantity=points,
        cash_quantity=cash,
        cash_subtotal_vnd=subtotal,
    )


@pytest.mark.parametrize(
    "price,points,cash,subtotal,discount,returned,refund",
    [
        (100_000, 0, 1, 100_000, 10_000, 1, 90_000),
        (25_000, 2, 0, 0, 0, 1, 25_000),
        (25_000, 2, 1, 25_000, 2_500, 1, 25_000),
        (25_000, 2, 1, 25_000, 2_500, 3, 72_500),
        # 1,000 g at a price per kg.
        (180_000, 0, 1_000, 180_000, 0, 300, 54_000),
    ],
)
def test_refund_table(price, points, cash, subtotal, discount, returned, refund):
    item = line(price, points, cash, subtotal)
    assert line_refunds(discount_vnd=discount, lines=[item], quantities={item.pk: returned}) == {
        item.pk: refund
    }


def test_discount_is_shared_by_cash_and_adds_up():
    lines = [line(10_000, 0, 1, 10_000), line(5_000, 1, 0, 0), line(20_000, 0, 1, 20_000)]
    result = line_refunds(discount_vnd=1_000, lines=lines, quantities={x.pk: 1 for x in lines})
    assert list(result.values()) == [9_667, 5_000, 19_333]


def test_a_tiny_last_line_never_goes_below_zero():
    lines = [line(100, 0, 1, 100), line(100, 0, 1, 100), line(1, 0, 1, 1)]
    result = line_refunds(discount_vnd=200, lines=lines, quantities={x.pk: 1 for x in lines})
    assert list(result.values()) == [1, 0, 0]


def test_part_of_a_cash_line_rounds_down():
    item = line(100, 0, 3, 300)
    assert line_refunds(discount_vnd=200, lines=[item], quantities={item.pk: 1}) == {item.pk: 33}
