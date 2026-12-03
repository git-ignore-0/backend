# ruff: noqa: E501
# These assertions intentionally retain the document-mandated clauses verbatim.
import threading
import uuid

import pytest
from django.core.cache import cache
from django.db import close_old_connections, connection
from rest_framework.test import APIClient

from commerce.models import ShippingAddress
from identity.models import User
from members.models import MemberProfile
from memberships.banks import BankDirectoryUnavailable
from memberships.models import (
    CSAContract,
    CSAPurchaseRequest,
    CSAPurchaseRequestStatus,
    CSATermsClause,
    CSATermsDocument,
    Membership,
    MembershipPackage,
    MembershipPackagePriceOption,
    QuotaPolicy,
)
from memberships.purchases import (
    PurchaseRequestConflict,
    create_csa_purchase_request,
    update_membership_payment_settings,
)
from memberships.terms import (
    InvalidCSATerms,
    canonical_csa_terms_hash,
    get_csa_terms,
    get_current_csa_terms,
    publish_csa_terms,
    validate_csa_terms_snapshot,
)
from tests.csa_user_helpers import purchase_client as purchase_client
from tests.csa_user_helpers import purchase_user as purchase_user

CREATE_URL = "/api/v1/public/csa-purchase-requests"
TEST_BANK = {
    "bin": "970436",
    "name": "Ngân hàng TMCP Ngoại Thương Việt Nam",
    "short_name": "Vietcombank",
    "code": "VCB",
}


@pytest.fixture(autouse=True)
def public_purchase_test_isolation(monkeypatch, default_supported_shipping_area):
    cache.clear()
    monkeypatch.setattr("memberships.banks.get_transfer_banks", lambda: [TEST_BANK])
    yield
    assert Membership.objects.count() == 0
    assert CSAContract.objects.count() == 0
    cache.clear()


@pytest.fixture
def package_and_option():
    package = MembershipPackage.objects.create(
        name="Gói CSA Online",
        description="Rau theo mùa",
        quota_policy=QuotaPolicy.ROLLOVER,
    )
    option = MembershipPackagePriceOption.objects.create(
        package=package,
        duration_months=3,
        monthly_price_vnd=400_000,
    )
    return package, option


@pytest.fixture
def payment_settings():
    return update_membership_payment_settings(
        bank_bin=TEST_BANK["bin"],
        bank_name=TEST_BANK["name"],
        account_number="123456789",
        account_name="NATURAL FARMING VIETNAM",
        direct_transfer_enabled=True,
    )


@pytest.fixture
def complete_member_profile(active_user):
    active_user.login_phone_number = "0901234567"
    active_user.save(update_fields=["login_phone_number"])
    MemberProfile.objects.create(
        user=active_user,
        phone_number="0901234567",
        province_code="66",
        ward_code="22015",
        address="Địa chỉ từ Auth Account",
    )
    return ShippingAddress.objects.create(
        user=active_user,
        recipient_name="Người nhận giao hàng",
        phone_number="+84901234567",
        province_code="66",
        ward_code="22015",
        address="Địa chỉ giao hàng",
    )


@pytest.fixture
def valid_payload(package_and_option):
    package, option = package_and_option
    terms = get_current_csa_terms("vi")
    return {
        "package_id": str(package.pk),
        "price_option_id": str(option.pk),
        "terms_accepted": True,
        "terms_version": terms["version"],
        "terms_hash": terms["hash"],
    }


def terms_acceptance(locale="vi"):
    terms = get_current_csa_terms(locale)
    return {"terms_version": terms["version"], "terms_hash": terms["hash"]}


@pytest.mark.django_db
def test_direct_purchase_requires_terms_version_and_hash(
    purchase_client, valid_payload, payment_settings
):
    payload = {
        key: value
        for key, value in valid_payload.items()
        if key not in {"terms_version", "terms_hash"}
    }

    response = purchase_client.post(CREATE_URL, payload, format="json")

    assert response.status_code == 400
    assert set(response.json()["errors"][0]["fields"]) == {"terms_hash", "terms_version"}


