from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import StoreOrder, StoreReturnRequest
from commerce.store_orders import VIETNAM, cancel_store_order
from content.models import AdminCreationReceipt
from farms.models import FarmProductStockBatch, FarmSupplyRequest
from identity.models import AccountStatus
from memberships.csa_rounds import process_round
from memberships.models import CSAPurchasePayment, CSARound, CSARoundConfiguration, Membership
from memberships.payments import confirm_csa_payment, reject_csa_payment
from memberships.purchases import approve_csa_purchase_request
from memberships.services import assign_membership_with_contract, revoke_membership
from tests import test_csa_payments
from tests.admin_user_helpers import ORDERS, USERS, order_row, user_row
from tests.admin_user_helpers import cms as cms
from tests.admin_user_helpers import member_row as member_row
from tests.csa_helpers import create_csa_user
from tests.test_csa_payments import payment_test_environment as payment_test_environment
from tests.test_csa_payments import purchase_request as purchase_request
from tests.test_csa_payments import reported_request as reported_request
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save
from tests.test_csa_store_flow_fixes import expire_reselection
from tests.test_farm_stock_ledger import LEDGER
from tests.test_farm_stock_write_offs import _checkout
from tests.test_single_farm_inventory import supply
from tests.test_store_orders import guest_payload, make_store_product
from tests.test_store_orders import store_product as store_product
from tests.test_store_workflow import confirm, prepare, record_payment
from tests.test_weight_farms import V2

pytestmark = pytest.mark.django_db
installment_catalog = test_csa_payments.catalog
URL = "/api/v1/admin/dashboard"
DAY = timedelta(days=1)


@pytest.fixture
def as_of():
    return timezone.localdate()


def dashboard(client, query=""):
    response = client.get(URL + query)
    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "private, no-store"
    assert set(response.json()) == {"data"}
    return response.json()["data"]


def read_only_dashboard(cms):
    with CaptureQueriesContext(connection) as queries:
        data = dashboard(cms)
    assert not any(
        q["sql"].upper().startswith(("INSERT", "UPDATE", "DELETE"))
        or "FOR UPDATE" in q["sql"].upper()
        for q in queries
    )
    return data, len(queries)


def test_dashboard_permissions_and_no_store(cms, active_user, access_token):
    anonymous = APIClient().get(URL)
    assert anonymous.status_code == 401
    assert anonymous["Cache-Control"] == "private, no-store"
    access_token.scope = "content:manage"
    access_token.save()
    data = dashboard(cms)
    assert set(data) == {"as_of", "today", "orders", "receipts", "users", "stock", "csa"}
    assert data["users"] == {"total": 1}
    assert data["stock"] == {"pending_supply_requests": 0, "out_of_stock_products": []}
    assert data["csa"] == dict(
        active=0, scheduled=0, frozen=0, purchase_pending_approval=0, rounds=[]
    )
    assert data["receipts"]["today_total_vnd"] == "0"
    for secret in (active_user.email, active_user.name, access_token.token, str(active_user.pk)):
        assert secret not in str(data)
    for query in ("locale=fr", "locale=", "locale=en&locale=vi", "page=1", "format=json"):
        response = cms.get(f"{URL}?{query}")
        assert response.status_code == 400
        assert response["Cache-Control"] == "private, no-store"
    assert cms.get(URL + "?locale=en&locale=en").json() == {
        "locale": "Provide this parameter once."
    }
    for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        assert cms.generic(method, URL).status_code == 405
    assert cms.get(URL + "/extra").status_code == 404
    assert cms.get(URL + "/").status_code == 404
    access_token.scope = "profile email"
    access_token.save()
    assert cms.get(URL).status_code == 403
    access_token.scope = "content:manage"
    access_token.save()
    active_user.groups.clear()
    assert cms.get(URL).status_code == 403


