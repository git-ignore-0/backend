import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db.models import Prefetch, Q, prefetch_related_objects
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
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
from commerce.guest_contacts import (
    create_account_from_contact,
    create_contact,
    delete_contact,
    update_contact,
)
from commerce.models import (
    GuestContact,
    StoreGuestLookupSession,
    StoreOrder,
    StoreOrderAction,
    StoreOrderLine,
    StoreOrderSource,
    StoreStockAllocation,
)
from commerce.public_catalog import (
    public_product_payload,
    public_product_queryset,
    with_public_product_capacity,
)
from commerce.sale_quantity import MAX_BASE_QUANTITY, SaleMode, price_basis_quantity
from commerce.serializers import (
    ADMIN_STORE_ORDER_SORT_COLUMNS,
    AdminCreationQuerySerializer,
    AdminStoreOrderCreateSerializer,
    AdminStoreOrderFarmOptionsSerializer,
    AdminStoreOrderQuerySerializer,
    AdminStoreOrderQuoteSerializer,
    GuestAccountSerializer,
    GuestContactQuerySerializer,
    PublicStoreLocaleSerializer,
    StoreActionSerializer,
    StoreCancelSerializer,
    StoreCheckoutSerializer,
    StoreDeliveryDateSerializer,
    StoreEditLinesBodySerializer,
    StoreEditLinesSerializer,
    StoreEditNoteSerializer,
    StoreGuestAddressSerializer,
    StoreGuestLookupSerializer,
    StoreLookupCancelSerializer,
    StoreOrderCancelAccessSerializer,
    StoreOrderQuerySerializer,
    StoreOrderShareSerializer,
    StorePrepareSerializer,
    StoreQuoteSerializer,
    StoreRecordPaymentSerializer,
    StoreReturnApproveSerializer,
    StoreReturnPreviewSerializer,
    StoreReturnRejectSerializer,
    StoreReturnRequestSerializer,
    StrictSerializer,
)
from commerce.store_lines_edit import edit_store_order_lines, preview_store_order_line_edit
from commerce.store_orders import (
    VIETNAM,
    StoreOrderError,
    allowed_order_actions,
    cancel_looked_up_store_order,
    cancel_pending_store_order,
    cancel_store_order,
    change_store_delivery_date,
    confirm_store_order,
    create_store_checkout,
    delete_store_order,
    deliver_store_order,
    edit_store_order_note,
    get_or_create_store_order_share_token,
    get_shared_store_order,
    invoice_line_translations,
    order_list_status_q,
    order_overdue,
    overdue_csa_order_filter,
    overdue_order_q,
    partially_returned,
    prefetch_invoice_names,
    prepare_store_order,
    preview_store_quote,
    reconcile_csa_order,
    record_store_payment,
    require_order_contract,
    source_inventory,
    start_store_delivery,
    store_order_payment_qr,
    verify_order_access,
)
from commerce.store_proxy import trusted_store_client_ip
from commerce.store_returns import (
    approve_store_return,
    preview_store_return,
    reject_store_return,
    request_store_return,
    return_request_payload,
)
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone, phone_search
from config.sorting import sort_ordering
from content.creation_receipts import creation_receipt_meta, find_creation_receipt
from content.permissions import IsWebsiteAdmin
from identity.admin_api import AdminAccountPasswordAPIView
from identity.serializers import AccountSummarySerializer
from memberships.csa_payloads import round_payload, selection_payload
from memberships.permissions import HasMembershipSelfScopes
from memberships.throttles import StoreVoucherThrottle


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
    if error.code in {
        "store_order_not_found",
        "store_buyer_not_found",
        "create_receipt_not_found",
        "store_guest_contact_not_found",
    }:
        http_status = status.HTTP_404_NOT_FOUND
    elif error.code in {
        "store_idempotency_conflict",
        "store_creation_closed",
        "store_stock_changed",
        "store_quota_changed",
        "store_order_state_conflict",
        "store_order_delete_forbidden",
        "store_order_delete_rewarded",
        "store_order_delete_paid",
        "store_order_delete_returned",
        "store_order_delete_own",
        "store_order_cancel_own",
        "store_return_exists",
        "store_return_own_order",
        "store_return_refund_changed",
        "store_return_restock_closed_batch",
        "store_return_window_closed",
        "store_allocation_stale",
        "store_allocation_incomplete",
        "store_refund_confirmation_required",
        "store_requote_required",
        "store_membership_frozen",
        "commerce_weight_disabled",
        "store_guest_contact_exists",
        "store_guest_contact_changed",
        "store_guest_account_exists",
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


def _line_payload(line, request=None, *, version=1, invoice_order=None):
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
        **(invoice_line_translations(line, invoice_order) if invoice_order else {}),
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
        # As ordered, for "ordered -> prepared"; equal to the above until prepared.
        "ordered_quantity": line.ordered_quantity,
        "ordered_quota_quantity": line.ordered_quota_quantity,
        "ordered_cash_quantity": line.ordered_cash_quantity,
        "ordered_cash_subtotal_vnd": str(line.ordered_cash_subtotal_vnd),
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
        and order.source != StoreOrderSource.CSA_ROUND
    )


