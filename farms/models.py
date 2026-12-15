import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from commerce.sale_quantity import SaleMode


class Farm(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name_en = models.CharField(max_length=240)
    name_vi = models.CharField(max_length=240)
    contact_phone = models.CharField(max_length=13, blank=True, default="")
    location_en = models.CharField(max_length=240)
    location_vi = models.CharField(max_length=240)
    description_en = models.TextField(blank=True, default="")
    description_vi = models.TextField(blank=True, default="")
    image = models.ForeignKey(
        "content.MediaAsset",
        related_name="farms",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    is_active = models.BooleanField(default=True)
    legacy_tracker_owned = models.BooleanField(default=False)
    tracker_profile_revision = models.PositiveIntegerField(default=0)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name_en", "id"]

    def __str__(self):
        return self.name_en


class FarmPhoto(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    farm = models.ForeignKey(Farm, related_name="photos", on_delete=models.CASCADE)
    image = models.ForeignKey(
        "content.MediaAsset", related_name="farm_photos", on_delete=models.PROTECT
    )
    sort_order = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["farm", "sort_order"], name="farms_photo_order_unique"),
            models.UniqueConstraint(fields=["farm", "image"], name="farms_photo_image_unique"),
        ]

    def __str__(self):
        return f"{self.farm_id}:{self.sort_order}"


class FarmProduct(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    farm = models.ForeignKey(Farm, related_name="products", on_delete=models.PROTECT)
    product = models.ForeignKey(
        "commerce.Product", related_name="farm_offers", on_delete=models.PROTECT
    )
    is_active = models.BooleanField(default=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="removed_farm_products",
    )
    version = models.PositiveIntegerField(default=1)
    supply_generation = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["product__sku", "id"]
        constraints = [
            models.UniqueConstraint(fields=["farm", "product"], name="farms_product_unique"),
            models.CheckConstraint(
                condition=(
                    Q(is_active=True, removed_at__isnull=True, removed_by__isnull=True)
                    | Q(is_active=False, removed_at__isnull=False)
                ),
                name="farms_product_lifecycle_state",
            ),
            models.CheckConstraint(
                condition=Q(version__gt=0), name="farms_product_version_positive"
            ),
            models.CheckConstraint(
                condition=Q(supply_generation__gt=0), name="farms_product_generation_positive"
            ),
        ]

    def __str__(self):
        return f"{self.farm_id}:{self.product_id}"


class LegacyFarmWeeklySupply(models.Model):
    """Read-only archive retained until legacy weekly history is explicitly retired."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    farm_product = models.ForeignKey(
        FarmProduct, related_name="weekly_supplies", on_delete=models.PROTECT
    )
    week_start = models.DateField()
    quantity_units = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-week_start", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["farm_product", "week_start"], name="farms_weekly_supply_unique"
            ),
            models.CheckConstraint(
                condition=Q(quantity_units__gte=0), name="farms_weekly_supply_nonnegative"
            ),
        ]

    def __str__(self):
        return f"{self.farm_product_id}:{self.week_start}"


class FarmProductStockBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    farm_product = models.ForeignKey(
        FarmProduct, related_name="stock_batches", on_delete=models.PROTECT
    )
    supply_generation = models.PositiveIntegerField(default=1, editable=False)
    start_date = models.DateField()
    end_date = models.DateField()
    quantity_units = models.PositiveIntegerField()
    sale_mode_snapshot = models.CharField(max_length=6, choices=SaleMode.choices, editable=False)
    unit_size_snapshot = models.DecimalField(max_digits=10, decimal_places=3, editable=False)
    unit_label_vi_snapshot = models.CharField(max_length=40, editable=False)
    unit_label_en_snapshot = models.CharField(max_length=40, editable=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        "identity.User",
        related_name="cancelled_farm_product_stock_batches",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    # When the supply this batch belongs to was removed. Set as the product is re-added,
    # since re-adding clears the source's ``removed_at``.
    retired_at = models.DateTimeField(null=True, blank=True, editable=False)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-start_date", "-created_at", "id"]
        indexes = [
            models.Index(
                fields=["farm_product", "cancelled_at", "start_date", "end_date"],
                name="farms_batch_availability_idx",
            )
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=models.F("start_date")),
                name="farms_batch_dates_ordered",
            ),
            models.CheckConstraint(
                condition=Q(quantity_units__gt=0), name="farms_batch_quantity_positive"
            ),
            models.CheckConstraint(
                condition=Q(supply_generation__gt=0), name="farms_batch_generation_positive"
            ),
        ]

    def __str__(self):
        return f"{self.farm_product_id}:{self.start_date}:{self.end_date}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            product = self.farm_product.product
            self.sale_mode_snapshot = product.sale_mode
            self.unit_size_snapshot = product.unit_size
            self.unit_label_vi_snapshot = product.unit_label_vi
            self.unit_label_en_snapshot = product.unit_label_en
        return super().save(*args, **kwargs)


class FarmStockWriteOffKind(models.TextChoices):
    EXPIRED = "expired", "Expired"
    CANCELLED = "cancelled", "Cancelled"
    DAMAGED = "damaged", "Damaged"
    LOST = "lost", "Lost"


AUTOMATIC_WRITE_OFF_KINDS = (FarmStockWriteOffKind.EXPIRED, FarmStockWriteOffKind.CANCELLED)
MANUAL_WRITE_OFF_KINDS = (FarmStockWriteOffKind.DAMAGED, FarmStockWriteOffKind.LOST)


class FarmStockWriteOff(models.Model):
    """Append-only stock that left a batch without a sale."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(
        FarmProductStockBatch, related_name="write_offs", on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=10, choices=FarmStockWriteOffKind.choices)
    quantity = models.PositiveIntegerField()
    effective_date = models.DateField()
    reason = models.CharField(max_length=500, blank=True, default="")
    idempotency_key = models.UUIDField()
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        related_name="farm_stock_write_offs",
        on_delete=models.SET_NULL,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["batch", "kind"], name="farms_writeoff_batch_kind_idx"),
            models.Index(fields=["effective_date"], name="farms_writeoff_date_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["batch", "idempotency_key"], name="farms_writeoff_idempotent"
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0), name="farms_writeoff_quantity_positive"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[kind.value for kind in AUTOMATIC_WRITE_OFF_KINDS])
                | (Q(kind__in=[kind.value for kind in MANUAL_WRITE_OFF_KINDS]) & ~Q(reason="")),
                name="farms_writeoff_kind_reason",
            ),
        ]

    def __str__(self):
        return f"{self.kind}:{self.batch_id}:{self.quantity}"


