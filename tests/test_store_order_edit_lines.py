"""Admins add, remove and resize lines of a preparing order before it is prepared."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from commerce import store_orders as services
from commerce.models import StoreOrder, StoreStockAllocation, StoreStockReservation
from farms.models import Farm
from memberships.models import Membership
from tests.test_admin_store_order_creation import add_farm, create_recorded, recorded_body
from tests.test_admin_store_order_quota import body_for, clone_product, grant
from tests.test_store_orders import attach_active_membership, make_store_product
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow_api import act
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db


def two_line_body(first, second, *, buyer=None, quantities=(2, 2)):
    body = recorded_body(first, buyer=buyer, quantity=quantities[0])
    farm_id = str(second.farm_offers.get().farm_id)
    body["lines"].append(
        {
            "product_id": str(second.pk),
            "quantity": quantities[1],
            "unit_price_vnd": "40000",
            "farm_id": farm_id,
        }
    )
    return body


@pytest.fixture
def two_lines(admin, store_product, supported_area, payment_settings):
    """A preparing Admin order of 2 x 40,000 and 2 x 40,000, shipping 25,000."""
    second = clone_product(store_product)
    data = create_recorded(admin, two_line_body(store_product, second))
    return StoreOrder.objects.get(pk=data["id"]), second


def zero_line(line):
    """What removing a line leaves: nothing kept and nothing held."""
    line.quantity = line.quota_quantity = line.cash_quantity = 0
    line.quota_units = 0
    line.cash_subtotal_vnd = 0
    line.save()
    line.stock_reservations.update(released_at=timezone.now(), release_reason="edited")
    order = line.order
    order.subtotal_vnd -= line.ordered_cash_subtotal_vnd
    order.total_vnd = order.subtotal_vnd - order.discount_amount_vnd + order.shipping_fee_vnd
    order.save()


def prepare_lines(order, actor, lines):
    farm_id = {line.pk: line.product.farm_offers.get().farm_id for line in lines}
    return services.prepare_store_order(
        order_id=order.pk,
        actor=actor,
        idempotency_key=uuid4(),
        lines=[
            {"line_id": line.pk, "quantity": line.quantity, "farm_id": farm_id[line.pk]}
            for line in lines
        ],
    )


def test_prepare_skips_zero_quantity_lines(two_lines, active_user):
    order, _ = two_lines
    kept, removed = order.lines.order_by("position")
    zero_line(removed)

    prepared = prepare_lines(order, active_user, [kept])

    assert prepared.status == "pending_delivery"
    assert not StoreStockAllocation.objects.filter(line=removed).exists()
    assert prepared.subtotal_vnd == kept.cash_subtotal_vnd == 80_000
    assert prepared.total_vnd == 105_000
    removed.refresh_from_db()
    assert (removed.quantity, removed.ordered_quantity) == (0, 2)


def test_prepare_refuses_a_removed_line_in_the_payload(two_lines, active_user):
    order, _ = two_lines
    kept, removed = order.lines.order_by("position")
    zero_line(removed)
    farm_id = kept.product.farm_offers.get().farm_id
    # A removed line is not one prepare expects (the API also refuses a zero quantity).
    with pytest.raises(services.StoreOrderError, match="store_allocation_incomplete"):
        services.prepare_store_order(
            order_id=order.pk,
            actor=active_user,
            idempotency_key=uuid4(),
            lines=[
                {"line_id": kept.pk, "quantity": 2, "farm_id": farm_id},
                {"line_id": removed.pk, "quantity": 0, "farm_id": farm_id},
            ],
        )


def test_source_inventory_omits_zero_lines(two_lines):
    order, _ = two_lines
    kept, removed = order.lines.order_by("position")
    zero_line(removed)
    rows = services.source_inventory(order)["lines"]
    assert [row["line_id"] for row in rows] == [str(kept.pk)]


def test_an_order_with_a_zero_line_ships_and_completes(two_lines, admin, active_user):
    order, _ = two_lines
    kept, removed = order.lines.order_by("position")
    zero_line(removed)
    prepare_lines(order, active_user, [kept])
    data = {"id": str(order.pk)}
    for action in ("start-delivery", "deliver"):
        response = act(admin, data, action)
        assert response.status_code == 200, response.data
    paid = act(admin, data, "record-payment", payment_method="cash")
    assert paid.status_code == 200, paid.data
    assert paid.data["data"]["status"] == "completed"
    assert [line["quantity"] for line in paid.data["data"]["lines"]] == [2, 0]


# Saving edits --------------------------------------------------------------------------


def edit(admin, order, lines, *, expected=None, key=None, code=200):
    order.refresh_from_db()
    body = {
        "lines": lines,
        "expected_updated_at": (expected or order.updated_at).isoformat(),
    }
    if key:
        body["idempotency_key"] = str(key)
    response = act(admin, {"id": str(order.pk)}, "edit-lines", **body)
    assert response.status_code == code, response.data
    order.refresh_from_db()
    return response


def kept(line, quantity):
    return {"line_id": str(line.pk), "quantity": quantity}


def added(product, quantity, *, use_quota=False, price=None, farm=None):
    item = {
        "product_id": str(product.pk),
        "quantity": quantity,
        "use_quota": use_quota,
        "expected_unit_price_vnd": price or product.retail_price_vnd,
    }
    if farm is not None:
        item["farm_id"] = str(farm.pk)
    return item


def open_stock(line):
    return line.stock_reservations.filter(released_at__isnull=True).first()


def open_points(line):
    return sum(
        hold.units
        for hold in line.quota_reservations.filter(
            released_at__isnull=True, consumed_at__isnull=True
        )
    )


def error_code(response):
    return response.data["errors"][0]["code"]


def test_lower_and_delete_release_holds(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")

    edit(admin, order, [kept(first, 1)])

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.quantity, first.cash_subtotal_vnd) == (1, 40_000)
    assert open_stock(first).quantity == 1
    assert (second.quantity, second.cash_quantity, second.cash_subtotal_vnd) == (0, 0, 0)
    hold = second.stock_reservations.get()
    assert hold.released_at is not None and hold.release_reason == "edited"
    assert (second.ordered_quantity, second.ordered_cash_subtotal_vnd) == (2, 80_000)
    assert (order.subtotal_vnd, order.total_vnd) == (40_000, 65_000)
    assert (order.ordered_subtotal_vnd, order.ordered_total_vnd) == (160_000, 185_000)
    action = order.actions.get(action="edit_lines")
    assert [row["quantity"] for row in action.context["before"]] == [2, 2]
    assert [row["quantity"] for row in action.context["after"]] == [1, 0]


def test_add_product_cash_at_current_price(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot", price=30_000)

    response = edit(admin, order, [kept(first, 2), kept(second, 2), added(carrot, 3)])

    line = order.lines.get(product=carrot)
    assert (line.quantity, line.ordered_quantity, line.position) == (3, 0, 2)
    assert (line.unit_price_vnd_snapshot, line.cash_subtotal_vnd) == (30_000, 90_000)
    assert line.quota_group_id is None
    hold = open_stock(line)
    assert (hold.quantity, hold.farm_id) == (3, carrot.farm_offers.get().farm_id)
    assert order.subtotal_vnd == 250_000
    assert [row["quantity"] for row in response.data["data"]["lines"]] == [2, 2, 3]


def test_add_product_beyond_free_stock_changes_nothing(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot", quantity=2)
    before = order.updated_at

    response = edit(admin, order, [kept(first, 2), added(carrot, 3)], code=409)

    assert error_code(response) == "store_stock_changed"
    assert response.data["errors"][0]["context"]["available_quantity"] == 2
    order.refresh_from_db()
    assert order.updated_at == before
    assert not order.lines.filter(product=carrot).exists()
    assert open_stock(second).quantity == 2


def test_an_added_product_is_held_at_the_farm_the_admin_chose(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    farm_b = add_farm(carrot, quantity=4)

    edit(admin, order, [kept(first, 2), kept(second, 2), added(carrot, 3, farm=farm_b)])

    assert open_stock(order.lines.get(product=carrot)).farm_id == farm_b.pk


def test_a_chosen_farm_short_of_stock_changes_nothing(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    farm_b = add_farm(carrot, quantity=2)
    before = order.updated_at

    response = edit(admin, order, [kept(first, 2), added(carrot, 3, farm=farm_b)], code=409)

    assert error_code(response) == "store_stock_changed"
    assert response.data["errors"][0]["context"] == {
        "product_id": str(carrot.pk),
        "available_quantity": 2,
    }
    order.refresh_from_db()
    assert order.updated_at == before
    assert not order.lines.filter(product=carrot).exists()


def test_a_farm_that_does_not_offer_the_product_is_refused(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    elsewhere = Farm.objects.create(
        name_vi="Nông trại C", name_en="Farm C", location_vi="Huế", location_en="Hue"
    )

    response = edit(admin, order, [kept(first, 2), added(carrot, 1, farm=elsewhere)], code=400)

    assert error_code(response) == "store_farm_invalid"
    assert response.data["errors"][0]["context"]["product_id"] == str(carrot.pk)
    assert not order.lines.filter(product=carrot).exists()


def test_a_removed_line_brought_back_does_not_take_a_farm(two_lines, admin):
    order, second_product = two_lines
    first, second = order.lines.order_by("position")
    edit(admin, order, [kept(first, 2)])
    farm = second_product.farm_offers.get().farm

    response = edit(admin, order, [kept(first, 2), added(second_product, 1, farm=farm)], code=400)

    assert error_code(response) == "store_order_invalid"
    second.refresh_from_db()
    assert second.quantity == 0


def test_a_kept_line_does_not_take_a_farm(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    item = {**kept(first, 2), "farm_id": str(first.product.farm_offers.get().farm_id)}
    edit(admin, order, [item], code=400)


def test_raise_beyond_free_stock_is_refused(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    # Ten in stock; this order holds two of them.
    response = edit(admin, order, [kept(first, 11)], code=409)
    assert error_code(response) == "store_stock_changed"
    assert response.data["errors"][0]["context"]["available_quantity"] == 10


def test_raise_cash_line_stays_cash(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    edit(admin, order, [kept(first, 5), kept(second, 2)])
    first.refresh_from_db()
    assert (first.quantity, first.quota_quantity, first.cash_subtotal_vnd) == (5, 0, 200_000)
    assert open_stock(first).quantity == 5


def test_price_changed_since_the_screen_loaded(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot", price=30_000)
    response = edit(admin, order, [kept(first, 2), added(carrot, 1, price=25_000)], code=409)
    assert error_code(response) == "store_requote_required"
    assert response.data["errors"][0]["context"]["reason"] == "price_changed"


def test_stale_copy_of_the_order_conflicts(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    stale = order.updated_at
    edit(admin, order, [kept(first, 1), kept(second, 2)])
    response = edit(admin, order, [kept(first, 2), kept(second, 2)], expected=stale, code=409)
    assert error_code(response) == "store_order_state_conflict"
    first.refresh_from_db()
    assert first.quantity == 1


def test_every_line_cannot_be_removed(two_lines, admin):
    order, _ = two_lines
    response = edit(admin, order, [], code=400)
    assert "lines" in str(response.data)


def test_a_product_already_on_the_order_is_not_added_twice(two_lines, admin):
    order, second = two_lines
    first, line = order.lines.order_by("position")
    response = edit(admin, order, [kept(first, 2), kept(line, 2), added(second, 1)], code=400)
    assert error_code(response) == "store_duplicate_product"


def test_a_removed_ordered_line_comes_back_at_its_price(two_lines, admin, store_product):
    order, second = two_lines
    first, line = order.lines.order_by("position")
    edit(admin, order, [kept(first, 2)])
    second.retail_price_vnd = 55_000
    second.save(update_fields=["retail_price_vnd", "updated_at"])

    edit(admin, order, [kept(first, 2), added(second, 3)])

    assert order.lines.count() == 2
    line.refresh_from_db()
    assert (line.quantity, line.unit_price_vnd_snapshot, line.cash_subtotal_vnd) == (
        3,
        40_000,
        120_000,
    )
    assert line.stock_reservations.count() == 1
    assert open_stock(line).quantity == 3


def test_a_line_added_then_removed_is_deleted(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    edit(admin, order, [kept(first, 2), kept(second, 2), added(carrot, 1)])
    edit(admin, order, [kept(first, 2), kept(second, 2)])
    assert not order.lines.filter(product=carrot).exists()
    assert order.subtotal_vnd == 160_000


def test_a_replayed_save_applies_once(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    key = uuid4()
    expected = order.updated_at
    lines = [kept(first, 2), kept(second, 2), added(carrot, 1)]
    edit(admin, order, lines, expected=expected, key=key)
    replay = edit(admin, order, lines, expected=expected, key=key)
    assert replay.data["meta"]["action_receipt"]["idempotency_key"] == str(key)
    assert order.lines.filter(product=carrot).count() == 1
    assert StoreStockReservation.objects.filter(product=carrot).count() == 1
    changed = edit(admin, order, lines[:2], expected=expected, key=key, code=409)
    assert error_code(changed) == "store_idempotency_conflict"


def test_only_preparing_customer_and_admin_orders_offer_the_edit(two_lines, admin):
    order, _ = two_lines
    assert "edit_lines" in services.allowed_order_actions(order, admin=True)
    order.source = "csa_round"
    assert not services.order_action_allowed(order, "edit_lines")
    order.source, order.status = "customer", "pending_review"
    assert not services.order_action_allowed(order, "edit_lines")


def test_cancel_after_an_edit_returns_every_hold(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    edit(admin, order, [kept(first, 3), added(carrot, 2)])
    response = act(admin, {"id": str(order.pk)}, "cancel", reason="Khách đổi ý")
    assert response.status_code == 200, response.data
    assert not StoreStockReservation.objects.filter(
        line__order=order, released_at__isnull=True
    ).exists()


# Points --------------------------------------------------------------------------------


@pytest.fixture
def member(active_user, store_product, supported_area, payment_settings):
    """Four points: two units of the product, at two points each."""
    attach_active_membership(active_user, store_product)
    return active_user


def member_order(admin, product, buyer, *, quantity=2, use_quota=True, **changes):
    data = create_recorded(
        admin, body_for(product, buyer, quantity=quantity, use_quota=use_quota, **changes)
    )
    return StoreOrder.objects.get(pk=data["id"])


def test_added_product_with_points_spends_points_first(admin, member, store_product):
    order = member_order(admin, store_product, member, use_quota=False)
    cherry = clone_product(store_product)
    first = order.lines.get()

    edit(admin, order, [kept(first, 2), added(cherry, 3, use_quota=True)])

    line = order.lines.get(product=cherry)
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (3, 2, 1)
    assert (line.quota_units, line.quota_group_id) == (4, store_product.csa_quota_group_id)
    assert open_points(line) == 4
    assert order.subtotal_vnd == 80_000 + 45_000


def test_raised_points_line_spends_points_first(admin, member, store_product):
    grant(8)
    order = member_order(admin, store_product, member, quantity=1)
    line = order.lines.get()
    assert (line.quota_quantity, open_points(line)) == (1, 2)

    edit(admin, order, [kept(line, 3)])

    line.refresh_from_db()
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (3, 3, 0)
    assert open_points(line) == 6


def test_points_a_lowered_line_frees_pay_for_an_added_line(admin, member, store_product):
    order = member_order(admin, store_product, member, quantity=2)
    first = order.lines.get()
    assert open_points(first) == 4  # Every point is held.
    cherry = clone_product(store_product)

    edit(admin, order, [kept(first, 1), added(cherry, 1, use_quota=True)])

    first.refresh_from_db()
    line = order.lines.get(product=cherry)
    assert (first.quota_quantity, open_points(first)) == (1, 2)
    assert (line.quota_quantity, open_points(line)) == (1, 2)


def test_removed_points_line_gives_its_points_back(admin, member, store_product):
    order = member_order(admin, store_product, member, quantity=2)
    first = order.lines.get()
    carrot = make_store_product(slug="carrot")
    edit(admin, order, [added(carrot, 1)])
    first.refresh_from_db()
    assert (first.quantity, first.quota_quantity, open_points(first)) == (0, 0, 0)


def test_no_points_once_the_paying_membership_ended(admin, member, store_product):
    order = member_order(admin, store_product, member, quantity=1)
    first = order.lines.get()
    cherry = clone_product(store_product)
    today = timezone.localdate()
    Membership.objects.update(start_date=today - timedelta(days=60), end_date=today)

    response = edit(admin, order, [kept(first, 1), added(cherry, 1, use_quota=True)], code=400)
    assert error_code(response) == "store_quota_unavailable"


def test_a_guest_order_cannot_use_points(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    response = edit(
        admin,
        order,
        [kept(first, 2), kept(second, 2), added(carrot, 1, use_quota=True)],
        code=400,
    )
    assert error_code(response) == "store_quota_unavailable"


def test_payment_status_follows_the_total(admin, member, store_product):
    order = member_order(admin, store_product, member, quantity=2, shipping_fee_vnd="0")
    first = order.lines.get()
    assert (order.total_vnd, order.payment_status) == (0, "not_required")
    carrot = make_store_product(slug="carrot", price=30_000)

    edit(admin, order, [kept(first, 2), added(carrot, 1)])
    assert (order.total_vnd, order.payment_status) == (30_000, "unconfirmed")

    edit(admin, order, [kept(first, 2)])
    assert (order.total_vnd, order.payment_status) == (0, "not_required")


# Preview and preparing from the saved lines -------------------------------------------


def preview(admin, order, lines, *, code=200):
    order.refresh_from_db()
    response = admin.post(
        f"/api/v1/admin/store-orders/{order.pk}/edit-lines/preview",
        {"lines": lines, "expected_updated_at": order.updated_at.isoformat()},
        format="json",
    )
    assert response.status_code == code, response.data
    return response


def test_preview_shows_the_saved_result_and_writes_nothing(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot", price=30_000)
    before = (order.updated_at, order.lines.count(), StoreStockReservation.objects.count())

    response = preview(admin, order, [kept(first, 1), added(carrot, 2)])

    data = response.data["data"]
    assert data["subtotal_vnd"] == "100000"
    assert [line["quantity"] for line in data["lines"]] == [1, 0, 2]
    order.refresh_from_db()
    assert (order.updated_at, order.lines.count(), StoreStockReservation.objects.count()) == before
    assert not order.actions.filter(action="edit_lines").exists()


def test_preview_reports_errors_like_a_save(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    response = preview(admin, order, [kept(first, 11)], code=409)
    assert error_code(response) == "store_stock_changed"


def test_preview_checks_the_chosen_farm(two_lines, admin):
    order, _ = two_lines
    first, _second = order.lines.order_by("position")
    carrot = make_store_product(slug="carrot")
    farm_b = add_farm(carrot, quantity=2)
    response = preview(admin, order, [kept(first, 2), added(carrot, 3, farm=farm_b)], code=409)
    assert error_code(response) == "store_stock_changed"


def test_preview_lists_products_that_may_use_points(admin, member, store_product):
    order = member_order(admin, store_product, member, use_quota=False)
    carrot = make_store_product(slug="carrot")
    response = preview(admin, order, [kept(order.lines.get(), 2), added(carrot, 1)])
    assert response.data["meta"]["quota_eligible_product_ids"] == [str(store_product.pk)]


def test_guest_preview_lists_no_points(two_lines, admin):
    order, _ = two_lines
    first, second = order.lines.order_by("position")
    response = preview(admin, order, [kept(first, 2), kept(second, 2)])
    assert response.data["meta"]["quota_eligible_product_ids"] == []


def prepare_saved(admin, order):
    lines = [
        {
            "line_id": str(line.pk),
            "quantity": line.quantity,
            "farm_id": str(line.product.farm_offers.get().farm_id),
        }
        for line in order.lines.filter(quantity__gt=0).select_related("product")
    ]
    response = act(admin, {"id": str(order.pk)}, "prepare", lines=lines)
    assert response.status_code == 200, response.data
    order.refresh_from_db()
    return order


def test_prepare_keeps_the_points_saved_after_the_membership_ends(admin, member, store_product):
    grant(8)
    order = member_order(admin, store_product, member, quantity=2)
    line = order.lines.get()
    edit(admin, order, [kept(line, 4)])
    line.refresh_from_db()
    assert line.quota_quantity == 4
    today = timezone.localdate()
    Membership.objects.update(start_date=today - timedelta(days=60), end_date=today)

    prepare_saved(admin, order)

    line.refresh_from_db()
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (4, 4, 0)


def test_prepare_raises_an_added_points_line_from_its_saved_quantity(admin, member, store_product):
    grant(4)
    order = member_order(admin, store_product, member, quantity=2)  # Takes every point.
    cherry = clone_product(store_product)
    edit(
        admin,
        order,
        [kept(order.lines.get(product=store_product), 2), added(cherry, 1, use_quota=True)],
    )
    line = order.lines.get(product=cherry)
    assert line.quota_quantity == 0
    grant(6)  # Two more points arrive: one more unit.
    farm_id = str(cherry.farm_offers.get().farm_id)
    first = order.lines.get(product=store_product)
    response = act(
        admin,
        {"id": str(order.pk)},
        "prepare",
        lines=[
            {
                "line_id": str(first.pk),
                "quantity": 2,
                "farm_id": str(store_product.farm_offers.get().farm_id),
            },
            {"line_id": str(line.pk), "quantity": 2, "farm_id": farm_id},
        ],
    )
    assert response.status_code == 200, response.data
    line.refresh_from_db()
    assert (line.quantity, line.quota_quantity, line.cash_quantity) == (2, 1, 1)


# Fixes from review ----------------------------------------------------------------------


def test_a_removed_points_line_comes_back_with_points(admin, member, store_product):
    order = member_order(admin, store_product, member, quantity=1)
    line = order.lines.get()
    carrot = make_store_product(slug="carrot")
    edit(admin, order, [added(carrot, 1)])
    line.refresh_from_db()
    assert open_points(line) == 0

    edit(admin, order, [added(store_product, 1), kept(order.lines.get(product=carrot), 1)])

    line.refresh_from_db()
    assert (line.quantity, line.quota_quantity, open_points(line)) == (1, 1, 2)
    assert line.quota_reservations.count() == 1


def test_points_freed_after_the_term_ended_expire(admin, member, store_product, monkeypatch):
    from datetime import datetime, time
    from zoneinfo import ZoneInfo

    from memberships.models import MembershipCycleQuota

    order = member_order(admin, store_product, member, quantity=2)
    line = order.lines.get()
    quota = MembershipCycleQuota.objects.get()
    assert (quota.remaining_units, open_points(line)) == (4, 4)
    membership = quota.cycle.membership
    now = datetime.combine(membership.end_date, time.min, ZoneInfo("Asia/Ho_Chi_Minh"))
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: now.date())

    edit(admin, order, [kept(line, 1)])

    quota.refresh_from_db()
    # The line still holds 2 points; the 2 it gave back are held by nothing and expire.
    assert (quota.remaining_units, quota.expired_units) == (2, 2)


def test_an_order_without_points_starts_the_due_cycle_for_an_added_line(
    admin, member, store_product
):
    from memberships.models import MembershipCycle, MembershipCycleQuota

    order = member_order(admin, store_product, member, use_quota=False)
    MembershipCycleQuota.objects.all().delete()
    MembershipCycle.objects.all().delete()  # Today's cycle has not been created yet.
    cherry = clone_product(store_product)

    edit(admin, order, [kept(order.lines.get(), 2), added(cherry, 3, use_quota=True)])

    line = order.lines.get(product=cherry)
    assert (line.quota_quantity, line.cash_quantity, open_points(line)) == (2, 1, 4)


def test_points_added_while_preparing_are_used_from_the_membership_that_paid(
    admin, member, store_product
):
    from memberships.models import MembershipUsageOrder

    order = member_order(admin, store_product, member, use_quota=False)
    paying = Membership.objects.get()
    # The order was placed under an earlier membership that has since ended.
    today = timezone.localdate()
    earlier = Membership.objects.get(pk=paying.pk)
    earlier.pk = None
    earlier.start_date, earlier.end_date = today - timedelta(days=60), today - timedelta(days=30)
    earlier.farmbrite_order_reference = f"TEST-{uuid4()}"
    earlier.farmbrite_order_reference_key = str(uuid4())
    earlier.save()
    placed = timezone.now() - timedelta(days=40)
    StoreOrder.objects.filter(pk=order.pk).update(created_at=placed)
    Membership.objects.filter(pk=earlier.pk).update(activated_at=placed - timedelta(days=1))
    order.refresh_from_db()
    assert services._store_order_membership_id(order) == earlier.pk
    cherry = clone_product(store_product)
    edit(admin, order, [kept(order.lines.get(), 2), added(cherry, 1, use_quota=True)])

    prepare_saved(admin, order)

    usage = MembershipUsageOrder.objects.get(store_order=order)
    assert usage.membership_id == paying.pk