def test_order_counts_match_admin_filters(cms, active_user, as_of):
    for _ in range(31):
        order_row(active_user, delivery_date=as_of)
    for status in ("preparing", "pending_delivery", "shipping", "delivered", "cancelled"):
        order_row(active_user, status=status, delivery_date=as_of - DAY)
    order_row(active_user, status="delivered", payment_status="not_required")
    order_row(
        active_user,
        deleted_at=timezone.now(),
        status="cancelled",
        payment_method="cash",
        payment_received_at=timezone.now(),
        payment_status="refunded",
    )
    assert dashboard(cms)["receipts"]["today_total_vnd"] == "0"
    counts = dashboard(cms)["orders"]
    assert counts == dict(
        today_count=37,
        pending_review=31,
        preparing=1,
        pending_delivery=1,
        shipping=1,
        delivered_unconfirmed=1,
        overdue=3,
    )
    for key, value in counts.items():
        if key == "today_count":
            continue
        query = {
            "delivered_unconfirmed": {"status": "delivered", "payment_status": "unconfirmed"},
            "overdue": {"overdue": "true"},
        }.get(key, {"status": key})
        assert cms.get(ORDERS, query).json()["meta"]["total"] == value


def test_delivery_cutoff_uses_vietnam_midnight(cms, active_user, access_token, monkeypatch):
    midnight = datetime(2026, 12, 13, tzinfo=VIETNAM)
    delivery = midnight.date() - DAY
    access_token.expires = midnight + DAY
    access_token.save()
    due = order_row(active_user, delivery_date=delivery)
    order_row(active_user, delivery_date=None)
    order_row(active_user, delivery_date=delivery + DAY)
    order_row(active_user, delivery_date=delivery + 2 * DAY)
    for instant, expected in [
        (midnight - timedelta(microseconds=1), []),
        (midnight, [str(due.pk)]),
    ]:
        monkeypatch.setattr(timezone, "now", lambda instant=instant: instant.astimezone(UTC))
        orders = dashboard(cms)["orders"]
        page = cms.get(ORDERS, {"overdue": "true"}).json()
        assert [row["id"] for row in page["data"]] == expected
        assert orders["overdue"] == page["meta"]["total"] == len(expected)


def test_locked_csa_order_still_needs_delivery(context, monkeypatch, cms, access_token):
    selection = save(context)
    round_ = context[3]
    process_round(round_.pk, now=round_.closes_at)
    selection.refresh_from_db()
    now = datetime.combine(round_.delivery_date + DAY, datetime.min.time(), VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: now)
    access_token.expires = now + DAY
    access_token.save()
    counts = dashboard(cms)["orders"]
    assert counts["pending_review"] == counts["overdue"] == 1
    page = cms.get(ORDERS, {"overdue": "true"}).json()
    assert [row["id"] for row in page["data"]] == [str(selection.order_id)]
    assert page["data"][0]["is_overdue"] is True


def test_expired_reselection_is_read_only(context, monkeypatch, cms, access_token):
    selection = expire_reselection(context, monkeypatch)
    access_token.expires = timezone.now() + DAY
    access_token.save()
    deadline = selection.reopen_until
    monkeypatch.setattr(timezone, "now", lambda: deadline - timedelta(microseconds=1))
    assert dashboard(cms)["orders"]["pending_review"] == 1
    monkeypatch.setattr(timezone, "now", lambda: deadline)
    data = dashboard(cms)
    assert data["orders"]["pending_review"] == data["orders"]["overdue"] == 0
    assert data["receipts"]["today_total_vnd"] == "0"
    selection.refresh_from_db()
    assert selection.state == "reselecting"
    assert selection.order.status == "pending_review"
    assert cms.get(ORDERS, {"status": "pending_review"}).json()["meta"]["total"] == 0


