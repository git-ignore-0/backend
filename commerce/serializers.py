import re
from datetime import UTC
from decimal import Decimal

from django.utils.dateparse import parse_datetime
from django.utils.text import slugify
from rest_framework import serializers

from commerce.inventory import MAX_INVENTORY_WIRE_QUANTITY
from commerce.models import (
    MAX_STORE_ORDER_AMOUNT_VND,
    PUBLIC_STORE_MAX_PRICE_VND,
    STORE_CHECKOUT_MAX_LINES,
    STORE_CHECKOUT_MAX_QUANTITY,
    STORE_LEGACY_ALLOCATION_MAX_QUANTITY,
    ProductStatus,
    StoreOrderStatus,
)
from commerce.sale_quantity import MAX_BASE_QUANTITY, SaleMode
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone
from members.administrative_units import province_exists, ward_choices
from memberships.quota_points import POINT_INPUT_ERROR, is_allowed_point_input

MAX_POSITIVE_INTEGER = 2_147_483_647
MAX_POSITIVE_BIG_INTEGER = 9_223_372_036_854_775_807
ADMIN_ORDER_KINDS = ("new", "historical")
# MySQL DATE and DATETIME require year 1000 or later in the supported range.
MIN_STORE_DATE_YEAR = 1000


class StrictBooleanField(serializers.BooleanField):
    def to_internal_value(self, data):
        if data not in {"true", "false"}:
            raise serializers.ValidationError("Must be exactly true or false.")
        return data == "true"


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            unknown = sorted(set(data.keys()) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {field: "This field is not allowed." for field in unknown}
                )
        return super().to_internal_value(data)


