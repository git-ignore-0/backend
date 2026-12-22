import importlib
import uuid
from datetime import datetime, time, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from commerce.models import Category, StoreStockMovement
from farms.models import Farm, FarmProductStockBatch, FarmStockWriteOff
from farms.stock import stock_batch_status
from farms.write_offs import close_stock_batches
from tests.farm_source_helpers import readd_request, readd_source, remove_request, remove_source
from tests.test_commerce_catalog_api import admin_api as admin_api
from tests.test_farm_stock_write_offs import _approve, _checkout, _expire, _write_off
from tests.test_farm_stock_write_offs import admin as admin
from tests.test_farms_api import farm_admin_api as farm_admin_api
from tests.test_store_orders import make_store_product
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_weight_farms import V2, batch_intent, source_url
from tests.test_weight_products import ADMIN_PRODUCTS, conversion_payload
from tests.test_weight_products import convertible_product as convertible_product

pytestmark = pytest.mark.django_db

HISTORY = "/api/v1/admin/stock-history"
NUMBERS = (
    "opening",
    "received",
    "sold",
    "returned",
    "expired",
    "cancelled",
    "damaged",
    "lost",
    "closing",
)
LEDGER = "/api/v1/admin/stock-ledger"


@pytest.fixture
def stock(admin, store_product, payment_settings):
    """10 current units (4 sold, 1 damaged) and 5 units of an expired batch."""
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    source = batch.farm_product
    today = timezone.localdate()
    old = source.stock_batches.create(
        start_date=today - timedelta(days=10), end_date=today - timedelta(days=5), quantity_units=5
    )
    order = _checkout(store_product, quantity=4)
    _approve(admin, order, batch)
    response, _ = _write_off(admin, batch, quantity=1)
    assert response.status_code == 201
    assert close_stock_batches() == 1
    return {"batch": batch, "old": old, "source": source, "order": order, "today": today}


def test_stock_reports_filter_by_category_tree(admin, stock):
    product = stock["source"].product
    parent = Category.objects.create(slug="stock-parent")
    product.category.parent = parent
    product.category.save(update_fields=["parent"])
    period = {"start": stock["old"].start_date, "end": stock["today"]}
    for endpoint, count in [(LEDGER, 1), (HISTORY, 5)]:
        for category_id in [parent.pk, product.category_id]:
            query = {**period, "category_id": category_id, "farm_id": stock["source"].farm_id}
            assert admin.get(endpoint, query).json()["meta"]["total"] == count
        empty = admin.get(endpoint, {**period, "category_id": uuid.uuid4()}).json()
        assert empty["data"] == []
        assert empty["meta"]["total"] == 0
        if endpoint == LEDGER:
            assert empty["meta"]["summary"] == {}
        assert admin.get(endpoint, {**period, "category_id": "bad"}).status_code == 400


def test_category_scopes_totals_and_history_before_pagination(admin, stock, monkeypatch):
    other = make_store_product(slug="apple", quantity=7)
    other.translations.filter(locale="en").update(name="Apple")
    other.category = Category.objects.create(slug="fruit", is_active=True)
    other.save(update_fields=["category"])
    # The excluded product has the newest events.
    monkeypatch.setattr("farms.ledger.LEDGER_PAGE_SIZE", 1)
    monkeypatch.setattr("farms.ledger.HISTORY_PAGE_SIZE", 1)
    query = {
        "start": stock["old"].start_date,
        "end": stock["today"],
        "category_id": other.category_id,
    }
    ledger = admin.get(LEDGER, query).json()
    assert ledger["meta"]["total"] == 1
    assert ledger["meta"]["summary"] == {}
    (row,) = ledger["data"]
    assert row["product"]["id"] == str(other.pk)
    assert (row["received"], row["closing"], row["sellable"]) == (7, 7, 7)
    assert admin.get(LEDGER, {**query, "search": "tomato"}).json()["meta"]["total"] == 0
    history = admin.get(HISTORY, query).json()
    assert history["meta"]["total"] == 1
    assert [event["product"]["id"] for event in history["data"]] == [str(other.pk)]
    assert admin.get(HISTORY, {**query, "type": "sale,damaged"}).json()["meta"]["total"] == 0


def test_history_lists_every_event_newest_first(admin, stock):
    source = stock["source"]
    response = admin.get(HISTORY, {"farm_id": str(source.farm_id)})
    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["meta"] == {"page": 1, "page_size": 30, "total": 5}
    rows = body["data"]
    # Dated like the ledger: receipts on their selling start, write-offs when they take effect.
    assert [row["type"] for row in rows] == ["damaged", "sale", "receipt", "expired", "receipt"]
    by_type = {row["type"]: row for row in rows}
    assert by_type["sale"]["quantity"] == -4
    assert by_type["sale"]["order"] == {
        "id": str(stock["order"].pk),
        "reference_code": stock["order"].reference_code,
        "deleted": False,
    }
    assert (by_type["sale"]["cause"], by_type["sale"]["reason"]) == (None, "")
    assert by_type["sale"]["actor"]["name"]
    assert by_type["damaged"]["quantity"] == -1
    assert (by_type["damaged"]["reason"], by_type["damaged"]["cause"]) == ("Dập", None)
    assert by_type["expired"]["quantity"] == -5
    assert by_type["expired"]["actor"] is None
    assert by_type["expired"]["batch"]["id"] == str(stock["old"].pk)
    assert sorted(row["quantity"] for row in rows if row["type"] == "receipt") == [5, 10]
    assert by_type["sale"]["product"]["id"] == str(source.product_id)
    assert by_type["sale"]["farm"]["name_vi"] == "Nông trại A"