@pytest.mark.parametrize("read_first", ["dashboard", "overdue", "detail"])
def test_unreconciled_reselection_after_delivery(
    context, monkeypatch, cms, access_token, read_first
):
    selection = expire_reselection(context, monkeypatch)
    order = selection.order
    midnight = datetime.combine(order.delivery_date + DAY, datetime.min.time(), VIETNAM)
    monkeypatch.setattr(timezone, "now", lambda: midnight.astimezone(UTC))
    access_token.expires = midnight + DAY
    access_token.save()
    assert order.status == "pending_review"
    assert selection.reopen_until < midnight
    if read_first == "dashboard":
        data, _ = read_only_dashboard(cms)
        counts = data["orders"]
        selection.refresh_from_db()
        assert selection.state == "reselecting"
        assert selection.order.status == "pending_review"
        assert counts["pending_review"] == counts["overdue"] == 0
        prefill = cms.get(f"{ORDERS}/{order.pk}", {"prefill": "1"}).json()["data"]
        assert not prefill["is_overdue"]
        selection.refresh_from_db()
        assert selection.state == "reselecting"
    if read_first != "detail":
        page = cms.get(ORDERS, {"overdue": "true"}).json()
        assert page["meta"]["total"] == 0
        assert page["data"] == []
    detail = cms.get(f"{ORDERS}/{order.pk}").json()["data"]
    assert detail["status"] == "cancelled"
    assert not detail["is_overdue"]
    assert dashboard(cms)["orders"]["overdue"] == 0
    assert cms.get(ORDERS, {"overdue": "true"}).json()["data"] == []


