from django.core.management.base import BaseCommand

from farms.write_offs import close_stock_batches


class Command(BaseCommand):
    help = "Write off stock left in expired, cancelled or retired Farm stock batches."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)

    def handle(self, *args, **options):
        batch_size = max(1, options["batch_size"])
        total = 0
        # Each round commits per Product; a round that writes nothing has caught up.
        while written := close_stock_batches(limit=batch_size):
            total += written
        self.stdout.write(f"Wrote off {total} stock batch remainder(s).")
