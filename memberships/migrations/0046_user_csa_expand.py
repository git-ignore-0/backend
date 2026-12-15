"""Frozen, read-only integrity guard shared by each cutover stage.

Keep these checks historical-model-only. Runtime preflight also uses this frozen
policy so a later service change cannot silently weaken a migration guard.
"""

import json
from uuid import UUID

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import Count, Exists, F, OuterRef, Q
from django.db.models.functions import Length

SAMPLE_LIMIT = 10
BATCH_SIZE = 200


def finding(queryset):
    return {
        "count": queryset.count(),
        "sample_ids": [
            str(pk)
            for pk in queryset.order_by("pk").values_list("pk", flat=True)[:SAMPLE_LIMIT]
            if isinstance(pk, UUID)
        ],
    }


def collect_integrity(apps, using):
    """Counts and UUIDs only; no locks, lifecycle refreshes or writes."""
    Customer = apps.get_model("memberships", "CSACustomer")
    Membership = apps.get_model("memberships", "Membership")
    Usage = apps.get_model("memberships", "MembershipUsageOrder")
    Purchase = apps.get_model("memberships", "CSAPurchaseRequest")
    Contract = apps.get_model("memberships", "CSAContract")
    Payment = apps.get_model("memberships", "CSAPurchasePayment")
    Selection = apps.get_model("memberships", "CSASelection")
    customers = Customer.objects.using(using)
    memberships = Membership.objects.using(using)
    purchases = Purchase.objects.using(using)
    usages = Usage.objects.using(using)
    contracts = Contract.objects.using(using)
    payments = Payment.objects.using(using)
    blockers = {}
    info = {}

    def add(code, queryset):
        result = finding(queryset)
        if result["count"]:
            blockers[code] = result

    # Every Customer must be resolved, including rows with no current consumers.
    add("customer_without_user", customers.filter(user_id=None))
    add("customer_user_missing", customers.filter(user_id__isnull=False, user__isnull=True))
    add("membership_owner_missing", memberships.filter(customer__user_id=None))
    if any(field.name == "user" for field in Membership._meta.fields):
        add(
            "expanded_membership_user_mismatch",
            memberships.filter(user_id__isnull=False).exclude(user_id=F("customer__user_id")),
        )
    add("usage_customer_mismatch", usages.exclude(customer_id=F("membership__customer_id")))
    add(
        "purchase_customer_user_mismatch",
        purchases.filter(user_id__isnull=False, customer_id__isnull=False).exclude(
            user_id=F("customer__user_id")
        ),
    )
    add(
        "purchase_membership_user_mismatch",
        purchases.filter(user_id__isnull=False, membership_id__isnull=False).exclude(
            user_id=F("membership__customer__user_id")
        ),
    )
    add(
        "purchase_membership_customer_mismatch",
        purchases.filter(customer_id__isnull=False, membership_id__isnull=False).exclude(
            customer_id=F("membership__customer_id")
        ),
    )
    add(
        "approved_purchase_without_membership",
        purchases.filter(status="approved", membership_id=None),
    )
    add(
        "unapproved_purchase_with_membership",
        purchases.exclude(status="approved").filter(membership_id__isnull=False),
    )
    add(
        "contract_purchase_membership_mismatch",
        contracts.filter(purchase_request_id__isnull=False).exclude(
            membership_id=F("purchase_request__membership_id")
        ),
    )
    add(
        "contract_current_version_mismatch",
        contracts.filter(current_version_id__isnull=False).exclude(
            pk=F("current_version__contract_id")
        ),
    )
    add(
        "selection_usage_membership_mismatch",
        Selection.objects.using(using)
        .filter(current_usage_id__isnull=False)
        .exclude(membership_id=F("current_usage__membership_id")),
    )
    add(
        "usage_selection_membership_mismatch",
        usages.filter(csa_selection_id__isnull=False).exclude(
            membership_id=F("csa_selection__membership_id")
        ),
    )
    for model_name, path, owner in (
        ("MembershipCycleQuota", "product_snapshot__membership_id", "cycle__membership_id"),
        ("MembershipUsageLine", "product_snapshot__membership_id", "order__membership_id"),
        (
            "MembershipUsageAllocation",
            "cycle_quota__cycle__membership_id",
            "line__order__membership_id",
        ),
        ("CSAQuotaHold", "cycle_quota__cycle__membership_id", "selection__membership_id"),
    ):
        add(
            f"{model_name.lower()}_membership_mismatch",
            apps.get_model("memberships", model_name)
            .objects.using(using)
            .exclude(**{path: F(owner)}),
        )
    add(
        "store_usage_buyer_mismatch",
        usages.filter(store_order_id__isnull=False).filter(
            Q(store_order__buyer_user_id=None)
            | ~Q(store_order__buyer_user_id=F("membership__customer__user_id"))
        ),
    )
    add(
        "store_selection_buyer_mismatch",
        Selection.objects.using(using)
        .filter(order_id__isnull=False)
        .filter(
            Q(order__buyer_user_id=None)
            | ~Q(order__buyer_user_id=F("membership__customer__user_id"))
        ),
    )
    Reservation = apps.get_model("commerce", "StoreQuotaReservation")
    add(
        "store_quota_buyer_mismatch",
        Reservation.objects.using(using).filter(
            Q(line__order__buyer_user_id=None)
            | ~Q(line__order__buyer_user_id=F("cycle_quota__cycle__membership__customer__user_id"))
        ),
    )

    # Original purchase.user is provenance, not a beneficiary to backfill. Only
    # settled terminal guest history can survive retirement of guest mutations.
    guest = purchases.filter(user_id=None)
    servicing_payments = payments.filter(
        purchase_request_id=OuterRef("pk"), status__in=["pending", "reported", "overdue"]
    )
    servicing_manual_payments = payments.filter(
        membership_id=OuterRef("membership_id"), status__in=["pending", "reported", "overdue"]
    )
    add(
        "guest_requires_servicing",
        guest.annotate(
            needs_payment=Exists(servicing_payments),
            needs_manual_payment=Exists(servicing_manual_payments),
        ).filter(
            Q(status__in=["pending", "payment_confirmed"])
            | Q(refund_status="pending")
            | Q(needs_payment=True)
            | Q(needs_manual_payment=True)
            | Q(open_slot__isnull=False)
        ),
    )
    add(
        "guest_status_unresolved",
        guest.exclude(
            status__in=["pending", "payment_confirmed", "approved", "rejected", "expired"]
        ),
    )
    add(
        "guest_approved_owner_unresolved",
        guest.filter(status="approved").filter(
            Q(membership_id=None) | Q(membership__customer__user_id=None)
        ),
    )
    add(
        "guest_contract_requires_servicing",
        contracts.filter(purchase_request__user_id=None, purchase_request_id__isnull=False).filter(
            current_version__remaining_amount__gt=0
        ),
    )
    info["retained_guest_history"] = finding(
        guest.filter(status__in=["approved", "rejected", "expired"])
    )
    add("customer_note_too_long", customers.annotate(size=Length("note")).filter(size__gt=1000))
    User = apps.get_model("identity", "User")
    has_user_note = any(field.name == "note" for field in User._meta.fields)
    note_rows = customers.order_by("pk").values_list(
        "pk", "note", *(["user__note"] if has_user_note else [])
    )
    notes = {"count": 0, "sample_ids": []}
    conflicts = {"count": 0, "sample_ids": []}
    for row in note_rows.iterator(chunk_size=BATCH_SIZE):
        pk, source = row[:2]
        if source != "":
            notes["count"] += 1
            if len(notes["sample_ids"]) < SAMPLE_LIMIT:
                notes["sample_ids"].append(str(pk))
        # Compare in Python: SQL collation equality can discard case/accent or
        # trailing-space differences. Notes must survive byte-for-byte.
        if source != "" and has_user_note and row[2] and source != row[2]:
            conflicts["count"] += 1
            if len(conflicts["sample_ids"]) < SAMPLE_LIMIT:
                conflicts["sample_ids"].append(str(pk))
    info["customer_notes_to_preserve"] = notes
    if conflicts["count"]:
        blockers["user_note_conflict"] = conflicts

    duplicate_users = (
        purchases.filter(user_id__isnull=False, open_slot=True)
        .order_by()
        .values("user_id")
        .annotate(total=Count("pk"))
        .filter(total__gt=1)
        .values("user_id")
    )
    add(
        "purchase_user_open_slot_conflict",
        purchases.filter(open_slot=True, user_id__in=duplicate_users),
    )
    # Preserve existing half-open date boundaries and the rule that every
    # non-revoked membership (including frozen/ended) participates in overlap.
    overlapping = (
        memberships.exclude(status="revoked")
        .filter(
            customer__user_id=OuterRef("customer__user_id"),
            start_date__lt=OuterRef("end_date"),
            end_date__gt=OuterRef("start_date"),
        )
        .exclude(pk=OuterRef("pk"))
    )
    add(
        "membership_overlap",
        memberships.exclude(status="revoked")
        .annotate(overlap=Exists(overlapping))
        .filter(overlap=True),
    )
    # These models' native constraints normally rule out orphans. Check actual
    # rows too, including deployments where FK checks were once disabled.
    for app_label in ("memberships", "commerce"):
        for model in apps.get_app_config(app_label).get_models():
            if app_label == "commerce" and model.__name__ != "StoreQuotaReservation":
                continue
            for field in model._meta.fields:
                if not field.many_to_one and not field.one_to_one:
                    continue
                related = field.remote_field.model
                orphan = (
                    model.objects.using(using)
                    .filter(**{f"{field.attname}__isnull": False})
                    .exclude(
                        **{
                            f"{field.attname}__in": related.objects.using(using).values(
                                field.target_field.name
                            )
                        }
                    )
                )
                add(f"orphan_{model._meta.model_name}_{field.name}", orphan)
    return {"migration_blockers": blockers, "informational": info}


def guard(apps, schema_editor):
    report = collect_integrity(apps, schema_editor.connection.alias)
    if report["migration_blockers"]:
        raise RuntimeError(
            "U03 migration blocked: " + json.dumps(report["migration_blockers"], sort_keys=True)
        )


class Migration(migrations.Migration):
    dependencies = [
        ("identity", "0008_user_note"),
        ("commerce", "0018_admin_store_order_creation"),
        ("memberships", "0045_farm_stock_assignment"),
    ]

    operations = [
        migrations.RunPython(guard, migrations.RunPython.noop),
        migrations.AddField(
            model_name="membership",
            name="user",
            field=models.ForeignKey(
                settings.AUTH_USER_MODEL,
                null=True,
                related_name="memberships",
                on_delete=django.db.models.deletion.PROTECT,
            ),
        ),
    ]
