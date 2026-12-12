"""Coupon eligibility and exact VND quote arithmetic for CSA purchases and Store orders."""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.utils import timezone

from memberships.models import CSACoupon
from memberships.pricing import parse_whole_vnd


class CouponError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def normalize_coupon_code(value):
    if not isinstance(value, str):
        raise CouponError("coupon_invalid")
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,63}", code):
        raise CouponError("coupon_invalid")
    return code


def coupon_for_code(value, *, lock=False):
    code = normalize_coupon_code(value)
    queryset = CSACoupon.objects.select_for_update() if lock else CSACoupon.objects
    try:
        return queryset.get(code__iexact=code)
    except CSACoupon.DoesNotExist as error:
        raise CouponError("coupon_invalid") from error


def _whole_vnd(value):
    try:
        return parse_whole_vnd(value)
    except ValueError as error:
        raise CouponError("coupon_invalid_value") from error


def _coupon_amounts(*, discount_type, discount_value, maximum_discount, base):
    """Validate the terms and round once, before applying the source's spending limit."""
    try:
        value = Decimal(str(discount_value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise CouponError("coupon_invalid_value") from error
    if not value.is_finite() or value <= 0:
        raise CouponError("coupon_invalid_value")
    if discount_type == CSACoupon.DiscountType.PERCENT:
        if value > 100:
            raise CouponError("coupon_invalid_value")
        discount = (base * value / Decimal(100)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if maximum_discount is not None:
            if maximum_discount <= 0:
                raise CouponError("coupon_invalid_value")
            discount = min(discount, maximum_discount)
    elif discount_type == CSACoupon.DiscountType.FIXED:
        if value != value.to_integral_value() or maximum_discount is not None:
            raise CouponError("coupon_invalid_value")
        discount = value
    else:
        raise CouponError("coupon_invalid_value")
    return value, discount


def calculate_coupon_discount(
    *, discount_type, discount_value, maximum_discount_amount, initial_payment_amount
):
    """CSA requires a positive discount that fits within the first payment."""
    first = _whole_vnd(initial_payment_amount)
    maximum_discount = (
        None if maximum_discount_amount is None else _whole_vnd(maximum_discount_amount)
    )
    value, discount = _coupon_amounts(
        discount_type=discount_type,
        discount_value=discount_value,
        maximum_discount=maximum_discount,
        base=first,
    )
    if discount <= 0 or discount > first:
        raise CouponError("coupon_invalid_value")
    return first, value, maximum_discount, discount.quantize(Decimal(1))


def coupon_quote_snapshot(
    *, coupon, package_id, price_option_id, plan, now, check_availability=True
):
    check_coupon_availability(
        coupon=coupon, scope="csa", now=now, check_availability=check_availability
    )
    if (
        (coupon.package_ids and str(package_id) not in coupon.package_ids)
        or (
            not coupon.package_ids
            and coupon.package_id
            and str(coupon.package_id) != str(package_id)
        )
        or (coupon.price_option_ids and str(price_option_id) not in coupon.price_option_ids)
        or (
            not coupon.price_option_ids
            and coupon.price_option_id
            and str(coupon.price_option_id) != str(price_option_id)
        )
        or (coupon.payment_types and plan["payment_type"] not in coupon.payment_types)
        or (
            not coupon.payment_types
            and coupon.payment_type
            and coupon.payment_type != plan["payment_type"]
        )
        or (
            coupon.installment_counts and plan["installment_count"] not in coupon.installment_counts
        )
        or (
            not coupon.installment_counts
            and coupon.installment_count
            and coupon.installment_count != plan["installment_count"]
        )
    ):
        raise CouponError("coupon_not_applicable")
    total = _whole_vnd(plan["total_amount"])
    if coupon.minimum_amount is not None and total < coupon.minimum_amount:
        raise CouponError("coupon_minimum_amount_not_met")
    first, value, maximum_discount, discount = calculate_coupon_discount(
        discount_type=coupon.discount_type,
        discount_value=coupon.discount_value,
        maximum_discount_amount=coupon.maximum_discount_amount,
        initial_payment_amount=plan["initial_payment_amount"],
    )
    return {
        "coupon_code": coupon.code,
        "discount_type": coupon.discount_type,
        "discount_value": format(value, "f"),
        "maximum_discount_amount": (
            format(maximum_discount, "f") if maximum_discount is not None else None
        ),
        "discount_amount": format(discount, "f"),
        "contract_total_before_discount": str(_whole_vnd(plan["contract_total"])),
        "payment_plan_total_before_discount": format(total, "f"),
        "customer_payable_total": format(total - discount, "f"),
        "initial_payment_before_discount": format(first, "f"),
        "initial_payment_after_discount": format(first - discount, "f"),
    }


def discounted_plan(plan, snapshot):
    rows = []
    for row in plan["installments"]:
        before = _whole_vnd(row["amount"])
        discount = Decimal(snapshot["discount_amount"]) if row["sequence"] == 1 else Decimal(0)
        rows.append(
            {
                "sequence": row["sequence"],
                "amount": format(before - discount, "f"),
                "cycle_count": row["cycle_count"],
                "amount_before_discount": format(before, "f"),
                "discount_amount": format(discount, "f"),
                "amount_after_discount": format(before - discount, "f"),
                "months_covered": row["cycle_count"],
            }
        )
    return rows


def check_coupon_availability(*, coupon, scope, now, check_availability=True):
    if coupon.application_scope not in {scope, "both"}:
        raise CouponError("coupon_scope_mismatch")
    if not check_availability:
        return
    if not coupon.is_active:
        raise CouponError("coupon_inactive")
    if now < coupon.starts_at:
        raise CouponError("coupon_not_started")
    if now >= coupon.expires_at:
        raise CouponError("coupon_expired")
    if coupon.used_count >= coupon.usage_limit:
        raise CouponError("coupon_usage_exhausted")


def check_coupon_customer(*, coupon, user):
    from memberships.models import CouponUsage

    if user is None or not user.is_authenticated:
        raise CouponError("coupon_authentication_required")
    if CouponUsage.objects.filter(coupon=coupon, user=user, released_at__isnull=True).exists():
        raise CouponError("coupon_already_used")


def store_coupon_snapshot(coupon):
    """The terms a Store order keeps, so later coupon edits do not change its discount."""
    maximum = coupon.maximum_discount_amount
    return {
        "code": coupon.code,
        "discount_type": coupon.discount_type,
        "discount_value": format(
            Decimal(str(coupon.discount_value)).quantize(Decimal("0.01")), "f"
        ),
        "maximum_discount_amount": None if maximum is None else format(maximum, "f"),
    }


def store_discount_vnd(snapshot, *, subtotal_vnd):
    """Discount on the cash goods of a Store order, never more than the goods themselves."""
    base = Decimal(subtotal_vnd)
    maximum = snapshot["maximum_discount_amount"]
    _, discount = _coupon_amounts(
        discount_type=snapshot["discount_type"],
        discount_value=snapshot["discount_value"],
        maximum_discount=None if maximum is None else Decimal(maximum),
        base=base,
    )
    return int(min(discount, base))


def store_coupon_quote(*, code, user, subtotal_vnd, lock=False):
    """Check that this buyer may use the code on these goods and price the discount."""
    # Guests are refused before the lookup, so they learn nothing about which codes exist.
    if user is None or not user.is_authenticated:
        raise CouponError("coupon_authentication_required")
    coupon = coupon_for_code(code, lock=lock)
    # Read the clock after the row lock: the code may have expired while we waited for it.
    check_coupon_availability(coupon=coupon, scope="store", now=timezone.now())
    check_coupon_customer(coupon=coupon, user=user)
    if coupon.minimum_amount is not None and subtotal_vnd < coupon.minimum_amount:
        raise CouponError("coupon_minimum_amount_not_met")
    snapshot = store_coupon_snapshot(coupon)
    discount = store_discount_vnd(snapshot, subtotal_vnd=subtotal_vnd)
    if discount <= 0:
        raise CouponError("coupon_invalid_value")
    return coupon, snapshot, discount
