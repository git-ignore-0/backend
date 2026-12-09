"""Final U03/U04 Admin contracts; execute only after source/QA approval."""

import json
from datetime import date, timedelta
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.models import StoreOrder, StoreOrderStatus, StorePaymentStatus
from content.models import AdminCreationReceipt
from identity.models import User
from members.models import MemberProfile
from memberships.models import (
    Membership,
    MembershipPackage,
    MembershipPackagePriceOption,
    QuotaPolicy,
)
from referrals.models import PointTransaction, Referral, ReferralAccount
from tests.test_admin_users_api import cms as cms

pytestmark = pytest.mark.django_db
USERS = "/api/v1/admin/users"
ORDERS = "/api/v1/admin/store-orders"
MEMBERSHIPS = "/api/v1/admin/memberships"


@pytest.fixture
def as_of(monkeypatch):
    today = date(2026, 11, 30)
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: today)
    return today


@pytest.fixture
def member_row(as_of):
    package = MembershipPackage.objects.create(
        name="Mutable catalog", quota_policy=QuotaPolicy.ROLLOVER
    )
    option = MembershipPackagePriceOption.objects.create(
        package=package, duration_months=1, monthly_price_vnd=1000
    )

    def create(user, *, status="active", start=-10, end=20, extension=None, **fields):
        reference = str(uuid4())
        return Membership.objects.create(
            user=user,
            package=package,
            price_option=option,
            package_name_snapshot="Legacy snapshot",
            package_name_vi_snapshot="Gói đã mua",
            package_name_en_snapshot="Purchased package",
            duration_months_snapshot=1,
            monthly_price_vnd_snapshot=1000,
            total_price_vnd_snapshot=1000,
            quota_policy_snapshot=package.quota_policy,
            farmbrite_order_reference=reference,
            farmbrite_order_reference_key=reference,
            status=status,
            current_slot=True if status in {"active", "scheduled"} else None,
            start_date=as_of + timedelta(days=start),
            end_date=as_of + timedelta(days=end),
            extension_end_date=as_of + timedelta(days=extension) if extension is not None else None,
            **fields,
        )

    return create


def user_row(**fields):
    return User.objects.create_user(email=f"{uuid4().hex}@example.com", **fields)


def order_row(user, **fields):
    key = uuid4()
    return StoreOrder.objects.create(
        buyer_user=user,
        reference_code=f"NFV-{key.hex[:16]}",
        create_idempotency_key=key,
        request_fingerprint=key.hex,
        locale="vi",
        recipient_name_snapshot="Snapshot",
        phone_e164_snapshot="+84912345678",
        province_code_snapshot="66",
        ward_code_snapshot="22015",
        address_snapshot="Snapshot address",
        subtotal_vnd=1000,
        shipping_fee_vnd=0,
        total_vnd=1000,
        **fields,
        source="admin" if "admin_creation_receipt" in fields else "customer",
        ordered_subtotal_vnd=1000,
        ordered_total_vnd=1000,
    )


@pytest.mark.parametrize(
    ("stored", "start", "end", "extension", "expected"),
    [
        ("active", -10, 20, None, "active"),
        ("scheduled", 1, 31, None, "scheduled"),
        ("frozen", -40, -10, 5, "frozen"),
        ("ended", -40, -10, None, "ended"),
        ("revoked", -10, 20, None, "revoked"),
        ("scheduled", 0, 30, None, "active"),
        ("active", -30, 0, None, "ended"),
        ("active", -30, 0, 0, "frozen"),
        ("frozen", -40, -10, -1, "ended"),
        ("ended", -40, -10, 5, "frozen"),
        ("ended", -10, 20, None, "ended"),
        ("revoked", -40, -10, 5, "revoked"),
    ],
)
def test_effective_summary_is_read_only_and_filter_matches(
    cms, member_row, active_user, as_of, stored, start, end, extension, expected
):
    member = member_row(active_user, status=stored, start=start, end=end, extension=extension)
    before = list(Membership.objects.values())
    response = cms.get(USERS, {"include_csa": "true", "csa_status": expected, "locale": "en"})
    assert response.status_code == 200
    assert response.json()["meta"]["total"] == 1
    summary = response.json()["data"][0]["csa_summary"]
    assert summary == {
        "membership_id": str(member.pk),
        "package_name": "Purchased package",
        "duration_months": 1,
        "status": expected,
        "start_date": member.start_date.isoformat(),
        "end_date": member.end_date.isoformat(),
        "last_receipt_date": (
            member.extension_end_date or member.end_date - timedelta(days=1)
        ).isoformat(),
    }
    detail = cms.get(f"{USERS}/{active_user.pk}", {"locale": "en"})
    assert detail.json()["data"]["csa_summary"] == summary
    assert list(Membership.objects.values()) == before
    wrong = "revoked" if expected != "revoked" else "active"
    assert cms.get(USERS, {"include_csa": "true", "csa_status": wrong}).json()["data"] == []


