import hashlib
import secrets
from datetime import UTC, timedelta
from uuid import UUID

from django.conf import settings
from django.db.models import Prefetch, Q, prefetch_related_objects
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from commerce.admin_store_orders import (
    CREATION_ACTION,
    admin_store_order_farm_options,
    close_admin_store_order_creation,
    create_admin_store_order,
    quote_admin_store_order,
)
from commerce.contract import commerce_contract, store_purchase_serializer_context
from commerce.models import (
    StoreGuestLookupSession,
    StoreOrder,
    StoreOrderAction,
    StoreOrderInitialStatus,
    StoreOrderLine,
    StoreStockAllocation,
)
from commerce.public_catalog import (
    public_product_payload,
    public_product_queryset,
    with_public_product_capacity,
)
from commerce.sale_quantity import MAX_BASE_QUANTITY, SaleMode, price_basis_quantity
from commerce.serializers import (
    AdminCreationQuerySerializer,
    AdminStoreOrderCreateSerializer,
    AdminStoreOrderFarmOptionsSerializer,
    AdminStoreOrderQuerySerializer,
    AdminStoreOrderQuoteSerializer,
    PublicStoreLocaleSerializer,
    StoreActionSerializer,
    StoreApproveSerializer,
    StoreCancelSerializer,
    StoreCheckoutSerializer,
    StoreGuestLookupSerializer,
    StoreOrderAccessSerializer,
    StoreOrderCancelAccessSerializer,
    StoreOrderQuerySerializer,
    StoreOrderShareSerializer,
    StoreQuoteSerializer,
    StoreRecordPaymentSerializer,
    StoreRefundRequestAccessSerializer,
    StoreRefundRequestCloseSerializer,
    StoreRefundSerializer,
    StoreRestockSerializer,
    StoreVoucherPreviewSerializer,
    StrictSerializer,
)
from commerce.store_orders import (
    StoreOrderError,
    approve_store_order,
    cancel_pending_store_order,
    cancel_store_order,
    close_store_refund_request,
    create_store_checkout,
    delete_store_order,
    deliver_store_order,
    expire_order_if_needed,
    get_or_create_store_order_share_token,
    get_shared_store_order,
    preview_store_voucher,
    record_store_payment,
    refund_store_order,
    report_store_transfer,
    request_store_refund,
    require_order_contract,
    restock_store_order,
    restock_unavailable_reason,
    source_inventory,
    verify_order_access,
)
from commerce.store_proxy import trusted_store_client_ip
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone, phone_search
from content.creation_receipts import creation_receipt_meta, find_creation_receipt
from content.permissions import IsWebsiteAdmin
from memberships.coupons import CouponError
from memberships.csa_payloads import round_payload, selection_payload
from memberships.permissions import HasMembershipSelfScopes


def no_store(response):
    response["Cache-Control"] = "private, no-store"
    response["Pragma"] = "no-cache"
    return response


class StoreAPIView(APIView):
    def handle_exception(self, exc):
        # An order deleted by an Admin between two reads is gone, not a server error.
        if isinstance(exc, StoreOrder.DoesNotExist):
            return store_error(StoreOrderError("store_order_not_found"))
        return no_store(super().handle_exception(exc))


def store_error(error):
    if error.code == "store_payment_unavailable":
        http_status = status.HTTP_503_SERVICE_UNAVAILABLE
    elif error.code in {
        "store_order_not_found",
        "store_buyer_not_found",
        "create_receipt_not_found",
    }:
        http_status = status.HTTP_404_NOT_FOUND
    elif error.code in {
        "store_idempotency_conflict",
        "store_creation_closed",
        "store_stock_changed",
        "store_quota_changed",
        "store_order_expired",
        "store_order_state_conflict",
        "store_order_delete_forbidden",
        "store_order_delete_rewarded",
        "store_allocation_stale",
        "store_allocation_incomplete",
        "store_allocation_duplicate",
        "store_allocation_mixed_farm",
        "store_payment_state_conflict",
        "store_refund_state_conflict",
        "store_restock_state_conflict",
        "store_restock_invalid",
        "store_restock_duplicate",
        "store_requote_required",
        "store_membership_frozen",
        "commerce_weight_disabled",
    }:
        http_status = status.HTTP_409_CONFLICT
    else:
        http_status = status.HTTP_400_BAD_REQUEST
    payload = {"code": error.code}
    if getattr(error, "context", None):
        payload["context"] = error.context
    return no_store(Response({"errors": [payload]}, status=http_status))


