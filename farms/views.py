from django.db import transaction
from django.db.models import Exists, Func, OuterRef, Q, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotAuthenticated, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from commerce.catalog_filters import product_category_filter
from commerce.contract import CommerceReadConflict, commerce_contract, require_weight_contract
from commerce.inventory import inventory_capacity, inventory_wire_quantity
from commerce.models import Product, ProductStatus, ProductTranslation
from commerce.sale_quantity import SaleMode
from config.phones import (
    InvalidPhoneNumber,
    format_vietnam_phone,
    normalize_vietnam_phone,
    phone_search,
)
from content.authentication import CoreBearerAuthentication
from content.creation_receipts import (
    CreationIdempotencyConflict,
    creation_receipt_meta,
    find_creation_receipt,
)
from content.models import AdminCreationReceipt, MediaAsset, TrackerFarm
from content.permissions import IsWebsiteAdmin
from content.serializers import (
    TrackerFarmDeleteSerializer,
    admin_tracker_farm_payload,
    media_payload,
)
from content.services import delete_orphan_media_asset, tracker_farm_queryset
from content.views import AdminMediaUploadView, admin_tracker_write_payload
from farms.models import Farm, FarmProduct, FarmProductStockBatch
from farms.serializers import (
    BulkStockBatchWriteSerializer,
    FarmCatalogQuerySerializer,
    FarmCreationRecoverySerializer,
    FarmDeleteSerializer,
    FarmProductBulkRemoveSerializer,
    FarmProductLinkSerializer,
    FarmProductRevisionSerializer,
    FarmQuerySerializer,
    FarmSupplyListQuerySerializer,
    FarmUpdateSerializer,
    FarmWriteSerializer,
    GrowthTrackerUpdateSerializer,
    GrowthTrackerWriteSerializer,
    StockBatchCancelSerializer,
    StockBatchQuerySerializer,
    StockBatchUpdateSerializer,
    StockWriteOffSerializer,
    VersionedStockBatchWriteSerializer,
)
from farms.services import (
    FarmConflict,
    cancel_stock_batch,
    create_farm,
    create_growth_tracker_profile,
    create_stock_batch,
    create_stock_batches_bulk,
    delete_farm,
    delete_farm_product,
    delete_growth_tracker_profile,
    delete_stock_batch,
    farm_capabilities,
    farm_product_deletion_blocker,
    farm_product_queryset,
    farm_product_removal_blocker,
    farm_queryset,
    link_farm_products,
    remove_farm_products_bulk,
    require_farm_receipt_contract,
    stock_batch_queryset,
    stock_batches_holding_reservations,
    update_farm,
    update_growth_tracker_profile,
    update_stock_batch,
)
from farms.stock import (
    OPEN_STOCK_BATCH_STATUSES,
    is_current_stock_batch,
    is_historical_stock_batch,
    one_snapshot,
    stock_batch_source_blocker,
    stock_batch_status,
)
from farms.write_offs import create_stock_write_off


def no_store(response):
    response["Cache-Control"] = "private, no-store"
    response["Pragma"] = "no-cache"
    return response


def conflict_detail(code, context=None):
    return {"code": code, **({"context": context} if context else {})}


def conflict(code, context=None):
    return no_store(
        Response({"errors": [conflict_detail(code, context)]}, status=status.HTTP_409_CONFLICT)
    )


def farm_payload(farm, request, *, detail=False):
    photos = [media_payload(photo.image, request) for photo in farm.photos.all()]
    capabilities = (
        {
            "capabilities": {
                **farm_capabilities(farm.pk),
                "can_add_supply": farm.can_add_supply,
            }
        }
        if detail
        else {}
    )
    return {
        "id": str(farm.pk),
        "contact_phone": format_vietnam_phone(farm.contact_phone),
        "name_en": farm.name_en,
        "name_vi": farm.name_vi,
        "location_en": farm.location_en,
        "location_vi": farm.location_vi,
        "description_en": farm.description_en,
        "description_vi": farm.description_vi,
        "image": media_payload(farm.image, request) if farm.image else None,
        "photos": photos,
        "is_active": farm.is_active,
        "in_stock_product_count": farm.in_stock_product_count,
        "out_of_stock_product_count": farm.out_of_stock_product_count,
        "version": farm.version,
        "created_at": farm.created_at.isoformat(),
        "updated_at": farm.updated_at.isoformat(),
        **capabilities,
    }


