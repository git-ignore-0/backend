"""Returning a completed order: the buyer asks, an Admin decides once."""

import json
import struct
import uuid
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import Group
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient, APIRequestFactory

from commerce.coins import coin_balance
from commerce.models import (
    CoinAccount,
    CoinTransaction,
    StoreOrder,
    StoreReturnRequest,
    StoreStockAllocation,
    StoreStockMovement,
)
from commerce.store_orders import (
    VIETNAM,
    StoreOrderError,
    allowed_order_actions,
    delete_store_order,
)
from commerce.store_views import order_payload
from farms.models import FarmProductStockBatch, FarmStockWriteOff
from farms.services import farm_product_removal_blocker
from farms.stock import consumed_by_batch
from identity.models import AccountStatus
from memberships import csa_rounds as service
from memberships.models import MembershipCycleQuota
from referrals.services import assign_referrer, ensure_referral_account, point_balance
from tests.admin_user_helpers import admin_client, second_admin, user_row
from tests.csa_helpers import prepare_csa_user
from tests.db_assertions import rejected_by_check
from tests.test_admin_store_order_creation import create_recorded, recorded_body
from tests.test_admin_store_order_quota import attach_active_membership, body_for, clone_product
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save
from tests.test_store_orders import guest_payload, prepare_over_api
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow import advance, checkout, record_payment
from tests.test_store_workflow_api import act
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db
ORDERS = "/api/v1/admin/store-orders"


@pytest.fixture
def actor(active_user):
    active_user.groups.add(Group.objects.get_or_create(name="website_admin")[0])
    return active_user


def completed(product, actor):
    order, _ = checkout(product)
    record_payment(advance(order, actor, "delivered"), actor)
    return StoreOrder.objects.get(pk=order.pk)


def test_refunded_is_allowed_on_returned_orders(store_product, actor):
    order = completed(store_product, actor)
    StoreOrder.objects.filter(pk=order.pk).update(status="returned", payment_status="refunded")
    rows = StoreOrder.objects.filter(pk=order.pk)
    with rejected_by_check(rows, "store_order_(refunded_cancelled|completed_settled)"):
        rows.update(status="completed")


def test_returned_order_cannot_be_deleted(store_product, actor):
    order = completed(store_product, actor)
    order.status, order.source = "returned", "admin"
    assert "delete" not in allowed_order_actions(order, admin=True)


def test_order_with_a_return_request_cannot_be_deleted(store_product, actor):
    order = completed(store_product, actor)
    StoreReturnRequest.objects.create(order=order, reason="Dập")
    StoreOrder.objects.filter(pk=order.pk).update(
        source="admin",
        admin_initial_status="preparing",
        admin_creation_receipt=creation_receipt(actor),
        payment_status="not_required",
        payment_method="",
        payment_received_at=None,
    )
    order.refresh_from_db()
    assert "delete" not in allowed_order_actions(order, admin=True)
    with pytest.raises(StoreOrderError) as error:
        delete_store_order(order_id=order.pk, actor=actor, idempotency_key=uuid.uuid4())
    assert error.value.code == "store_order_delete_returned"


def creation_receipt(actor):
    from content.models import AdminCreationReceipt

    key = uuid.uuid4()
    return AdminCreationReceipt.objects.create(
        actor=actor, action="create_store_order", key=key, request_fingerprint=key.hex
    )


def test_returned_order_is_not_an_open_order_for_farms(store_product, actor):
    order = completed(store_product, actor)
    source = store_product.farm_offers.get()
    StoreOrder.objects.filter(pk=order.pk).update(status="returned", returned_at=timezone.now())
    blocker = farm_product_removal_blocker(source)
    assert blocker is None or "open_allocations" not in str(blocker)


def buyer_order(product, actor):
    """A completed order belonging to an account that can sign in and ask to return it."""
    buyer = user_row(name="Buyer", status=AccountStatus.ACTIVE)
    order = completed(product, actor)
    StoreOrder.objects.filter(pk=order.pk).update(buyer_user=buyer)
    return StoreOrder.objects.get(pk=order.pk), buyer


def self_client(user):
    client = APIClient()
    client.force_authenticate(user, token=SimpleNamespace(scope="profile email"))
    return client


