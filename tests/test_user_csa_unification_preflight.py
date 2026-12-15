import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext

from memberships.preflight import collect_user_csa_preflight
from tests.test_user_csa_unification_migration import (
    EXPAND,
    legacy_membership,
    legacy_owner,
    legacy_purchase,
    policy,
)
from tests.test_user_csa_unification_migration import (
    legacy_user_csa_schema as legacy_user_csa_schema,
)


def test_preflight_uses_only_reads_and_never_outputs_contact_note_or_credentials(
    legacy_user_csa_schema, monkeypatch
):
    apps = legacy_user_csa_schema
    user, customer = legacy_owner(apps, note="PRIVATE NOTE SENTINEL")
    legacy_membership(apps, customer)

    def forbidden(*args, **kwargs):
        raise AssertionError("Read-only preflight attempted a mutation or lock")

    with monkeypatch.context() as patch:
        for method in (
            "update",
            "create",
            "bulk_create",
            "bulk_update",
            "delete",
            "select_for_update",
        ):
            patch.setattr(QuerySet, method, forbidden)
        with CaptureQueriesContext(connection) as queries:
            report = collect_user_csa_preflight(apps=apps, check_shipping=False)
    assert report["migration_ready"]
    assert all(item["sql"].lstrip().upper().startswith("SELECT") for item in queries)
    payload = json.dumps(report)
    for private in (
        user.name,
        user.login_phone_number,
        user.password,
        customer.address,
        customer.note,
    ):
        assert private not in payload
    assert report["informational"]["customer_notes_to_preserve"]["count"] == 1


def test_samples_are_bounded_and_all_unused_unlinked_customers_block(legacy_user_csa_schema):
    apps = legacy_user_csa_schema
    owners = [legacy_owner(apps, linked=False) for _ in range(policy.SAMPLE_LIMIT + 3)]
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        blocked = report["migration_blockers"]["customer_without_user"]
        assert blocked["count"] == policy.SAMPLE_LIMIT + 3
        assert len(blocked["sample_ids"]) == policy.SAMPLE_LIMIT
        assert not report["migration_ready"]
    finally:
        Customer = apps.get_model("memberships", "CSACustomer")
        for user, customer in owners:
            Customer.objects.filter(pk=customer.pk).update(user_id=user.pk)