def test_today_uses_placed_at_and_vietnam_boundaries(monkeypatch, cms, active_user, access_token):
    now = datetime(2026, 12, 12, 17, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    access_token.expires = now + DAY
    access_token.save()
    key = uuid4()
    receipt = AdminCreationReceipt.objects.create(
        actor=active_user, action="create_store_order", key=key, request_fingerprint=key.hex
    )
    order_row(
        active_user,
        status="delivered",
        admin_initial_status="delivered",
        admin_creation_receipt=receipt,
        placed_at=now - DAY,
    )
    order_row(active_user, placed_at=now - timedelta(microseconds=1))
    order_row(active_user, placed_at=now, status="cancelled")
    order_row(active_user, placed_at=now + DAY)
    data = dashboard(cms)
    assert (data["today"], data["as_of"]) == ("2026-12-13", "2026-12-13T00:00:00+07:00")
    assert data["orders"]["today_count"] == 1


@pytest.fixture
def catalog(installment_catalog):
    package, option, plan = installment_catalog
    plan.installments.filter(sequence=1).update(amount=300000)
    plan.total_amount = 3300001
    plan.save()
    return package, option, plan


def test_confirmed_receipts_seven_days(
    cms, active_user, member_row, csa_terms_documents, reported_request
):
    queue = "/api/v1/admin/csa-purchase-requests?status=payment_confirmed"
    assert (
        dashboard(cms)["csa"]["purchase_pending_approval"]
        == cms.get(queue).json()["meta"]["total"]
        == 1
    )
    assert dashboard(cms)["receipts"]["today_total_vnd"] == "0"
    today = timezone.localdate()
    start = datetime.combine(today, datetime.min.time(), VIETNAM)
    approve_csa_purchase_request(
        request_id=reported_request.pk, start_date=today, actor=active_user
    )
    for amount, at in [(200000, start), (37, start - DAY), (55, start + DAY)]:
        member = member_row(user_row(name="Member"))
        CSAPurchasePayment.objects.create(
            membership=member,
            installment_sequence=1,
            amount_due=amount,
            amount_paid=amount,
            cycle_count=1,
            status="confirmed",
            confirmed_at=at,
            confirmed_by=active_user,
        )
    product = make_store_product(price=30000)

    def checkout(quantity, available):
        body = guest_payload(product, quantity=quantity, expected_available=available)
        body["lines"][0]["expected_unit_price_vnd"] = 30000
        body["expected_total_vnd"] = quantity * 30000 + 30000
        response = APIClient().post("/api/v1/public/store-checkouts", body, format="json")
        assert response.status_code == 201, response.json()
        return StoreOrder.objects.get(pk=response.json()["data"]["id"])

    order = checkout(4, 10)
    confirm(order, active_user)
    prepared = prepare(order, active_user, quantity=3)
    assert (prepared.ordered_total_vnd, prepared.total_vnd) == (150000, 120000)
    record_payment(prepared, active_user, method="bank_transfer")
    other = checkout(2, 7)
    confirm(other, active_user)
    record_payment(prepare(other, active_user), active_user)
    cancel_store_order(
        order_id=other.pk,
        actor=active_user,
        idempotency_key=uuid4(),
        reason="Refund",
        refund_confirmed=True,
    )
    StoreOrder.objects.filter(pk=other.pk).update(payment_received_at=start - 3 * DAY)
    data = dashboard(cms)
    assert data["csa"]["purchase_pending_approval"] == 0
    assert data["receipts"] == {
        "today_total_vnd": "590000",
        "days": [
            {
                "date": (today - i * DAY).isoformat(),
                "store_vnd": {3: "60000", 0: "90000"}.get(i, "0"),
                "csa_vnd": {1: "37", 0: "500000"}.get(i, "0"),
                # Paid three days ago, cancelled today: refunded today, without shipping.
                "store_refund_vnd": {0: "60000"}.get(i, "0"),
            }
            for i in reversed(range(7))
        ],
    }

    for _ in range(2):
        confirm_csa_payment(
            request_id=reported_request.pk,
            installment_sequence=2,
            amount_paid=3000001,
            actor=active_user,
        )
    receipts = dashboard(cms)["receipts"]
    assert receipts["days"][-1]["csa_vnd"] == "3500001"
    assert receipts["today_total_vnd"] == "3590001"


@pytest.mark.parametrize("manual", [True, False])
def test_legacy_contract_without_first_payment_is_unavailable(
    cms, active_user, catalog, csa_terms_documents, reported_request, manual
):
    if manual:
        package, option, _ = catalog
        user = create_csa_user(name="Walk-in", phone="0901234567", address="Store")
        member = assign_membership_with_contract(
            user_id=user.pk,
            package_id=package.pk,
            price_option_id=option.pk,
            farmbrite_order_reference="WALK-IN",
            actor=active_user,
        )
        payments = member.manual_payments
        expected = "6000000"
    else:
        item, _ = approve_csa_purchase_request(
            request_id=reported_request.pk, start_date=timezone.localdate(), actor=active_user
        )
        payments = item.payments
        expected = "300000"
    assert dashboard(cms)["receipts"]["today_total_vnd"] == expected
    # The pre-0021 contract path did not materialize payment schedules.
    payments.all().delete()
    assert dashboard(cms)["receipts"] is None
    assert not payments.exists()


def test_legacy_receipt_evidence(cms, active_user):
    start = datetime.combine(timezone.localdate(), datetime.min.time(), VIETNAM)
    for at in (start - 6 * DAY, start - 6 * DAY - timedelta(microseconds=1), start + DAY):
        order = order_row(
            active_user,
            status="completed",
            payment_status="received",
            payment_method="cash",
            payment_received_at=at,
        )
        amount = 9007199254740993
        StoreOrder.objects.filter(pk=order.pk).update(
            total_vnd=amount,
            subtotal_vnd=amount,
            ordered_total_vnd=amount,
            ordered_subtotal_vnd=amount,
        )
    receipts = dashboard(cms)["receipts"]
    assert receipts["days"][0]["store_vnd"] == "9007199254740993"
    assert receipts["today_total_vnd"] == "0"
    order_row(active_user, payment_received_at=start)
    assert dashboard(cms)["receipts"] is None


def test_csa_customer_counts_match_representative_filter(cms, member_row, active_user):
    member_row(active_user)
    member_row(active_user, status="scheduled", start=20, end=50)
    member_row(user_row(name="Member"), status="scheduled", start=1)
    member_row(user_row(name="Member"), status="active", end=0, extension=0)
    rollover = user_row(name="Member")
    member_row(rollover, status="ended", end=0)
    member_row(rollover, status="scheduled", start=0)
    member_row(user_row(name="Member"), status="revoked")
    member_row(user_row(name="Member"), end=0)
    before = list(Membership.objects.order_by("pk").values())
    counts = dashboard(cms)["csa"]
    for key, want in {"active": 2, "scheduled": 1, "frozen": 1}.items():
        query = {"include_csa": "true", "has_csa_membership": "true", "csa_status": key}
        assert counts[key] == cms.get(USERS, query).json()["meta"]["total"] == want
    assert list(Membership.objects.order_by("pk").values()) == before


def test_total_users_matches_unfiltered_admin_list(cms):
    for status in AccountStatus:
        user_row(name="Member", status=status, is_active=status == "active")
    assert dashboard(cms)["users"] == {"total": 5}
    assert cms.get(USERS).json()["meta"]["total"] == 5


def test_round_occurrences_are_bounded_and_current(cms, monkeypatch):
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    base = dict(
        name="Round",
        opens_at=now,
        closes_at=now + DAY,
        delivery_date=timezone.localdate() + 3 * DAY,
    )
    config = CSARoundConfiguration.objects.create(**base)

    def occurrence(i, **fields):
        return CSARound.objects.create(
            configuration=config,
            sequence=i,
            recurrence_week=i,
            **{**base, "published_at": now, **fields},
        )

    occurrence(1, published_at=None)
    occurrence(2, cancelled_at=now)
    occurrence(3, opens_at=now - DAY, closes_at=now)
    first = occurrence(4)
    later = sorted(
        [occurrence(i, opens_at=now + timedelta(hours=1)) for i in range(5, 8)], key=lambda r: r.pk
    )
    rows = dashboard(cms)["csa"]["rounds"]
    assert [r["id"] for r in rows] == [str(r.pk) for r in [first, *later[:2]]]
    assert [r["status"] for r in rows] == ["open", "scheduled", "scheduled"]
    assert all(r["progress"] is None for r in rows)
    assert datetime.fromisoformat(rows[0]["opens_at"]) == now
    assert CSARound.objects.count() == 7


def test_stock_attention_uses_sellable_current_capacity(cms, store_product, active_user):
    today = timezone.localdate()
    batch = FarmProductStockBatch.objects.get()
    FarmSupplyRequest.objects.create(
        farm=batch.farm_product.farm,
        code="A",
        start_date=today,
        end_date=today,
        submission_key=uuid4(),
    )
    FarmSupplyRequest.objects.create(
        farm=batch.farm_product.farm,
        code="B",
        start_date=today,
        end_date=today,
        status="approved",
        processed_at=timezone.now(),
        decision_key=uuid4(),
        submission_key=uuid4(),
    )
    assert cms.get("/api/v1/admin/farm-supply-requests?status=pending").json()["meta"]["total"] == 1
    assert dashboard(cms)["stock"] == {"pending_supply_requests": 1, "out_of_stock_products": []}
    order = _checkout(store_product, quantity=10)
    expected = [
        {
            "product_id": str(store_product.pk),
            "name": "Tomato",
            "unit_label": "kg",
            "sale_mode": "unit",
            "sellable": 0,
        }
    ]
    assert dashboard(cms, "?locale=en")["stock"]["out_of_stock_products"] == expected
    assert order.status == "pending_review"
    confirm(order, active_user)
    prepare(order, active_user)
    assert dashboard(cms, "?locale=en")["stock"]["out_of_stock_products"] == expected
    store_product.status = "discontinued"
    store_product.is_active = store_product.is_published = False
    store_product.save()
    draft = make_store_product(slug="draft", quantity=None)
    draft.status = "draft"
    draft.is_published = False
    draft.save()
    assert dashboard(cms)["stock"]["out_of_stock_products"] == []
    empty = []
    for slug, offset in [
        ("past", -3),
        ("future", 3),
        ("cancelled", 0),
        ("inactive", 0),
        ("removed", 0),
    ]:
        product = make_store_product(slug=slug)
        source = product.farm_offers.get()
        if offset:
            source.stock_batches.update(
                start_date=today + offset * DAY, end_date=today + offset * DAY
            )
        elif slug == "cancelled":
            source.stock_batches.update(cancelled_at=timezone.now())
        elif slug == "inactive":
            source.farm.is_active = False
            source.farm.save()
        else:
            source.is_active = False
            source.removed_at = timezone.now()
            source.save()
        empty.append(product.pk)
    rows = dashboard(cms)["stock"]["out_of_stock_products"]
    assert [p["product_id"] for p in rows] == [str(pk) for pk in sorted(empty)]
    assert all(p["name"] == "Cà chua" for p in rows)


def test_stock_pages_past_available_products_with_tied_names(cms, monkeypatch, settings):
    monkeypatch.setattr("content.dashboard.PRODUCT_BATCH_SIZE", 2)
    monkeypatch.setattr("content.dashboard.PRODUCT_SCAN_BATCH_SIZE", 2)
    monkeypatch.setattr("content.dashboard.SQLITE_SCAN_BATCH_SIZE", 2)
    products = sorted([make_store_product(slug=f"item{i}") for i in range(5)], key=lambda p: p.pk)
    last = products[-1]
    last.farm_offers.get().stock_batches.update(cancelled_at=timezone.now())
    last.unit_label_en = "box"
    last.save()
    assert dashboard(cms, "?locale=en")["stock"]["out_of_stock_products"] == [
        {
            "product_id": str(last.pk),
            "name": "Tomato",
            "sale_mode": "unit",
            "unit_label": "box",
            "sellable": 0,
        }
    ]
    settings.COMMERCE_WEIGHT_ENABLED = False
    make_store_product(slug="off", sale_mode="weight", min_order_quantity=100, quantity=None)
    assert [p["product_id"] for p in dashboard(cms)["stock"]["out_of_stock_products"]] == [
        str(last.pk)
    ]


def test_dashboard_is_read_only_and_bounded(cms, member_row, settings):
    settings.COMMERCE_WEIGHT_ENABLED = True

    weight = make_store_product(
        slug="weight", sale_mode="weight", min_order_quantity=100, quantity=None
    )
    assert read_only_dashboard(cms)[0]["stock"]["out_of_stock_products"][0]["sale_mode"] == "weight"
    small = read_only_dashboard(cms)[1]
    ids = [weight.pk]
    for i in range(40):
        user = user_row(name="Member")
        member_row(user)
        order_row(user)
        ids.append(make_store_product(slug=f"p{i}", quantity=None).pk)
    data, large = read_only_dashboard(cms)
    assert data["orders"]["today_count"] == data["csa"]["active"] == 40
    assert [p["product_id"] for p in data["stock"]["out_of_stock_products"]] == [
        str(pk) for pk in sorted(ids)[:5]
    ]
    assert small == large <= 18


def test_payment_day_is_independent_of_contract_and_audit_day(
    cms, active_user, csa_terms_documents, reported_request
):
    item, _ = approve_csa_purchase_request(
        request_id=reported_request.pk, start_date=timezone.localdate(), actor=active_user
    )
    item.payments.filter(installment_sequence=1).update(confirmed_at=timezone.now() - DAY)
    receipts = dashboard(cms)["receipts"]
    assert receipts["days"][-2]["csa_vnd"] == "300000"
    assert receipts["today_total_vnd"] == "0"


def test_old_contract_later_receipt_and_missing_evidence(
    cms, active_user, csa_terms_documents, reported_request, monkeypatch, access_token
):
    item, member = approve_csa_purchase_request(
        request_id=reported_request.pk, start_date=timezone.localdate(), actor=active_user
    )
    later = timezone.now() + 10 * DAY
    monkeypatch.setattr(timezone, "now", lambda: later)
    access_token.expires = later + DAY
    access_token.save()
    assert dashboard(cms)["receipts"]["today_total_vnd"] == "0"
    second = confirm_csa_payment(
        request_id=item.pk, installment_sequence=2, amount_paid=3000001, actor=active_user
    )
    revoke_membership(membership_id=member.pk, reason="Closed", actor=active_user)
    assert dashboard(cms)["receipts"]["today_total_vnd"] == "3000001"
    # Simulate an incomplete payment import while retaining the confirmation event.
    second.delete()
    assert dashboard(cms)["receipts"] is None
    assert item.payments.count() == 1


def test_rejected_installment_and_legacy_membership_are_not_receipts(
    cms, active_user, csa_terms_documents, reported_request, member_row
):
    member_row(user_row(name="Legacy"))
    assert dashboard(cms)["receipts"]["today_total_vnd"] == "0"
    item, _ = approve_csa_purchase_request(
        request_id=reported_request.pk, start_date=timezone.localdate(), actor=active_user
    )
    reject_csa_payment(
        request_id=item.pk, installment_sequence=2, reason="Declined", actor=active_user
    )
    assert dashboard(cms)["receipts"]["today_total_vnd"] == "300000"


@pytest.mark.parametrize(("mode", "minimum", "qty"), [("weight", 100, 50), ("unit", None, 1)])
def test_stock_matches_ledger_even_below_purchase_minimum(cms, settings, mode, minimum, qty):
    settings.COMMERCE_WEIGHT_ENABLED = True
    product = make_store_product(sale_mode=mode, min_order_quantity=minimum, quantity=qty)
    other = supply(product, "Second", qty)
    today = timezone.localdate().isoformat()
    query = {"start": today, "end": today, "group": "farm", "product_id": str(product.pk)}

    def assert_stock(expected):
        response = cms.get(LEDGER, query, **V2)
        assert response.status_code == 200, response.content
        assert response.json()["meta"]["summary"]["stock"]["sellable"] == expected
        rows = dashboard(cms)["stock"]["out_of_stock_products"]
        assert [row["product_id"] for row in rows] == ([] if expected else [str(product.pk)])

    assert_stock(2 * qty)
    FarmProductStockBatch.objects.filter(farm_product__farm=other).update(
        cancelled_at=timezone.now()
    )
    assert_stock(qty)
    FarmProductStockBatch.objects.all().update(cancelled_at=timezone.now())
    assert_stock(0)


def test_stock_full_batch_does_not_fetch_an_empty_page(cms, monkeypatch):
    monkeypatch.setattr("content.dashboard.PRODUCT_BATCH_SIZE", 2)

    def read_stock():
        with CaptureQueriesContext(connection) as queries:
            assert dashboard(cms)["stock"]["out_of_stock_products"] == []
        return len(queries)

    make_store_product(slug="first")
    small = read_stock()
    make_store_product(slug="second")
    assert read_stock() == small


def return_row(order, *, refund_vnd, decided_at, status="approved"):
    return StoreReturnRequest.objects.create(
        order=order, reason="Dập", status=status, refund_vnd=refund_vnd, decided_at=decided_at
    )


def test_a_partial_return_counts_only_what_was_refunded(cms, active_user):
    today = datetime.combine(timezone.localdate(), datetime.min.time(), VIETNAM)
    order = order_row(
        active_user,
        status="completed",
        payment_status="received",
        payment_method="cash",
        payment_received_at=today - 3 * DAY,
    )
    return_row(order, refund_vnd=25_000, decided_at=today)
    goods = str(order.total_vnd - order.shipping_fee_vnd)
    days = dashboard(cms)["receipts"]["days"]
    assert (days[3]["store_vnd"], days[3]["store_refund_vnd"]) == (goods, "0")
    assert (days[6]["store_vnd"], days[6]["store_refund_vnd"]) == ("0", "25000")


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_a_pending_or_declined_return_counts_nothing(cms, active_user, status):
    today = datetime.combine(timezone.localdate(), datetime.min.time(), VIETNAM)
    order = order_row(
        active_user,
        status="completed",
        payment_status="received",
        payment_method="cash",
        payment_received_at=today,
    )
    return_row(order, refund_vnd=25_000, decided_at=today, status=status)
    assert dashboard(cms)["receipts"]["days"][6]["store_refund_vnd"] == "0"


def test_approved_return_is_refunded_on_its_approval_day(cms, active_user):
    today = datetime.combine(timezone.localdate(), datetime.min.time(), VIETNAM)
    order = order_row(
        active_user,
        status="returned",
        payment_status="refunded",
        payment_method="cash",
        payment_received_at=today - 3 * DAY,
        returned_at=today,
    )
    StoreOrder.objects.filter(pk=order.pk).update(
        total_vnd=90000,
        subtotal_vnd=60000,
        shipping_fee_vnd=30000,
        ordered_total_vnd=90000,
        ordered_subtotal_vnd=60000,
    )
    return_row(order, refund_vnd=60_000, decided_at=today)
    days = dashboard(cms)["receipts"]["days"]
    assert (days[3]["store_vnd"], days[3]["store_refund_vnd"]) == ("60000", "0")
    assert (days[6]["store_vnd"], days[6]["store_refund_vnd"]) == ("0", "60000")