def test_history_of_a_period_shows_the_ledger_numbers_of_that_period(admin, stock):
    source, today = stock["source"], stock["today"]
    # The expired batch was entered and closed today, for days ten to four days ago.
    period = {
        "start": (today - timedelta(days=10)).isoformat(),
        "end": (today - timedelta(days=4)).isoformat(),
    }
    row = admin.get(
        LEDGER, {**period, "group": "farm", "product_id": str(source.product_id)}
    ).json()["data"][0]
    assert (row["received"], row["expired"]) == (5, 5)
    history = admin.get(
        HISTORY, {**period, "product_id": str(source.product_id), "type": "receipt,expired"}
    ).json()
    assert sorted((entry["type"], entry["quantity"]) for entry in history["data"]) == [
        ("expired", -5),
        ("receipt", 5),
    ]
    # Entered on another day, so it is shown at the start of its selling day.
    assert datetime.fromisoformat(history["data"][-1]["occurred_at"]) == timezone.make_aware(
        datetime.combine(today - timedelta(days=10), time.min)
    )


def test_history_filters_before_paging(admin, stock):
    source = stock["source"]
    sales = admin.get(HISTORY, {"product_id": str(source.product_id), "type": "sale"}).json()
    assert sales["meta"]["total"] == 1
    assert [row["type"] for row in sales["data"]] == ["sale"]
    other_farm = admin.get(HISTORY, {"farm_id": str(uuid.uuid4())}).json()
    assert other_farm["meta"]["total"] == 0
    tomorrow = (stock["today"] + timedelta(days=1)).isoformat()
    future = admin.get(HISTORY, {"farm_id": str(source.farm_id), "start": tomorrow}).json()
    assert future["meta"]["total"] == 0
    # /stock lists the history of every Farm and product.
    everything = admin.get(HISTORY, {})
    assert everything.status_code == 200
    farm_history = admin.get(HISTORY, {"farm_id": str(source.farm_id)}).json()
    assert everything.json()["meta"]["total"] == farm_history["meta"]["total"] == 5
    assert admin.get(HISTORY, {"farm_id": str(source.farm_id), "type": "bad"}).status_code == 400
    losses = admin.get(
        HISTORY, {"farm_id": str(source.farm_id), "type": "damaged,lost,expired"}
    ).json()
    assert sorted(row["type"] for row in losses["data"]) == ["damaged", "expired"]
    assert (
        admin.get(HISTORY, {"farm_id": str(source.farm_id), "type": "sale,bad"}).status_code == 400
    )


def test_ledger_balances_and_carries_closing_into_the_next_period(admin, stock):
    source, today = stock["source"], stock["today"]

    def ledger(start, end, **extra):
        response = admin.get(
            LEDGER,
            {"start": start.isoformat(), "end": end.isoformat(), **extra},
        )
        assert response.status_code == 200, response.json()
        return response.json()

    month = ledger(today - timedelta(days=30), today, farm_id=str(source.farm_id))
    assert month["meta"]["total"] == 1
    assert "high_waste_rate" not in month["meta"]
    # Units differ between products, so the product summary adds nothing up.
    assert month["meta"]["summary"] == {}
    row = month["data"][0]
    assert row["product"]["id"] == str(source.product_id)
    assert {key: row[key] for key in ("opening", "received", "sold", "returned")} == {
        "opening": 0,
        "received": 15,
        "sold": 4,
        "returned": 0,
    }
    assert (row["expired"], row["damaged"], row["lost"], row["cancelled"]) == (5, 1, 0, 0)
    assert row["closing"] == 5
    assert "waste_rate" not in row
    # Live numbers: 5 sellable units and none held for orders.
    assert (row["reserved"], row["sellable"]) == (0, 5)
    assert "sell_through" not in row and "expiring_soon" not in row

    earlier = ledger(today - timedelta(days=30), today - timedelta(days=3))["data"][0]
    later = ledger(today - timedelta(days=2), today)["data"][0]
    assert earlier["closing"] == later["opening"] == 0
    assert earlier["received"] + later["received"] == 15
    assert earlier["expired"] == 5

    by_farm = ledger(
        today - timedelta(days=30), today, group="farm", product_id=str(source.product_id)
    )
    assert by_farm["data"][0]["farm"]["id"] == str(source.farm_id)
    assert by_farm["data"][0]["closing"] == 5
    (summary,) = by_farm["meta"]["summary"]["totals"]
    assert by_farm["meta"]["summary"]["product"]["id"] == str(source.product_id)
    assert (summary["received"], summary["sold"], summary["expired"], summary["closing"]) == (
        15,
        4,
        5,
        5,
    )


def test_ledger_live_numbers_count_waiting_orders(admin, stock, store_product):
    _checkout(store_product, quantity=2, expected_available=5)
    today = stock["today"]
    row = admin.get(LEDGER, {"start": today.isoformat(), "end": today.isoformat()}).json()["data"][
        0
    ]
    assert (row["reserved"], row["sellable"]) == (2, 3)