@pytest.mark.parametrize("primary", ["active", "frozen", "scheduled", "ended"])
def test_representative_precedence_and_nearest_future(cms, active_user, member_row, primary):
    history = member_row(active_user, status="ended", start=-90, end=-60)
    if primary == "ended":
        chosen = member_row(active_user, status="revoked", start=-50, end=-20)
    else:
        member_row(active_user, status="scheduled", start=70, end=100)
        chosen = member_row(active_user, status="scheduled", start=30, end=60)
        if primary in {"active", "frozen"}:
            chosen = member_row(active_user, status="frozen", start=-60, end=-30, extension=10)
        if primary == "active":
            chosen = member_row(active_user)
    data = cms.get(f"{USERS}/{active_user.pk}").json()["data"]
    assert data["csa_summary"]["membership_id"] == str(chosen.pk)
    assert data["csa_summary"]["membership_id"] != str(history.pk)


@pytest.mark.parametrize("status", ["active", "frozen", "scheduled", "ended"])
def test_representative_stable_tie_break(cms, active_user, member_row, status):
    fields = {
        "active": {},
        "frozen": {"start": -60, "end": -30, "extension": 5},
        "scheduled": {"start": 30, "end": 60},
        "ended": {"start": -60, "end": -30},
    }[status]
    first = member_row(active_user, status=status, id=UUID(int=1), **fields)
    second = member_row(active_user, status=status, id=UUID(int=2), **fields)
    Membership.objects.filter(pk__in=[first.pk, second.pk]).update(activated_at=timezone.now())
    for _ in range(2):
        summary = cms.get(f"{USERS}/{active_user.pk}").json()["data"]["csa_summary"]
        assert summary["membership_id"] == str(first.pk)


@pytest.mark.parametrize(
    ("locale", "vi", "en", "expected"),
    [
        ("en", "", "EN", "EN"),
        ("en", "VI", "", "VI"),
        ("vi", "", "EN", "EN"),
        ("vi", "", "", "Legacy snapshot"),
    ],
)
def test_summary_uses_only_snapshot_fallback(
    cms, active_user, member_row, locale, vi, en, expected
):
    item = member_row(active_user)
    Membership.objects.filter(pk=item.pk).update(
        package_name_vi_snapshot=vi, package_name_en_snapshot=en
    )
    assert (
        cms.get(f"{USERS}/{active_user.pk}", {"locale": locale}).json()["data"]["csa_summary"][
            "package_name"
        ]
        == expected
    )


@pytest.mark.parametrize(
    "query",
    [
        "include_csa=yes",
        "include_csa=true&locale=fr",
        "locale=en",
        "csa_status=active",
        "include_csa=true&csa_status=unknown",
        "include_csa=true&has_csa_membership=false&csa_status=ended",
        "include_csa=true&include_csa=false",
        "has_csa_customer=true",
        "unknown=1",
        "page=0",
    ],
)
def test_user_summary_query_is_strict(cms, query):
    response = cms.get(f"{USERS}?{query}")
    assert response.status_code == 400
    assert response["Cache-Control"] == "private, no-store"


def test_summary_filter_and_search_before_pagination(cms, member_row):
    ids = set()
    for index in range(32):
        user = user_row(name=f"Summary search {index}")
        ids.add(str(user.pk))
        member_row(user)
        member_row(user, status="scheduled", start=30, end=60)
    suspended = user_row(name="Summary search suspended", status="suspended", is_active=False)
    member_row(suspended)
    found = []
    for page, size in [(1, 30), (2, 2)]:
        response = cms.get(
            USERS,
            {
                "include_csa": "true",
                "csa_status": "active",
                "status": "active",
                "search": "Summary search",
                "page": page,
            },
        ).json()
        assert response["meta"] == {"page": page, "page_size": 30, "total": 32}
        assert len(response["data"]) == size
        found.extend(row["id"] for row in response["data"])
    assert len(found) == len(set(found)) == 32 and set(found) == ids
    result = cms.get(USERS, {"include_csa": "true", "csa_status": "active", "status": "suspended"})
    assert [row["id"] for row in result.json()["data"]] == [str(suspended.pk)]


