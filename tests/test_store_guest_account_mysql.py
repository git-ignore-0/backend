"""Two Admins turning the same saved guest into an account at real database locks."""

from functools import partial
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.db import connection

from commerce.guest_contacts import create_account_from_contact
from commerce.models import GuestContact
from commerce.store_orders import StoreOrderError
from identity.models import User
from tests.test_product_lifecycle_locking import run_in_lock_order
from tests.test_store_orders import supported_area as supported_area

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "mysql" or not connection.features.has_select_for_update,
        reason="requires MySQL with SELECT FOR UPDATE",
    ),
]


@pytest.mark.parametrize("left_first", [True, False])
def test_two_admins_create_one_account(active_user, supported_area, left_first):
    group, _ = Group.objects.get_or_create(name="website_admin")
    second_admin = User.objects.create_user(
        password="StrongPassword12", name="Admin hai", login_phone_number="+84987654321"
    )
    active_user.groups.add(group)
    second_admin.groups.add(group)
    values = {
        "recipient_name": "Chị Lan",
        "phone_number": "+84912345678",
        "province_code": supported_area.province_code,
        "ward_code": supported_area.ward_code,
        "address": "5 Lê Lợi",
    }
    contact = GuestContact.objects.create(
        phone_e164=values["phone_number"],
        **{name: value for name, value in values.items() if name != "phone_number"},
    )

    def attempt(actor):
        return create_account_from_contact(
            actor=actor,
            contact_id=contact.pk,
            key=uuid4(),
            values=values,
            password="NFV482913",
        )

    left, right = run_in_lock_order(
        partial(attempt, active_user),
        partial(attempt, second_admin),
        left_first=left_first,
        lock_model=GuestContact,
    )
    winner, loser = (left, right) if left_first else (right, left)
    user, created = winner.result()
    assert created is True
    with pytest.raises(StoreOrderError, match="store_guest_account_exists"):
        loser.result()
    assert User.objects.get(login_phone_number=values["phone_number"]) == user
    assert not GuestContact.objects.exists()