def _timestamp(value):
    return value.isoformat() if value else None


def _actor(user_id):
    return str(user_id) if user_id else None


def order_payload(
    order,
    *,
    guest_token=None,
    admin=False,
    admin_list=False,
    with_payment=True,
    with_customer_note=False,
    request=None,
    now=None,
):
    """``with_payment`` is off in lists: only a single order shows where to pay.

    The buyer's note goes only where the reader is the verified buyer or an Admin, so it is
    opt-in: lists and share links never carry it.
    """
    now = now or timezone.now()
    viewer = getattr(request, "user", None)
    lines = getattr(order, "payload_lines", None)
    if lines is None:
        lines = list(
            order.lines.select_related("product__primary_image").order_by("position", "id")
        )
    version = commerce_contract(request)
    require_order_contract(order, version, lines=lines)
    if admin:
        prefetch_invoice_names([line for line in lines if line.names_snapshot is None])
    result = {
        "id": str(order.pk),
        "can_buy_again": _can_buy_again(order, viewer),
        "reference_code": order.reference_code,
        "source": order.source,
        "admin_initial_status": order.admin_initial_status or None,
        "allowed_actions": allowed_order_actions(order, admin=admin or admin_list, viewer=viewer),
        "status": order.status,
        "payment_status": order.payment_status,
        "payment_qr": store_order_payment_qr(order) if with_payment else None,
        "locale": order.locale,
        "lines": [
            _line_payload(line, request, version=version, invoice_order=order if admin else None)
            for line in lines
        ],
        "shipping_address": {
            "recipient_name": order.recipient_name_snapshot,
            "phone_number": order.phone_e164_snapshot,
            "province_code": order.province_code_snapshot,
            "ward_code": order.ward_code_snapshot,
            "address": order.address_snapshot,
        },
        "subtotal_vnd": str(order.subtotal_vnd),
        "ordered_subtotal_vnd": str(order.ordered_subtotal_vnd),
        "coupon": order.coupon_snapshot,
        "discount_amount_vnd": str(order.discount_amount_vnd),
        "ordered_discount_amount_vnd": str(order.ordered_discount_amount_vnd),
        "shipping_fee_vnd": str(order.shipping_fee_vnd),
        "delivery_date": order.delivery_date.isoformat() if order.delivery_date else None,
        "is_overdue": order_overdue(order, today=now.astimezone(VIETNAM).date()),
        "shipping_benefit": order.shipping_benefit_snapshot,
        "shipping_discount_reason": order.shipping_discount_reason or None,
        "total_vnd": str(order.total_vnd),
        "ordered_total_vnd": str(order.ordered_total_vnd),
        "coins_used": str(order.coins_used),
        "amount_due_vnd": str(order.amount_due_vnd),
        "server_time": now.isoformat(),
        # Steps an order skipped have no timestamp, so clients leave them out.
        "confirmed_at": _timestamp(order.confirmed_at),
        "confirmed_by": _actor(order.confirmed_by_id),
        "prepared_at": _timestamp(order.prepared_at),
        "prepared_by": _actor(order.prepared_by_id),
        "shipping_at": _timestamp(order.shipping_at),
        "shipping_by": _actor(order.shipping_by_id),
        "delivered_at": _timestamp(order.delivered_at),
        "delivered_by": _actor(order.delivered_by_id),
        "payment_received_at": _timestamp(order.payment_received_at),
        "payment_received_by": _actor(order.payment_received_by_id),
        "cancelled_at": _timestamp(order.cancelled_at),
        "returned_at": _timestamp(order.returned_at),
        "partially_returned": partially_returned(order),
        "cancelled_by": _actor(order.cancelled_by_id),
        "cancellation_reason": order.cancellation_reason or None,
        "reconciliation_note": order.reconciliation_note,
        "placed_at": order.placed_at.isoformat(),
        "payment_method": order.payment_method or None,
        "created_at": order.created_at.isoformat(),
        "updated_at": order.updated_at.isoformat(),
    }
    # The buyer's reason and pictures are for them and the Admin only.
    is_buyer = order.buyer_user_id is not None and order.buyer_user_id == getattr(
        viewer, "pk", None
    )
    if admin or admin_list or is_buyer:
        result["return_request"] = return_request_payload(order, request, lines)
    csa = getattr(order, "csa_selection", None)
    if csa:
        result["csa"] = {"round": round_payload(csa.round), "selection": selection_payload(csa)}
    if guest_token:
        result["guest_access_token"] = guest_token
    if admin or with_customer_note:
        result["customer_note"] = order.customer_note
    if admin or admin_list:
        if order.source == StoreOrderSource.ADMIN:
            result["creation"] = {"actor_id": _actor(order.admin_creation_receipt.actor_id)}
        # The internal note is for admins only.
        if admin:
            result["admin_note"] = order.admin_note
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
        for line in lines:
            for item in line.payload_allocations:
                restocked = sum(
                    movement.quantity
                    for movement in item.movements.all()
                    if movement.kind == "restock"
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
                        **({"sale_mode": line.sale_mode_snapshot} if version == 2 else {}),
                    }
                )
    return result


