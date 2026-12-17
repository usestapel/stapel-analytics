"""Delete this stream's event-id claims written in the pre-0.10.1 clear format.

0.10.0 stored the de-duplication key as ``a<len>:<anon id>:<event id>`` (or
``s<len>:<session id>:…``) in stapel-core's claim table, which no erasure
reaches. From 0.10.1 a claim is a digest (``h:<sha256 hex>``); the old rows
only age out after ``CLAIM_RETENTION_DAYS`` (7 days). This command removes
them now. Idempotent: a second run finds nothing.

Cost of running it: a re-send of an event that was claimed under the old
format and arrives before its window ends is stored once more.

TRANSITION(0.11.0): removed with ``store.legacy_claimed`` and
``analytics.W019``.
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Delete claim rows that still hold an anon/session id in clear."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Count the rows and delete nothing.")

    def handle(self, *args, **options):
        from stapel_analytics import store

        if not store.dedupe_available() or not store.claim_table_ready():
            self.stdout.write("no event id claim table here - nothing to purge")
            return
        rows = store.clear_claims()
        if options["dry_run"]:
            self.stdout.write(f"{rows.count()} clear-format claim(s) would be removed")
            return
        removed, _ = rows.delete()
        store.reset_legacy_probe()
        self.stdout.write(f"{removed} clear-format claim(s) removed")
