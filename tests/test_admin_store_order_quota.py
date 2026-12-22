"""Admin-recorded preparing orders may pay lines with the buyer's CSA points."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from commerce.models import (
    Product,
    ProductTranslation,
    StoreOrder,
    StoreQuotaReservation,
)
from farms.models import FarmProduct, FarmProductStockBatch
from memberships.models import Membership, MembershipCycleQuota, MembershipUsageAllocation
from tests.test_admin_store_order_creation import (
    ORDERS,
    confirm,
    create_recorded,
    quote_body,
    recorded_body,
)
from tests.test_store_orders import attach_active_membership
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import act
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db

QUOTA_KEYS = {"quota_eligible", "quota_quantity", "quota_units"}


@pytest.fixture
def member(active_user, store_product, supported_area):
    """Four points: two units of the product, at two points each."""
    attach_active_membership(active_user, store_product)
    return active_user


def body_for(product, buyer, *, quantity=3, use_quota=True, **changes):
    body = recorded_body(product, buyer=buyer, quantity=quantity, **changes)
    if use_quota is not None:
        body["lines"][0]["use_quota"] = use_quota
    return body


def points():
    return MembershipCycleQuota.objects.get().remaining_units


def clone_product(product):
    """A second Product in the same quota group, with its own stock at the same Farm."""
    copy = Product.objects.get(pk=product.pk)
    copy.pk = uuid4()
    copy.sku, copy.slug = "TOMATO-2", "tomato-2"
    copy._state.adding = True
    copy.save(force_insert=True)
    ProductTranslation.objects.bulk_create(
        [
            ProductTranslation(product=copy, locale="vi", name="Cà chua bi"),
            ProductTranslation(product=copy, locale="en", name="Cherry tomato"),
        ]
    )
    offer = FarmProduct.objects.create(farm=product.farm_offers.get().farm, product=copy)
    FarmProductStockBatch.objects.create(
        farm_product=offer,
        start_date=timezone.localdate() - timedelta(days=1),
        end_date=timezone.localdate() + timedelta(days=2),
        quantity_units=10,
    )
    return copy


def test_points_cover_whole_units_and_the_rest_is_cash(
    admin, member, store_product, payment_settings
):
    quote = quote_body(admin, body_for(store_product, member))["data"]

    line = quote["lines"][0]
    assert (line["quota_eligible"], line["quota_quantity"], line["quota_units"]) == (True, 2, 4)
    assert (line["subtotal_vnd"], quote["total_vnd"]) == ("40000", "65000")


def test_quota_fields_follow_the_request(admin, member, store_product, payment_settings):
    silent = quote_body(admin, body_for(store_product, member, use_quota=None))["data"]
    assert not QUOTA_KEYS & set(silent["lines"][0])
    assert silent["total_vnd"] == "145000"

    unticked = quote_body(admin, body_for(store_product, member, use_quota=False))["data"]
    line = unticked["lines"][0]
    assert (line["quota_eligible"], line["quota_quantity"], line["quota_units"]) == (True, 0, 0)
    assert unticked["total_vnd"] == "145000"


def test_only_an_eligible_buyer_may_use_points(admin, active_user, store_product, supported_area):
    guest = body_for(store_product, None, use_quota=False)
    assert quote_body(admin, guest)["data"]["lines"][0]["quota_eligible"] is False

    guest["lines"][0]["use_quota"] = True
    error = quote_body(admin, guest, code=400)["errors"][0]
    assert error["code"] == "store_quota_unavailable"


def test_a_group_outside_the_package_is_paid_in_cash(
    admin, member, store_product, payment_settings
):
    MembershipCycleQuota.objects.all().delete()
    line = quote_body(admin, body_for(store_product, member))["data"]["lines"][0]
    assert (line["quota_eligible"], line["quota_quantity"], line["subtotal_vnd"]) == (
        False,
        0,
        "120000",
    )


def test_delivered_orders_take_no_points(admin, member, store_product, payment_settings):
    body = body_for(store_product, member, status="delivered", use_quota=False)
    assert "lines" in quote_body(admin, body, code=400)


def test_points_are_held_spent_on_prepare_and_given_back_on_cancel(
    admin, member, store_product, payment_settings
):
    order = create_recorded(admin, body_for(store_product, member))

    stored = StoreOrder.objects.get(pk=order["id"])
    line = stored.lines.get()
    assert (line.quota_quantity, line.cash_quantity, line.quota_units) == (2, 1, 4)
    assert (line.ordered_quota_quantity, stored.total_vnd) == (2, 65_000)
    assert (StoreQuotaReservation.objects.get().units, points()) == (4, 4)

    farm_id = str(store_product.farm_offers.get().farm_id)
    prepared = act(
        admin,
        order,
        "prepare",
        lines=[{"line_id": str(line.pk), "quantity": 1, "farm_id": farm_id}],
    )
    assert prepared.status_code == 200, prepared.data
    line.refresh_from_db()
    assert (line.quota_quantity, line.cash_quantity, points()) == (1, 0, 2)
    assert MembershipUsageAllocation.objects.get().units == 2

    assert act(admin, order, "cancel", reason="Khách đổi ý").status_code == 200
    assert points() == 4


def test_lines_of_one_group_share_the_points_from_the_top(
    admin, member, store_product, payment_settings
):
    other = clone_product(store_product)
    body = body_for(store_product, member, quantity=1)
    body["lines"].append(
        {
            "product_id": str(other.pk),
            "quantity": 3,
            "unit_price_vnd": "40000",
            "farm_id": body["lines"][0]["farm_id"],
            "use_quota": True,
        }
    )

    lines = quote_body(admin, body)["data"]["lines"]

    assert [line["quota_quantity"] for line in lines] == [1, 1]
    assert [line["subtotal_vnd"] for line in lines] == ["0", "80000"]


def test_an_order_paid_in_points_has_nothing_to_collect(
    admin, member, store_product, payment_settings
):
    body = body_for(store_product, member, quantity=2, shipping_fee_vnd="0")
    order = create_recorded(admin, body)
    assert (order["total_vnd"], order["payment_status"]) == ("0", "not_required")


def test_points_spent_since_the_quote_require_a_new_one(
    admin, member, store_product, payment_settings
):
    payload = confirm(admin, body_for(store_product, member))
    MembershipCycleQuota.objects.update(remaining_units=2)

    response = admin.post(ORDERS, payload, format="json")

    assert response.status_code == 409, response.data
    assert response.data["errors"][0]["code"] == "store_requote_required"
    assert not StoreOrder.objects.exists()
    assert not StoreQuotaReservation.objects.exists()


def farm_options(admin, product, *, buyer=None, quantity=3, use_quota=None):
    line = {"product_id": str(product.pk), "quantity": quantity}
    if use_quota is not None:
        line["use_quota"] = use_quota
    body = {"locale": "vi", "lines": [line]}
    if buyer:
        body["buyer_user_id"] = str(buyer.pk)
    response = admin.post(f"{ORDERS}/farm-options", body, format="json")
    assert response.status_code == 200, response.data
    return response.data["data"]["lines"][0]


def test_farm_options_report_points_while_the_order_is_drafted(admin, member, store_product):
    assert not QUOTA_KEYS & set(farm_options(admin, store_product, buyer=member))

    line = farm_options(admin, store_product, buyer=member, use_quota=True)
    assert (line["quota_eligible"], line["quota_quantity"], line["quota_units"]) == (True, 2, 4)
    unticked = farm_options(admin, store_product, buyer=member, use_quota=False)
    assert (unticked["quota_eligible"], unticked["quota_quantity"]) == (True, 0)
    assert points() == 4


def test_farm_options_never_refuse_points(admin, active_user, store_product):
    for buyer in (None, active_user):
        line = farm_options(admin, store_product, buyer=buyer, use_quota=True)
        assert (line["quota_eligible"], line["quota_quantity"]) == (False, 0)


def test_a_frozen_package_still_gets_farms_but_no_points(admin, member, store_product):
    today = timezone.localdate()
    Membership.objects.filter(user=member).update(
        start_date=today - timedelta(days=30),
        end_date=today,
        extension_end_date=today + timedelta(days=5),
    )

    line = farm_options(admin, store_product, buyer=member, use_quota=True)

    assert line["farms"]
    assert (line["quota_eligible"], line["quota_quantity"]) == (False, 0)
    # The order itself stays refused, as before points existed.
    error = quote_body(admin, body_for(store_product, member), code=409)["errors"][0]
    assert error["code"] == "store_membership_frozen"


def grant(units):
    """Give the member ``units`` points in the single cycle (two points per unit)."""
    MembershipCycleQuota.objects.update(granted_units=units, remaining_units=units)


def prepare_to(admin, order, *quantities, key=None):
    farm_id = str(Product.objects.first().farm_offers.get().farm_id)
    lines = StoreOrder.objects.get(pk=order["id"]).lines.order_by("position")
    body = {
        "lines": [
            {"line_id": str(line.pk), "quantity": quantity, "farm_id": farm_id}
            for line, quantity in zip(lines, quantities, strict=True)
        ]
    }
    if key:
        body["idempotency_key"] = str(key)
    response = act(admin, order, "prepare", **body)
    assert response.status_code == 200, response.data
    return StoreOrder.objects.get(pk=order["id"])


def split(line):
    line.refresh_from_db()
    return line.quantity, line.quota_quantity, line.cash_quantity


def test_raised_quota_line_spends_more_points(admin, member, store_product, payment_settings):
    grant(8)
    order = create_recorded(admin, body_for(store_product, member, quantity=2))
    assert points() == 8

    prepared = prepare_to(admin, order, 4)

    line = prepared.lines.get()
    assert split(line) == (4, 4, 0)
    assert line.quota_units == 8
    assert points() == 0
    assert sum(item.units for item in MembershipUsageAllocation.objects.all()) == 8
    assert prepared.subtotal_vnd == 0


def test_raised_quota_line_splits_when_points_run_short(
    admin, member, store_product, payment_settings
):
    grant(6)
    order = create_recorded(admin, body_for(store_product, member, quantity=2))

    prepared = prepare_to(admin, order, 5)

    line = prepared.lines.get()
    assert split(line) == (5, 3, 2)
    assert points() == 0
    assert prepared.subtotal_vnd == 2 * line.unit_price_vnd_snapshot


def test_raised_line_pays_cash_when_the_membership_is_no_longer_active(
    admin, member, store_product, payment_settings
):
    grant(8)
    order = create_recorded(admin, body_for(store_product, member, quantity=2))
    # The term ends today: its points can no longer be spent.
    today = timezone.localdate()
    Membership.objects.update(start_date=today - timedelta(days=60), end_date=today)

    line = prepare_to(admin, order, 3).lines.get()

    assert split(line) == (3, 2, 1)
    assert points() == 4


def test_cash_line_never_takes_points(admin, member, store_product, payment_settings):
    grant(8)
    order = create_recorded(admin, body_for(store_product, member, quantity=2, use_quota=False))

    line = prepare_to(admin, order, 3).lines.get()

    assert split(line) == (3, 0, 3)
    assert points() == 8


def test_two_raised_lines_of_one_group_share_the_points(
    admin, member, store_product, payment_settings
):
    grant(6)
    other = clone_product(store_product)
    body = body_for(store_product, member, quantity=1)
    body["lines"].append(
        {
            "product_id": str(other.pk),
            "quantity": 1,
            "unit_price_vnd": "40000",
            "farm_id": body["lines"][0]["farm_id"],
            "use_quota": True,
        }
    )
    order = create_recorded(admin, body)

    first, second = prepare_to(admin, order, 2, 2).lines.order_by("position")

    assert (split(first), split(second)) == ((2, 2, 0), (2, 1, 1))
    assert points() == 0


def test_cancel_after_a_raised_prepare_returns_every_point(
    admin, member, store_product, payment_settings
):
    grant(8)
    order = create_recorded(admin, body_for(store_product, member, quantity=2))
    prepare_to(admin, order, 4)
    assert points() == 0

    assert act(admin, order, "cancel", reason="Khách đổi ý").status_code == 200
    assert points() == 8


def test_replayed_raised_prepare_spends_once(admin, member, store_product, payment_settings):
    grant(8)
    order = create_recorded(admin, body_for(store_product, member, quantity=2))
    key = uuid4()

    prepare_to(admin, order, 4, key=key)
    prepare_to(admin, order, 4, key=key)

    assert points() == 0
    assert MembershipUsageAllocation.objects.count() == 1


@pytest.mark.parametrize("prepared,expected", [(3, (3, 2, 1)), (4, (4, 3, 1))])
def test_only_raised_units_move_to_points(
    admin, member, store_product, payment_settings, prepared, expected
):
    # Ordered 3 with points for 2; the member gets more points before preparation.
    order = create_recorded(admin, body_for(store_product, member, quantity=3))
    grant(8)

    line = prepare_to(admin, order, prepared).lines.get()

    assert split(line) == expected


def test_points_a_lowered_line_gives_up_pay_for_a_raised_line(
    admin, member, store_product, payment_settings
):
    grant(6)
    other = clone_product(store_product)
    body = body_for(store_product, member, quantity=2)
    body["lines"].append(
        {
            "product_id": str(other.pk),
            "quantity": 1,
            "unit_price_vnd": "40000",
            "farm_id": body["lines"][0]["farm_id"],
            "use_quota": True,
        }
    )
    order = create_recorded(admin, body)
    assert points() == 6  # all six held, none spent yet

    first, second = prepare_to(admin, order, 1, 2).lines.order_by("position")

    # The two points the first line no longer needs pay the second line's extra unit.
    assert (split(first), split(second)) == ((1, 1, 0), (2, 2, 0))
    assert points() == 0
    assert not StoreQuotaReservation.objects.filter(
        released_at__isnull=True, consumed_at__isnull=True
    ).exists()