class StoreOrderQuantityField(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


def validate_administrative_codes(*, province_code, ward_code):
    if not province_exists(province_code):
        raise serializers.ValidationError({"province_code": "Province code is invalid."})
    valid_wards = {code for code, _name in ward_choices(province_code, "vi")}
    if ward_code not in valid_wards:
        raise serializers.ValidationError({"ward_code": "Ward code does not belong to province."})


class ShippingAreaOverrideSerializer(StrictSerializer):
    ward_code = serializers.CharField(max_length=5, trim_whitespace=True)
    shipping_fee_vnd = serializers.IntegerField(
        min_value=0, max_value=MAX_POSITIVE_BIG_INTEGER, allow_null=True
    )
    is_active = serializers.BooleanField()


class ShippingSettingsSerializer(StrictSerializer):
    default_shipping_fee_vnd = serializers.IntegerField(
        min_value=0, max_value=MAX_POSITIVE_BIG_INTEGER
    )
    is_active = serializers.BooleanField()
    overrides = ShippingAreaOverrideSerializer(many=True)

    def validate_overrides(self, value):
        ward_codes = [item["ward_code"] for item in value]
        if len(ward_codes) != len(set(ward_codes)):
            raise serializers.ValidationError("Ward codes must be unique.")
        valid_wards = {code for code, _name in ward_choices(self.context["province_code"], "vi")}
        if any(code not in valid_wards for code in ward_codes):
            raise serializers.ValidationError(
                "Every ward code must belong to the selected province."
            )
        return value


class ShippingLocaleSerializer(StrictSerializer):
    locale = serializers.ChoiceField(choices=["vi", "en"], required=False, default="vi")


class ShippingQuoteSerializer(StrictSerializer):
    province_code = serializers.CharField(max_length=2, trim_whitespace=True)
    ward_code = serializers.CharField(max_length=5, trim_whitespace=True)

    def validate(self, attrs):
        validate_administrative_codes(**attrs)
        return attrs


class ShippingLocationSerializer(StrictSerializer):
    province_code = serializers.CharField(max_length=2, trim_whitespace=True)
    ward_code = serializers.CharField(max_length=5, trim_whitespace=True)
    address = serializers.CharField(max_length=500, trim_whitespace=True)

    def validate(self, attrs):
        validate_administrative_codes(
            province_code=attrs["province_code"], ward_code=attrs["ward_code"]
        )
        return attrs


class ShippingAddressSerializer(ShippingLocationSerializer):
    recipient_name = serializers.CharField(max_length=200, trim_whitespace=True)
    phone_number = serializers.CharField(max_length=32, trim_whitespace=True)

    def validate_phone_number(self, value):
        try:
            return normalize_vietnam_phone(value)
        except InvalidPhoneNumber as error:
            raise serializers.ValidationError("Phone number is invalid.") from error


class AccountShippingAddressSerializer(ShippingLocationSerializer):
    # Older storefront and CMS clients still send contact fields with the address.
    recipient_name = serializers.CharField(max_length=200, required=False, allow_blank=True)
    phone_number = serializers.CharField(max_length=32, required=False, allow_blank=True)

    def validate(self, attrs):
        attrs.pop("recipient_name", None)
        attrs.pop("phone_number", None)
        return super().validate(attrs)


class AdminShippingAddressSerializer(AccountShippingAddressSerializer):
    expected_updated_at = serializers.DateTimeField(allow_null=True)


class TranslationSerializer(StrictSerializer):
    locale = serializers.ChoiceField(choices=["vi", "en"])
    name = serializers.CharField(max_length=200, trim_whitespace=True)
    description = serializers.CharField(allow_blank=True, required=False, default="")


def validate_unique_locales(translations):
    locales = [item["locale"] for item in translations]
    if len(locales) != len(set(locales)):
        raise serializers.ValidationError("Locale must be unique.")
    return translations


class CategoryWriteSerializer(StrictSerializer):
    slug = serializers.SlugField(max_length=180, required=False)
    parent_id = serializers.UUIDField(allow_null=True, required=False)
    sort_order = serializers.IntegerField(
        min_value=0, max_value=MAX_POSITIVE_INTEGER, required=False
    )
    is_active = serializers.BooleanField(required=False)
    translations = TranslationSerializer(many=True, required=False)

    def validate_translations(self, value):
        return validate_unique_locales(value)


class CategoryQuerySerializer(StrictSerializer):
    search = serializers.CharField(max_length=200, allow_blank=True, required=False, default="")
    is_active = serializers.BooleanField(required=False)


class ProductTranslationSerializer(TranslationSerializer):
    description = serializers.CharField(allow_blank=True, required=False, trim_whitespace=False)
    description_document = serializers.JSONField(allow_null=True, required=False)
    short_description = serializers.CharField(
        max_length=800, allow_blank=True, required=False, default=""
    )

    def validate(self, attrs):
        # A partial product update still needs a locale for every submitted translation.
        if "locale" not in attrs:
            raise serializers.ValidationError({"locale": "This field is required."})
        return attrs


class ProductWriteSerializer(StrictSerializer):
    sku = serializers.CharField(max_length=80, required=False, trim_whitespace=True)
    slug = serializers.SlugField(max_length=180, required=False)
    category_id = serializers.UUIDField(required=False)
    unit_size = serializers.DecimalField(
        max_digits=10, decimal_places=3, min_value=Decimal("0.001"), required=False
    )
    unit_label_vi = serializers.CharField(max_length=40, required=False, trim_whitespace=True)
    unit_label_en = serializers.CharField(max_length=40, required=False, trim_whitespace=True)
    retail_price_vnd = serializers.IntegerField(
        min_value=1, max_value=MAX_POSITIVE_BIG_INTEGER, required=False
    )
    csa_quota_group_id = serializers.UUIDField(allow_null=True, required=False)
    csa_quota_cost = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0"),
        max_value=Decimal(MAX_POSITIVE_INTEGER),
        required=False,
    )
    primary_image_id = serializers.UUIDField(allow_null=True, required=False)
    is_active = serializers.BooleanField(required=False)
    is_published = serializers.BooleanField(required=False)
    translations = ProductTranslationSerializer(many=True, required=False)

    def get_fields(self):
        fields = super().get_fields()
        if self.context.get("commerce_contract") == 2:
            fields["sale_mode"] = serializers.ChoiceField(choices=SaleMode.values, required=False)
            fields["min_order_quantity"] = StoreOrderQuantityField(
                min_value=1, max_value=MAX_BASE_QUANTITY, required=False
            )
        return fields

    def validate_sku(self, value):
        if not slugify(value.replace("đ", "d").replace("Đ", "D")):
            raise serializers.ValidationError("SKU must contain letters or numbers.")
        return value

    def validate_csa_quota_cost(self, value):
        if value != 0 and not is_allowed_point_input(value):
            raise serializers.ValidationError(POINT_INPUT_ERROR)
        return value

    def validate_translations(self, value):
        return validate_unique_locales(value)


