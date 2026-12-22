from rest_framework import serializers

from commerce.models import ProductStatus
from commerce.sale_quantity import MAX_BASE_QUANTITY, SaleMode
from commerce.serializers import StrictSerializer
from commerce.stock_status import StockStatus
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone
from config.sorting import sort_choices
from content.models import TRACKER_FARM_MAX_PHOTOS, TRACKER_SIGNUP_COUNT_MAX
from farms.ledger import (
    DEFAULT_LEDGER_SORT,
    HISTORY_TYPES,
    LEDGER_SORT_DEFAULTS,
    LEGACY_WASTE_SORTS,
)
from farms.models import MANUAL_WRITE_OFF_KINDS
from farms.stock import STOCK_DATE_MAX, STOCK_DATE_MIN


class JSONUUIDField(serializers.UUIDField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid", value=data)
        return super().to_internal_value(data)


class JSONIntegerField(serializers.IntegerField):
    def to_internal_value(self, data):
        # DRF also accepts strings and integral decimals such as 1.0.
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class StockQuantityField(serializers.IntegerField):
    def to_internal_value(self, data):
        if self.context.get("contract_version", 1) == 2 and type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class FarmWriteSerializer(StrictSerializer):
    contact_phone = serializers.CharField(
        max_length=13, required=False, allow_blank=True, default=""
    )

    def validate_contact_phone(self, value):
        if not value:
            return ""
        try:
            return normalize_vietnam_phone(value)
        except InvalidPhoneNumber as error:
            raise serializers.ValidationError(str(error)) from error

    name_en = serializers.CharField(max_length=240)
    name_vi = serializers.CharField(max_length=240)
    location_en = serializers.CharField(max_length=240)
    location_vi = serializers.CharField(max_length=240)
    description_en = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )
    description_vi = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )
    photo_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=TRACKER_FARM_MAX_PHOTOS
    )
    is_active = serializers.BooleanField(required=False, default=True)

    def validate_photo_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Photo IDs must be unique.")
        return value

    def validate_description_en(self, value):
        return value or ""

    def validate_description_vi(self, value):
        return value or ""


class FarmUpdateSerializer(FarmWriteSerializer):
    version = serializers.IntegerField(min_value=1)

    def validate(self, data):
        data = super().validate(data)
        if "version" not in data:
            raise serializers.ValidationError({"version": "This field is required."})
        return data


class FarmQuerySerializer(StrictSerializer):
    search = serializers.CharField(max_length=200, allow_blank=True, required=False, default="")
    is_active = serializers.BooleanField(required=False)
    page = serializers.IntegerField(min_value=1, max_value=10000, required=False, default=1)


class StockSaleModeSerializer(StrictSerializer):
    def get_fields(self):
        fields = super().get_fields()
        if self.context.get("contract_version", 1) == 2:
            fields["sale_mode"] = serializers.ChoiceField(choices=SaleMode.choices, required=False)
        return fields


class StockBatchWriteSerializer(StockSaleModeSerializer):
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    quantity_units = StockQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)


# Match the existing Store multi-line write bound; reject, never split a transaction.
FARM_BULK_MAX_ITEMS = 50


class FarmRemovedSourceRevisionSerializer(StrictSerializer):
    id = JSONUUIDField()
    version = JSONIntegerField(min_value=1)


class FarmProductLinkItemSerializer(StrictSerializer):
    product_id = JSONUUIDField()
    expected_source = FarmRemovedSourceRevisionSerializer(allow_null=True)


class FarmProductLinkSerializer(StrictSerializer):
    idempotency_key = JSONUUIDField()
    product_ids = serializers.ListField(
        child=JSONUUIDField(), required=False, allow_empty=False, max_length=FARM_BULK_MAX_ITEMS
    )
    items = FarmProductLinkItemSerializer(
        many=True, required=False, allow_empty=False, max_length=FARM_BULK_MAX_ITEMS
    )

    def validate_product_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Product IDs must be unique.")
        return value

    def validate_items(self, value):
        self.validate_product_ids([item["product_id"] for item in value])
        return value

    def validate(self, data):
        if ("items" in data) == ("product_ids" in data):
            raise serializers.ValidationError("Submit exactly one of items or product_ids.")
        return data


