"""U03 cutover uses historical models; these tests never invoke domain services."""

from datetime import date
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import connection, models
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

OLD = ("memberships", "0045_farm_stock_assignment")
EXPAND = ("memberships", "0046_user_csa_expand")
FINAL = ("memberships", "0048_user_csa_finalize")
policy = import_module("memberships.migrations.0046_user_csa_expand")
backfill = import_module("memberships.migrations.0047_user_csa_backfill")


@pytest.fixture
def legacy_user_csa_schema(transactional_db, empty_user_csa_schema_reverse):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    executor.migrate([OLD])
    apps = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    try:
        yield apps
    finally:
        MigrationExecutor(connection).migrate(latest)


def legacy_owner(apps, *, note="", user_note="", linked=True):
    user = apps.get_model("identity", "User").objects.create(
        name="Canonical owner",
        login_phone_number=f"+849{str(uuid4().int)[-8:]}",
        status="active",
        is_active=True,
        password="preserve-credential-value",
        session_auth_version=7,
        note=user_note,
    )
    customer = apps.get_model("memberships", "CSACustomer").objects.create(
        user=user if linked else None,
        name="Legacy contact must not overwrite canonical name",
        note=note,
        address="Legacy address must not replace canonical shipping",
    )
    return user, customer


def legacy_membership(
    apps, customer, *, start=date(2026, 1, 1), end=date(2026, 2, 1), status="ended"
):
    package = apps.get_model("memberships", "MembershipPackage").objects.create(
        name="Historical CSA", quota_policy="rollover"
    )
    option = apps.get_model("memberships", "MembershipPackagePriceOption").objects.create(
        package=package, duration_months=1, monthly_price_vnd=100_000, active_duration_key=1
    )
    reference = str(uuid4())
    return apps.get_model("memberships", "Membership").objects.create(
        customer=customer,
        package=package,
        price_option=option,
        package_name_snapshot="Historical package snapshot",
        monthly_price_vnd_snapshot=100_000,
        total_price_vnd_snapshot=100_000,
        duration_months_snapshot=1,
        quota_policy_snapshot="rollover",
        farmbrite_order_reference=reference,
        farmbrite_order_reference_key=reference,
        start_date=start,
        end_date=end,
        status=status,
        current_slot=True if status in {"active", "scheduled"} else None,
    )


def legacy_purchase(
    apps, member, *, user=None, customer=None, status="approved", phone="+84901234567"
):
    return apps.get_model("memberships", "CSAPurchaseRequest").objects.create(
        user=user,
        customer=customer,
        membership=member if status == "approved" else None,
        package_id=member.package_id,
        price_option_id=member.price_option_id,
        phone_e164=phone,
        name_snapshot="Original purchasing identity",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="Original contractual address",
        package_name_snapshot="Original package",
        price_option_name_snapshot="Original price",
        duration_months_snapshot=1,
        amount_snapshot=100_000,
        bank_bin_snapshot="970436",
        bank_name_snapshot="Historical bank",
        account_number_snapshot="123456789",
        account_name_snapshot="HISTORICAL",
        transfer_content=str(uuid4()),
        payment_config_version=1,
        guest_token_hash="retired-guest-proof",
        status=status,
        open_slot=True if status in {"pending", "payment_confirmed"} else None,
    )


def rows(apps, model_name):
    return list(apps.get_model("memberships", model_name).objects.order_by("pk").values())


@pytest.mark.django_db
def test_fresh_database_uses_direct_owner_and_retains_purchase_provenance():
    from identity.models import User
    from memberships.models import CSAPurchaseRequest, Membership, MembershipUsageOrder

    assert User._meta.get_field("note").max_length == 1000
    assert User._meta.get_field("note").default == ""
    assert User._meta.get_field("note").blank
    owner = Membership._meta.get_field("user")
    assert not owner.null
    assert owner.remote_field.on_delete is models.PROTECT
    assert "customer" not in {field.name for field in Membership._meta.fields}
    assert "customer" not in {field.name for field in MembershipUsageOrder._meta.fields}
    assert "user" not in {field.name for field in MembershipUsageOrder._meta.fields}
    assert "guest_token_hash" not in {field.name for field in CSAPurchaseRequest._meta.fields}
    assert CSAPurchaseRequest._meta.get_field("user").null
    assert CSAPurchaseRequest._meta.get_field("user").remote_field.on_delete is models.SET_NULL
    assert "memberships_csacustomer" not in connection.introspection.table_names()