class ProductCreateSerializer(ProductWriteSerializer):
    idempotency_key = serializers.UUIDField(required=False)


class ProductUpdateSerializer(ProductWriteSerializer):
    version = serializers.IntegerField(min_value=1, required=False)


class ProductVersionSerializer(StrictSerializer):
    version = serializers.IntegerField(min_value=1, required=False)


class ProductTransitionSerializer(ProductVersionSerializer):
    target_status = serializers.ChoiceField(choices=ProductStatus.choices)
    expected_status = serializers.ChoiceField(choices=ProductStatus.choices)


class AdminCreationQuerySerializer(StrictSerializer):
    creation_key = serializers.UUIDField()


class ProductQuerySerializer(StrictSerializer):
    search = serializers.CharField(max_length=200, allow_blank=True, required=False, default="")
    category_id = serializers.UUIDField(required=False)
    is_active = serializers.BooleanField(required=False)
    is_published = serializers.BooleanField(required=False)
    status = serializers.ChoiceField(choices=ProductStatus.choices, required=False)
    csa_eligible = serializers.BooleanField(required=False)
    page = serializers.IntegerField(min_value=1, max_value=10000, required=False, default=1)
    order_kind = serializers.ChoiceField(choices=ADMIN_ORDER_KINDS, required=False)
    inventory_managed = StrictBooleanField(required=False)
    product_ids = serializers.CharField(
        max_length=37 * STORE_CHECKOUT_MAX_LINES - 1, required=False
    )

    def validate_product_ids(self, value):
        ids = serializers.ListField(
            child=serializers.UUIDField(),
            max_length=STORE_CHECKOUT_MAX_LINES,
        ).run_validation(value.split(","))
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("Product IDs must be unique.")
        return ids

    def validate(self, attrs):
        if "status" in attrs and {"is_active", "is_published"} & attrs.keys():
            raise serializers.ValidationError({"status": "Use one status filter format."})
        order_filters = {"order_kind", "inventory_managed"} & attrs.keys()
        if len(order_filters) > 1:
            raise serializers.ValidationError({"inventory_managed": "Use one order filter."})
        if "product_ids" in attrs and not order_filters:
            raise serializers.ValidationError({"product_ids": "Requires an order filter."})
        return attrs


class PublicStoreLocaleSerializer(StrictSerializer):
    locale = serializers.ChoiceField(choices=["vi", "en"])


class PublicStoreProductQuerySerializer(PublicStoreLocaleSerializer):
    search = serializers.CharField(
        max_length=100, allow_blank=True, trim_whitespace=True, required=False, default=""
    )
    category_id = serializers.UUIDField(required=False)
    csa_eligible = StrictBooleanField(required=False)
    sort = serializers.ChoiceField(
        choices=["default", "price_asc", "price_desc", "name"],
        required=False,
        default="default",
    )
    page = serializers.IntegerField(min_value=1, max_value=10_000, required=False, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=48, required=False, default=12)

    def get_fields(self):
        fields = super().get_fields()
        upper_bound = (
            MAX_STORE_ORDER_AMOUNT_VND
            if self.context.get("commerce_contract") == 2
            else PUBLIC_STORE_MAX_PRICE_VND
        )
        for name in ("price_min", "price_max"):
            fields[name] = serializers.IntegerField(
                min_value=0, max_value=upper_bound, required=False
            )
        return fields

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "price_max" in attrs and attrs.get("price_min", 0) > attrs["price_max"]:
            raise serializers.ValidationError(
                {"price_max": "Must be greater than or equal to price_min."}
            )
        return attrs


class StoreExpectedAvailabilityField(serializers.IntegerField):
    def to_internal_value(self, data):
        quantity = super().to_internal_value(data)
        # Keep historical coercions for old requests. Expanded availability must be a JSON
        # integer, so a float rounded by the JSON decoder cannot match the current stock.
        if quantity > MAX_POSITIVE_INTEGER and type(data) is not int:
            self.fail("invalid")
        return quantity