def test_empty_summary_and_no_eager_history(cms, active_user, monkeypatch):
    # An ordinary list must never even invoke the supplementary summary fetch.
    def unexpected(*args, **kwargs):
        raise AssertionError("Ordinary list loaded CSA summary")

    with monkeypatch.context() as context:
        context.setattr("referrals.views.csa_summaries_for", unexpected)
        assert "csa_summary" not in cms.get(USERS).json()["data"][0]
    row = cms.get(USERS, {"include_csa": "true", "has_csa_membership": "false"}).json()["data"][0]
    assert row["csa_summary"] is None and row["has_csa_membership"] is False
    ReferralAccount.objects.filter(user=active_user).delete()
    data = cms.get(f"{USERS}/{active_user.pk}").json()
    assert data["data"]["store_order_count"] == data["data"]["points_balance"] == 0
    assert data["data"]["csa_summary"] is None
    assert data["data"]["referral_code"] == ReferralAccount.objects.get(user=active_user).code
    assert "meta" not in data
    assert {"invited_users", "memberships", "orders", "point_transactions"}.isdisjoint(data["data"])
    assert cms.get(f"{USERS}/{active_user.pk}?invited_page=1").status_code == 400


def test_detail_preserves_legacy_location_and_points_but_uses_canonical_address(cms, active_user):
    MemberProfile.objects.create(user=active_user, phone_number="0987654321", address="Legacy only")
    PointTransaction.objects.create(
        user=active_user,
        direction="credit",
        amount=15,
        template="manual_adjustment",
        message="Test",
    )
    data = cms.get(f"{USERS}/{active_user.pk}").json()["data"]
    assert data["address"] == "Legacy only" and data["shipping_address"] is None
    assert data["points_balance"] == 15
    assert "can_assign_membership" not in data  # Mutation services remain authoritative.


def test_invited_history_is_independent_private_and_owner_scoped(cms, active_user, access_token):
    invitees = [
        User.objects.create_user(name=f"Invitee {i}", login_phone_number=f"090{i:07d}")
        for i in range(32)
    ]
    rows = [Referral.objects.create(referrer=active_user, referee=user) for user in invitees]
    Referral.objects.filter(pk__in=[row.pk for row in rows]).update(created_at=timezone.now())
    expected = [str(row.referee_id) for row in Referral.objects.filter(referrer=active_user)]
    other = user_row(name="Other referrer")
    Referral.objects.create(referrer=other, referee=user_row(name="Not ours"))
    found = []
    for page, size in [(1, 30), (2, 2), (3, 0)]:
        response = cms.get(f"{USERS}/{active_user.pk}/invited-users", {"page": page})
        assert response.status_code == 200 and response["Cache-Control"] == "private, no-store"
        body = response.json()
        assert body["meta"] == {"page": page, "page_size": 30, "total": 32}
        assert len(body["data"]) == size
        for row in body["data"]:
            assert set(row) == {"id", "name", "email", "status", "referred_at"}
            assert row["email"] is None
        found.extend(row["id"] for row in body["data"])
    assert found == expected and len(set(found)) == 32
    assert cms.get(f"{USERS}/{active_user.pk}").json()["data"]["invited_count"] == 32
    public = cms.get("/api/v1/referrals/invited-users").json()["data"]
    assert all(set(row) == {"id", "name", "status", "referred_at"} for row in public)
    assert cms.get(f"{USERS}/{uuid4()}/invited-users").status_code == 404
    assert cms.get(f"{USERS}/{other.pk}/invited-users?page=0").status_code == 400
    assert cms.get(f"{USERS}/{other.pk}/invited-users?locale=vi").status_code == 400