@pytest.mark.parametrize("group", ["product", "farm"])
def test_ledger_sorts_before_paging_without_changing_totals_or_query_count(
    admin, stock, group, monkeypatch
):
    source = stock["source"]
    start = stock["old"].start_date
    query = {
        "group": group,
        "start": start,
        "end": stock["today"],
        "category_id": source.product.category_id,
    }
    if group == "product":
        source.product.translations.filter(locale="vi").update(name="C")
        query.update(farm_id=source.farm_id, search="Tomato")
    else:
        source.farm.name_vi = "C"
        source.farm.save(update_fields=["name_vi"])
        query["product_id"] = source.product_id

    # A has opening stock only; the names order the rows.
    for name in ("A", "B", "D"):
        if group == "product":
            product = make_store_product(slug=f"item-{name.lower()}", quantity=None)
            product.translations.filter(locale="vi").update(name=name)
            link = source.farm.products.create(product=product)
        else:
            farm = Farm.objects.create(name_vi=name, name_en=name)
            link = farm.products.create(product=source.product)
        link.stock_batches.create(
            start_date=start - timedelta(days=1) if name == "A" else start,
            end_date=stock["today"],
            quantity_units=10,
        )

    def read(**params):
        with CaptureQueriesContext(connection) as queries:
            response = admin.get(LEDGER, {**query, **params})
        assert response.status_code == 200, response.json()
        return response.json(), len(queries)

    baseline, count = read()
    assert baseline["meta"]["total"] == 4
    rows = {row[group]["name_vi"]: row for row in baseline["data"]}
    assert all("waste_rate" not in row for row in rows.values())
    for sort, expected in {
        "name": "ABCD",
        "name_asc": "ABCD",
        "name_desc": "DCBA",
    }.items():
        body, query_count = read(sort=sort)
        assert query_count == count
        assert body["meta"] == baseline["meta"]
        assert body["data"] == [rows[name] for name in expected]
        if sort == "name_asc":
            assert body == baseline

    # Every row holds stock, so filtering changes neither the answer nor the queries.
    if group == "product":
        assert read(stock_status="in_stock") == (baseline, count)

    monkeypatch.setattr("farms.ledger.LEDGER_PAGE_SIZE", 2)
    for sort, expected in (("name_asc", "ABCD"), ("name_desc", "DCBA")):
        first, _ = read(sort=sort)
        second, _ = read(sort=sort, page=2)
        assert first["data"] + second["data"] == [rows[name] for name in expected]
        for page in (first, second):
            assert page["meta"]["summary"] == baseline["meta"]["summary"]


def test_ledger_validates_period_and_grouping(admin, stock):
    today = stock["today"].isoformat()
    long_ago = (stock["today"] - timedelta(days=400)).isoformat()
    assert admin.get(LEDGER, {"start": today, "end": long_ago}).status_code == 400
    assert admin.get(LEDGER, {"start": long_ago, "end": today}).status_code == 400
    assert admin.get(LEDGER, {"start": today, "end": today, "group": "farm"}).status_code == 400
    for sort in ("sold_desc", "name_invalid", "name_asc_desc"):
        assert admin.get(LEDGER, {"start": today, "end": today, "sort": sort}).status_code == 400
    # A tab opened before the waste-rate sort was removed still sends it.
    for sort in ("waste", "waste_asc", "waste_desc"):
        assert admin.get(LEDGER, {"start": today, "end": today, "sort": sort}).status_code == 200
    # The day after the last date does not exist.
    for start, end in (("9999-12-31", "9999-12-31"), ("0001-01-01", "0001-01-01")):
        period = {"start": start, "end": end}
        assert admin.get(LEDGER, period).status_code == 400
        assert admin.get(HISTORY, period).status_code == 400
    assert admin.get(HISTORY, {"end": "9999-12-31"}).status_code == 400
    assert admin.get(HISTORY, {"start": "1999-12-31"}).status_code == 400
    unknown = {"start": today, "end": today, "group": "farm", "product_id": str(uuid.uuid4())}
    assert admin.get(LEDGER, unknown).status_code == 404
    found = admin.get(LEDGER, {"start": today, "end": today, "search": "zzz"}).json()
    assert found["meta"]["total"] == 0
    assert found["meta"]["summary"] == {}
    period = {"start": today, "end": today}
    assert admin.get(LEDGER, {**period, "stock_status": "bad"}).status_code == 400
    by_farm = {**period, "group": "farm", "product_id": str(stock["source"].product_id)}
    for stock_status in ("in_stock", "all"):
        rejected = admin.get(LEDGER, {**by_farm, "stock_status": stock_status})
        assert rejected.status_code == 400
        assert "stock_status" in str(rejected.json())


def _ledger_product(slug, *, received, written_off=0):
    """A product whose only ledger row closes at ``received - written_off`` today."""
    product = make_store_product(slug=slug, quantity=received)
    if written_off:
        FarmStockWriteOff.objects.create(
            batch=FarmProductStockBatch.objects.get(farm_product__product=product),
            kind="damaged",
            quantity=written_off,
            effective_date=timezone.localdate(),
            reason="Dập",
            idempotency_key=uuid.uuid4(),
        )
    return str(product.pk)


def _ledger_today(client, **params):
    day = timezone.localdate().isoformat()
    response = client.get(LEDGER, {"start": day, "end": day, **params})
    assert response.status_code == 200, response.json()
    body = response.json()
    closing = {row["product"]["id"]: row["closing"] for row in body["data"]}
    return closing, body["meta"]["total"]