@pytest.mark.parametrize(
    "note", ["", " ", "  Legacy note\nGiữ nguyên dấu và khoảng trắng  ", "x" * 1000]
)
def test_exact_link_backfill_preserves_uuid_identity_notes_and_usage(legacy_user_csa_schema, note):
    apps = legacy_user_csa_schema
    user, customer = legacy_owner(apps, note=note)
    member = legacy_membership(apps, customer)
    usage = apps.get_model("memberships", "MembershipUsageOrder").objects.create(
        membership=member, customer=customer, idempotency_key=uuid4(), note="Historical usage"
    )
    shipping = apps.get_model("commerce", "ShippingAddress").objects.create(
        user=user, province_code="66", ward_code="22015", address="Canonical shipping survives"
    )
    identity_before = apps.get_model("identity", "User").objects.values().get(pk=user.pk)
    member_before = rows(apps, "Membership")
    usage_before = rows(apps, "MembershipUsageOrder")
    events_before = list(apps.get_model("identity", "IdentityEvent").objects.values())
    audit_before = list(apps.get_model("identity", "AuditLog").objects.values())
    MigrationExecutor(connection).migrate([FINAL])
    final = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    assert rows(final, "Membership") == [
        {
            **{key: value for key, value in member_before[0].items() if key != "customer_id"},
            "user_id": user.pk,
        }
    ]
    assert rows(final, "MembershipUsageOrder") == [
        {key: value for key, value in usage_before[0].items() if key != "customer_id"}
    ]
    assert (
        final.get_model("memberships", "MembershipUsageOrder")
        .objects.get(pk=usage.pk)
        .membership_id
        == member.pk
    )
    assert final.get_model("identity", "User").objects.values().get(pk=user.pk) == {
        **identity_before,
        "note": note,
    }
    assert list(final.get_model("identity", "IdentityEvent").objects.values()) == events_before
    assert list(final.get_model("identity", "AuditLog").objects.values()) == audit_before
    assert (
        final.get_model("commerce", "ShippingAddress").objects.get(pk=shipping.pk).address
        == "Canonical shipping survives"
    )


def test_unused_unlinked_customer_blocks_before_expand_and_does_not_delete(legacy_user_csa_schema):
    apps = legacy_user_csa_schema
    user, customer = legacy_owner(apps, linked=False)
    try:
        with pytest.raises(RuntimeError, match="customer_without_user"):
            MigrationExecutor(connection).migrate([EXPAND])
        assert apps.get_model("memberships", "CSACustomer").objects.filter(pk=customer.pk).exists()
        assert not apps.get_model("memberships", "Membership").objects.exists()
        assert ("memberships", EXPAND[1]) not in MigrationExecutor(
            connection
        ).loader.applied_migrations
    finally:
        apps.get_model("memberships", "CSACustomer").objects.filter(pk=customer.pk).update(
            user_id=user.pk
        )


def test_note_conflict_blocks_before_any_membership_update(legacy_user_csa_schema):
    apps = legacy_user_csa_schema
    user, customer = legacy_owner(apps, note="Legacy", user_note="legacy")
    member = legacy_membership(apps, customer)
    # Expand guard would also reject this conflict. Reach the expanded schema
    # with valid data, then simulate an Owner edit before the backfill stage.
    apps.get_model("identity", "User").objects.filter(pk=user.pk).update(note="")
    MigrationExecutor(connection).migrate([EXPAND])
    expanded = (
        MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    )
    expanded.get_model("identity", "User").objects.filter(pk=user.pk).update(note="legacy")
    try:
        with pytest.raises(RuntimeError, match="user_note_conflict"):
            backfill.backfill(expanded, SimpleNamespace(connection=connection))
        assert (
            expanded.get_model("memberships", "Membership").objects.get(pk=member.pk).user_id
            is None
        )
        assert expanded.get_model("identity", "User").objects.get(pk=user.pk).note == "legacy"
    finally:
        expanded.get_model("identity", "User").objects.filter(pk=user.pk).update(note="")