@pytest.mark.parametrize("path", ["", "/invited-users"])
@pytest.mark.parametrize("auth", ["anonymous", "no_scope", "no_group", "suspended"])
def test_summary_and_history_require_active_admin(cms, active_user, access_token, path, auth):
    user = user_row(name="Private", note="Secret note")
    if auth == "anonymous":
        cms = APIClient()
    elif auth == "no_scope":
        access_token.scope = "profile email"
        access_token.save(update_fields=["scope"])
    elif auth == "no_group":
        active_user.groups.clear()
    else:
        User.objects.filter(pk=active_user.pk).update(status="suspended", is_active=False)
    response = cms.get(f"{USERS}/{user.pk}{path}")
    assert response.status_code in {401, 403}
    assert response["Cache-Control"] == "private, no-store"
    assert b"Secret note" not in response.content
    for endpoint, query in (
        (USERS, {"include_csa": "true"}),
        (ORDERS, {"user_id": str(user.pk)}),
        (MEMBERSHIPS, {"user_id": str(user.pk), "group": "history"}),
    ):
        denied = cms.get(endpoint, query)
        assert denied.status_code in {401, 403}
        assert denied["Cache-Control"] == "private, no-store"


def test_store_exact_owner_count_and_combined_filter(cms, active_user):
    other = user_row(name="Other owner")
    order_row(other)
    order_row(None)  # Same phone snapshot, no authoritative User ownership.
    cancelled = order_row(active_user, status=StoreOrderStatus.CANCELLED)
    order_row(
        active_user,
        status=StoreOrderStatus.COMPLETED,
        payment_status=StorePaymentStatus.RECEIVED,
        payment_method="cash",
        payment_received_at=timezone.now(),
    )
    order_row(active_user)
    response = cms.get(ORDERS, {"user_id": str(active_user.pk), "page_size": 1}).json()
    assert response["meta"]["total"] == 3 and len(response["data"]) == 1
    assert cms.get(f"{USERS}/{active_user.pk}").json()["data"]["store_order_count"] == 3
    response = cms.get(
        ORDERS,
        {
            "user_id": str(active_user.pk),
            "status": "cancelled",
            "payment_status": "unconfirmed",
            "search": cancelled.reference_code,
            "sort": "created_asc",
        },
    ).json()
    assert response["meta"]["total"] == 1
    assert [row["id"] for row in response["data"]] == [str(cancelled.pk)]
    assert cms.get(ORDERS, {"user_id": "invalid"}).status_code == 400
    assert cms.get(ORDERS, {"user_id": str(uuid4())}).json()["meta"]["total"] == 0
    assert cms.get("/api/v1/store-orders", {"user_id": str(other.pk)}).status_code == 400
    mine = cms.get("/api/v1/store-orders").json()
    assert mine["meta"]["total"] == 3
    assert APIClient().get(ORDERS, {"user_id": str(active_user.pk)}).status_code in {401, 403}


def test_exact_owner_includes_historical_orders_and_preserves_receipt_branch(cms, active_user):
    key = uuid4()
    receipt = AdminCreationReceipt.objects.create(
        actor=active_user, action="create_store_order", key=key, request_fingerprint=key.hex
    )
    historical = order_row(
        active_user,
        status="delivered",
        admin_initial_status="delivered",
        delivery_date=date(2026, 1, 1),
        admin_creation_receipt=receipt,
    )
    receipt.resource_id = historical.pk
    receipt.save(update_fields=["resource_id"])
    assert cms.get(f"{USERS}/{active_user.pk}").json()["data"]["store_order_count"] == 1
    assert cms.get(ORDERS, {"user_id": str(active_user.pk)}).json()["meta"]["total"] == 1
    recovered = cms.get(ORDERS, {"creation_key": str(key)})
    assert recovered.status_code == 200 and recovered.json()["data"]["id"] == str(historical.pk)
    assert (
        cms.get(ORDERS, {"creation_key": str(key), "user_id": str(active_user.pk)}).status_code
        == 400
    )


