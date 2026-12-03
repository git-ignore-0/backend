"""Shared CSA response snapshots for member, admin and Store APIs."""

from django.utils import timezone

from memberships import csa_rounds as domain
from memberships.models import MembershipContentLocale


def round_payload(row, *, now=None):
    now = now or timezone.now()
    return {
        "id": str(row.pk),
        "sequence": row.sequence,
        "name": row.name,
        "opens_at": row.opens_at.isoformat(),
        "closes_at": row.closes_at.isoformat(),
        "delivery_date": row.delivery_date.isoformat(),
        "status": domain.round_status(row, now=now),
        "server_time": now.isoformat(),
        "cancellation_reason": row.cancellation_reason or None,
        "cancelled_by_id": str(row.cancelled_by_id) if row.cancelled_by_id else None,
    }


def event_payload(event):
    return {
        "action": event.action,
        "context": event.context,
        "actor_id": str(event.actor_id) if event.actor_id else None,
        "created_at": event.created_at.isoformat(),
    }


def selection_payload(row, *, admin=False):
    result = {
        "id": str(row.pk),
        "round_id": str(row.round_id),
        "membership_id": str(row.membership_id),
        "state": row.state,
        "revision": row.revision,
        "order_id": str(row.order_id) if row.order_id else None,
        "reopen_until": row.reopen_until.isoformat() if row.reopen_until else None,
        "lines": [
            {"product_id": str(line.product_id), "quantity": line.quantity, **line.snapshot}
            for line in row.lines.all()
        ],
        "server_time": timezone.now().isoformat(),
    }
    if admin:
        result["user_id"] = str(row.membership.user_id)
        result["user_name"] = row.membership.user.name
    return result


def localized_snapshot(
    *,
    locale,
    name_vi,
    name_en,
    legacy_name,
    description_vi=None,
    description_en=None,
    legacy_description=None,
):
    names = {MembershipContentLocale.VI: name_vi, MembershipContentLocale.EN: name_en}
    selected_locale = next(
        (
            candidate
            for candidate in (locale, MembershipContentLocale.VI, MembershipContentLocale.EN)
            if names[candidate]
        ),
        MembershipContentLocale.VI,
    )
    result = {
        "name": names.get(selected_locale) or legacy_name,
        "requested_locale": locale,
        "content_locale": selected_locale,
        "is_fallback": selected_locale != locale,
        "snapshot_complete": bool(name_vi and name_en),
    }
    if legacy_description is not None:
        descriptions = {
            MembershipContentLocale.VI: description_vi or "",
            MembershipContentLocale.EN: description_en or "",
        }
        result["description"] = (
            descriptions[selected_locale] if names.get(selected_locale) else legacy_description
        )
    return result
