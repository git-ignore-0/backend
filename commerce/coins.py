"""Coins (xu): what an account got back from returns, spendable on Store orders.

1 coin pays 1 VND. Coins change only with an order, through ``change_coins``; there is no
top-up, withdrawal or manual adjustment.
"""

from django.db import transaction

from commerce.models import CoinAccount, CoinTransaction


class InsufficientCoins(Exception):
    def __init__(self, balance):
        super().__init__("Not enough coins")
        self.balance = balance


class CoinConflict(Exception):
    """The idempotency key already recorded a different change."""


def coin_balance(user):
    return CoinAccount.objects.filter(user=user).values_list("balance", flat=True).first() or 0


@transaction.atomic
def change_coins(*, user, kind, amount, order, actor, idempotency_key):
    """Add (positive) or spend (negative) coins once per key, and return the ledger row.

    The account row is locked last: the caller already holds the order, stock, CSA points,
    coupon and referral locks it needs. Writing a row also takes a shared lock on the user, so
    the caller must hold that one from before the Membership locks, as
    ``_lock_checkout_identity`` does; taken here first, it can deadlock with a CSA purchase.
    """
    CoinAccount.objects.get_or_create(user=user)
    account = CoinAccount.objects.select_for_update().get(user=user)
    existing = CoinTransaction.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        recorded = (existing.user_id, existing.kind, existing.amount, existing.order_id)
        if recorded != (user.pk, kind, amount, order.pk):
            raise CoinConflict
        return existing
    balance = account.balance + amount
    if balance < 0:
        raise InsufficientCoins(account.balance)
    account.balance = balance
    account.save(update_fields=["balance"])
    return CoinTransaction.objects.create(
        user=user,
        kind=kind,
        amount=amount,
        balance_after=balance,
        order=order,
        actor=actor,
        idempotency_key=idempotency_key,
    )
