"""The Admins' saved list of guests, used to fill in new orders. Orders keep their own snapshot."""

from django.db import IntegrityError, transaction

from commerce.models import GuestContact
from commerce.store_orders import StoreOrderError, _validate_address


def _fields(snapshot):
    """Model fields from the address snapshot an order stores."""
    return {name.removesuffix("_snapshot"): value for name, value in snapshot.items()}


def _write(contact, values):
    snapshot, _area = _validate_address(values)
    for name, value in _fields(snapshot).items():
        setattr(contact, name, value)
    try:
        with transaction.atomic():
            contact.save()
    except IntegrityError as error:
        raise StoreOrderError("store_guest_contact_exists") from error
    return contact


def _locked(contact_id):
    try:
        return GuestContact.objects.select_for_update().get(pk=contact_id)
    except GuestContact.DoesNotExist as error:
        raise StoreOrderError("store_guest_contact_not_found") from error


def create_contact(values):
    return _write(GuestContact(), values)


@transaction.atomic
def update_contact(contact_id, values):
    return _write(_locked(contact_id), values)


@transaction.atomic
def delete_contact(contact_id):
    _locked(contact_id).delete()


def save_from_order(snapshot):
    """One entry per phone: a later order replaces the name and address."""
    fields = _fields(snapshot)
    GuestContact.objects.update_or_create(phone_e164=fields.pop("phone_e164"), defaults=fields)