def public_store_scope_error(request):
    if not request.user or not request.user.is_authenticated:
        return None
    token = request.auth
    if token and {"profile", "email"}.issubset(set(token.scope.split())):
        return None
    response = no_store(
        Response({"errors": [{"code": "insufficient_scope"}]}, status=status.HTTP_403_FORBIDDEN)
    )
    response["WWW-Authenticate"] = 'Bearer error="insufficient_scope", scope="profile email"'
    return response


def _line_payload(line, request=None, *, version=1):
    return {
        "id": str(line.pk),
        "product_id": str(line.product_id),
        "image_url": (
            request.build_absolute_uri(line.product.primary_image.file.url)
            if request and line.product.primary_image_id
            else None
        ),
        "sku": line.sku_snapshot,
        "name": line.name_snapshot,
        "unit_size": str(line.unit_size_snapshot),
        "unit_label": line.unit_label_snapshot,
        "unit_price_vnd": str(line.unit_price_vnd_snapshot),
        "quantity": line.quantity,
        "quota_group_id": str(line.quota_group_id) if line.quota_group_id else None,
        "quota_cost": line.quota_cost_snapshot,
        "quota_quantity": line.quota_quantity,
        "quota_units": line.quota_units,
        "cash_quantity": line.cash_quantity,
        "cash_subtotal_vnd": str(line.cash_subtotal_vnd),
        **(
            {
                "sale_mode": line.sale_mode_snapshot,
                "price_basis_quantity": price_basis_quantity(line.sale_mode_snapshot),
            }
            if version == 2
            else {}
        ),
    }


def _can_buy_again(order, viewer):
    return bool(
        viewer
        and viewer.is_authenticated
        and order.buyer_user_id == viewer.pk
        and not getattr(order, "csa_selection", None)
    )


