from uuid import UUID

from django.conf import settings
from django.db.models import CharField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from commerce.models import PUBLIC_STORE_MAX_PRICE_VND, ProductStatus, ProductTranslation
from commerce.sale_quantity import SaleMode


def public_product_filter(*, contract_version=None):
    filtered = (
        Q(
            status=ProductStatus.ACTIVE,
            retail_price_vnd__lte=PUBLIC_STORE_MAX_PRICE_VND,
            category__is_active=True,
        )
        & (Q(category__parent__isnull=True) | Q(category__parent__is_active=True))
        & (Q(category__parent__parent__isnull=True) | Q(category__parent__parent__is_active=True))
    )
    if contract_version is not None and (
        contract_version < 2 or not settings.COMMERCE_WEIGHT_ENABLED
    ):
        filtered &= Q(sale_mode=SaleMode.UNIT)
    return filtered


def localized_product_name(locale):
    """The product name in `locale`, falling back to the other language."""
    names = ProductTranslation.objects.filter(product_id=OuterRef("pk")).values("name")
    return Coalesce(
        Subquery(names.filter(locale=locale)[:1]),
        Subquery(names.filter(locale="vi" if locale == "en" else "en")[:1]),
        output_field=CharField(),
    )


def product_category_filter(category_id: UUID, *, product_path: str = "") -> Q:
    """Match a category and its descendants in the supported three-level tree."""
    prefix = f"{product_path}__" if product_path else ""
    return (
        Q(**{f"{prefix}category_id": category_id})
        | Q(**{f"{prefix}category__parent_id": category_id})
        | Q(**{f"{prefix}category__parent__parent_id": category_id})
    )
