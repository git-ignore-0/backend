"""Read-only U03 cutover report. No PII, locks or domain-service calls."""

from importlib import import_module

from django.core.exceptions import ObjectDoesNotExist
from django.db import connections
from django.db.migrations.loader import MigrationLoader

policy = import_module("memberships.migrations.0046_user_csa_expand")


def _applied_apps(using):
    # Use the ACTUALLY applied schema, not final runtime model declarations.
    # This permits preflight before expand/User.note and between cutover stages.
    loader = MigrationLoader(connections[using])
    return loader.project_state(list(loader.applied_migrations)).apps


def _shipping_readiness(apps, using, legacy):
    from commerce.serializers import ShippingLocationSerializer
    from commerce.shipping import active_shipping_area, shipping_recipient_details

    Membership = apps.get_model("memberships", "Membership")
    owner = "customer__user" if legacy else "user"
    rows = (
        Membership.objects.using(using)
        .filter(status__in=["active", "scheduled"])
        .select_related(owner, f"{owner}__shipping_address")
        .order_by("pk")
    )
    result = {"count": 0, "sample_ids": []}
    supported_areas = {}
    # Current account and canonical shipping details only. Legacy contact/address
    # values are intentionally not read. Existing validation is purely in memory;
    # active_shipping_area uses explicit read-only queries on the chosen alias.
    for row in rows.iterator(chunk_size=policy.BATCH_SIZE):
        try:
            user = row.customer.user if legacy else row.user
            address = user.shipping_address
            location = ShippingLocationSerializer(
                data={
                    "province_code": address.province_code,
                    "ward_code": address.ward_code,
                    "address": address.address,
                }
            )
            contact = shipping_recipient_details(address, user=user)
            valid = location.is_valid() and bool(
                contact["recipient_name"] and contact["phone_number"]
            )
            if valid:
                key = (
                    location.validated_data["province_code"],
                    location.validated_data["ward_code"],
                )
                if key not in supported_areas:
                    supported_areas[key] = (
                        active_shipping_area(
                            province_code=key[0],
                            ward_code=key[1],
                            lock=False,
                            using=using,
                        )
                        is not None
                    )
                valid = supported_areas[key]
        except (AttributeError, ObjectDoesNotExist):
            valid = False
        if not valid:
            result["count"] += 1
            if len(result["sample_ids"]) < policy.SAMPLE_LIMIT:
                result["sample_ids"].append(str(row.pk))
    return result


def collect_user_csa_preflight(*, using="default", apps=None, check_shipping=True):
    """Hard schema blockers and release readiness are separate decisions.

    A clear report is evidence for the inspected snapshot only. Freeze writes
    during the coordinated cutover; migrations repeat their own hard guards.
    """
    if apps is None:
        apps = _applied_apps(using)
    try:
        apps.get_model("memberships", "CSACustomer")
        legacy = True
    except LookupError:
        legacy = False
    if legacy:
        report = policy.collect_integrity(apps, using)
    else:
        report = {
            "migration_blockers": {},
            "informational": {"schema_finalized": {"count": 1, "sample_ids": []}},
        }
    report["schema_stage"] = "legacy_or_expanded" if legacy else "finalized"
    report["operational_blockers"] = {}
    if check_shipping:
        shipping = _shipping_readiness(apps, using, legacy)
        if shipping["count"]:
            report["operational_blockers"]["member_shipping_address_unavailable"] = shipping
    report["migration_ready"] = not bool(report["migration_blockers"])
    report["operational_ready"] = not bool(report["operational_blockers"])
    return report
