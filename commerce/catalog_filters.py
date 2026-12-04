from uuid import UUID

from django.db.models import Q


def product_category_filter(category_id: UUID, *, product_path: str = "") -> Q:
    """Match a category and its descendants in the supported three-level tree."""
    prefix = f"{product_path}__" if product_path else ""
    return (
        Q(**{f"{prefix}category_id": category_id})
        | Q(**{f"{prefix}category__parent_id": category_id})
        | Q(**{f"{prefix}category__parent__parent_id": category_id})
    )
