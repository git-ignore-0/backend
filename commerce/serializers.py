from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils.text import slugify
from rest_framework import serializers

from commerce.inventory import MAX_INVENTORY_WIRE_QUANTITY
from commerce.models import (
    MAX_STORE_ORDER_AMOUNT_VND,
    PUBLIC_STORE_MAX_PRICE_VND,
    STORE_ADMIN_NOTE_MAX_LENGTH,
    STORE_CHECKOUT_MAX_LINES,
    STORE_CHECKOUT_MAX_QUANTITY,
    STORE_CUSTOMER_NOTE_MAX_LENGTH,
    ProductStatus,
    StoreOrderInitialStatus,
    StoreOrderSource,
    StoreOrderStatus,
    StorePaymentMethod,
    StorePaymentStatus,
    StoreReturnDisposition,
)
from commerce.sale_quantity import MAX_BASE_QUANTITY, SaleMode
from commerce.stock_status import StockStatus
from config.phones import InvalidPhoneNumber, normalize_vietnam_phone
from config.sorting import sort_choices
from identity.models import User
from members.administrative_units import province_exists, ward_choices
from memberships.quota_points import POINT_INPUT_ERROR, is_allowed_point_input

VIETNAM = ZoneInfo("Asia/Ho_Chi_Minh")
MAX_POSITIVE_INTEGER = 2_147_483_647
MAX_POSITIVE_BIG_INTEGER = 9_223_372_036_854_775_807
# Product list filters for the Admin order form: sellable now, or also discontinued.
ADMIN_ORDER_KINDS = ("new", "historical")
# Public column name -> field. "created" is when the order was placed, which Admins may backdate.
ADMIN_STORE_ORDER_SORT_COLUMNS = {
    "created": "placed_at",
    "recipient": "recipient_name_snapshot",
    "delivery_date": "delivery_date",
    "total": "total_vnd",
}
# "name" is an annotation the product list adds in the requested language.
ADMIN_PRODUCT_SORT_COLUMNS = {
    "name": "localized_name",
    "price": "retail_price_vnd",
    "updated": "updated_at",
}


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


class LineFeedCharField(serializers.CharField):
    """Plain text stored with LF line breaks: multipart forms send CRLF."""

    def to_internal_value(self, data):
        if type(data) is not str:
            self.fail("invalid")
        return super().to_internal_value(data.replace("\r\n", "\n").replace("\r", "\n"))


class StoreCustomerNoteField(LineFeedCharField):
    """Plain text with LF line breaks and no surrounding space; limits count code points."""

    def __init__(self, **kwargs):
        super().__init__(
            allow_blank=True, max_length=STORE_CUSTOMER_NOTE_MAX_LENGTH, required=False, **kwargs
        )


class CustomerNoteSerializer(StrictSerializer):
    """An empty note is no note, so it is dropped before it can reach a fingerprint or signature."""

    customer_note = StoreCustomerNoteField()

    def to_internal_value(self, data):
        attrs = super().to_internal_value(data)
        if not attrs.get("customer_note"):
            attrs.pop("customer_note", None)
        return attrs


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
    subtitle = serializers.CharField(max_length=150, allow_blank=True, required=False)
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
    sort = serializers.ChoiceField(choices=sort_choices(ADMIN_PRODUCT_SORT_COLUMNS), required=False)
    # Only decides which translation a sort by name reads.
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    order_kind = serializers.ChoiceField(choices=ADMIN_ORDER_KINDS, required=False)
    product_ids = serializers.CharField(
        max_length=37 * STORE_CHECKOUT_MAX_LINES - 1, required=False
    )
    stock_status = serializers.ChoiceField(choices=StockStatus.choices, default=StockStatus.ALL)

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
        if "product_ids" in attrs and "order_kind" not in attrs:
            raise serializers.ValidationError({"product_ids": "Requires an order kind."})
        if "product_ids" in attrs and attrs["stock_status"] != StockStatus.ALL:
            # A check of chosen products must report them whatever their stock.
            raise serializers.ValidationError({"stock_status": "Not available with product_ids."})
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
        choices=["name", "price_asc", "price_desc", "default"],
        required=False,
        default="name",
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


class GuestAccountSerializer(StoreGuestAddressSerializer):
    # An account name is shorter than a guest's.
    recipient_name = serializers.CharField(
        max_length=User._meta.get_field("name").max_length, trim_whitespace=True
    )
    idempotency_key = serializers.UUIDField()
    password1 = serializers.CharField(write_only=True, trim_whitespace=False)