def test_identical_nonempty_note_is_safe_and_idempotent(legacy_user_csa_schema):
    apps = legacy_user_csa_schema
    user, customer = legacy_owner(apps, note="Preserved ", user_note="Preserved ")
    legacy_membership(apps, customer)
    MigrationExecutor(connection).migrate([EXPAND])
    expanded = (
        MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    )
    backfill.backfill(expanded, SimpleNamespace(connection=connection))
    before = rows(expanded, "Membership")
    backfill.backfill(expanded, SimpleNamespace(connection=connection))
    assert rows(expanded, "Membership") == before
    assert expanded.get_model("identity", "User").objects.get(pk=user.pk).note == "Preserved "


def test_settled_approved_guest_history_keeps_null_original_user_and_financial_rows(
    legacy_user_csa_schema,
):
    apps = legacy_user_csa_schema
    user, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    purchase = legacy_purchase(apps, member, customer=customer)
    payment = apps.get_model("memberships", "CSAPurchasePayment").objects.create(
        purchase_request=purchase,
        installment_sequence=1,
        amount_due=100_000,
        amount_paid=100_000,
        cycle_count=1,
        status="confirmed",
        confirmed_at=timezone.now(),
        confirmed_by=user,
    )
    purchase_before = rows(apps, "CSAPurchaseRequest")
    payments_before = rows(apps, "CSAPurchasePayment")
    MigrationExecutor(connection).migrate([FINAL])
    final = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    expected = {
        key: value
        for key, value in purchase_before[0].items()
        if key not in {"customer_id", "guest_token_hash"}
    }
    assert rows(final, "CSAPurchaseRequest") == [expected]
    assert (
        final.get_model("memberships", "CSAPurchaseRequest").objects.get(pk=purchase.pk).user_id
        is None
    )
    assert rows(final, "CSAPurchasePayment") == payments_before
    assert (
        final.get_model("memberships", "CSAPurchasePayment")
        .objects.get(pk=payment.pk)
        .purchase_request_id
        == purchase.pk
    )


def test_empty_legacy_database_upgrades_to_final_schema(legacy_user_csa_schema):
    assert not legacy_user_csa_schema.get_model("memberships", "Membership").objects.exists()
    MigrationExecutor(connection).migrate([FINAL])
    final = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    with pytest.raises(LookupError):
        final.get_model("memberships", "CSACustomer")
    assert not final.get_model("memberships", "Membership")._meta.get_field("user").null


