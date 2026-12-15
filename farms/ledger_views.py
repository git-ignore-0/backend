from django.http import Http404
from rest_framework.response import Response

from commerce.contract import require_weight_contract
from commerce.inventory import inventory_wire_quantity
from commerce.models import Product
from commerce.sale_quantity import SaleMode
from farms.ledger import (
    HIGH_WASTE_RATE,
    HISTORY_PAGE_SIZE,
    LEDGER_NUMBERS,
    LEDGER_PAGE_SIZE,
    one_snapshot,
    stock_history,
    stock_ledger,
)
from farms.serializers import StockHistoryQuerySerializer, StockLedgerQuerySerializer
from farms.views import AdminFarmCommerceView, no_store


def _require_contract(sale_modes, contract_version):
    if SaleMode.WEIGHT in sale_modes:
        require_weight_contract(SaleMode.WEIGHT, contract_version)


class AdminStockHistoryView(AdminFarmCommerceView):
    # The page and the contract check read the same moment.
    @one_snapshot()
    def get(self, request):
        query = StockHistoryQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        filters = query.validated_data
        page = filters["page"]
        rows, total = stock_history(
            farm_id=filters.get("farm_id"),
            category_id=filters.get("category_id"),
            product_id=filters.get("product_id"),
            types=filters.get("type"),
            start=filters.get("start"),
            end=filters.get("end"),
            page=page,
        )
        _require_contract({row["batch"]["sale_mode"] for row in rows}, self.contract_version)
        return no_store(
            Response(
                {
                    "data": rows,
                    "meta": {"page": page, "page_size": HISTORY_PAGE_SIZE, "total": total},
                }
            )
        )


class AdminStockLedgerView(AdminFarmCommerceView):
    # The product read here (404, sale mode) and the report read the same moment.
    @one_snapshot()
    def get(self, request):
        query = StockLedgerQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        filters = query.validated_data
        if filters["group"] == "farm":
            product_modes = set(
                Product.objects.filter(pk=filters["product_id"]).values_list("sale_mode", flat=True)
            )
            if not product_modes:
                raise Http404
        page = filters["page"]
        rows, total, summary = stock_ledger(
            start=filters["start"],
            end=filters["end"],
            group=filters["group"],
            farm_id=filters.get("farm_id"),
            category_id=filters.get("category_id"),
            product_id=filters.get("product_id"),
            search=filters["search"],
            sort=filters["sort"],
            page=page,
        )
        # Rows carry the unit of their batches, which may differ from the product's.
        sale_modes = {row["unit"]["sale_mode"] for row in rows}
        if filters["group"] == "product":
            sale_modes |= {row["product"]["sale_mode"] for row in rows}
        else:
            sale_modes |= {row["unit"]["sale_mode"] for row in summary["totals"]}
            sale_modes |= product_modes
        _require_contract(sale_modes, self.contract_version)
        for farm in summary.get("farms", ()):
            farm["stock"] = inventory_wire_quantity(farm["stock"])
        if "stock" in summary:
            summary["stock"] = {
                name: inventory_wire_quantity(value) for name, value in summary["stock"].items()
            }
        for numbers in (*rows, *summary.get("totals", ())):
            for number in (*LEDGER_NUMBERS, "reserved", "sellable", "unclosed"):
                if number in numbers and numbers[number] >= 0:
                    numbers[number] = inventory_wire_quantity(numbers[number])
        return no_store(
            Response(
                {
                    "data": rows,
                    "meta": {
                        "page": page,
                        "page_size": LEDGER_PAGE_SIZE,
                        "total": total,
                        "high_waste_rate": HIGH_WASTE_RATE,
                        "summary": summary,
                    },
                }
            )
        )