def order_payload(order, *, guest_token=None, admin=False, admin_list=False, request=None):
    viewer = getattr(request, "user", None)
    lines = getattr(order, "payload_lines", None)
    if lines is None:
        lines = list(
            order.lines.select_related("product__primary_image").order_by("position", "id")
        )
    version = commerce_contract(request)
    require_order_contract(order, version, lines=lines)
    payment = None
    if (
        order.total_vnd
        and (order.workflow_version == 1 or order.approved_at is not None)
        # An order recorded as delivered never had a payment step to show.
        and order.admin_initial_status != StoreOrderInitialStatus.DELIVERED
    ):
        payment = {
            "status": order.payment_status,
            "bank_bin": order.bank_bin_snapshot,
            "bank_name": order.bank_name_snapshot,
            "account_number": order.account_number_snapshot,
            "account_name": order.account_name_snapshot,
            "transfer_content": order.transfer_content,
            "qr_payload": {
                "acqId": order.bank_bin_snapshot,
                "accountNo": order.account_number_snapshot,
                "accountName": order.account_name_snapshot,
                "amount": order.total_vnd,
                "addInfo": order.transfer_content,
            },
            "received_at": order.payment_received_at.isoformat()
            if order.payment_received_at
            else None,
            "refunded_at": order.refunded_at.isoformat() if order.refunded_at else None,
            "refund_amount_vnd": str(order.refund_amount_vnd)
            if order.refund_amount_vnd is not None
            else None,
            "refund_note": order.refund_note,
        }
    result = {
        "id": str(order.pk),
        "can_buy_again": _can_buy_again(order, viewer),
        "reference_code": order.reference_code,
        "status": order.status,
        "workflow_version": order.workflow_version,
        "payment_status": order.payment_status,
        "refund_status": order.refund_status,
        "locale": order.locale,
        "lines": [_line_payload(line, request, version=version) for line in lines],
        "shipping_address": {
            "recipient_name": order.recipient_name_snapshot,
            "phone_number": order.phone_e164_snapshot,
            "province_code": order.province_code_snapshot,
            "ward_code": order.ward_code_snapshot,
            "address": order.address_snapshot,
        },
        "subtotal_vnd": str(order.subtotal_vnd),
        "discount_amount_vnd": str(order.discount_amount_vnd),
        "coupon": order.coupon_snapshot,
        "shipping_fee_vnd": str(order.shipping_fee_vnd),
        "delivery_date": order.delivery_date.isoformat() if order.delivery_date else None,
        "shipping_benefit": order.shipping_benefit_snapshot,
        "shipping_discount_reason": order.shipping_discount_reason or None,
        "total_vnd": str(order.total_vnd),
        "payment": payment,
        "expires_at": order.expires_at.astimezone(UTC).isoformat() if order.expires_at else None,
        "server_time": timezone.now().isoformat(),
        "transfer_reported_at": order.transfer_reported_at.isoformat()
        if order.transfer_reported_at
        else None,
        "transfer_reported_by": str(order.transfer_reported_by_id)
        if order.transfer_reported_by_id
        else None,
        "approved_at": order.approved_at.isoformat() if order.approved_at else None,
        "approved_by": str(order.approved_by_id) if order.approved_by_id else None,
        "payment_received_at": order.payment_received_at.isoformat()
        if order.payment_received_at
        else None,
        "payment_received_by": str(order.payment_received_by_id)
        if order.payment_received_by_id
        else None,
        "refund_requested_at": order.refund_requested_at.isoformat()
        if order.refund_requested_at
        else None,
        "refund_requested_by": str(order.refund_requested_by_id)
        if order.refund_requested_by_id
        else None,
        "refund_request_closed_at": order.refund_request_closed_at.isoformat()
        if order.refund_request_closed_at
        else None,
        "refund_request_closed_by": str(order.refund_request_closed_by_id)
        if order.refund_request_closed_by_id
        else None,
        "refund_request_closed_reason": order.refund_request_closed_reason or None,
        "refunded_at": order.refunded_at.isoformat() if order.refunded_at else None,
        "refunded_by": str(order.refunded_by_id) if order.refunded_by_id else None,
        "refund_amount_vnd": str(order.refund_amount_vnd)
        if order.refund_amount_vnd is not None
        else None,
        "refund_note": order.refund_note,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "delivered_by": str(order.delivered_by_id) if order.delivered_by_id else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
        "cancelled_by": str(order.cancelled_by_id) if order.cancelled_by_id else None,
        "cancellation_reason": order.cancellation_reason or None,
        "reconciliation_note": order.reconciliation_note,
        "placed_at": order.placed_at.isoformat(),
        "payment_method": order.payment_method,
        "created_by_admin": order.admin_creation_receipt_id is not None,
        "created_at": order.created_at.isoformat(),
        "updated_at": order.updated_at.isoformat(),
    }
    csa = getattr(order, "csa_selection", None)
    if csa:
        result["csa"] = {"round": round_payload(csa.round), "selection": selection_payload(csa)}
    if guest_token:
        result["guest_access_token"] = guest_token
    if admin or admin_list:
        if order.admin_creation_receipt_id:
            actor_id = order.admin_creation_receipt.actor_id
            result["creation"] = {
                "origin": "admin",
                "actor_id": str(actor_id) if actor_id is not None else None,
            }
            if order.admin_initial_status:
                result["creation"]["initial_status"] = order.admin_initial_status
        # The internal note is for admins only.
        if admin:
            result["admin_note"] = order.admin_note
    elif order.is_historical:
        result["is_historical"] = True
    if admin:
        inventory = source_inventory(order, lines=lines)
        if version == 2:
            modes = {str(line.pk): line.sale_mode_snapshot for line in lines}
            for row in inventory["lines"]:
                row["sale_mode"] = modes[row["line_id"]]
        result["allocation_suggestion"] = inventory.pop("suggestion")
        result["source_inventory"] = inventory
        result["allocations"] = []
        if order.has_no_stock_sources:
            return result
        prefetch_related_objects(
            lines,
            Prefetch(
                "stock_allocations",
                queryset=StoreStockAllocation.objects.select_related(
                    "batch__farm_product__farm"
                ).prefetch_related("movements"),
                to_attr="payload_allocations",
            ),
        )
        allocations = result["allocations"]
        today = timezone.localdate()
        for line in lines:
            for item in line.payload_allocations:
                restocked = sum(
                    movement.quantity
                    for movement in item.movements.all()
                    if movement.kind == "restock"
                )
                unavailable_reason = restock_unavailable_reason(
                    order, item.batch, item.quantity - restocked, as_of=today
                )
                allocations.append(
                    {
                        "id": str(item.pk),
                        "line_id": str(item.line_id),
                        "product_id": str(line.product_id),
                        "batch_id": str(item.batch_id),
                        "farm_id": str(item.batch.farm_product.farm_id),
                        "farm_name": (
                            item.batch.farm_product.farm.name_vi
                            if order.locale == "vi"
                            else item.batch.farm_product.farm.name_en
                        ),
                        "start_date": item.batch.start_date.isoformat(),
                        "end_date": item.batch.end_date.isoformat(),
                        "quantity": item.quantity,
                        "restocked_quantity": restocked,
                        "restock_remaining_quantity": item.quantity - restocked,
                        "restock_eligible": unavailable_reason is None,
                        **({"sale_mode": line.sale_mode_snapshot} if version == 2 else {}),
                        "restock_unavailable_reason": unavailable_reason,
                    }
                )
    return result


