import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import (
    Product,
    StoreOrder,
    StoreOrderStatus,
    StoreStockAllocation,
    StoreStockMovement,
)
from commerce.store_orders import (
    _restore_committed_stock,
    active_product_stock_totals,
)
from content.models import AdminCreationReceipt, ContentAuditLog
from farms import services
from farms.models import Farm, FarmProduct
from memberships.csa_rounds import effective_stock_hold_rows
from memberships.models import CSAStockHold
from tests.farm_source_helpers import readd_source, remove_source
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save
from tests.test_farms_api import farm_payload
from tests.test_store_orders import confirm_and_prepare, guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = pytest.mark.django_db


def intent(link, actor):
    return {
        "farm_id": link.farm_id,
        "product_id": link.product_id,
        "expected_link_id": link.pk,
        "expected_version": link.version,
        "actor": actor,
    }


def values(quantity, *, days=0):
    today = timezone.localdate()
    return {
        "start_date": today + timedelta(days=days),
        "end_date": today + timedelta(days=days + 5),
        "quantity_units": quantity,
    }


def restore(removed, actor):
    _receipt, created = readd_source(**intent(removed, actor), idempotency_key=uuid.uuid4())
    assert created is True
    return FarmProduct.objects.get(pk=removed.pk)


@pytest.mark.parametrize("status", ["draft", "active", "discontinued"])
def test_remove_preserves_link_and_batches_for_every_product_status(
    store_product, active_user, status
):
    source = store_product.farm_offers.get()
    old_batch = source.stock_batches.get()
    Product.objects.filter(pk=store_product.pk).update(
        status=status, is_active=status != "discontinued", is_published=status == "active"
    )

    removed = remove_source(**intent(source, active_user))

    assert removed.pk == source.pk
    assert removed.removed_by_id == active_user.pk
    assert removed.removed_at is not None
    assert (removed.is_active, removed.version, removed.supply_generation) == (False, 2, 1)
    old_batch.refresh_from_db()
    assert (old_batch.supply_generation, old_batch.quantity_units, old_batch.cancelled_at) == (
        1,
        10,
        None,
    )
    assert active_product_stock_totals([store_product.pk]).get(store_product.pk, 0) == 0
    store_product.refresh_from_db()
    assert store_product.status == status
    assert (
        ContentAuditLog.objects.filter(action="farm.product.remove", entity_id=source.pk).count()
        == 1
    )


def test_readd_preserves_id_and_excludes_all_past_generations(store_product, active_user):
    source = store_product.farm_offers.get()
    old = source.stock_batches.get()
    source.stock_batches.create(**values(50, days=1))
    removed = remove_source(**intent(source, active_user))
    with pytest.raises(services.FarmConflict, match="^farm_product_removed$"):
        services.link_farm_products(
            farm_id=source.farm_id,
            product_ids=[source.product_id],
            actor=active_user,
            idempotency_key=uuid.uuid4(),
        )
    restored = restore(removed, active_user)
    assert restored.pk == source.pk
    assert restored.removed_at is None and restored.removed_by is None
    assert (restored.version, restored.supply_generation) == (3, 2)
    assert restored.stock_batches.count() == 2
    assert active_product_stock_totals([store_product.pk]).get(store_product.pk, 0) == 0
    first = services.create_stock_batch(**intent(restored, active_user), data=values(4))
    assert first.supply_generation == 2
    assert active_product_stock_totals([store_product.pk]) == {store_product.pk: 4}

    restored.refresh_from_db()
    batch = services.create_stock_batch(**intent(restored, active_user), data=values(3))
    assert batch.supply_generation == 2
    with pytest.raises(services.FarmConflict, match="farm_product_version_conflict"):
        services.create_stock_batch(**intent(restored, active_user), data=values(3))
    kwargs = {
        "farm_id": source.farm_id,
        "product_id": source.product_id,
        "batch_id": old.pk,
        "expected_version": old.version,
        "actor": active_user,
    }
    with pytest.raises(services.FarmConflict, match="farm_product_generation_changed"):
        services.update_stock_batch(**kwargs, data={"quantity_units": 1})
    with pytest.raises(services.FarmConflict, match="farm_product_generation_changed"):
        services.cancel_stock_batch(**kwargs)

    restored.refresh_from_db()
    removed_again = remove_source(**intent(restored, active_user))
    current = restore(removed_again, active_user)
    assert current.pk == source.pk
    assert current.supply_generation == 3
    assert source.stock_batches.count() == 4
    assert active_product_stock_totals([store_product.pk]).get(store_product.pk, 0) == 0
    latest = services.create_stock_batch(**intent(current, active_user), data=values(2))
    assert latest.supply_generation == 3
    assert source.stock_batches.count() == 5
    assert active_product_stock_totals([store_product.pk]) == {store_product.pk: 2}


