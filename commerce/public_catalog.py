from django.db.models import Prefetch
from django.utils import timezone

from commerce.catalog_filters import public_product_filter
from commerce.contract import CommerceReadConflict, sale_configuration_fingerprint
from commerce.inventory import inventory_capacity, inventory_wire_quantity
from commerce.models import (
    Category,
    Product,
    ProductTranslation,
)
from commerce.sale_quantity import price_basis_quantity, purchase_quantity_bounds
from commerce.stock_status import matches_stock_status
from content.serializers import media_payload
from farms.models import FarmProduct


def public_product_queryset(*, detail=False, contract_version=None):
    return with_public_product_details(
        Product.objects.filter(public_product_filter(contract_version=contract_version)),
        detail=detail,
    )


def with_public_product_capacity(products):
    items, _ = _read_products_with_capacity(products)
    return items


def public_product_capacity_page(products, *, page, page_size):
    window = slice((page - 1) * page_size, page * page_size)
    return _read_products_with_capacity(products, window=window)


def public_store_product_page(products, *, page, page_size):
    """Page the Store catalog with products a customer can buy before the rest.

    Capacity is computed in Python, so every match is read; the sort is stable and
    keeps the requested order inside each group.
    """
    items, total = _read_products_with_capacity(products)
    items.sort(key=lambda product: not max_order_quantity(product, product.available_quantity))
    return _page(items, page=page, page_size=page_size), total


def product_stock_status_page(products, *, stock_status, page, page_size):
    """Page the products whose free stock today matches ``stock_status``.

    Free stock is the most one Farm has left after order and CSA holds. Every match is
    read so that filtering comes before paging; the total counts the kept products.
    """
    items, _ = _read_products_with_capacity(products)
    items = [
        product
        for product in items
        if matches_stock_status(stock_status, product.available_quantity)
    ]
    return _page(items, page=page, page_size=page_size), len(items)


def _page(items, *, page, page_size):
    start = (page - 1) * page_size
    return items[start : start + page_size]


def _read_products_with_capacity(products, *, window=None):
    for _ in range(2):
        rows = products.all()
        if window is None:
            items = list(rows)
            total = len(items)
        else:
            items = list(rows[window])
            total = rows.count()
            if len(items) != max(0, min(window.stop, total) - window.start):
                continue
        if not items:
            return items, total
        versions = {product.pk: product.version for product in items}
        inventory = inventory_capacity(versions, now=timezone.now())
        # Conversion increments the Product revision before new-mode stock can appear.
        current_versions = dict(
            Product.objects.filter(pk__in=versions).values_list("pk", "version")
        )
        if current_versions == versions:
            for product in items:
                product.available_quantity = inventory.maximum(product.pk)
            return items, total
    raise CommerceReadConflict()


def with_public_product_details(products, *, detail=False):
    active_suppliers = FarmProduct.objects.filter(
        removed_at__isnull=True, farm__is_active=True
    ).select_related("farm", *(["farm__tracker_profile"] if detail else []))
    return products.select_related(
        "category",
        "category__parent",
        "category__parent__parent",
        "primary_image",
        "csa_quota_group",
    ).prefetch_related(
        Prefetch(
            "translations",
            queryset=ProductTranslation.objects.all()
            if detail
            else ProductTranslation.objects.defer("description", "description_document"),
        ),
        "category__translations",
        "csa_quota_group__translations",
        Prefetch("farm_offers", queryset=active_suppliers, to_attr="public_farm_offers"),
    )


def public_category_queryset(*, contract_version=None):
    leaf_ids = set(
        Product.objects.filter(public_product_filter(contract_version=contract_version))
        .order_by()
        .values_list("category_id", flat=True)
        .distinct()
    )
    if not leaf_ids:
        return Category.objects.none()
    active_parent_by_id = dict(
        Category.objects.filter(is_active=True).order_by().values_list("id", "parent_id")
    )
    visible_ids = set()
    for category_id in leaf_ids:
        while category_id in active_parent_by_id and category_id not in visible_ids:
            visible_ids.add(category_id)
            category_id = active_parent_by_id[category_id]
    return Category.objects.filter(pk__in=visible_ids).prefetch_related("translations")


def _translation(item, locale):
    by_locale = {translation.locale: translation for translation in item.translations.all()}
    selected = by_locale.get(locale) or by_locale.get("vi") or by_locale.get("en")
    return selected, sorted(by_locale)


def _ordered_public_categories(*, contract_version=None):
    categories = list(public_category_queryset(contract_version=contract_version))
    children = {}
    for category in categories:
        children.setdefault(category.parent_id, []).append(category)
    for siblings in children.values():
        siblings.sort(key=lambda item: (item.sort_order, item.slug, str(item.pk)))
    ordered = []

    def visit(parent_id):
        for category in children.get(parent_id, []):
            ordered.append(category)
            visit(category.pk)

    visit(None)
    return ordered


