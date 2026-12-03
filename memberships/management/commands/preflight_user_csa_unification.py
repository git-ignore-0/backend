import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from memberships.preflight import collect_user_csa_preflight


class Command(BaseCommand):
    help = "Read-only U03 migration/release readiness; counts and bounded UUID samples only."

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)

    def handle(self, *args, **options):
        report = collect_user_csa_preflight(using=options["database"])
        self.stdout.write(json.dumps(report, sort_keys=True, indent=2))
        if not report["migration_ready"] or not report["operational_ready"]:
            # Do not include exception/model strings, values or SQL in output.
            raise CommandError(
                "U03 preflight blocked; resolve the reported categories before cutover."
            )
