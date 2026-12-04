"""A historical schema fixture proves legacy semantics survive the upgrade."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.store_orders import _guest_access_token, _hash, request_fingerprint
from tests.test_store_orders import guest_payload
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("legacy_without_date", [False, True])
def test_migration_preserves_legacy_states_deadlines_bank_and_exact_create_retry(
    store_product,
    supported_area,
    legacy_without_date,
    empty_user_csa_schema_reverse,
):
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    old = [
        ("commerce", "0009_storeorder_delivery_date_and_more"),
        ("memberships", "0037_csaround_companion_delivery_cutoff_and_more"),
        ("farms", "0004_repair_missing_legacy_supply_table"),
    ]
    try:
        executor = MigrationExecutor(connection)
        executor.migrate(old)
        apps = executor.loader.project_state(old).apps
        OldOrder = apps.get_model("commerce", "StoreOrder")
        OldLine = apps.get_model("commerce", "StoreOrderLine")
        OldReservation = apps.get_model("commerce", "StoreStockReservation")
        OldAllocation = apps.get_model("commerce", "StoreStockAllocation")
        OldMovement = apps.get_model("commerce", "StoreStockMovement")
        OldBatch = apps.get_model("farms", "FarmProductStockBatch")
        stock_batch = OldBatch.objects.get(farm_product__product_id=store_product.pk)
        now = timezone.now()
        payload = guest_payload(store_product)
        from commerce.serializers import StoreCheckoutSerializer

        serializer = StoreCheckoutSerializer(data=payload)
        serializer.is_valid(raise_exception=True)
        validated = dict(serializer.validated_data)
        if legacy_without_date:
            payload.pop("delivery_date")
            validated.pop("delivery_date")
        fingerprint = request_fingerprint(validated)
        key = payload["idempotency_key"]
        rows = []
        for index, state in enumerate(
            ("payment_pending", "pending_review", "pending_delivery", "cancelled")
        ):
            order_id = uuid4()
            order_key = key if index == 0 else uuid4()
            token = _guest_access_token(order_id, order_key)
            deadline = (
                now + timedelta(minutes=4)
                if index == 0
                else (now + timedelta(hours=7) if index == 1 else None)
            )
            item = OldOrder.objects.create(
                id=order_id,
                reference_code=f"LEGACY-{index}",
                create_idempotency_key=order_key,
                request_fingerprint=fingerprint,
                locale="vi",
                recipient_name_snapshot="Nguyễn Văn An",
                phone_e164_snapshot="+84901234567",
                province_code_snapshot="66",
                ward_code_snapshot="22015",
                address_snapshot="Số 12 Nguyễn Huệ",
                status=state,
                payment_status="received" if index > 1 else "unconfirmed",
                subtotal_vnd=90000,
                shipping_fee_vnd=30000,
                total_vnd=120000,
                delivery_date=timezone.localdate()
                if index == 0 and not legacy_without_date
                else None,
                bank_bin_snapshot="970436",
                bank_name_snapshot="Old bank",
                account_number_snapshot="123456789",
                account_name_snapshot="OLD ACCOUNT",
                transfer_content=f"LEGACY-CONTENT-{index}",
                guest_access_token_hash=_hash(token),
                expires_at=deadline,
                transfer_reported_at=now if index == 1 else None,
                approved_at=now if index == 2 else None,
            )
            line = OldLine.objects.create(
                order=item,
                product_id=store_product.pk,
                position=0,
                sku_snapshot="OLD-SKU",
                name_snapshot="Old name",
                unit_size_snapshot="1.000",
                unit_label_snapshot="kg",
                unit_price_vnd_snapshot=45000,
                quantity=2,
                cash_quantity=2,
                cash_subtotal_vnd=90000,
            )
            if deadline is not None:
                OldReservation.objects.create(
                    line=line, product_id=store_product.pk, quantity=line.quantity
                )
            elif item.approved_at is not None:
                allocation = OldAllocation.objects.create(
                    line=line, batch=stock_batch, quantity=line.quantity
                )
                OldMovement.objects.create(
                    allocation=allocation,
                    batch=stock_batch,
                    line=line,
                    kind="sale",
                    quantity=line.quantity,
                    idempotency_key=uuid4(),
                )
            rows.append((item.pk, state, deadline, token))
        MigrationExecutor(connection).migrate(latest)
        from commerce.models import StoreOrder

        for pk, state, deadline, _ in rows:
            item = StoreOrder.objects.get(pk=pk)
            assert item.workflow_version == 1
            assert item.status == state
            assert item.expires_at == deadline
            assert item.bank_name_snapshot == "Old bank"
            if state != "payment_pending":
                assert item.delivery_date is None
            if state == "pending_delivery":
                allocation = item.lines.get().stock_allocations.get()
                assert allocation.batch_id == stock_batch.pk
                assert allocation.movements.get(kind="sale").quantity == 2
        response = APIClient().post("/api/v1/public/store-checkouts", payload, format="json")
        assert response.status_code == 200, response.data
        data = response.data["data"]
        assert data["id"] == str(rows[0][0])
        assert data["workflow_version"] == 1
        assert data["status"] == "payment_pending"
        assert data["payment"]["bank_name"] == "Old bank"
        assert data["guest_access_token"] == rows[0][3]
        assert data["expires_at"] == rows[0][2].isoformat()
        assert StoreOrder.objects.count() == 4
        response = APIClient().get(
            f"/api/v1/public/store-orders/{rows[1][0]}",
            HTTP_X_STORE_ACCESS_TOKEN=rows[1][3],
        )
        assert response.status_code == 200
        assert response.data["data"]["status"] == "pending_review"
        assert response.data["data"]["payment"]["qr_payload"]["amount"] == 120000
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db(transaction=True)
def test_admin_creation_policy_migration_preserves_history_and_customer_deadlines():
    previous = [("commerce", "0020_store_order_share_token")]
    current = [("commerce", "0021_store_order_creation_policies")]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()

    try:
        executor = MigrationExecutor(connection)
        executor.migrate(previous)
        apps = executor.loader.project_state(previous).apps
        old_orders = apps.get_model("commerce", "StoreOrder").objects
        receipts = apps.get_model("content", "AdminCreationReceipt").objects
        deadline = timezone.now() - timedelta(days=3)
        ordered = []
        for state, admin, historical in [
            ("pending_review", True, False),
            ("payment_review", True, False),
            ("delivered", True, True),
            ("cancelled", True, False),
            ("pending_review", False, False),
        ]:
            order_id = uuid4()
            receipt = (
                receipts.create(
                    action="create_store_order",
                    key=uuid4(),
                    request_fingerprint="0" * 64,
                    resource_id=order_id,
                )
                if admin
                else None
            )
            order = old_orders.create(
                id=order_id,
                reference_code=f"migration-{len(ordered)}",
                create_idempotency_key=uuid4(),
                request_fingerprint="1" * 64,
                locale="vi",
                subtotal_vnd=1,
                total_vnd=1,
                shipping_fee_vnd=0,
                delivery_date=timezone.localdate() - timedelta(days=2),
                status=state,
                admin_creation_receipt=receipt,
                is_historical=historical,
                expires_at=None if historical else deadline,
                workflow_version=2,
            )
            ordered.append((order, state, admin, historical))

        executor = MigrationExecutor(connection)
        executor.migrate(current)
        new_model = executor.loader.project_state(current).apps.get_model("commerce", "StoreOrder")
        for old, state, admin, historical in ordered:
            saved = new_model.objects.get(pk=old.pk)
            assert saved.created_at == saved.ordered_at == old.created_at
            assert saved.updated_at == old.updated_at
            assert saved.status == state and saved.delivery_date == old.delivery_date
            assert saved.inventory_managed is not historical
            assert saved.admin_creation_receipt_id == old.admin_creation_receipt_id
            cleared = admin and state in {"pending_review", "payment_review"}
            assert saved.expires_at == (None if cleared else old.expires_at)

        MigrationExecutor(connection).migrate(previous)
        assert old_orders.count() == 5
        assert old_orders.get(pk=ordered[2][0].pk).is_historical
        assert old_orders.get(pk=ordered[-1][0].pk).expires_at == deadline
    finally:
        MigrationExecutor(connection).migrate(latest)