@pytest.fixture
def stock_levels(stock):
    """Closing 5 (the ``stock`` product) and 3, one sold out and one below zero."""
    return {
        str(stock["source"].product_id): 5,
        _ledger_product("apple", received=3): 3,
        _ledger_product("sold-out", received=2, written_off=2): 0,
        # More written off than received, as after a correction.
        _ledger_product("negative", received=2, written_off=3): -1,
    }


def test_ledger_in_stock_keeps_rows_with_positive_closing(admin, stock_levels):
    expected = {key: closing for key, closing in stock_levels.items() if closing > 0}
    assert _ledger_today(admin, stock_status="in_stock") == (expected, 2)


def test_ledger_out_of_stock_keeps_zero_and_negative_closing(admin, stock_levels):
    expected = {key: closing for key, closing in stock_levels.items() if closing <= 0}
    assert sorted(expected.values()) == [-1, 0]
    assert _ledger_today(admin, stock_status="out_of_stock") == (expected, 2)


def test_ledger_without_stock_status_lists_all(admin, stock_levels):
    assert _ledger_today(admin) == (stock_levels, 4)
    assert _ledger_today(admin, stock_status="all") == (stock_levels, 4)


def test_ledger_stock_status_filters_before_paging(admin, stock):
    # 31 rows in stock, the ``stock`` product included, and 3 sold out.
    for number in range(30):
        _ledger_product(f"full-{number}", received=1)
    for number in range(3):
        _ledger_product(f"empty-{number}", received=1, written_off=1)
    rows, total = _ledger_today(admin, stock_status="in_stock", page=2)
    assert total == 31
    assert len(rows) == 1
    assert all(closing > 0 for closing in rows.values())


def test_ledger_stock_status_hides_earlier_unit_row(farm_admin_api, converted_product):
    day = timezone.localdate().isoformat()

    def rows(stock_status):
        query = {"start": day, "end": day, "stock_status": stock_status}
        body = farm_admin_api.get(LEDGER, query, **V2).json()
        assert body["meta"]["total"] == len(body["data"])
        return [(row["unit"]["sale_mode"], row["closing"]) for row in body["data"]]

    assert rows("in_stock") == [("weight", 5000)]
    assert rows("out_of_stock") == [("unit", 0)]


def test_ledger_stock_status_keeps_live_numbers_off_earlier_unit_row(
    farm_admin_api, converted_product
):
    day = timezone.localdate()
    batches = FarmProductStockBatch.objects.filter(farm_product__product=converted_product)
    # The earlier unit closes above zero once its cancellation is gone.
    FarmStockWriteOff.objects.filter(
        batch__in=batches.filter(sale_mode_snapshot="unit"), kind="cancelled"
    ).delete()
    # An ended batch written off beyond its size pulls the current unit below zero,
    # while the open batch is still sellable.
    ended = batches.get(sale_mode_snapshot="weight").farm_product.stock_batches.create(
        start_date=day - timedelta(days=1), end_date=day - timedelta(days=1), quantity_units=1
    )
    FarmStockWriteOff.objects.create(
        batch=ended,
        kind="damaged",
        quantity=5002,
        effective_date=day,
        reason="Dập",
        idempotency_key=uuid.uuid4(),
    )

    def rows(stock_status):
        query = {"start": day.isoformat(), "end": day.isoformat(), "stock_status": stock_status}
        body = farm_admin_api.get(LEDGER, query, **V2).json()
        return {
            row["unit"]["sale_mode"]: (row["closing"], row["reserved"], row["sellable"])
            for row in body["data"]
        }

    assert rows("all") == {"weight": (-1, 0, 5000), "unit": (8, 0, 0)}
    assert rows("in_stock") == {"unit": (8, 0, 0)}


def test_ledger_books_returns_and_cancelled_batches_and_carries_them_over(
    admin, store_product, payment_settings
):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    source = batch.farm_product
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(start_date=yesterday)
    order = _checkout(store_product, quantity=4)
    _approve(admin, order, batch)
    cancelled = source.stock_batches.create(
        start_date=yesterday, end_date=today + timedelta(days=3), quantity_units=3
    )
    # The sale happened yesterday; the customer cancels today and the 4 units come back.
    StoreStockMovement.objects.filter(kind="sale").update(
        created_at=timezone.make_aware(datetime.combine(yesterday, time(10)))
    )
    response = admin.post(
        f"/api/v1/admin/store-orders/{order.pk}/cancel",
        {"idempotency_key": str(uuid.uuid4()), "reason": "Khách hủy"},
        format="json",
    )
    assert response.status_code == 200, response.json()
    FarmProductStockBatch.objects.filter(pk=cancelled.pk).update(cancelled_at=timezone.now())
    assert close_stock_batches() == 1

    def ledger(start, end):
        response = admin.get(
            LEDGER,
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "group": "farm",
                "product_id": str(source.product_id),
            },
        )
        assert response.status_code == 200, response.json()
        row = response.json()["data"][0]
        return {key: row[key] for key in (*NUMBERS, "sellable")}

    zero = dict.fromkeys(("damaged", "lost", "expired"), 0)
    assert ledger(yesterday, yesterday) == {
        **zero,
        "opening": 0,
        "received": 13,
        "sold": 4,
        "returned": 0,
        "cancelled": 0,
        "closing": 9,
        "sellable": 10,
    }
    # Yesterday's closing opens today: +4 returned, -3 of the cancelled batch.
    assert ledger(today, today) == {
        **zero,
        "opening": 9,
        "received": 0,
        "sold": 0,
        "returned": 4,
        "cancelled": 3,
        "closing": 10,
        "sellable": 10,
    }
    both = ledger(yesterday, today)
    assert (both["opening"], both["received"], both["closing"]) == (0, 13, 10)
    assert (both["sold"], both["returned"], both["cancelled"]) == (4, 4, 3)

    history = admin.get(
        HISTORY,
        {
            "product_id": str(source.product_id),
            "start": today.isoformat(),
            "end": today.isoformat(),
        },
    ).json()
    assert sorted((row["type"], row["quantity"]) for row in history["data"]) == [
        ("cancelled", -3),
        ("return", 4),
    ]


