from django.db import transaction
from django.db.models import CharField, Count, Exists, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.vary import vary_on_headers
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from commerce.catalog_filters import product_category_filter
from commerce.contract import COMMERCE_CONTRACT_HEADER, commerce_contract, require_weight_contract
from commerce.models import (
    HISTORICAL_ORDER_PRODUCT_STATUSES,
    STORE_CHECKOUT_MAX_LINES,
    Category,
    Product,
    ProductStatus,
    ProductTranslation,
    ShippingAddress,
)
from commerce.public_catalog import (
    _public_product_filter,
    product_quantity_payload,
    public_category_payloads,
    public_product_capacity_page,
    public_product_payload,
    public_product_queryset,
    with_public_product_capacity,
)
from commerce.sale_quantity import SaleMode, minimum_order_price_expression
from commerce.serializers import (
    ADMIN_PRODUCT_SORT_COLUMNS,
    AccountShippingAddressSerializer,
    AdminCreationQuerySerializer,
    AdminShippingAddressSerializer,
    CategoryQuerySerializer,
    CategoryWriteSerializer,
    ProductCreateSerializer,
    ProductQuerySerializer,
    ProductTransitionSerializer,
    ProductUpdateSerializer,
    ProductVersionSerializer,
    PublicStoreLocaleSerializer,
    PublicStoreProductQuerySerializer,
    ShippingLocaleSerializer,
    ShippingQuoteSerializer,
    ShippingSettingsSerializer,
)
from commerce.services import (
    CatalogConflict,
    create_category,
    create_product,
    delete_category,
    delete_product,
    legacy_product_flags,
    product_capabilities,
    transition_product,
    update_category,
    update_product,
)
from commerce.shipping import (
    ShippingAddressBusy,
    UnsupportedShippingArea,
    active_shipping_area,
    admin_shipping_address_payload,
    public_shipping_area_payloads,
    save_admin_shipping_address,
    save_shipping_address,
    save_shipping_settings,
    shipping_address_payload,
    shipping_settings_payload,
)
from config.sorting import sort_ordering
from content.creation_receipts import (
    CreationIdempotencyConflict,
    create_with_receipt,
    creation_receipt_meta,
    find_creation_receipt,
)
from content.models import AdminCreationReceipt, MediaAsset
from content.permissions import IsWebsiteAdmin
from content.serializers import media_payload
from content.services import delete_orphan_media_asset
from content.views import AdminMediaUploadView
from identity.admin_api import AdminAccountAPIView
from members.administrative_units import province_exists
from memberships.permissions import HasMembershipSelfScopes


def no_store(response):
    response["Cache-Control"] = "private, no-store"
    response["Pragma"] = "no-cache"
    return response