class GuestContactQuerySerializer(StrictSerializer):
    search = serializers.CharField(max_length=100, allow_blank=True, default="")
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=50, default=20)


class StoreQuoteLineSerializer(StoreSaleLineSerializer):
    use_quota = serializers.BooleanField()


class StoreCouponCodeField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class StoreQuoteSerializer(StrictSerializer):
    delivery_date = serializers.DateField()
    coupon_code = StoreCouponCodeField(required=False, max_length=64)
    guest = StoreGuestAddressSerializer(required=False)
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    lines = StoreQuoteLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )


class StoreCheckoutSerializer(CustomerNoteSerializer):
    delivery_date = serializers.DateField()
    coupon_code = StoreCouponCodeField(required=False, max_length=64)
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
    # The coins the buyer agreed to spend; left out when they spend none.
    expected_coins_used = serializers.IntegerField(
        min_value=1, max_value=MAX_POSITIVE_BIG_INTEGER, required=False
    )
    shipping_address_updated_at = serializers.DateTimeField(required=False)
    shipping_address_version = serializers.RegexField(
        r"\A[a-f0-9]{64}\Z", max_length=64, required=False, trim_whitespace=False
    )

    def validate(self, attrs):
        if "guest" in attrs and "expected_coins_used" in attrs:
            raise serializers.ValidationError(
                {"expected_coins_used": "Only allowed for orders of an account."}
            )
        return super().validate(attrs)


class StoreOrderMoneyField(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int and not (
            isinstance(data, str) and data.isascii() and data.isdecimal()
        ):
            self.fail("invalid")
        return super().to_internal_value(data)


class AdminStoreOrderFarmLineSerializer(StoreSaleLineSerializer):
    quantity = StoreOrderQuantityField(min_value=1, max_value=STORE_CHECKOUT_MAX_QUANTITY)
    # Sent only by clients that show CSA points; the response then reports them for the line.
    use_quota = serializers.BooleanField(required=False)


class AdminStoreOrderLineSerializer(AdminStoreOrderFarmLineSerializer):
    unit_price_vnd = StoreOrderMoneyField(
        min_value=0, max_value=MAX_STORE_ORDER_AMOUNT_VND, required=False
    )
    farm_id = serializers.UUIDField(required=False)


class AdminStoreOrderFarmOptionsSerializer(StrictSerializer):
    """The Products and quantities of an order still being drafted, and whose points it may use."""

    buyer_user_id = serializers.UUIDField(required=False)
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    lines = AdminStoreOrderFarmLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )


class AdminStoreOrderQuoteSerializer(CustomerNoteSerializer):
    kind = serializers.ChoiceField(choices=["recorded"])
    buyer_user_id = serializers.UUIDField(required=False)
    guest = StoreGuestAddressSerializer(required=False)
    delivery_date = serializers.DateField(required=False)
    initial_status = serializers.ChoiceField(choices=StoreOrderInitialStatus.choices)
    placed_at = serializers.DateTimeField(default_timezone=VIETNAM)
    delivered_at = serializers.DateTimeField(required=False, default_timezone=VIETNAM)
    admin_note = serializers.CharField(
        max_length=STORE_ADMIN_NOTE_MAX_LENGTH,
        allow_blank=True,
        required=False,
        trim_whitespace=True,
    )
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")
    include_line_snapshot = serializers.BooleanField(required=False)
    lines = AdminStoreOrderLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )
    shipping_fee_vnd = StoreOrderMoneyField(
        min_value=0, max_value=MAX_STORE_ORDER_AMOUNT_VND, required=False
    )
    coupon_code = StoreCouponCodeField(required=False, max_length=64)
    # Sent only by clients that show coins; the quote then reports how many it would spend.
    use_coins = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if ("buyer_user_id" in attrs) == ("guest" in attrs):
            raise serializers.ValidationError("Provide exactly one of buyer_user_id or guest.")
        delivered = attrs["initial_status"] == StoreOrderInitialStatus.DELIVERED
        # Codes follow the website: members only, and on goods still to be prepared.
        if "coupon_code" in attrs and (delivered or "guest" in attrs):
            raise serializers.ValidationError(
                {"coupon_code": "Only allowed for preparing orders of an account."}
            )
        if "use_coins" in attrs and "guest" in attrs:
            raise serializers.ValidationError(
                {"use_coins": "Only allowed for orders of an account."}
            )
        if delivered:
            if "delivered_at" not in attrs:
                raise serializers.ValidationError({"delivered_at": "This field is required."})
            for field in ("farm_id", "use_quota"):
                if any(field in line for line in attrs["lines"]):
                    raise serializers.ValidationError(
                        {"lines": f"{field} is not allowed for delivered orders."}
                    )
            # The delivery date is the day of delivery, so it cannot disagree with it.
            delivered_day = attrs["delivered_at"].astimezone(VIETNAM).date()
            if attrs.setdefault("delivery_date", delivered_day) != delivered_day:
                raise serializers.ValidationError(
                    {"delivery_date": "Must be the day of delivered_at."}
                )
        else:
            missing = {
                field: "This field is required."
                for field in ("delivery_date",)
                if field not in attrs
            }
            if missing:
                raise serializers.ValidationError(missing)
            extra = {
                field: "Allowed for delivered orders only."
                for field in ("delivered_at",)
                if field in attrs
            }
            if extra:
                raise serializers.ValidationError(extra)
        attrs.setdefault("admin_note", "")
        return attrs