def photo(name="photo.png", content=None):
    if content is None:
        data = BytesIO()
        Image.new("RGB", (20, 20), "green").save(data, "PNG")
        content = data.getvalue()
    return SimpleUploadedFile(name, content, content_type="image/png")


def send(client, order, *, key=None, reason="Rau bị dập", images=None, lines=None):
    """``lines`` as (order line, quantity) pairs, or the raw text of the field."""
    if isinstance(lines, list):
        lines = json.dumps([{"line_id": str(line.pk), "quantity": count} for line, count in lines])
    return client.post(
        f"/api/v1/store-orders/{order.pk}/return-request",
        {
            "idempotency_key": str(key or uuid.uuid4()),
            "reason": reason,
            "images": [photo()] if images is None else images,
            **({} if lines is None else {"lines": lines}),
        },
        format="multipart",
    )


def error_code(response):
    return response.json()["errors"][0]["code"]


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


def test_the_buyer_asks_to_return_a_completed_order(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    client = self_client(buyer)
    detail = client.get(f"/api/v1/store-orders/{order.pk}").json()["data"]
    assert detail["allowed_actions"] == ["request_return"]
    assert detail["return_request"] is None

    key = uuid.uuid4()
    response = send(client, order, key=key)
    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert (data["status"], data["allowed_actions"]) == ("completed", [])
    assert data["return_request"]["status"] == "pending"
    assert data["return_request"]["reason"] == "Rau bị dập"
    assert data["return_request"]["images"][0]["url"].endswith(".webp")

    assert send(client, order, key=key).status_code == 200
    assert error_code(send(client, order, key=key, reason="Khác")) == "store_idempotency_conflict"
    assert error_code(send(client, order)) == "store_return_exists"
    listed = client.get("/api/v1/store-orders").json()["data"][0]
    assert listed["return_request"]["status"] == "pending"


def test_a_multipart_reason_counts_each_line_break_once(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    reason = "a\n" * 499 + "bc"
    response = send(self_client(buyer), order, reason=reason.replace("\n", "\r\n"))
    assert response.status_code == 200
    assert StoreReturnRequest.objects.get(order=order).reason == reason


def test_the_return_window_closes_48_hours_after_completion(store_product, actor, monkeypatch):
    order, buyer = buyer_order(store_product, actor)
    end = order.payment_received_at + timedelta(hours=48)
    monkeypatch.setattr(timezone, "now", lambda: end - timedelta(seconds=1))
    assert "request_return" in allowed_order_actions(order, admin=False, viewer=buyer)
    monkeypatch.setattr(timezone, "now", lambda: end)
    assert allowed_order_actions(order, admin=False, viewer=buyer) == []
    assert error_code(send(self_client(buyer), order)) == "store_return_window_closed"


def test_only_a_completed_order_of_the_buyer_can_be_returned(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    stranger = user_row(name="Other", status=AccountStatus.ACTIVE)
    assert send(self_client(stranger), order).status_code == 404
    assert send(APIClient(), order).status_code == 401
    StoreOrder.objects.filter(pk=order.pk).update(
        status="delivered",
        payment_status="unconfirmed",
        payment_method="",
        payment_received_at=None,
    )
    assert error_code(send(self_client(buyer), order)) == "store_order_state_conflict"


@pytest.mark.parametrize(
    "images",
    [[], [photo() for _ in range(4)], [photo(content=b"not an image")]],
    ids=["none", "four", "broken"],
)
def test_a_request_needs_one_to_three_pictures(store_product, actor, images):
    order, buyer = buyer_order(store_product, actor)
    for image in images:
        image.seek(0)
    assert send(self_client(buyer), order, images=images).status_code == 400
    assert not StoreReturnRequest.objects.exists()


def two_product_order(product, actor):
    """A completed order of an account: 2 of ``product`` and 3 of another Product."""
    other = clone_product(product)
    payload = guest_payload(product)
    payload["lines"].append({**payload["lines"][0], "product_id": str(other.pk), "quantity": 3})
    payload["expected_total_vnd"] = 5 * 45_000 + 30_000
    payload["delivery_date"] = timezone.localdate(timezone=VIETNAM) + timedelta(days=1)
    response = APIClient().post("/api/v1/public/store-checkouts", payload, format="json")
    assert response.status_code == 201, response.data
    order = StoreOrder.objects.get(pk=response.data["data"]["id"])
    record_payment(advance(order, actor, "delivered"), actor)
    buyer = user_row(name="Buyer", status=AccountStatus.ACTIVE)
    StoreOrder.objects.filter(pk=order.pk).update(buyer_user=buyer)
    order = StoreOrder.objects.get(pk=order.pk)
    return order, buyer, *order.lines.order_by("position")


def test_the_buyer_asks_to_return_some_products(store_product, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    response = send(self_client(buyer), order, lines=[(second, 1)])
    assert response.status_code == 200, response.json()
    (row,) = order.return_request.lines.all()
    assert (row.line, row.requested_quantity, row.approved_quantity) == (second, 1, None)
    data = response.json()["data"]
    assert data["partially_returned"] is False
    assert data["return_request"]["refund_coins"] == "0"
    assert data["return_request"]["lines"] == [
        {
            "line_id": str(second.pk),
            "requested_quantity": 1,
            "approved_quantity": None,
            "refund_vnd": None,
        }
    ]


def remove_line(order, line):
    """As when the Admin takes a product out while preparing."""
    order.lines.filter(pk=line.pk).update(quantity=0, cash_quantity=0, cash_subtotal_vnd=0)


def test_a_request_without_lines_means_the_whole_order(store_product, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    remove_line(order, first)
    assert send(self_client(buyer), order).status_code == 200
    (row,) = order.return_request.lines.all()
    assert (row.line, row.requested_quantity) == (second, 3)


@pytest.mark.parametrize(
    "case", ["other order", "twice", "zero", "too many", "removed", "empty", "text", "not json"]
)
def test_wrong_lines_are_refused(store_product, actor, settings, case):
    order, buyer, first, second = two_product_order(store_product, actor)
    stranger = SimpleNamespace(pk=uuid.uuid4())
    if case == "removed":
        remove_line(order, first)
    lines = {
        "other order": [(stranger, 1)],
        "twice": [(first, 1), (first, 1)],
        "zero": [(first, 0)],
        "too many": [(first, 3)],
        "removed": [(first, 1)],
        "empty": [],
        "text": [(first, "1")],
        "not json": "[{",
    }[case]
    assert send(self_client(buyer), order, lines=lines).status_code == 400
    assert not StoreReturnRequest.objects.exists()
    assert not [path for path in Path(settings.MEDIA_ROOT).rglob("*") if path.is_file()]


def test_an_old_request_without_lines_reads_as_the_whole_order(store_product, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    record = StoreReturnRequest.objects.create(order=order, reason="Dập", requested_by=buyer)

    def read():
        data = self_client(buyer).get(f"/api/v1/store-orders/{order.pk}").json()["data"]
        return [
            (row["line_id"], row["requested_quantity"], row["approved_quantity"], row["refund_vnd"])
            for row in data["return_request"]["lines"]
        ]

    assert read() == [(str(first.pk), 2, None, None), (str(second.pk), 3, None, None)]
    record.status = "approved"
    record.save()
    StoreOrder.objects.filter(pk=order.pk).update(status="returned")
    assert read() == [(str(first.pk), 2, 2, None), (str(second.pk), 3, 3, None)]


def test_the_window_counts_from_the_later_of_delivery_and_payment(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    now = timezone.now()
    order.delivered_at = now - timedelta(days=3)
    order.payment_received_at = now - timedelta(hours=47)
    assert "request_return" in allowed_order_actions(order, admin=False, viewer=buyer)
    order.payment_received_at = now - timedelta(hours=49)
    assert allowed_order_actions(order, admin=False, viewer=buyer) == []
    order.delivered_at, order.payment_received_at = now - timedelta(hours=47), None
    assert "request_return" in allowed_order_actions(order, admin=False, viewer=buyer)


def test_sending_again_with_other_lines_conflicts(store_product, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    client, key = self_client(buyer), uuid.uuid4()
    assert send(client, order, key=key, lines=[(first, 1)]).status_code == 200
    assert send(client, order, key=key, lines=[(first, 1)]).status_code == 200
    response = send(client, order, key=key, lines=[(first, 2)])
    assert error_code(response) == "store_idempotency_conflict"


def preview(admin, order, lines=None):
    """``lines`` as (order line, quantity) pairs; the whole order without them."""
    if lines is None:
        lines = [(line, line.quantity) for line in order.lines.all() if line.quantity]
    return admin.post(
        f"{ORDERS}/{order.pk}/return/preview",
        {"lines": [{"line_id": str(line.pk), "quantity": count} for line, count in lines]},
        format="json",
    )


def approve(admin, order, disposition="restock", *, lines=None, key=None, **body):
    if lines is None:
        lines = [(line, line.quantity) for line in order.lines.all() if line.quantity]
    if "expected_refund_vnd" not in body:
        seen = preview(admin, order, lines).json()
        body["expected_refund_vnd"] = seen["data"]["refund_vnd"] if "data" in seen else "0"
    choice = {"disposition": disposition} if disposition else {}
    return admin.post(
        f"{ORDERS}/{order.pk}/return/approve",
        {
            "idempotency_key": str(key or uuid.uuid4()),
            "lines": [
                {"line_id": str(line.pk), "quantity": count, **choice} for line, count in lines
            ],
            **body,
        },
        format="json",
    )


def reject(admin, order, reason="Không đúng điều kiện"):
    return admin.post(
        f"{ORDERS}/{order.pk}/return/reject",
        {"idempotency_key": str(uuid.uuid4()), "reason": reason},
        format="json",
    )


def asked(product, actor):
    order, buyer = buyer_order(product, actor)
    assert send(self_client(buyer), order).status_code == 200
    return order


def another_admin():
    """The shared ``admin`` client signs in as ``actor``, who may not approve their own order."""
    return admin_client(second_admin())


def remaining(product):
    batch = product.farm_offers.get().stock_batches.get()
    return batch.quantity_units - consumed_by_batch([batch.pk]).get(batch.pk, 0)


def test_the_whole_order_becomes_returned_and_refunded(store_product, admin, actor):
    order = asked(store_product, actor)
    assert remaining(store_product) == 8
    detail = admin.get(f"{ORDERS}/{order.pk}").json()["data"]
    assert detail["allowed_actions"] == ["approve_return", "reject_return", "edit_note"]
    assert "return_preview" not in detail
    seen = preview(admin, order).json()["data"]
    line = order.lines.get()
    assert seen == {
        "refund_vnd": "90000",
        "refund_method": "coins",
        "lines": [
            {
                "line_id": str(line.pk),
                "quantity": 2,
                "refund_vnd": "90000",
                "takes_stock": True,
                "can_restock": True,
                "blocked_reason": None,
            }
        ],
    }

    response = approve(admin, order)
    assert response.status_code == 200, response.json()
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("returned", "refunded")
    assert order.returned_at and order.returned_by == actor
    record = order.return_request
    assert (record.status, record.refund_vnd, record.decided_by) == ("approved", 90_000, actor)
    # Shipping (30,000) stays with the shop.
    assert coin_balance(order.buyer_user) == 90_000
    assert remaining(store_product) == 10
    assert not FarmStockWriteOff.objects.exists()
    data = response.json()["data"]
    assert data["partially_returned"] is False
    assert data["return_request"]["refund_coins"] == "90000"


def test_approving_twice_pays_once(store_product, admin, actor):
    order, key = asked(store_product, actor), uuid.uuid4()
    body = {"key": key, "expected_refund_vnd": "90000"}
    assert approve(admin, order, **body).status_code == 200
    assert approve(admin, order, **body).status_code == 200
    assert error_code(approve(admin, order)) == "store_order_state_conflict"
    assert error_code(reject(admin, order)) == "store_order_state_conflict"
    (coins,) = CoinTransaction.objects.all()
    assert (coins.amount, coins.order, coins.kind) == (90_000, order, "return_refund")
    assert StoreStockMovement.objects.filter(kind="restock").count() == 1


def test_part_of_an_order_pays_coins_and_keeps_it_completed(store_product, admin, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    assert send(self_client(buyer), order, lines=[(second, 1)]).status_code == 200
    response = approve(admin, order, lines=[(second, 1)])
    assert response.status_code == 200, response.json()
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("completed", "received")
    assert order.returned_at
    assert coin_balance(buyer) == 45_000
    assert (remaining(store_product), remaining(second.product)) == (8, 8)
    (row,) = order.return_request.lines.all()
    assert (row.approved_quantity, row.disposition, row.refund_method, row.refund_vnd) == (
        1,
        "restock",
        "coins",
        45_000,
    )
    data = response.json()["data"]
    assert data["partially_returned"] is True
    assert data["allowed_actions"] == ["edit_note"]
    listed = admin.get(ORDERS).json()["data"][0]
    assert listed["partially_returned"] is True
    # A share link or a guest reads that something came back, never the request.
    public = order_payload(StoreOrder.objects.get(), request=APIRequestFactory().get("/"))
    assert public["partially_returned"] is True and "return_request" not in public


def test_the_admin_changes_what_the_buyer_asked(store_product, admin, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    assert send(self_client(buyer), order, lines=[(first, 2)]).status_code == 200
    assert approve(admin, order, lines=[(second, 3)]).status_code == 200
    rows = {row.line_id: row for row in order.return_request.lines.all()}
    kept, added = rows[first.pk], rows[second.pk]
    assert (kept.requested_quantity, kept.approved_quantity, kept.refund_vnd) == (2, 0, 0)
    assert (added.requested_quantity, added.approved_quantity) == (0, 3)
    assert coin_balance(buyer) == 135_000


def test_an_old_request_without_lines_can_be_approved(store_product, admin, actor):
    order, buyer, first, second = two_product_order(store_product, actor)
    StoreReturnRequest.objects.create(order=order, reason="Dập", requested_by=buyer)
    assert approve(admin, order, lines=[(first, 2)]).status_code == 200
    rows = {row.line_id: row for row in order.return_request.lines.all()}
    assert (rows[first.pk].requested_quantity, rows[first.pk].approved_quantity) == (2, 2)
    assert (rows[second.pk].requested_quantity, rows[second.pk].approved_quantity) == (3, 0)


def test_an_outdated_total_is_refused(store_product, admin, actor):
    order = asked(store_product, actor)
    response = approve(admin, order, expected_refund_vnd="89999")
    assert (response.status_code, error_code(response)) == (409, "store_return_refund_changed")
    order.refresh_from_db()
    assert (order.status, order.return_request.status) == ("completed", "pending")
    assert remaining(store_product) == 8
    assert not CoinTransaction.objects.exists()


def test_the_preview_changes_nothing(store_product, admin, actor):
    order, buyer = buyer_order(store_product, actor)
    movements = StoreStockMovement.objects.count()
    assert preview(admin, order).status_code == 200
    assert preview(self_client(buyer), order).status_code == 403
    assert StoreStockMovement.objects.count() == movements
    assert not StoreReturnRequest.objects.exists()
    assert not CoinTransaction.objects.exists()
    line = order.lines.get()
    assert error_code(preview(admin, order, [(line, 3)])) == "store_return_line_invalid"
    assert error_code(preview(admin, order, [])) == "store_return_line_invalid"


def test_discarded_goods_leave_the_batch_as_a_write_off(store_product, admin, actor):
    order = asked(store_product, actor)
    assert approve(admin, order, "discard").status_code == 200
    (row,) = FarmStockWriteOff.objects.all()
    assert (row.kind, row.quantity) == ("damaged", 2)
    assert row.reason == f"Khách trả hàng — {order.reference_code}"
    assert remaining(store_product) == 8


def test_goods_come_back_to_the_last_batch_first(store_product, admin, actor):
    """The order took 1 from one batch, then 1 from another."""
    order = asked(store_product, actor)
    line = order.lines.get()
    early = line.stock_allocations.get()
    StoreStockAllocation.objects.filter(pk=early.pk).update(quantity=1)
    StoreStockMovement.objects.filter(allocation=early).update(quantity=1)
    late_batch = FarmProductStockBatch.objects.create(
        farm_product=store_product.farm_offers.get(),
        start_date=timezone.localdate() - timedelta(days=5),
        end_date=timezone.localdate() - timedelta(days=1),
        quantity_units=10,
    )
    late = StoreStockAllocation.objects.create(line=line, batch=late_batch, quantity=1)

    (row,) = preview(admin, order, [(line, 1)]).json()["data"]["lines"]
    assert (row["can_restock"], row["blocked_reason"]) == (False, "expired")
    response = approve(admin, order, lines=[(line, 1)])
    assert error_code(response) == "store_return_restock_closed_batch"
    order.refresh_from_db()
    assert (order.status, order.return_request.status) == ("completed", "pending")

    assert approve(admin, order, "discard", lines=[(line, 1)]).status_code == 200
    (back,) = StoreStockMovement.objects.filter(kind="restock")
    assert (back.allocation, back.quantity) == (late, 1)
    assert FarmStockWriteOff.objects.get().batch == late_batch


def test_every_stocked_product_needs_a_choice(store_product, admin, actor):
    order = asked(store_product, actor)
    response = approve(admin, order, None)
    assert error_code(response) == "store_return_disposition_required"
    assert not CoinTransaction.objects.exists()


def test_an_order_recorded_as_delivered_moves_no_stock(
    store_product, admin, actor, payment_settings
):
    buyer = prepare_csa_user(user_row(name="Buyer", status=AccountStatus.ACTIVE))
    body = recorded_body(store_product, buyer=buyer, quantity=2, status="delivered")
    order = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    record_payment(order, actor)
    movements = StoreStockMovement.objects.count()
    (row,) = preview(admin, order).json()["data"]["lines"]
    assert (row["takes_stock"], row["can_restock"]) == (False, False)
    assert approve(admin, order, None, reason="Khách gọi báo").status_code == 200
    assert StoreStockMovement.objects.count() == movements
    assert coin_balance(buyer) == 80_000


def test_rejection_keeps_the_order_and_moves_nothing(store_product, admin, actor):
    order = asked(store_product, actor)
    assert reject(admin, order).status_code == 200
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("completed", "received")
    record = order.return_request
    assert (record.status, record.rejection_reason) == ("rejected", "Không đúng điều kiện")
    assert remaining(store_product) == 8
    assert error_code(approve(admin, order)) == "store_order_state_conflict"


def test_a_guest_order_is_paid_by_hand(store_product, admin, actor):
    order = completed(store_product, actor)
    assert preview(admin, order).json()["data"]["refund_method"] == "manual"
    assert error_code(approve(admin, order)) == "store_return_reason_required"
    reason = "Khách gọi báo dập"
    response = approve(admin, order, reason=reason)
    assert error_code(response) == "store_refund_confirmation_required"
    assert approve(admin, order, reason=reason, refund_confirmed=True).status_code == 200
    assert order.return_request.lines.get().refund_method == "manual"
    assert not CoinAccount.objects.exists()
    record = StoreReturnRequest.objects.get(order=order)
    assert (record.status, record.requested_by, record.reason) == (
        "approved",
        None,
        "Khách gọi báo dập",
    )
    # A guest never sees the request, only when the order came back.
    order = StoreOrder.objects.get(pk=order.pk)
    public = order_payload(order, request=APIRequestFactory().get("/"))
    assert "return_request" not in public
    assert public["returned_at"] == order.returned_at.isoformat()


def test_the_admin_records_a_return_for_an_account(store_product, admin, actor):
    order, buyer = buyer_order(store_product, actor)
    long_ago = timezone.now() - timedelta(days=10)
    StoreOrder.objects.filter(pk=order.pk).update(
        delivered_at=long_ago, payment_received_at=long_ago
    )
    actions = admin.get(f"{ORDERS}/{order.pk}").json()["data"]["allowed_actions"]
    assert actions == ["approve_return", "edit_note"]
    assert error_code(approve(admin, order)) == "store_return_reason_required"
    assert approve(admin, order, reason="Khách nhắn Zalo").status_code == 200
    assert coin_balance(buyer) == 90_000
    row = order.return_request.lines.get()
    assert (row.requested_quantity, row.approved_quantity) == (0, 2)


@pytest.mark.parametrize("requested", [True, False], ids=["requested", "recorded"])
def test_an_admin_cannot_take_back_their_own_order(store_product, admin, actor, requested):
    order = completed(store_product, actor)
    StoreOrder.objects.filter(pk=order.pk).update(buyer_user=actor)
    order.refresh_from_db()
    if requested:
        assert send(self_client(actor), order).status_code == 200
    reason = {} if requested else {"reason": "Đổi ý"}

    for client, allowed in ((admin, False), (another_admin(), True)):
        shown = client.get(f"{ORDERS}/{order.pk}").json()["data"]["allowed_actions"]
        listed = client.get(ORDERS).json()["data"][0]["allowed_actions"]
        assert ("approve_return" in shown, "approve_return" in listed) == (allowed, allowed)
        # Declining gives the Admin nothing, so it stays open to them.
        assert ("reject_return" in shown) == requested

    for response in (
        preview(admin, order),
        approve(admin, order, expected_refund_vnd="90000", **reason),
    ):
        assert (response.status_code, error_code(response)) == (409, "store_return_own_order")
    order.refresh_from_db()
    assert order.status == "completed"
    assert not CoinTransaction.objects.exists()

    assert approve(another_admin(), order, **reason).status_code == 200
    assert coin_balance(actor) == 90_000


def test_a_request_sent_meanwhile_is_not_overwritten(store_product, admin, actor):
    order = asked(store_product, actor)
    response = approve(admin, order, reason="Khách gọi báo")
    assert (response.status_code, error_code(response)) == (409, "store_return_exists")
    record = StoreReturnRequest.objects.get(order=order)
    assert (record.status, record.reason) == ("pending", "Rau bị dập")
    assert not CoinTransaction.objects.exists()


@pytest.mark.parametrize(
    "shipping,payment,refund,expected",
    [(30_000, "received", 0, "received"), (0, "not_required", 0, "not_required")],
    ids=["shipping-only", "free"],
)
def test_nothing_to_refund_keeps_the_payment_status(
    store_product, admin, actor, shipping, payment, refund, expected
):
    order = completed(store_product, actor)
    StoreOrder.objects.filter(pk=order.pk).update(
        subtotal_vnd=0,
        shipping_fee_vnd=shipping,
        total_vnd=shipping,
        ordered_subtotal_vnd=0,
        ordered_total_vnd=shipping,
        payment_status=payment,
        **({} if shipping else {"payment_method": "", "payment_received_at": None}),
    )
    # As when a discount code covers all the goods.
    order.lines.update(cash_subtotal_vnd=0)
    assert approve(admin, order, reason="Đổi ý").status_code == 200
    order.refresh_from_db()
    assert (order.payment_status, order.return_request.refund_vnd) == (expected, refund)


def test_products_paid_with_points_pay_coins_at_the_sale_price(
    store_product, admin, actor, payment_settings
):
    attach_active_membership(actor, store_product)
    body = body_for(store_product, actor, quantity=2, shipping_fee_vnd="0")
    order = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    assert prepare_over_api(admin, order.pk).status_code == 200
    for step in ("start-delivery", "deliver"):
        assert act(admin, {"id": str(order.pk)}, step).status_code == 200
    spent = MembershipCycleQuota.objects.get().remaining_units
    assert send(self_client(actor), order).status_code == 200
    assert approve(another_admin(), order, "discard").status_code == 200
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("returned", "not_required")
    line = order.lines.get()
    assert (line.quota_quantity, line.cash_quantity) == (2, 0)
    assert coin_balance(actor) == 2 * line.unit_price_vnd_snapshot
    assert MembershipCycleQuota.objects.get().remaining_units == spent


def test_a_csa_round_order_pays_coins_and_keeps_its_points_spent(context, admin):
    selection = save(context)
    service.process_round(context[3].pk, now=context[3].closes_at)
    selection.refresh_from_db()
    order = selection.order
    assert prepare_over_api(admin, order.pk).status_code == 200
    for step in ("start-delivery", "deliver"):
        assert act(admin, {"id": str(order.pk)}, step).status_code == 200
    quota = MembershipCycleQuota.objects.get(cycle__membership=context[2])
    assert send(self_client(context[0]), order).status_code == 200
    assert approve(another_admin(), order, "discard").status_code == 200
    spent = quota.remaining_units
    quota.refresh_from_db()
    assert quota.remaining_units == spent
    selection.refresh_from_db()
    assert selection.state == "delivered" and selection.current_usage is not None
    goods = sum(line.quantity * line.unit_price_vnd_snapshot for line in order.lines.all())
    assert coin_balance(context[0]) == goods > 0


@pytest.mark.parametrize("quantity", [1, 2], ids=["part", "whole"])
def test_a_return_keeps_the_referral_reward(
    store_product, admin, actor, settings, payment_settings, quantity
):
    settings.STORE_REFERRAL_REWARDS_ENABLED = True
    referrer = user_row(name="Referrer", status=AccountStatus.ACTIVE)
    ensure_referral_account(referrer)
    buyer = prepare_csa_user(user_row(name="Referee", status=AccountStatus.ACTIVE))
    assign_referrer(referee=buyer, code=referrer.referral_account.code)
    store_product.retail_price_vnd = 200_000
    store_product.save(update_fields=["retail_price_vnd"])
    body = body_for(store_product, buyer, quantity=2, use_quota=None)
    body["lines"][0]["unit_price_vnd"] = "200000"
    order = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    StoreOrder.objects.filter(pk=order.pk).update(referral_rewards_eligible=True)
    assert prepare_over_api(admin, order.pk).status_code == 200
    for step, extra in (
        ("start-delivery", {}),
        ("deliver", {}),
        ("record-payment", {"payment_method": "cash"}),
    ):
        assert act(admin, {"id": str(order.pk)}, step, **extra).status_code == 200
    assert point_balance(referrer) == 100
    assert send(self_client(buyer), order).status_code == 200
    lines = [(order.lines.get(), quantity)]
    assert approve(admin, order, lines=lines).status_code == 200
    assert point_balance(referrer) == 100


def test_a_broken_picture_leaves_no_files_behind(store_product, actor, settings):
    order, buyer = buyer_order(store_product, actor)
    response = send(self_client(buyer), order, images=[photo(), photo(content=b"broken")])
    assert error_code(response) == "store_return_image_invalid"
    assert not [path for path in Path(settings.MEDIA_ROOT).rglob("*") if path.is_file()]


@pytest.mark.parametrize("failing", ["first picture", "second picture", "database"])
def test_any_failure_leaves_no_files_behind(store_product, actor, settings, monkeypatch, failing):
    order, buyer = buyer_order(store_product, actor)
    wide = BytesIO()
    Image.new("RGB", (1000, 500), "green").save(wide, "JPEG")  # saved as three sizes
    save = default_storage.save
    saved = []

    def save_until_full(name, content):
        if len(saved) == {"first picture": 1, "second picture": 3}.get(failing):
            raise OSError("disk full")
        saved.append(save(name, content))
        return saved[-1]

    def fail(*args, **kwargs):
        raise OSError("database gone")

    monkeypatch.setattr(default_storage, "save", save_until_full)
    if failing == "database":
        monkeypatch.setattr("commerce.store_returns._record_action", fail)
    with pytest.raises(OSError):
        send(self_client(buyer), order, images=[photo(content=wide.getvalue()), photo()])
    assert saved
    assert not [path for path in Path(settings.MEDIA_ROOT).rglob("*") if path.is_file()]


def test_a_phone_picture_keeps_its_orientation(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    data = BytesIO()
    image = Image.new("RGB", (40, 20), "green")
    exif = image.getexif()
    exif[0x0112] = 6  # the camera was held upright: rotate 90 degrees to view
    image.save(data, "JPEG", exif=exif)
    assert (
        send(self_client(buyer), order, images=[photo(content=data.getvalue())]).status_code == 200
    )
    (variant,) = StoreReturnRequest.objects.get().images.get().asset.variants
    assert (variant["width"], variant["height"]) == (20, 40)


def test_a_picture_with_broken_camera_data_is_still_accepted(store_product, actor):
    order, buyer = buyer_order(store_product, actor)
    data = BytesIO()
    # Raw TIFF, as Pillow will not write it: Orientation 6, and a resolution stored as text.
    camera = struct.pack("<2sHIH", b"II", 42, 8, 2)
    camera += struct.pack("<HHIHH", 0x0112, 3, 1, 6, 0)
    camera += struct.pack("<HHI4sI", 0x011A, 2, 4, b"abc", 0)
    Image.new("RGB", (40, 20), "green").save(data, "JPEG", exif=b"Exif\x00\x00" + camera)
    response = send(self_client(buyer), order, images=[photo(content=data.getvalue())])
    assert response.status_code == 200, response.json()