def sale_mode_fields(sale_mode, contract_version):
    require_weight_contract(sale_mode, contract_version)
    return {"sale_mode": sale_mode} if contract_version == 2 else {}


def farm_product_payload(row, *, contract_version):
    names = {item.locale: item.name for item in row.product.translations.all()}
    return {
        "id": str(row.pk),
        "farm_id": str(row.farm_id),
        "product_id": str(row.product_id),
        "sku": row.product.sku,
        "name_vi": names.get("vi") or names.get("en") or row.product.sku,
        "name_en": names.get("en") or names.get("vi") or row.product.sku,
        "unit_size": str(row.product.unit_size),
        "unit_label_vi": row.product.unit_label_vi,
        "unit_label_en": row.product.unit_label_en,
        **sale_mode_fields(row.product.sale_mode, contract_version),
        "is_active": row.is_active,
        "product_status": row.product.status,
        "supply_status": "removed" if row.removed_at is not None else "supplying",
        "removed_at": row.removed_at.isoformat() if row.removed_at is not None else None,
        "version": row.version,
        "supply_generation": row.supply_generation,
        "initial_quantity": inventory_wire_quantity(row.initial_quantity),
        "net_sold_quantity": inventory_wire_quantity(row.net_sold_quantity),
        "written_off_quantity": inventory_wire_quantity(row.written_off_quantity),
        "available_quantity": inventory_wire_quantity(row.available_quantity),
        "batch_count": row.batch_count,
        "active_batch_count": row.active_batch_count,
        "has_supply_history": row.batch_count > 0 or row.has_legacy_supply_history,
        "next_expiry_date": row.next_expiry_date.isoformat() if row.next_expiry_date else None,
    }


def stock_batch_payload(batch, *, contract_version, today=None, holding=None):
    """``holding``: ids of the batches orders or CSA need, when read for a whole page."""
    today = today or timezone.localdate()
    remaining = batch.remaining_quantity
    available = remaining if is_current_stock_batch(batch, today=today) else 0
    status = stock_batch_status(batch, today=today)
    # Entered by mistake and untouched: it can be deleted instead of cancelled, unless
    # it is the stock that orders or CSA hold.
    deletable = not batch.has_stock_records and status in OPEN_STOCK_BATCH_STATUSES
    if deletable:
        if holding is None:
            holding = stock_batches_holding_reservations([batch])
        deletable = batch.pk not in holding
    return {
        "id": str(batch.pk),
        "farm_product_id": str(batch.farm_product_id),
        "start_date": batch.start_date.isoformat(),
        "end_date": batch.end_date.isoformat(),
        "quantity_units": batch.quantity_units,
        **sale_mode_fields(batch.sale_mode_snapshot, contract_version),
        **(
            {
                "unit_size": str(batch.unit_size_snapshot),
                "unit_label_vi": batch.unit_label_vi_snapshot,
                "unit_label_en": batch.unit_label_en_snapshot,
            }
            if contract_version == 2
            else {}
        ),
        "net_sold_quantity": batch.net_sold_quantity,
        "written_off_quantity": batch.written_off_quantity,
        "remaining_quantity": remaining,
        "available_quantity": available,
        "status": status,
        "deletable": deletable,
        "version": batch.version,
        "source_version": batch.farm_product.version,
        "supply_generation": batch.supply_generation,
        "is_historical": is_historical_stock_batch(batch),
        "created_at": batch.created_at.isoformat(),
        "updated_at": batch.updated_at.isoformat(),
    }


