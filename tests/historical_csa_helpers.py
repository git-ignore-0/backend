"""Build exact-linked CSA history only after entering a historical schema."""

from datetime import UTC, timedelta
from decimal import Decimal
from uuid import uuid4

from django.utils import timezone


def legacy_membership(apps, *, user, product):
    """Integer-compatible history that can upgrade through U03 without repair."""

    def model(name):
        return apps.get_model("memberships", name)

    owner = apps.get_model("identity", "User").objects.get(pk=user.pk)
    if not owner.login_phone_number:
        owner.login_phone_number = "+84901234567"
        owner.save(update_fields=["login_phone_number"])
    apps.get_model("commerce", "ShippingAddress").objects.get_or_create(
        user_id=owner.pk,
        defaults={
            "recipient_name": owner.name,
            "phone_number": owner.login_phone_number,
            "province_code": "66",
            "ward_code": "22015",
            "address": "12 Nguyen Hue",
        },
    )
    customer = model("CSACustomer").objects.create(
        user_id=owner.pk,
        name=owner.name,
        phone_e164=owner.login_phone_number,
        province_code="66",
        ward_code="22015",
        address="12 Nguyen Hue",
    )
    group = model("Product").objects.create(
        name="Rau",
        unit_size=Decimal("1.000"),
        unit_label_vi="kg",
        unit_label_en="kg",
    )
    apps.get_model("commerce", "Product").objects.filter(pk=product.pk).update(
        csa_quota_group_id=group.pk,
        csa_quota_cost=2,
    )
    package = model("MembershipPackage").objects.create(name="CSA", quota_policy="expire")
    option = model("MembershipPackagePriceOption").objects.create(
        package=package,
        duration_months=1,
        monthly_price_vnd=1_000_000,
        active_duration_key=1,
    )
    today = timezone.localdate()
    membership = model("Membership").objects.create(
        customer=customer,
        package=package,
        price_option=option,
        package_name_snapshot="CSA",
        monthly_price_vnd_snapshot=1_000_000,
        total_price_vnd_snapshot=1_000_000,
        duration_months_snapshot=1,
        quota_policy_snapshot="expire",
        farmbrite_order_reference=f"HISTORY-{uuid4()}",
        farmbrite_order_reference_key=str(uuid4()),
        start_date=today,
        end_date=today + timedelta(days=30),
        status="active",
    )
    snapshot = model("MembershipProductSnapshot").objects.create(
        membership=membership,
        product=group,
        product_name="Rau",
        unit_size=Decimal("1.000"),
        unit_label_vi="kg",
        unit_label_en="kg",
        quota_units_per_cycle=4,
    )
    cycle = model("MembershipCycle").objects.create(
        membership=membership,
        sequence=1,
        start_date=today,
        end_date=today + timedelta(days=30),
    )
    quota = model("MembershipCycleQuota").objects.create(
        cycle=cycle,
        product_snapshot=snapshot,
        granted_units=4,
        remaining_units=4,
    )
    return membership, quota


def legacy_selection(apps, *, membership, quota, product):
    """Create retained selection/hold/event rows using the applied old models."""

    def model(name):
        return apps.get_model("memberships", name)

    now = timezone.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    dates = {
        "opens_at": now - timedelta(hours=1),
        "closes_at": now + timedelta(hours=1),
        "delivery_date": timezone.localdate(now) + timedelta(days=1),
    }
    configuration = model("CSARoundConfiguration").objects.create(
        name="History",
        published_at=now,
        **dates,
    )
    round_ = model("CSARound").objects.create(
        sequence=1,
        name="History",
        configuration=configuration,
        recurrence_week=0,
        published_at=now,
        **dates,
    )
    selection = model("CSASelection").objects.create(round=round_, membership=membership)
    model("CSASelectionLine").objects.create(
        selection=selection,
        product_id=product.pk,
        quantity=2,
        snapshot={
            "name": "Tomato",
            "quota_group_id": str(quota.product_snapshot.product_id),
            "quota_cost": "1",
        },
    )
    hold_fields = {"selection": selection, "product_id": product.pk, "quantity": 2}
    if "farm" in {field.name for field in model("CSAStockHold")._meta.fields}:
        hold_fields["farm_id"] = product.farm_offers.get().farm_id
    model("CSAStockHold").objects.create(**hold_fields)
    model("CSAQuotaHold").objects.create(selection=selection, cycle_quota=quota, units=2)
    model("CSASelectionEvent").objects.create(selection=selection, action="saved", context={})
    return selection