@pytest.fixture
def converted_product(admin_api, farm_admin_api, convertible_product):
    # 10 units bought by the pack, then the product is removed, sold by weight and re-added.
    product = convertible_product
    product.status, product.is_active, product.is_published = "active", True, True
    product.save()
    source = product.farm_offers.create(farm=Farm.objects.create(name_vi="F", name_en="F"))
    today = timezone.localdate()
    old = source.stock_batches.create(
        start_date=today, end_date=today + timedelta(days=2), quantity_units=10
    )
    FarmStockWriteOff.objects.create(
        batch=old,
        kind="damaged",
        quantity=2,
        effective_date=today,
        reason="Dập",
        idempotency_key=uuid.uuid4(),
    )
    url = source_url(source)
    removed = remove_request(
        farm_admin_api, source.farm_id, product.pk, source.pk, source.version, **V2
    )
    assert removed.status_code == 200, removed.json()
    product.refresh_from_db()
    converted = admin_api.patch(
        f"{ADMIN_PRODUCTS}/{product.pk}",
        conversion_payload("weight", version=product.version),
        format="json",
        **V2,
    )
    assert converted.status_code == 200, converted.json()
    source.refresh_from_db()
    readded = readd_request(
        farm_admin_api, source.farm_id, product.pk, source.pk, source.version, **V2
    )
    assert readded.status_code == 201, readded.json()
    source.refresh_from_db()
    created = farm_admin_api.post(
        f"{url}/batches", batch_intent(source, 5000, "weight"), format="json", **V2
    )
    assert created.status_code == 201, created.json()
    assert close_stock_batches() == 1
    return product


def test_ledger_keeps_batches_of_an_earlier_sale_mode_on_their_own_rows(
    farm_admin_api, converted_product
):
    product, today = converted_product, timezone.localdate()
    pack = {"sale_mode": "unit", "unit_size": "1.000", "unit_label_vi": "kg", "unit_label_en": "kg"}
    weight = {**pack, "sale_mode": "weight"}
    period = {"start": today.isoformat(), "end": today.isoformat()}

    def numbers(row):
        keys = ("received", "damaged", "cancelled", "closing", "sellable")
        return row["unit"], *(row[key] for key in keys)

    products = farm_admin_api.get(LEDGER, {**period, "group": "product"}, **V2).json()
    assert [numbers(row) for row in products["data"]] == [
        (weight, 5000, 0, 0, 5000, 5000),
        (pack, 10, 2, 8, 0, 0),
    ]
    assert {row["product"]["sale_mode"] for row in products["data"]} == {"weight"}
    assert products["meta"]["total"] == 2
    assert products["meta"]["summary"] == {}

    farms = farm_admin_api.get(
        LEDGER, {**period, "group": "farm", "product_id": str(product.pk)}, **V2
    ).json()
    assert [numbers(row) for row in farms["data"]] == [
        (weight, 5000, 0, 0, 5000, 5000),
        (pack, 10, 2, 8, 0, 0),
    ]
    totals = farms["meta"]["summary"]["totals"]
    # The product's current unit comes first.
    assert [(row["unit"], row["received"], row["closing"]) for row in totals] == [
        (weight, 5000, 5000),
        (pack, 10, 0),
    ]
    # A client without the weight contract may not read a ledger with weight rows.
    assert farm_admin_api.get(LEDGER, {**period, "group": "product"}).status_code != 200


def test_farm_product_list_shows_the_same_sellable_stock_as_the_ledger(
    admin, store_product, payment_settings
):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    source = batch.farm_product
    # 10 in the batch; an order waiting for approval holds 4.
    _checkout(store_product, quantity=4)
    row = admin.get(f"/api/v1/admin/farms/{source.farm_id}/products").json()["data"][0]
    today = timezone.localdate().isoformat()
    ledger = admin.get(
        LEDGER,
        {"start": today, "end": today, "group": "farm", "product_id": str(source.product_id)},
    ).json()["data"][0]

    assert row["available_quantity"] == 10
    assert row["sellable_quantity"] == ledger["sellable"] == 6


