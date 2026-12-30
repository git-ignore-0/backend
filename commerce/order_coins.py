"""Coins (xu) of one Store order: spent once when it is placed, given back as it owes less.

``StoreOrder.coins_used`` says how many the order holds. Both functions write the ledger only;
the caller owns the order row, its transaction and the locks ``change_coins`` asks for.
"""

import uuid

from commerce.coins import InsufficientCoins, change_coins
from commerce.models import CoinTransactionKind


def spend_order_coins(order, *, actor):
    """Take ``order.coins_used`` from the buyer. False when the balance has moved.

    An order spends all it can, so coins left over while money is still due also mean the buyer
    agreed to an older balance. The caller then rejects the order, which rolls this back.
    """
    if not order.coins_used:
        return True
    try:
        row = change_coins(
            user=order.buyer_user,
            kind=CoinTransactionKind.ORDER_PAYMENT,
            amount=-order.coins_used,
            order=order,
            actor=actor,
            idempotency_key=uuid.uuid5(order.pk, "coins:payment"),
        )
    except InsufficientCoins:
        return False
    return not (order.amount_due_vnd and row.balance_after)


def release_order_coins(order, *, actor, keep=0):
    """Give back what the order holds above ``keep`` and return how many coins that was.

    ``coins_used`` is left to the caller. It only ever goes down, so the count before names
    each release once.
    """
    surplus = order.coins_used - keep
    if surplus <= 0:
        return 0
    change_coins(
        user=order.buyer_user,
        kind=CoinTransactionKind.ORDER_RELEASE,
        amount=surplus,
        order=order,
        actor=actor,
        idempotency_key=uuid.uuid5(order.pk, f"coins:release:{order.coins_used}"),
    )
    return surplus
