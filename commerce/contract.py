from rest_framework.exceptions import APIException, ValidationError

from commerce.sale_quantity import SaleMode

COMMERCE_CONTRACT_HEADER = "X-NFV-Commerce-Contract"


def commerce_contract(request):
    if request is None:
        return 1
    version = request.headers.get(COMMERCE_CONTRACT_HEADER, "1")
    if version not in {"1", "2"}:
        raise ValidationError({COMMERCE_CONTRACT_HEADER: "Unsupported Commerce contract."})
    return int(version)


class CommerceContractError(APIException):
    status_code = 409

    def __init__(self):
        super().__init__({"errors": [{"code": "commerce_contract_upgrade_required"}]})


def require_weight_contract(sale_mode, contract_version):
    if sale_mode == SaleMode.WEIGHT and contract_version < 2:
        raise CommerceContractError()