class FarmProductQuerySerializer(StrictSerializer):
    search = serializers.CharField(max_length=200, allow_blank=True, required=False, default="")
    page = serializers.IntegerField(min_value=1, max_value=10000, required=False, default=1)


class FarmCatalogQuerySerializer(FarmProductQuerySerializer):
    category_id = serializers.UUIDField(required=False)


class FarmSupplyListQuerySerializer(FarmCatalogQuerySerializer):
    product_status = serializers.ChoiceField(choices=ProductStatus.choices, required=False)
    supply_status = serializers.ChoiceField(choices=("supplying", "removed", "all"), default="all")


class FarmDeleteSerializer(StrictSerializer):
    # ``capabilities.delete.revision`` from the Farm detail the confirmation showed.
    expected_revision = serializers.CharField(min_length=64, max_length=64)


class FarmProductRevisionSerializer(StrictSerializer):
    expected_link_id = serializers.UUIDField()
    expected_version = serializers.IntegerField(min_value=1)


class FarmProductBulkRemoveItemSerializer(FarmProductRevisionSerializer):
    product_id = JSONUUIDField()
    expected_link_id = JSONUUIDField()
    expected_version = JSONIntegerField(min_value=1)


class FarmProductBulkRemoveSerializer(StrictSerializer):
    idempotency_key = JSONUUIDField()
    items = FarmProductBulkRemoveItemSerializer(
        many=True, allow_empty=False, max_length=FARM_BULK_MAX_ITEMS
    )

    def validate_items(self, value):
        if len({item["product_id"] for item in value}) != len(value):
            raise serializers.ValidationError("Product IDs must be unique.")
        if len({item["expected_link_id"] for item in value}) != len(value):
            raise serializers.ValidationError("Source IDs must be unique.")
        return value


class VersionedStockBatchWriteSerializer(StockBatchWriteSerializer, FarmProductRevisionSerializer):
    pass


class FarmProductHistoryQuerySerializer(StrictSerializer):
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)


class StockBatchUpdateSerializer(StockSaleModeSerializer):
    version = serializers.IntegerField(min_value=1)
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    quantity_units = StockQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY, required=False)

    def validate(self, data):
        data = super().validate(data)
        if not any(field in data for field in ("start_date", "end_date", "quantity_units")):
            raise serializers.ValidationError("Submit at least one stock batch field.")
        return data


class StockBatchCancelSerializer(StrictSerializer):
    version = serializers.IntegerField(min_value=1)


class StockWriteOffSerializer(StockSaleModeSerializer):
    version = serializers.IntegerField(min_value=1)
    kind = serializers.ChoiceField(choices=[kind.value for kind in MANUAL_WRITE_OFF_KINDS])
    quantity = StockQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)
    reason = serializers.CharField(max_length=500, trim_whitespace=True)
    idempotency_key = serializers.UUIDField()


class StockBatchQuerySerializer(StrictSerializer):
    scope = serializers.ChoiceField(choices=("current", "history", "all"), default="all")
    page = serializers.IntegerField(min_value=1, max_value=10000, required=False, default=1)
    # Together they keep batches whose selling days overlap the period.
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)

    def validate(self, data):
        if ("start" in data) != ("end" in data):
            raise serializers.ValidationError("Send both start and end, or neither.")
        if "start" in data and data["end"] < data["start"]:
            raise serializers.ValidationError({"end": "End date must not precede start date."})
        return data


class GrowthTrackerWriteSerializer(StrictSerializer):
    signup_count = serializers.IntegerField(
        min_value=0, max_value=TRACKER_SIGNUP_COUNT_MAX, required=False, default=0
    )
    one_month_signup_count = serializers.IntegerField(
        min_value=0, max_value=TRACKER_SIGNUP_COUNT_MAX, required=False, default=0
    )
    is_visible = serializers.BooleanField(required=False, default=True)
    sort_order = serializers.IntegerField(min_value=0, required=False)