class StoreSaleLineSerializer(StrictSerializer):
    product_id = serializers.UUIDField()
    quantity = serializers.IntegerField(min_value=1, max_value=STORE_CHECKOUT_MAX_QUANTITY)

    def get_fields(self):
        fields = super().get_fields()
        if self.context.get("commerce_contract") == 2:
            fields["sale_mode"] = serializers.ChoiceField(choices=SaleMode.choices)
            fields["quantity"] = StoreOrderQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)
            if self.context.get("guard_sale_configuration"):
                fields["expected_sale_configuration_fingerprint"] = serializers.RegexField(
                    r"\A[0-9a-f]{64}\Z", min_length=64, max_length=64, trim_whitespace=False
                )
        return fields


class StoreCheckoutLineSerializer(StoreSaleLineSerializer):
    use_quota = serializers.BooleanField()
    expected_unit_price_vnd = serializers.IntegerField(
        min_value=1, max_value=MAX_POSITIVE_BIG_INTEGER
    )
    expected_available_quantity = StoreExpectedAvailabilityField(
        min_value=0, max_value=MAX_INVENTORY_WIRE_QUANTITY
    )
    expected_quota_quantity = serializers.IntegerField(min_value=0, max_value=999)


class StoreGuestAddressSerializer(ShippingAddressSerializer):
    pass


class StoreVoucherLineSerializer(StoreSaleLineSerializer):
    use_quota = serializers.BooleanField()


class StoreQuoteSerializer(StrictSerializer):
    delivery_date = serializers.DateField()
    guest = StoreGuestAddressSerializer(required=False)
    coupon_code = serializers.CharField(max_length=64, trim_whitespace=True, required=False)
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    lines = StoreVoucherLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )


class StoreVoucherPreviewSerializer(StoreQuoteSerializer):
    coupon_code = serializers.CharField(max_length=64, trim_whitespace=True)


class StoreCheckoutSerializer(StrictSerializer):
    delivery_date = serializers.DateField()
    coupon_code = serializers.CharField(max_length=64, trim_whitespace=True, required=False)
    expected_voucher_quote = serializers.CharField(max_length=64, required=False)
    idempotency_key = serializers.UUIDField()
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    lines = StoreCheckoutLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )
    guest = StoreGuestAddressSerializer(required=False)
    expected_shipping_fee_vnd = serializers.IntegerField(
        min_value=0, max_value=MAX_POSITIVE_BIG_INTEGER
    )
    expected_total_vnd = serializers.IntegerField(min_value=0, max_value=MAX_POSITIVE_BIG_INTEGER)
    shipping_address_updated_at = serializers.DateTimeField(required=False)
    shipping_address_version = serializers.RegexField(
        r"\A[a-f0-9]{64}\Z", max_length=64, required=False, trim_whitespace=False
    )


class StoreOrderMoneyField(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int and not (
            isinstance(data, str) and data.isascii() and data.isdecimal()
        ):
            self.fail("invalid")
        return super().to_internal_value(data)


class StoreOrderedAtField(serializers.DateTimeField):
    iso_with_offset = re.compile(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])"
    )

    def to_internal_value(self, data):
        try:
            parsed = (
                parse_datetime(data)
                if isinstance(data, str) and self.iso_with_offset.fullmatch(data)
                else None
            )
            if parsed is not None and parsed.utcoffset() is not None:
                normalized = parsed.astimezone(UTC)
                if normalized.year < MIN_STORE_DATE_YEAR:
                    raise serializers.ValidationError("The UTC year must be at least 1000.")
                return normalized
        except (ValueError, OverflowError):
            pass
        raise serializers.ValidationError("Provide an ISO 8601 date and time with a UTC offset.")


class InventoryManagedField(serializers.BooleanField):
    default_empty_html = serializers.empty

    def to_internal_value(self, data):
        if type(data) is not bool:
            raise serializers.ValidationError("Provide a JSON boolean.")
        return data


class AdminStoreOrderLineSerializer(StoreSaleLineSerializer):
    farm_id = serializers.UUIDField(required=False)
    quantity = StoreOrderQuantityField(min_value=1, max_value=STORE_CHECKOUT_MAX_QUANTITY)
    unit_price_vnd = StoreOrderMoneyField(
        min_value=0, max_value=MAX_STORE_ORDER_AMOUNT_VND, required=False
    )