def public_cache(response):
    response["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    return response


@method_decorator(vary_on_headers(COMMERCE_CONTRACT_HEADER), name="dispatch")
class PublicStoreCategoryListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        contract_version = commerce_contract(request)
        query = PublicStoreLocaleSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        return public_cache(
            Response(
                {
                    "data": public_category_payloads(
                        query.validated_data["locale"], contract_version=contract_version
                    )
                }
            )
        )


def localized_product_name(locale):
    """The product name in `locale`, falling back to the other language."""
    names = ProductTranslation.objects.filter(product_id=OuterRef("pk")).values("name")
    return Coalesce(
        Subquery(names.filter(locale=locale)[:1]),
        Subquery(names.filter(locale="vi" if locale == "en" else "en")[:1]),
        output_field=CharField(),
    )


@method_decorator(vary_on_headers(COMMERCE_CONTRACT_HEADER), name="dispatch")
class PublicStoreProductListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        contract_version = commerce_contract(request)
        query = PublicStoreProductQuerySerializer(
            data=request.query_params.dict(), context={"commerce_contract": contract_version}
        )
        query.is_valid(raise_exception=True)
        data = query.validated_data
        rows = public_product_queryset(contract_version=contract_version)
        if search := data["search"]:
            rows = rows.filter(
                Q(sku__icontains=search)
                | Q(slug__icontains=search)
                | Q(translations__name__icontains=search)
                | Q(category__translations__name__icontains=search)
                | Q(
                    farm_offers__removed_at__isnull=True,
                    farm_offers__farm__is_active=True,
                    farm_offers__farm__name_vi__icontains=search,
                )
                | Q(
                    farm_offers__removed_at__isnull=True,
                    farm_offers__farm__is_active=True,
                    farm_offers__farm__name_en__icontains=search,
                )
            ).distinct()
        if category_id := data.get("category_id"):
            rows = rows.filter(product_category_filter(category_id))
        if "csa_eligible" in data:
            eligible = Q(
                sale_mode=SaleMode.UNIT,
                csa_quota_group__isnull=False,
                csa_quota_group__is_active=True,
                csa_quota_cost__gt=0,
            )
            rows = rows.filter(eligible if data["csa_eligible"] else ~eligible)
        sort = data["sort"]
        price_field = "retail_price_vnd"
        if contract_version == 2 and (
            "price_min" in data or "price_max" in data or sort in {"price_asc", "price_desc"}
        ):
            price_field = "minimum_order_price_vnd"
            rows = rows.alias(minimum_order_price_vnd=minimum_order_price_expression())
        if "price_min" in data:
            rows = rows.filter(**{f"{price_field}__gte": data["price_min"]})
        if "price_max" in data:
            rows = rows.filter(**{f"{price_field}__lte": data["price_max"]})
        ordering = {
            "default": ("-updated_at", "id"),
            "price_asc": (price_field, "id"),
            "price_desc": (f"-{price_field}", "id"),
            "name": ("localized_name", "id"),
        }[sort]
        if sort == "name":
            rows = rows.annotate(localized_name=localized_product_name(data["locale"]))
        rows = rows.order_by(*ordering)
        page = data["page"]
        page_size = data["page_size"]
        items, total = public_product_capacity_page(rows, page=page, page_size=page_size)
        return no_store(
            Response(
                {
                    "data": [
                        public_product_payload(
                            item, request, data["locale"], contract_version=contract_version
                        )
                        for item in items
                    ],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )


@method_decorator(vary_on_headers(COMMERCE_CONTRACT_HEADER), name="dispatch")
class PublicStoreProductDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug):
        contract_version = commerce_contract(request)
        query = PublicStoreLocaleSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        items = with_public_product_capacity(
            public_product_queryset(detail=True, contract_version=contract_version).filter(
                slug=slug
            )
        )
        if not items:
            raise NotFound()
        (item,) = items
        return no_store(
            Response(
                {
                    "data": public_product_payload(
                        item,
                        request,
                        query.validated_data["locale"],
                        detail=True,
                        contract_version=contract_version,
                    )
                }
            )
        )


class PublicShippingAreaListView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        query = ShippingLocaleSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        return public_cache(
            Response({"data": public_shipping_area_payloads(query.validated_data["locale"])})
        )


class PublicShippingQuoteView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = ShippingQuoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        area = active_shipping_area(**serializer.validated_data)
        return no_store(
            Response(
                {
                    "data": {
                        "supported": area is not None,
                        "shipping_fee_vnd": str(area.shipping_fee_vnd) if area else None,
                    }
                }
            )
        )


class SelfShippingAddressView(APIView):
    permission_classes = [HasMembershipSelfScopes]

    def get(self, request):
        item = ShippingAddress.objects.filter(user=request.user).first()
        payload = shipping_address_payload(item, include_checkout_version=True) if item else None
        return no_store(Response({"data": payload}))

    def put(self, request):
        serializer = AccountShippingAddressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = save_shipping_address(user=request.user, data=serializer.validated_data)
        except UnsupportedShippingArea:
            return no_store(unsupported_shipping_area_response())
        except ShippingAddressBusy:
            return no_store(shipping_address_busy_response())
        return no_store(
            Response({"data": shipping_address_payload(item, include_checkout_version=True)})
        )


def unsupported_shipping_area_response():
    return Response(
        {
            "errors": [
                {
                    "code": "shipping_area_unsupported",
                    "detail": "The selected shipping area is not supported.",
                }
            ]
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


class AdminUserShippingAddressView(AdminAccountAPIView):
    def finalize_response(self, request, response, *args, **kwargs):
        return no_store(super().finalize_response(request, response, *args, **kwargs))

    def put(self, request, user_id):
        serializer = AdminShippingAddressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        expected_updated_at = data.pop("expected_updated_at")
        try:
            item = save_admin_shipping_address(
                actor=request.user,
                user_id=user_id,
                data=data,
                expected_updated_at=expected_updated_at,
            )
        except UnsupportedShippingArea:
            return unsupported_shipping_area_response()
        except ShippingAddressBusy:
            return shipping_address_busy_response()
        return Response({"data": admin_shipping_address_payload(item)})


def shipping_address_busy_response():
    return Response(
        {"errors": [{"code": "shipping_address_busy"}]},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


class AdminShippingSettingsView(APIView):
    permission_classes = [IsWebsiteAdmin]

    def get(self, request, province_code):
        if not province_exists(province_code):
            raise NotFound
        return no_store(Response({"data": shipping_settings_payload(province_code=province_code)}))

    def put(self, request, province_code):
        if not province_exists(province_code):
            raise NotFound
        serializer = ShippingSettingsSerializer(
            data=request.data,
            context={"province_code": province_code},
        )
        serializer.is_valid(raise_exception=True)
        payload = save_shipping_settings(
            province_code=province_code,
            data=serializer.validated_data,
        )
        return no_store(Response({"data": payload}))


def category_queryset():
    return (
        Category.objects.select_related("parent__parent")
        .prefetch_related("translations")
        .annotate(
            has_children=Exists(Category.objects.filter(parent_id=OuterRef("pk"))),
            product_count=Count("products", distinct=True),
        )
        .order_by("sort_order", "slug", "id")
    )


def product_queryset(*, include_document=True):
    return Product.objects.select_related(
        "category", "csa_quota_group", "primary_image"
    ).prefetch_related(
        Prefetch(
            "translations",
            queryset=ProductTranslation.objects.all()
            if include_document
            else ProductTranslation.objects.defer("description_document"),
        ),
        "csa_quota_group__translations",
    )


def _translations(item, *, include_document=True):
    return [
        {
            "locale": translation.locale,
            "name": translation.name,
            "description": translation.description,
            **(
                {
                    "short_description": translation.short_description,
                    "subtitle": translation.subtitle,
                    **(
                        {"description_document": translation.description_document}
                        if include_document
                        else {}
                    ),
                }
                if hasattr(translation, "short_description")
                else {}
            ),
        }
        for translation in item.translations.all()
    ]


def _category_depth(category):
    return (
        1
        + (1 if category.parent_id else 0)
        + (1 if category.parent_id and category.parent.parent_id else 0)
    )


def category_payload(item):
    return {
        "id": str(item.pk),
        "parent_id": str(item.parent_id) if item.parent_id else None,
        "slug": item.slug,
        "sort_order": item.sort_order,
        "is_active": item.is_active,
        "depth": _category_depth(item),
        "has_children": item.has_children
        if hasattr(item, "has_children")
        else item.children.exists(),
        "product_count": (
            item.product_count if hasattr(item, "product_count") else item.products.count()
        ),
        "translations": _translations(item),
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }


def product_payload(item, request, *, include_document=True, contract_version):
    require_weight_contract(item.sale_mode, contract_version)
    group = item.csa_quota_group
    return {
        "id": str(item.pk),
        "category_id": str(item.category_id),
        "category_slug": item.category.slug,
        "sku": item.sku,
        "slug": item.slug,
        "unit_size": str(item.unit_size),
        "unit_label_vi": item.unit_label_vi,
        "unit_label_en": item.unit_label_en,
        "retail_price_vnd": str(item.retail_price_vnd),
        **(
            product_quantity_payload(
                item, available_quantity=getattr(item, "available_quantity", None)
            )
            if contract_version == 2
            else {}
        ),
        "csa_quota_group_id": str(item.csa_quota_group_id) if group else None,
        "csa_quota_group": (
            {
                "id": str(group.pk),
                "name": group.name,
                "translations": [
                    {
                        "locale": translation.locale,
                        "name": translation.name,
                        "short_description": translation.short_description,
                    }
                    for translation in group.translations.all()
                ],
            }
            if group
            else None
        ),
        "csa_quota_cost": item.csa_quota_cost,
        "primary_image_id": str(item.primary_image_id) if item.primary_image_id else None,
        "primary_image": media_payload(item.primary_image, request) if item.primary_image else None,
        "status": item.status,
        "version": item.version,
        **legacy_product_flags(item.status),
        **(
            {"capabilities": product_capabilities(item, include_sale_mode=contract_version == 2)}
            if include_document
            else {}
        ),
        "translations": _translations(item, include_document=include_document),
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }


def conflict_response(error):
    return no_store(Response({"errors": [{"code": error.code}]}, status=status.HTTP_409_CONFLICT))


class AdminCategoryViewSet(viewsets.ViewSet):
    permission_classes = [IsWebsiteAdmin]
    lookup_value_converter = "uuid"

    def list(self, request):
        query = CategoryQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        rows = category_queryset()
        if search := query.validated_data["search"]:
            rows = rows.filter(
                Q(slug__icontains=search) | Q(translations__name__icontains=search)
            ).distinct()
        if "is_active" in query.validated_data:
            rows = rows.filter(is_active=query.validated_data["is_active"])
        return no_store(Response({"data": [category_payload(item) for item in rows]}))

    def create(self, request):
        serializer = CategoryWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            category = create_category(actor=request.user, payload=serializer.validated_data)
        except CatalogConflict as error:
            return conflict_response(error)
        item = category_queryset().get(pk=category.pk)
        return no_store(Response({"data": category_payload(item)}, status=status.HTTP_201_CREATED))

    def retrieve(self, request, pk=None):
        item = get_object_or_404(category_queryset(), pk=pk)
        return no_store(Response({"data": category_payload(item)}))

    def partial_update(self, request, pk=None):
        category = get_object_or_404(Category, pk=pk)
        serializer = CategoryWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            update_category(
                actor=request.user, category=category, payload=serializer.validated_data
            )
        except CatalogConflict as error:
            return conflict_response(error)
        return no_store(Response({"data": category_payload(category_queryset().get(pk=pk))}))

    def destroy(self, request, pk=None):
        category = get_object_or_404(Category, pk=pk)
        try:
            delete_category(actor=request.user, category=category)
        except CatalogConflict as error:
            return conflict_response(error)
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminProductViewSet(viewsets.ViewSet):
    permission_classes = [IsWebsiteAdmin]
    lookup_value_converter = "uuid"

    def handle_exception(self, exc):
        return no_store(super().handle_exception(exc))

    def list(self, request):
        contract_version = commerce_contract(request)
        if "creation_key" in request.query_params:
            query = AdminCreationQuerySerializer(data=request.query_params)
            query.is_valid(raise_exception=True)
            if len(request.query_params.getlist("creation_key")) != 1:
                raise ValidationError({"creation_key": "Provide this parameter once."})
            receipt = find_creation_receipt(
                actor=request.user,
                action=AdminCreationReceipt.Action.PRODUCT,
                key=query.validated_data["creation_key"],
            )
            if receipt is None:
                return no_store(
                    Response({"errors": [{"code": "create_receipt_not_found"}]}, status=404)
                )
            return self.creation_response(
                request, receipt, created=False, contract_version=contract_version
            )
        if {"order_kind", "product_ids"} & request.query_params.keys():
            for key, values in request.query_params.lists():
                if len(values) > 1:
                    raise ValidationError({key: "Provide this parameter once."})
        query = ProductQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        data = query.validated_data
        rows = product_queryset(include_document=False)
        order_kind = data.get("order_kind")
        if order_kind == "new":
            rows = rows.filter(_public_product_filter(contract_version=2))
        elif order_kind == "historical":
            rows = rows.filter(status__in=HISTORICAL_ORDER_PRODUCT_STATUSES)
        if "product_ids" in data:
            rows = rows.filter(pk__in=data["product_ids"])
        if search := data["search"]:
            rows = rows.filter(
                Q(sku__icontains=search)
                | Q(slug__icontains=search)
                | Q(translations__name__icontains=search)
                | Q(translations__short_description__icontains=search)
            ).distinct()
        if "category_id" in data:
            rows = rows.filter(product_category_filter(data["category_id"]))
        if "status" in data:
            rows = rows.filter(status=data["status"])
        if {"is_active", "is_published"} & data.keys():
            rows = rows.filter(
                status__in=[
                    value
                    for value in ProductStatus.values
                    if all(
                        data.get(key, flag) == flag
                        for key, flag in legacy_product_flags(value).items()
                    )
                ]
            )
        if "csa_eligible" in data:
            rows = rows.filter(csa_quota_group__isnull=not data["csa_eligible"])
        if sort := data.get("sort"):
            if sort.startswith("name_"):
                rows = rows.annotate(localized_name=localized_product_name(data["locale"]))
            rows = rows.order_by(*sort_ordering(sort, ADMIN_PRODUCT_SORT_COLUMNS))
        page = data["page"]
        page_size = STORE_CHECKOUT_MAX_LINES if "product_ids" in data else 30
        if order_kind == "new" and contract_version == 2:
            items, total = public_product_capacity_page(rows, page=page, page_size=page_size)
        else:
            # Counting ids keeps the per-row name lookup of a sort by name out of the query.
            total = rows.values("pk").count()
            items = rows[(page - 1) * page_size : page * page_size]
        return no_store(
            Response(
                {
                    "data": [
                        product_payload(
                            item, request, include_document=False, contract_version=contract_version
                        )
                        for item in items
                    ],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )

    def create(self, request):
        contract_version = commerce_contract(request)
        if hasattr(request.data, "get"):
            require_weight_contract(request.data.get("sale_mode"), contract_version)
        serializer = ProductCreateSerializer(
            data=request.data, context={"commerce_contract": contract_version}
        )
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        key = data.pop("idempotency_key", None)
        try:
            if key is not None:
                receipt, created = create_with_receipt(
                    actor=request.user,
                    action=AdminCreationReceipt.Action.PRODUCT,
                    key=key,
                    payload=data,
                    create=lambda: create_product(actor=request.user, payload=data),
                )
                return self.creation_response(
                    request, receipt, created=created, contract_version=contract_version
                )
            product = create_product(actor=request.user, payload=data)
        except CatalogConflict as error:
            return conflict_response(error)
        except CreationIdempotencyConflict:
            return conflict_response(CatalogConflict("idempotency_conflict"))
        item = get_object_or_404(product_queryset(), pk=product.pk)
        return no_store(
            Response(
                {"data": product_payload(item, request, contract_version=contract_version)},
                status=status.HTTP_201_CREATED,
            )
        )

    def creation_response(self, request, receipt, *, created, contract_version):
        item = product_queryset().filter(pk=receipt.resource_id).first()
        return no_store(
            Response(
                {
                    "data": product_payload(item, request, contract_version=contract_version)
                    if item
                    else None,
                    "meta": creation_receipt_meta(receipt, replayed=not created),
                },
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        )

    def retrieve(self, request, pk=None):
        item = get_object_or_404(product_queryset(), pk=pk)
        return no_store(
            Response(
                {
                    "data": product_payload(
                        item, request, contract_version=commerce_contract(request)
                    )
                }
            )
        )

    @transaction.atomic
    def partial_update(self, request, pk=None):
        product = get_object_or_404(Product, pk=pk)
        contract_version = commerce_contract(request)
        require_weight_contract(product.sale_mode, contract_version)
        serializer = ProductUpdateSerializer(
            instance=product,
            data=request.data,
            partial=True,
            context={"commerce_contract": contract_version},
        )
        serializer.is_valid(raise_exception=True)
        try:
            data = dict(serializer.validated_data)
            version = data.pop("version", None)
            update_product(
                actor=request.user,
                product=product,
                payload=data,
                version=version,
                contract_version=contract_version,
            )
        except Product.DoesNotExist as error:
            raise NotFound() from error
        except CatalogConflict as error:
            return conflict_response(error)
        return no_store(
            Response(
                {
                    "data": product_payload(
                        get_object_or_404(product_queryset(), pk=pk),
                        request,
                        contract_version=contract_version,
                    )
                }
            )
        )

    @action(detail=True, methods=["post"], url_path="transition")
    @transaction.atomic
    def transition(self, request, pk=None):
        contract_version = commerce_contract(request)
        if contract_version == 1:
            product = get_object_or_404(Product.objects.only("sale_mode"), pk=pk)
            require_weight_contract(product.sale_mode, contract_version)
        serializer = ProductTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            transition_product(actor=request.user, product_id=pk, **serializer.validated_data)
        except Product.DoesNotExist as error:
            raise NotFound() from error
        except CatalogConflict as error:
            return conflict_response(error)
        return no_store(
            Response(
                {
                    "data": product_payload(
                        get_object_or_404(product_queryset(), pk=pk),
                        request,
                        contract_version=contract_version,
                    )
                }
            )
        )

    def destroy(self, request, pk=None):
        product = get_object_or_404(Product, pk=pk)
        contract_version = commerce_contract(request)
        require_weight_contract(product.sale_mode, contract_version)
        serializer = ProductVersionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            delete_product(
                actor=request.user,
                product=product,
                contract_version=contract_version,
                **serializer.validated_data,
            )
        except Product.DoesNotExist as error:
            raise NotFound() from error
        except CatalogConflict as error:
            return conflict_response(error)
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminProductMediaUploadView(AdminMediaUploadView):
    storage_prefix = "products"
    audit_action = "store_product.media.upload"

    def post(self, request):
        return no_store(super().post(request))


class AdminProductMediaDetailView(APIView):
    permission_classes = [IsWebsiteAdmin]

    def delete(self, request, media_id):
        image = MediaAsset.objects.filter(pk=media_id).first()
        if image is None or not image.file.name.startswith("products/"):
            raise NotFound()
        if not delete_orphan_media_asset(asset_id=media_id, storage_prefix="products"):
            return conflict_response(CatalogConflict("product_media_in_use"))
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))