def test_product_farms_include_a_farm_linked_before_its_first_batch(
    admin, store_product, payment_settings
):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    source = batch.farm_product
    # Farm B supplies the product but has not received a batch; Farm C removed it.
    new = Farm.objects.create(name_vi="Trại B", name_en="Farm B", location_vi="", location_en="")
    new.products.create(product=store_product)
    gone = Farm.objects.create(name_vi="Trại C", name_en="Farm C", location_vi="", location_en="")
    gone.products.create(product=store_product, removed_at=timezone.now(), is_active=False)
    _checkout(store_product, quantity=4)
    today = timezone.localdate().isoformat()
    body = admin.get(
        LEDGER,
        {"start": today, "end": today, "group": "farm", "product_id": str(source.product_id)},
    ).json()

    assert [row["farm"]["id"] for row in body["data"]] == [str(source.farm_id)]
    farms = {farm["id"]: farm for farm in body["meta"]["summary"]["farms"]}
    assert set(farms) == {str(source.farm_id), str(new.pk)}
    assert farms[str(new.pk)] == {
        "id": str(new.pk),
        "name_vi": "Trại B",
        "name_en": "Farm B",
        "supplying": True,
        "stock": 0,
    }
    # 10 received, 4 of them held by the order: still 10 at the Farm.
    assert farms[str(source.farm_id)]["stock"] == 10

    # Choosing a Farm on the product's overview narrows the rows, not the picker.
    for farm_id, rows in ((source.farm_id, [str(source.farm_id)]), (new.pk, [])):
        narrowed = admin.get(
            LEDGER,
            {
                "start": today,
                "end": today,
                "group": "farm",
                "product_id": str(source.product_id),
                "farm_id": str(farm_id),
            },
        )
        assert narrowed.status_code == 200, narrowed.json()
        assert [row["farm"]["id"] for row in narrowed.json()["data"]] == rows
        assert narrowed.json()["meta"]["summary"]["farms"] == body["meta"]["summary"]["farms"]


def test_ledger_keeps_holds_of_a_farm_whose_stock_ran_out(admin, store_product, payment_settings):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    _checkout(store_product, quantity=4)
    # The batch ended while the order still waits: no stock, but the hold is still there.
    today = timezone.localdate()
    FarmProductStockBatch.objects.filter(pk=batch.pk).update(
        start_date=today - timedelta(days=3), end_date=today - timedelta(days=1)
    )
    day = today.isoformat()
    body = admin.get(
        LEDGER,
        {"start": day, "end": day, "group": "farm", "product_id": str(store_product.pk)},
    ).json()

    [row] = body["data"]
    assert (row["reserved"], row["sellable"]) == (4, 0)
    # The picker counts units at the Farm, and none are left.
    assert body["meta"]["summary"]["farms"][0]["stock"] == 0


def test_ledger_shows_what_the_daily_closing_has_not_written_off_yet(admin, stock):
    source, today = stock["source"], stock["today"]
    # Ended yesterday; the closing runs at night, so 6 units are still in the batch.
    source.stock_batches.create(
        start_date=today - timedelta(days=3), end_date=today - timedelta(days=1), quantity_units=6
    )
    query = {
        "start": today.isoformat(),
        "end": today.isoformat(),
        "group": "farm",
        "product_id": str(source.product_id),
    }

    body = admin.get(LEDGER, query).json()
    assert [row["unclosed"] for row in body["data"]] == [6]
    assert [total["unclosed"] for total in body["meta"]["summary"]["totals"]] == [6]
    by_product = admin.get(LEDGER, {"start": query["start"], "end": query["end"]}).json()
    assert by_product["data"][0]["unclosed"] == 6

    assert close_stock_batches() == 1
    body = admin.get(LEDGER, query).json()
    assert [row["unclosed"] for row in body["data"]] == [0]


def test_unclosed_counts_only_batches_that_close_within_the_period(admin, stock):
    source, today = stock["source"], stock["today"]
    tomorrow = today + timedelta(days=1)
    # Cancelled today but received tomorrow: it leaves the ledger tomorrow, not today.
    source.stock_batches.create(
        start_date=tomorrow, end_date=tomorrow, quantity_units=10, cancelled_at=timezone.now()
    )

    def unclosed(end):
        body = admin.get(
            LEDGER,
            {
                "start": today.isoformat(),
                "end": end.isoformat(),
                "group": "farm",
                "product_id": str(source.product_id),
            },
        ).json()
        return [(row["closing"], row["unclosed"]) for row in body["data"]]

    assert unclosed(today) == [(5, 0)]
    assert unclosed(tomorrow) == [(15, 10)]


def test_unclosed_leaves_alone_a_period_that_ended_before_the_batch_closed(admin, stock):
    source, today = stock["source"], stock["today"]
    yesterday = today - timedelta(days=1)
    before = today - timedelta(days=2)
    # Its last selling day is yesterday, and the stock leaves the ledger on that day.
    source.stock_batches.create(start_date=before, end_date=yesterday, quantity_units=6)

    def unclosed(end):
        body = admin.get(
            LEDGER,
            {
                "start": before.isoformat(),
                "end": end.isoformat(),
                "group": "farm",
                "product_id": str(source.product_id),
            },
        ).json()
        return [row["unclosed"] for row in body["data"]]

    # A period that ended before that day does not wait for it; one that includes it does.
    assert unclosed(before) == [0]
    assert unclosed(yesterday) == [6]


