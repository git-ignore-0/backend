"""What returned goods are worth. The only place that computes it; clients show the result."""


def _line_discounts(discount_vnd, lines):
    """Share the order's discount by what each line cost in cash, in whole VND.

    Rounding leaves a few VND over; they go to the last lines that can still take them, so
    the shares always add up to the discount and no line is discounted below zero.
    """
    subtotal = sum(line.cash_subtotal_vnd for line in lines)
    if not subtotal:
        return {line.pk: 0 for line in lines}
    shares = {line.pk: discount_vnd * line.cash_subtotal_vnd // subtotal for line in lines}
    left = discount_vnd - sum(shares.values())
    for line in reversed(lines):
        extra = min(left, line.cash_subtotal_vnd - shares[line.pk])
        shares[line.pk] += extra
        left -= extra
    return shares


def line_refunds(*, discount_vnd, lines, quantities):
    """VND per returned line: what was paid after the discount, never shipping.

    ``lines`` are all the order's lines, as the discount covers them together; ``quantities``
    maps the returned ones to how much comes back. Units paid with CSA points come back
    first, at the sale price when ordered.
    """
    discounts = _line_discounts(discount_vnd, lines)
    refunds = {}
    for line in lines:
        if line.pk not in quantities:
            continue
        quantity = quantities[line.pk]
        by_points = min(quantity, line.quota_quantity)
        by_cash = quantity - by_points
        refunds[line.pk] = by_points * line.unit_price_vnd_snapshot
        if by_cash:
            paid = line.cash_subtotal_vnd - discounts[line.pk]
            refunds[line.pk] += paid * by_cash // line.cash_quantity
    return refunds
