"""Completed approval replay is a read of preserved history, never a new purchase."""

import pytest
from django.utils import timezone

from identity.models import AccountStatus
from identity.services import transition_account
from memberships.models import (
    CSAContract,
    CSAContractVersion,
    CSAPurchasePayment,
    CSAPurchaseRequest,
    Membership,
)
from memberships.purchases import (
    AuthAccountInactive,
    PurchaseAdminWorkflowConflict,
    approve_csa_purchase_request,
)
from tests.test_csa_purchase_admin_api import (
    admin_api as admin_api,
)
from tests.test_csa_purchase_admin_api import (
    package_and_option as package_and_option,
)
from tests.test_csa_purchase_admin_api import (
    payment_settings as payment_settings,
)
from tests.test_csa_purchase_admin_api import (
    purchase_admin_bank_directory as purchase_admin_bank_directory,
)
from tests.test_csa_purchase_admin_api import (
    request_factory as request_factory,
)
from tests.test_csa_purchase_admin_api import (
    request_url,
)


def history(item):
    from identity.models import AuditLog

    return {
        "request": CSAPurchaseRequest.objects.filter(pk=item.pk).values().get(),
        "memberships": list(Membership.objects.order_by("pk").values()),
        "contracts": list(CSAContract.objects.order_by("pk").values()),
        "versions": list(CSAContractVersion.objects.order_by("pk").values()),
        "payments": list(CSAPurchasePayment.objects.order_by("pk").values()),
        "audit": list(AuditLog.objects.order_by("pk").values()),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("purchaser_state", ["active", "suspended", "retained_guest"])
def test_completed_approval_replay_preserves_history(
    admin_api, request_factory, active_user, monkeypatch, purchaser_state
):
    import memberships.purchases as purchases

    item = request_factory()
    response = admin_api.post(
        request_url(item, "approve"),
        {"start_date": str(timezone.localdate())},
        format="json",
    )
    assert response.status_code == 200
    item.refresh_from_db()
    owner = item.user
    if purchaser_state == "suspended":
        transition_account(owner, AccountStatus.SUSPENDED)
    elif purchaser_state == "retained_guest":
        # Model the retained settled record's original NULL provenance, never
        # infer or assign a new purchaser. Existing Membership owner stays exact.
        CSAPurchaseRequest.objects.filter(pk=item.pk).update(user_id=None)
        item.refresh_from_db()
    before = history(item)

    def forbidden(*args, **kwargs):
        raise AssertionError("Completed replay attempted a new approval side effect")

    monkeypatch.setattr(purchases, "assign_membership", forbidden)
    monkeypatch.setattr(purchases, "issue_contract_version", forbidden)
    monkeypatch.setattr(purchases, "confirm_locked_csa_payment", forbidden)
    replay = admin_api.post(
        request_url(item, "approve"),
        {"start_date": str(timezone.localdate() + timezone.timedelta(days=365))},
        format="json",
    )
    assert replay.status_code == 200
    assert history(item) == before
    owner.refresh_from_db()
    expected_status = (
        AccountStatus.SUSPENDED if purchaser_state == "suspended" else AccountStatus.ACTIVE
    )
    assert owner.status == expected_status


@pytest.mark.django_db
def test_new_approval_still_rejects_suspended_purchaser(request_factory, active_user):
    item = request_factory()
    transition_account(item.user, AccountStatus.SUSPENDED)
    before = history(item)
    with pytest.raises(AuthAccountInactive):
        approve_csa_purchase_request(
            request_id=item.pk, start_date=item.created_at.date(), actor=active_user
        )
    assert history(item) == before


@pytest.mark.django_db
def test_completed_replay_does_not_bypass_real_owner_mismatch(
    admin_api, request_factory, active_user
):
    item = request_factory()
    response = admin_api.post(
        request_url(item, "approve"),
        {"start_date": str(timezone.localdate())},
        format="json",
    )
    assert response.status_code == 200
    item.refresh_from_db()
    Membership.objects.filter(pk=item.membership_id).update(user=active_user)
    before = history(item)
    with pytest.raises(PurchaseAdminWorkflowConflict):
        approve_csa_purchase_request(
            request_id=item.pk, start_date=item.created_at.date(), actor=active_user
        )
    assert history(item) == before


@pytest.mark.django_db
@pytest.mark.parametrize("storage_failure", ["missing", "unavailable"])
def test_completed_suspended_replay_retains_storage_integrity_checks(
    admin_api, request_factory, active_user, monkeypatch, storage_failure
):
    from types import SimpleNamespace

    from memberships.contract_pdfs import CSAContractPDFStorageError

    item = request_factory()
    response = admin_api.post(
        request_url(item, "approve"),
        {"start_date": str(timezone.localdate())},
        format="json",
    )
    assert response.status_code == 200
    item.refresh_from_db()
    transition_account(item.user, AccountStatus.SUSPENDED)
    before = history(item)

    def exists(_key):
        if storage_failure == "unavailable":
            raise OSError("storage unavailable")
        return False

    monkeypatch.setattr(
        "memberships.purchases.get_contract_pdf_storage",
        lambda: SimpleNamespace(exists=exists),
    )
    with pytest.raises(CSAContractPDFStorageError):
        approve_csa_purchase_request(
            request_id=item.pk, start_date=timezone.localdate(), actor=active_user
        )
    assert history(item) == before