def public_category_payload(category, locale):
    translation, _available_locales = _translation(category, locale)
    return {
        "id": str(category.pk),
        "parent_id": str(category.parent_id) if category.parent_id else None,
        "slug": category.slug,
        "sort_order": category.sort_order,
        "name": translation.name,
        "requested_locale": locale,
        "content_locale": translation.locale,
        "is_fallback": translation.locale != locale,
    }


def public_category_payloads(locale, *, contract_version=None):
    return [
        public_category_payload(category, locale)
        for category in _ordered_public_categories(contract_version=contract_version)
    ]


def _farm_name(farm, locale):
    return farm.name_vi if locale == "vi" else farm.name_en


def _farm_location(farm, locale):
    return farm.location_vi if locale == "vi" else farm.location_en


def _public_tracker_farm_id(farm):
    """The Farm's public Farm Tracker profile, or None when the Tracker does not list it."""
    profile = getattr(farm, "tracker_profile", None)
    return str(profile.pk) if profile and profile.is_visible else None


def _root_category(category):
    while category.parent:
        category = category.parent
    return category


def _public_media_payload(asset, request):
    payload = media_payload(asset, request)
    return {
        "id": payload["id"],
        "url": payload["url"],
        "width": payload["width"],
        "height": payload["height"],
        "variants": [
            {"url": item["url"], "width": item["width"], "height": item["height"]}
            for item in payload["variants"]
        ],
    }


def _public_csa_quota_group_payload(product, locale):
    group = product.csa_quota_group
    if group is None or not group.is_active or product.csa_quota_cost <= 0:
        return None
    return public_quota_group_payload(group, product.csa_quota_cost, locale)


def public_quota_group_payload(group, cost, locale):
    translation, _available_locales = _translation(group, locale)
    return {
        "id": str(group.pk),
        "name": translation.name if translation else group.name,
        "cost": cost,
    }


def max_order_quantity(product, available_quantity):
    """Largest quantity one order can buy now; 0 when stock is below the minimum."""
    minimum, max_supported = purchase_quantity_bounds(product)
    maximum = min(max_supported, available_quantity)
    return maximum if maximum >= minimum else 0


def product_quantity_payload(product, *, available_quantity=None):
    minimum, _max_supported = purchase_quantity_bounds(product)
    payload = {
        "sale_mode": product.sale_mode,
        "min_order_quantity": minimum,
        "price_basis_quantity": price_basis_quantity(product.sale_mode),
    }
    if available_quantity is not None:
        payload.update(
            available_quantity=inventory_wire_quantity(available_quantity),
            max_order_quantity=max_order_quantity(product, available_quantity),
        )
    return payload


def public_product_payload(product, request, locale, *, detail=False, contract_version=1):
    translation, available_locales = _translation(product, locale)
    alternate_locale = "en" if translation.locale == "vi" else "vi"
    alternate = next(
        (item for item in product.translations.all() if item.locale == alternate_locale), None
    )
    category_translation, _category_locales = _translation(product.category, locale)
    offers = sorted(
        product.public_farm_offers,
        key=lambda offer: (_farm_name(offer.farm, locale), str(offer.farm_id)),
    )
    suppliers = [
        {
            "id": str(offer.farm_id),
            "name": _farm_name(offer.farm, locale),
            **(
                {
                    "location": _farm_location(offer.farm, locale),
                    "tracker_farm_id": _public_tracker_farm_id(offer.farm),
                }
                if detail
                else {}
            ),
        }
        for offer in offers
    ]
    result = {
        "id": str(product.pk),
        "slug": product.slug,
        "sku": product.sku,
        "name": translation.name,
        "alternate_name": alternate.name if alternate else None,
        "subtitle": translation.subtitle,
        "short_description": translation.short_description,
        "retail_price_vnd": product.retail_price_vnd,
        **(
            {
                **product_quantity_payload(product, available_quantity=product.available_quantity),
                "sale_configuration_fingerprint": sale_configuration_fingerprint(product),
            }
            if contract_version == 2
            else {"available_quantity": inventory_wire_quantity(product.available_quantity)}
        ),
        "unit_size": str(product.unit_size),
        "unit_label": product.unit_label_vi if locale == "vi" else product.unit_label_en,
        "category": {
            "id": str(product.category_id),
            "slug": product.category.slug,
            "name": category_translation.name,
            **({"root_slug": _root_category(product.category).slug} if detail else {}),
        },
        "primary_image": (
            _public_media_payload(product.primary_image, request) if product.primary_image else None
        ),
        "csa_quota_group": _public_csa_quota_group_payload(product, locale),
        "suppliers": suppliers,
        "requested_locale": locale,
        "content_locale": translation.locale,
        "available_locales": available_locales,
        "is_fallback": translation.locale != locale,
    }
    if detail:
        result["description"] = translation.description
        result["description_document"] = translation.description_document
    return result