class AdminStoreOrderCreateSerializer(AdminStoreOrderQuoteSerializer):
    idempotency_key = serializers.UUIDField()
    confirmation = serializers.RegexField(r"\A[a-f0-9]{64}\Z", max_length=64, trim_whitespace=False)
    # Keep this guest in the saved list. Not part of the quote, so not of its confirmation.
    save_guest_contact = serializers.BooleanField(required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("save_guest_contact") and "guest" not in attrs:
            raise serializers.ValidationError(
                {"save_guest_contact": "Only allowed for guest orders."}
            )
        # A quote may ask the Backend to suggest prices and Farms; creation may not.
        required = {}
        if "shipping_fee_vnd" not in attrs:
            required["shipping_fee_vnd"] = "This field is required."
        if any("unit_price_vnd" not in line for line in attrs["lines"]):
            required["lines"] = "Every line must include unit_price_vnd."
        elif attrs["initial_status"] != StoreOrderInitialStatus.DELIVERED and any(
            "farm_id" not in line for line in attrs["lines"]
        ):
            required["lines"] = "Every line must include farm_id."
        if required:
            raise serializers.ValidationError(required)
        return attrs


class StoreOrderAccessSerializer(StrictSerializer):
    access_token = serializers.CharField(max_length=128, required=False, allow_blank=True)


class StoreLookupCancelSerializer(StrictSerializer):
    idempotency_key = serializers.UUIDField()


class StoreOrderShareSerializer(StrictSerializer):
    share_token = serializers.RegexField(r"\A[a-f0-9]{64}\Z", max_length=64, trim_whitespace=False)

    def validate_share_token(self, value):
        if not isinstance(self.initial_data["share_token"], str):
            raise serializers.ValidationError("Must be a string.")
        return value


class StoreOrderCancelAccessSerializer(StoreOrderAccessSerializer):
    idempotency_key = serializers.UUIDField()


class StorePrepareLineSerializer(StrictSerializer):
    line_id = serializers.UUIDField()
    quantity = StoreOrderQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)
    farm_id = serializers.UUIDField()


class StorePrepareSerializer(StrictSerializer):
    idempotency_key = serializers.UUIDField()
    lines = StorePrepareLineSerializer(
        many=True, allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )

    def validate_lines(self, value):
        if len(value) != len({item["line_id"] for item in value}):
            raise serializers.ValidationError("Each line may appear only once.")
        return value


class StoreEditKeptLineSerializer(StrictSerializer):
    line_id = serializers.UUIDField()
    quantity = StoreOrderQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)


class StoreEditAddedLineSerializer(StoreSaleLineSerializer):
    use_quota = serializers.BooleanField()
    expected_unit_price_vnd = serializers.IntegerField(
        min_value=1, max_value=MAX_POSITIVE_BIG_INTEGER
    )
    # The Farm the Admin chose, as when recording an order; else the Backend picks one.
    farm_id = serializers.UUIDField(required=False)


class StoreEditLineField(serializers.Field):
    """A kept line (``line_id``) or a Product added while preparing (``product_id``)."""

    def to_internal_value(self, data):
        if not isinstance(data, dict) or ("line_id" in data) == ("product_id" in data):
            raise serializers.ValidationError("Send either line_id or product_id.")
        serializer = (
            StoreEditKeptLineSerializer if "line_id" in data else StoreEditAddedLineSerializer
        )(data=data, context=self.context)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def to_representation(self, value):
        return value


