"""Reading coins: the buyer their own, an Admin anyone's. Nothing writes them over HTTP."""

import uuid

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from commerce.coins import change_coins
from commerce.models import CoinAccount, StoreOrder
from content.models import AdminCreationReceipt
from tests.admin_user_helpers import user_row
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_orders import supported_area as supported_area
from tests.test_store_workflow import checkout
from tests.test_store_workflow_api import admin as admin

pytestmark = pytest.mark.django_db
MINE = "/api/v1/coins"


def admin_url(user):
    return f"/api/v1/admin/users/{user.pk}/coins"


@pytest.fixture
def order(store_product, payment_settings):
    return checkout(store_product)[0]


@pytest.fixture
def buyer(access_token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


@pytest.fixture
def other_user(db):
    return user_row(name="Khách khác")


def change(user, order, kind, amount, actor=None):
    return change_coins(
        user=user,
        kind=kind,
        amount=amount,
        order=order,
        actor=actor,
        idempotency_key=uuid.uuid4(),
    )


def test_a_buyer_reads_only_their_own_coins(buyer, active_user, other_user, order):
    change(other_user, order, "return_refund", 7_000)
    change(active_user, order, "return_refund", 115_000)
    spent = change(active_user, order, "order_payment", -80_000)

    response = buyer.get(MINE)

    assert response.status_code == 200
    body = response.json()
    assert [row["amount"] for row in body["data"]] == [-80_000, 115_000]
    assert body["data"][0] == {
        "id": str(spent.pk),
        "kind": "order_payment",
        "amount": -80_000,
        "order": {"id": str(order.pk), "reference_code": order.reference_code},
        "by_shop": False,
        "created_at": spent.created_at.isoformat(),
    }
    assert body["meta"] == {"page": 1, "page_size": 30, "total": 2, "balance": 35_000}
    assert response["Cache-Control"] == "private, no-store"


def test_no_coins_reads_as_zero(buyer):
    body = buyer.get(MINE).json()
    assert body["data"] == []
    assert body["meta"]["balance"] == 0
    assert not CoinAccount.objects.exists()


def test_the_admin_reads_a_buyers_coins_with_the_actor(
    admin, active_user, other_user, order, django_assert_max_num_queries
):
    for amount in (1_000, 2_000, 3_000):
        change(other_user, order, "return_refund", amount, actor=active_user)
    change(other_user, order, "order_payment", -500)
    with django_assert_max_num_queries(8):
        body = admin.get(admin_url(other_user)).json()
    assert body["meta"]["balance"] == 5_500
    assert body["data"][0]["actor"] is None
    assert body["data"][1]["actor"] == {"id": str(active_user.pk), "name": active_user.name}


def test_an_order_the_shop_placed_is_marked(buyer, active_user, order):
    receipt = AdminCreationReceipt.objects.create(
        actor=active_user, action="create_store_order", key=uuid.uuid4()
    )
    StoreOrder.objects.filter(pk=order.pk).update(
        source="admin", admin_creation_receipt=receipt, admin_initial_status="preparing"
    )
    change(active_user, order, "return_refund", 5_000)
    change(active_user, order, "order_payment", -5_000)
    change(active_user, order, "order_release", 5_000)

    rows = {row["kind"]: row["by_shop"] for row in buyer.get(MINE).json()["data"]}

    assert rows == {"return_refund": False, "order_payment": True, "order_release": False}


def test_a_deleted_order_keeps_its_code_but_has_no_page(buyer, active_user, order):
    change(active_user, order, "return_refund", 5_000)
    StoreOrder.all_objects.filter(pk=order.pk).update(deleted_at=timezone.now())
    row = buyer.get(MINE).json()["data"][0]
    assert row["order"] == {"id": None, "reference_code": order.reference_code}


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_coins_cannot_be_written(buyer, admin, other_user, method):
    assert getattr(buyer, method)(MINE, {}, format="json").status_code == 405
    assert getattr(admin, method)(admin_url(other_user), {}, format="json").status_code == 405


def test_other_accounts_cannot_read_the_admin_view(buyer, active_user, other_user):
    active_user.groups.clear()
    assert buyer.get(admin_url(other_user)).status_code == 403
    assert APIClient().get(MINE).status_code == 401
    assert APIClient().get(admin_url(other_user)).status_code == 401


def test_an_unknown_user_is_not_found(admin):
    assert admin.get(f"/api/v1/admin/users/{uuid.uuid4()}/coins").status_code == 404


def test_the_second_page_has_the_older_rows(buyer, active_user, order):
    for _ in range(31):
        change(active_user, order, "return_refund", 1)
    first, second = (buyer.get(f"{MINE}?page={page}").json() for page in (1, 2))
    assert (len(first["data"]), len(second["data"])) == (30, 1)
    assert not {row["id"] for row in first["data"]} & {row["id"] for row in second["data"]}
    assert second["meta"]["balance"] == 31