def test_stale_or_wrong_link_intent_and_non_selling_readd_are_rejected(store_product, active_user):
    source = store_product.farm_offers.get()
    with pytest.raises(services.FarmConflict, match="farm_product_identity_changed"):
        remove_source(**(intent(source, active_user) | {"expected_link_id": uuid.uuid4()}))
    removed = remove_source(**intent(source, active_user))
    with pytest.raises(services.FarmConflict, match="farm_product_version_conflict"):
        readd_source(**intent(source, active_user), idempotency_key=uuid.uuid4())
    Product.objects.filter(pk=store_product.pk).update(
        status="discontinued", is_active=False, is_published=False
    )
    with pytest.raises(services.FarmConflict, match="product_inactive"):
        readd_source(**intent(removed, active_user), idempotency_key=uuid.uuid4())
    assert source.stock_batches.count() == 1


def test_source_transition_rolls_back_if_audit_cannot_be_saved(
    store_product, active_user, monkeypatch
):
    source = store_product.farm_offers.get()
    removed = remove_source(**intent(source, active_user))

    def fail(*args, **kwargs):
        raise RuntimeError("audit write failed")

    key = uuid.uuid4()
    monkeypatch.setattr(ContentAuditLog.objects, "bulk_create", fail)
    with pytest.raises(RuntimeError, match="audit write failed"):
        readd_source(**intent(removed, active_user), idempotency_key=key)
    removed.refresh_from_db()
    assert (removed.is_active, removed.version, removed.supply_generation) == (False, 2, 1)
    assert removed.removed_by_id == active_user.pk
    assert source.stock_batches.count() == 1
    assert not AdminCreationReceipt.objects.filter(key=key).exists()
    assert not ContentAuditLog.objects.filter(
        action="farm.product.readd", entity_id=source.pk
    ).exists()


def order_for(product, *, expected_available=10, quantity=2):
    checkout = APIClient().post(
        "/api/v1/public/store-checkouts",
        guest_payload(product, expected_available=expected_available, quantity=quantity),
        format="json",
    )
    assert checkout.status_code == 201, checkout.json()
    return StoreOrder.objects.get(pk=checkout.json()["data"]["id"])


@pytest.mark.parametrize("remaining", [5, 3])
def test_remove_covers_legacy_store_and_csa_demand_without_assigning_holds(
    context, payment_settings, remaining
):
    actor, product, _, _, _ = context
    source = product.farm_offers.get()
    selection = save(context)
    order = order_for(product, expected_available=8)
    selection.stock_holds.update(farm=None)
    order.lines.get().stock_reservations.update(farm=None)
    other = FarmProduct.objects.create(
        farm=Farm.objects.create(**farm_payload(name_en="Other farm")), product=product
    )
    other.stock_batches.create(**values(remaining))
    if remaining == 3:
        with pytest.raises(services.FarmConflict, match="farm_product_supply_shortfall") as error:
            remove_source(**intent(source, actor))
        assert error.value.context == {
            "required_units": 2,
            "remaining_units": 1,
            "shortfall_units": 1,
        }
        assert not ContentAuditLog.objects.filter(action="farm.product.remove").exists()
    else:
        remove_source(**intent(source, actor))
    source.refresh_from_db()
    assert (source.removed_at is not None) == (remaining == 5)
    reservation = order.lines.get().stock_reservations.get()
    assert (reservation.farm_id, reservation.released_at) == (None, None)
    hold = CSAStockHold.objects.get(selection=selection)
    assert (hold.farm_id, hold.quantity) == (None, 2)


@pytest.mark.parametrize(
    "removal_context_at",
    [pytest.param(datetime(2026, 11, 27, 17, 1, tzinfo=UTC), id="after-vietnam-midnight")],
    indirect=True,
)
def test_source_without_stock_is_not_blocked_by_a_shortfall_it_does_not_change(
    removal_context_at, payment_settings
):
    actor, product, _, _, decision_at = removal_context_at
    source = product.farm_offers.get()
    selection = save(removal_context_at)
    order = order_for(product, expected_available=8)
    selection.stock_holds.update(farm=None)
    order.lines.get().stock_reservations.update(farm=None)
    # The only stock ended yesterday, so the 4 unplaced units are already short.
    expired_on = timezone.localdate(decision_at) - timedelta(days=1)
    source.stock_batches.update(start_date=expired_on, end_date=expired_on)
    empty = FarmProduct.objects.create(
        farm=Farm.objects.create(**farm_payload(name_en="Empty farm")), product=product
    )

    assert services.farm_product_deletion_blocker(empty) is None
    remove_source(**intent(empty, actor))
    empty.refresh_from_db()
    assert empty.removed_at is not None