def test_grouped_history_is_bounded_and_next_date_ignores_filters(
    cms, active_user, member_row, as_of
):
    active = member_row(active_user)
    frozen = member_row(active_user, status="frozen", start=-60, end=-30, extension=5)
    next_one = member_row(active_user, status="scheduled", start=30, end=60)
    last = member_row(active_user, status="scheduled", start=60, end=90)
    history = [
        member_row(active_user, status="ended", start=-90 - i, end=-60 - i) for i in range(32)
    ]
    revoked = member_row(active_user, status="revoked", start=120, end=150, extension=180)
    params = {"user_id": str(active_user.pk)}
    ongoing = cms.get(MEMBERSHIPS, {**params, "group": "ongoing"}).json()
    assert [row["id"] for row in ongoing["data"]] == [
        str(row.pk) for row in (active, frozen, next_one, last)
    ]
    ids = []
    for page, size in [(1, 30), (2, 3)]:
        result = cms.get(MEMBERSHIPS, {**params, "group": "history", "page": page}).json()
        assert result["meta"]["total"] == 33 and len(result["data"]) == size
        assert (
            result["meta"]["next_available_start_date"] == (as_of + timedelta(days=90)).isoformat()
        )
        ids.extend(row["id"] for row in result["data"])
    assert len(ids) == len(set(ids)) == 33
    assert set(ids) == {str(row.pk) for row in [*history, revoked]}
    assert ids == [str(row.pk) for row in [revoked, *history]]
    filtered = cms.get(
        MEMBERSHIPS, {**params, "group": "history", "search": "no match", "page": 2}
    ).json()
    assert filtered["data"] == [] and filtered["meta"]["total"] == 0
    assert (
        filtered["meta"]["next_available_start_date"]
        == ongoing["meta"]["next_available_start_date"]
    )
    ungrouped = cms.get(MEMBERSHIPS, params).json()
    expected = list(Membership.objects.filter(user=active_user).values_list("pk", flat=True)[:30])
    assert [row["id"] for row in ungrouped["data"]] == [str(pk) for pk in expected]
    assert ungrouped["meta"]["total"] == 37
    assert cms.get(MEMBERSHIPS, {"group": "ongoing"}).status_code == 400
    assert cms.get(MEMBERSHIPS, {**params, "group": "all"}).status_code == 400
    assert cms.get(MEMBERSHIPS, {"user_id": "invalid"}).status_code == 400


def test_user_scoped_refresh_never_writes_other_users_or_revoked(cms, active_user, member_row):
    mine = member_row(active_user, status="scheduled", start=0, end=30)
    other_user = user_row(name="Unrelated")
    other = member_row(other_user, status="scheduled", start=0, end=30)
    revoked = member_row(active_user, status="revoked", start=-60, end=-30, extension=5)
    before = list(Membership.objects.filter(pk__in=[other.pk, revoked.pk]).values())
    response = cms.get(MEMBERSHIPS, {"user_id": str(active_user.pk), "group": "ongoing"})
    assert response.status_code == 200
    mine.refresh_from_db()
    assert mine.status == "active"
    assert list(Membership.objects.filter(pk__in=[other.pk, revoked.pk]).values()) == before


@pytest.mark.parametrize(
    "kind", ["ordinary", "summary", "status", "detail", "invitees", "orders", "history"]
)
def test_query_growth_is_bounded_and_records_sql(
    cms, active_user, member_row, kind, record_testsuite_property
):
    def grow(start, stop):
        for i in range(start, stop):
            user = user_row(name=f"Measured User {i}")
            member_row(user)
            member_row(active_user, status="ended", start=-90 - i, end=-60 - i)
            Referral.objects.create(referrer=active_user, referee=user)
            order_row(active_user)

    def measure():
        path, query = {
            "ordinary": (USERS, {}),
            "summary": (USERS, {"include_csa": "true"}),
            "status": (USERS, {"include_csa": "true", "csa_status": "active"}),
            "detail": (f"{USERS}/{active_user.pk}", {}),
            "invitees": (f"{USERS}/{active_user.pk}/invited-users", {}),
            "orders": (ORDERS, {"user_id": str(active_user.pk)}),
            "history": (MEMBERSHIPS, {"user_id": str(active_user.pk), "group": "history"}),
        }[kind]
        with CaptureQueriesContext(connection) as captured:
            response = cms.get(path, query)
            assert response.status_code == 200
            response.json()
        return [item["sql"] for item in captured.captured_queries]

    grow(0, 2)
    small = measure()
    grow(2, 35)
    larger = measure()
    record_testsuite_property(
        f"query_evidence_{kind}",
        json.dumps(
            {
                "small_count": len(small),
                "larger_count": len(larger),
                "small": small,
                "larger": larger,
            }
        ),
    )
    assert len(larger) <= len(small) + 2
    assert len(larger) < 25
    if kind == "ordinary":
        assert not any('"package_name_snapshot"' in sql for sql in larger)
    if kind == "detail":
        assert not any(
            'JOIN "identity_user"' in sql
            and '"referrals_referral"' in sql
            and 'WHERE "referrals_referral"."referrer_id"' in sql
            for sql in larger
        )