def order_list_queryset(rows, *, admin=False):
    rows = rows.select_related("csa_selection__round", "return_request")
    if admin:
        rows = rows.select_related("admin_creation_receipt")
    return rows.prefetch_related(
        "csa_selection__lines",
        "return_request__images__asset",
        "return_request__lines",
        Prefetch(
            "lines",
            queryset=StoreOrderLine.objects.select_related("product__primary_image").order_by(
                "position", "id"
            ),
            to_attr="payload_lines",
        ),
    )


def public_order_response(order, request, *, with_customer_note=False):
    return no_store(
        Response(
            {"data": order_payload(order, request=request, with_customer_note=with_customer_note)}
        )
    )


def reconcile_public_order_lookup(order, request):
    require_order_contract(order, commerce_contract(request))
    reconcile_csa_order(order.pk)
    # Reread through the visible orders: an Admin may have deleted it meanwhile.
    order.refresh_from_db(from_queryset=StoreOrder.objects.all())


def order_list_page(rows, *, page, page_size, now, contract_version, admin=False):
    rows = rows.annotate(csa_reselection_overdue=overdue_csa_order_filter(now=now))
    items = list(order_list_queryset(rows, admin=admin)[(page - 1) * page_size : page * page_size])
    for order in items:
        require_order_contract(order, contract_version, lines=order.payload_lines)
    overdue_ids = []
    for order in items:
        if order.csa_reselection_overdue:
            reconcile_csa_order(order.pk, now=now)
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
    throttle_classes = [StoreVoucherThrottle]

    def post(self, request):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreQuoteSerializer(
            data=request.data, context=store_purchase_serializer_context(request)
        )
        serializer.is_valid(raise_exception=True)
        try:
            data = preview_store_quote(user=request.user, payload=serializer.validated_data)
        except StoreOrderError as error:
            return store_error(error)
        return no_store(Response({"data": data}))