class AdminStoreOrderQuoteSerializer(StrictSerializer):
    kind = serializers.ChoiceField(choices=ADMIN_ORDER_KINDS, required=False)
    ordered_at = StoreOrderedAtField(required=False)
    initial_status = serializers.ChoiceField(
        choices=[
            StoreOrderStatus.PAYMENT_PENDING,
            StoreOrderStatus.PENDING_DELIVERY,
            StoreOrderStatus.DELIVERED,
        ],
        required=False,
    )
    inventory_managed = InventoryManagedField(required=False)
    buyer_user_id = serializers.UUIDField(required=False)
    guest = StoreGuestAddressSerializer(required=False)
    delivery_date = serializers.DateField()
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    include_line_snapshot = serializers.BooleanField(required=False)
    lines = AdminStoreOrderLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )
    shipping_fee_vnd = StoreOrderMoneyField(
        min_value=0, max_value=MAX_STORE_ORDER_AMOUNT_VND, required=False
    )

    def validate_delivery_date(self, value):
        if value.year < MIN_STORE_DATE_YEAR:
            raise serializers.ValidationError("The year must be at least 1000.")
        return value

    def validate(self, attrs):
        if ("buyer_user_id" in attrs) == ("guest" in attrs):
            raise serializers.ValidationError("Provide exactly one of buyer_user_id or guest.")
        policy_fields = {"ordered_at", "initial_status", "inventory_managed"}
        has_farms = any("farm_id" in line for line in attrs["lines"])
        if "kind" not in attrs:
            if missing := policy_fields - attrs.keys():
                raise serializers.ValidationError(
                    {field: "This field is required." for field in sorted(missing)}
                )
            if has_farms and not attrs["inventory_managed"]:
                raise serializers.ValidationError(
                    {"lines": "Farm selection requires inventory management."}
                )
            return attrs
        if policy_fields.intersection(attrs):
            raise serializers.ValidationError(
                {"kind": "Legacy kind cannot be combined with creation policies."}
            )
        if has_farms:
            raise serializers.ValidationError(
                {"lines": "Farm selection requires the unified contract."}
            )
        historical = attrs["kind"] == "historical"
        if ("shipping_fee_vnd" in attrs) != historical:
            raise serializers.ValidationError(
                {"shipping_fee_vnd": "Required for historical orders only."}
            )
        if any(("unit_price_vnd" in line) != historical for line in attrs["lines"]):
            raise serializers.ValidationError(
                {"lines": "Every line must include unit_price_vnd for historical orders only."}
            )
        return attrs


class AdminStoreOrderCreateSerializer(AdminStoreOrderQuoteSerializer):
    idempotency_key = serializers.UUIDField()
    confirmation = serializers.RegexField(r"\A[a-f0-9]{64}\Z", max_length=64, trim_whitespace=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("inventory_managed") and any("farm_id" not in line for line in attrs["lines"]):
            raise serializers.ValidationError(
                {"lines": "Select a Farm for every managed line and confirm the updated quote."}
            )
        return attrs


class StoreOrderAccessSerializer(StrictSerializer):
    access_token = serializers.CharField(max_length=128, required=False, allow_blank=True)


class StoreOrderShareSerializer(StrictSerializer):
    share_token = serializers.RegexField(r"\A[a-f0-9]{64}\Z", max_length=64, trim_whitespace=False)

    def validate_share_token(self, value):
        if not isinstance(self.initial_data["share_token"], str):
            raise serializers.ValidationError("Must be a string.")
        return value


class StoreOrderCancelAccessSerializer(StoreOrderAccessSerializer):
    idempotency_key = serializers.UUIDField()
    request_refund = serializers.BooleanField(default=False)

    def validate(self, attrs):
        if (
            "request_refund" in self.initial_data
            and type(self.initial_data["request_refund"]) is not bool
        ):
            raise serializers.ValidationError({"request_refund": "Must be a JSON boolean."})
        return attrs


class StoreRefundRequestAccessSerializer(StoreOrderAccessSerializer):
    idempotency_key = serializers.UUIDField()


class StoreAllocationSerializer(StrictSerializer):
    line_id = serializers.UUIDField()
    batch_id = serializers.UUIDField()
    quantity = serializers.IntegerField(min_value=1, max_value=STORE_LEGACY_ALLOCATION_MAX_QUANTITY)


class StoreApprovalSourceSerializer(StrictSerializer):
    line_id = serializers.UUIDField()
    farm_id = serializers.UUIDField()


class StoreApproveSerializer(StrictSerializer):
    idempotency_key = serializers.UUIDField()
    allocations = StoreAllocationSerializer(many=True, allow_empty=False, required=False)
    sources = StoreApprovalSourceSerializer(
        many=True, allow_empty=False, max_length=100, required=False
    )

    def validate_allocations(self, value):
        pairs = [(item["line_id"], item["batch_id"]) for item in value]
        if len(pairs) != len(set(pairs)):
            raise serializers.ValidationError("Each line and batch pair may appear only once.")
        return value

    def validate_sources(self, value):
        if len(value) != len({item["line_id"] for item in value}):
            raise serializers.ValidationError("Each line may appear only once.")
        return value

    def validate(self, attrs):
        if ("sources" in attrs) == ("allocations" in attrs):
            raise serializers.ValidationError("Provide exactly one of sources or allocations.")
        return attrs


class StoreOrderQuerySerializer(StrictSerializer):
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=50, default=20)
    status = serializers.ChoiceField(
        choices=[
            "payment_pending",
            "pending_review",
            "payment_review",
            "pending_delivery",
            "delivered",
            "cancelled",
        ],
        required=False,
    )
    payment_status = serializers.ChoiceField(
        choices=["not_required", "unconfirmed", "received", "refund_required", "refunded"],
        required=False,
    )
    search = serializers.CharField(max_length=200, allow_blank=True, default="")
    sort = serializers.ChoiceField(
        choices=["created_desc", "created_asc", "deadline_asc", "total_desc"],
        default="created_desc",
    )


