import uuid
from datetime import datetime, time, timedelta
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.inventory import inventory_capacity
from commerce.models import StoreOrder, StoreStockMovement
from content.models import ContentAuditLog
from farms.models import FarmProduct, FarmProductStockBatch, FarmStockWriteOff
from farms.write_offs import close_stock_batches
from tests.db_assertions import rejected_by_check
from tests.test_store_orders import guest_payload
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_weight_farms import weight_source as weight_source

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin(active_user, access_token):
    active_user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    access_token.scope = "profile email content:manage"
    access_token.save(update_fields=["scope"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


@pytest.fixture
def batch(store_product):
    return FarmProductStockBatch.objects.get(farm_product__product=store_product)


def _url(batch):
    source = batch.farm_product
    return (
        f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}"
        f"/batches/{batch.pk}/write-offs"
    )


def _write_off(admin, batch, *, quantity=2, kind="damaged", reason="Dập", key=None):
    batch.refresh_from_db()
    payload = {
        "version": batch.version,
        "kind": kind,
        "quantity": quantity,
        "reason": reason,
        "idempotency_key": str(key or uuid.uuid4()),
    }
    return admin.post(_url(batch), payload, format="json"), payload


def _checkout(product, *, quantity, expected_available=10):
    response = APIClient().post(
        "/api/v1/public/store-checkouts",
        guest_payload(product, quantity=quantity, expected_available=expected_available),
        format="json",
    )
    assert response.status_code == 201, response.json()
    return StoreOrder.objects.get(pk=response.json()["data"]["id"])


def _approve(admin, order, batch):
    url = f"/api/v1/admin/store-orders/{order.pk}"
    confirmed = admin.post(f"{url}/confirm", {"idempotency_key": str(uuid.uuid4())}, format="json")
    assert confirmed.status_code == 200, confirmed.json()
    line = order.lines.get()
    lines = [
        {
            "line_id": str(line.pk),
            "quantity": line.ordered_quantity,
            "farm_id": str(batch.farm_product.farm_id),
        }
    ]
    body = {"idempotency_key": str(uuid.uuid4()), "lines": lines}
    response = admin.post(f"{url}/prepare", body, format="json")
    assert response.status_code == 200, response.json()


def _expire(batch, *, days_ago=1):
    end = timezone.localdate() - timedelta(days=days_ago)
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(
        start_date=min(batch.start_date, end), end_date=end
    )
    batch.refresh_from_db()
    return end


def test_write_off_rows_enforce_positive_quantity_reason_and_idempotency(batch):
    key = uuid.uuid4()
    today = timezone.localdate()
    with rejected_by_check(
        FarmStockWriteOff.objects.filter(batch=batch), "farms_writeoff_quantity_positive"
    ):
        FarmStockWriteOff.objects.create(
            batch=batch, kind="expired", quantity=0, effective_date=today, idempotency_key=key
        )
    with rejected_by_check(
        FarmStockWriteOff.objects.filter(batch=batch), "farms_writeoff_kind_reason"
    ):
        FarmStockWriteOff.objects.create(
            batch=batch, kind="damaged", quantity=1, effective_date=today, idempotency_key=key
        )
    FarmStockWriteOff.objects.create(
        batch=batch, kind="expired", quantity=1, effective_date=today, idempotency_key=key
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        FarmStockWriteOff.objects.create(
            batch=batch, kind="expired", quantity=1, effective_date=today, idempotency_key=key
        )


def test_damage_write_off_reduces_sellable_stock_and_is_replay_safe(admin, store_product, batch):
    source = batch.farm_product
    key = uuid.uuid4()
    response, payload = _write_off(admin, batch, quantity=3, key=key)
    assert response.status_code == 201, response.json()
    data = response.json()["data"]
    assert data["write_off"]["kind"] == "damaged"
    assert data["write_off"]["quantity"] == 3
    assert data["write_off"]["reason"] == "Dập"
    assert data["write_off"]["effective_date"] == timezone.localdate().isoformat()
    assert data["batch"]["written_off_quantity"] == 3
    assert data["batch"]["remaining_quantity"] == 7
    assert data["batch"]["version"] == batch.version + 1

    capacity = inventory_capacity([store_product.pk], now=timezone.now())
    assert capacity.physical[store_product.pk, source.farm_id] == 7
    assert ContentAuditLog.objects.filter(
        action="farm.stock_batch.write_off", entity_id=str(batch.pk)
    ).exists()

    # A lost response replays the same intent even though the batch version moved on.
    replay = admin.post(_url(batch), payload, format="json")
    assert replay.status_code == 201
    assert replay.json()["data"]["write_off"]["id"] == data["write_off"]["id"]
    assert FarmStockWriteOff.objects.count() == 1

    changed = admin.post(_url(batch), {**payload, "quantity": 4}, format="json")
    assert changed.status_code == 409
    assert changed.json()["errors"] == [{"code": "idempotency_conflict"}]


def test_write_off_cannot_exceed_remaining_or_take_reserved_stock(
    admin, store_product, payment_settings, batch
):
    _checkout(store_product, quantity=4)

    response, _ = _write_off(admin, batch, quantity=11)
    assert response.status_code == 409
    assert response.json()["errors"] == [
        {"code": "write_off_exceeds_remaining", "context": {"remaining_quantity": 10}}
    ]

    # Four units are held for the waiting order.
    response, _ = _write_off(admin, batch, quantity=7)
    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "stock_reserved"}]

    response, _ = _write_off(admin, batch, quantity=6, kind="lost", reason="Thiếu khi kiểm")
    assert response.status_code == 201, response.json()
    assert FarmStockWriteOff.objects.get().kind == "lost"


