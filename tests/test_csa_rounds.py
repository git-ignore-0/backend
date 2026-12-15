"""CSA rounds: shared-resource holds, deadlines and membership entitlement."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.contrib.auth.models import Group
from django.db import close_old_connections, connection
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import (
    Product,
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreQuotaReservation,
    StoreStockAllocation,
    StoreStockMovement,
    StoreStockReservation,
)
from commerce.store_orders import StoreOrderError
from commerce.store_views import order_payload
from farms.models import FarmProductStockBatch
from identity.models import AccountStatus, User
from memberships import csa_rounds as service
from memberships.csa_payloads import selection_payload
from memberships.models import (
    CSAQuotaHold,
    CSASelection,
    CSASelectionEvent,
    CSASelectionLine,
    CSAStockHold,
    Membership,
    MembershipCycle,
    MembershipCycleQuota,
    MembershipUsageAllocation,
    MembershipUsageLine,
    MembershipUsageOrder,
    MembershipUsageReversal,
)
from tests.db_assertions import rejected_by_check
from tests.test_store_orders import (
    assert_admin_action_receipt,
    attach_active_membership,
    prepare_over_api,
)
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_orders import zero_shipping_fee as zero_shipping_fee

pytestmark = pytest.mark.django_db


@pytest.fixture
def context(active_user, store_product, monkeypatch):
    # Use an elapsed daytime anchor (07:00 VN), independent of the run hour.
    now = timezone.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(timezone, "now", lambda: now)
    membership = attach_active_membership(active_user, store_product)
    store_product.csa_quota_cost = Decimal("1")
    store_product.save(update_fields=["csa_quota_cost"])
    round_ = service.create_round_configuration(
        name="CSA",
        opens_at=now - timedelta(hours=1),
        closes_at=now + timedelta(hours=1),
        delivery_date=timezone.localdate(now) + timedelta(days=1),
        actor=active_user,
    )
    round_ = service.publish_round_configuration(configuration_id=round_.pk).rounds.get()
    return active_user, store_product, membership, round_, now


def save(context, quantity=2, **kwargs):
    user, product, _, round_, _ = context
    return service.save_selection(
        round_id=round_.pk,
        user=user,
        lines=[{"product_id": product.pk, "quantity": quantity}],
        **kwargs,
    )


def test_first_selection_reads_fresh_account_contact_and_edits_keep_snapshot(context):
    user, *_ = context
    User.objects.filter(pk=user.pk).update(name="Tên đã đổi", login_phone_number="0987654321")

    selected = save(context)
    assert selected.address_snapshot["recipient_name_snapshot"] == "Tên đã đổi"
    assert selected.address_snapshot["phone_e164_snapshot"] == "+84987654321"

    User.objects.filter(pk=user.pk).update(name="Tên đổi tiếp", login_phone_number="0912345678")
    edited = save(context, quantity=1)
    assert edited.pk == selected.pk
    assert edited.address_snapshot == selected.address_snapshot


def test_first_selection_requires_login_phone_even_with_legacy_delivery_phone(context):
    user, *_ = context
    User.objects.filter(pk=user.pk).update(login_phone_number=None)
    with pytest.raises(StoreOrderError, match="store_shipping_address_required"):
        save(context)
    assert not CSASelection.objects.exists()


def publish_overlapping_round(context):
    user, _, _, round_, now = context
    later = service.create_round_configuration(
        name="Next",
        opens_at=now,
        closes_at=now + timedelta(hours=2),
        delivery_date=round_.delivery_date,
        actor=user,
    )
    return service.publish_round_configuration(configuration_id=later.pk).rounds.get()


@pytest.fixture(params=["quota", "stock"])
def overlapping_reservation_case(context, request):
    user, product, membership, round_, _ = context
    later = publish_overlapping_round(context)
    second_buyer = user  # Both rounds draw from this member's quota in the quota case.
    if request.param == "stock":
        # Give each buyer independent membership and address locks in the stock case.
        second_buyer = User.objects.create_user(
            email="second-buyer@example.com",
            name="Second buyer",
            login_phone_number="0987654321",
            status=AccountStatus.ACTIVE,
        )
        membership.user.login_phone_number = "+84909876543"
        membership.user.save(update_fields=["login_phone_number"])
        attach_active_membership(second_buyer, product)
        membership.product_snapshots.update(product=product.csa_quota_group)
        product.csa_quota_cost = Decimal("1")
        product.save(update_fields=["csa_quota_cost"])
        FarmProductStockBatch.objects.filter(farm_product__product=product).update(quantity_units=4)
    return round_, later, second_buyer, f"csa_{request.param}_insufficient"


def test_overlapping_rounds_can_open_and_share_quota_and_stock(
    context, overlapping_reservation_case
):
    _, product, _, _, _ = context
    round_, later, second_buyer, error_code = overlapping_reservation_case
    assert service.round_status(round_) == service.round_status(later) == "open"
    first = save(context, quantity=3)
    with pytest.raises(service.CSARoundError, match=error_code):
        service.save_selection(
            round_id=later.pk, user=second_buyer, lines=[{"product_id": product.pk, "quantity": 2}]
        )
    second = service.save_selection(
        round_id=later.pk, user=second_buyer, lines=[{"product_id": product.pk, "quantity": 1}]
    )
    assert first.pk != second.pk
    assert service.reserved_stock([product.pk]) == {product.pk: 4}


@pytest.mark.skipif(
    not connection.features.has_select_for_update,
    reason="Row-lock concurrency requires a database with SELECT FOR UPDATE",
)
@pytest.mark.django_db(transaction=True)
def test_concurrent_overlapping_selections_respect_shared_limits(
    context, overlapping_reservation_case
):
    user, product, _, _, now = context
    first, second, second_buyer, error_code = overlapping_reservation_case
    barrier = Barrier(2)

    def reserve(round_id, buyer):
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            service.save_selection(
                round_id=round_id,
                user=buyer,
                lines=[{"product_id": product.pk, "quantity": 3}],
                now=now,
            )
            return "reserved"
        except service.CSARoundError as error:
            return error.code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            pool.submit(reserve, first.pk, user),
            pool.submit(reserve, second.pk, second_buyer),
        ]
        assert {result.result(timeout=15) for result in results} == {"reserved", error_code}

    assert CSASelection.objects.count() == 1
    assert service.reserved_stock([product.pk]) == {product.pk: 3}


def test_save_holds_points_and_stock_then_close_creates_order_once(context):
    user, product, membership, round_, _ = context
    selected = save(context)
    quota = MembershipCycleQuota.objects.get(cycle__membership=membership)
    assert quota.remaining_units == 4
    from commerce.inventory import inventory_capacity
    from memberships.services import quota_availability_rows

    assert inventory_capacity([product.pk], now=timezone.now()).total_demand[product.pk] == 2
    assert quota_availability_rows(membership)[0][2] == 2
    service.process_round(round_.pk, now=round_.closes_at)
    service.process_round(round_.pk, now=round_.closes_at)
    selected.refresh_from_db()
    quota.refresh_from_db()
    assert selected.order_id
    assert StoreOrder.objects.count() == 1
    assert quota.remaining_units == 2
    assert selected.order.total_vnd == 0
    assert selected.order.delivery_date == round_.delivery_date
    assert selected.state == "locked"


def test_csa_round_order_cannot_lose_its_delivery_date(context):

    save(context)
    service.process_round(context[3].pk, now=context[3].closes_at)
    with rejected_by_check(StoreOrder.objects.all(), "store_csa_round_order_dated"):
        StoreOrder.objects.update(delivery_date=None)


def test_round_uses_carried_points_from_the_previous_membership(context, monkeypatch):
    from memberships.models import MembershipPackageItem
    from memberships.services import assign_membership

    user, product, prior, round_, now = context
    boundary = now + (prior.end_date - timezone.localdate(now))
    clock = boundary - timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: clock)
    MembershipPackageItem.objects.create(
        package=prior.package, product=product.csa_quota_group, quota_units=4
    )
    renewed = assign_membership(
        user_id=user.pk,
        package_id=prior.package_id,
        price_option_id=prior.price_option_id,
        start_date=prior.end_date,
        farmbrite_order_reference="ROUND-RENEWAL",
        actor=user,
    )
    clock = boundary
    round_.opens_at = boundary - timedelta(hours=1)
    round_.closes_at = boundary + timedelta(hours=1)
    round_.delivery_date = prior.end_date + timedelta(days=1)
    round_.save()
    FarmProductStockBatch.objects.filter(farm_product__product=product).update(
        end_date=round_.delivery_date
    )
    selection = save(context, quantity=6)
    assert selection.membership_id == renewed.pk
    holds = selection.quota_holds.values_list("cycle_quota__cycle__membership_id", "units")
    assert dict(holds) == {
        prior.pk: 4,
        renewed.pk: 2,
    }
    service.process_round(round_.pk, now=round_.closes_at)
    selection.refresh_from_db()
    usage = selection.current_usage
    assert usage.membership_id == renewed.pk
    assert usage.lines.get().units == 6


def test_reopen_confirm_twice_and_expiry_refunds_once(context):
    user, _, membership, round_, _ = context
    selection = save(context)
    service.process_round(round_.pk, now=round_.closes_at)
    deadline = service.delivery_start(round_) - timedelta(hours=1)
    for _ in range(2):
        service.reopen_selection(
            selection_id=selection.pk, actor=user, deadline=deadline, now=round_.closes_at
        )
        service.save_selection(
            round_id=round_.pk,
            user=user,
            lines=[{"product_id": context[1].pk, "quantity": 3}],
            now=round_.closes_at,
        )
        service.confirm_selection(selection_id=selection.pk, user=user, now=round_.closes_at)
    assert MembershipCycleQuota.objects.get(cycle__membership=membership).remaining_units == 1
    service.reopen_selection(
        selection_id=selection.pk, actor=user, deadline=deadline, now=round_.closes_at
    )
    service.process_round(round_.pk, now=deadline)
    service.process_round(round_.pk, now=deadline)
    selection.refresh_from_db()
    assert selection.state == "cancelled"
    assert selection.order.status == "cancelled"
    assert MembershipCycleQuota.objects.get(cycle__membership=membership).remaining_units == 4
    with pytest.raises(service.CSARoundError):
        service.reopen_selection(
            selection_id=selection.pk, actor=user, deadline=deadline, now=round_.closes_at
        )


def test_insufficient_points_rolls_back_previous_selection(context):
    selected = save(context)
    with pytest.raises(service.CSARoundError, match="csa_quota_insufficient"):
        save(context, 5)
    selected.refresh_from_db()
    assert selected.lines.get().quantity == 2


def test_api_requires_scopes_and_owns_selection(context, access_token):
    client = APIClient()
    assert client.get("/api/v1/csa-rounds").status_code in (401, 403)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    response = client.get("/api/v1/csa-rounds")
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == str(context[3].pk)
    response = client.put(
        f"/api/v1/csa-rounds/{context[3].pk}/selection",
        {"expected_revision": 0, "lines": [{"product_id": str(context[1].pk), "quantity": 1}]},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert CSASelection.objects.count() == 1


def test_csa_holds_reduce_shared_stock_and_quota_available_to_store(context, access_token):
    from commerce.public_catalog import public_product_queryset, with_public_product_capacity

    selected = save(context)
    (product,) = with_public_product_capacity(public_product_queryset().filter(pk=context[1].pk))
    assert product.available_quantity == 8
    assert selected.quota_holds.get().units == 2
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    quota = client.get("/api/v1/memberships/quota").json()["data"]["products"][0]
    assert (
        quota["remaining_units"],
        quota["reserved_units"],
        quota["available_units"],
    ) == (4, 2, 2)


def test_round_boundary_lock_stale_revision_and_clear(context):
    selection = save(context)
    with pytest.raises(service.CSARoundError, match="csa_selection_stale"):
        save(context, 1, expected_revision=0)
    with pytest.raises(service.CSARoundError, match="csa_selection_locked"):
        save(context, now=context[3].closes_at)
    service.save_selection(round_id=context[3].pk, user=context[0], lines=[])
    service.process_round(context[3].pk, now=context[3].closes_at)
    selection.refresh_from_db()
    assert selection.state == "cancelled"
    assert not StoreOrder.objects.exists()


def test_deadline_must_be_future_and_strictly_before_delivery(context):
    selection = save(context)
    round_ = context[3]
    service.process_round(round_.pk, now=round_.closes_at)
    for deadline in (
        round_.closes_at,
        service.delivery_start(round_),
        service.delivery_start(round_) + timedelta(seconds=1),
    ):
        with pytest.raises(service.CSARoundError, match="csa_reselection_deadline_invalid"):
            service.reopen_selection(
                selection_id=selection.pk, actor=context[0], deadline=deadline, now=round_.closes_at
            )


def test_freeze_preserves_old_round_until_delivery_day_and_blocks_new_round(context, monkeypatch):
    from memberships.services import ensure_due_cycles, sync_membership_status

    user, product, member, round_, now = context
    tomorrow = timezone.localdate(now) + timedelta(days=1)
    member.end_date = tomorrow
    member.save(update_fields=["end_date"])
    quota = MembershipCycleQuota.objects.get(cycle__membership=member)
    quota.cycle.end_date = tomorrow
    quota.cycle.save(update_fields=["end_date"])
    round_.closes_at = now + timedelta(days=1, hours=1)
    round_.delivery_date = timezone.localdate(now) + timedelta(days=3)
    round_.save()
    selection = save(context, 1)
    later = now + timedelta(days=1, hours=2)
    monkeypatch.setattr(timezone, "now", lambda: later)
    member = sync_membership_status(member)
    assert member.status == "frozen"
    ensure_due_cycles(member)
    quota.refresh_from_db()
    assert quota.remaining_units == 4
    service.process_round(round_.pk)
    service.reopen_selection(
        selection_id=selection.pk,
        actor=user,
        deadline=service.delivery_start(round_) - timedelta(hours=1),
    )
    save(context, 3)
    service.confirm_selection(selection_id=selection.pk, user=user)
    quota.refresh_from_db()
    assert quota.remaining_units == 1
    next_ = service.create_round_configuration(
        name="Next",
        opens_at=later,
        closes_at=later + timedelta(hours=1),
        delivery_date=round_.delivery_date,
        actor=user,
    )
    next_ = service.publish_round_configuration(configuration_id=next_.pk).rounds.get()
    with pytest.raises(service.CSARoundError, match="csa_membership_unavailable"):
        service.save_selection(
            round_id=next_.pk, user=user, lines=[{"product_id": product.pk, "quantity": 1}]
        )
    delivery_day_end = service.delivery_start(round_) + timedelta(hours=23, minutes=59, seconds=59)
    monkeypatch.setattr(timezone, "now", lambda: delivery_day_end)
    assert sync_membership_status(member).status == "frozen"
    day_after = service.delivery_start(round_) + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: day_after)
    assert sync_membership_status(member).status == "ended"


def test_order_can_be_allocated_and_delivered_without_double_debit(context, access_token):
    import uuid

    selected = save(context)
    service.process_round(context[3].pk, now=context[3].closes_at)
    selected.refresh_from_db()
    order = selected.order
    context[0].groups.add(Group.objects.get_or_create(name="website_admin")[0])
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    admin = APIClient()
    admin.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    path = f"/api/v1/admin/store-orders/{order.pk}"
    key = str(uuid.uuid4())
    approved = prepare_over_api(admin, order.pk, key=key)
    assert_admin_action_receipt(approved, order.pk, "prepare", key)
    assert approved.json()["data"]["csa"]["selection"]["id"] == str(selected.pk)
    assert approved.json()["data"]["delivery_date"] == context[3].delivery_date.isoformat()
    StoreOrder.objects.filter(pk=order.pk).update(
        delivery_date=timezone.localdate() - timedelta(days=1)
    )
    overdue = admin.get("/api/v1/admin/store-orders", {"overdue": "true"})
    assert [item["id"] for item in overdue.json()["data"]] == [str(order.pk)]
    assert MembershipCycleQuota.objects.get(cycle__membership=context[2]).remaining_units == 2
    assert not selected.stock_holds.exists()
    with pytest.raises(service.CSARoundError):
        service.reopen_selection(
            selection_id=selected.pk,
            actor=context[0],
            deadline=service.delivery_start(context[3]) - timedelta(hours=1),
            now=context[3].closes_at,
        )
    shipping_key = str(uuid.uuid4())
    shipping = admin.post(
        f"{path}/start-delivery", {"idempotency_key": shipping_key}, format="json"
    )
    assert_admin_action_receipt(shipping, order.pk, "start_delivery", shipping_key)
    delivery_key = str(uuid.uuid4())
    delivered = admin.post(f"{path}/deliver", {"idempotency_key": delivery_key}, format="json")
    assert_admin_action_receipt(delivered, order.pk, "deliver", delivery_key)
    replay = prepare_over_api(admin, order.pk, key=key)
    assert_admin_action_receipt(replay, order.pk, "prepare", key)
    # Nothing is left to collect, so delivery completes the order.
    assert replay.json()["data"]["status"] == "completed"
    assert MembershipCycleQuota.objects.get(cycle__membership=context[2]).remaining_units == 2
    selected.refresh_from_db()
    assert selected.state == "delivered"


def test_member_cannot_administer_or_access_another_selection(context, access_token, active_user):
    selected = save(context)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    assert (
        client.post("/api/v1/admin/csa-round-configurations", {}, format="json").status_code == 403
    )
    access_token.scope = "profile"
    access_token.save(update_fields=["scope"])
    assert client.get("/api/v1/csa-rounds").status_code == 403
    access_token.scope = "profile email"
    access_token.save(update_fields=["scope"])
    other = User.objects.create_user(
        email="other@example.com",
        name="Other",
        password="StrongPassword12",
        status=AccountStatus.ACTIVE,
    )
    from allauth.account.models import EmailAddress

    EmailAddress.objects.create(user=other, email=other.email, verified=True, primary=True)
    access_token.user = other
    access_token.save(update_fields=["user"])
    assert (
        client.post(
            f"/api/v1/csa-selections/{selected.pk}/confirm",
            {"expected_revision": selected.revision},
            format="json",
        ).status_code
        == 404
    )


def test_month_rollover_edit_cannot_double_count_preserved_hold(context, monkeypatch):
    from memberships.services import add_months

    user, _, member, round_, now = context
    member.duration_months_snapshot = 2
    member.end_date = add_months(member.start_date, 2)
    member.total_price_vnd_snapshot *= 2
    member.save()
    boundary = add_months(member.start_date, 1)
    quota = MembershipCycleQuota.objects.get(cycle__membership=member)
    quota.cycle.end_date = boundary
    quota.cycle.save(update_fields=["end_date"])
    later = now.replace(year=boundary.year, month=boundary.month, day=boundary.day)
    round_.closes_at = later + timedelta(hours=1)
    round_.delivery_date = timezone.localdate(later) + timedelta(days=1)
    round_.save()
    from farms.models import FarmProductStockBatch

    FarmProductStockBatch.objects.filter(farm_product__product=context[1]).update(
        end_date=round_.delivery_date
    )
    save(context, 2)
    monkeypatch.setattr(timezone, "now", lambda: later)
    with pytest.raises(service.CSARoundError, match="csa_quota_insufficient"):
        save(context, 9)
    assert sum(save(context, 8).quota_holds.values_list("units", flat=True)) == 8


def test_admin_api_round_crud_publish_cancel_and_private_contract(context, access_token):
    from django.contrib.auth.models import Group
    from django.core.management import call_command

    user, _, member, round_, now = context
    group, _ = Group.objects.get_or_create(name="website_admin")
    user.groups.add(group)
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    selected = save(context)
    assert client.get(f"/api/v1/admin/csa-rounds/{round_.pk}/selections").status_code == 200
    request = {
        "name": "Later",
        "opens_at": (round_.closes_at + timedelta(seconds=1)).isoformat(),
        "closes_at": (round_.closes_at + timedelta(hours=1)).isoformat(),
        "delivery_date": round_.delivery_date.isoformat(),
    }
    response = client.post(
        "/api/v1/admin/csa-round-configurations", {**request, "products": []}, format="json"
    )
    assert response.status_code == 400
    response = client.post("/api/v1/admin/csa-round-configurations", request, format="json")
    assert response.status_code == 201, response.json()
    pk = response.json()["data"]["id"]
    assert (
        client.patch(
            f"/api/v1/admin/csa-round-configurations/{pk}", {"name": "Edited"}, format="json"
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/admin/csa-round-configurations/{pk}/publish", {}, format="json"
        ).status_code
        == 200
    )
    response = client.get(f"/api/v1/csa-rounds/{round_.pk}/products")
    assert response.status_code == 200, response.json()
    assert response["Cache-Control"] == "private, no-store"
    assert response.json()["data"][0]["available_quantity"] == 10
    assert response.json()["quota"][0]["available_units"] == "4.00"
    # Command and normal reads may both reconcile; neither may double debit.
    monkey_now = round_.closes_at
    service.process_round(round_.pk, now=monkey_now)
    call_command("process_csa_rounds")
    response = client.post(
        f"/api/v1/admin/csa-rounds/{round_.pk}/cancel", {"reason": "No harvest"}, format="json"
    )
    assert response.status_code == 200, response.json()
    selected.refresh_from_db()
    assert selected.state == "cancelled"
    assert MembershipCycleQuota.objects.get(cycle__membership=member).remaining_units == 4


def test_delayed_save_rechecks_cutoff_after_waiting_for_locks(context, monkeypatch):
    original = service._lock_resources

    def wait_then_lock(selection, products):
        locked = original(selection, products)
        monkeypatch.setattr(timezone, "now", lambda: context[3].closes_at)
        return locked

    monkeypatch.setattr(service, "_lock_resources", wait_then_lock)
    with pytest.raises(service.CSARoundError, match="csa_selection_locked"):
        save(context)


def test_frozen_old_order_does_not_take_new_membership_points(context, monkeypatch):
    import copy
    import uuid

    from memberships.services import sync_membership_status

    user, product, member, round_, now = context
    member.end_date = timezone.localdate(now) + timedelta(days=1)
    member.save(update_fields=["end_date"])
    round_.closes_at = now + timedelta(hours=2)
    round_.delivery_date = timezone.localdate(now) + timedelta(days=2)
    round_.save()
    selected = save(context, 1)
    service.process_round(round_.pk, now=round_.closes_at)
    later = now + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    member = sync_membership_status(member)
    assert member.status == "frozen"
    fresh = copy.copy(member)
    fresh.pk = uuid.uuid4()
    fresh.start_date = member.end_date
    fresh.end_date = fresh.start_date + timedelta(days=30)
    fresh.extension_end_date = None
    fresh.status = "active"
    fresh.current_slot = True
    fresh.farmbrite_order_reference = str(uuid.uuid4())
    fresh.farmbrite_order_reference_key = str(uuid.uuid4())
    fresh.save(force_insert=True)
    service.reopen_selection(
        selection_id=selected.pk,
        actor=user,
        deadline=service.delivery_start(round_) - timedelta(hours=1),
    )
    save(context, 3)
    service.confirm_selection(selection_id=selected.pk, user=user)
    selected.refresh_from_db()
    assert selected.membership_id == member.pk
    assert selected.current_usage.membership_id == member.pk
    assert not fresh.usage_orders.exists()


def test_order_detail_reconciles_expired_reselection_without_worker(
    context, access_token, monkeypatch
):
    selected = save(context)
    service.process_round(context[3].pk, now=context[3].closes_at)
    selected.refresh_from_db()
    deadline = service.delivery_start(context[3]) - timedelta(hours=1)
    service.reopen_selection(
        selection_id=selected.pk, actor=context[0], deadline=deadline, now=context[3].closes_at
    )
    access_token.expires = deadline + timedelta(days=1)
    access_token.save(update_fields=["expires"])
    monkeypatch.setattr(timezone, "now", lambda: deadline)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    response = client.get(f"/api/v1/store-orders/{selected.order_id}")
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["status"] == "cancelled"
    assert MembershipCycleQuota.objects.get(cycle__membership=context[2]).remaining_units == 4


def test_store_release_at_cycle_boundary_preserves_csa_points(
    zero_shipping_fee, context, monkeypatch
):
    import uuid

    from commerce.models import ShippingAddress
    from commerce.store_orders import cancel_store_order
    from memberships.services import ensure_due_cycles
    from tests.test_store_orders import quota_checkout_payload

    user, product, member, round_, now = context
    tomorrow = now + timedelta(days=1)
    quota = MembershipCycleQuota.objects.get(cycle__membership=member)
    quota.cycle.end_date = timezone.localdate(tomorrow)
    quota.cycle.save(update_fields=["end_date"])
    round_.closes_at = tomorrow + timedelta(hours=1)
    round_.delivery_date = timezone.localdate(tomorrow) + timedelta(days=1)
    round_.save()
    save(context, 1)
    from types import SimpleNamespace

    client = APIClient()
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email"))
    response = client.post(
        "/api/v1/public/store-checkouts",
        quota_checkout_payload(
            product, ShippingAddress.objects.get(user=user), quantity=1, expected_available=9
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    order_id = response.json()["data"]["id"]
    monkeypatch.setattr(timezone, "now", lambda: tomorrow)
    ensure_due_cycles(member)
    cancel_store_order(order_id=order_id, actor=user, idempotency_key=uuid.uuid4(), reason="cancel")
    quota.refresh_from_db()
    assert quota.remaining_units == 4
    assert quota.expired_units == 0
    assert service.reserved_quota([quota.pk]) == {quota.pk: 1}


@pytest.mark.parametrize("hour", [15, 16, 17])
def test_shared_context_remains_valid_around_vietnam_midnight(
    active_user, store_product, monkeypatch, request, hour
):
    late = timezone.now().replace(hour=hour, minute=30, second=0, microsecond=0)
    monkeypatch.setattr(timezone, "now", lambda: late)
    value = request.getfixturevalue("context")
    round_ = value[3]
    assert round_.closes_at < service.delivery_start(round_)
    assert round_.closes_at < service.delivery_start(round_) - timedelta(hours=1)
    selected = save(value)
    assert selected.lines.count() == 1


def test_native_csa_buy_again_is_rejected_by_api_as_well_as_projection(context):
    from types import SimpleNamespace

    selected = save(context)
    service.process_round(context[3].pk, now=context[3].closes_at)
    selected.refresh_from_db()
    client = APIClient()
    client.force_authenticate(context[0], token=SimpleNamespace(scope="profile email"))
    detail = client.get(f"/api/v1/store-orders/{selected.order_id}")
    assert detail.status_code == 200
    assert detail.json()["data"]["can_buy_again"] is False
    before = StoreOrder.objects.count()
    response = client.get(f"/api/v1/store-orders/{selected.order_id}/buy-again?locale=vi")
    assert response.status_code == 404
    assert StoreOrder.objects.count() == before


def test_discontinued_selection_retains_snapshot_then_reduces_hold(context):
    user, product, _, round_, _ = context
    first = save(context, quantity=3)
    snapshot = first.lines.get().snapshot
    from commerce.services import transition_product

    transition_product(
        actor=user, product_id=product.pk, expected_status="active", target_status="discontinued"
    )
    product.retail_price_vnd += 1000
    product.save(update_fields=["retail_price_vnd"])
    kept = save(context, quantity=3, expected_revision=first.revision)
    assert kept.lines.get().snapshot == snapshot
    reduced = save(context, quantity=2, expected_revision=kept.revision)
    assert reduced.lines.get().snapshot == snapshot
    assert reduced.stock_holds.get().quantity == 2
    assert reduced.quota_holds.get().units == Decimal("2")
    with pytest.raises(service.CSARoundError, match="csa_product_unavailable"):
        save(context, quantity=3, expected_revision=reduced.revision)
    empty = service.save_selection(
        round_id=round_.pk, user=user, lines=[], expected_revision=reduced.revision
    )
    assert not empty.stock_holds.exists()
    assert not empty.quota_holds.exists()
    with pytest.raises(service.CSARoundError, match="csa_product_unavailable"):
        save(context, quantity=1, expected_revision=empty.revision)


@pytest.mark.parametrize("target", ["draft", "discontinued"])
def test_csa_catalog_uses_actual_hold_and_legacy_snapshot(context, target):
    from types import SimpleNamespace

    user, product, _, round_, _ = context
    selected = save(context)
    original = selected.lines.get().snapshot
    product.retail_price_vnd += 1000
    Product.objects.filter(pk=product.pk).update(
        status=target,
        is_active=target == "draft",
        is_published=False,
        retail_price_vnd=product.retail_price_vnd,
    )
    client = APIClient()
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email"))
    path = f"/api/v1/csa-rounds/{round_.pk}/products"
    rows = client.get(path).json()["data"]
    assert len(rows) == 1
    assert rows[0]["selection_mode"] == "held_only"
    assert rows[0]["available_quantity"] == 2
    assert rows[0]["unit_size"] == original["unit_size"]
    assert rows[0]["csa_quota_group"]["cost"] == original["quota_cost"]
    assert save(context, quantity=2).lines.get().snapshot == original
    selected.stock_holds.all().delete()
    assert client.get(path).json()["data"] == []
    with pytest.raises(service.CSARoundError, match="csa_product_unavailable"):
        save(context)


def test_invoice_keeps_translations_private_to_order_detail(context):
    _, product, _, round_, _ = context
    product.unit_label_vi, product.unit_label_en = "túi", "bag"
    product.save(update_fields=["unit_label_vi", "unit_label_en"])
    selection = save(context)
    public_line = selection_payload(selection)["lines"][0]
    assert "names" not in public_line and "unit_labels" not in public_line
    assert selection.events.get(action="saved").context["lines"] == [public_line]
    product.translations.filter(locale="en").update(name="New tomato")
    Product.objects.filter(pk=product.pk).update(unit_label_en="box")
    service.process_round(round_.pk, now=round_.closes_at)
    selection.refresh_from_db()
    line = selection.order.lines.get()
    assert line.names_snapshot == {"vi": "Cà chua", "en": "Tomato"}
    assert line.unit_labels_snapshot == {"vi": "túi", "en": "bag"}


@pytest.mark.parametrize(("first", "last"), [("vi", "en"), ("en", "vi")])
def test_legacy_csa_line_keeps_original_language_when_selection_locale_changes(
    context, first, last
):
    _, product, _, round_, _ = context
    product.unit_label_vi, product.unit_label_en = "túi", "bag"
    product.save(update_fields=["unit_label_vi", "unit_label_en"])
    selection = save(context, locale=first)
    held = selection.lines.get()
    held.snapshot.pop("names")
    held.snapshot.pop("unit_labels", None)
    held.save(update_fields=["snapshot"])
    selection = save(context, locale=last, expected_revision=selection.revision)
    service.process_round(round_.pk, now=round_.closes_at)
    selection.refresh_from_db()
    line = order_payload(selection.order, admin=True)["lines"][0]
    assert line["name"] == held.snapshot["name"]
    assert line["names"] == {"vi": "Cà chua", "en": "Tomato"}
    assert line["unit_labels"] == {"vi": "túi", "en": "bag"}

    # A later rename must not put the old name in the opposite language.
    product.translations.filter(locale=first).update(name="Renamed")
    renamed = order_payload(selection.order, admin=True)["lines"][0]
    assert renamed["names"] == line["names"]

    # Orders written before bilingual snapshots also need a safe read path.
    selection.order.lines.update(names_snapshot=None, unit_labels_snapshot=None)
    legacy = order_payload(selection.order, admin=True)["lines"][0]
    assert legacy["names"] == line["names"]
    Product.objects.filter(pk=product.pk).update(unit_label_vi="kg", unit_label_en="kg")
    ambiguous = order_payload(selection.order, admin=True)["lines"][0]
    assert ambiguous["names"] == {}
    assert ambiguous["name"] == held.snapshot["name"]
    assert ambiguous["unit_labels"] == {}


@pytest.mark.parametrize("locale", ["vi", "en"])
@pytest.mark.parametrize("legacy", ["selection", "order"])
def test_legacy_csa_invoice_preserves_renamed_product_with_shared_unit(context, locale, legacy):
    _, product, _, round_, _ = context
    selection = save(context, locale=locale)
    held = selection.lines.get()
    original = held.snapshot["name"]
    assert product.unit_label_vi == product.unit_label_en == "kg"
    if legacy == "selection":
        held.snapshot.pop("names")
        held.snapshot.pop("unit_labels")
        held.save(update_fields=["snapshot"])
        product.translations.filter(locale=locale).update(name="Renamed")

    service.process_round(round_.pk, now=round_.closes_at)
    selection.refresh_from_db()
    if legacy == "order":
        selection.order.lines.update(names_snapshot=None, unit_labels_snapshot=None)
        product.translations.filter(locale=locale).update(name="Renamed")

    line = order_payload(selection.order, admin=True)["lines"][0]
    assert line["name"] == original
    assert line["names"] == {}


def test_held_selection_keeps_terms_after_resale_and_cannot_recreate_hold_after_reopen(context):
    from commerce.services import CatalogConflict, transition_product, update_product

    user, product, membership, round_, _ = context
    selection = save(context)
    original = selection.lines.get().snapshot
    transition_product(
        actor=user, product_id=product.pk, expected_status="active", target_status="discontinued"
    )
    with pytest.raises(CatalogConflict, match="product_csa_hold_in_use"):
        update_product(actor=user, product=product, payload={"csa_quota_cost": Decimal("2")})
    update_product(actor=user, product=product, payload={"retail_price_vnd": 50000})
    transition_product(
        actor=user, product_id=product.pk, expected_status="discontinued", target_status="active"
    )
    assert save(context).lines.get().snapshot == original
    transition_product(
        actor=user, product_id=product.pk, expected_status="active", target_status="discontinued"
    )

    service.process_round(round_.pk, now=round_.closes_at)
    selection.refresh_from_db()
    assert selection.order.lines.get().unit_price_vnd_snapshot == original["unit_price_vnd"]
    deadline = service.delivery_start(round_) - timedelta(hours=1)
    service.reopen_selection(
        selection_id=selection.pk, actor=user, deadline=deadline, now=round_.closes_at
    )
    assert not selection.stock_holds.exists()
    assert not selection.lines.exists()
    with pytest.raises(service.CSARoundError, match="csa_product_unavailable"):
        save(context, now=round_.closes_at)
    service.process_round(round_.pk, now=deadline)
    service.process_round(round_.pk, now=deadline)
    assert MembershipCycleQuota.objects.get(cycle__membership=membership).remaining_units == 4


def test_reselection_protects_held_quota_across_cycles_without_duplicating_old_credit(
    context, monkeypatch
):
    from commerce.models import ProductTranslation
    from farms.models import FarmProduct
    from memberships.models import MembershipCycle

    user, product, membership, round_, now = context
    today = timezone.localdate(now)
    quota = MembershipCycleQuota.objects.get(cycle__membership=membership)
    # Two overlapping quota rows in the test let the selection span both cycles,
    # then the first expires while the reselection is still open.
    quota.cycle.end_date = today + timedelta(days=1)
    quota.cycle.save(update_fields=["end_date"])
    cycle = MembershipCycle.objects.create(
        membership=membership, sequence=2, start_date=today, end_date=today + timedelta(days=25)
    )
    new_quota = MembershipCycleQuota.objects.create(
        cycle=cycle, product_snapshot=quota.product_snapshot, granted_units=4, remaining_units=4
    )
    round_.delivery_date = today + timedelta(days=3)
    round_.save(update_fields=["delivery_date"])
    FarmProductStockBatch.objects.filter(farm_product__product=product).update(
        end_date=today + timedelta(days=3)
    )
    other = Product.objects.create(
        category=product.category,
        sku="SECOND",
        slug="second",
        status="active",
        is_published=True,
        unit_size=1,
        unit_label_vi="kg",
        unit_label_en="kg",
        retail_price_vnd=40000,
        csa_quota_group=product.csa_quota_group,
        csa_quota_cost=1,
    )
    ProductTranslation.objects.create(product=other, locale="vi", name="Second")
    offer = FarmProduct.objects.create(farm=product.farm_offers.get().farm, product=other)
    FarmProductStockBatch.objects.create(
        farm_product=offer, start_date=today, end_date=today + timedelta(days=3), quantity_units=10
    )

    original = save(context, quantity=3)
    service.process_round(round_.pk, now=round_.closes_at)
    deadline = service.delivery_start(round_) - timedelta(hours=1)
    service.reopen_selection(
        selection_id=original.pk, actor=user, deadline=deadline, now=round_.closes_at
    )

    def choose(first, second, moment):
        return service.save_selection(
            round_id=round_.pk,
            user=user,
            now=moment,
            lines=[
                {"product_id": product.pk, "quantity": first},
                {"product_id": other.pk, "quantity": second},
            ],
        )

    draft = choose(3, 2, round_.closes_at)
    assert dict(draft.quota_holds.values_list("cycle_quota_id", "units")) == {
        quota.pk: 4,
        new_quota.pk: 1,
    }
    Product.objects.filter(pk=product.pk).update(
        status="discontinued", is_active=False, is_published=False
    )
    later = now + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    updated = choose(2, 3, later)
    assert updated.stock_holds.get(product=product).quantity == 2
    assert sum(updated.quota_holds.values_list("units", flat=True)) == 5
    assert updated.quota_holds.filter(cycle_quota=quota).exists()
    updated = choose(2, 1, later)
    assert dict(updated.quota_holds.values_list("cycle_quota_id", "units")) == {quota.pk: 3}
    confirmed = service.confirm_selection(selection_id=updated.pk, user=user, now=later)
    service.confirm_selection(selection_id=updated.pk, user=user, now=later)
    quota.refresh_from_db()
    new_quota.refresh_from_db()
    assert confirmed.order.lines.count() == 2
    assert quota.remaining_units + new_quota.remaining_units == 5
    assert not confirmed.quota_holds.exists()


def test_member_round_detail_respects_history_visibility_and_returns_only_own_selection(context):
    from types import SimpleNamespace

    user, _, _, round_, now = context
    own = save(context)
    client = APIClient()
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email"))
    url = f"/api/v1/csa-rounds/{round_.pk}"
    response = client.get(url)
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    assert response.json()["data"]["id"] == str(round_.pk)
    assert response.json()["selection"]["id"] == str(own.pk)

    other = User.objects.create_user(
        email="unrelated-round-user@example.com", name="Other member", status=AccountStatus.ACTIVE
    )
    client.force_authenticate(other, token=SimpleNamespace(scope="profile email"))
    assert client.get(url).json()["selection"] is None
    round_.opens_at = now - timedelta(days=4)
    round_.closes_at = now - timedelta(days=3)
    round_.delivery_date = now.date() - timedelta(days=2)
    round_.save(update_fields=["opens_at", "closes_at", "delivery_date"])
    assert client.get(url).status_code == 404
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email"))
    assert client.get(url).json()["selection"]["id"] == str(own.pk)
    client.force_authenticate(user, token=SimpleNamespace(scope="profile"))
    assert client.get(url).status_code == 403


def test_csa_configuration_create_receipt_and_version_guard_prevent_duplicate_publish(
    context, access_token
):
    import uuid

    from memberships.models import CSARoundConfiguration

    user, _, _, _, now = context
    admin_group, _ = Group.objects.get_or_create(name="website_admin")
    user.groups.add(admin_group)
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    endpoint = "/api/v1/admin/csa-round-configurations"
    key = str(uuid.uuid4())
    payload = {
        "name": "Hardening draft",
        "opens_at": (now + timedelta(hours=1)).isoformat(),
        "closes_at": (now + timedelta(hours=2)).isoformat(),
        "delivery_date": (now.date() + timedelta(days=2)).isoformat(),
        "recurrence_mode": "draft",
        "idempotency_key": key,
    }
    created = client.post(endpoint, payload, format="json")
    assert created.status_code == 201, created.json()
    configuration = created.json()["data"]
    resource = f"{endpoint}/{configuration['id']}"
    assert configuration["version"] == 1
    replay = client.post(endpoint, payload, format="json")
    assert replay.status_code == 200
    assert replay.json() == client.get(endpoint, {"creation_key": key}).json()
    assert replay.json()["meta"]["action_receipt"] == {
        "action": "create_csa_configuration",
        "resource_id": configuration["id"],
        "idempotency_key": key,
    }
    conflict = client.post(endpoint, {**payload, "name": "Different intent"}, format="json")
    assert conflict.status_code == 409
    assert conflict.json()["errors"][0]["code"] == "idempotency_conflict"
    edited = client.patch(resource, {"version": 1, "name": "Updated"}, format="json")
    assert edited.json()["data"]["version"] == 2
    for stale in (
        client.patch(resource, {"version": 1, "name": "Stale"}, format="json"),
        client.delete(resource, {"version": 1}, format="json"),
        client.post(f"{resource}/publish", {"version": 1}, format="json"),
    ):
        assert stale.status_code == 409
        assert stale.json()["errors"][0]["code"] == "version_conflict"
    published = client.post(f"{resource}/publish", {"version": 2}, format="json")
    assert published.json()["data"]["version"] == 3
    replay = client.post(endpoint, payload, format="json")
    assert replay.status_code == 200
    assert replay.json()["data"]["id"] == configuration["id"]
    assert CSARoundConfiguration.objects.get(pk=configuration["id"]).rounds.count() == 1


def test_occurrence_edit_and_companion_settings_cannot_overwrite_a_newer_version(
    context, access_token
):
    user, _, _, round_, now = context
    user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    url = f"/api/v1/admin/csa-rounds/{round_.pk}"
    original = client.get(url).json()["data"]
    assert original.get("version") == 1
    companion = client.patch(
        f"{url}/companion-delivery",
        {
            "version": 1,
            "companion_delivery_enabled": True,
            "companion_delivery_cutoff": (now + timedelta(hours=1)).isoformat(),
        },
        format="json",
    )
    assert companion.status_code == 200, companion.json()
    assert companion.json()["data"]["version"] == 2
    for stale in (
        client.patch(url, {"version": 1, "name": "Stale edit"}, format="json"),
        client.post(f"{url}/publish", {"version": 1}, format="json"),
        client.post(f"{url}/cancel", {"version": 1, "reason": "Stale action"}, format="json"),
        client.patch(
            f"{url}/companion-delivery",
            {"version": 1, "companion_delivery_enabled": False},
            format="json",
        ),
    ):
        assert stale.status_code == 409
        assert stale.json()["errors"][0]["code"] == "version_conflict"
    updated = client.patch(url, {"version": 2, "name": "Fresh edit"}, format="json").json()["data"]
    assert (updated["version"], updated["name"]) == (3, "Fresh edit")


def test_native_csa_order_count_uses_authoritative_buyer(context, access_token):
    user, product, membership, round_, _ = context
    selected = save(context)
    service.process_round(round_.pk, now=round_.closes_at)
    selected.refresh_from_db()
    order = selected.order
    assert order.buyer_user_id == user.pk
    assert selected.state == CSASelection.State.LOCKED
    assert selected.current_usage_id is not None
    assert selected.current_usage.membership_id == membership.pk
    assert selected.current_usage.csa_selection_id == selected.pk
    assert selected.current_usage.status == "applied"
    assert sum(selected.current_usage.lines.values_list("units", flat=True)) == 2
    assert (
        sum(
            MembershipUsageAllocation.objects.filter(
                line__order=selected.current_usage
            ).values_list("units", flat=True)
        )
        == 2
    )
    quota = MembershipCycleQuota.objects.get(cycle__membership=membership)
    assert quota.remaining_units == 2
    line = order.lines.get(product=product)
    assert line.quota_quantity == 2 and line.quota_units == 2 and line.cash_quantity == 0
    assert order.shipping_fee_vnd == order.subtotal_vnd == order.total_vnd == 0
    assert order.shipping_discount_reason == "csa_round"
    assert order.payment_status == "not_required"
    assert all(getattr(order, key) == value for key, value in selected.address_snapshot.items())
    assert order.recipient_name_snapshot == user.name
    assert order.phone_e164_snapshot == user.login_phone_number

    user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    admin = APIClient()
    admin.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    other = User.objects.create_user(email="other-native-owner@example.com", name="Other owner")
    models = (
        StoreOrder,
        StoreOrderLine,
        StoreOrderAction,
        StoreStockAllocation,
        StoreStockMovement,
        StoreStockReservation,
        StoreQuotaReservation,
        Membership,
        MembershipCycle,
        MembershipCycleQuota,
        MembershipUsageOrder,
        MembershipUsageLine,
        MembershipUsageAllocation,
        MembershipUsageReversal,
        CSASelection,
        CSASelectionLine,
        CSASelectionEvent,
        CSAStockHold,
        CSAQuotaHold,
    )
    before = {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
    detail = admin.get(f"/api/v1/admin/users/{user.pk}")
    assert detail.status_code == 200 and detail.json()["data"]["store_order_count"] == 1
    listed = admin.get("/api/v1/admin/store-orders", {"user_id": str(user.pk)})
    assert listed.status_code == 200 and listed.json()["meta"]["total"] == 1
    assert [row["id"] for row in listed.json()["data"]] == [str(order.pk)]
    assert listed.json()["data"][0]["csa"]["selection"]["id"] == str(selected.pk)
    assert admin.get(f"/api/v1/admin/users/{other.pk}").json()["data"]["store_order_count"] == 0
    others = admin.get("/api/v1/admin/store-orders", {"user_id": str(other.pk)})
    assert others.json()["data"] == [] and others.json()["meta"]["total"] == 0
    after = {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
    assert after == before