def order_list_queryset(rows, *, admin=False):
    rows = rows.select_related("csa_selection__round")
    if admin:
        rows = rows.select_related("admin_creation_receipt")
    return rows.prefetch_related(
        "csa_selection__lines",
        Prefetch(
            "lines",
            queryset=StoreOrderLine.objects.select_related("product__primary_image").order_by(
                "position", "id"
            ),
            to_attr="payload_lines",
        ),
    )


def public_order_response(order, request):
    return no_store(Response({"data": order_payload(order, request=request)}))


def reconcile_public_order_lookup(order, request):
    require_order_contract(order, commerce_contract(request))
    expire_order_if_needed(order.pk)
    # Reread through the visible orders: an Admin may have deleted it meanwhile.
    order.refresh_from_db(from_queryset=StoreOrder.objects.all())


def overdue_csa_order_filter(*, now):
    """One deadline predicate for list status projection and page reconciliation."""
    return Q(
        status="pending_review",
        csa_selection__state="reselecting",
        csa_selection__reopen_until__lte=now,
        csa_selection__round__published_at__isnull=False,
        csa_selection__round__cancelled_at__isnull=True,
    )


def overdue_order_filter(*, now):
    return overdue_csa_order_filter(now=now) | Q(
        status__in=["pending_review", "payment_pending", "payment_review"],
        expires_at__lte=now,
        csa_selection__isnull=True,
    )


def filter_order_list_status(rows, requested_status, *, now):
    if not requested_status:
        return rows
    # Count/filter overdue CSA orders as cancelled even when they are off-page.
    # The worker owns global reconciliation; reads only reconcile the returned page.
    overdue = overdue_order_filter(now=now)
    if requested_status == "cancelled":
        return rows.filter(Q(status="cancelled") | overdue)
    if requested_status in {"pending_review", "payment_pending", "payment_review"}:
        return rows.filter(status=requested_status).exclude(overdue)
    return rows.filter(status=requested_status)


def filter_order_list_payment_status(rows, requested_status, *, now):
    # Expiry can turn an existing receipt into a refund before the worker runs.
    # Apply the same effective state to filtering/counts and returned rows.
    overdue_received = overdue_order_filter(now=now) & Q(payment_status="received")
    if requested_status == "refund_required":
        return rows.filter(Q(payment_status="refund_required") | overdue_received)
    if requested_status == "received":
        return rows.filter(payment_status="received").exclude(overdue_received)
    return rows.filter(payment_status=requested_status)


def order_list_page(rows, *, page, page_size, now, contract_version, admin=False):
    rows = rows.annotate(csa_reselection_overdue=overdue_order_filter(now=now))
    items = list(order_list_queryset(rows, admin=admin)[(page - 1) * page_size : page * page_size])
    for order in items:
        require_order_contract(order, contract_version, lines=order.payload_lines)
    overdue_ids = []
    for order in items:
        if order.csa_reselection_overdue:
            try:
                expire_order_if_needed(order.pk, now=now)
            except StoreOrder.DoesNotExist:
                pass  # Deleted by an Admin since the page was read; dropped below.
            overdue_ids.append(order.pk)
    if overdue_ids:
        refreshed = {
            order.pk: order
            for order in order_list_queryset(
                StoreOrder.objects.filter(pk__in=overdue_ids), admin=admin
            )
        }
        # An overdue order missing from the reread was deleted meanwhile.
        items = [
            refreshed.get(order.pk, order)
            for order in items
            if order.pk not in overdue_ids or order.pk in refreshed
        ]
    return items


class SelfStoreVoucherPreviewView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]

    def post(self, request):
        serializer = StoreVoucherPreviewSerializer(
            data=request.data, context=store_purchase_serializer_context(request)
        )
        serializer.is_valid(raise_exception=True)
        try:
            data = preview_store_voucher(user=request.user, payload=serializer.validated_data)
        except (StoreOrderError, CouponError) as error:
            return store_error(error)
        return no_store(Response({"data": data}))


class PublicStoreDeliveryDatesView(StoreAPIView):
    permission_classes = [AllowAny]

    def get(self, request):
        from commerce.store_delivery import delivery_calendar

        if error_response := public_store_scope_error(request):
            return error_response
        try:
            return no_store(Response({"data": delivery_calendar(user=request.user)}))
        except StoreOrderError as error:
            return store_error(error)


