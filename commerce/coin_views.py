"""Reading an account's coins. Deliberately read-only: coins change only with an order."""

from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from commerce.coins import coin_balance
from commerce.models import CoinTransaction, CoinTransactionKind, StoreOrderSource
from content.permissions import IsWebsiteAdmin
from identity.models import User
from referrals.serializers import PageQuerySerializer
from referrals.views import (
    ADMIN_PAGE_SIZE,
    SELF_SERVICE_PAGE_SIZE,
    HasSelfServiceScopes,
    no_store,
    paginate,
    safe_user,
)


def coin_transaction_payload(item):
    return {
        "id": str(item.pk),
        "kind": item.kind,
        "amount": item.amount,
        "order": {
            # A deleted order has no page to open any more.
            "id": None if item.order.deleted_at else str(item.order_id),
            "reference_code": item.order.reference_code,
        },
        # The shop recorded this order for the buyer, so the buyer may not remember it.
        "by_shop": (
            item.kind == CoinTransactionKind.ORDER_PAYMENT
            and item.order.source == StoreOrderSource.ADMIN
        ),
        "created_at": item.created_at.isoformat(),
    }


def coin_history(request, user, *, page_size, serialize, related=()):
    query = PageQuerySerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    rows = CoinTransaction.objects.filter(user=user).select_related("order", *related)
    items, meta = paginate(rows, query.validated_data["page"], page_size=page_size)
    return no_store(
        Response(
            {
                "data": [serialize(item) for item in items],
                "meta": {**meta, "balance": coin_balance(user)},
            }
        )
    )


class SelfCoinHistoryView(APIView):
    permission_classes = [HasSelfServiceScopes]

    def get(self, request):
        return coin_history(
            request,
            request.user,
            page_size=SELF_SERVICE_PAGE_SIZE,
            serialize=coin_transaction_payload,
        )


class AdminCoinHistoryView(APIView):
    permission_classes = [IsWebsiteAdmin]

    def get(self, request, user_id):
        return coin_history(
            request,
            get_object_or_404(User, pk=user_id),
            page_size=ADMIN_PAGE_SIZE,
            serialize=lambda item: {
                **coin_transaction_payload(item),
                "actor": safe_user(item.actor) if item.actor else None,
            },
            related=["actor"],
        )