class AdminStoreOrderQuerySerializer(StoreOrderQuerySerializer):
    source = serializers.ChoiceField(choices=["admin", "non_admin"], required=False)
    sort = serializers.ChoiceField(
        choices=[
            "created_desc",
            "created_asc",
            "deadline_asc",
            "total_desc",
            "ordered_asc",
            "ordered_desc",
        ],
        default="created_desc",
    )
    user_id = serializers.UUIDField(required=False)

    def to_internal_value(self, data):
        if hasattr(data, "getlist"):
            repeated = {
                key: "Provide this parameter once." for key in data if len(data.getlist(key)) > 1
            }
            if repeated:
                raise serializers.ValidationError(repeated)
            # A present-but-blank owner must fail UUID validation, never widen scope.
            data = data.dict()
        return super().to_internal_value(data)


class StoreGuestLookupSerializer(StrictSerializer):
    reference_code = serializers.CharField(max_length=24, trim_whitespace=True)
    phone_number = serializers.CharField(max_length=32, trim_whitespace=True)


class StoreActionSerializer(StrictSerializer):
    idempotency_key = serializers.UUIDField()


class StoreCancelSerializer(StoreActionSerializer):
    reason = serializers.CharField(max_length=1000, trim_whitespace=True)
    reconciliation_note = serializers.CharField(
        max_length=2000, allow_blank=True, required=False, trim_whitespace=True
    )


class StoreRefundRequestCloseSerializer(StoreActionSerializer):
    reason = serializers.CharField(max_length=1000, trim_whitespace=True)


class StoreRecordPaymentSerializer(StoreActionSerializer):
    note = serializers.CharField(
        max_length=2000, allow_blank=True, default="", trim_whitespace=True
    )


class StoreRefundSerializer(StoreActionSerializer):
    amount_vnd = serializers.IntegerField(min_value=1, max_value=MAX_POSITIVE_BIG_INTEGER)
    note = serializers.CharField(max_length=2000, trim_whitespace=True)


class StoreRestockAllocationSerializer(StrictSerializer):
    allocation_id = serializers.UUIDField()
    quantity = serializers.IntegerField(min_value=1, max_value=STORE_LEGACY_ALLOCATION_MAX_QUANTITY)

    def get_fields(self):
        fields = super().get_fields()
        if self.context.get("commerce_contract") == 2:
            fields["quantity"] = StoreOrderQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)
        return fields


class StoreRestockSerializer(StoreActionSerializer):
    allocations = StoreRestockAllocationSerializer(many=True, allow_empty=False)

    def validate_allocations(self, value):
        allocation_ids = [item["allocation_id"] for item in value]
        if len(allocation_ids) != len(set(allocation_ids)):
            raise serializers.ValidationError("Each allocation may appear only once.")
        return value
