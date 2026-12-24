"""Single-source lifecycle steps for tests, through the bulk services the CMS uses."""

from uuid import uuid4

from django.contrib.auth.models import Group

from farms.models import FarmProduct
from farms.services import FarmConflict, link_farm_products, remove_farm_products_bulk


def grant_store_approval(user):
    user.groups.add(Group.objects.get_or_create(name="website_admin")[0])


def remove_source(
    *,
    farm_id,
    product_id,
    expected_link_id,
    expected_version,
    actor,
    authorize_write=None,
    contract_version=1,
):
    """Remove one source and return it as stored.

    A conflict is raised as the source rule reported it, without the bulk item context.
    """
    try:
        remove_farm_products_bulk(
            farm_id=farm_id,
            actor=actor,
            idempotency_key=uuid4(),
            items=[
                {
                    "product_id": product_id,
                    "expected_link_id": expected_link_id,
                    "expected_version": expected_version,
                }
            ],
            authorize_write=authorize_write,
            contract_version=contract_version,
        )
    except FarmConflict as error:
        if isinstance(error.__cause__, FarmConflict):
            raise error.__cause__ from None
        raise
    return FarmProduct.objects.select_related("farm", "product").get(
        farm_id=farm_id, product_id=product_id
    )


def readd_source(
    *,
    farm_id,
    product_id,
    expected_link_id,
    expected_version,
    actor,
    idempotency_key=None,
    authorize_write=None,
    contract_version=1,
):
    """Re-add one removed source through the product picker's link service."""
    return link_farm_products(
        farm_id=farm_id,
        actor=actor,
        idempotency_key=idempotency_key or uuid4(),
        items=[
            {
                "product_id": product_id,
                "expected_source": {"id": expected_link_id, "version": expected_version},
            }
        ],
        authorize_write=authorize_write,
        contract_version=contract_version,
    )


def remove_request(client, farm_id, product_id, expected_link_id, expected_version, **extra):
    """Remove one source through the Admin bulk-remove endpoint."""
    return client.post(
        f"/api/v1/admin/farms/{farm_id}/products/bulk-remove",
        {
            "idempotency_key": str(uuid4()),
            "items": [
                {
                    "product_id": str(product_id),
                    "expected_link_id": str(expected_link_id),
                    "expected_version": expected_version,
                }
            ],
        },
        format="json",
        **extra,
    )


def readd_request(client, farm_id, product_id, expected_link_id, expected_version, **extra):
    """Re-add one removed source through the Admin product picker endpoint."""
    return client.post(
        f"/api/v1/admin/farms/{farm_id}/products/bulk",
        {
            "idempotency_key": str(uuid4()),
            "items": [
                {
                    "product_id": str(product_id),
                    "expected_source": {"id": str(expected_link_id), "version": expected_version},
                }
            ],
        },
        format="json",
        **extra,
    )


def delete_farm_request(client, url):
    """DELETE a Farm as the CMS confirms it: with the supply revision of its detail."""
    detail = client.get(url)
    revision = (
        detail.json()["data"]["capabilities"]["delete"]["revision"]
        if detail.status_code == 200
        else "0" * 64
    )
    return client.delete(url, {"expected_revision": revision}, format="json")
