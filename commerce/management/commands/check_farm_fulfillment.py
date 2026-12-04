"""Report effective holds that need recovery or rollout attention."""

import json
from itertools import islice

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Sum
from django.utils import timezone

from commerce.inventory import (
    effective_store_quota_reservations,
    effective_store_stock_reservations,
    inventory_capacity,
)
from memberships.csa_rounds import effective_stock_hold_rows, reserved_quota


class Command(BaseCommand):
    help = "Check single-Farm coverage for effective Store and CSA stock holds."

    def add_arguments(self, parser):
        parser.add_argument(
            "--store-quota",
            action="store_true",
            help="Also check remaining quota against effective Store and CSA holds.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        store = effective_store_stock_reservations(now=now)
        csa = effective_stock_hold_rows(now=now)
        products = store.order_by().values_list("product_id", flat=True)
        csa_products = csa.order_by().values_list("product_id", flat=True)
        product_ids = products.union(csa_products).order_by("product_id").iterator(chunk_size=250)
        checked = blocked = unassigned = stranded = 0
        while batch := tuple(islice(product_ids, 250)):
            capacity = inventory_capacity(batch, now=now)
            checked += len(capacity.total_demand)
            unassigned += sum(capacity.legacy_hold_counts.values())
            stranded += sum(capacity.stranded_hold_counts.values())
            blocked += len(capacity.recovery_shortfalls)
            for product_id in sorted(
                capacity.recovery_shortfalls.keys() | capacity.stranded_hold_counts.keys()
            ):
                self.stdout.write(
                    json.dumps(
                        {
                            "product_id": str(product_id),
                            "unassigned_holds": capacity.legacy_hold_counts.get(product_id, 0),
                            "stranded_holds": capacity.stranded_hold_counts.get(product_id, 0),
                            "unplaced_hold": capacity.recovery_shortfalls.get(product_id),
                            "remaining_capacity": capacity.maximum(product_id),
                        }
                    )
                )
        summary = {
            "checked_products": checked,
            "unassigned_holds": unassigned,
            "stranded_holds": stranded,
            "blocked": blocked,
        }
        if options["store_quota"]:
            summary["blocked_quota_rows"] = self._check_store_quota(now=now)
        self.stdout.write(json.dumps(summary))
        if blocked:
            raise CommandError("Some effective holds have no verified single-Farm plan.")
        if summary.get("blocked_quota_rows"):
            raise CommandError("Some effective Store and CSA holds exceed remaining quota.")

    def _check_store_quota(self, *, now):
        rows = (
            effective_store_quota_reservations(now=now)
            .order_by("cycle_quota_id")
            .values("cycle_quota_id", "cycle_quota__remaining_units")
            .annotate(held=Sum("units"))
            .values_list("cycle_quota_id", "cycle_quota__remaining_units", "held")
            .iterator(chunk_size=250)
        )
        blocked = 0
        while batch := tuple(islice(rows, 250)):
            csa_holds = reserved_quota([quota_id for quota_id, _, _ in batch], now=now)
            for quota_id, remaining, store_held in batch:
                csa_held = csa_holds.get(quota_id, 0)
                if store_held + csa_held > remaining:
                    blocked += 1
                    self.stdout.write(
                        json.dumps(
                            {
                                "cycle_quota_id": str(quota_id),
                                "remaining_units": f"{remaining:.2f}",
                                "store_reserved_units": f"{store_held:.2f}",
                                "csa_reserved_units": f"{csa_held:.2f}",
                            }
                        )
                    )
        return blocked
