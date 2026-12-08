"""Check Store Order Share against native MySQL collation and row locks."""

from functools import partial

import pytest
from django.db import connection

from commerce.models import StoreOrder
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_order_share import LOOKUP, NOT_FOUND, share, use_share
from tests.test_store_order_share import clear_throttle as clear_throttle
from tests.test_store_workflow_api import admin as admin
from tests.test_store_workflow_api import checkout as checkout
from tests.test_store_workflow_api import payment_settings as payment_settings
from tests.test_store_workflow_api import store_product as store_product
from tests.test_store_workflow_api import supported_area as supported_area

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


def test_concurrent_first_share_returns_one_token(admin, checkout):
    order_id = checkout["id"]
    before = StoreOrder.objects.values().get(pk=order_id)
    assert before["share_token"] is None
    first, second = run_in_lock_order(
        partial(share, admin, order_id),
        partial(share, admin, order_id),
        left_first=True,
        lock_model=StoreOrder,
    )
    token = first.result()
    assert second.result() == token
    assert StoreOrder.objects.values().get(pk=order_id) == {**before, "share_token": token}


def test_share_lookup_checks_exact_match_under_case_insensitive_collation(checkout):
    stored = "A" * 64
    alternate = stored.lower()
    rows = StoreOrder.objects.filter(pk=checkout["id"])
    with connection.cursor() as cursor:
        cursor.execute("SHOW FULL COLUMNS FROM commerce_storeorder LIKE 'share_token'")
        collation = cursor.fetchone()[2]
    assert collation.endswith("_ci")

    # Simulate a noncanonical stored credential and prove that SQL equality
    # alone would accept the wrong bytes when the client submits valid syntax.
    rows.update(share_token=stored)
    assert rows.filter(share_token=alternate).exists()
    response = use_share(LOOKUP, alternate)
    assert response.status_code == 404
    assert response.json() == NOT_FOUND