def test_expired_stock_leaves_the_ledger_on_the_last_day_of_its_batch(admin, stock):
    source, today = stock["source"], stock["today"]
    start, end = today - timedelta(days=9), today - timedelta(days=3)
    after = end + timedelta(days=1)

    def numbers(first, last):
        body = admin.get(
            LEDGER,
            {
                "start": first.isoformat(),
                "end": last.isoformat(),
                "group": "farm",
                "product_id": str(source.product_id),
            },
        ).json()
        totals = body["meta"]["summary"]["totals"][0]
        return {key: totals[key] for key in ("opening", "received", "expired", "closing")}

    before = numbers(start, end), numbers(after, today)
    source.stock_batches.create(start_date=start, end_date=end, quantity_units=6)
    assert close_stock_batches() >= 1
    week, next_week = numbers(start, end), numbers(after, today)

    # The week of the batch books its loss and ends without the stock; the next one never sees it.
    assert week["received"] - before[0]["received"] == 6
    assert week["expired"] - before[0]["expired"] == 6
    assert week["closing"] == before[0]["closing"]
    assert next_week == before[1]
    history = admin.get(
        HISTORY,
        {
            "start": after.isoformat(),
            "end": today.isoformat(),
            "product_id": str(source.product_id),
            "type": "expired",
        },
    ).json()
    assert all(entry["batch"]["end_date"] != end.isoformat() for entry in history["data"])


def test_migration_moves_expired_write_offs_to_the_last_day_and_back(admin, stock):
    from django.apps import apps

    source = stock["source"]
    end = stock["today"] - timedelta(days=4)
    batch = source.stock_batches.create(
        start_date=end - timedelta(days=2), end_date=end, quantity_units=6
    )

    def write_off(kind, day):
        return FarmStockWriteOff.objects.create(
            batch=batch, kind=kind, quantity=1, effective_date=day, idempotency_key=uuid.uuid4()
        )

    old = write_off("expired", end + timedelta(days=1))
    late = write_off("expired", end + timedelta(days=3))
    cancelled = write_off("cancelled", end + timedelta(days=1))

    migration = importlib.import_module("farms.migrations.0013_expired_write_off_on_last_day")
    migration.to_last_day(apps, None)
    dates = lambda: [  # noqa: E731
        FarmStockWriteOff.objects.get(pk=row.pk).effective_date for row in (old, late, cancelled)
    ]
    assert dates() == [end, end + timedelta(days=3), end + timedelta(days=1)]
    migration.to_next_day(apps, None)
    assert dates() == [end + timedelta(days=1), end + timedelta(days=3), end + timedelta(days=1)]


def test_unclosed_leaves_out_units_returned_after_the_closing_day(
    admin, store_product, payment_settings
):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    order = _checkout(store_product, quantity=10)
    _approve(admin, order, batch)
    end = _expire(batch, days_ago=2)
    StoreStockMovement.objects.filter(batch=batch, kind="sale").update(
        created_at=timezone.make_aware(datetime.combine(end, time(12)))
    )
    # Sold out when it closed; the order is cancelled today, before the closing run.
    response = admin.post(
        f"/api/v1/admin/store-orders/{order.pk}/cancel",
        {"idempotency_key": str(uuid.uuid4()), "reason": "Khách hủy"},
        format="json",
    )
    assert response.status_code == 200, response.json()

    def numbers(last):
        query = {"start": end.isoformat(), "end": last.isoformat()}
        row = admin.get(LEDGER, query).json()["data"][0]
        return row["closing"], row["unclosed"]

    # The closing run writes the 10 off today, so the closing day's period is final.
    assert numbers(end + timedelta(days=1)) == (0, 0)
    assert numbers(timezone.localdate()) == (10, 10)


def test_product_header_and_farm_picker_count_holds_not_placed_at_a_farm(
    admin, store_product, payment_settings
):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    order = _checkout(store_product, quantity=4)
    # An older hold that was never placed at a Farm.
    order.lines.get().stock_reservations.update(farm=None)
    other = Farm.objects.create(name_vi="Trại B", name_en="Farm B", location_vi="", location_en="")
    other.products.create(product=store_product).stock_batches.create(
        start_date=batch.start_date, end_date=batch.end_date, quantity_units=3
    )
    day = timezone.localdate().isoformat()
    query = {"start": day, "end": day, "group": "farm", "product_id": str(store_product.pk)}
    body = admin.get(LEDGER, {**query, "farm_id": str(batch.farm_product.farm_id)}).json()

    summary = body["meta"]["summary"]
    # 13 units at two Farms, 4 of them held: the whole product, not the narrowed rows.
    assert summary["stock"] == {"reserved": 4, "sellable": 9}
    assert {farm["name_en"]: farm["stock"] for farm in summary["farms"]} == {
        batch.farm_product.farm.name_en: 10,
        "Farm B": 3,
    }


def test_ledger_keeps_units_apart_that_differ_only_by_accent_or_case(admin, stock):
    # MySQL's default collation compares "Gói" and "goi" as equal.
    old = stock["old"]
    FarmProductStockBatch.objects.filter(pk=old.pk).update(
        unit_label_vi_snapshot="goi", unit_label_en_snapshot="Pack"
    )
    current = FarmProductStockBatch.objects.get(pk=stock["batch"].pk)
    today = stock["today"]
    query = {
        "start": (today - timedelta(days=10)).isoformat(),
        "end": today.isoformat(),
        "group": "farm",
        "product_id": str(stock["source"].product_id),
    }
    body = admin.get(LEDGER, query).json()
    for sort in ("name_asc", "name_desc"):
        rows = admin.get(LEDGER, {**query, "sort": sort}).json()["data"]
        assert [row["received"] for row in rows] == [10, 5]

    labels = {
        (row["unit"]["unit_label_vi"], row["unit"]["unit_label_en"]): row["received"]
        for row in body["data"]
    }
    assert labels == {
        (current.unit_label_vi_snapshot, current.unit_label_en_snapshot): 10,
        ("goi", "Pack"): 5,
    }


