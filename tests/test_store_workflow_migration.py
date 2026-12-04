"""A historical schema fixture proves legacy semantics survive the upgrade."""

import json
from datetime import timedelta
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.inventory import WAITING_STATES, inventory_capacity
from commerce.store_orders import _guest_access_token, _hash, request_fingerprint
from memberships.services import quota_availability_rows
from tests import test_csa_rounds
from tests.test_store_orders import guest_payload
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area

csa_context = test_csa_rounds.context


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


@pytest.fixture
def policy_cutover():
    previous = [("commerce", "0020_store_order_share_token")]
    current = [("commerce", "0021_store_order_creation_policies")]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    executor = MigrationExecutor(connection)
    try:
        apps = executor.migrate(previous).apps
        yield apps, lambda: MigrationExecutor(connection).migrate(current)
    finally:
        MigrationExecutor(connection).migrate(latest)


def _old_order_line(
    apps, product, *, expiry, quantity, admin=False, buyer=None, quota_cost=0, **fields
):
    order_id = uuid4()
    quota_quantity = int(bool(quota_cost))
    cash_quantity = quantity - quota_quantity
    subtotal = cash_quantity * 45_000
    receipt = None
    if admin:
        receipt = apps.get_model("content", "AdminCreationReceipt").objects.create(
            action="create_store_order",
            key=uuid4(),
            request_fingerprint="0" * 64,
            resource_id=order_id,
        )
    order = apps.get_model("commerce", "StoreOrder").objects.create(
        id=order_id,
        reference_code=f"CUTOVER-{order_id.hex[:12]}",
        create_idempotency_key=uuid4(),
        request_fingerprint="1" * 64,
        locale="vi",
        status=fields.pop("status", "pending_review"),
        subtotal_vnd=subtotal,
        total_vnd=subtotal,
        shipping_fee_vnd=0,
        delivery_date=timezone.localdate(),
        admin_creation_receipt=receipt,
        buyer_user_id=buyer.pk if buyer else None,
        expires_at=expiry,
        workflow_version=2,
        **fields,
    )
    return apps.get_model("commerce", "StoreOrderLine").objects.create(
        order=order,
        product_id=product.pk,
        position=0,
        sku_snapshot=product.sku,
        name_snapshot="Tomato",
        unit_size_snapshot=1,
        unit_label_snapshot="kg",
        unit_price_vnd_snapshot=45_000,
        quantity=quantity,
        cash_quantity=cash_quantity,
        cash_subtotal_vnd=subtotal,
        quota_group_id=product.csa_quota_group_id,
        quota_quantity=quota_quantity,
        quota_cost_snapshot=quota_cost,
        quota_units=quota_cost * quota_quantity,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("stock", "second_stock", "sale", "quantity", "shortfall", "stranded"),
    [
        (10, 0, 6, 8, (8, 4), 1),
        (10, 0, 0, 8, None, 0),
        (4, 4, 0, 6, (6, 4), 1),
        (4, 8, 0, 6, None, 1),
    ],
    ids=["deficit-after-sale", "enough-stock", "no-single-farm", "recoverable-at-other-farm"],
)
def test_policy_cutover_checks_reactivated_farm_demand(
    store_product, policy_cutover, stock, second_stock, sale, quantity, shortfall, stranded
):
    apps, migrate = policy_cutover
    now = timezone.now()
    deadline = now - timedelta(hours=1)
    farms = apps.get_model("farms", "Farm").objects
    offers = apps.get_model("farms", "FarmProduct").objects
    batches = apps.get_model("farms", "FarmProductStockBatch").objects
    batch = batches.get(farm_product__product_id=store_product.pk)
    batch.quantity_units = stock
    batch.save(update_fields=["quantity_units"])
    farm_id = batch.farm_product.farm_id
    expected_physical = {(store_product.pk, farm_id): stock - sale}
    if second_stock:
        other = farms.create(name_vi="Farm B", name_en="Farm B")
        offer = offers.create(farm=other, product_id=store_product.pk)
        batches.create(
            farm_product=offer,
            start_date=batch.start_date,
            end_date=batch.end_date,
            quantity_units=second_stock,
            unit_size_snapshot=batch.unit_size_snapshot,
            unit_label_vi_snapshot=batch.unit_label_vi_snapshot,
            unit_label_en_snapshot=batch.unit_label_en_snapshot,
        )
        expected_physical[store_product.pk, other.pk] = second_stock

    line = _old_order_line(apps, store_product, expiry=deadline, quantity=quantity, admin=True)
    reservations = apps.get_model("commerce", "StoreStockReservation").objects
    hold = reservations.create(
        line=line, product_id=store_product.pk, farm_id=farm_id, quantity=quantity
    )
    allocations = apps.get_model("commerce", "StoreStockAllocation").objects
    movements = apps.get_model("commerce", "StoreStockMovement").objects
    actions = apps.get_model("commerce", "StoreOrderAction").objects
    if sale:
        sold = _old_order_line(
            apps,
            store_product,
            expiry=None,
            quantity=sale,
            status="pending_delivery",
            approved_at=deadline + timedelta(minutes=1),
        )
        allocation = allocations.create(line=sold, batch=batch, quantity=sale)
        movements.create(
            allocation=allocation,
            batch=batch,
            line=sold,
            kind="sale",
            quantity=sale,
            idempotency_key=uuid4(),
        )
    assert not reservations.filter(
        released_at__isnull=True,
        line__order__status__in=WAITING_STATES,
        line__order__expires_at__gt=now,
    ).exists()
    assert batch.quantity_units - sum(movements.values_list("quantity", flat=True)) == stock - sale

    migrate()
    capacity = inventory_capacity([store_product.pk], now=now)
    assert capacity.physical == expected_physical
    assert capacity.total_demand == {store_product.pk: quantity}
    assert capacity.assigned == {(store_product.pk, farm_id): quantity}
    assert capacity.stranded_hold_counts.get(store_product.pk, 0) == stranded
    assert capacity.recovery_shortfalls.get(store_product.pk) == shortfall
    assert not capacity.legacy_hold_counts
    output = StringIO()
    if shortfall:
        with pytest.raises(CommandError, match="no verified single-Farm plan"):
            call_command("check_farm_fulfillment", stdout=output)
    else:
        call_command("check_farm_fulfillment", stdout=output)
    report = [json.loads(row) for row in output.getvalue().splitlines()]
    assert report[-1]["blocked"] == int(shortfall is not None)
    if stranded:
        assert report[0]["product_id"] == str(store_product.pk)
        assert report[0]["stranded_holds"] == stranded
        assert report[0]["unplaced_hold"] == (list(shortfall) if shortfall else None)
    line.order.refresh_from_db()
    hold.refresh_from_db()
    assert line.order.status == "pending_review" and line.order.expires_at is None
    assert hold.released_at is None and hold.quantity == quantity and hold.farm_id == farm_id
    assert allocations.count() == movements.count() == int(bool(sale))
    assert not actions.exists()