class FarmFarmerLink(models.Model):
    farm = models.OneToOneField(Farm, on_delete=models.CASCADE, primary_key=True)
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    encrypted_token = models.BinaryField(editable=False)

    def __str__(self):
        return str(self.farm_id)


class FarmSupplyRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    farm = models.ForeignKey(Farm, on_delete=models.PROTECT)
    code = models.CharField(max_length=36, unique=True, editable=False)
    start_date = models.DateField()
    end_date = models.DateField()
    submitted_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    submission_key = models.UUIDField(editable=False)
    submission_fingerprint = models.CharField(max_length=64, editable=False)
    processed_at = models.DateTimeField(null=True)
    processed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    decision_key = models.UUIDField(null=True, editable=False)
    rejection_reason = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["-submitted_at", "-id"]
        indexes = [
            models.Index(
                fields=["farm", "-submitted_at", "-id"], name="farms_request_farm_new_idx"
            ),
            models.Index(
                fields=["status", "-submitted_at", "-id"], name="farms_request_state_new_idx"
            ),
            models.Index(fields=["-submitted_at", "-id"], name="farms_request_new_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["farm", "submission_key"], name="farms_request_intent_unique"
            ),
            models.CheckConstraint(
                condition=Q(end_date__gte=models.F("start_date")),
                name="farms_request_dates_ordered",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="pending",
                        processed_at__isnull=True,
                        processed_by__isnull=True,
                        decision_key__isnull=True,
                        rejection_reason="",
                    )
                    | Q(
                        status="approved",
                        processed_at__isnull=False,
                        decision_key__isnull=False,
                        rejection_reason="",
                    )
                    | (
                        Q(status="rejected", processed_at__isnull=False, decision_key__isnull=False)
                        & ~Q(rejection_reason="")
                    )
                ),
                name="farms_request_decision_state",
            ),
        ]

    def __str__(self):
        return self.code


class FarmSupplyRequestItem(models.Model):
    request = models.ForeignKey(FarmSupplyRequest, on_delete=models.CASCADE, related_name="items")
    source = models.ForeignKey(FarmProduct, on_delete=models.PROTECT)
    position = models.PositiveSmallIntegerField(editable=False)
    product_snapshot = models.JSONField(editable=False)
    source_generation = models.PositiveIntegerField(editable=False)
    source_version = models.PositiveIntegerField(editable=False)
    quantity_units = models.PositiveIntegerField(editable=False)
    approved_batch = models.OneToOneField(
        FarmProductStockBatch, on_delete=models.PROTECT, null=True
    )

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["request", "source"], name="farms_request_source_unique"
            ),
            models.UniqueConstraint(
                fields=["request", "position"], name="farms_request_position_unique"
            ),
            models.CheckConstraint(
                condition=Q(quantity_units__gte=1, quantity_units__lte=2_147_483_647),
                name="farms_request_item_quantity",
            ),
        ]

    def __str__(self):
        return f"{self.request_id}:{self.position}"