def require_batch_contract(rows, product, contract_version):
    """A v1 client cannot read weight batches or packs that differ from the product's.

    Its batch has no unit of its own, so it would show the product's pack size instead.
    """
    if contract_version != 1:
        return
    # Compare exact label bytes even when MySQL ignores case and accents.
    incompatible = rows.alias(
        unit_label_vi_hex=Func("unit_label_vi_snapshot", function="HEX"),
        unit_label_en_hex=Func("unit_label_en_snapshot", function="HEX"),
    ).filter(
        Q(sale_mode_snapshot=SaleMode.WEIGHT)
        | ~Q(
            unit_size_snapshot=product.unit_size,
            unit_label_vi_hex=product.unit_label_vi.encode("utf-8").hex().upper(),
            unit_label_en_hex=product.unit_label_en.encode("utf-8").hex().upper(),
        )
    )
    if incompatible.exists():
        require_weight_contract(SaleMode.WEIGHT, contract_version)


def stock_write_off_payload(write_off):
    return {
        "id": str(write_off.pk),
        "batch_id": str(write_off.batch_id),
        "kind": write_off.kind,
        "quantity": write_off.quantity,
        "effective_date": write_off.effective_date.isoformat(),
        "reason": write_off.reason,
        "actor_id": str(write_off.actor_id) if write_off.actor_id else None,
        "created_at": write_off.created_at.isoformat(),
    }


def available_product_payload(product, request, *, contract_version):
    names = {item.locale: item.name for item in product.translations.all()}
    removed_source = (
        {
            "id": str(product.removed_source_id),
            "version": product.removed_source_version,
            "supply_generation": product.removed_source_generation,
        }
        if product.removed_source_id is not None
        else None
    )
    return {
        "id": str(product.pk),
        "sku": product.sku,
        "primary_image": media_payload(product.primary_image, request)
        if product.primary_image
        else None,
        "name_vi": names.get("vi") or names.get("en") or product.sku,
        "name_en": names.get("en") or names.get("vi") or product.sku,
        "unit_size": str(product.unit_size),
        "unit_label_vi": product.unit_label_vi,
        "unit_label_en": product.unit_label_en,
        **sale_mode_fields(product.sale_mode, contract_version),
        "link_state": "removed" if removed_source else "unlinked",
        "removed_source": removed_source,
    }


def farm_creation_receipt(request, action):
    if len(request.query_params.getlist("creation_key")) > 1:
        raise ValidationError({"creation_key": "Provide one receipt key."})
    query = FarmCreationRecoverySerializer(data=request.query_params.dict())
    query.is_valid(raise_exception=True)
    return find_creation_receipt(
        actor=request.user, action=action, key=query.validated_data["creation_key"]
    )


def farm_creation_receipt_not_found():
    return no_store(Response({"errors": [{"code": "create_receipt_not_found"}]}, status=404))


def reauthorize_farm_admin(view):
    # A write can wait on locks while the token or Admin permission changes.
    credentials = CoreBearerAuthentication().authenticate(view.request)
    if credentials is None or credentials[0].pk != view.request.user.pk:
        raise NotAuthenticated()
    view.request.user, view.request.auth = credentials
    view.check_permissions(view.request)
    return view.request.user


class AdminFarmCommerceView(APIView):
    permission_classes = [IsWebsiteAdmin]
    authorize_write = reauthorize_farm_admin

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.contract_version = commerce_contract(request)

    def finalize_response(self, request, response, *args, **kwargs):
        return no_store(super().finalize_response(request, response, *args, **kwargs))


def source_capabilities(source, *, now, contract_version=1):
    blockers = {}
    if batch_blocker := stock_batch_source_blocker(source):
        blockers["create_batch"] = conflict_detail(batch_blocker)
    if source.removed_at is not None:
        blockers["remove"] = conflict_detail("farm_product_removed")
        if source.product.status != ProductStatus.ACTIVE:
            blockers["readd"] = conflict_detail("product_not_selling")
    else:
        if blocker := farm_product_removal_blocker(
            source, now=now, contract_version=contract_version
        ):
            blockers["remove"] = conflict_detail(blocker.code, blocker.context)
        blockers["readd"] = conflict_detail("farm_product_not_removed")
    if blocker := farm_product_deletion_blocker(source, now=now, contract_version=contract_version):
        blockers["delete"] = conflict_detail(blocker.code, blocker.context)
    return {
        "can_remove": "remove" not in blockers,
        "can_delete": "delete" not in blockers,
        "can_readd": "readd" not in blockers,
        "can_create_batch": "create_batch" not in blockers,
        "blockers": blockers,
    }


