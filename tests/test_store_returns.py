"""Returning a completed order: the buyer asks, an Admin decides once."""

import struct
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import Group
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient, APIRequestFactory

from commerce.models import (
    StoreOrder,
    StoreReturnRequest,
    StoreStockAllocation,
    StoreStockMovement,
)
from commerce.store_orders import (
    StoreOrderError,
    allowed_order_actions,
    delete_store_order,
)
from commerce.store_returns import approve_store_return
from commerce.store_views import order_payload
from farms.models import FarmStockWriteOff
from farms.services import farm_product_removal_blocker
from farms.stock import consumed_by_batch
from identity.models import AccountStatus
from memberships import csa_rounds as service
from memberships.models import Membership, MembershipCycleQuota
from referrals.services import assign_referrer, ensure_referral_account, point_balance
from tests.admin_user_helpers import user_row
from tests.csa_helpers import prepare_csa_user
from tests.db_assertions import rejected_by_check
from tests.test_admin_store_order_creation import create_recorded
from tests.test_admin_store_order_quota import attach_active_membership, body_for
from tests.test_csa_rounds import context as context
from tests.test_csa_rounds import save
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import prepare_over_api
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


def send(client, order, *, key=None, reason="Rau bị dập", images=None):
    return client.post(
        f"/api/v1/store-orders/{order.pk}/return-request",
        {
            "idempotency_key": str(key or uuid.uuid4()),
            "reason": reason,
            "images": [photo()] if images is None else images,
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


def test_the_return_window_closes_48_hours_after_delivery(store_product, actor, monkeypatch):
    order, buyer = buyer_order(store_product, actor)
    end = order.delivered_at + timedelta(hours=48)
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


def open_allocations(admin, order):
    return admin.get(f"{ORDERS}/{order.pk}").json()["data"]["return_preview"]["allocations"]


def approve(admin, order, disposition="restock", *, key=None, **body):
    rows = [
        {"allocation_id": str(item.pk), "disposition": disposition}
        for item in StoreStockAllocation.objects.filter(line__order_id=order.pk)
    ]
    return admin.post(
        f"{ORDERS}/{order.pk}/return/approve",
        {
            "idempotency_key": str(key or uuid.uuid4()),
            "allocations": rows,
            "refund_confirmed": True,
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


def remaining(product):
    batch = product.farm_offers.get().stock_batches.get()
    return batch.quantity_units - consumed_by_batch([batch.pk]).get(batch.pk, 0)


def test_approval_refunds_the_goods_and_puts_stock_back(store_product, admin, actor):
    order = asked(store_product, actor)
    assert remaining(store_product) == 8
    detail = admin.get(f"{ORDERS}/{order.pk}").json()["data"]
    assert detail["allowed_actions"] == ["approve_return", "reject_return", "edit_note"]
    preview = detail["return_preview"]
    assert (preview["refund_vnd"], preview["referral_points"]) == ("90000", 0)
    assert [item["can_restock"] for item in preview["allocations"]] == [True]

    key = uuid.uuid4()
    response = approve(admin, order, key=key)
    assert response.status_code == 200, response.json()
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("returned", "refunded")
    assert order.returned_at and order.returned_by == actor
    record = order.return_request
    assert (record.status, record.refund_vnd, record.decided_by) == ("approved", 90_000, actor)
    assert remaining(store_product) == 10
    assert not FarmStockWriteOff.objects.exists()

    assert approve(admin, order, key=key).status_code == 200
    assert StoreStockMovement.objects.filter(kind="restock").count() == 1
    assert error_code(approve(admin, order)) == "store_order_state_conflict"
    assert error_code(reject(admin, order)) == "store_order_state_conflict"


def test_discarded_goods_leave_the_batch_as_a_write_off(store_product, admin, actor):
    order = asked(store_product, actor)
    assert approve(admin, order, "discard").status_code == 200
    (row,) = FarmStockWriteOff.objects.all()
    assert (row.kind, row.quantity) == ("damaged", 2)
    assert row.reason == f"Khách trả hàng — {order.reference_code}"
    assert remaining(store_product) == 8


def test_goods_of_a_closed_batch_can_only_be_discarded(store_product, admin, actor):
    order = asked(store_product, actor)
    batches = store_product.farm_offers.get().stock_batches
    batches.update(
        start_date=timezone.localdate() - timedelta(days=5),
        end_date=timezone.localdate() - timedelta(days=1),
    )
    (item,) = open_allocations(admin, order)
    assert (item["can_restock"], item["blocked_reason"]) == (False, "expired")
    assert error_code(approve(admin, order)) == "store_return_restock_closed_batch"
    order.refresh_from_db()
    assert order.status == "completed"
    assert approve(admin, order, "discard").status_code == 200


def test_every_taken_batch_needs_a_choice(store_product, admin, actor):
    order = asked(store_product, actor)
    response = approve(admin, order, allocations=[])
    assert error_code(response) == "store_return_allocation_incomplete"


def test_rejection_keeps_the_order_and_moves_nothing(store_product, admin, actor):
    order = asked(store_product, actor)
    assert reject(admin, order).status_code == 200
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("completed", "received")
    record = order.return_request
    assert (record.status, record.rejection_reason) == ("rejected", "Không đúng điều kiện")
    assert remaining(store_product) == 8
    assert error_code(approve(admin, order)) == "store_order_state_conflict"


def test_the_admin_returns_a_guest_order_without_a_request(store_product, admin, actor):
    order = completed(store_product, actor)
    assert error_code(approve(admin, order)) == "store_return_reason_required"
    assert approve(admin, order, reason="Khách gọi báo dập").status_code == 200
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


def test_an_account_order_waits_for_the_buyer_to_ask(store_product, admin, actor):
    order, _ = buyer_order(store_product, actor)
    assert error_code(approve(admin, order, reason="x")) == "store_order_state_conflict"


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
    assert approve(admin, order, reason="Đổi ý").status_code == 200
    order.refresh_from_db()
    assert (order.payment_status, order.return_request.refund_vnd) == (expected, refund)


def test_points_paid_for_the_goods_come_back(store_product, admin, actor, payment_settings):
    attach_active_membership(actor, store_product)
    body = body_for(store_product, actor, quantity=2, shipping_fee_vnd="0")
    order = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    assert prepare_over_api(admin, order.pk).status_code == 200
    for step in ("start-delivery", "deliver"):
        assert act(admin, {"id": str(order.pk)}, step).status_code == 200
    spent = MembershipCycleQuota.objects.get().remaining_units
    assert send(self_client(actor), order).status_code == 200
    preview = admin.get(f"{ORDERS}/{order.pk}").json()["data"]["return_preview"]
    assert float(preview["quota_units"]) == 4
    assert approve(admin, order, "discard").status_code == 200
    assert MembershipCycleQuota.objects.get().remaining_units == spent + 4


def test_a_csa_round_order_returns_its_points(context, admin):
    selection = save(context)
    service.process_round(context[3].pk, now=context[3].closes_at)
    selection.refresh_from_db()
    order = selection.order
    assert prepare_over_api(admin, order.pk).status_code == 200
    for step in ("start-delivery", "deliver"):
        assert act(admin, {"id": str(order.pk)}, step).status_code == 200
    assert send(self_client(context[0]), order).status_code == 200
    assert approve(admin, order, "discard").status_code == 200
    assert MembershipCycleQuota.objects.get(cycle__membership=context[2]).remaining_units == 4
    selection.refresh_from_db()
    assert (selection.state, selection.current_usage) == ("delivered", None)


def test_approval_takes_back_the_referral_points(
    store_product, admin, actor, settings, payment_settings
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
    assert approve(admin, order).status_code == 200
    assert point_balance(referrer) == 0


def test_forfeited_points_are_not_previewed_as_returned(
    store_product, admin, actor, payment_settings
):
    attach_active_membership(actor, store_product)
    body = body_for(store_product, actor, quantity=2, shipping_fee_vnd="0")
    order = StoreOrder.objects.get(pk=create_recorded(admin, body)["id"])
    assert prepare_over_api(admin, order.pk).status_code == 200
    for step in ("start-delivery", "deliver"):
        assert act(admin, {"id": str(order.pk)}, step).status_code == 200
    assert send(self_client(actor), order).status_code == 200
    today = timezone.localdate()
    Membership.objects.update(
        start_date=today - timedelta(days=60), end_date=today - timedelta(days=1)
    )
    preview = admin.get(f"{ORDERS}/{order.pk}").json()["data"]["return_preview"]
    assert float(preview["quota_units"]) == 0


def test_a_refund_has_to_be_confirmed(store_product, admin, actor):
    order = asked(store_product, actor)
    response = approve(admin, order, refund_confirmed=False)
    assert error_code(response) == "store_refund_confirmation_required"
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("completed", "received")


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


@pytest.mark.skipif(connection.vendor != "mysql", reason="Requires real MySQL row locks")
@pytest.mark.django_db(transaction=True)
def test_two_admins_approving_at_once_return_the_order_once(store_product, actor):
    order = completed(store_product, actor)
    choices = [
        {"allocation_id": item.pk, "disposition": "restock"}
        for item in StoreStockAllocation.objects.filter(line__order=order)
    ]

    def decide(_):
        try:
            approve_store_return(
                order_id=order.pk,
                actor=actor,
                idempotency_key=uuid.uuid4(),
                allocations=choices,
                reason="Dập",
                refund_confirmed=True,
            )
            return "approved"
        except StoreOrderError as error:
            return error.code
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(decide, range(2)))

    assert results == ["approved", "store_order_state_conflict"]
    assert StoreStockMovement.objects.filter(kind="restock").count() == 1
