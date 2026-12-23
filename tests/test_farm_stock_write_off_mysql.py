"""Write-offs and Store approval on the same batch at real database locks."""

import uuid
from functools import partial

import pytest
from django.db import connection

from farms import write_offs
from farms.models import FarmProductStockBatch
from farms.services import FarmConflict
from farms.stock import batch_net_sold, batch_remaining_units
from tests.farm_source_helpers import grant_store_approval
from tests.test_product_lifecycle_locking import isolate_side_effects as isolate_side_effects
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_single_farm_mysql import approve, checkout
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


ORDERS = pytest.mark.parametrize(
    "write_off_first", [True, False], ids=["write-off-first", "approval-first"]
)


@ORDERS
def test_write_off_cannot_take_stock_of_an_order_being_approved(
    store_product, payment_settings, active_user, write_off_first
):
    source = store_product.farm_offers.get()
    batch = source.stock_batches.get()
    grant_store_approval(active_user)
    order = checkout(store_product, quantity=4, expected=10)
    # 10 units, 4 held for the order: writing off 7 would leave the order short.
    write_off = partial(
        write_offs.create_stock_write_off,
        farm_id=source.farm_id,
        product_id=store_product.pk,
        batch_id=batch.pk,
        actor=active_user,
        expected_version=batch.version,
        kind="damaged",
        quantity=7,
        reason="Dập",
        idempotency_key=uuid.uuid4(),
    )
    written, approval = run_in_lock_order(
        write_off, partial(approve, order, active_user, source.farm), left_first=write_off_first
    )

    assert approval.result().pk == order.pk
    with pytest.raises(FarmConflict) as exc:
        written.result()
    # First, the 4 units are still held; after approval only 6 are left.
    expected = "stock_reserved" if write_off_first else "write_off_exceeds_remaining"
    assert exc.value.code == expected
    remaining = (
        FarmProductStockBatch.objects.filter(pk=batch.pk)
        .annotate(remaining=batch_remaining_units(batch_net_sold()))
        .values_list("remaining", flat=True)
        .get()
    )
    assert remaining == 6
    assert not batch.write_offs.exists()


@ORDERS
def test_write_off_and_approval_of_what_is_left_both_succeed(
    store_product, payment_settings, active_user, write_off_first
):
    source = store_product.farm_offers.get()
    batch = source.stock_batches.get()
    grant_store_approval(active_user)
    order = checkout(store_product, quantity=4, expected=10)
    write_off = partial(
        write_offs.create_stock_write_off,
        farm_id=source.farm_id,
        product_id=store_product.pk,
        batch_id=batch.pk,
        actor=active_user,
        expected_version=batch.version,
        kind="lost",
        quantity=6,
        reason="Mất",
        idempotency_key=uuid.uuid4(),
    )
    written, approval = run_in_lock_order(
        write_off, partial(approve, order, active_user, source.farm), left_first=write_off_first
    )

    assert approval.result().pk == order.pk
    assert written.result().quantity == 6
    remaining = (
        FarmProductStockBatch.objects.filter(pk=batch.pk)
        .annotate(remaining=batch_remaining_units(batch_net_sold()))
        .values_list("remaining", flat=True)
        .get()
    )
    assert remaining == 0