class AdminFarmListView(APIView):
    permission_classes = [IsWebsiteAdmin]

    def get(self, request):
        query = FarmQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        rows = farm_queryset()
        search = query.validated_data["search"].strip()
        if search:
            phone_match = phone_search(search, "contact_phone")
            try:
                canonical_phone = normalize_vietnam_phone(search)
            except InvalidPhoneNumber:
                pass
            else:
                phone_match |= Q(contact_phone=canonical_phone)
            rows = rows.filter(
                Q(name_en__icontains=search)
                | Q(name_vi__icontains=search)
                | Q(location_en__icontains=search)
                | Q(location_vi__icontains=search)
                | phone_match
            )
        if "is_active" in query.validated_data:
            rows = rows.filter(is_active=query.validated_data["is_active"])
        page = query.validated_data["page"]
        page_size = 20
        count = rows.count()
        rows = rows.order_by("name_en", "id")[(page - 1) * page_size : page * page_size]
        return no_store(
            Response(
                {
                    "data": [farm_payload(row, request) for row in rows],
                    "meta": {"page": page, "page_size": page_size, "total": count},
                }
            )
        )

    def post(self, request):
        serializer = FarmWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        farm = create_farm(actor=request.user, data=serializer.validated_data)
        farm = get_object_or_404(farm_queryset(), pk=farm.pk)
        return no_store(
            Response({"data": farm_payload(farm, request)}, status=status.HTTP_201_CREATED)
        )