class PublicStoreCheckoutView(StoreAPIView):
    permission_classes = [AllowAny]
    throttle_classes = [StoreVoucherThrottle]

    def post(self, request):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreCheckoutSerializer(
            data=request.data, context=store_purchase_serializer_context(request)
        )
        serializer.is_valid(raise_exception=True)
        try:
            order, guest_token, created = create_store_checkout(
                user=request.user, payload=serializer.validated_data
            )
        except StoreOrderError as error:
            return store_error(error)
        return no_store(
            Response(
                {
                    "data": order_payload(
                        order, request=request, guest_token=guest_token, with_customer_note=True
                    )
                },
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        )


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
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return public_order_response(order, request, with_customer_note=True)


class SelfStoreOrderListView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]

    def get(self, request):
        contract_version = commerce_contract(request)
        query = StoreOrderQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        now = timezone.now()
        rows = StoreOrder.objects.filter(
            order_list_status_q(query.validated_data.get("status"), now=now),
            buyer_user=request.user,
        ).order_by("-placed_at", "-id")
        page = query.validated_data["page"]
        page_size = query.validated_data["page_size"]
        total = rows.count()
        rows = order_list_page(
            rows, page=page, page_size=page_size, now=now, contract_version=contract_version
        )
        return no_store(
            Response(
                {
                    "data": [
                        order_payload(item, request=request, with_payment=False, now=now)
                        for item in rows
                    ],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )


class SelfStoreOrderDetailView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]

    def get(self, request, order_id):
        order = get_object_or_404(StoreOrder, pk=order_id, buyer_user=request.user)
        require_order_contract(order, commerce_contract(request))
        reconcile_csa_order(order.pk)
        return public_order_response(
            StoreOrder.objects.get(pk=order.pk), request, with_customer_note=True
        )


class SelfStoreReturnRequestView(StoreAPIView):
    permission_classes = [HasMembershipSelfScopes]
    parser_classes = [MultiPartParser]

    def post(self, request, order_id):
        serializer = StoreReturnRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = request_store_return(
                order_id=order_id,
                user=request.user,
                contract_version=commerce_contract(request),
                **serializer.validated_data,
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return public_order_response(
            StoreOrder.objects.get(pk=order.pk), request, with_customer_note=True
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
        # A line removed while preparing was not delivered, so it is not bought again.
        lines = [line for line in lines if line.quantity]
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
        rows = StoreOrder.objects.filter(
            order_list_status_q(query.validated_data.get("status"), now=now)
        )
        if user_id := query.validated_data.get("user_id"):
            rows = rows.filter(buyer_user_id=user_id)
        if payment_status := query.validated_data.get("payment_status"):
            rows = rows.filter(payment_status=payment_status)
        if source := query.validated_data.get("source"):
            rows = rows.filter(source=source)
        if query.validated_data["overdue"]:
            rows = rows.filter(overdue_order_q(now=now))
        if search := query.validated_data["search"]:
            rows = rows.filter(
                Q(reference_code__icontains=search)
                | Q(recipient_name_snapshot__icontains=search)
                | phone_search(search, "phone_e164_snapshot")
            )
        rows = rows.order_by(
            *sort_ordering(
                query.validated_data["sort"],
                ADMIN_STORE_ORDER_SORT_COLUMNS,
                nullable={"delivery_date"},
            )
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
                        order_payload(
                            item, admin_list=True, with_payment=False, request=request, now=now
                        )
                        for item in rows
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


def guest_contact_payload(contact):
    return {
        "id": str(contact.pk),
        "recipient_name": contact.recipient_name,
        "phone_number": contact.phone_e164,
        "province_code": contact.province_code,
        "ward_code": contact.ward_code,
        "address": contact.address,
        "updated_at": _timestamp(contact.updated_at),
    }


class AdminGuestContactView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def finalize_response(self, request, response, *args, **kwargs):
        return no_store(super().finalize_response(request, response, *args, **kwargs))

    def write(self, request, save, *, code=status.HTTP_200_OK):
        serializer = StoreGuestAddressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            contact = save(serializer.validated_data)
        except StoreOrderError as error:
            return store_error(error)
        return Response({"data": guest_contact_payload(contact)}, status=code)


class AdminGuestContactListView(AdminGuestContactView):
    def get(self, request):
        query = GuestContactQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        rows = GuestContact.objects.all()
        if search := query.validated_data["search"]:
            rows = rows.filter(
                Q(recipient_name__icontains=search) | phone_search(search, "phone_e164")
            )
        page = query.validated_data["page"]
        page_size = query.validated_data["page_size"]
        start = (page - 1) * page_size
        return Response(
            {
                "data": [guest_contact_payload(row) for row in rows[start : start + page_size]],
                "meta": {"page": page, "page_size": page_size, "total": rows.count()},
            }
        )

    def post(self, request):
        return self.write(request, create_contact, code=status.HTTP_201_CREATED)


class AdminGuestContactDetailView(AdminGuestContactView):
    def patch(self, request, contact_id):
        return self.write(request, lambda values: update_contact(contact_id, values))

    def delete(self, request, contact_id):
        try:
            delete_contact(contact_id)
        except StoreOrderError as error:
            return store_error(error)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminGuestContactAccountView(AdminAccountPasswordAPIView):
    """Create an account from a saved guest; the guest then leaves the list."""

    def post(self, request, contact_id):
        serializer = GuestAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        key, password = values.pop("idempotency_key"), values.pop("password1")
        try:
            user, created = create_account_from_contact(
                actor=request.user,
                contact_id=contact_id,
                key=key,
                values=values,
                password=password,
            )
        except StoreOrderError as error:
            return store_error(error)
        return Response(
            {"data": AccountSummarySerializer(user).data},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class AdminStoreOrderDetailView(StoreAPIView):
    permission_classes = [IsWebsiteAdmin]

    def get(self, request, order_id):
        rows = StoreOrder.objects.select_related("admin_creation_receipt")
        now = timezone.now()
        prefill = request.query_params.get("prefill") == "1"
        if prefill:
            # Copying an order must leave the source order and its reservations alone.
            rows = rows.annotate(csa_reselection_overdue=overdue_csa_order_filter(now=now))
        # A missing or deleted order answers with the code clients reconcile against.
        order = rows.get(pk=order_id)
        require_order_contract(order, commerce_contract(request))
        if not prefill:
            reconcile_csa_order(order_id, now=now)
            order = rows.get(pk=order_id)
        data = order_payload(order, admin=True, request=request, now=now)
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


class AdminStoreOrderActionView(StoreAPIView):
    """One Admin action on an order: validate, run the service, answer with its receipt."""

    permission_classes = [IsWebsiteAdmin]
    serializer_class = StoreActionSerializer
    action = ""

    def run(self, **kwargs):
        raise NotImplementedError

    def post(self, request, order_id):
        version = commerce_contract(request)
        serializer = self.serializer_class(
            data=request.data, context={"commerce_contract": version}
        )
        serializer.is_valid(raise_exception=True)
        try:
            order = self.run(
                order_id=order_id,
                contract_version=version,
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
            action=self.action,
            idempotency_key=serializer.validated_data["idempotency_key"],
        )


class AdminStoreOrderConfirmView(AdminStoreOrderActionView):
    action = "confirm"

    def run(self, **kwargs):
        return confirm_store_order(**kwargs)


class AdminStoreOrderPrepareView(AdminStoreOrderActionView):
    serializer_class = StorePrepareSerializer
    action = "prepare"

    def run(self, **kwargs):
        return prepare_store_order(**kwargs)


class AdminStoreOrderEditLinesView(AdminStoreOrderActionView):
    serializer_class = StoreEditLinesSerializer
    action = "edit_lines"

    def run(self, **kwargs):
        return edit_store_order_lines(**kwargs)


class AdminStoreOrderEditLinesPreviewView(StoreAPIView):
    """The order as saving these lines would leave it, with Products that may use points."""

    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        version = commerce_contract(request)
        serializer = StoreEditLinesBodySerializer(
            data=request.data, context={"commerce_contract": version}
        )
        serializer.is_valid(raise_exception=True)

        def render(order, eligible):
            return {
                "data": order_payload(order, request=request, admin=True),
                "meta": {"quota_eligible_product_ids": eligible},
            }

        try:
            body = preview_store_order_line_edit(
                order_id=order_id,
                actor=request.user,
                contract_version=version,
                render=render,
                **serializer.validated_data,
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return no_store(Response(body))


class AdminStoreOrderStartDeliveryView(AdminStoreOrderActionView):
    action = "start_delivery"

    def run(self, **kwargs):
        return start_store_delivery(**kwargs)


class AdminStoreOrderDeliverView(AdminStoreOrderActionView):
    action = "deliver"

    def run(self, **kwargs):
        return deliver_store_order(**kwargs)


class AdminStoreOrderRecordPaymentView(AdminStoreOrderActionView):
    serializer_class = StoreRecordPaymentSerializer
    action = "record_payment"

    def run(self, **kwargs):
        return record_store_payment(**kwargs)


class AdminStoreOrderCancelView(AdminStoreOrderActionView):
    serializer_class = StoreCancelSerializer
    action = "cancel"

    def run(self, **kwargs):
        return cancel_store_order(**kwargs)


class AdminStoreOrderReturnPreviewView(StoreAPIView):
    """What taking these products back would refund, and which goods may return to stock."""

    permission_classes = [IsWebsiteAdmin]

    def post(self, request, order_id):
        serializer = StoreReturnPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            data = preview_store_return(
                order_id=order_id,
                actor=request.user,
                contract_version=commerce_contract(request),
                **serializer.validated_data,
            )
        except StoreOrderError as error:
            return store_error(error)
        return no_store(Response({"data": data}))


class AdminStoreOrderReturnApproveView(AdminStoreOrderActionView):
    serializer_class = StoreReturnApproveSerializer
    action = "approve_return"

    def run(self, **kwargs):
        return approve_store_return(**kwargs)


class AdminStoreOrderReturnRejectView(AdminStoreOrderActionView):
    serializer_class = StoreReturnRejectSerializer
    action = "reject_return"

    def run(self, **kwargs):
        return reject_store_return(**kwargs)


class AdminStoreOrderEditNoteView(AdminStoreOrderActionView):
    serializer_class = StoreEditNoteSerializer
    action = "edit_note"

    def run(self, **kwargs):
        return edit_store_order_note(**kwargs)


class AdminStoreOrderDeliveryDateView(AdminStoreOrderActionView):
    serializer_class = StoreDeliveryDateSerializer
    action = "change_delivery_date"

    def run(self, **kwargs):
        return change_store_delivery_date(**kwargs)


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
        response = public_order_response(order, request, with_customer_note=True)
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


def _lookup_session(request):
    token = request.COOKIES.get("nfv_store_lookup", "")
    return (
        StoreGuestLookupSession.objects.select_related("order")
        .filter(
            token_hash=hashlib.sha256(token.encode()).hexdigest() if token else "",
            expires_at__gt=timezone.now(),
            order__deleted_at__isnull=True,
        )
        .first()
    )


class PublicStoreOrderLookupCancelView(StoreAPIView):
    """A guest who looked an order up may cancel it while it is still waiting for review."""

    permission_classes = [AllowAny]

    def post(self, request):
        if error_response := public_store_scope_error(request):
            return error_response
        serializer = StoreLookupCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        session = _lookup_session(request)
        if session is None:
            return store_error(StoreOrderError("store_order_not_found"))
        try:
            order = cancel_looked_up_store_order(
                order_id=session.order_id,
                contract_version=commerce_contract(request),
                idempotency_key=serializer.validated_data["idempotency_key"],
            )
        except (StoreOrder.DoesNotExist, StoreOrderError) as error:
            return store_error(
                error
                if isinstance(error, StoreOrderError)
                else StoreOrderError("store_order_not_found")
            )
        return public_order_response(order, request, with_customer_note=True)


class PublicStoreOrderLookupCurrentView(StoreAPIView):
    permission_classes = [AllowAny]

    def get(self, request):
        session = _lookup_session(request)
        if session is None:
            return store_error(StoreOrderError("store_order_not_found"))
        reconcile_public_order_lookup(session.order, request)
        return public_order_response(session.order, request, with_customer_note=True)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class PublicStoreOrderShareView(StoreAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [JSONParser]
    throttle_classes = [GuestLookupThrottle]

    @sensitive_variables("serializer", "share_token", "order")
    def post(self, request):
        serializer = StoreOrderShareSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        share_token = serializer.validated_data["share_token"]
        try:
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
        except StoreOrderError as error:
            return store_error(error)
        reconcile_csa_order(order.pk)
        order.refresh_from_db(from_queryset=StoreOrder.objects.all())
        return public_order_response(order, request, with_customer_note=True)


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