def test_contract_versions_pdf_terms_payment_and_quota_history_are_unchanged(
    legacy_user_csa_schema,
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    purchase = legacy_purchase(apps, member, customer=customer)
    now = timezone.now()
    contract = apps.get_model("memberships", "CSAContract").objects.create(
        reference_code="CSA-HISTORY-TEST",
        source="online",
        membership=member,
        purchase_request=purchase,
        member_name_snapshot="Immutable historical name",
        phone_e164_snapshot="+84901234567",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="Immutable historical address",
        package_name_snapshot="Historical package",
        price_option_name_snapshot="Historical option",
        duration_months_snapshot=1,
        amount_snapshot=100_000,
        currency_snapshot="VND",
        terms_version="history-v1",
        terms_locale="vi",
        terms_snapshot={"body": "historical terms"},
        terms_accepted_at=now,
        terms_acceptance_method="online",
        start_date=member.start_date,
        end_date=member.end_date,
        issued_at=now,
        pdf_vi_storage_key="contracts/history-vi.pdf",
        pdf_en_storage_key="contracts/history-en.pdf",
        pdf_vi_sha256="a" * 64,
        pdf_en_sha256="b" * 64,
        original_pdf_vi_storage_key="contracts/original-vi.pdf",
        original_pdf_en_storage_key="contracts/original-en.pdf",
        original_pdf_vi_sha256="c" * 64,
        original_pdf_en_sha256="f" * 64,
        pdf_generated_at=now,
    )
    version = apps.get_model("memberships", "CSAContractVersion").objects.create(
        contract=contract,
        version_number=1,
        version_reason="issued",
        contract_status="active",
        membership_status="ended",
        issued_at=now,
        start_date=member.start_date,
        end_date=member.end_date,
        package_name_snapshot="Historical package",
        price_option_name_snapshot="Historical option",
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
        pdf_vi_storage_key="contracts/v1-vi.pdf",
        pdf_en_storage_key="contracts/v1-en.pdf",
        pdf_vi_sha256="d" * 64,
        pdf_en_sha256="e" * 64,
        pdf_generated_at=now,
    )
    apps.get_model("memberships", "CSAContract").objects.filter(pk=contract.pk).update(
        current_version_id=version.pk
    )
    apps.get_model("memberships", "CSAPurchasePayment").objects.create(
        purchase_request=purchase,
        installment_sequence=1,
        amount_due=100_000,
        amount_paid=100_000,
        cycle_count=1,
        status="confirmed",
        confirmed_at=now,
        confirmed_by=owner,
    )
    product = apps.get_model("memberships", "Product").objects.create(
        name="Historical basket", unit_size="1.000", unit_label_vi="kg", unit_label_en="kg"
    )
    snapshot = apps.get_model("memberships", "MembershipProductSnapshot").objects.create(
        membership=member,
        product=product,
        product_name="Historical basket",
        unit_size="1.000",
        unit_label_vi="kg",
        unit_label_en="kg",
        quota_units_per_cycle=4,
    )
    cycle = apps.get_model("memberships", "MembershipCycle").objects.create(
        membership=member, sequence=1, start_date=member.start_date, end_date=member.end_date
    )
    quota = apps.get_model("memberships", "MembershipCycleQuota").objects.create(
        cycle=cycle, product_snapshot=snapshot, granted_units=4, remaining_units=3, expired_units=0
    )
    usage = apps.get_model("memberships", "MembershipUsageOrder").objects.create(
        membership=member,
        customer=customer,
        idempotency_key=uuid4(),
        status="reversed",
        reversed_at=now,
    )
    line = apps.get_model("memberships", "MembershipUsageLine").objects.create(
        order=usage, product_snapshot=snapshot, units=1
    )
    apps.get_model("memberships", "MembershipUsageAllocation").objects.create(
        line=line, cycle_quota=quota, units=1
    )
    preserved = (
        "CSAContract",
        "CSAContractVersion",
        "CSAPurchasePayment",
        "MembershipProductSnapshot",
        "MembershipCycle",
        "MembershipCycleQuota",
        "MembershipUsageLine",
        "MembershipUsageAllocation",
    )
    before = {name: rows(apps, name) for name in preserved}
    MigrationExecutor(connection).migrate([FINAL])
    final = MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
    assert {name: rows(final, name) for name in preserved} == before
    assert (
        final.get_model("memberships", "MembershipUsageOrder").objects.get(pk=usage.pk).reversed_at
        == now
    )


@pytest.mark.django_db(transaction=True)
def test_upgrade_from_actual_cross_app_baseline_preserves_note_and_identity(
    empty_user_csa_schema_reverse,
):
    from memberships.preflight import collect_user_csa_preflight

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([OLD, ("identity", "0007_active_accounts_and_session_version")])
        apps = (
            MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        )
        OldUser = apps.get_model("identity", "User")
        assert "note" not in {field.name for field in OldUser._meta.fields}
        owner = OldUser.objects.create(
            name="Actual baseline",
            login_phone_number="+84902345678",
            password="preserve-hash",
            status="active",
            is_active=True,
        )
        customer = apps.get_model("memberships", "CSACustomer").objects.create(
            user=owner,
            name="Legacy",
            note="  Exact historical note  ",
        )
        member = legacy_membership(apps, customer)
        report = collect_user_csa_preflight(check_shipping=False)
        assert report["migration_ready"]
        assert report["informational"]["customer_notes_to_preserve"]["count"] == 1
        MigrationExecutor(connection).migrate(latest)
        final = (
            MigrationExecutor(connection)._create_project_state(with_applied_migrations=True).apps
        )
        current = final.get_model("identity", "User").objects.get(pk=owner.pk)
        assert current.note == "  Exact historical note  "
        assert current.password == "preserve-hash"
        assert current.name == "Actual baseline"
        assert (
            final.get_model("memberships", "Membership").objects.get(pk=member.pk).user_id
            == owner.pk
        )
    finally:
        MigrationExecutor(connection).migrate(latest)