class AdminFarmDetailView(APIView):
    permission_classes = [IsWebsiteAdmin]
    authorize_write = reauthorize_farm_admin

    def get(self, request, farm_id):
        farm = get_object_or_404(farm_queryset(include_supply_capability=True), pk=farm_id)
        try:
            payload = farm_payload(farm, request, detail=True)
        except Farm.DoesNotExist as error:
            # Deleted while its capabilities were read.
            raise Http404 from error
        return no_store(Response({"data": payload}))

    def patch(self, request, farm_id):
        get_object_or_404(Farm, pk=farm_id)
        serializer = FarmUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        version = data.pop("version")
        try:
            farm = update_farm(
                farm_id=farm_id, actor=request.user, expected_version=version, data=data
            )
        except FarmConflict as error:
            return conflict(error.code)
        except Farm.DoesNotExist as error:
            raise Http404 from error
        farm = get_object_or_404(farm_queryset(include_supply_capability=True), pk=farm.pk)
        try:
            payload = farm_payload(farm, request, detail=True)
        except Farm.DoesNotExist as error:
            # Deleted after the update, while its capabilities were read.
            raise Http404 from error
        return no_store(Response({"data": payload}))

    def delete(self, request, farm_id):
        serializer = FarmDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            delete_farm(
                farm_id=farm_id,
                actor=request.user,
                expected_revision=serializer.validated_data["expected_revision"],
                authorize_write=self.authorize_write,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        except Farm.DoesNotExist as error:
            raise Http404 from error
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminFarmProductListView(AdminFarmCommerceView):
    # ``available_quantity`` and ``sellable_quantity`` must come from the same moment.
    @one_snapshot()
    def get(self, request, farm_id):
        get_object_or_404(Farm, pk=farm_id)
        query = FarmSupplyListQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        # One clock for both numbers, so a read across midnight cannot split them.
        now = timezone.now()
        rows = (
            farm_product_queryset(today=timezone.localdate(now))
            .filter(farm_id=farm_id)
            .select_related("product__primary_image")
        )
        if category_id := query.validated_data.get("category_id"):
            rows = rows.filter(product_category_filter(category_id, product_path="product"))
        if product_status := query.validated_data.get("product_status"):
            rows = rows.filter(product__status=product_status)
        supply_status = query.validated_data["supply_status"]
        if supply_status != "all":
            rows = rows.filter(removed_at__isnull=supply_status == "supplying")
        search = query.validated_data["search"].strip()
        if search:
            matching_translation = ProductTranslation.objects.filter(
                product_id=OuterRef("product_id"),
                name__icontains=search,
            )
            rows = rows.filter(Q(product__sku__icontains=search) | Exists(matching_translation))
        page = query.validated_data["page"]
        page_size = 20
        total = rows.count()
        rows = list(rows.order_by("product__sku", "id")[(page - 1) * page_size : page * page_size])
        # The same free stock the stock ledger shows as sellable: after order and CSA holds.
        capacity = inventory_capacity(
            sorted({row.product_id for row in rows if row.removed_at is None}),
            now=now,
        )
        return no_store(
            Response(
                {
                    "data": [
                        {
                            **farm_product_payload(row, contract_version=self.contract_version),
                            "sellable_quantity": inventory_wire_quantity(
                                capacity.remaining(row.product_id, row.farm_id)
                                if row.removed_at is None
                                else 0
                            ),
                            "primary_image": media_payload(row.product.primary_image, request)
                            if row.product.primary_image
                            else None,
                        }
                        for row in rows
                    ],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )

    def post(self, request, farm_id):
        get_object_or_404(Farm, pk=farm_id)
        return conflict("farm_product_legacy_write_disabled")


class AdminFarmAvailableProductListView(AdminFarmCommerceView):
    def get(self, request, farm_id):
        get_object_or_404(Farm, pk=farm_id)
        query = FarmCatalogQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        sources = FarmProduct.objects.filter(farm_id=farm_id, product_id=OuterRef("pk"))
        rows = Product.objects.filter(status=ProductStatus.ACTIVE).filter(
            ~Exists(sources.filter(removed_at__isnull=True))
        )
        if category_id := query.validated_data.get("category_id"):
            rows = rows.filter(product_category_filter(category_id))
        search = query.validated_data["search"].strip()
        if search:
            matching_translation = ProductTranslation.objects.filter(
                product_id=OuterRef("pk"), name__icontains=search
            )
            rows = rows.filter(Q(sku__icontains=search) | Exists(matching_translation))
        page = query.validated_data["page"]
        page_size = 30
        total = rows.count()
        removed = sources.filter(removed_at__isnull=False).order_by()
        rows = (
            rows.annotate(
                removed_source_id=Subquery(removed.values("pk")[:1]),
                removed_source_version=Subquery(removed.values("version")[:1]),
                removed_source_generation=Subquery(removed.values("supply_generation")[:1]),
            )
            .select_related("primary_image")
            .prefetch_related("translations")
            .order_by("sku", "id")[(page - 1) * page_size : page * page_size]
        )
        return no_store(
            Response(
                {
                    "data": [
                        available_product_payload(
                            product, request, contract_version=self.contract_version
                        )
                        for product in rows
                    ],
                    "meta": {"page": page, "page_size": page_size, "total": total},
                }
            )
        )


class AdminFarmProductDetailView(AdminFarmCommerceView):
    def get(self, request, farm_id, product_id):
        now = timezone.now()
        source = get_object_or_404(
            farm_product_queryset(today=timezone.localdate(now)),
            farm_id=farm_id,
            product_id=product_id,
        )
        payload = farm_product_payload(source, contract_version=self.contract_version)
        payload["capabilities"] = source_capabilities(
            source, now=now, contract_version=self.contract_version
        )
        return no_store(Response({"data": payload}))

    def patch(self, request, farm_id, product_id):
        get_object_or_404(FarmProduct, farm_id=farm_id, product_id=product_id)
        return conflict("farm_product_legacy_write_disabled")

    @transaction.atomic
    def delete(self, request, farm_id, product_id):
        get_object_or_404(FarmProduct.objects.only("pk"), farm_id=farm_id, product_id=product_id)
        serializer = FarmProductRevisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            delete_farm_product(
                farm_id=farm_id,
                product_id=product_id,
                actor=request.user,
                contract_version=self.contract_version,
                authorize_write=self.authorize_write,
                **serializer.validated_data,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminFarmStockBatchListView(AdminFarmCommerceView):
    def get(self, request, farm_id, product_id):
        for _ in range(2):
            relation = get_object_or_404(
                FarmProduct.objects.select_related("farm", "product"),
                farm_id=farm_id,
                product_id=product_id,
            )
            require_weight_contract(relation.product.sale_mode, self.contract_version)
            serializer = StockBatchQuerySerializer(data=request.query_params.dict())
            serializer.is_valid(raise_exception=True)
            page = self._read_batch_page(relation, serializer.validated_data)
            # Re-run the compatibility check and pagination if the source changed mid-read.
            # Receiving, editing and deleting a batch raise the source version.
            if FarmProduct.objects.filter(
                pk=relation.pk, version=relation.version, product__version=relation.product.version
            ).exists():
                return no_store(Response(page))
        raise CommerceReadConflict()

    def _read_batch_page(self, relation, filters):
        today = timezone.localdate()
        rows = (
            stock_batch_queryset()
            .select_related(None)
            .filter(farm_product=relation, supply_generation__lte=relation.supply_generation)
        )
        scope = filters["scope"]
        if scope == "current":
            rows = (
                rows.none()
                if relation.removed_at
                else rows.filter(supply_generation=relation.supply_generation)
            )
        elif scope == "history" and relation.removed_at is None:
            rows = rows.exclude(supply_generation=relation.supply_generation)
        if "start" in filters:
            rows = rows.filter(start_date__lte=filters["end"], end_date__gte=filters["start"])
        require_batch_contract(rows, relation.product, self.contract_version)
        page = filters["page"]
        page_size = 20
        total = rows.count()
        rows = rows.order_by("-start_date", "-created_at", "id")[
            (page - 1) * page_size : page * page_size
        ]
        rows = list(rows)
        for row in rows:
            row.farm_product = relation
        holding = stock_batches_holding_reservations(rows)
        data = [
            stock_batch_payload(
                row, today=today, contract_version=self.contract_version, holding=holding
            )
            for row in rows
        ]
        return {
            "data": data,
            "meta": {"page": page, "page_size": page_size, "total": total},
        }

    @transaction.atomic
    def post(self, request, farm_id, product_id):
        get_object_or_404(FarmProduct.objects.only("pk"), farm_id=farm_id, product_id=product_id)
        serializer = VersionedStockBatchWriteSerializer(
            data=request.data, context={"contract_version": self.contract_version}
        )
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        expected_link_id = values.pop("expected_link_id")
        expected_version = values.pop("expected_version")
        try:
            batch = create_stock_batch(
                farm_id=farm_id,
                product_id=product_id,
                expected_link_id=expected_link_id,
                expected_version=expected_version,
                actor=request.user,
                data=values,
                contract_version=self.contract_version,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        batch = stock_batch_queryset().get(pk=batch.pk)
        return no_store(
            Response(
                {"data": stock_batch_payload(batch, contract_version=self.contract_version)},
                status=status.HTTP_201_CREATED,
            )
        )


class AdminFarmStockBatchDetailView(AdminFarmCommerceView):
    def get(self, request, farm_id, product_id, batch_id):
        """One batch by id, wherever it falls in the list: a 404 means it is gone.

        The CMS settles an unconfirmed delete or reloads a batch after a conflict with it.
        """
        # The Farm is read now: a later lazy read would fail if it were deleted meanwhile.
        relation = get_object_or_404(
            FarmProduct.objects.select_related("farm", "product"),
            farm_id=farm_id,
            product_id=product_id,
        )
        batch = get_object_or_404(
            stock_batch_queryset()
            .select_related(None)
            .filter(farm_product=relation, supply_generation__lte=relation.supply_generation),
            pk=batch_id,
        )
        require_weight_contract(relation.product.sale_mode, self.contract_version)
        require_batch_contract(
            FarmProductStockBatch.objects.filter(pk=batch.pk),
            relation.product,
            self.contract_version,
        )
        batch.farm_product = relation
        holding = stock_batches_holding_reservations([batch])
        payload = stock_batch_payload(
            batch, contract_version=self.contract_version, holding=holding
        )
        return no_store(Response({"data": payload}))

    @transaction.atomic
    def patch(self, request, farm_id, product_id, batch_id):
        get_object_or_404(
            FarmProductStockBatch,
            pk=batch_id,
            farm_product__farm_id=farm_id,
            farm_product__product_id=product_id,
        )
        serializer = StockBatchUpdateSerializer(
            data=request.data, context={"contract_version": self.contract_version}
        )
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        version = data.pop("version")
        try:
            batch = update_stock_batch(
                farm_id=farm_id,
                product_id=product_id,
                batch_id=batch_id,
                actor=request.user,
                expected_version=version,
                data=data,
                contract_version=self.contract_version,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        batch = stock_batch_queryset().get(pk=batch.pk)
        return no_store(
            Response({"data": stock_batch_payload(batch, contract_version=self.contract_version)})
        )

    @transaction.atomic
    def delete(self, request, farm_id, product_id, batch_id):
        get_object_or_404(
            FarmProductStockBatch,
            pk=batch_id,
            farm_product__farm_id=farm_id,
            farm_product__product_id=product_id,
        )
        serializer = StockBatchCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            delete_stock_batch(
                farm_id=farm_id,
                product_id=product_id,
                batch_id=batch_id,
                actor=request.user,
                expected_version=serializer.validated_data["version"],
                contract_version=self.contract_version,
                authorize_write=self.authorize_write,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminFarmStockBatchCancelView(AdminFarmCommerceView):
    @transaction.atomic
    def post(self, request, farm_id, product_id, batch_id):
        get_object_or_404(
            FarmProductStockBatch,
            pk=batch_id,
            farm_product__farm_id=farm_id,
            farm_product__product_id=product_id,
        )
        serializer = StockBatchCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            batch = cancel_stock_batch(
                farm_id=farm_id,
                product_id=product_id,
                batch_id=batch_id,
                actor=request.user,
                expected_version=serializer.validated_data["version"],
                contract_version=self.contract_version,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        batch = stock_batch_queryset().get(pk=batch.pk)
        return no_store(
            Response({"data": stock_batch_payload(batch, contract_version=self.contract_version)})
        )


class AdminFarmStockWriteOffView(AdminFarmCommerceView):
    @transaction.atomic
    def post(self, request, farm_id, product_id, batch_id):
        get_object_or_404(
            FarmProductStockBatch,
            pk=batch_id,
            farm_product__farm_id=farm_id,
            farm_product__product_id=product_id,
        )
        serializer = StockWriteOffSerializer(
            data=request.data, context={"contract_version": self.contract_version}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            write_off = create_stock_write_off(
                farm_id=farm_id,
                product_id=product_id,
                batch_id=batch_id,
                actor=request.user,
                expected_version=data["version"],
                kind=data["kind"],
                quantity=data["quantity"],
                reason=data["reason"],
                idempotency_key=data["idempotency_key"],
                sale_mode=data.get("sale_mode"),
                contract_version=self.contract_version,
                authorize_write=self.authorize_write,
            )
        except FarmConflict as error:
            return conflict(error.code, error.context)
        batch = stock_batch_queryset().get(pk=batch_id)
        return no_store(
            Response(
                {
                    "data": {
                        "write_off": stock_write_off_payload(write_off),
                        "batch": stock_batch_payload(batch, contract_version=self.contract_version),
                    }
                },
                status=status.HTTP_201_CREATED,
            )
        )


class AdminFarmGrowthTrackerView(APIView):
    permission_classes = [IsWebsiteAdmin]

    def get(self, request, farm_id):
        profile = get_object_or_404(tracker_farm_queryset(), farm_id=farm_id)
        return no_store(Response({"data": admin_tracker_farm_payload(profile, request)}))

    def post(self, request, farm_id):
        get_object_or_404(Farm, pk=farm_id)
        serializer = GrowthTrackerWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            profile = create_growth_tracker_profile(
                farm_id=farm_id, actor=request.user, data=serializer.validated_data
            )
        except FarmConflict as error:
            return conflict(error.code)
        except Farm.DoesNotExist as error:
            raise Http404 from error
        return no_store(
            Response(
                {"data": admin_tracker_write_payload(profile, request)},
                status=status.HTTP_201_CREATED,
            )
        )

    def patch(self, request, farm_id):
        get_object_or_404(TrackerFarm, farm_id=farm_id)
        serializer = GrowthTrackerUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        version = data.pop("version")
        try:
            profile = update_growth_tracker_profile(
                farm_id=farm_id, actor=request.user, expected_version=version, data=data
            )
        except FarmConflict as error:
            return conflict(error.code)
        except Farm.DoesNotExist as error:
            raise Http404 from error
        return no_store(Response({"data": admin_tracker_write_payload(profile, request)}))

    def delete(self, request, farm_id):
        get_object_or_404(TrackerFarm, farm_id=farm_id)
        serializer = TrackerFarmDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            delete_growth_tracker_profile(
                farm_id=farm_id,
                actor=request.user,
                expected_version=serializer.validated_data["version"],
            )
        except FarmConflict as error:
            return conflict(error.code)
        except Farm.DoesNotExist as error:
            raise Http404 from error
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminFarmMediaUploadView(AdminMediaUploadView):
    storage_prefix = "farms"
    audit_action = "farm.media.upload"

    def post(self, request):
        return no_store(super().post(request))


class AdminFarmMediaDetailView(APIView):
    permission_classes = [IsWebsiteAdmin]

    def delete(self, request, media_id):
        get_object_or_404(MediaAsset, pk=media_id)
        if not delete_orphan_media_asset(asset_id=media_id, storage_prefix="farms"):
            return conflict("media_in_use_or_invalid")
        return no_store(Response(status=status.HTTP_204_NO_CONTENT))


class AdminFarmBulkCreationView(AdminFarmCommerceView):
    def get(self, request, farm_id):
        receipt = farm_creation_receipt(request, self.action)
        if receipt is None or receipt.resource_id != farm_id:
            return farm_creation_receipt_not_found()
        require_farm_receipt_contract(receipt, self.contract_version)
        return self.receipt_response(receipt, created=False)

    def post(self, request, farm_id):
        serializer = self.serializer_class(
            data=request.data, context={"contract_version": self.contract_version}
        )
        serializer.is_valid(raise_exception=True)
        try:
            receipt, created = self.write(
                farm_id=farm_id,
                actor=request.user,
                contract_version=self.contract_version,
                **serializer.validated_data,
            )
        except CreationIdempotencyConflict:
            return conflict("idempotency_conflict")
        except FarmConflict as error:
            if error.code == "not_found":
                return no_store(
                    Response({"errors": [conflict_detail(error.code, error.context)]}, status=404)
                )
            return conflict(error.code, error.context)
        except Farm.DoesNotExist as error:
            raise Http404 from error
        require_farm_receipt_contract(receipt, self.contract_version)
        return self.receipt_response(receipt, created=created)

    def receipt_response(self, receipt, *, created):
        return no_store(
            Response(
                {
                    "data": {
                        "farm_id": str(receipt.resource_id),
                        "created_count": receipt.created_count,
                    },
                    "meta": creation_receipt_meta(receipt, replayed=not created),
                },
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )
        )


class AdminFarmBulkStockBatchView(AdminFarmBulkCreationView):
    action = AdminCreationReceipt.Action.FARM_STOCK_BATCHES
    serializer_class = BulkStockBatchWriteSerializer
    write = staticmethod(create_stock_batches_bulk)


class AdminFarmBulkProductLinkView(AdminFarmBulkCreationView):
    action = AdminCreationReceipt.Action.FARM_PRODUCT_LINKS
    serializer_class = FarmProductLinkSerializer

    def write(self, **command):
        return link_farm_products(authorize_write=self.authorize_write, **command)


class AdminFarmBulkProductRemoveView(AdminFarmBulkCreationView):
    action = AdminCreationReceipt.Action.REMOVE_FARM_PRODUCTS
    serializer_class = FarmProductBulkRemoveSerializer

    def write(self, **command):
        return remove_farm_products_bulk(authorize_write=self.authorize_write, **command)

    def receipt_response(self, receipt, *, created):
        return Response(
            {
                "data": {
                    "farm_id": str(receipt.resource_id),
                    "removed_count": receipt.created_count,
                },
                "meta": creation_receipt_meta(receipt, replayed=not created),
            },
            status=status.HTTP_200_OK,
        )