def test_usage_customer_mismatch_and_original_purchase_user_conflict_are_blockers(
    legacy_user_csa_schema,
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    other_user, other = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    usage = apps.get_model("memberships", "MembershipUsageOrder").objects.create(
        membership=member, customer=other, idempotency_key=uuid4()
    )
    purchase = legacy_purchase(apps, member, user=other_user, customer=customer)
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert report["migration_blockers"]["usage_customer_mismatch"]["count"] == 1
        assert report["migration_blockers"]["purchase_customer_user_mismatch"]["count"] == 1
        assert report["migration_blockers"]["purchase_membership_user_mismatch"]["count"] == 1
        assert (
            apps.get_model("memberships", "CSAPurchaseRequest").objects.get(pk=purchase.pk).user_id
            == other_user.pk
        )
    finally:
        apps.get_model("memberships", "MembershipUsageOrder").objects.filter(pk=usage.pk).update(
            customer_id=customer.pk
        )
        # Test data resolution is explicit. Production preflight never performs it.
        apps.get_model("memberships", "CSAPurchaseRequest").objects.filter(pk=purchase.pk).update(
            user_id=owner.pk
        )


@pytest.mark.parametrize("state", ["pending", "payment_confirmed"])
def test_outstanding_guest_request_blocks_even_without_payments(legacy_user_csa_schema, state):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    purchase = legacy_purchase(apps, member, status=state)
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert report["migration_blockers"]["guest_requires_servicing"]["count"] == 1
    finally:
        apps.get_model("memberships", "CSAPurchaseRequest").objects.filter(pk=purchase.pk).update(
            user_id=owner.pk
        )


@pytest.mark.parametrize("payment_state", ["pending", "reported", "overdue"])
def test_terminal_guest_with_servicing_payment_still_blocks(legacy_user_csa_schema, payment_state):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    purchase = legacy_purchase(apps, member, customer=customer)
    apps.get_model("memberships", "CSAPurchasePayment").objects.create(
        purchase_request=purchase,
        installment_sequence=1,
        amount_due=100_000,
        cycle_count=1,
        status=payment_state,
    )
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert report["migration_blockers"]["guest_requires_servicing"]["count"] == 1
    finally:
        apps.get_model("memberships", "CSAPurchaseRequest").objects.filter(pk=purchase.pk).update(
            user_id=owner.pk
        )


def test_guest_refund_dependency_blocks(legacy_user_csa_schema):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    purchase = legacy_purchase(apps, member, status="rejected")
    Purchase = apps.get_model("memberships", "CSAPurchaseRequest")
    Purchase.objects.filter(pk=purchase.pk).update(refund_status="pending")
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert report["migration_blockers"]["guest_requires_servicing"]["count"] == 1
    finally:
        Purchase.objects.filter(pk=purchase.pk).update(user_id=owner.pk)


def test_open_slot_conflicts_and_overlap_block_but_adjacent_schedule_is_valid(
    legacy_user_csa_schema,
):
    from datetime import date

    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    first = legacy_membership(apps, customer)
    second = legacy_membership(apps, customer, start=date(2026, 2, 1), end=date(2026, 3, 1))
    first_request = legacy_purchase(apps, first, user=owner, status="pending")
    second_request = legacy_purchase(
        apps, second, user=owner, status="pending", phone="+84912345678"
    )
    Membership = apps.get_model("memberships", "Membership")
    Purchase = apps.get_model("memberships", "CSAPurchaseRequest")
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert "membership_overlap" not in report["migration_blockers"]
        assert report["migration_blockers"]["purchase_user_open_slot_conflict"]["count"] == 2
        Membership.objects.filter(pk=second.pk).update(start_date=date(2026, 1, 15))
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert report["migration_blockers"]["membership_overlap"]["count"] == 2
    finally:
        Membership.objects.filter(pk=second.pk).update(start_date=date(2026, 2, 1))
        Purchase.objects.filter(pk=second_request.pk).update(status="rejected", open_slot=None)
        assert Purchase.objects.get(pk=first_request.pk).user_id == owner.pk


def test_missing_canonical_shipping_is_operational_not_hard_migration_blocker(
    legacy_user_csa_schema,
):
    apps = legacy_user_csa_schema
    _owner, customer = legacy_owner(apps)
    legacy_membership(apps, customer, status="scheduled")
    report = collect_user_csa_preflight(apps=apps)
    assert report["migration_ready"]
    assert not report["operational_ready"]
    assert report["operational_blockers"]["member_shipping_address_unavailable"]["count"] == 1


def test_management_command_reads_applied_schema_and_exits_nonzero_on_blockers(
    legacy_user_csa_schema,
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps, linked=False)
    output = StringIO()
    try:
        with pytest.raises(CommandError, match="U03 preflight blocked"):
            call_command("preflight_user_csa_unification", stdout=output)
        report = json.loads(output.getvalue())
        assert report["migration_blockers"]["customer_without_user"]["count"] == 1
        assert owner.login_phone_number not in output.getvalue()
    finally:
        apps.get_model("memberships", "CSACustomer").objects.filter(pk=customer.pk).update(
            user_id=owner.pk
        )


def test_expanded_membership_owner_conflict_blocks_without_reassigning(legacy_user_csa_schema):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    other_owner, _other_customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    MigrationExecutor(connection).migrate([EXPAND])
    expanded = (
        MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    )
    Membership = expanded.get_model("memberships", "Membership")
    Membership.objects.filter(pk=member.pk).update(user_id=other_owner.pk)
    try:
        report = collect_user_csa_preflight(apps=expanded, check_shipping=False)
        assert set(report["migration_blockers"]) == {"expanded_membership_user_mismatch"}
        assert report["migration_blockers"]["expanded_membership_user_mismatch"]["sample_ids"] == [
            str(member.pk)
        ]
        assert not report["migration_ready"]
        with pytest.raises(RuntimeError, match="expanded_membership_user_mismatch"):
            policy.guard(expanded, SimpleNamespace(connection=connection))
        assert Membership.objects.get(pk=member.pk).user_id == other_owner.pk
    finally:
        Membership.objects.filter(pk=member.pk).update(user_id=owner.pk)


def _legacy_store_order(apps, owner):
    return apps.get_model("commerce", "StoreOrder").objects.create(
        buyer_user=owner,
        reference_code=f"STORE-{uuid4().hex[:12]}",
        create_idempotency_key=uuid4(),
        request_fingerprint="historical-store-order",
        locale="vi",
        recipient_name_snapshot="Original recipient",
        phone_e164_snapshot="+84901234567",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="Original shipping address",
        subtotal_vnd=0,
        shipping_fee_vnd=0,
        total_vnd=0,
        source="customer",
        ordered_subtotal_vnd=0,
        ordered_total_vnd=0,
    )


def _legacy_selection(apps, member, order):
    opens = datetime(2026, 1, 10, tzinfo=UTC)
    config = apps.get_model("memberships", "CSARoundConfiguration").objects.create(
        name="Historical weekly delivery",
        opens_at=opens,
        closes_at=opens + timedelta(days=1),
        delivery_date=opens.date() + timedelta(days=4),
    )
    round_ = apps.get_model("memberships", "CSARound").objects.create(
        configuration=config,
        recurrence_week=1,
        sequence=1,
        name="Historical first delivery",
        opens_at=config.opens_at,
        closes_at=config.closes_at,
        delivery_date=config.delivery_date,
    )
    return apps.get_model("memberships", "CSASelection").objects.create(
        round=round_,
        membership=member,
        state="confirmed",
        order=order,
        address_snapshot={"address": "Original shipping address"},
    )


def _legacy_quota_reservation(apps, member, order):
    group = apps.get_model("memberships", "Product").objects.create(
        name="Historical quota basket", unit_size="1.000", unit_label_vi="kg", unit_label_en="kg"
    )
    snapshot = apps.get_model("memberships", "MembershipProductSnapshot").objects.create(
        membership=member,
        product=group,
        product_name=group.name,
        unit_size="1.000",
        unit_label_vi="kg",
        unit_label_en="kg",
        quota_units_per_cycle=4,
    )
    cycle = apps.get_model("memberships", "MembershipCycle").objects.create(
        membership=member, sequence=1, start_date=member.start_date, end_date=member.end_date
    )
    quota = apps.get_model("memberships", "MembershipCycleQuota").objects.create(
        cycle=cycle, product_snapshot=snapshot, granted_units=4, remaining_units=4
    )
    category = apps.get_model("commerce", "Category").objects.create(
        slug="historical-quota-baskets"
    )
    product = apps.get_model("commerce", "Product").objects.create(
        category=category,
        sku="HISTORY-QUOTA",
        slug="historical-quota-basket",
        csa_quota_group=group,
        csa_quota_cost=1,
        unit_size="1.000",
        unit_label_vi="kg",
        unit_label_en="kg",
        retail_price_vnd=100_000,
    )
    line = apps.get_model("commerce", "StoreOrderLine").objects.create(
        order=order,
        product=product,
        position=1,
        sku_snapshot=product.sku,
        name_snapshot="Original basket",
        unit_size_snapshot="1.000",
        unit_label_snapshot="kg",
        unit_price_vnd_snapshot=100_000,
        quantity=1,
        quota_group=group,
        quota_cost_snapshot=1,
        quota_quantity=1,
        quota_units=1,
        cash_quantity=0,
        cash_subtotal_vnd=0,
        ordered_quantity=1,
        ordered_quota_quantity=1,
        ordered_cash_quantity=0,
        ordered_cash_subtotal_vnd=0,
    )
    return apps.get_model("commerce", "StoreQuotaReservation").objects.create(
        line=line, cycle_quota=quota, units=1
    )


@pytest.mark.parametrize("relationship", ["usage", "selection", "quota"])
@pytest.mark.parametrize("missing_buyer", [False, True])
def test_store_buyer_mismatch_blocks_without_rewriting_historical_order(
    legacy_user_csa_schema, relationship, missing_buyer
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    other_owner, _other_customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    order = _legacy_store_order(apps, owner)
    if relationship == "usage":
        apps.get_model("memberships", "MembershipUsageOrder").objects.create(
            membership=member, customer=customer, store_order=order, idempotency_key=uuid4()
        )
    elif relationship == "selection":
        _legacy_selection(apps, member, order)
    else:
        _legacy_quota_reservation(apps, member, order)
    assert collect_user_csa_preflight(apps=apps, check_shipping=False)["migration_ready"]
    StoreOrder = apps.get_model("commerce", "StoreOrder")
    StoreOrder.objects.filter(pk=order.pk).update(
        buyer_user_id=None if missing_buyer else other_owner.pk
    )
    before = StoreOrder.objects.values().get(pk=order.pk)
    code = f"store_{relationship}_buyer_mismatch"
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert set(report["migration_blockers"]) == {code}
        assert report["migration_blockers"][code]["count"] == 1
        assert not report["migration_ready"]
        with pytest.raises(RuntimeError, match=code):
            policy.guard(apps, SimpleNamespace(connection=connection))
        assert StoreOrder.objects.values().get(pk=order.pk) == before
    finally:
        StoreOrder.objects.filter(pk=order.pk).update(buyer_user_id=owner.pk)


def _legacy_contract_history(apps, member, purchase, *, confirmed_by=None):
    issued = datetime(2026, 1, 1, tzinfo=UTC)
    apps.get_model("memberships", "CSAPurchasePayment").objects.create(
        purchase_request=purchase,
        installment_sequence=1,
        amount_due=100_000,
        amount_paid=100_000,
        cycle_count=1,
        status="confirmed",
        confirmed_at=issued,
        confirmed_by_id=confirmed_by.pk if confirmed_by is not None else purchase.user_id,
    )
    contract = apps.get_model("memberships", "CSAContract").objects.create(
        reference_code=f"CSA-{uuid4().hex[:12]}",
        source="online",
        membership=member,
        purchase_request=purchase,
        member_name_snapshot=purchase.name_snapshot,
        phone_e164_snapshot=purchase.phone_e164,
        province_code_snapshot=purchase.province_code_snapshot,
        ward_code_snapshot=purchase.ward_code_snapshot,
        address_snapshot=purchase.address_snapshot,
        package_name_snapshot=purchase.package_name_snapshot,
        price_option_name_snapshot=purchase.price_option_name_snapshot,
        duration_months_snapshot=1,
        amount_snapshot=100_000,
        currency_snapshot="VND",
        terms_version="history-v1",
        terms_locale="vi",
        terms_snapshot={"body": "Original terms"},
        terms_accepted_at=issued,
        terms_acceptance_method="online",
        start_date=member.start_date,
        end_date=member.end_date,
        issued_at=issued,
    )
    version = apps.get_model("memberships", "CSAContractVersion").objects.create(
        contract=contract,
        version_number=1,
        version_reason="issued",
        contract_status="active",
        membership_status=member.status,
        issued_at=issued,
        start_date=member.start_date,
        end_date=member.end_date,
        package_name_snapshot=purchase.package_name_snapshot,
        price_option_name_snapshot=purchase.price_option_name_snapshot,
        duration_months_snapshot=1,
        amount_snapshot=100_000,
        payment_type="full",
        total_payment_amount=100_000,
        paid_amount=100_000,
        remaining_amount=0,
        confirmed_installment_count=1,
        installment_count=1,
        paid_cycles=1,
        total_cycles=1,
        payment_schedule_snapshot=[{"sequence": 1, "amount_due": "100000"}],
        pdf_vi_storage_key=f"contracts/{contract.pk}-vi.pdf",
        pdf_en_storage_key=f"contracts/{contract.pk}-en.pdf",
        pdf_vi_sha256="a" * 64,
        pdf_en_sha256="b" * 64,
        pdf_generated_at=issued,
    )
    apps.get_model("memberships", "CSAContract").objects.filter(pk=contract.pk).update(
        current_version_id=version.pk
    )
    return contract, version


@pytest.mark.parametrize("relationship", ["current_version", "purchase_membership"])
def test_contract_relationship_conflict_blocks_without_rewriting_history(
    legacy_user_csa_schema, relationship
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    other_owner, other_customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    other_member = legacy_membership(apps, other_customer)
    purchase = legacy_purchase(apps, member, user=owner, customer=customer)
    other_purchase = legacy_purchase(apps, other_member, user=other_owner, customer=other_customer)
    contract, version = _legacy_contract_history(apps, member, purchase)
    Contract = apps.get_model("memberships", "CSAContract")
    if relationship == "current_version":
        _other_contract, other_version = _legacy_contract_history(
            apps, other_member, other_purchase
        )
        changed_field, wrong_id, original_id = "current_version_id", other_version.pk, version.pk
    else:
        changed_field, wrong_id, original_id = "purchase_request_id", other_purchase.pk, purchase.pk
    assert collect_user_csa_preflight(apps=apps, check_shipping=False)["migration_ready"]
    Contract.objects.filter(pk=contract.pk).update(**{changed_field: wrong_id})
    before = Contract.objects.values().get(pk=contract.pk)
    versions_before = list(
        apps.get_model("memberships", "CSAContractVersion").objects.order_by("pk").values()
    )
    payments_before = list(
        apps.get_model("memberships", "CSAPurchasePayment").objects.order_by("pk").values()
    )
    code = f"contract_{relationship}_mismatch"
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert set(report["migration_blockers"]) == {code}
        assert report["migration_blockers"][code]["sample_ids"] == [str(contract.pk)]
        assert not report["migration_ready"]
        with pytest.raises(RuntimeError, match=code):
            policy.guard(apps, SimpleNamespace(connection=connection))
        assert Contract.objects.values().get(pk=contract.pk) == before
        assert (
            list(
                apps.get_model("memberships", "CSAContractVersion").objects.order_by("pk").values()
            )
            == versions_before
        )
        assert (
            list(
                apps.get_model("memberships", "CSAPurchasePayment").objects.order_by("pk").values()
            )
            == payments_before
        )
    finally:
        Contract.objects.filter(pk=contract.pk).update(**{changed_field: original_id})


def test_preflight_and_guard_forward_selected_database_alias_without_configuring_connections(
    monkeypatch,
):
    from memberships import preflight

    selected_alias = "approved_read_only_snapshot"
    apps = SimpleNamespace(get_model=lambda *args: object())
    calls = []

    def applied_apps(using):
        calls.append(("applied", using))
        return apps

    def integrity(selected_apps, using):
        assert selected_apps is apps
        calls.append(("integrity", using))
        return {"migration_blockers": {}, "informational": {}}

    def shipping(selected_apps, using, legacy):
        assert selected_apps is apps and legacy
        calls.append(("shipping", using))
        return {"count": 0, "sample_ids": []}

    monkeypatch.setattr(preflight, "_applied_apps", applied_apps)
    monkeypatch.setattr(policy, "collect_integrity", integrity)
    monkeypatch.setattr(preflight, "_shipping_readiness", shipping)
    report = collect_user_csa_preflight(using=selected_alias)
    policy.guard(apps, SimpleNamespace(connection=SimpleNamespace(alias=selected_alias)))
    assert report["migration_ready"] and report["operational_ready"]
    assert calls == [
        ("applied", selected_alias),
        ("integrity", selected_alias),
        ("shipping", selected_alias),
        ("integrity", selected_alias),
    ]
