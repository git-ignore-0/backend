"""The Admins' saved list of guests, used to fill in new orders. Orders keep their own snapshot."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from commerce.models import GuestContact
from commerce.shipping import UnsupportedShippingArea, save_admin_shipping_address
from commerce.store_orders import StoreOrderError, _validate_address
from content.creation_receipts import CreationIdempotencyConflict, create_with_receipt
from content.models import AdminCreationReceipt
from identity.admin_services import create_account, lock_admin_accounts
from identity.models import User
from identity.phones import normalize_login_phone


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


def _login_phone(phone):
    try:
        return normalize_login_phone(phone)
    except ValidationError as error:
        raise StoreOrderError("store_phone_invalid") from error


def _reject_existing_account(phone):
    owner = User.objects.filter(login_phone_number=phone).first()
    if owner is not None:
        raise StoreOrderError(
            "store_guest_account_exists",
            context={
                "user_id": str(owner.pk),
                "name": owner.name,
                "active": owner.can_access_core(),
            },
        )


def _create_account(*, actor, name, phone, password):
    try:
        return create_account(actor=actor, name=name, login_phone_number=phone, password=password)
    except ValidationError as error:
        # Someone may have registered this number after the check above.
        if "login_phone_number" in error.message_dict:
            _reject_existing_account(phone)
        raise


@transaction.atomic
def create_account_from_contact(*, actor, contact_id, key, values, password):
    """Turn a saved guest into an account with an address, or change nothing.

    `values` are the details on the order form, which may be newer than the saved ones.
    Returns the account and whether this request created it.
    """
    # Lock the actor before the receipt: its foreign key takes a shared lock on the same row.
    current_actor, _ = lock_admin_accounts(actor=actor)

    def create():
        phone = _login_phone(values["phone_number"])
        contact = GuestContact.objects.select_for_update().filter(pk=contact_id).first()
        # Checked under the guest lock, so a concurrent winner is reported as the account it made.
        _reject_existing_account(phone)
        if contact is None:
            raise StoreOrderError("store_guest_contact_not_found")
        if contact.phone_e164 != values["phone_number"]:
            raise StoreOrderError("store_guest_contact_changed")
        user = _create_account(
            actor=current_actor, name=values["recipient_name"], phone=phone, password=password
        )
        try:
            save_admin_shipping_address(
                actor=current_actor,
                user_id=user.pk,
                data={name: values[name] for name in ("province_code", "ward_code", "address")},
                expected_updated_at=None,
            )
        except UnsupportedShippingArea as error:
            raise StoreOrderError("store_shipping_area_unsupported") from error
        contact.delete()
        return user

    try:
        # The password stays out of the payload: its fingerprint would be easy to guess from.
        receipt, created = create_with_receipt(
            actor=current_actor,
            action=AdminCreationReceipt.Action.GUEST_ACCOUNT,
            key=key,
            payload={"contact_id": str(contact_id), **values},
            create=create,
        )
    except CreationIdempotencyConflict as error:
        raise StoreOrderError("store_idempotency_conflict") from error
    return User.objects.get(pk=receipt.resource_id), created