@pytest.mark.parametrize("terminal", [StoreOrderStatus.COMPLETED, StoreOrderStatus.CANCELLED])
def test_open_allocation_blocks_even_with_other_farm_and_terminal_keeps_history(
    store_product, active_user, payment_settings, terminal
):
    source = store_product.farm_offers.get()
    batch = source.stock_batches.get()
    order = order_for(store_product)
    line = order.lines.get()
    confirm_and_prepare(
        order_id=order.pk,
        actor=active_user,
        idempotency_key=uuid.uuid4(),
        allocations=[{"line_id": line.pk, "batch_id": batch.pk, "quantity": line.quantity}],
    )
    other = FarmProduct.objects.create(
        farm=Farm.objects.create(**farm_payload(name_en="Other")), product=store_product
    )
    other.stock_batches.create(**values(50))
    with pytest.raises(services.FarmConflict, match="farm_product_has_open_allocations") as error:
        remove_source(**intent(source, active_user))
    assert error.value.context["orders"] == [
        {"id": str(order.pk), "reference_code": order.reference_code}
    ]

    # Delivered but unpaid: the order is not finished, so the source stays.
    StoreOrder.objects.filter(pk=order.pk).update(status=StoreOrderStatus.DELIVERED)
    with pytest.raises(services.FarmConflict, match="farm_product_has_open_allocations"):
        remove_source(**intent(source, active_user))

    settled = (
        {
            "payment_status": "received",
            "payment_method": "cash",
            "payment_received_at": timezone.now(),
        }
        if terminal == StoreOrderStatus.COMPLETED
        else {}
    )
    StoreOrder.objects.filter(pk=order.pk).update(status=terminal, **settled)
    removed = remove_source(**intent(source, active_user))
    assert removed.removed_at is not None
    allocation = StoreStockAllocation.objects.get(line=line, batch=batch)
    assert StoreStockMovement.objects.get(allocation=allocation, kind="sale").quantity == 2
    assert order.lines.get().sku_snapshot == store_product.sku

    if terminal == StoreOrderStatus.CANCELLED:
        restored = restore(removed, active_user)
        services.create_stock_batch(**intent(restored, active_user), data=values(4))
        _restore_committed_stock(order, active_user)
        assert (
            StoreStockMovement.objects.get(allocation=allocation, kind="restock").batch_id
            == batch.pk
        )
        assert active_product_stock_totals([store_product.pk]) == {store_product.pk: 54}
        assert restored.supply_generation == 2


def test_only_current_generation_enters_public_farm_store_and_csa_totals(context):
    from commerce.public_catalog import public_product_queryset, with_public_product_capacity
    from commerce.store_orders import active_product_stock_totals
    from memberships.csa_rounds import selection_stock_capacity

    actor, product, _, _, _ = context
    source = product.farm_offers.get()
    removed = remove_source(**intent(source, actor))
    alternate = FarmProduct.objects.create(
        farm=Farm.objects.create(**farm_payload(name_en="Alternate stock")), product=product
    )
    alternate.stock_batches.create(**values(5))
    selection = save(context)

    current = restore(removed, actor)
    assert active_product_stock_totals([product.pk]) == {product.pk: 5}
    first = services.create_stock_batch(**intent(current, actor), data=values(4))
    assert first.supply_generation == 2
    assert active_product_stock_totals([product.pk])[product.pk] == 9
    assert active_product_stock_totals([product.pk]) == {product.pk: 9}
    assert services.farm_product_queryset().get(pk=current.pk).available_quantity == 4
    assert services.farm_queryset().get(pk=source.farm_id).in_stock_product_count == 1
    [public_product] = with_public_product_capacity(public_product_queryset().filter(pk=product.pk))
    assert public_product.available_quantity == 4
    assert selection_stock_capacity([product.pk], selection) == {product.pk: 5}
    assert selection_stock_capacity([product.pk], None) == {product.pk: 4}


@pytest.fixture
def removal_context_at(request, monkeypatch):
    monkeypatch.setattr(timezone, "now", lambda: request.param)
    return request.getfixturevalue("context")