def test_write_off_validates_request_and_batch_state(admin, batch):
    response, payload = _write_off(admin, batch, reason="   ")
    assert response.status_code == 400
    response, _ = _write_off(admin, batch, kind="expired")
    assert response.status_code == 400
    stale = admin.post(_url(batch), {**payload, "reason": "Dập", "version": 99}, format="json")
    assert stale.status_code == 409
    assert stale.json()["errors"] == [{"code": "version_conflict"}]

    _expire(batch)
    response, _ = _write_off(admin, batch)
    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "stock_batch_expired"}]
    assert not FarmStockWriteOff.objects.exists()


def test_batch_quantity_cannot_drop_below_sold_plus_written_off(admin, batch):
    response, _ = _write_off(admin, batch, quantity=6)
    assert response.status_code == 201
    batch.refresh_from_db()
    source = batch.farm_product
    response = admin.patch(
        f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches/{batch.pk}",
        {"version": batch.version, "quantity_units": 5},
        format="json",
    )
    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "stock_sold"}]


def test_close_writes_off_expired_remainder_once_and_catches_late_restock(
    admin, store_product, payment_settings, batch
):
    order = _checkout(store_product, quantity=4)
    _approve(admin, order, batch)
    # Sold while the batch was still selling, before its last day.
    _sold_days_ago(3)
    end = _expire(batch)

    assert close_stock_batches() == 1
    expired = FarmStockWriteOff.objects.get()
    assert (expired.kind, expired.quantity, expired.effective_date) == (
        "expired",
        6,
        end,
    )
    assert expired.actor is None
    assert close_stock_batches() == 0

    # Cancelling the approved order returns its 4 units to the closed batch.
    response = admin.post(
        f"/api/v1/admin/store-orders/{order.pk}/cancel",
        {"idempotency_key": str(uuid.uuid4()), "reason": "Khách hủy"},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert StoreStockMovement.objects.filter(batch=batch, kind="restock").exists()

    assert close_stock_batches() == 1
    late = FarmStockWriteOff.objects.exclude(pk=expired.pk).get()
    assert (late.kind, late.quantity, late.effective_date) == ("expired", 4, timezone.localdate())
    assert close_stock_batches() == 0


def test_close_books_cancelled_and_retired_batches_but_not_inactive_farms(store_product, batch):
    source = batch.farm_product
    today = timezone.localdate()
    cancelled = source.stock_batches.create(
        start_date=today - timedelta(days=5), end_date=today + timedelta(days=3), quantity_units=5
    )
    # Cancelled before it started: booked on its start date, never before the receipt.
    upcoming = source.stock_batches.create(
        start_date=today + timedelta(days=2), end_date=today + timedelta(days=4), quantity_units=3
    )
    FarmProductStockBatch.objects.filter(pk=upcoming.pk).update(cancelled_at=timezone.now())
    FarmProductStockBatch.objects.filter(pk=cancelled.pk).update(
        cancelled_at=timezone.now() - timedelta(days=2)
    )
    retired = source.stock_batches.create(
        start_date=today, end_date=today + timedelta(days=3), quantity_units=7
    )
    FarmProductStockBatch.objects.filter(pk=retired.pk).update(supply_generation=0 + 1)
    FarmProduct.objects.filter(pk=source.pk).update(supply_generation=2)
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(supply_generation=2)
    source.farm.is_active = False
    source.farm.save(update_fields=["is_active"])

    assert close_stock_batches() == 3
    rows = {row.batch_id: row for row in FarmStockWriteOff.objects.all()}
    assert rows[upcoming.pk].effective_date == upcoming.start_date
    assert (rows[cancelled.pk].kind, rows[cancelled.pk].quantity) == ("cancelled", 5)
    assert rows[cancelled.pk].effective_date == today - timedelta(days=2)
    assert (rows[retired.pk].kind, rows[retired.pk].quantity) == ("cancelled", 7)
    assert rows[retired.pk].effective_date == today
    # The inactive Farm can be reactivated, so its current batch keeps its stock.
    assert batch.pk not in rows


def test_close_command_processes_every_round(store_product, batch):
    source = batch.farm_product
    for _ in range(3):
        extra = source.stock_batches.create(
            start_date=timezone.localdate(), end_date=timezone.localdate(), quantity_units=2
        )
        _expire(extra)
    _expire(batch)
    out = StringIO()
    call_command("close_stock_batches", "--batch-size", "2", stdout=out)
    assert out.getvalue().strip() == "Wrote off 4 stock batch remainder(s)."
    assert FarmStockWriteOff.objects.filter(kind="expired").count() == 4


def test_source_summary_reports_written_off_stock(admin, batch):
    response, _ = _write_off(admin, batch, quantity=3)
    assert response.status_code == 201
    source = batch.farm_product
    detail = admin.get(f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}")
    assert detail.status_code == 200, detail.json()
    data = detail.json()["data"]
    assert (data["initial_quantity"], data["written_off_quantity"]) == (10, 3)
    assert data["available_quantity"] == 7


def test_weight_write_off_requires_the_weight_contract(admin, weight_source):
    today = timezone.localdate()
    batch = weight_source.stock_batches.create(
        start_date=today, end_date=today + timedelta(days=1), quantity_units=5_000
    )
    response, payload = _write_off(admin, batch, quantity=1_500)
    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "commerce_contract_upgrade_required"

    v2 = {"HTTP_X_NFV_COMMERCE_CONTRACT": "2"}
    missing = admin.post(_url(batch), payload, format="json", **v2)
    assert missing.status_code == 400
    response = admin.post(_url(batch), {**payload, "sale_mode": "weight"}, format="json", **v2)
    assert response.status_code == 201, response.json()
    assert response.json()["data"]["batch"]["remaining_quantity"] == 3_500


def test_written_off_upcoming_batch_keeps_its_selling_start(admin, batch):
    today = timezone.localdate()
    source = batch.farm_product
    upcoming = source.stock_batches.create(
        start_date=today + timedelta(days=2), end_date=today + timedelta(days=9), quantity_units=5
    )
    response, _ = _write_off(admin, upcoming, quantity=2)
    assert response.status_code == 201, response.json()
    upcoming.refresh_from_db()
    detail = (
        f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches/{upcoming.pk}"
    )
    moved = admin.patch(
        detail,
        {"version": upcoming.version, "start_date": (today + timedelta(days=5)).isoformat()},
        format="json",
    )
    # The damage is dated on the selling start; moving it would book loss before receipt.
    assert moved.status_code == 409
    assert moved.json()["errors"][0]["code"] == "stock_batch_start_locked"
    longer = admin.patch(
        detail,
        {"version": upcoming.version, "end_date": (today + timedelta(days=12)).isoformat()},
        format="json",
    )
    assert longer.status_code == 200, longer.json()


def _cancel_order(admin, order):
    response = admin.post(
        f"/api/v1/admin/store-orders/{order.pk}/cancel",
        {"idempotency_key": str(uuid.uuid4()), "reason": "Khách hủy"},
        format="json",
    )
    assert response.status_code == 200, response.json()


def _sold_days_ago(days):
    day = timezone.localdate() - timedelta(days=days)
    StoreStockMovement.objects.filter(kind="sale").update(
        created_at=timezone.make_aware(datetime.combine(day, time(10)))
    )


@pytest.mark.parametrize("closed_by", ["expiry", "cancellation"])
def test_stock_returned_to_a_sold_out_closed_batch_is_written_off_on_the_return_day(
    admin, store_product, payment_settings, batch, closed_by
):
    # 10 received and sold, the batch closed with nothing left, then the order is cancelled.
    today = timezone.localdate()
    order = _checkout(store_product, quantity=10)
    _approve(admin, order, batch)
    _sold_days_ago(25)
    end = _expire(batch, days_ago=20)
    if closed_by == "cancellation":
        FarmProductStockBatch.objects.filter(pk=batch.pk).update(
            end_date=today + timedelta(days=5),
            cancelled_at=timezone.make_aware(datetime.combine(end, time(9))),
        )
    assert close_stock_batches() == 0

    _cancel_order(admin, order)
    assert close_stock_batches() == 1
    kind = "expired" if closed_by == "expiry" else "cancelled"
    # Booked with the return, so the period of the close still ends at 0.
    assert list(FarmStockWriteOff.objects.values_list("kind", "quantity", "effective_date")) == [
        (kind, 10, today)
    ]
    assert close_stock_batches() == 0


def test_close_run_after_a_late_return_dates_each_part_by_when_it_left(
    admin, store_product, payment_settings, batch
):
    # 6 were left when the batch expired; 4 more came back after it, before the worker ran.
    today = timezone.localdate()
    order = _checkout(store_product, quantity=4)
    _approve(admin, order, batch)
    _sold_days_ago(10)
    end = _expire(batch, days_ago=5)
    _cancel_order(admin, order)

    assert close_stock_batches() == 2
    assert sorted(FarmStockWriteOff.objects.values_list("kind", "quantity", "effective_date")) == [
        ("expired", 4, today),
        ("expired", 6, end),
    ]
    assert close_stock_batches() == 0


@pytest.mark.parametrize("retired_by", ["removal", "earlier_generation"])
@pytest.mark.parametrize("expired_first", [True, False], ids=["expired-first", "still-selling"])
def test_closing_a_retired_batch_books_the_reason_its_status_shows(
    admin, store_product, batch, retired_by, expired_first
):
    # 10 received; the product is retired from the Farm today, after or before the batch ended.
    today = timezone.localdate()
    if expired_first:
        end = _expire(batch, days_ago=2)
    if retired_by == "removal":
        FarmProduct.objects.filter(pk=batch.farm_product_id).update(
            removed_at=timezone.now(), is_active=False
        )
    else:
        FarmProduct.objects.filter(pk=batch.farm_product_id).update(supply_generation=2)

    assert close_stock_batches() == 1
    expected = ("expired", 10, end) if expired_first else ("cancelled", 10, today)
    assert list(FarmStockWriteOff.objects.values_list("kind", "quantity", "effective_date")) == [
        expected
    ]
    source = batch.farm_product
    rows = admin.get(
        f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches?scope=all"
    ).json()["data"]
    # The ledger reason and the batch status agree.
    assert [row["status"] for row in rows] == [expected[0]]


def test_a_replayed_write_off_must_name_the_unit_it_was_recorded_in(admin, batch):
    from tests.test_weight_farms import V2

    response, payload = _write_off(admin, batch, quantity=2)
    assert response.status_code == 201, response.json()
    first = response.json()["data"]["write_off"]["id"]

    replayed = admin.post(_url(batch), {**payload, "sale_mode": "unit"}, format="json", **V2)
    assert replayed.status_code == 201, replayed.json()
    assert replayed.json()["data"]["write_off"]["id"] == first
    # The same key with another unit is another request, not a replay.
    other = admin.post(_url(batch), {**payload, "sale_mode": "weight"}, format="json", **V2)
    assert other.status_code == 409
    assert other.json()["errors"][0]["code"] == "idempotency_conflict"
    assert FarmStockWriteOff.objects.count() == 1


def test_write_off_rechecks_the_admin_after_waiting_for_locks(
    admin, batch, active_user, monkeypatch
):
    from farms import services

    lock = services._locked_supply

    def revoke(*args, **kwargs):
        locked = lock(*args, **kwargs)
        active_user.groups.clear()
        return locked

    monkeypatch.setattr(services, "_locked_supply", revoke)
    response, _ = _write_off(admin, batch, quantity=2)
    assert response.status_code == 403
    assert not FarmStockWriteOff.objects.exists()


def test_close_dates_late_returns_by_the_day_it_got_the_locks(
    admin, store_product, payment_settings, batch, monkeypatch
):
    from farms import write_offs

    order = _checkout(store_product, quantity=4)
    _approve(admin, order, batch)
    end = _expire(batch, days_ago=2)
    # Sold while the batch was on sale.
    StoreStockMovement.objects.filter(batch=batch, kind="sale").update(
        created_at=timezone.make_aware(datetime.combine(end, time(12)))
    )
    assert close_stock_batches() == 1
    response = admin.post(
        f"/api/v1/admin/store-orders/{order.pk}/cancel",
        {"idempotency_key": str(uuid.uuid4()), "reason": "Khách hủy"},
        format="json",
    )
    assert response.status_code == 200, response.json()

    # The run picked the batch just before midnight and got its locks after the return.
    real_now = timezone.now()
    yesterday = timezone.localdate(real_now) - timedelta(days=1)
    clock = iter([timezone.make_aware(datetime.combine(yesterday, time(23, 59)))])
    monkeypatch.setattr(write_offs.timezone, "now", lambda: next(clock, real_now))
    assert close_stock_batches() == 1
    late = FarmStockWriteOff.objects.order_by("created_at").last()
    assert (late.quantity, late.effective_date) == (4, timezone.localdate(real_now))


def test_close_reads_net_sold_of_every_batch_in_one_statement(store_product, batch):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from farms.write_offs import net_sold_through

    source = batch.farm_product
    today = timezone.localdate()
    days = {
        source.stock_batches.create(start_date=today, end_date=today, quantity_units=1).pk: today
        - timedelta(days=offset)
        for offset in range(3)
    }
    with CaptureQueriesContext(connection) as queries:
        assert net_sold_through(days) == dict.fromkeys(days, 0)
    assert len(queries) == 1


def test_net_sold_reads_many_batches_in_bounded_statements():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from farms.write_offs import NET_SOLD_CHUNK, net_sold_through

    # 1,000+ batches waiting to close: one OR term each overflowed SQLite's expression depth.
    days = {uuid.uuid4(): timezone.localdate() for _ in range(1100)}
    with CaptureQueriesContext(connection) as captured:
        assert net_sold_through(days) == dict.fromkeys(days, 0)
    assert len(captured) == -(-len(days) // NET_SOLD_CHUNK)
