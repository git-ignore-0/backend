"""Discount codes on Store orders: arithmetic, eligibility, checkout, preparation, cancel."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.core.cache import cache
from django.db import DatabaseError, close_old_connections, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from oauth2_provider.models import AccessToken
from rest_framework.test import APIClient

from commerce import store_orders
from commerce.models import ShippingAddress, StoreOrder, StoreStockReservation
from content.models import AdminCreationReceipt
from identity.models import AccountStatus, User
from memberships import coupons
from memberships.coupons import (
    CouponError,
    store_coupon_quote,
    store_coupon_snapshot,
    store_discount_vnd,
)
from memberships.models import CouponUsage, CSACoupon, CSAPurchaseRequest
from memberships.throttles import StoreVoucherThrottle
from memberships.voucher_usage import consume_coupon, release_coupon
from tests.csa_purchase_helpers import catalog as catalog
from tests.csa_purchase_helpers import open_purchase
from tests.test_store_orders import (
    PROVINCE,
    WARD,
    attach_active_membership,
    guest_payload,
    make_store_product,
)
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow import advance, cancel, confirm, prepare


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    cache.clear()


def make_coupon(code="SALE10", **values):
    now = timezone.now()
    return CSACoupon.objects.create(
        **{
            "code": code,
            "application_scope": "store",
            "discount_type": "percent",
            "discount_value": 10,
            "starts_at": now - timedelta(days=1),
            "expires_at": now + timedelta(days=1),
            "usage_limit": 5,
            **values,
        }
    )


@pytest.mark.parametrize(
    "kind,value,cap,subtotal,want",
    [
        ("percent", "10", None, 400_000, 40_000),
        ("percent", "10", None, 333_335, 33_334),  # rounds half up
        ("percent", "12.50", None, 100_000, 12_500),
        ("percent", "50", "30000", 100_000, 30_000),
        ("percent", "50", "9999999999999999999", 100_000, 50_000),
        ("fixed", "50000", None, 40_000, 40_000),
        ("percent", "10", None, 0, 0),
    ],
)
def test_store_discount(kind, value, cap, subtotal, want):
    snapshot = {
        "code": "A",
        "discount_type": kind,
        "discount_value": value,
        "maximum_discount_amount": cap,
    }

    assert store_discount_vnd(snapshot, subtotal_vnd=subtotal) == want


def quote(user, *, code="SALE10", subtotal=400_000):
    return store_coupon_quote(code=code, user=user, subtotal_vnd=subtotal)


@pytest.mark.django_db
def test_quote_returns_the_snapshot_and_discount(active_user):
    coupon = make_coupon()

    found, snapshot, discount = quote(active_user, code=" sale10 ")

    assert found == coupon
    assert snapshot == {
        "code": "SALE10",
        "discount_type": "percent",
        "discount_value": "10.00",
        "maximum_discount_amount": None,
    }
    assert discount == 40_000


@pytest.mark.django_db
@pytest.mark.parametrize("code", ["SALE10", "NOPE"])
def test_guests_are_asked_to_sign_in_before_any_lookup(code):
    make_coupon()

    with pytest.raises(CouponError) as error:
        quote(None, code=code)

    assert error.value.code == "coupon_authentication_required"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "values,subtotal,want",
    [
        ({"application_scope": "csa"}, 400_000, "coupon_scope_mismatch"),
        ({"is_active": False}, 400_000, "coupon_inactive"),
        ({"starts_at": timezone.now() + timedelta(hours=1)}, 400_000, "coupon_not_started"),
        (
            {
                "starts_at": timezone.now() - timedelta(days=2),
                "expires_at": timezone.now() - timedelta(days=1),
            },
            400_000,
            "coupon_expired",
        ),
        ({"minimum_amount": 500_000}, 400_000, "coupon_minimum_amount_not_met"),
        # Nothing to take off, so the code is refused and stays unused.
        ({}, 0, "coupon_invalid_value"),
    ],
)
def test_quote_refuses_a_code_that_cannot_apply(active_user, values, subtotal, want):
    make_coupon(**values)

    with pytest.raises(CouponError) as error:
        quote(active_user, subtotal=subtotal)

    assert error.value.code == want


@pytest.mark.django_db
def test_quote_refuses_a_spent_code(active_user):
    coupon = make_coupon(usage_limit=1)
    CSACoupon.objects.filter(pk=coupon.pk).update(used_count=1)

    with pytest.raises(CouponError) as error:
        quote(active_user)

    assert error.value.code == "coupon_usage_exhausted"


def give_address(user, *, phone="0901234567"):
    user.login_phone_number = phone
    user.save(update_fields=["login_phone_number"])
    ShippingAddress.objects.create(
        user=user,
        recipient_name="Owner",
        phone_number=phone,
        province_code=PROVINCE,
        ward_code=WARD,
        address="12 Nguyen Hue",
    )


def plain_order(product):
    response = APIClient().post(
        "/api/v1/public/store-checkouts", guest_payload(product), format="json"
    )
    assert response.status_code == 201, response.data
    return StoreOrder.objects.get(pk=response.data["data"]["id"])


def order_holding(product, user, coupon):
    order = plain_order(product)
    order.buyer_user = user
    order.coupon = coupon
    order.coupon_snapshot = store_coupon_snapshot(coupon)
    order.save(update_fields=["buyer_user", "coupon", "coupon_snapshot"])
    return order


def used_count(coupon):
    coupon.refresh_from_db()
    return coupon.used_count


@pytest.mark.django_db
def test_an_order_consumes_and_releases_one_use(active_user, store_product):
    coupon = make_coupon()
    order = order_holding(store_product, active_user, coupon)

    consume_coupon(coupon=coupon, user=active_user, store_order=order)
    assert used_count(coupon) == 1

    assert release_coupon(store_order=order, reason="order_cancelled") is True
    assert release_coupon(store_order=order, reason="order_cancelled") is False
    assert used_count(coupon) == 0


@pytest.mark.django_db
def test_a_code_used_on_a_csa_purchase_cannot_be_used_on_an_order(
    active_user, store_product, payment_settings, catalog
):
    coupon = make_coupon(application_scope="both", discount_type="fixed", discount_value=30_000)
    give_address(active_user)
    package, option = catalog
    open_purchase(active_user, package, option, coupon_code=coupon.code)
    order = order_holding(store_product, active_user, coupon)

    with pytest.raises(CouponError) as error:
        consume_coupon(coupon=coupon, user=active_user, store_order=order)

    assert error.value.code == "coupon_already_used"


@pytest.mark.django_db
def test_a_use_belongs_to_exactly_one_source(active_user, store_product):
    coupon = make_coupon()
    order = order_holding(store_product, active_user, coupon)

    with pytest.raises(ValueError):
        consume_coupon(coupon=coupon, user=active_user)
    with pytest.raises(ValueError):
        release_coupon(reason="order_cancelled")
    with pytest.raises(DatabaseError, match="coupon_usage_one_source"), transaction.atomic():
        CouponUsage.objects.create(coupon=coupon, user=active_user)
    assert not CouponUsage.objects.filter(store_order=order).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", ["", "ordered_"])
def test_discount_requires_a_code_even_when_the_total_balances(store_product, prefix):
    order = plain_order(store_product)
    with pytest.raises(DatabaseError, match="store_coupon_snapshot_complete"), transaction.atomic():
        StoreOrder.objects.filter(pk=order.pk).update(
            **{prefix + "discount_amount_vnd": 1, prefix + "total_vnd": order.total_vnd - 1}
        )


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", ["", "ordered_"])
def test_discount_cannot_cover_even_one_dong_of_shipping(store_product, active_user, prefix):
    order = order_holding(store_product, active_user, make_coupon())
    assert order.shipping_fee_vnd > 0
    with pytest.raises(DatabaseError, match="store_discount_within_subtotal"), transaction.atomic():
        StoreOrder.objects.filter(pk=order.pk).update(
            **{
                prefix + "discount_amount_vnd": order.subtotal_vnd + 1,
                prefix + "total_vnd": order.shipping_fee_vnd - 1,
            }
        )


@pytest.mark.django_db
@pytest.mark.parametrize("source", ["admin", "csa_round"])
def test_only_customer_orders_can_have_a_coupon(store_product, active_user, source):
    order = plain_order(store_product)
    changes = {"source": source, "buyer_user": active_user}
    if source == "admin":
        changes.update(
            admin_initial_status="preparing",
            admin_creation_receipt=AdminCreationReceipt.objects.create(
                actor=active_user,
                action="create_store_order",
                key=uuid.uuid4(),
                request_fingerprint="a" * 64,
                resource_id=order.pk,
            ),
        )
    else:
        changes.update(
            subtotal_vnd=0,
            total_vnd=0,
            ordered_subtotal_vnd=0,
            ordered_total_vnd=0,
            shipping_fee_vnd=0,
            payment_status="not_required",
        )
    rows = StoreOrder.objects.filter(pk=order.pk)
    rows.update(**changes)
    coupon = make_coupon()
    with pytest.raises(DatabaseError, match="store_coupon_snapshot_complete"), transaction.atomic():
        rows.update(coupon=coupon, coupon_snapshot=store_coupon_snapshot(coupon))


@pytest.mark.django_db
def test_the_database_refuses_a_code_on_a_guest_order(store_product):
    order = plain_order(store_product)
    coupon = make_coupon()

    with pytest.raises(DatabaseError, match="store_coupon_snapshot_complete"), transaction.atomic():
        StoreOrder.objects.filter(pk=order.pk).update(
            coupon=coupon, coupon_snapshot=store_coupon_snapshot(coupon)
        )


@pytest.fixture
def product(store_product, payment_settings):
    store_product.retail_price_vnd = 100_000
    store_product.save(update_fields=["retail_price_vnd", "updated_at"])
    return store_product


@pytest.fixture
def member(active_user, access_token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


@pytest.fixture
def buyer(member, active_user):
    give_address(active_user)
    return member


def quote_body(product, *, code=None, quantity=4, use_quota=False):
    body = {
        "delivery_date": timezone.localdate(),
        "lines": [{"product_id": str(product.pk), "quantity": quantity, "use_quota": use_quota}],
    }
    return body if code is None else {**body, "coupon_code": code}


def member_quote(client, product, **options):
    return client.post("/api/v1/public/store-quotes", quote_body(product, **options), format="json")


def checkout_body(quote, *, code=None):
    body = {
        "delivery_date": timezone.localdate(),
        "idempotency_key": str(uuid.uuid4()),
        "locale": "vi",
        "lines": quote["lines"],
        "shipping_address_updated_at": quote["shipping_address_updated_at"],
        "shipping_address_version": quote["shipping_address_version"],
        "expected_shipping_fee_vnd": int(quote["shipping_fee_vnd"]),
        "expected_total_vnd": int(quote["total_vnd"]),
    }
    return body if code is None else {**body, "coupon_code": code}


def submit(client, body):
    return client.post("/api/v1/public/store-checkouts", body, format="json")


def quoted(client, product, **options):
    response = member_quote(client, product, **options)
    assert response.status_code == 200, response.data
    return response.json()["data"]


def member_checkout(client, product, *, code=None, **options):
    quote = quoted(client, product, code=code, **options)
    response = submit(client, checkout_body(quote, code=code))
    assert response.status_code == 201, response.data
    return StoreOrder.objects.get(pk=response.json()["data"]["id"])


def error_code(response):
    return response.json()["errors"][0]["code"]


@pytest.mark.django_db
def test_checkout_takes_the_discount_off_the_goods_and_uses_the_code(buyer, product):
    coupon = make_coupon()

    quote = quoted(buyer, product, code="sale10")
    response = submit(buyer, checkout_body(quote, code="sale10"))

    assert response.status_code == 201, response.data
    data = response.json()["data"]
    assert quote["coupon"] == data["coupon"] == store_coupon_snapshot(coupon)
    assert quote["discount_amount_vnd"] == data["discount_amount_vnd"] == "40000"
    assert data["ordered_discount_amount_vnd"] == "40000"
    assert data["total_vnd"] == data["ordered_total_vnd"] == str(360_000 + 30_000)
    assert data["subtotal_vnd"] == "400000"
    assert used_count(coupon) == 1
    assert CouponUsage.objects.get().store_order_id == uuid.UUID(data["id"])


@pytest.mark.django_db
def test_a_fixed_code_larger_than_the_goods_leaves_only_shipping(buyer, product):
    make_coupon(discount_type="fixed", discount_value=500_000)

    order = member_checkout(buyer, product, code="SALE10")

    assert order.discount_amount_vnd == 400_000
    assert order.total_vnd == order.shipping_fee_vnd


@pytest.mark.django_db
def test_an_order_without_a_code_reports_no_discount(buyer, product):
    order = member_checkout(buyer, product)

    data = buyer.get(f"/api/v1/public/store-orders/{order.pk}").json()["data"]

    assert data["coupon"] is None
    assert data["discount_amount_vnd"] == "0"
    assert data["total_vnd"] == str(400_000 + 30_000)


@pytest.mark.django_db
def test_guests_cannot_use_a_code(product):
    make_coupon()

    body = {**quote_body(product, code="SALE10"), "guest": guest_payload(product)["guest"]}

    response = APIClient().post("/api/v1/public/store-quotes", body, format="json")

    assert response.status_code == 400
    assert error_code(response) == "coupon_authentication_required"
    checkout = guest_payload(product)
    checkout["lines"][0]["expected_unit_price_vnd"] = product.retail_price_vnd
    checkout["expected_total_vnd"] = 2 * product.retail_price_vnd + 30_000
    response = submit(APIClient(), {**checkout, "coupon_code": "SALE10"})
    assert response.status_code == 400
    assert error_code(response) == "coupon_authentication_required"
    assert not StoreOrder.objects.exists()


@pytest.mark.django_db
def test_a_basket_paid_with_points_keeps_the_code_unused(member, active_user, product):
    attach_active_membership(active_user, product)
    coupon = make_coupon()

    response = member_quote(member, product, code="SALE10", quantity=2, use_quota=True)

    assert response.status_code == 400
    assert error_code(response) == "coupon_invalid_value"
    assert used_count(coupon) == 0


@pytest.mark.django_db
def test_a_total_that_ignores_the_discount_is_requoted(buyer, product):
    make_coupon()
    quote = quoted(buyer, product)

    response = submit(buyer, checkout_body(quote, code="SALE10"))

    assert response.status_code == 409
    assert error_code(response) == "store_requote_required"
    assert not StoreOrder.objects.exists()


@pytest.mark.django_db
def test_a_code_turned_off_after_the_quote_blocks_only_the_discounted_order(buyer, product):
    coupon = make_coupon()
    quote = quoted(buyer, product, code="SALE10")
    CSACoupon.objects.filter(pk=coupon.pk).update(is_active=False)

    response = submit(buyer, checkout_body(quote, code="SALE10"))

    assert response.status_code == 400
    assert error_code(response) == "coupon_inactive"
    assert not StoreOrder.objects.exists()
    member_checkout(buyer, product)


@pytest.mark.django_db
def test_replaying_the_checkout_that_took_the_last_use_returns_the_same_order(buyer, product):
    coupon = make_coupon(usage_limit=1)
    body = checkout_body(quoted(buyer, product, code="SALE10"), code="SALE10")

    first, second = submit(buyer, body), submit(buyer, body)

    assert (first.status_code, second.status_code) == (201, 200), second.data
    assert first.json()["data"]["id"] == second.json()["data"]["id"]
    other = make_coupon(code="OTHER")
    conflict = submit(buyer, {**body, "coupon_code": other.code})
    assert conflict.status_code == 409
    assert error_code(conflict) == "store_idempotency_conflict"
    assert used_count(coupon) == 1
    assert used_count(other) == 0
    assert CouponUsage.objects.count() == 1


@pytest.mark.django_db
def test_only_requests_carrying_a_code_are_rate_limited(buyer, product, monkeypatch):
    now = 1000
    monkeypatch.setattr(StoreVoucherThrottle, "timer", staticmethod(lambda: now))
    make_coupon()

    statuses = [member_quote(buyer, product, code="NOPE").status_code for _ in range(30)]
    cache.clear()  # Another worker has its own local cache.
    statuses.append(member_quote(buyer, product, code="NOPE").status_code)

    assert statuses == [400] * 30 + [429]
    assert member_quote(buyer, product).status_code == 200
    now += 60
    assert member_quote(buyer, product, code="SALE10").status_code == 200


@pytest.mark.django_db
def test_a_code_that_expires_while_waiting_for_its_lock_is_refused(buyer, product, monkeypatch):
    # Seconds, not days: the delivery date must still be valid after the wait.
    coupon = make_coupon(expires_at=timezone.now() + timedelta(seconds=30))
    body = checkout_body(quoted(buyer, product, code="SALE10"), code="SALE10")
    lookup = coupons.coupon_for_code

    def locked_after_expiry(code, *, lock=False):
        row = lookup(code, lock=lock)
        if lock:
            monkeypatch.setattr(timezone, "now", lambda: coupon.expires_at + timedelta(seconds=1))
        return row

    monkeypatch.setattr(coupons, "coupon_for_code", locked_after_expiry)

    response = submit(buyer, body)

    assert response.status_code == 400, response.data
    assert error_code(response) == "coupon_expired"
    assert used_count(coupon) == 0


@pytest.mark.django_db
def test_preparing_down_to_points_only_keeps_the_use_until_cancellation(
    member, admin, active_user, product
):
    attach_active_membership(active_user, product)  # 4 points, 2 per item
    coupon = make_coupon()
    order = member_checkout(member, product, code="SALE10", quantity=3, use_quota=True)
    assert (order.subtotal_vnd, order.discount_amount_vnd) == (100_000, 10_000)

    order = prepared(order, admin, 2)

    assert (order.subtotal_vnd, order.discount_amount_vnd) == (0, 0)
    assert order.ordered_discount_amount_vnd == 10_000
    assert order.coupon_id == coupon.pk
    assert order.total_vnd == order.shipping_fee_vnd
    assert (order.payment_status == "not_required") == (order.total_vnd == 0)
    assert used_count(coupon) == 1
    cancel(order, admin)
    assert used_count(coupon) == 0


@pytest.fixture
def admin(active_user):
    from django.contrib.auth.models import Group

    active_user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    return active_user


def prepared(order, actor, quantity=None):
    confirm(order, actor)
    prepare(order, actor, quantity=quantity)
    order.refresh_from_db()
    return order


@pytest.mark.django_db
@pytest.mark.parametrize(
    "values,quantity,discount",
    [
        ({}, 2, 20_000),
        ({}, None, 40_000),
        ({"discount_type": "fixed", "discount_value": 50_000}, 2, 50_000),
        ({"discount_type": "fixed", "discount_value": 250_000}, 2, 200_000),
        # Falling below the minimum is the shop's shortage, so the discount stays.
        ({"minimum_amount": 300_000}, 2, 20_000),
    ],
)
def test_preparation_recomputes_the_discount_on_the_prepared_goods(
    buyer, admin, product, values, quantity, discount
):
    make_coupon(**values)
    order = member_checkout(buyer, product, code="SALE10")
    ordered_discount, ordered_total = order.discount_amount_vnd, order.total_vnd

    order = prepared(order, admin, quantity)

    assert order.discount_amount_vnd == discount
    assert order.total_vnd == order.subtotal_vnd - discount + order.shipping_fee_vnd
    assert order.ordered_discount_amount_vnd == ordered_discount
    assert order.ordered_total_vnd == ordered_total


@pytest.mark.django_db
def test_preparation_uses_the_terms_the_buyer_ordered_with(buyer, admin, product):
    coupon = make_coupon()
    order = member_checkout(buyer, product, code="SALE10")
    CSACoupon.objects.filter(pk=coupon.pk).update(discount_value=90, is_active=False)

    assert prepared(order, admin, 2).discount_amount_vnd == 20_000


@pytest.mark.django_db
def test_a_buyer_cancellation_gives_the_use_back(buyer, product):
    coupon = make_coupon()
    order = member_checkout(buyer, product, code="SALE10")

    response = buyer.post(
        f"/api/v1/public/store-orders/{order.pk}/cancel",
        {"idempotency_key": str(uuid.uuid4())},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert used_count(coupon) == 0
    member_checkout(buyer, product, code="SALE10")
    assert used_count(coupon) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["preparing", "shipping"])
def test_an_admin_cancellation_gives_the_use_back(buyer, admin, product, status):
    coupon = make_coupon()
    order = advance(member_checkout(buyer, product, code="SALE10"), admin, status)

    reason = "Không giao được cho khách " * 4
    cancel(order, admin, reason=reason)

    order.refresh_from_db()
    assert order.cancellation_reason == reason.strip()
    hold = StoreStockReservation.objects.get(line__order=order)
    assert hold.release_reason == ("prepared" if status == "shipping" else "admin_cancelled")
    assert used_count(coupon) == 0


def second_buyer(oauth_application):
    """Another signed-in buyer with goods of their own."""
    other = User.objects.create_user(
        email="second@example.com", name="Second", status=AccountStatus.ACTIVE
    )
    give_address(other, phone="0907654321")
    token = AccessToken.objects.create(
        user=other,
        application=oauth_application,
        token="second-test-token",
        expires=timezone.now() + timedelta(hours=1),
        scope="profile email",
    )
    second = APIClient()
    second.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
    # Separate goods: sharing stock would requote the loser before the code is checked.
    other_product = make_store_product(price=100_000, slug="cabbage")
    return second, other_product


def race_requests(*operations):
    start = Barrier(len(operations))

    def run(operation):
        close_old_connections()
        try:
            start.wait(timeout=10)
            return operation()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(run, operations))


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "mysql" or not connection.features.has_select_for_update,
    reason="requires MySQL with SELECT FOR UPDATE",
)
def test_two_buyers_cannot_both_take_the_last_use(buyer, product, oauth_application):
    second, other_product = second_buyer(oauth_application)
    coupon = make_coupon(usage_limit=1)
    bodies = [
        checkout_body(quoted(client, goods, code="SALE10", quantity=2), code="SALE10")
        for client, goods in ((buyer, product), (second, other_product))
    ]
    responses = race_requests(lambda: submit(buyer, bodies[0]), lambda: submit(second, bodies[1]))

    assert sorted(response.status_code for response in responses) == [201, 400], [
        response.data for response in responses
    ]
    refused = next(response for response in responses if response.status_code == 400)
    assert error_code(refused) == "coupon_usage_exhausted"
    assert used_count(coupon) == 1
    assert CouponUsage.objects.filter(released_at__isnull=True).count() == 1
    assert StoreOrder.objects.count() == 1


@pytest.mark.django_db
def test_the_two_racing_buyers_can_each_order_alone(buyer, product, oauth_application):
    client, goods = second_buyer(oauth_application)
    make_coupon()

    member_checkout(buyer, product, code="SALE10", quantity=2)
    member_checkout(client, goods, code="SALE10", quantity=2)


@pytest.mark.django_db
def test_non_string_codes_are_rejected_and_rate_limited(buyer, product):
    coupon = make_coupon(code="0")
    body = checkout_body(quoted(buyer, product, code="0"), code=0)
    assert submit(buyer, body).status_code == 400
    assert member_quote(buyer, product, code=0).status_code == 400
    assert not StoreOrder.objects.exists()
    assert used_count(coupon) == 0
    for _ in range(27):
        assert member_quote(buyer, product, code=0).status_code == 400
    assert submit(buyer, body).status_code == 429
    assert member_quote(buyer, product).status_code == 200


@pytest.mark.django_db
def test_zero_total_needs_no_payment_at_checkout_or_preparation(
    buyer, admin, product, supported_area
):
    supported_area.shipping_fee_vnd = 0
    supported_area.save(update_fields=["shipping_fee_vnd"])
    make_coupon(discount_type="fixed", discount_value=500_000)
    order = member_checkout(buyer, product, code="SALE10")
    assert (order.total_vnd, order.payment_status) == (0, "not_required")
    order = prepared(order, admin, 1)
    assert (order.total_vnd, order.payment_status) == (0, "not_required")


@pytest.mark.django_db(transaction=True)
def test_voucher_migrations_preserve_plain_orders_and_block_loss_of_usage(buyer, admin, product):
    previous = [
        ("commerce", "0028_storeorder_commerce_order_placed_idx"),
        ("memberships", "0052_remove_csa_purchase_quote_nonce"),
    ]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    plain = member_checkout(buyer, product, quantity=1)
    try:
        executor.migrate(previous)
        old_order = executor.loader.project_state(previous).apps.get_model("commerce", "StoreOrder")
        assert old_order.objects.get(pk=plain.pk).total_vnd == plain.total_vnd
        MigrationExecutor(connection).migrate(latest)
        # A worker from before the migration can still insert a plain order.
        legacy = old_order.objects.get(pk=plain.pk)
        legacy.pk = uuid.uuid4()
        legacy.reference_code = "LEGACY-ORDER"
        legacy.create_idempotency_key = uuid.uuid4()
        legacy.save(force_insert=True)
        inserted = StoreOrder.objects.get(pk=legacy.pk)
        assert inserted.discount_amount_vnd == inserted.ordered_discount_amount_vnd == 0
        plain.refresh_from_db()
        assert plain.coupon_id is None and plain.coupon_snapshot is None
        assert plain.discount_amount_vnd == plain.ordered_discount_amount_vnd == 0
        assert plain.total_vnd == plain.ordered_total_vnd == 130_000

        coupon = make_coupon()
        order = member_checkout(buyer, product, code=coupon.code)
        for cancelled in (False, True):
            if cancelled:
                cancel(order, admin)
            with pytest.raises(IrreversibleError, match="Store voucher history"):
                MigrationExecutor(connection).migrate(previous)
            order.refresh_from_db()
            assert order.coupon_id == coupon.pk
            assert order.discount_amount_vnd == 40_000
            usage = CouponUsage.objects.get(store_order=order)
            assert (usage.released_at is not None) == cancelled
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db
def test_csa_checks_expiry_after_locking_the_shared_code(
    buyer, active_user, product, catalog, monkeypatch
):
    from memberships import expiry

    coupon = make_coupon(application_scope="both", expires_at=timezone.now() + timedelta(minutes=1))
    lock = expiry.lock_coupons

    def wait_for_coupon(ids):
        rows = lock(ids)
        if coupon.pk in ids:
            monkeypatch.setattr(timezone, "now", lambda: coupon.expires_at)
        return rows

    monkeypatch.setattr(expiry, "lock_coupons", wait_for_coupon)
    with pytest.raises(CouponError, match="coupon_expired"):
        open_purchase(active_user, *catalog, coupon_code=coupon.code)
    assert used_count(coupon) == 0


@pytest.mark.django_db
def test_fixed_discount_removes_remaining_balance_at_preparation(
    buyer, admin, product, supported_area
):
    supported_area.shipping_fee_vnd = 0
    supported_area.save(update_fields=["shipping_fee_vnd"])
    coupon = make_coupon(discount_type="fixed", discount_value=250_000)
    order = member_checkout(buyer, product, code=coupon.code)
    assert (order.total_vnd, order.payment_status) == (150_000, "unconfirmed")
    order = prepared(order, admin, 2)
    assert (order.discount_amount_vnd, order.total_vnd, order.payment_status) == (
        200_000,
        0,
        "not_required",
    )
    assert used_count(coupon) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "mysql", reason="Requires real MySQL row locks")
def test_store_and_csa_share_the_last_use(buyer, product, catalog, csa_terms_documents):
    user = User.objects.create_user(
        email="csa@example.com", name="CSA", status=AccountStatus.ACTIVE
    )
    give_address(user, phone="0907654321")
    coupon = make_coupon(application_scope="both", usage_limit=1)
    body = checkout_body(quoted(buyer, product, code=coupon.code), code=coupon.code)

    def purchase():
        try:
            open_purchase(user, *catalog, coupon_code=coupon.code)
            return "ok"
        except CouponError as error:
            return error.code

    response, result = race_requests(lambda: submit(buyer, body), purchase)
    assert response.status_code in (201, 400), response.data
    store = "ok" if response.status_code == 201 else error_code(response)
    assert sorted([result, store]) == ["coupon_usage_exhausted", "ok"]
    assert used_count(coupon) == CouponUsage.objects.filter(coupon=coupon).count() == 1
    assert StoreOrder.objects.count() + CSAPurchaseRequest.objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "mysql", reason="Requires real MySQL row locks")
def test_cancellation_races_a_new_checkout(buyer, product, oauth_application):
    second, goods = second_buyer(oauth_application)
    coupon = make_coupon(usage_limit=1)
    body = checkout_body(quoted(second, goods, code=coupon.code), code=coupon.code)
    first = member_checkout(buyer, product, code=coupon.code)

    def cancel_first():
        return buyer.post(
            f"/api/v1/public/store-orders/{first.pk}/cancel",
            {"idempotency_key": str(uuid.uuid4())},
            format="json",
        )

    cancelled, placed = race_requests(cancel_first, lambda: submit(second, body))
    assert cancelled.status_code == 200, cancelled.data
    if placed.status_code == 400:
        assert error_code(placed) == "coupon_usage_exhausted"
        assert used_count(coupon) == 0
        placed = submit(second, body)
    assert placed.status_code == 201, placed.data
    assert used_count(coupon) == 1
    usage = CouponUsage.objects.get(coupon=coupon, released_at__isnull=True)
    assert str(usage.store_order_id) == placed.json()["data"]["id"]


@pytest.mark.django_db
def test_weight_rounds_the_line_before_the_discount(buyer, admin, settings, payment_settings):
    settings.COMMERCE_WEIGHT_ENABLED = True
    product = make_store_product(
        sale_mode="weight", min_order_quantity=500, price=180_009, quantity=2000
    )
    coupon = make_coupon()
    headers = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
    payload = quote_body(product, code=coupon.code, quantity=1000)
    payload["lines"][0]["sale_mode"] = "weight"
    response = buyer.post("/api/v1/public/store-quotes", payload, format="json", **headers)
    assert response.status_code == 200, response.data
    body = checkout_body(response.json()["data"], code=coupon.code)
    line = body["lines"][0]
    body["lines"] = [
        {
            k: v
            for k, v in line.items()
            if k in payload["lines"][0]
            or k
            in {"expected_unit_price_vnd", "expected_available_quantity", "expected_quota_quantity"}
        }
    ]
    result = buyer.post("/api/v1/public/store-checkouts", body, format="json", **headers)
    assert result.status_code == 201, result.data
    order = StoreOrder.objects.get(pk=result.json()["data"]["id"])
    assert order.discount_amount_vnd == 18_001
    store_orders.confirm_store_order(
        order_id=order.pk, actor=admin, idempotency_key=uuid.uuid4(), contract_version=2
    )
    adjusted = store_orders.prepare_store_order(
        order_id=order.pk,
        actor=admin,
        idempotency_key=uuid.uuid4(),
        contract_version=2,
        lines=[
            {
                "line_id": order.lines.get().pk,
                "quantity": 500,
                "farm_id": product.farm_offers.get().farm_id,
            }
        ],
    )
    # 90,004.5 -> 90,005 -> 9,000.5 -> 9,001
    assert (adjusted.subtotal_vnd, adjusted.discount_amount_vnd) == (90_005, 9_001)