class GrowthTrackerUpdateSerializer(GrowthTrackerWriteSerializer):
    version = serializers.IntegerField(min_value=1)

    def validate(self, data):
        data = super().validate(data)
        if "version" not in data:
            raise serializers.ValidationError({"version": "This field is required."})
        return data


class BulkStockBatchItemSerializer(StockSaleModeSerializer, FarmProductRevisionSerializer):
    product_id = serializers.UUIDField()
    quantity_units = JSONIntegerField(min_value=1, max_value=MAX_BASE_QUANTITY)


class BulkStockBatchWriteSerializer(StrictSerializer):
    idempotency_key = serializers.UUIDField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    items = BulkStockBatchItemSerializer(
        many=True, allow_empty=False, max_length=FARM_BULK_MAX_ITEMS
    )

    def validate_items(self, value):
        ids = [item["product_id"] for item in value]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("Product IDs must be unique.")
        return value


class FarmCreationRecoverySerializer(StrictSerializer):
    creation_key = serializers.UUIDField()


STOCK_LEDGER_MAX_DAYS = 366


def _require_stock_days(data):
    """Report periods stay within the days a batch can have (see ``STOCK_DATE_MIN``)."""
    for field in ("start", "end"):
        if field in data and not STOCK_DATE_MIN <= data[field] <= STOCK_DATE_MAX:
            raise serializers.ValidationError(
                {field: f"Choose a date from {STOCK_DATE_MIN} to {STOCK_DATE_MAX}."}
            )


class StockHistoryQuerySerializer(StrictSerializer):
    farm_id = serializers.UUIDField(required=False)
    product_id = serializers.UUIDField(required=False)
    category_id = serializers.UUIDField(required=False)
    # One type or a comma-separated list, e.g. ``damaged,lost``.
    type = serializers.CharField(max_length=100, required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)

    def validate_type(self, value):
        types = [part for part in value.split(",") if part]
        if not types or any(part not in HISTORY_TYPES for part in types):
            raise serializers.ValidationError("Unknown stock history type.")
        return list(dict.fromkeys(types))

    def validate(self, data):
        # Without Farm, product or category filters it lists every Farm and product (``/stock``).
        _require_stock_days(data)
        if "start" in data and "end" in data and data["end"] < data["start"]:
            raise serializers.ValidationError({"end": "End date must not precede start date."})
        return data


class StockLedgerQuerySerializer(StrictSerializer):
    start = serializers.DateField()
    end = serializers.DateField()
    group = serializers.ChoiceField(choices=("product", "farm"), default="product")
    farm_id = serializers.UUIDField(required=False)
    product_id = serializers.UUIDField(required=False)
    category_id = serializers.UUIDField(required=False)
    search = serializers.CharField(max_length=200, allow_blank=True, required=False, default="")
    sort = serializers.ChoiceField(
        choices=[*sort_choices(LEDGER_SORT_DEFAULTS), *LEDGER_SORT_DEFAULTS, *LEGACY_WASTE_SORTS],
        default=DEFAULT_LEDGER_SORT,
    )
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)
    stock_status = serializers.ChoiceField(choices=StockStatus.choices, default=StockStatus.ALL)

    def validate_sort(self, value):
        return DEFAULT_LEDGER_SORT if value in LEGACY_WASTE_SORTS else value

    def validate(self, data):
        _require_stock_days(data)
        if data["end"] < data["start"]:
            raise serializers.ValidationError({"end": "End date must not precede start date."})
        if (data["end"] - data["start"]).days >= STOCK_LEDGER_MAX_DAYS:
            raise serializers.ValidationError(
                {"end": f"A period covers at most {STOCK_LEDGER_MAX_DAYS} days."}
            )
        if data["group"] == "farm" and "product_id" not in data:
            # ``farm_id`` then narrows the product's ledger to one Farm.
            raise serializers.ValidationError({"product_id": "Grouping by Farm needs one product."})
        if data["group"] == "farm" and "stock_status" in self.initial_data:
            # The product's totals cover every row, so its rows are not filtered.
            raise serializers.ValidationError(
                {"stock_status": "Not available when grouping by Farm."}
            )
        return data
