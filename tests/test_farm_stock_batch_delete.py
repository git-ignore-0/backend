"""Deleting a stock batch created by mistake: only while nothing has happened to it."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from content.models import ContentAuditLog
from farms.models import FarmProductStockBatch, FarmSupplyRequest, FarmSupplyRequestItem
from tests.farm_source_helpers import remove_source
from tests.test_farm_stock_write_offs import _approve, _checkout, _expire, _write_off
from tests.test_farm_stock_write_offs import admin as admin
from tests.test_farm_stock_write_offs import batch as batch
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

pytestmark = pytest.mark.django_db


def _batch_url(batch):
    source = batch.farm_product
    return f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches/{batch.pk}"


def _delete(admin, batch, *, version=None):
    batch.refresh_from_db()
    return admin.delete(_batch_url(batch), {"version": version or batch.version}, format="json")


def _deletable(admin, batch):
    source = batch.farm_product
    rows = admin.get(
        f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches?scope=all"
    ).json()["data"]
    return {row["id"]: row["deletable"] for row in rows}[str(batch.pk)]


def test_untouched_batch_is_deleted_and_the_audit_log_keeps_what_it_was(admin, batch):
    # Entered by mistake: 10 units, nothing sold, held or written off.
    assert _deletable(admin, batch) is True
    response = _delete(admin, batch)

    assert response.status_code == 204, response.content
    assert not FarmProductStockBatch.objects.filter(pk=batch.pk).exists()
    log = ContentAuditLog.objects.get(action="farm.stock_batch.delete")
    assert log.entity_id == str(batch.pk)
    assert log.context == {
        "farm_id": str(batch.farm_product.farm_id),
        "product_id": str(batch.farm_product.product_id),
        "start_date": batch.start_date.isoformat(),
        "end_date": batch.end_date.isoformat(),
        "quantity_units": 10,
        "sale_mode": batch.sale_mode_snapshot,
        "unit_size": str(batch.unit_size_snapshot),
        "unit_label_vi": batch.unit_label_vi_snapshot,
        "unit_label_en": batch.unit_label_en_snapshot,
    }


def test_a_batch_held_by_an_order_is_deleted_only_while_another_batch_covers_the_hold(
    admin, store_product, payment_settings, batch
):
    _checkout(store_product, quantity=4)
    # The order holds 4 units of this Farm; this batch is the only stock for them.
    assert _deletable(admin, batch) is False
    response = _delete(admin, batch)
    assert response.status_code == 409, response.content
    assert response.json()["errors"][0]["code"] == "stock_reserved"

    other = batch.farm_product.stock_batches.create(
        start_date=batch.start_date, end_date=batch.end_date, quantity_units=5
    )
    assert _deletable(admin, batch) is True
    source = batch.farm_product
    # A single batch read says the same as the page.
    edited = admin.patch(
        _batch_url(batch), {"version": batch.version, "quantity_units": batch.quantity_units}
    )
    assert edited.json()["data"]["deletable"] is True
    other.delete()
    batch.refresh_from_db()
    edited = admin.patch(
        _batch_url(batch), {"version": batch.version, "quantity_units": batch.quantity_units}
    )
    assert edited.json()["data"]["deletable"] is False
    other = source.stock_batches.create(
        start_date=batch.start_date, end_date=batch.end_date, quantity_units=5
    )
    assert _delete(admin, batch).status_code == 204
    assert list(batch.farm_product.stock_batches.values_list("pk", flat=True)) == [other.pk]


def _sold(admin, store_product, batch):
    _approve(admin, _checkout(store_product, quantity=2), batch)


def _written_off(admin, store_product, batch):
    response, _ = _write_off(admin, batch, quantity=1)
    assert response.status_code == 201, response.json()


def _from_supply_request(admin, store_product, batch):
    request = FarmSupplyRequest.objects.create(
        farm=batch.farm_product.farm,
        code="REQ-1",
        start_date=batch.start_date,
        end_date=batch.end_date,
        status=FarmSupplyRequest.Status.APPROVED,
        submission_key=uuid.uuid4(),
        submission_fingerprint="x" * 64,
        processed_at=timezone.now(),
        decision_key=uuid.uuid4(),
    )
    FarmSupplyRequestItem.objects.create(
        request=request,
        source=batch.farm_product,
        position=0,
        product_snapshot={},
        source_generation=batch.supply_generation,
        source_version=batch.farm_product.version,
        quantity_units=10,
        approved_batch=batch,
    )


def _expired(admin, store_product, batch):
    _expire(batch)


def _cancelled(admin, store_product, batch):
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(cancelled_at=timezone.now())


@pytest.mark.parametrize(
    "happened,code",
    [
        (_sold, "stock_batch_in_use"),
        (_written_off, "stock_batch_in_use"),
        (_from_supply_request, "stock_batch_in_use"),
        # Expired or cancelled stock is history even before the worker books it.
        (_expired, "stock_batch_expired"),
        (_cancelled, "stock_batch_cancelled"),
    ],
    ids=["sold", "written-off", "supply-request", "expired", "cancelled"],
)
def test_a_batch_that_was_used_cannot_be_deleted(
    admin, store_product, payment_settings, batch, happened, code
):
    happened(admin, store_product, batch)

    assert _deletable(admin, batch) is False
    response = _delete(admin, batch)
    assert response.status_code == 409, response.content
    assert response.json()["errors"][0]["code"] == code
    assert FarmProductStockBatch.objects.filter(pk=batch.pk).exists()
    assert not ContentAuditLog.objects.filter(action="farm.stock_batch.delete").exists()


def test_delete_needs_the_current_version_and_removed_supply_is_history(admin, batch, active_user):
    response = _delete(admin, batch, version=batch.version + 1)
    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "version_conflict"
    assert admin.delete(_batch_url(batch), {}, format="json").status_code == 400

    source = batch.farm_product
    remove_source(
        farm_id=source.farm_id,
        product_id=source.product_id,
        expected_link_id=source.pk,
        expected_version=source.version,
        actor=active_user,
    )
    assert _deletable(admin, batch) is False
    assert _delete(admin, batch).json()["errors"][0]["code"] == "farm_product_removed"


def test_editing_a_batch_outdates_a_confirmation_to_delete_its_source(admin, batch):
    # The confirmation showed 10 units; someone then changed the batch to 7.
    source = batch.farm_product
    confirmed = {"expected_link_id": str(source.pk), "expected_version": source.version}
    edited = admin.patch(_batch_url(batch), {"version": batch.version, "quantity_units": 7})
    assert edited.status_code == 200, edited.json()
    assert edited.json()["data"]["source_version"] == source.version + 1

    url = f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}"
    response = admin.delete(url, confirmed, format="json")

    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "farm_product_version_conflict"
    assert FarmProductStockBatch.objects.filter(pk=batch.pk).exists()


def test_a_farm_deletion_confirmed_before_a_batch_changed_is_refused(admin, batch):
    # The confirmation showed this batch at 10 units; someone then changed it to 7.
    source = batch.farm_product
    url = f"/api/v1/admin/farms/{source.farm_id}"
    shown = admin.get(url).json()["data"]["capabilities"]["delete"]
    assert shown["allowed"] is True
    edited = admin.patch(_batch_url(batch), {"version": batch.version, "quantity_units": 7})
    assert edited.status_code == 200, edited.json()

    assert admin.delete(url, {}, format="json").status_code == 400
    stale = admin.delete(url, {"expected_revision": shown["revision"]}, format="json")
    assert stale.status_code == 409
    assert stale.json()["errors"][0]["code"] == "farm_product_changed"
    assert FarmProductStockBatch.objects.filter(pk=batch.pk).exists()

    current = admin.get(url).json()["data"]["capabilities"]["delete"]["revision"]
    assert current != shown["revision"]
    assert admin.delete(url, {"expected_revision": current}, format="json").status_code == 204


def test_reading_batches_reads_stock_once_however_many_batches_orders_hold(
    admin, store_product, payment_settings, batch
):
    source = batch.farm_product
    _checkout(store_product, quantity=4)
    url = f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches"

    def queries():
        with CaptureQueriesContext(connection) as captured:
            assert admin.get(url).status_code == 200
        return len(captured)

    few = queries()
    for _ in range(5):
        source.stock_batches.create(
            start_date=batch.start_date, end_date=batch.end_date, quantity_units=1
        )
    assert queries() == few


def test_receiving_stock_rejects_days_reports_cannot_count(admin, batch):
    source = batch.farm_product
    url = f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}/batches"
    today = timezone.localdate().isoformat()
    for start, end in (("1999-12-31", today), (today, "2100-01-01"), ("9999-12-31", "9999-12-31")):
        response = admin.post(
            url,
            {
                "expected_link_id": str(source.pk),
                "expected_version": source.version,
                "start_date": start,
                "end_date": end,
                "quantity_units": 3,
            },
            format="json",
        )
        assert response.status_code == 400, (start, end, response.json())
    edited = admin.patch(_batch_url(batch), {"version": batch.version, "end_date": "2100-01-01"})
    assert edited.status_code == 400


def test_deleting_a_batch_raises_its_source_version(admin, batch):
    source = batch.farm_product
    version = source.version
    assert _delete(admin, batch).status_code == 204
    source.refresh_from_db()
    # A batch page read across the deletion sees the change and reads again.
    assert source.version == version + 1


def _other_farm(product):
    from farms.models import Farm, FarmProduct

    farm = Farm.objects.create(name_en="B", name_vi="B", location_en="Da Lat", location_vi="Da Lat")
    FarmProduct.objects.create(farm=farm, product=product)
    return farm


def test_a_farm_without_stock_is_not_blamed_for_a_shortfall_elsewhere(
    admin, store_product, payment_settings, batch
):
    # Farm A's batch expired under an order hold; Farm B never had stock of the product.
    _checkout(store_product, quantity=4)
    _expire(batch)
    empty = _other_farm(store_product)
    url = f"/api/v1/admin/farms/{empty.pk}"
    delete = admin.get(url).json()["data"]["capabilities"]["delete"]
    assert delete["allowed"] is True, delete
    from commerce.store_orders import ensure_farm_deactivation_preserves_reservations

    ensure_farm_deactivation_preserves_reservations(empty)  # deactivating is allowed too
    gone = admin.delete(url, {"expected_revision": delete["revision"]}, format="json")
    assert gone.status_code == 204, gone.json()


def test_farm_detail_is_not_found_when_the_farm_is_deleted_mid_read(admin, batch, monkeypatch):
    from farms import services
    from farms.models import Farm

    def deleted(farm_id):
        raise Farm.DoesNotExist

    monkeypatch.setattr(services, "_farm_stock_loss_blocker", deleted)
    response = admin.get(f"/api/v1/admin/farms/{batch.farm_product.farm_id}")
    assert response.status_code == 404


@pytest.mark.django_db(transaction=True)
def test_farm_product_list_reads_stock_and_rows_on_one_snapshot(
    admin, store_product, payment_settings, batch, monkeypatch
):
    from farms import views

    seen = []
    real = views.inventory_capacity

    def spy(*args, **kwargs):
        seen.append(connection.in_atomic_block)
        return real(*args, **kwargs)

    monkeypatch.setattr(views, "inventory_capacity", spy)
    with CaptureQueriesContext(connection) as queries:
        response = admin.get(f"/api/v1/admin/farms/{batch.farm_product.farm_id}/products")
    assert response.status_code == 200
    assert seen == [True]
    snapshots = [q for q in queries if "REPEATABLE READ" in q["sql"]]
    assert len(snapshots) == (1 if connection.vendor == "mysql" else 0)


@pytest.mark.parametrize("target", ["batch", "source", "farm"])
def test_deletion_rechecks_the_admin_after_waiting_for_locks(
    admin, batch, active_user, monkeypatch, target
):
    from farms import views
    from farms.models import Farm, FarmProduct

    name = {"batch": "delete_stock_batch", "source": "delete_farm_product", "farm": "delete_farm"}
    real = getattr(views, name[target])

    def revoked_while_waiting(**kwargs):
        active_user.groups.clear()
        return real(**kwargs)

    monkeypatch.setattr(views, name[target], revoked_while_waiting)
    source = batch.farm_product
    if target == "batch":
        response = _delete(admin, batch)
    elif target == "source":
        response = admin.delete(
            f"/api/v1/admin/farms/{source.farm_id}/products/{source.product_id}",
            {"expected_link_id": str(source.pk), "expected_version": source.version},
            format="json",
        )
    else:
        url = f"/api/v1/admin/farms/{source.farm_id}"
        revision = admin.get(url).json()["data"]["capabilities"]["delete"]["revision"]
        response = admin.delete(url, {"expected_revision": revision}, format="json")
    assert response.status_code == 403
    assert FarmProductStockBatch.objects.filter(pk=batch.pk).exists()
    assert FarmProduct.objects.filter(pk=source.pk).exists()
    assert Farm.objects.filter(pk=source.farm_id).exists()


def test_farm_product_list_reads_both_numbers_at_one_moment(admin, batch, monkeypatch):
    from datetime import datetime, time, timedelta
    from types import SimpleNamespace

    from farms import views

    today = timezone.localdate()
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(start_date=today)
    # The list is read one minute before the batch goes on sale.
    before = timezone.make_aware(datetime.combine(today - timedelta(days=1), time(23, 59)))
    monkeypatch.setattr(
        views, "timezone", SimpleNamespace(now=lambda: before, localdate=timezone.localdate)
    )
    rows = admin.get(f"/api/v1/admin/farms/{batch.farm_product.farm_id}/products").json()["data"]
    assert [(row["available_quantity"], row["sellable_quantity"]) for row in rows] == [(0, 0)]


def test_farm_update_is_not_found_when_the_farm_is_deleted_mid_response(admin, batch, monkeypatch):
    from farms import views
    from farms.models import Farm

    def deleted(*args, **kwargs):
        raise Farm.DoesNotExist

    farm = batch.farm_product.farm
    monkeypatch.setattr(views, "farm_payload", deleted)
    response = admin.patch(
        f"/api/v1/admin/farms/{farm.pk}",
        {"version": farm.version, "name_en": "Renamed"},
        format="json",
    )
    assert response.status_code == 404


def test_one_batch_is_read_by_id_and_is_not_found_once_deleted(admin, batch):
    url = _batch_url(batch)
    response = admin.get(url)
    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert (data["id"], data["version"], data["deletable"]) == (str(batch.pk), batch.version, True)
    assert _delete(admin, batch).status_code == 204
    assert admin.get(url).status_code == 404


def test_one_batch_by_id_needs_the_same_contract_as_the_list(admin, batch):
    """A v1 client cannot read a pack the product no longer sells, by id or in the list."""
    product = batch.farm_product.product
    type(batch).objects.filter(pk=batch.pk).update(unit_size_snapshot=product.unit_size * 2)
    list_url = _batch_url(batch).rsplit("/", 1)[0]
    for url in (list_url, _batch_url(batch)):
        old = admin.get(url)
        assert old.status_code == 409, old.content
        assert old.json()["errors"][0]["code"] == "commerce_contract_upgrade_required"
        assert admin.get(url, HTTP_X_NFV_COMMERCE_CONTRACT="2").status_code == 200


def test_one_batch_read_survives_its_farm_being_deleted_mid_read(admin, batch, monkeypatch):
    """The Farm is read with the source, so a deletion after that cannot raise a 500."""
    from farms import views
    from farms.models import Farm, FarmProduct

    holding = views.stock_batches_holding_reservations

    def farm_deleted_meanwhile(rows):
        # What deleting the Farm does: its untouched batches and links go with it.
        farm_id = batch.farm_product.farm_id
        FarmProductStockBatch.objects.filter(farm_product__farm_id=farm_id).delete()
        FarmProduct.objects.filter(farm_id=farm_id).delete()
        Farm.objects.filter(pk=farm_id).delete()
        return holding(rows)

    monkeypatch.setattr(views, "stock_batches_holding_reservations", farm_deleted_meanwhile)
    response = admin.get(_batch_url(batch))
    assert response.status_code == 200, response.content
    assert response.json()["data"]["id"] == str(batch.pk)
