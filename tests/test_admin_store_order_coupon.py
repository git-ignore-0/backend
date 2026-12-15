"""Discount codes on orders an Admin records for a member: same rules as the website checkout."""

import pytest

from commerce.models import StoreOrder
from memberships.models import CouponUsage, CSACoupon
from tests.test_admin_store_order_creation import (
    ORDERS,
    QUOTE,
    confirm,
    create_recorded,
    recorded_body,
)
from tests.test_admin_store_order_creation import (
    buyer as buyer,
)
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_vouchers import make_coupon
from tests.test_store_workflow_api import act, prepare
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

# Two lines at 40,000 plus 25,000 shipping: 80,000 of goods, so a 10% code takes off 8,000.
GOODS, SHIPPING, DISCOUNT = 80_000, 25_000, 8_000


def coupon_body(product, buyer, code="SALE10", **changes):
    return recorded_body(product, buyer=buyer, coupon_code=code, **changes)


def error_code(response):
    return response.data["errors"][0]["code"]


def test_quote_takes_the_discount_off_the_goods_only(admin, buyer, store_product, payment_settings):
    make_coupon()
    data = admin.post(QUOTE, coupon_body(store_product, buyer), format="json").data["data"]
    assert data["coupon"]["code"] == "SALE10"
    assert data["subtotal_vnd"] == str(GOODS)
    assert data["discount_amount_vnd"] == str(DISCOUNT)
    assert data["total_vnd"] == str(GOODS - DISCOUNT + SHIPPING)


def test_a_quote_without_a_code_reports_no_discount(admin, buyer, store_product, payment_settings):
    data = admin.post(QUOTE, recorded_body(store_product, buyer=buyer), format="json").data["data"]
    assert data["coupon"] is None
    assert data["discount_amount_vnd"] == "0"
    assert data["total_vnd"] == str(GOODS + SHIPPING)


def test_create_keeps_the_terms_and_uses_the_code_once(
    admin, buyer, store_product, payment_settings
):
    coupon = make_coupon()
    data = create_recorded(admin, coupon_body(store_product, buyer))
    order = StoreOrder.objects.get(pk=data["id"])
    assert order.coupon_id == coupon.pk
    assert order.coupon_snapshot["code"] == "SALE10"
    assert (order.discount_amount_vnd, order.ordered_discount_amount_vnd) == (DISCOUNT, DISCOUNT)
    assert order.total_vnd == GOODS - DISCOUNT + SHIPPING
    assert data["coupon"]["code"] == "SALE10"
    coupon.refresh_from_db()
    assert coupon.used_count == 1
    assert CouponUsage.objects.get(store_order=order).user_id == buyer.pk


def test_cancelling_the_order_gives_the_use_back(admin, buyer, store_product, payment_settings):
    coupon = make_coupon()
    data = create_recorded(admin, coupon_body(store_product, buyer))
    assert act(admin, data, "cancel", reason="Khách đổi ý").status_code == 200
    coupon.refresh_from_db()
    assert coupon.used_count == 0
    assert CouponUsage.objects.get().released_at is not None


def test_deleting_the_order_gives_the_use_back(admin, buyer, store_product, payment_settings):
    coupon = make_coupon()
    data = create_recorded(admin, coupon_body(store_product, buyer))
    assert act(admin, data, "delete").status_code == 200
    coupon.refresh_from_db()
    assert coupon.used_count == 0
    assert CouponUsage.objects.get().released_at is not None


def test_preparing_the_order_keeps_the_discount(admin, buyer, store_product, payment_settings):
    make_coupon()
    data = create_recorded(admin, coupon_body(store_product, buyer))
    assert prepare(admin, data).status_code == 200
    order = StoreOrder.objects.get(pk=data["id"])
    assert order.discount_amount_vnd == DISCOUNT
    assert order.total_vnd == GOODS - DISCOUNT + SHIPPING


def test_the_code_is_part_of_what_the_admin_confirmed(
    admin, buyer, store_product, payment_settings
):
    make_coupon()
    make_coupon("SALE20", discount_value=20)
    payload = confirm(admin, coupon_body(store_product, buyer))
    response = admin.post(ORDERS, {**payload, "coupon_code": "SALE20"}, format="json")
    assert response.status_code == 409
    assert error_code(response) == "store_requote_required"
    assert not StoreOrder.objects.exists()


def test_the_same_member_cannot_use_a_code_twice(admin, buyer, store_product, payment_settings):
    make_coupon()
    create_recorded(admin, coupon_body(store_product, buyer))
    response = admin.post(QUOTE, coupon_body(store_product, buyer), format="json")
    assert error_code(response) == "coupon_already_used"
    assert response.status_code == 400


@pytest.mark.parametrize(
    "values,code",
    [
        ({"is_active": False}, "coupon_inactive"),
        ({"usage_limit": 1, "used_count": 1}, "coupon_usage_exhausted"),
        ({"minimum_amount": GOODS + 1}, "coupon_minimum_amount_not_met"),
        ({"application_scope": "csa"}, "coupon_scope_mismatch"),
    ],
)
def test_a_code_the_website_would_refuse_is_refused(
    admin, buyer, store_product, payment_settings, values, code
):
    make_coupon(**values)
    response = admin.post(QUOTE, coupon_body(store_product, buyer), format="json")
    assert error_code(response) == code
    assert response.status_code == 400


def test_an_unknown_code_is_refused(admin, buyer, store_product, payment_settings):
    response = admin.post(QUOTE, coupon_body(store_product, buyer, "NOPE"), format="json")
    assert error_code(response) == "coupon_invalid"


def test_the_goods_total_decides_the_minimum_after_the_admin_edits_prices(
    admin, buyer, store_product, payment_settings
):
    make_coupon(minimum_amount=GOODS)
    body = coupon_body(store_product, buyer)
    assert admin.post(QUOTE, body, format="json").status_code == 200
    body["lines"][0]["unit_price_vnd"] = "30000"
    response = admin.post(QUOTE, body, format="json")
    assert error_code(response) == "coupon_minimum_amount_not_met"


def test_a_code_that_stopped_working_after_the_quote_blocks_the_create(
    admin, buyer, store_product, payment_settings
):
    coupon = make_coupon()
    payload = confirm(admin, coupon_body(store_product, buyer))
    CSACoupon.objects.filter(pk=coupon.pk).update(is_active=False)
    response = admin.post(ORDERS, payload, format="json")
    assert error_code(response) == "coupon_inactive"
    assert not StoreOrder.objects.exists()


def test_guests_and_delivered_orders_take_no_code(admin, buyer, store_product, payment_settings):
    make_coupon()
    guest = recorded_body(store_product, coupon_code="SALE10")
    delivered = recorded_body(store_product, status="delivered", buyer=buyer, coupon_code="SALE10")
    for body in (guest, delivered):
        response = admin.post(QUOTE, body, format="json")
        assert response.status_code == 400
        assert "coupon_code" in str(response.data)


def test_a_blank_code_is_refused(admin, buyer, store_product, payment_settings):
    make_coupon()
    response = admin.post(QUOTE, coupon_body(store_product, buyer, "  "), format="json")
    assert response.status_code == 400
