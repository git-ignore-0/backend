"""R07 evidence: retain the current guard until the Owner's later policy checkpoint.

Historical rows reproduce schedule states left by expiry/rejection/refund services;
these tests do not invoke those services or invent financial reconciliation.
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from django.db import connection

from memberships.preflight import collect_user_csa_preflight
from tests.test_user_csa_unification_migration import (
    legacy_membership,
    legacy_owner,
    legacy_purchase,
    policy,
)
from tests.test_user_csa_unification_migration import (
    legacy_user_csa_schema as legacy_user_csa_schema,
)


@pytest.mark.parametrize(
    ("state", "reported", "refund"),
    [
        pytest.param("expired", False, "not_applicable", id="expired-unreported-schedule"),
        pytest.param("expired", True, "not_applicable", id="expired-reported-unreconciled"),
        pytest.param("rejected", False, "not_applicable", id="unpaid-rejected-schedule"),
        pytest.param("rejected", True, "pending", id="rejected-awaiting-refund"),
        pytest.param("rejected", True, "completed", id="refunded-retained-schedule"),
    ],
)
def test_current_guard_blocks_terminal_guest_schedule_without_rewriting_history(
    legacy_user_csa_schema, state, reported, refund
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer)
    Purchase = apps.get_model("memberships", "CSAPurchaseRequest")
    Payment = apps.get_model("memberships", "CSAPurchasePayment")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    purchase = legacy_purchase(apps, member, status="pending")
    # Historical models have no runtime save hooks. Reproduce every stored field
    # of the terminal transition, including released open slot and refund proof.
    values = {
        "status": state,
        "open_slot": None,
        "payment_confirmed_at": now - timedelta(hours=2) if reported else None,
        "refund_status": refund,
    }
    if state == "expired":
        values.update(
            expires_at=now - timedelta(hours=1),
            expired_at=now,
            expired_reason="request_expiry_elapsed",
        )
    else:
        values.update(rejected_at=now, rejected_by_id=owner.pk, rejection_reason="Declined")
    if refund == "completed":
        values.update(refund_marked_at=now, refund_marked_by_id=owner.pk)
    Purchase.objects.filter(pk=purchase.pk).update(**values)
    Payment.objects.create(
        purchase_request=purchase,
        installment_sequence=1,
        amount_due=100_000,
        cycle_count=1,
        status="reported" if reported else "pending",
    )
    purchase_before = Purchase.objects.values().get(pk=purchase.pk)
    payments_before = list(Payment.objects.filter(purchase_request=purchase).values())
    audit_before = list(apps.get_model("identity", "AuditLog").objects.values())
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        assert set(report["migration_blockers"]) == {"guest_requires_servicing"}
        assert report["migration_blockers"]["guest_requires_servicing"] == {
            "count": 1,
            "sample_ids": [str(purchase.pk)],
        }
        assert not report["migration_ready"]
        with pytest.raises(RuntimeError, match="guest_requires_servicing"):
            policy.guard(apps, SimpleNamespace(connection=connection))
        assert Purchase.objects.values().get(pk=purchase.pk) == purchase_before
        assert list(Payment.objects.filter(purchase_request=purchase).values()) == payments_before
        assert list(apps.get_model("identity", "AuditLog").objects.values()) == audit_before
        assert purchase_before["user_id"] is None
        assert payments_before[0]["amount_paid"] is None
    finally:
        # Remove only this synthetic fixture so the fixture's forward restoration
        # is not blocked. This is not a recommended production remediation.
        Payment.objects.filter(purchase_request=purchase).delete()
        Purchase.objects.filter(pk=purchase.pk).delete()


@pytest.mark.parametrize("payment_state", ["confirmed", "pending", "reported", "overdue"])
def test_current_guard_distinguishes_settled_approved_guest_from_open_installment(
    legacy_user_csa_schema, payment_state
):
    apps = legacy_user_csa_schema
    owner, customer = legacy_owner(apps)
    member = legacy_membership(apps, customer, end=date(2026, 3, 1))
    apps.get_model("memberships", "Membership").objects.filter(pk=member.pk).update(
        duration_months_snapshot=2, total_price_vnd_snapshot=200_000
    )
    apps.get_model("memberships", "MembershipPackagePriceOption").objects.filter(
        pk=member.price_option_id
    ).update(duration_months=2, active_duration_key=2)
    plan = apps.get_model("memberships", "MembershipPaymentPlan").objects.create(
        price_option_id=member.price_option_id,
        name="Historical two installments",
        payment_type="installment",
        total_amount=200_000,
        installment_count=2,
    )
    installments = [
        {"sequence": sequence, "amount": "100000", "cycle_count": 1}
        for sequence in (1, 2)
    ]
    for row in installments:
        apps.get_model("memberships", "MembershipPaymentPlanInstallment").objects.create(
            payment_plan=plan, **row
        )
    purchase = legacy_purchase(apps, member, customer=customer)
    Purchase = apps.get_model("memberships", "CSAPurchaseRequest")
    Payment = apps.get_model("memberships", "CSAPurchasePayment")
    Purchase.objects.filter(pk=purchase.pk).update(
        duration_months_snapshot=2,
        amount_snapshot=200_000,
        payment_plan_id=plan.pk,
        payment_plan_name_snapshot=plan.name,
        payment_type_snapshot="installment",
        total_payment_amount_snapshot=200_000,
        installment_count_snapshot=2,
        payment_installments_snapshot=installments,
        payment_confirmed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        approved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        approved_by_id=owner.pk,
    )
    # Approval confirms installment one. Only a later installment can remain open
    # in the normal approved-request workflow.
    Payment.objects.create(
        purchase_request=purchase,
        installment_sequence=1,
        amount_due=100_000,
        cycle_count=1,
        status="confirmed",
        due_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        amount_paid=100_000,
        confirmed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        confirmed_by_id=owner.pk,
    )
    fields = {}
    if payment_state == "confirmed":
        fields = {
            "amount_paid": 100_000,
            "confirmed_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "confirmed_by_id": owner.pk,
        }
    Payment.objects.create(
        purchase_request=purchase,
        installment_sequence=2,
        amount_due=100_000,
        cycle_count=1,
        status=payment_state,
        due_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
        **fields,
    )
    purchase_before = Purchase.objects.values().get(pk=purchase.pk)
    payments_before = list(Payment.objects.filter(purchase_request=purchase).values())
    try:
        report = collect_user_csa_preflight(apps=apps, check_shipping=False)
        if payment_state == "confirmed":
            assert report["migration_ready"]
            assert report["migration_blockers"] == {}
            policy.guard(apps, SimpleNamespace(connection=connection))
        else:
            assert not report["migration_ready"]
            assert set(report["migration_blockers"]) == {"guest_requires_servicing"}
            with pytest.raises(RuntimeError, match="guest_requires_servicing"):
                policy.guard(apps, SimpleNamespace(connection=connection))
        assert Purchase.objects.values().get(pk=purchase.pk) == purchase_before
        assert list(Payment.objects.filter(purchase_request=purchase).values()) == payments_before
        assert purchase_before["user_id"] is None
        assert purchase_before["membership_id"] == member.pk
    finally:
        Payment.objects.filter(purchase_request=purchase).delete()
        Purchase.objects.filter(pk=purchase.pk).delete()