@pytest.mark.parametrize(
    "removal_context_at",
    [
        pytest.param(datetime(2026, 11, 27, 17, 1, tzinfo=UTC), id="after-vietnam-midnight"),
        pytest.param(datetime(2026, 11, 27, 23, 59, tzinfo=UTC), id="before-utc-midnight"),
        pytest.param(datetime(2026, 11, 28, 0, 1, tzinfo=UTC), id="after-utc-midnight"),
        pytest.param(datetime(2026, 11, 28, 5, 0, tzinfo=UTC), id="vietnam-daytime"),
    ],
    indirect=True,
)
def test_remove_checks_shortfall_even_if_target_already_contributes_zero(removal_context_at):
    actor, product, _, _, decision_at = removal_context_at
    decision_date = timezone.localdate(decision_at)
    expired_on = decision_date - timedelta(days=1)
    source = product.farm_offers.get()
    batch = source.stock_batches.get()
    # Use the CSA clock for both a sellable batch at selection and a valid expired range.
    batch.start_date = expired_on
    batch.end_date = decision_date
    batch.save(update_fields=["start_date", "end_date"])
    other = FarmProduct.objects.create(
        farm=Farm.objects.create(**farm_payload(name_en="Other farm")), product=product
    )
    other.stock_batches.create(**values(1))
    selection = save(removal_context_at)
    batch.end_date = expired_on
    batch.save(update_fields=["end_date"])
    assert batch.start_date <= batch.end_date < decision_date
    assert (
        effective_stock_hold_rows(now=decision_at)
        .filter(selection=selection, farm_id=source.farm_id, quantity=2)
        .exists()
    )

    with pytest.raises(services.FarmConflict, match="farm_product_supply_shortfall") as error:
        remove_source(**intent(source, actor))

    assert error.value.context == {"required_units": 2, "remaining_units": 0, "shortfall_units": 2}
    assert services.farm_product_queryset().get(pk=source.pk).available_quantity == 0
    assert CSAStockHold.objects.get(selection=selection).quantity == 2
    source.refresh_from_db()
    assert source.removed_at is None


def test_source_inventory_suggestion_preserves_effective_other_demand(
    store_product, payment_settings, active_user
):
    from commerce.store_orders import cancel_store_order, confirm_store_order, source_inventory

    first = order_for(store_product, quantity=5)
    other = order_for(store_product, quantity=5, expected_available=5)
    store_product.farm_offers.get().stock_batches.update(quantity_units=7)
    confirm_store_order(order_id=first.pk, actor=active_user, idempotency_key=uuid.uuid4())
    first.refresh_from_db()

    inventory = source_inventory(first)
    assert inventory["suggestion"] == []
    assert inventory["lines"][0]["suggested_farm_id"] is None
    assert inventory["lines"][0]["farms"][0]["available_quantity"] == 2
    assert inventory["lines"][0]["farms"][0]["eligible"] is False
    assert inventory["candidates"][0]["available_quantity"] == 0
    assert inventory["product_reservations"] == [
        {
            "product_id": str(store_product.pk),
            "reserved_quantity": 10,
            "this_order_quantity": 5,
            "other_orders_quantity": 5,
        }
    ]
    cancel_store_order(
        order_id=other.pk, actor=active_user, idempotency_key=uuid.uuid4(), reason="Hủy"
    )
    inventory = source_inventory(first)
    assert inventory["suggestion"][0]["quantity"] == 5
    assert inventory["product_reservations"][0]["other_orders_quantity"] == 0


def test_removing_last_source_preserves_public_product_and_activation_does_not_readd(
    store_product, active_user
):
    from commerce.services import transition_product

    source = store_product.farm_offers.get()
    farm = source.farm
    client = APIClient()
    public = f"/api/v1/public/store-products/{store_product.slug}?locale=vi"
    assert client.get(public).json()["data"]["available_quantity"] == 10

    remove_source(**intent(source, active_user))
    still_listed = client.get(public)
    assert still_listed.status_code == 200
    assert still_listed.json()["data"]["id"] == str(store_product.pk)
    assert still_listed.json()["data"]["available_quantity"] == 0
    assert still_listed.json()["data"]["suppliers"] == []
    result = client.get("/api/v1/public/store-products", {"locale": "vi", "search": farm.name_vi})
    assert result.json()["data"] == []

    transition_product(
        actor=active_user,
        product_id=store_product.pk,
        expected_status="active",
        target_status="discontinued",
    )
    transition_product(
        actor=active_user,
        product_id=store_product.pk,
        expected_status="discontinued",
        target_status="active",
    )
    changed = services.update_farm(
        farm_id=farm.pk, expected_version=farm.version, actor=active_user, data={"is_active": False}
    )
    services.update_farm(
        farm_id=farm.pk,
        expected_version=changed.version,
        actor=active_user,
        data={"is_active": True},
    )
    source.refresh_from_db()
    assert source.supply_generation == 1
    assert source.removed_at is not None
    assert client.get(public).json()["data"]["available_quantity"] == 0