class PublicStoreQuoteView(StoreAPIView):
    permission_classes = [AllowAny]

    def post(self, request):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreQuoteSerializer(
            data=request.data, context=store_purchase_serializer_context(request)
        )
        serializer.is_valid(raise_exception=True)
        try:
            data = preview_store_voucher(user=request.user, payload=serializer.validated_data)
        except (StoreOrderError, CouponError) as error:
            return store_error(error)
        return no_store(Response({"data": data}))


class PublicStoreCheckoutView(StoreAPIView):
    permission_classes = [AllowAny]

    def post(self, request):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreCheckoutSerializer(
            data=request.data, context=store_purchase_serializer_context(request)
        )
        if hasattr(request.data, "get") and "delivery_date" not in request.data:
            # Requests created before delivery dates were introduced must replay
            # their exact original payload. The service still verifies owner and
            # fingerprint before returning that order; new checkout stays strict.
            try:
                replay_key = UUID(str(request.data.get("idempotency_key", "")))
            except (ValueError, TypeError, AttributeError):
                replay_key = None
            if (
                replay_key
                and StoreOrder.objects.filter(
                    create_idempotency_key=replay_key, workflow_version=1
                ).exists()
            ):
                serializer.fields["delivery_date"].required = False
        serializer.is_valid(raise_exception=True)
        try:
            order, guest_token, created = create_store_checkout(
                user=request.user, payload=serializer.validated_data
            )
        except (StoreOrderError, CouponError) as error:
            return store_error(error)
        return no_store(
            Response(
                {"data": order_payload(order, request=request, guest_token=guest_token)},
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        )


class PublicStoreTransferReportView(StoreAPIView):
    permission_classes = [AllowAny]

    def post(self, request, order_id):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreOrderAccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = report_store_transfer(
                order_id=order_id,
                contract_version=commerce_contract(request),
                user=request.user,
                guest_token=serializer.validated_data.get("access_token", ""),
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            if isinstance(error, StoreOrder.DoesNotExist):
                error = StoreOrderError("store_order_not_found")
            return store_error(error)
        return public_order_response(order, request)


class PublicStoreOrderCancelView(StoreAPIView):
    permission_classes = [AllowAny]

    def post(self, request, order_id):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreOrderCancelAccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = cancel_pending_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                user=request.user,
                guest_token=serializer.validated_data.get("access_token", ""),
                idempotency_key=serializer.validated_data["idempotency_key"],
                request_refund=serializer.validated_data["request_refund"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return no_store(Response({"data": order_payload(order, request=request)}))


class PublicStoreRefundRequestView(StoreAPIView):
    permission_classes = [AllowAny]

    def post(self, request, order_id):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreRefundRequestAccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = request_store_refund(
                order_id=order_id,
                contract_version=commerce_contract(request),
                user=request.user,
                guest_token=serializer.validated_data.get("access_token", ""),
                idempotency_key=serializer.validated_data["idempotency_key"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return no_store(Response({"data": order_payload(order, request=request)}))


class SelfStoreOrderListView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]

    def get(self, request):
        contract_version = commerce_contract(request)
        query = StoreOrderQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        now = timezone.now()
        rows = filter_order_list_status(
            StoreOrder.objects.filter(buyer_user=request.user).order_by("-placed_at", "-id"),
            query.validated_data.get("status"),
            now=now,
        )
        page = query.validated_data["page"]
        page_size = query.validated_data["page_size"]
        total = rows.count()
        rows = order_list_page(
            rows, page=page, page_size=page_size, now=now, contract_version=contract_version
        )
        return no_store(
            Response(
                {
                    "data": [order_payload(item, request=request) for item in rows],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )


class SelfStoreOrderDetailView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]

    def get(self, request, order_id):
        order = get_object_or_404(StoreOrder, pk=order_id, buyer_user=request.user)
        require_order_contract(order, commerce_contract(request))
        expire_order_if_needed(order.pk)
        return no_store(
            Response({"data": order_payload(StoreOrder.objects.get(pk=order.pk), request=request)})
        )


class SelfStoreBuyAgainView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]

    def get(self, request, order_id):
        query = PublicStoreLocaleSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        order = get_object_or_404(StoreOrder, pk=order_id, buyer_user=request.user)
        if not _can_buy_again(order, request.user):
            return store_error(StoreOrderError("store_order_not_found"))
        lines = list(order.lines.order_by("position", "id"))
        version = commerce_contract(request)
        require_order_contract(order, version, lines=lines)
        products = {
            product.pk: product
            for product in with_public_product_capacity(
                public_product_queryset(detail=True, contract_version=version).filter(
                    pk__in=[line.product_id for line in lines]
                )
            )
        }
        result = []
        for line in lines:
            product = products.get(line.product_id)
            reason = None
            if product is None or product.sale_mode != line.sale_mode_snapshot:
                reason = "unavailable"
                product = None
            elif line.sale_mode_snapshot == SaleMode.WEIGHT and not (
                product.min_order_quantity <= line.quantity <= MAX_BASE_QUANTITY
            ):
                reason = "quantity_out_of_range"
            elif product.available_quantity < line.quantity:
                reason = "out_of_stock" if product.available_quantity == 0 else "insufficient_stock"
            result.append(
                {
                    "product_id": str(line.product_id),
                    "quantity": line.quantity,
                    **({"sale_mode": line.sale_mode_snapshot} if version == 2 else {}),
                    "name": line.name_snapshot,
                    "reason": reason,
                    "product": public_product_payload(
                        product,
                        request,
                        query.validated_data["locale"],
                        detail=True,
                        contract_version=version,
                    )
                    if product
                    else None,
                }
            )
        return no_store(Response({"data": {"order_id": str(order.pk), "lines": result}}))


class AdminStoreOrderListView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def finalize_response(self, request, response, *args, **kwargs):
        return no_store(super().finalize_response(request, response, *args, **kwargs))

    def get(self, request):
        contract_version = commerce_contract(request)
        if "creation_key" in request.query_params:
            return self.recover_creation(request)

        query = AdminStoreOrderQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        now = timezone.now()
        rows = filter_order_list_status(
            StoreOrder.objects.all(),
            query.validated_data.get("status"),
            now=now,
        )
        if user_id := query.validated_data.get("user_id"):
            rows = rows.filter(buyer_user_id=user_id)
        if payment_status := query.validated_data.get("payment_status"):
            rows = filter_order_list_payment_status(rows, payment_status, now=now)
        if created_by := query.validated_data.get("created_by"):
            rows = rows.filter(admin_creation_receipt__isnull=created_by == "customer")
        if search := query.validated_data["search"]:
            rows = rows.filter(
                Q(reference_code__icontains=search)
                | Q(recipient_name_snapshot__icontains=search)
                | phone_search(search, "phone_e164_snapshot")
            )
        # Sort by when the order was placed, which Admin-recorded orders may backdate.
        rows = rows.order_by(
            {
                "created_desc": "-placed_at",
                "created_asc": "placed_at",
                "deadline_asc": "expires_at",
                "total_desc": "-total_vnd",
            }[query.validated_data["sort"]],
            "id",
        )
        page = query.validated_data["page"]
        page_size = query.validated_data["page_size"]
        total = rows.count()
        rows = order_list_page(
            rows,
            page=page,
            page_size=page_size,
            now=now,
            contract_version=contract_version,
            admin=True,
        )
        return no_store(
            Response(
                {
                    "data": [
                        order_payload(item, admin_list=True, request=request) for item in rows
                    ],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )

    def post(self, request):
        serializer = AdminStoreOrderCreateSerializer(
            data=request.data, context={"commerce_contract": commerce_contract(request)}
        )
        serializer.is_valid(raise_exception=True)
        try:
            receipt, created = create_admin_store_order(
                actor=request.user, payload=serializer.validated_data
            )
        except StoreOrderError as error:
            return store_error(error)
        return store_creation_response(request, receipt, created=created)

    def recover_creation(self, request):
        query = AdminCreationQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        if len(request.query_params.getlist("creation_key")) != 1:
            raise ValidationError({"creation_key": "Provide this parameter once."})
        receipt = find_creation_receipt(
            actor=request.user, action=CREATION_ACTION, key=query.validated_data["creation_key"]
        )
        if receipt is None:
            return store_error(StoreOrderError("create_receipt_not_found"))
        return store_creation_response(request, receipt, created=False)


def store_creation_response(request, receipt, *, created):
    meta = creation_receipt_meta(receipt, replayed=not created)
    if receipt.resource_id is None:
        meta["action_receipt"]["resource_id"] = None
        return no_store(Response({"data": {"closed": True}, "meta": meta}))
    order = get_object_or_404(
        StoreOrder.objects.select_related("admin_creation_receipt"),
        pk=receipt.resource_id,
        admin_creation_receipt=receipt,
    )
    return no_store(
        Response(
            {"data": order_payload(order, admin=True, request=request), "meta": meta},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
    )


class AdminStoreOrderCloseCreationView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request):
        commerce_contract(request)
        serializer = StoreActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        receipt = close_admin_store_order_creation(actor=request.user, **serializer.validated_data)
        return store_creation_response(request, receipt, created=False)


class AdminStoreOrderQuoteView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request):
        serializer = AdminStoreOrderQuoteSerializer(
            data=request.data, context={"commerce_contract": commerce_contract(request)}
        )
        serializer.is_valid(raise_exception=True)
        try:
            quote = quote_admin_store_order(actor=request.user, payload=serializer.validated_data)
        except StoreOrderError as error:
            return store_error(error)
        return no_store(Response({"data": quote}))


class AdminStoreOrderFarmOptionsView(StoreAPIView):
    """Farms that can fill the lines of an order being drafted, from today's batches."""

    permission_classes = [IsWebsiteAdmin]

    def post(self, request):
        serializer = AdminStoreOrderFarmOptionsSerializer(
            data=request.data, context={"commerce_contract": commerce_contract(request)}
        )
        serializer.is_valid(raise_exception=True)
        try:
            options = admin_store_order_farm_options(payload=serializer.validated_data)
        except StoreOrderError as error:
            return store_error(error)
        return no_store(Response({"data": options}))


class AdminStoreOrderDetailView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def get(self, request, order_id):
        rows = StoreOrder.objects.select_related("admin_creation_receipt")
        # A missing or deleted order answers with the code clients reconcile against.
        order = rows.get(pk=order_id)
        require_order_contract(order, commerce_contract(request))
        # Prefilling the create form must leave the source order and its reservations alone.
        if request.query_params.get("prefill") != "1" and not order.is_historical:
            expire_order_if_needed(order_id)
            order = rows.get(pk=order_id)
        data = order_payload(order, admin=True, request=request)
        data["buyer_user_id"] = str(order.buyer_user_id) if order.buyer_user_id else None
        return no_store(Response({"data": data}))


class AdminStoreOrderShareView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    @sensitive_variables("share_token")
    def post(self, request, order_id):
        StrictSerializer(data=request.data).is_valid(raise_exception=True)
        try:
            share_token = get_or_create_store_order_share_token(order_id)
        except StoreOrder.DoesNotExist:
            return store_error(StoreOrderError("store_order_not_found"))
        return no_store(Response({"data": {"share_token": share_token}}))


def _admin_action_response(request, order, *, action, idempotency_key, data=None):
    # The service has applied the operation or validated its replay fingerprint.
    # Confirm it from the persisted ledger, scoped to this exact action.
    try:
        persisted = StoreOrderAction.objects.values("order_id", "action", "idempotency_key").get(
            order_id=order.pk, action=action, idempotency_key=idempotency_key
        )
    except StoreOrderAction.DoesNotExist:
        return no_store(
            Response(
                {"errors": [{"code": "store_action_receipt_unavailable"}]},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        )
    receipt = {
        "order_id": str(persisted["order_id"]),
        "action": persisted["action"],
        "idempotency_key": str(persisted["idempotency_key"]),
    }
    return no_store(
        Response(
            {
                "data": (
                    order_payload(order, request=request, admin=True) if data is None else data
                ),
                "meta": {"action_receipt": receipt},
            }
        )
    )


class AdminStoreOrderApproveView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreApproveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = approve_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                **serializer.validated_data,
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            if isinstance(error, StoreOrder.DoesNotExist):
                error = StoreOrderError("store_order_not_found")
            return store_error(error)
        return _admin_action_response(
            request,
            order,
            action="approve",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class GuestLookupThrottle(SimpleRateThrottle):
    scope = "store_guest_lookup"

    def get_cache_key(self, request, view):
        client = trusted_store_client_ip(request)
        ident = (
            f"bff:{client}" if client is not None else request.META.get("REMOTE_ADDR", "unknown")
        )
        return self.cache_format % {"scope": self.scope, "ident": ident}

    def get_rate(self):
        return "10/min"


class PublicStoreOrderLookupView(StoreAPIView):
    permission_classes = [AllowAny]
    throttle_classes = [GuestLookupThrottle]

    def post(self, request):
        serializer = StoreGuestLookupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            phone = normalize_vietnam_phone(serializer.validated_data["phone_number"])
        except InvalidPhoneNumber:
            phone = ""
        order = StoreOrder.objects.filter(
            reference_code=serializer.validated_data["reference_code"].upper(),
            phone_e164_snapshot=phone,
            buyer_user__isnull=True,
        ).first()
        if order is None:
            return store_error(StoreOrderError("store_order_not_found"))
        reconcile_public_order_lookup(order, request)
        token = secrets.token_urlsafe(32)
        StoreGuestLookupSession.objects.create(
            order=order,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        response = public_order_response(order, request)
        response.set_cookie(
            "nfv_store_lookup",
            token,
            max_age=15 * 60,
            path="/api/v1/public/store-order-lookups",
            secure=(not settings.DEBUG or settings.SESSION_COOKIE_SECURE),
            httponly=True,
            samesite="Lax",
        )
        return response


class PublicStoreOrderLookupCurrentView(StoreAPIView):
    permission_classes = [AllowAny]

    def get(self, request):
        token = request.COOKIES.get("nfv_store_lookup", "")
        session = (
            StoreGuestLookupSession.objects.select_related("order")
            .filter(
                token_hash=hashlib.sha256(token.encode()).hexdigest() if token else "",
                expires_at__gt=timezone.now(),
                order__deleted_at__isnull=True,
            )
            .first()
        )
        if session is None:
            return store_error(StoreOrderError("store_order_not_found"))
        reconcile_public_order_lookup(session.order, request)
        return public_order_response(session.order, request)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class PublicStoreOrderShareView(StoreAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [JSONParser]
    throttle_classes = [GuestLookupThrottle]
    report_transfer = False

    @sensitive_variables("serializer", "share_token", "order")
    def post(self, request):
        serializer = StoreOrderShareSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        share_token = serializer.validated_data["share_token"]
        try:
            if self.report_transfer:
                order = report_store_transfer(
                    share_token=share_token, contract_version=commerce_contract(request)
                )
            else:
                order = get_shared_store_order(share_token)
                reconcile_public_order_lookup(order, request)
        except StoreOrder.DoesNotExist:
            return store_error(StoreOrderError("store_order_not_found"))
        except StoreOrderError as error:
            return store_error(error)
        return public_order_response(order, request)


class PublicStoreOrderDetailView(StoreAPIView):
    permission_classes = [AllowAny]

    def get(self, request, order_id):
        if error_response := public_store_scope_error(request):
            return error_response
        order = StoreOrder.objects.filter(pk=order_id).first()
        if order is None:
            return store_error(StoreOrderError("store_order_not_found"))
        try:
            verify_order_access(
                order,
                user=request.user,
                guest_token=request.headers.get("X-Store-Access-Token", ""),
                contract_version=commerce_contract(request),
            )
        except (StoreOrderError, CouponError) as error:
            return store_error(error)
        expire_order_if_needed(order.pk)
        order.refresh_from_db(from_queryset=StoreOrder.objects.all())
        return no_store(Response({"data": order_payload(order, request=request)}))


class AdminStoreOrderCancelView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = cancel_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                idempotency_key=serializer.validated_data["idempotency_key"],
                reason=serializer.validated_data["reason"],
                reconciliation_note=serializer.validated_data.get("reconciliation_note"),
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="cancel",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class AdminStoreOrderDeleteView(StoreAPIView):
    """Soft-delete an Admin-created order. Afterwards every read of it is a 404."""

    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        key = serializer.validated_data["idempotency_key"]
        try:
            order = delete_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                idempotency_key=key,
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="delete",
            idempotency_key=key,
            data={"id": str(order.pk), "deleted": True},
        )


class AdminStoreOrderRecordPaymentView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreRecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = record_store_payment(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                idempotency_key=serializer.validated_data["idempotency_key"],
                note=serializer.validated_data["note"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="record_payment",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class AdminStoreOrderRefundView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreRefundSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = refund_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                **serializer.validated_data,
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="refund",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class AdminStoreRefundRequestCloseView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreRefundRequestCloseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = close_store_refund_request(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                idempotency_key=serializer.validated_data["idempotency_key"],
                reason=serializer.validated_data["reason"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="close_refund_request",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class AdminStoreOrderDeliverView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = deliver_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                idempotency_key=serializer.validated_data["idempotency_key"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="deliver",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class AdminStoreOrderRestockView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreRestockSerializer(
            data=request.data, context={"commerce_contract": commerce_contract(request)}
        )
        serializer.is_valid(raise_exception=True)
        try:
            order = restock_store_order(
                order_id=order_id,
                contract_version=commerce_contract(request),
                actor=request.user,
                idempotency_key=serializer.validated_data["idempotency_key"],
                allocations=serializer.validated_data["allocations"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return _admin_action_response(
            request,
            order,
            action="restock",
            idempotency_key=serializer.validated_data["idempotency_key"],
        )
