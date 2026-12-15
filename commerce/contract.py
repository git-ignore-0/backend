import hashlib
import json

from rest_framework.exceptions import APIException, ValidationError

from commerce.sale_quantity import SaleMode, purchase_quantity_bounds

COMMERCE_CONTRACT_HEADER = "X-NFV-Commerce-Contract"
STORE_SALE_CONFIGURATION_HEADER = "X-NFV-Store-Sale-Configuration"


def commerce_contract(request):
    if request is None:
        return 1
    version = request.headers.get(COMMERCE_CONTRACT_HEADER, "1")
    if version not in {"1", "2"}:
        raise ValidationError({COMMERCE_CONTRACT_HEADER: "Unsupported Commerce contract."})
    return int(version)


def store_purchase_serializer_context(request):
    version = commerce_contract(request)
    guard = request.headers.get(STORE_SALE_CONFIGURATION_HEADER)
    if guard is not None and (version != 2 or guard != "1"):
        raise ValidationError(
            {STORE_SALE_CONFIGURATION_HEADER: "Use version 1 with Commerce contract 2."}
        )
    return {"commerce_contract": version, "guard_sale_configuration": guard == "1"}


def sale_configuration_fingerprint(product):
    minimum, _ = purchase_quantity_bounds(product)
    configuration = {
        "product_id": str(product.pk),
        "sale_mode": product.sale_mode,
        "unit_size": format(product.unit_size, ".3f"),
        "unit_label_vi": product.unit_label_vi,
        "unit_label_en": product.unit_label_en,
        "min_order_quantity": minimum,
        "csa_quota_group_id": str(product.csa_quota_group_id)
        if product.csa_quota_group_id
        else None,
        "csa_quota_cost": format(product.csa_quota_cost, ".2f"),
    }
    material = json.dumps(configuration, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class CommerceContractError(APIException):
    status_code = 409

    def __init__(self):
        super().__init__({"errors": [{"code": "commerce_contract_upgrade_required"}]})


class CommerceReadConflict(APIException):
    status_code = 409

    def __init__(self):
        super().__init__({"errors": [{"code": "version_conflict"}]})


def require_weight_contract(sale_mode, contract_version):
    if sale_mode == SaleMode.WEIGHT and contract_version < 2:
        raise CommerceContractError()