def legacy_store_history(apps, *, user, product, quota=None):
    """Retain real order/stock ledger rows without invoking current ownership code."""

    def model(name):
        return apps.get_model("commerce", name)

    now = timezone.now()
    quantity = 1 if quota else 3
    subtotal = 0 if quota else quantity * product.retail_price_vnd
    order = model("StoreOrder").objects.create(
        buyer_user_id=user.pk if user else None,
        reference_code=f"OLD-{uuid4().hex[:16]}",
        create_idempotency_key=uuid4(),
        request_fingerprint="a" * 64,
        locale="vi",
        recipient_name_snapshot="History",
        phone_e164_snapshot="+84901234567",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="12 Nguyen Hue",
        subtotal_vnd=subtotal,
        shipping_fee_vnd=0,
        total_vnd=subtotal,
        status="pending_delivery" if quota else "pending_review",
        payment_status="received" if quota else "unconfirmed",
        expires_at=None if quota else now + timedelta(hours=8),
        approved_at=now if quota else None,
    )
    line = model("StoreOrderLine").objects.create(
        order=order,
        product_id=product.pk,
        position=0,
        sku_snapshot=product.sku,
        name_snapshot="Tomato",
        unit_size_snapshot=product.unit_size,
        unit_label_snapshot="kg",
        unit_price_vnd_snapshot=product.retail_price_vnd,
        quantity=quantity,
        quota_group_id=quota.product_snapshot.product_id if quota else None,
        quota_cost_snapshot=2 if quota else 0,
        quota_quantity=quantity if quota else 0,
        quota_units=2 if quota else 0,
        cash_quantity=0 if quota else quantity,
        cash_subtotal_vnd=subtotal,
    )
    hold_fields = {
        "line": line,
        "product_id": product.pk,
        "quantity": quantity,
        "released_at": now if quota else None,
        "release_reason": "approved" if quota else "",
    }
    if "farm" in {field.name for field in model("StoreStockReservation")._meta.fields}:
        hold_fields["farm_id"] = product.farm_offers.get().farm_id
    hold = model("StoreStockReservation").objects.create(**hold_fields)
    if quota:
        model("StoreQuotaReservation").objects.create(
            line=line,
            cycle_quota=quota,
            units=2,
            consumed_at=now,
        )
        batch = apps.get_model("farms", "FarmProductStockBatch").objects.get(
            farm_product__product_id=product.pk,
        )
        allocation = model("StoreStockAllocation").objects.create(
            line=line,
            batch=batch,
            quantity=quantity,
        )
        model("StoreStockMovement").objects.create(
            allocation=allocation,
            batch=batch,
            line=line,
            kind="sale",
            quantity=quantity,
            idempotency_key=uuid4(),
        )
        usage = apps.get_model("memberships", "MembershipUsageOrder").objects.create(
            membership_id=quota.cycle.membership_id,
            customer_id=quota.cycle.membership.customer_id,
            store_order=order,
            idempotency_key=uuid4(),
            created_by_id=user.pk,
            note=f"Store order {order.reference_code}",
        )
        usage_line = apps.get_model("memberships", "MembershipUsageLine").objects.create(
            order=usage,
            product_snapshot_id=quota.product_snapshot_id,
            units=2,
        )
        apps.get_model("memberships", "MembershipUsageAllocation").objects.create(
            line=usage_line,
            cycle_quota=quota,
            units=2,
        )
        quota.remaining_units = 2
        quota.save(update_fields=["remaining_units"])
    return order, hold