@pytest.mark.parametrize("extension", [0, 5])
def test_ended_extension_summary_agrees_with_scoped_history_before_and_after_refresh(
    cms, active_user, member_row, extension
):
    # Assignment may end an expired current-slot row while its CSA delivery
    # extension is still outstanding. Admin history uses the bulk lifecycle.
    member = member_row(active_user, status="ended", start=-30, end=0, extension=extension)
    other = member_row(
        user_row(name="Unrelated extension"), status="ended", start=-30, end=0, extension=5
    )
    expected = None
    for stored_status in ("ended", "frozen"):
        member.refresh_from_db()
        assert member.status == stored_status
        before = list(Membership.objects.order_by("pk").values())
        detail = cms.get(f"{USERS}/{active_user.pk}").json()["data"]["csa_summary"]
        customers = cms.get(
            USERS,
            {
                "include_csa": "true",
                "has_csa_membership": "true",
                "csa_status": "frozen",
            },
        ).json()
        mine = next(row for row in customers["data"] if row["id"] == str(active_user.pk))
        assert detail == mine["csa_summary"]
        assert detail["membership_id"] == str(member.pk) and detail["status"] == "frozen"
        if expected is None:
            expected = detail
        assert detail == expected
        assert (
            cms.get(
                USERS,
                {
                    "include_csa": "true",
                    "csa_status": "ended",
                },
            ).json()["data"]
            == []
        )
        assert list(Membership.objects.order_by("pk").values()) == before
        history = cms.get(
            MEMBERSHIPS,
            {
                "user_id": str(active_user.pk),
                "group": "ongoing",
            },
        ).json()
        assert [(row["id"], row["status"]) for row in history["data"]] == [
            (str(member.pk), "frozen")
        ]
    assert (
        cms.get(
            MEMBERSHIPS,
            {
                "user_id": str(active_user.pk),
                "group": "history",
            },
        ).json()["data"]
        == []
    )
    other.refresh_from_db()
    assert other.status == "ended"  # Scoped history never refreshes this User.


@pytest.mark.parametrize(
    "query",
    [
        "user_id=",
        "user_id=%20",
        "user_id=invalid",
        "user_id=&user_id=",
        "user_id=00000000-0000-0000-0000-000000000001&user_id=00000000-0000-0000-0000-000000000002",
    ],
)
@pytest.mark.parametrize("endpoint", [ORDERS, MEMBERSHIPS])
def test_explicit_owner_query_cannot_be_omitted_or_repeated(cms, endpoint, query):
    order_row(user_row(name="Must not leak global order"))
    response = cms.get(f"{endpoint}?{query}")
    assert response.status_code == 400
    assert response["Cache-Control"] == "private, no-store"
    assert "data" not in response.json()


@pytest.mark.parametrize(
    ("endpoint", "query"),
    [
        (USERS, "include_csa="),
        (USERS, "include_csa=true&csa_status="),
        (USERS, "include_csa=false&csa_status="),
        (USERS, "include_csa=true&locale="),
        (MEMBERSHIPS, "group="),
        (MEMBERSHIPS, "user_id=00000000-0000-0000-0000-000000000001&group="),
        (MEMBERSHIPS, "group=ongoing&user_id="),
        (MEMBERSHIPS, "user_id=00000000-0000-0000-0000-000000000001&group=history&group=ongoing"),
    ],
)
def test_explicit_blank_new_query_values_are_invalid(cms, endpoint, query):
    assert cms.get(f"{endpoint}?{query}").status_code == 400


def test_omitted_owner_and_intentional_blank_filters_keep_existing_contract(cms, active_user):
    other = user_row(name="Other owner")
    order_row(active_user)
    order_row(other)
    order_row(None)
    global_orders = cms.get(ORDERS, {"search": ""})
    assert global_orders.status_code == 200 and global_orders.json()["meta"]["total"] == 3
    scoped = cms.get(ORDERS, {"user_id": str(active_user.pk), "search": ""})
    assert scoped.status_code == 200 and scoped.json()["meta"]["total"] == 1
    users = cms.get(USERS, {"search": "", "status": ""})
    assert users.status_code == 200 and users.json()["meta"]["total"] == 2
    assert cms.get(MEMBERSHIPS, {"search": ""}).status_code == 200
    assert cms.get("/api/v1/store-orders", {"user_id": ""}).status_code == 400
    assert cms.get("/api/v1/store-orders", {"user_id": str(other.pk)}).status_code == 400