@pytest.mark.django_db(transaction=True)
def test_reports_read_on_one_snapshot(admin, stock, monkeypatch):
    # Outside one transaction, a batch deleted between reading a History page and
    # reading its batches was a KeyError, and ledger totals could mix two moments.
    from farms import ledger, ledger_views

    seen = []

    class Products:
        # The view's own product read (404 and sale mode) is in the snapshot too.
        class objects:
            @staticmethod
            def filter(**kwargs):
                seen.append(ledger.connection.in_atomic_block)
                return ledger_views.Product.__wrapped__.objects.filter(**kwargs)

    Products.__wrapped__ = ledger_views.Product
    monkeypatch.setattr(ledger_views, "Product", Products)
    for name in ("_history_page", "_reserved_and_sellable"):
        real = getattr(ledger, name)

        def spy(*args, real=real, **kwargs):
            seen.append(ledger.connection.in_atomic_block)
            return real(*args, **kwargs)

        monkeypatch.setattr(ledger, name, spy)
    day = stock["today"].isoformat()
    with CaptureQueriesContext(ledger.connection) as queries:
        assert admin.get(HISTORY).status_code == 200
        assert admin.get(LEDGER, {"start": day, "end": day}).status_code == 200
        product = str(stock["source"].product_id)
        query = {"start": day, "end": day, "group": "farm", "product_id": product}
        assert admin.get(LEDGER, query).status_code == 200
    assert seen == [True] * 4
    snapshots = [q for q in queries if "REPEATABLE READ" in q["sql"]]
    assert len(snapshots) == (3 if ledger.connection.vendor == "mysql" else 0)


def test_readd_keeps_the_removal_day_of_the_earlier_supply(admin, store_product, active_user):
    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    removed = remove_source(
        farm_id=batch.farm_product.farm_id,
        product_id=store_product.pk,
        expected_link_id=batch.farm_product_id,
        expected_version=batch.farm_product.version,
        actor=active_user,
    )
    removal_day = timezone.localdate(removed.removed_at)
    readd_source(
        farm_id=removed.farm_id,
        product_id=store_product.pk,
        expected_link_id=removed.pk,
        expected_version=removed.version,
        actor=active_user,
    )
    batch = FarmProductStockBatch.objects.select_related("farm_product").get(pk=batch.pk)
    assert batch.retired_at == removed.removed_at
    # Still on sale when the supply was removed: cancelled then, and after it would expire.
    after_end = batch.end_date + timedelta(days=3)
    assert stock_batch_status(batch, today=after_end) == "cancelled"
    now = timezone.make_aware(datetime.combine(after_end, time(9)))
    assert close_stock_batches(now=now) == 1
    write_off = FarmStockWriteOff.objects.get(batch=batch)
    assert (write_off.kind, write_off.effective_date) == ("cancelled", removal_day)


def test_migration_dates_earlier_supplies_from_the_removal_audit(store_product):
    from django.apps import apps

    from content.models import ContentAuditLog

    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    source = batch.farm_product
    removed_at = timezone.now() - timedelta(days=2)
    for generation, created_at in ((1, removed_at - timedelta(days=30)), (1, removed_at)):
        log = ContentAuditLog.objects.create(
            action="farm.product.remove",
            entity_type="farmproduct",
            entity_id=str(source.pk),
            context={"supply_generation": generation},
        )
        ContentAuditLog.objects.filter(pk=log.pk).update(created_at=created_at)
    source.supply_generation = 2
    source.save(update_fields=["supply_generation"])
    current = source.stock_batches.create(
        supply_generation=2,
        start_date=batch.start_date,
        end_date=batch.end_date,
        quantity_units=3,
    )

    migration = importlib.import_module("farms.migrations.0012_stock_batch_retired_at")
    migration.record_removal_days(apps, None)

    assert FarmProductStockBatch.objects.get(pk=batch.pk).retired_at == removed_at
    assert FarmProductStockBatch.objects.get(pk=current.pk).retired_at is None


def test_migration_reads_the_0006_backfill_and_skips_odd_audit_contexts(store_product):
    from django.apps import apps

    from content.models import ContentAuditLog

    batch = FarmProductStockBatch.objects.get(farm_product__product=store_product)
    source = batch.farm_product
    classified_at = timezone.now() - timedelta(days=6)
    # Migration 0006 dated a disabled source; it was re-added later by the old service.
    ContentAuditLog.objects.create(
        action="farm.product.lifecycle_backfill",
        entity_type="farmproduct",
        entity_id=str(source.pk),
        context={"supply_generation": 1, "classified_at": classified_at.isoformat()},
    )
    for context in ([1], "removed", {"supply_generation": True}):
        ContentAuditLog.objects.create(
            action="farm.product.remove",
            entity_type="farmproduct",
            entity_id=str(source.pk),
            context=context,
        )
    source.supply_generation = 2
    source.save(update_fields=["supply_generation"])

    migration = importlib.import_module("farms.migrations.0012_stock_batch_retired_at")
    migration.record_removal_days(apps, None)

    assert FarmProductStockBatch.objects.get(pk=batch.pk).retired_at == classified_at
