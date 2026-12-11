from rest_framework import serializers

from config.sorting import sort_choices
from content.models import MediaAsset
from identity.models import AccountStatus
from memberships.models import MembershipStatus
from referrals.models import PointDirection, RedemptionStatus, Referral


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            unknown = sorted(set(data.keys()) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {field: "This field is not allowed." for field in unknown}
                )
        return super().to_internal_value(data)


class PageQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, default=1)


class AdminPageQuerySerializer(StrictSerializer):
    page = serializers.IntegerField(min_value=1, max_value=10_000, default=1)

    def to_internal_value(self, data):
        if hasattr(data, "getlist"):
            repeated = {
                key: "Provide this parameter once." for key in data if len(data.getlist(key)) > 1
            }
            if repeated:
                raise serializers.ValidationError(repeated)
            # Query values are API scalars, not HTML form fields. Keep explicit
            # blanks for normal DRF validation instead of treating them as absent.
            data = data.dict()
        return super().to_internal_value(data)


# Public column name -> field.
ADMIN_USER_SORT_COLUMNS = {"name": "name", "created": "date_joined"}


class AdminUserQuerySerializer(AdminPageQuerySerializer):
    sort = serializers.ChoiceField(
        choices=sort_choices(ADMIN_USER_SORT_COLUMNS), default="created_desc"
    )
    search = serializers.CharField(max_length=254, allow_blank=True, default="")
    status = serializers.ChoiceField(choices=AccountStatus.choices, allow_blank=True, default="")
    has_csa_membership = serializers.ChoiceField(choices=("true", "false"), required=False)
    include_csa = serializers.ChoiceField(choices=("true", "false"), default="false")
    csa_status = serializers.ChoiceField(choices=MembershipStatus.choices, required=False)
    locale = serializers.ChoiceField(choices=("vi", "en"), required=False)

    def validate(self, attrs):
        if attrs["include_csa"] != "true":
            errors = {
                key: "Requires include_csa=true."
                for key in ("csa_status", "locale")
                if key in attrs
            }
            if errors:
                raise serializers.ValidationError(errors)
        if "csa_status" in attrs and attrs.get("has_csa_membership") == "false":
            raise serializers.ValidationError(
                {"csa_status": "Contradicts has_csa_membership=false."}
            )
        return attrs


class AdminUserDetailQuerySerializer(AdminPageQuerySerializer):
    # Detail has no pagination; old invited_page is intentionally rejected.
    page = None
    locale = serializers.ChoiceField(choices=("vi", "en"), default="vi")


class LocalePageQuerySerializer(PageQuerySerializer):
    locale = serializers.ChoiceField(choices=["vi", "en"], default="vi")


class AdminRedemptionQuerySerializer(PageQuerySerializer):
    search = serializers.CharField(max_length=254, allow_blank=True, default="")
    status = serializers.ChoiceField(
        choices=RedemptionStatus.choices,
        allow_blank=True,
        default="",
    )


class ReferralCodeSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=12, trim_whitespace=True)


class PointTransactionWriteSerializer(serializers.Serializer):
    idempotency_key = serializers.UUIDField(required=False)
    direction = serializers.ChoiceField(choices=PointDirection.choices)
    amount = serializers.IntegerField(min_value=1)
    message = serializers.CharField(max_length=240, trim_whitespace=True)
    related_referral_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_related_referral_id(self, value):
        if value is None:
            return None
        try:
            return Referral.objects.select_related("referrer", "referee").get(pk=value)
        except Referral.DoesNotExist as error:
            raise serializers.ValidationError("Referral does not exist.") from error

    def validate_message(self, value):
        if not value:
            raise serializers.ValidationError("Message is required.")
        return value


class RewardTranslationWriteSerializer(StrictSerializer):
    locale = serializers.ChoiceField(choices=["vi", "en"])
    name = serializers.CharField(max_length=240, trim_whitespace=True)
    short_description = serializers.CharField(
        max_length=800,
        allow_blank=True,
        required=False,
        default="",
        trim_whitespace=True,
    )


class RewardWriteSerializer(StrictSerializer):
    point_cost = serializers.IntegerField(min_value=1)
    image_id = serializers.UUIDField()
    is_active = serializers.BooleanField(required=False, default=True)
    translations = RewardTranslationWriteSerializer(many=True)

    def validate_image_id(self, value):
        try:
            return MediaAsset.objects.get(pk=value)
        except MediaAsset.DoesNotExist as error:
            raise serializers.ValidationError("Media asset does not exist.") from error

    def validate_translations(self, value):
        locales = [item["locale"] for item in value]
        if len(locales) != len(set(locales)):
            raise serializers.ValidationError("Locale must be unique.")
        if set(locales) != {"vi", "en"}:
            raise serializers.ValidationError("Vietnamese and English translations are required.")
        return value


class RewardReorderSerializer(StrictSerializer):
    page = serializers.IntegerField(min_value=1)
    reward_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=30,
    )

    def validate_reward_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Reward IDs must be unique.")
        return value


class RedemptionCreateSerializer(StrictSerializer):
    reward_id = serializers.UUIDField()
    idempotency_key = serializers.UUIDField()


class RedemptionActionSerializer(StrictSerializer):
    internal_note = serializers.CharField(
        allow_blank=True,
        required=False,
        trim_whitespace=True,
    )


class RedemptionRejectSerializer(RedemptionActionSerializer):
    rejection_message = serializers.CharField(
        max_length=800,
        trim_whitespace=True,
    )