class StoreEditLinesBodySerializer(StrictSerializer):
    expected_updated_at = serializers.DateTimeField()
    lines = serializers.ListField(
        child=StoreEditLineField(), allow_empty=False, max_length=STORE_CHECKOUT_MAX_LINES
    )

    def validate_lines(self, value):
        line_ids = [item["line_id"] for item in value if "line_id" in item]
        product_ids = [item["product_id"] for item in value if "product_id" in item]
        if len(line_ids) != len(set(line_ids)) or len(product_ids) != len(set(product_ids)):
            raise serializers.ValidationError("Each line and Product may appear only once.")
        return value


class StoreEditLinesSerializer(StoreEditLinesBodySerializer):
    idempotency_key = serializers.UUIDField()


class StoreOrderQuerySerializer(StrictSerializer):
    page = serializers.IntegerField(min_value=1, max_value=10000, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=50, default=20)
    status = serializers.ChoiceField(
        choices=StoreOrderStatus.values,
        required=False,
    )
    payment_status = serializers.ChoiceField(
        choices=StorePaymentStatus.values,
        required=False,
    )
    search = serializers.CharField(max_length=200, allow_blank=True, default="")
    sort = serializers.ChoiceField(
        choices=["created_desc", "created_asc", "delivery_date_asc", "total_desc"],
        default="created_desc",
    )


class AdminStoreOrderQuerySerializer(StoreOrderQuerySerializer):
    user_id = serializers.UUIDField(required=False)
    source = serializers.ChoiceField(choices=StoreOrderSource.values, required=False)
    sort = serializers.ChoiceField(
        choices=sort_choices(ADMIN_STORE_ORDER_SORT_COLUMNS), default="created_desc"
    )
    # Not delivered yet although the delivery date has passed.
    overdue = serializers.BooleanField(default=False)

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


class StoreReturnLineSerializer(StrictSerializer):
    line_id = serializers.UUIDField()
    quantity = StoreOrderQuantityField(min_value=1, max_value=MAX_BASE_QUANTITY)


class StoreReturnLinesField(serializers.JSONField):
    """The returned products as JSON text, since the pictures make the request multipart."""

    def to_internal_value(self, data):
        rows = StoreReturnLineSerializer(
            data=super().to_internal_value(data), many=True, allow_empty=False, max_length=500
        )
        rows.is_valid(raise_exception=True)
        return rows.validated_data


class StoreReturnRequestSerializer(StoreActionSerializer):
    reason = LineFeedCharField(max_length=1000, trim_whitespace=True)
    # Without them the whole order is meant, as websites sent before products could be chosen.
    lines = StoreReturnLinesField(required=False)
    images = serializers.ListField(
        child=serializers.FileField(), min_length=1, max_length=3, allow_empty=False
    )


class StoreReturnPreviewSerializer(StrictSerializer):
    lines = StoreReturnLineSerializer(many=True, max_length=500)


class StoreReturnApprovedLineSerializer(StoreReturnLineSerializer):
    # Left out for orders that never took Farm stock.
    disposition = serializers.ChoiceField(choices=StoreReturnDisposition.choices, required=False)


class StoreReturnApproveSerializer(StoreActionSerializer):
    lines = StoreReturnApprovedLineSerializer(many=True, max_length=500)
    # The total the Admin saw in the preview.
    expected_refund_vnd = serializers.IntegerField(min_value=0, max_value=MAX_POSITIVE_BIG_INTEGER)
    # Only when the buyer sent no request: why the Admin records the return.
    reason = serializers.CharField(
        max_length=1000, allow_blank=True, default="", trim_whitespace=True
    )
    # Required when a buyer without an account gets money: the Admin has paid it back.
    refund_confirmed = serializers.BooleanField(default=False)


class StoreReturnRejectSerializer(StoreActionSerializer):
    reason = serializers.CharField(max_length=1000, trim_whitespace=True)


class StoreCancelSerializer(StoreActionSerializer):
    reason = serializers.CharField(max_length=1000, trim_whitespace=True)
    # Required when the payment was already received: the Admin has paid it back.
    refund_confirmed = serializers.BooleanField(default=False)


class StoreRecordPaymentSerializer(StoreActionSerializer):
    # Money only: the system records coins itself.
    payment_method = serializers.ChoiceField(
        choices=[StorePaymentMethod.BANK_TRANSFER, StorePaymentMethod.CASH]
    )
    note = serializers.CharField(
        max_length=2000, allow_blank=True, default="", trim_whitespace=True
    )


class StoreEditNoteSerializer(StoreActionSerializer):
    admin_note = serializers.CharField(max_length=STORE_ADMIN_NOTE_MAX_LENGTH, allow_blank=True)
    expected_updated_at = serializers.DateTimeField()


class StoreDeliveryDateSerializer(StoreActionSerializer):
    delivery_date = serializers.DateField()