@pytest.mark.django_db(transaction=True)
def test_policy_cutover_preserves_customer_and_csa_demand_and_reports_quota_gap(
    csa_context, policy_cutover
):
    buyer, product, membership, round_, now = csa_context
    apps, migrate = policy_cutover
    # Seed the already-existing CSA holds against the 0020 schema.
    quota = membership.cycles.get().quotas.get()
    selection = apps.get_model("memberships", "CSASelection").objects.create(
        round_id=round_.pk,
        membership_id=membership.pk,
    )
    farm_id = product.farm_offers.get().farm_id
    apps.get_model("memberships", "CSAStockHold").objects.create(
        selection=selection,
        product_id=product.pk,
        farm_id=farm_id,
        quantity=2,
    )
    apps.get_model("memberships", "CSAQuotaHold").objects.create(
        selection=selection,
        cycle_quota_id=quota.pk,
        units=2,
    )
    holds = apps.get_model("commerce", "StoreStockReservation").objects
    deadline = now - timedelta(hours=1)
    cancelled_at = deadline + timedelta(minutes=1)
    expired = _old_order_line(apps, product, expiry=deadline, quantity=1)
    active = _old_order_line(apps, product, expiry=now + timedelta(hours=1), quantity=1)
    cancelled = _old_order_line(
        apps,
        product,
        expiry=deadline,
        quantity=1,
        admin=True,
        status="cancelled",
        cancelled_at=cancelled_at,
        cancellation_reason="legacy cancellation",
        payment_status="refunded",
        refunded_at=cancelled_at,
        refund_amount_vnd=45_000,
    )
    revived = _old_order_line(
        apps,
        product,
        expiry=deadline,
        quantity=2,
        admin=True,
        buyer=buyer,
        quota_cost=3,
    )
    for line in [expired, active, cancelled, revived]:
        holds.create(
            line=line,
            product_id=product.pk,
            farm_id=farm_id,
            quantity=line.quantity,
            released_at=cancelled_at if line == cancelled else None,
        )
    apps.get_model("commerce", "StoreQuotaReservation").objects.create(
        line=revived,
        cycle_quota_id=quota.pk,
        units=revived.quota_units,
    )
    assert list(
        holds.filter(
            released_at__isnull=True,
            line__order__status__in=WAITING_STATES,
            line__order__expires_at__gt=now,
        ).values_list("line_id", flat=True)
    ) == [active.pk]

    migrate()
    capacity = inventory_capacity([product.pk], now=now)
    assert capacity.physical == {(product.pk, farm_id): 10}
    assert capacity.total_demand == {product.pk: 5}  # CSA 2, customer 1, Admin 2.
    assert capacity.remaining(product.pk, farm_id) == 5
    assert not capacity.recovery_shortfalls
    for line in (expired, active, cancelled):
        old = line.order
        current = type(old).objects.get(pk=old.pk)
        assert current.expires_at == old.expires_at
        assert current.status == old.status
    cancelled.order.refresh_from_db()
    assert cancelled.order.cancelled_at == cancelled.order.refunded_at == cancelled_at
    assert cancelled.order.cancellation_reason == "legacy cancellation"
    assert cancelled.order.payment_status == "refunded"
    assert cancelled.order.refund_amount_vnd == 45_000
    assert holds.get(line=cancelled).released_at == cancelled_at
    assert [
        (row.pk, row.remaining_units, held, free)
        for row, held, free, _, _ in quota_availability_rows(membership)
    ] == [(quota.pk, 4, 5, 0)]

    output = StringIO()
    with pytest.raises(CommandError, match="quota"):
        call_command("check_farm_fulfillment", "--store-quota", stdout=output)
    rows = [json.loads(row) for row in output.getvalue().splitlines()]
    assert rows[-1]["blocked_quota_rows"] == 1
    assert {
        "cycle_quota_id": str(quota.pk),
        "remaining_units": "4.00",
        "store_reserved_units": "3.00",
        "csa_reserved_units": "2.00",
    } in rows
    quota.refresh_from_db()
    assert quota.remaining_units == 4
    assert not apps.get_model("commerce", "StoreOrderAction").objects.exists()
