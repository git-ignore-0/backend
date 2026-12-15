"""Real canonical account/address fixtures shared by direct-owner CSA tests."""

import uuid

from commerce.models import ShippingAddress, ShippingArea
from config.phones import normalize_vietnam_phone
from identity.models import AccountStatus, User
from memberships.models import (
    MembershipUsageAllocation,
    MembershipUsageLine,
    MembershipUsageOrder,
)


def prepare_csa_user(user, *, province_code="66", ward_code="22015", address="Số 12, ngõ 5"):
    if not user.login_phone_number:
        user.login_phone_number = f"+8490{str(user.pk.int)[-7:].zfill(7)}"
        user.save(update_fields=["login_phone_number"])
    ShippingAddress.objects.get_or_create(
        user=user,
        defaults={
            "province_code": province_code,
            "ward_code": ward_code,
            "address": address,
            "recipient_name": user.name,
            "phone_number": user.login_phone_number,
        },
    )
    ShippingArea.objects.get_or_create(
        ward_code=ward_code,
        defaults={"province_code": province_code, "shipping_fee_vnd": 30000, "is_active": True},
    )
    return user


def create_csa_user(
    *,
    name="CSA User",
    phone_e164=None,
    phone=None,
    province_code="66",
    ward_code="22015",
    address="Số 12, ngõ 5",
    user=None,
    **fields,
):
    """Create accounts explicitly, never infer or match an existing identity."""
    if user is None:
        phone_number = phone_e164 or phone or f"+8490{str(uuid.uuid4().int)[-7:].zfill(7)}"
        user = User.objects.create_user(
            name=name,
            login_phone_number=normalize_vietnam_phone(phone_number),
            status=AccountStatus.ACTIVE,
            **fields,
        )
    return prepare_csa_user(user, province_code=province_code, ward_code=ward_code, address=address)


def ensure_published_csa_terms():
    # Transaction tests flush migration seed data between cases.
    from memberships.models import CSATermsClause, CSATermsDocument
    from memberships.terms import publish_csa_terms

    if not CSATermsDocument.objects.filter(status=CSATermsDocument.Status.PUBLISHED).exists():
        draft = CSATermsDocument.objects.create(
            version="VOUCHER_TEST_TERMS", title_vi="Điều khoản", title_en="Terms"
        )
        CSATermsClause.objects.create(
            document=draft,
            key="delivery",
            heading_vi="Giao hàng",
            heading_en="Delivery",
            paragraphs_vi=["Giao hàng."],
            paragraphs_en=["Delivery."],
        )
        publish_csa_terms(draft, actor=None, expected_revision=1)


def seed_legacy_csa_usage(membership, *, idempotency_key=None, note=""):
    """Seed a previous manual debit for a test membership with one quota row."""
    quota = membership.cycles.get().quotas.get()
    quota.remaining_units -= 1
    quota.save(update_fields=["remaining_units"])
    usage = MembershipUsageOrder.objects.create(
        membership=membership,
        created_by=membership.user,
        idempotency_key=idempotency_key or uuid.uuid4(),
        note=note,
    )
    line = MembershipUsageLine.objects.create(
        order=usage, product_snapshot=quota.product_snapshot, units=1
    )
    MembershipUsageAllocation.objects.create(line=line, cycle_quota=quota, units=1)
    return usage
