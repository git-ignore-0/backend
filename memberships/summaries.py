"""Bounded, read-only CSA projections for Admin User list and detail.

Mirror refresh_membership_statuses used by Admin history without writing rows.
Unlike single-row sync, bulk refresh can freeze ended rows with an outstanding
extension. Revoked stays terminal. Pass one captured local date per request.
"""

from django.db.models import Case, CharField, DateField, F, OuterRef, Subquery, Value, When

from memberships.csa_payloads import localized_snapshot
from memberships.csa_rounds import extension_date
from memberships.models import Membership, MembershipStatus


def representative_memberships(*, as_of):
    status = MembershipStatus
    return (
        Membership.objects.annotate(
            summary_status=Case(
                When(status=status.REVOKED, then=F("status")),
                When(
                    end_date__lte=as_of,
                    extension_end_date__gte=as_of,
                    then=Value(status.FROZEN),
                ),
                When(end_date__lte=as_of, then=Value(status.ENDED)),
                When(
                    status=status.SCHEDULED,
                    current_slot=True,
                    start_date__lte=as_of,
                    end_date__gt=as_of,
                    then=Value(status.ACTIVE),
                ),
                default=F("status"),
                output_field=CharField(),
            ),
        )
        .alias(
            summary_rank=Case(
                When(summary_status=status.ACTIVE, then=Value(0)),
                When(summary_status=status.FROZEN, then=Value(1)),
                When(summary_status=status.SCHEDULED, then=Value(2)),
                default=Value(3),
            ),
            scheduled_start=Case(
                When(summary_status=status.SCHEDULED, then=F("start_date")),
                output_field=DateField(),
            ),
            active_start=Case(
                When(summary_status=status.ACTIVE, then=F("start_date")),
                output_field=DateField(),
            ),
            frozen_end=Case(
                When(summary_status=status.FROZEN, then=F("extension_end_date")),
                output_field=DateField(),
            ),
        )
        .order_by(
            "summary_rank",
            "scheduled_start",
            "-active_start",
            "-frozen_end",
            "-end_date",
            "-activated_at",
            "id",
        )
    )


def with_csa_representative(users, *, as_of, csa_status=None):
    representative = representative_memberships(as_of=as_of).filter(user_id=OuterRef("pk"))
    users = users.annotate(
        csa_membership_id=Subquery(representative.values("pk")[:1]),
    )
    users = users.alias(
        csa_representative_status=Subquery(representative.values("summary_status")[:1]),
    )
    if csa_status is not None:
        users = users.filter(csa_representative_status=csa_status)
    return users


def csa_summaries_for(users, *, as_of, locale):
    """Fetch at most one snapshot per User on the already bounded page."""
    ids = {user.csa_membership_id for user in users if user.csa_membership_id is not None}
    rows = (
        representative_memberships(as_of=as_of)
        .filter(pk__in=ids)
        .only(
            "id",
            "package_name_snapshot",
            "package_name_vi_snapshot",
            "package_name_en_snapshot",
            "duration_months_snapshot",
            "status",
            "start_date",
            "end_date",
            "extension_end_date",
        )
        .order_by()
    )
    return {
        row.pk: {
            "membership_id": str(row.pk),
            "package_name": localized_snapshot(
                locale=locale,
                name_vi=row.package_name_vi_snapshot,
                name_en=row.package_name_en_snapshot,
                legacy_name=row.package_name_snapshot,
            )["name"],
            "duration_months": row.duration_months_snapshot,
            "status": row.summary_status,
            "start_date": row.start_date.isoformat(),
            "end_date": row.end_date.isoformat(),
            "last_receipt_date": extension_date(row).isoformat(),
        }
        for row in rows
    }