def bearer_client(access_token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


def confirm_url(request_id):
    return f"/api/v1/public/csa-purchase-requests/{request_id}/confirm-payment"


@pytest.mark.django_db
def test_terms_validation_rejects_a_noncanonical_hash():
    terms = get_current_csa_terms("vi")
    with pytest.raises(InvalidCSATerms):
        validate_csa_terms_snapshot(
            version=terms["version"],
            locale=terms["locale"],
            content=terms["content"],
            content_hash="0" * 64,
        )


@pytest.mark.django_db
def test_current_v2_terms_match_the_document_without_changing_v1():
    from memberships.terms import CSA_TERMS_V1, CSA_TERMS_V2, get_csa_terms

    expected = {
        "vi": [
            "Canh tác tự nhiên — không dùng thuốc trừ sâu, thuốc diệt cỏ hay thuốc diệt nấm; bón phân từ sản phẩm lên men hữu cơ; kiểm soát sâu bệnh bằng côn trùng có ích, luân canh và quản lý đất hợp lý.",
            "Mỗi tuần tôi chọn từ danh sách CSA của tuần đó (sản phẩm có ký hiệu “|C”). Danh sách chỉ hiển thị những gì đã sẵn sàng, nên món tôi chọn không bao giờ hết hàng.",
            "Tôi có thể phối hợp cả ba nhóm — rau ăn lá; rau thơm; và củ, quả & rau — trong hạn mức mỗi nhóm theo gói (1 người: 10 · 2–3 người: 20 · 4–7 người: 30 món mỗi nhóm, mỗi tuần).",
            "Các loại thực phẩm thay đổi theo tuần, tùy mùa vụ, thời tiết và thu hoạch.",
            "Nếu một món sắp hết, nông trại có thể thay bằng món tươi tương đương và sẽ báo cho tôi trước.",
            "Phần của tôi được giao miễn phí đến địa chỉ đã đăng ký vào mỗi thứ Sáu, trong vòng 24 giờ sau thu hoạch, khoảng 8:00–18:00. Tôi sẽ giữ liên lạc trong ngày giao; nếu không liên lạc được, việc giao và chất lượng sản phẩm ngày hôm sau thuộc trách nhiệm của tôi. Nông trại không chịu trách nhiệm về sự cố từ đơn vị vận chuyển bên thứ ba nhưng sẽ hỗ trợ giải quyết.",
            "Tôi có thể tạm dừng hoặc bỏ qua một tuần (ví dụ khi đi xa) bằng cách báo trước cho nông trại.",
            "Nông trại liên hệ với tôi chủ yếu qua Zalo/WhatsApp, và cập nhật các loại rau có sẵn mỗi tuần trên trang web. Tôi sẽ báo mọi thay đổi về địa chỉ hoặc thông tin liên hệ, và có thể gửi nhận xét bất cứ lúc nào.",
            "Tôi đồng ý được thêm vào nhóm trò chuyện chung của tất cả thành viên trên Zalo và/hoặc WhatsApp.",
            "Nông trại có thể điều chỉnh một số phần của thỏa thuận này (cách trồng và giao hàng) theo thời gian, và sẽ thông báo cho tôi trước khi thay đổi.",
            "Trong phạm vi pháp luật cho phép, tôi miễn trừ trách nhiệm cho Natural Farming Vietnam, chủ sở hữu, đại lý và nhân viên đối với các khiếu nại hay thiệt hại liên quan đến tài sản nông trại, việc giao/nhận hàng, hoặc tư cách thành viên của tôi.",
        ],
        "en": [
            "Naturally farmed — grown with no pesticides, herbicides, or fungicides; fertilized with fermented organic inputs; pests managed with beneficial insects, crop rotation, and healthy soil.",
            "Each week I choose from that week's CSA list (items marked “|C”). The list shows only what's ready, so nothing I pick is out of stock.",
            "I can mix any of the three groups — leafy greens; herbs; and roots, fruits & vegetables — up to my plan's limit per group (1 person: 10 · 2–3 people: 20 · 4–7 people: 30 items per group, each week).",
            "What's offered changes each week with the season, weather, and harvest.",
            "If something runs low, the farm may substitute an equally fresh item and will let me know first.",
            "My share is delivered free to my registered address every Friday, within 24 hours of harvest, roughly 8:00–18:00. I will stay reachable on delivery day; if I cannot be reached, next-day delivery and product quality are my responsibility. The farm is not liable for third-party courier problems but will help resolve them.",
            "I can skip or pause a week (for example, when traveling) by telling the farm in advance.",
            "The farm contacts me mainly by Zalo/WhatsApp, and posts each week's available crops on the website. I will report any change to my address or contact details, and I am welcome to send feedback anytime.",
            "I agree to be added to a group chat of all members on Zalo and/or WhatsApp.",
            "The farm may adjust parts of this agreement (how it grows and delivers) over time, and will notify me before any change.",
            "To the extent permitted by law, I release Natural Farming Vietnam, its owner, agents, and employees from liability for claims or damages relating to farm property, delivery/pickup, or my membership.",
        ],
    }

    for locale, items in expected.items():
        old = get_csa_terms(version=CSA_TERMS_V1, locale=locale)
        current = get_csa_terms(version=CSA_TERMS_V2, locale=locale)
        assert old["hash"] != current["hash"]
        assert [section["paragraphs"][0] for section in current["content"]["sections"]] == items
        assert all(not section["heading"] for section in current["content"]["sections"])


@pytest.mark.django_db
def test_legacy_v2_terms_snapshot_remains_valid():
    import memberships.terms as terms_module
    from memberships.terms import CSA_TERMS_V2

    legacy_content = terms_module._CSA_TERMS_LEGACY_CONTENT[CSA_TERMS_V2]["vi"]
    validate_csa_terms_snapshot(
        version=CSA_TERMS_V2,
        locale="vi",
        content=legacy_content,
        content_hash=canonical_csa_terms_hash(legacy_content),
    )


@pytest.mark.django_db
def test_v1_purchase_terms_remain_valid_after_v2_becomes_current(valid_payload, payment_settings):
    item = get_csa_terms(version="CSA_TERMS_V1", locale="vi")
    validate_csa_terms_snapshot(
        version=item["version"],
        locale=item["locale"],
        content=item["content"],
        content_hash=item["hash"],
    )


@pytest.mark.parametrize("terms_accepted", [None, False, "true", 1])
@pytest.mark.django_db
def test_purchase_requires_strict_boolean_terms_acceptance(
    purchase_client, terms_accepted, valid_payload, payment_settings
):
    payload = {**valid_payload}
    if terms_accepted is None:
        payload.pop("terms_accepted")
    else:
        payload["terms_accepted"] = terms_accepted

    response = purchase_client.post(CREATE_URL, payload, format="json")

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "csa_purchase_terms_required"
    assert "terms_accepted" in response.json()["errors"][0]["fields"]
    assert CSAPurchaseRequest.objects.count() == 0


@pytest.mark.django_db
def test_authenticated_user_must_accept_terms(
    package_and_option,
    payment_settings,
    complete_member_profile,
    access_token,
):
    package, option = package_and_option
    response = bearer_client(access_token).post(
        CREATE_URL,
        {"package_id": str(package.pk), "price_option_id": str(option.pk)},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "csa_purchase_terms_required"
    assert not CSAPurchaseRequest.objects.exists()


@pytest.mark.parametrize("locale", ["vi", "en"])
@pytest.mark.django_db
def test_purchase_snapshots_the_server_terms_for_supported_locale(
    purchase_client, locale, valid_payload, payment_settings
):
    response = purchase_client.post(
        CREATE_URL,
        {**valid_payload, "terms_locale": locale, **terms_acceptance(locale)},
        format="json",
    )

    assert response.status_code == 201
    purchase = CSAPurchaseRequest.objects.get(pk=response.json()["data"]["id"])
    expected = get_current_csa_terms(locale)
    assert purchase.terms_version == expected["version"]
    assert purchase.terms_locale == expected["locale"]
    assert purchase.terms_snapshot == expected["content"]
    assert purchase.terms_hash == expected["hash"]


@pytest.mark.django_db
def test_purchase_rejects_unknown_terms_locale(purchase_client, valid_payload, payment_settings):
    response = purchase_client.post(
        CREATE_URL,
        {**valid_payload, "terms_locale": "fr"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "invalid_csa_purchase_request"
    assert "terms_locale" in response.json()["errors"][0]["fields"]


@pytest.mark.django_db
def test_purchase_never_trusts_client_terms_content(
    purchase_client, valid_payload, payment_settings
):
    response = purchase_client.post(
        CREATE_URL,
        {**valid_payload, "terms_content": "client-controlled"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "invalid_csa_purchase_request"
    assert "terms_content" in response.json()["errors"][0]["fields"]
    assert not CSAPurchaseRequest.objects.exists()


@pytest.mark.django_db
def test_purchase_terms_snapshot_does_not_follow_a_new_current_version(
    purchase_client, valid_payload, payment_settings
):
    created = purchase_client.post(CREATE_URL, valid_payload, format="json")
    purchase = CSAPurchaseRequest.objects.get(pk=created.json()["data"]["id"])
    original_content = purchase.terms_snapshot
    original_hash = purchase.terms_hash
    version_three = CSATermsDocument.objects.create(
        version="CSA_TERMS_V3", title_vi="Điều khoản V3", title_en="Terms V3"
    )
    CSATermsClause.objects.create(
        document=version_three,
        key="delivery",
        heading_vi="Giao hàng",
        heading_en="Delivery",
        paragraphs_vi=["Điều khoản mới."],
        paragraphs_en=["New terms."],
    )
    publish_csa_terms(version_three, actor=None, expected_revision=1)

    assert get_current_csa_terms("vi")["version"] == "CSA_TERMS_V3"
    purchase.refresh_from_db()
    assert purchase.terms_version == "CSA_TERMS_V2"
    assert purchase.terms_snapshot == original_content
    assert purchase.terms_hash == original_hash


@pytest.mark.django_db
def test_direct_purchase_rejects_terms_that_changed_before_submit(
    purchase_client, valid_payload, payment_settings
):
    accepted = get_current_csa_terms("vi")
    next_terms = CSATermsDocument.objects.create(
        version="CSA_TERMS_NEXT", title_vi="Điều khoản mới", title_en="New terms"
    )
    CSATermsClause.objects.create(
        document=next_terms,
        key="delivery",
        heading_vi="Giao hàng",
        heading_en="Delivery",
        paragraphs_vi=["Điều khoản mới."],
        paragraphs_en=["New terms."],
    )
    publish_csa_terms(next_terms, actor=None, expected_revision=1)

    response = purchase_client.post(
        CREATE_URL,
        {
            **valid_payload,
            "terms_version": accepted["version"],
            "terms_hash": accepted["hash"],
        },
        format="json",
    )

    assert response.status_code == 409
    assert response.json() == {"errors": [{"code": "csa_purchase_terms_changed"}]}
    assert not CSAPurchaseRequest.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("has_email", [True, False], ids=["email", "no-email"])
def test_authenticated_user_creates_only_their_own_request(
    package_and_option,
    payment_settings,
    active_user,
    complete_member_profile,
    access_token,
    has_email,
    mailoutbox,
):
    if not has_email:
        active_user.emailaddress_set.all().delete()
        active_user.email = None
        active_user.login_phone_number = "0987654321"
        active_user.save(update_fields=["email", "login_phone_number"])
    package, option = package_and_option
    response = bearer_client(access_token).post(
        CREATE_URL,
        {
            "package_id": str(package.pk),
            "price_option_id": str(option.pk),
            "terms_accepted": True,
            **terms_acceptance(),
        },
        format="json",
    )

    assert response.status_code == 201
    data = response.json()["data"]
    purchase = CSAPurchaseRequest.objects.get(pk=data["id"])
    assert purchase.user == active_user
    assert purchase.name_snapshot == active_user.name
    assert purchase.phone_e164 == active_user.login_phone_number
    assert purchase.province_code_snapshot == complete_member_profile.province_code
    assert purchase.ward_code_snapshot == complete_member_profile.ward_code
    assert purchase.address_snapshot == complete_member_profile.address
    assert purchase.email_snapshot == active_user.email
    assert "guest_confirmation_token" not in data
    assert not mailoutbox


@pytest.mark.django_db
def test_authenticated_request_snapshots_without_updating_auth_or_live_data(
    package_and_option,
    payment_settings,
    active_user,
    complete_member_profile,
    access_token,
):
    package, option = package_and_option
    original_user_name = active_user.name
    original_profile_values = (
        complete_member_profile.phone_number,
        complete_member_profile.province_code,
        complete_member_profile.ward_code,
        complete_member_profile.address,
    )
    response = bearer_client(access_token).post(
        CREATE_URL,
        {
            "package_id": str(package.pk),
            "price_option_id": str(option.pk),
            "terms_accepted": True,
            "zalo_whatsapp": "zalo-member",
            **terms_acceptance(),
        },
        format="json",
    )
    purchase = CSAPurchaseRequest.objects.get(pk=response.json()["data"]["id"])
    active_user.refresh_from_db()
    complete_member_profile.refresh_from_db()
    assert active_user.name == original_user_name
    assert (
        complete_member_profile.phone_number,
        complete_member_profile.province_code,
        complete_member_profile.ward_code,
        complete_member_profile.address,
    ) == original_profile_values

    active_user.name = "Tên mới sau khi mua"
    active_user.email = "new-email@example.com"
    active_user.save(update_fields=["name", "email", "updated_at"])
    complete_member_profile.phone_number = "0987654321"
    complete_member_profile.address = "Địa chỉ mới"
    complete_member_profile.save(update_fields=["phone_number", "address", "updated_at"])
    package.name = "Tên gói mới"
    package.save(update_fields=["name", "updated_at"])
    option.monthly_price_vnd = 900_000
    option.save(update_fields=["monthly_price_vnd", "updated_at"])
    payment_settings.account_number = "987654321"
    payment_settings.save(update_fields=["account_number", "updated_at"])
    purchase.refresh_from_db()

    assert purchase.name_snapshot == original_user_name
    assert purchase.email_snapshot != active_user.email
    assert purchase.phone_e164 == "+84901234567"
    assert purchase.address_snapshot == original_profile_values[3]
    assert purchase.package_name_snapshot == "Gói CSA Online"
    assert purchase.amount_snapshot == 1_200_000
    assert purchase.account_number_snapshot == "123456789"
    assert purchase.zalo_whatsapp_snapshot == "zalo-member"
    active_user.refresh_from_db()
    complete_member_profile.refresh_from_db()
    assert active_user.name == "Tên mới sau khi mua"
    assert complete_member_profile.phone_number == "0987654321"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Tên giả"),
        ("phone", "0988888888"),
        ("province_code", "01"),
        ("ward_code", "00004"),
        ("address", "Địa chỉ giả"),
        ("email", "fake@example.com"),
    ],
)
def test_authenticated_purchase_rejects_retired_identity_fields(
    valid_payload,
    payment_settings,
    active_user,
    complete_member_profile,
    access_token,
    field,
    value,
):
    identity_before = (active_user.name, active_user.login_phone_number, active_user.email)
    address_before = (
        complete_member_profile.province_code,
        complete_member_profile.ward_code,
        complete_member_profile.address,
        complete_member_profile.updated_at,
    )
    response = bearer_client(access_token).post(
        CREATE_URL,
        {
            **valid_payload,
            field: value,
            "zalo_whatsapp": "zalo-contact",
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "invalid_csa_purchase_request"
    assert field in response.json()["errors"][0]["fields"]
    assert not CSAPurchaseRequest.objects.exists()
    active_user.refresh_from_db()
    complete_member_profile.refresh_from_db()
    assert (active_user.name, active_user.login_phone_number, active_user.email) == identity_before
    assert (
        complete_member_profile.province_code,
        complete_member_profile.ward_code,
        complete_member_profile.address,
        complete_member_profile.updated_at,
    ) == address_before


@pytest.mark.parametrize(
    "missing_field",
    ["address_record", "name", "login_phone_number", "province_code", "ward_code", "address"],
)
@pytest.mark.django_db
def test_authenticated_user_with_incomplete_delivery_address_is_rejected(
    missing_field,
    package_and_option,
    payment_settings,
    active_user,
    complete_member_profile,
    access_token,
):
    package, option = package_and_option
    if missing_field == "address_record":
        complete_member_profile.delete()
    elif missing_field in {"name", "login_phone_number"}:
        setattr(active_user, missing_field, "")
        active_user.save(update_fields=[missing_field])
    else:
        setattr(complete_member_profile, missing_field, "")
        complete_member_profile.save(update_fields=[missing_field, "updated_at"])

    response = bearer_client(access_token).post(
        CREATE_URL,
        {
            "package_id": str(package.pk),
            "price_option_id": str(option.pk),
            "terms_accepted": True,
            **terms_acceptance(),
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["errors"][0]["code"] == "csa_purchase_auth_account_incomplete"
    assert "delivery address" in response.json()["errors"][0]["message"].lower()
    assert CSAPurchaseRequest.objects.count() == 0


@pytest.mark.django_db
def test_csa_uses_account_contact_when_shared_address_has_only_location(
    package_and_option, payment_settings, active_user, complete_member_profile, access_token
):
    package, option = package_and_option
    ShippingAddress.objects.filter(pk=complete_member_profile.pk).update(
        recipient_name="", phone_number=""
    )
    active_user.login_phone_number = "0987654321"
    active_user.save(update_fields=["login_phone_number"])

    response = bearer_client(access_token).post(
        CREATE_URL,
        {
            "package_id": str(package.pk),
            "price_option_id": str(option.pk),
            "terms_accepted": True,
            **terms_acceptance(),
        },
        format="json",
    )

    assert response.status_code == 201
    purchase = CSAPurchaseRequest.objects.get(pk=response.json()["data"]["id"])
    assert purchase.name_snapshot == active_user.name
    assert purchase.phone_e164 == "+84987654321"
    assert purchase.address_snapshot == complete_member_profile.address


@pytest.mark.django_db
def test_authenticated_user_cannot_use_another_users_phone(
    valid_payload,
    payment_settings,
    complete_member_profile,
    access_token,
):
    other_user = User.objects.create_user(
        email="other-csa-buyer@example.com",
        name="Other buyer",
        password="StrongPassword12",
    )
    other_profile = MemberProfile.objects.create(
        user=other_user,
        phone_number="0988888888",
        province_code="01",
        ward_code="00004",
        address="Địa chỉ người khác",
    )

    response = bearer_client(access_token).post(
        CREATE_URL,
        {
            **valid_payload,
            "phone": other_profile.phone_number,
            "name": other_user.name,
            "province_code": other_profile.province_code,
            "ward_code": other_profile.ward_code,
            "address": other_profile.address,
        },
        format="json",
    )

    assert response.status_code == 400
    assert set(response.json()["errors"][0]["fields"]) == {
        "phone",
        "name",
        "province_code",
        "ward_code",
        "address",
    }
    assert not CSAPurchaseRequest.objects.exists()
    complete_member_profile.refresh_from_db()
    assert complete_member_profile.phone_number == "+84901234567"


@pytest.mark.django_db
def test_authenticated_user_cannot_submit_another_user_id(
    valid_payload, payment_settings, access_token
):
    payload = {**valid_payload, "user_id": str(uuid.uuid4())}

    response = bearer_client(access_token).post(CREATE_URL, payload, format="json")

    assert response.status_code == 400
    error = response.json()["errors"][0]
    assert error["code"] == "invalid_csa_purchase_request"
    assert "user_id" in error["fields"]
    assert CSAPurchaseRequest.objects.count() == 0


@pytest.mark.parametrize("inactive_target", ["package", "option"])
@pytest.mark.django_db
def test_create_rejects_inactive_package_or_option(
    purchase_client, inactive_target, valid_payload, payment_settings, package_and_option
):
    package, option = package_and_option
    target = package if inactive_target == "package" else option
    target.is_active = False
    target.save(update_fields=["is_active", "updated_at"])

    response = purchase_client.post(CREATE_URL, valid_payload, format="json")

    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "csa_purchase_package_unavailable"}]


@pytest.mark.django_db
def test_create_rejects_option_from_another_package(
    purchase_client, valid_payload, payment_settings
):
    other_package = MembershipPackage.objects.create(
        name="Gói khác",
        quota_policy=QuotaPolicy.EXPIRE,
    )
    other_option = MembershipPackagePriceOption.objects.create(
        package=other_package,
        duration_months=6,
        monthly_price_vnd=300_000,
    )

    response = purchase_client.post(
        CREATE_URL,
        {**valid_payload, "price_option_id": str(other_option.pk)},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "csa_purchase_package_unavailable"}]


@pytest.mark.django_db
def test_client_amount_is_ignored_and_payment_snapshot_is_returned(
    purchase_client, valid_payload, payment_settings, package_and_option
):
    package, option = package_and_option
    response = purchase_client.post(CREATE_URL, {**valid_payload, "amount": 1}, format="json")

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["package_snapshot"] == {"id": str(package.pk), "name": package.name}
    assert data["price_option_snapshot"] == {
        "id": str(option.pk),
        "name": "3 months",
        "duration_months": 3,
    }
    assert data["amount"] == "1200000"
    assert data["currency"] == "VND"
    assert data["transfer_content"] == data["request_code"]
    assert data["bank_bin"] == TEST_BANK["bin"]
    assert data["bank_name"] == TEST_BANK["name"]
    assert data["account_number"] == payment_settings.account_number
    assert data["account_name"] == payment_settings.account_name
    assert data["qr_payload"] == {
        "acqId": TEST_BANK["bin"],
        "accountNo": payment_settings.account_number,
        "accountName": payment_settings.account_name,
        "amount": "1200000",
        "addInfo": data["request_code"],
        "format": "text",
        "template": "compact2",
    }


@pytest.mark.django_db
def test_duplicate_open_request_is_rejected_for_the_canonical_owner(
    purchase_client, valid_payload, payment_settings
):
    first = purchase_client.post(CREATE_URL, valid_payload, format="json")
    second = purchase_client.post(CREATE_URL, valid_payload, format="json")

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["errors"] == [{"code": "csa_purchase_request_open_exists"}]
    assert CSAPurchaseRequest.objects.count() == 1


@pytest.mark.django_db
def test_missing_payment_settings_returns_stable_business_error(purchase_client, valid_payload):
    response = purchase_client.post(CREATE_URL, valid_payload, format="json")

    assert response.status_code == 503
    assert response.json()["errors"] == [{"code": "csa_purchase_payment_unavailable"}]
    assert CSAPurchaseRequest.objects.count() == 0


@pytest.mark.django_db
def test_disabled_direct_transfer_returns_stable_business_error(
    purchase_client, valid_payload, payment_settings
):
    payment_settings.direct_transfer_enabled = False
    payment_settings.save(update_fields=["direct_transfer_enabled", "updated_at"])

    response = purchase_client.post(CREATE_URL, valid_payload, format="json")

    assert response.status_code == 503
    assert response.json()["errors"] == [{"code": "csa_purchase_payment_unavailable"}]
    assert CSAPurchaseRequest.objects.count() == 0


@pytest.mark.django_db
def test_unavailable_bank_directory_returns_stable_business_error(
    purchase_client, valid_payload, payment_settings, monkeypatch
):
    def unavailable():
        raise BankDirectoryUnavailable

    monkeypatch.setattr("memberships.banks.get_transfer_banks", unavailable)

    response = purchase_client.post(CREATE_URL, valid_payload, format="json")

    assert response.status_code == 503
    assert response.json()["errors"] == [{"code": "csa_purchase_payment_unavailable"}]


@pytest.mark.django_db
def test_user_confirms_payment_without_guest_credential(
    purchase_client, valid_payload, payment_settings
):
    created = purchase_client.post(CREATE_URL, valid_payload, format="json").json()["data"]

    response = purchase_client.post(
        confirm_url(created["id"]),
        {},
        format="json",
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED
    assert "guest_confirmation_token" not in data
    assert "guest_token_hash" not in data
    purchase = CSAPurchaseRequest.objects.get(pk=created["id"])
    assert purchase.payment_confirmed_at is not None


@pytest.mark.django_db
def test_confirm_response_keeps_original_package_price_and_payment_snapshots(
    purchase_client, valid_payload, payment_settings, package_and_option
):
    package, option = package_and_option
    created = purchase_client.post(CREATE_URL, valid_payload, format="json").json()["data"]
    package.name = "Tên gói đã đổi"
    package.save(update_fields=["name", "updated_at"])
    option.monthly_price_vnd = 900_000
    option.save(update_fields=["monthly_price_vnd", "updated_at"])
    update_membership_payment_settings(
        bank_bin=TEST_BANK["bin"],
        bank_name=TEST_BANK["name"],
        account_number="999999999",
        account_name="NEW ACCOUNT",
        direct_transfer_enabled=True,
    )

    response = purchase_client.post(
        confirm_url(created["id"]),
        {},
        format="json",
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["package_snapshot"]["name"] == "Gói CSA Online"
    assert data["amount"] == "1200000"
    assert data["account_number"] == "123456789"
    assert data["account_name"] == "NATURAL FARMING VIETNAM"


@pytest.mark.django_db
def test_authenticated_user_confirms_their_request_without_guest_token(
    valid_payload, payment_settings, complete_member_profile, access_token
):
    client = bearer_client(access_token)
    created = client.post(CREATE_URL, valid_payload, format="json").json()["data"]

    response = client.post(confirm_url(created["id"]), {}, format="json")

    assert response.status_code == 200
    assert response.json()["data"]["status"] == CSAPurchaseRequestStatus.PAYMENT_CONFIRMED


@pytest.mark.parametrize(
    "blocked_status",
    [
        CSAPurchaseRequestStatus.PAYMENT_CONFIRMED,
        CSAPurchaseRequestStatus.APPROVED,
        CSAPurchaseRequestStatus.REJECTED,
    ],
)
@pytest.mark.django_db
def test_user_cannot_confirm_non_pending_request_again(
    purchase_client, blocked_status, valid_payload, payment_settings
):
    created = purchase_client.post(CREATE_URL, valid_payload, format="json").json()["data"]
    purchase = CSAPurchaseRequest.objects.get(pk=created["id"])
    purchase.status = blocked_status
    purchase.save(update_fields=["status", "updated_at"])

    response = purchase_client.post(
        confirm_url(purchase.pk),
        {},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["errors"] == [{"code": "csa_purchase_request_not_pending"}]


@pytest.mark.skipif(
    not connection.features.has_select_for_update,
    reason="SQLite does not provide row-level SELECT FOR UPDATE semantics",
)
@pytest.mark.django_db(transaction=True)
def test_concurrent_create_cannot_create_two_open_requests(
    purchase_user, package_and_option, payment_settings, csa_terms_documents
):
    package, option = package_and_option
    barrier = threading.Barrier(3)
    outcomes = []

    def create_once():
        close_old_connections()
        try:
            barrier.wait()
            create_csa_purchase_request(
                user=purchase_user,
                package_id=package.pk,
                price_option_id=option.pk,
            )
            outcomes.append("created")
        except PurchaseRequestConflict:
            outcomes.append("conflict")
        finally:
            close_old_connections()

    threads = [threading.Thread(target=create_once) for _index in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == ["conflict", "created"]
    assert CSAPurchaseRequest.objects.filter(phone_e164="+84912345678", open_slot=True).count() == 1


@pytest.mark.django_db
def test_authenticated_direct_purchase_creation_is_throttled(purchase_client):
    cache.clear()
    try:
        responses = [purchase_client.post(CREATE_URL, {}, format="json") for _ in range(6)]
        assert [response.status_code for response in responses[:5]] == [400] * 5
        assert responses[-1].status_code == 429
    finally:
        cache.clear()
