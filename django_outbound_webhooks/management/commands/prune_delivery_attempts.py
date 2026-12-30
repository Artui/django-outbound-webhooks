from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from django_outbound_webhooks.operations.prune_attempts import BATCH_SIZE, prune_attempts


class Command(BaseCommand):
    help = (
        "Delete the delivery attempts older than --days, except those of a delivery "
        "that is still being retried."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--days", type=int, required=True, help="Delete attempts older than this many days."
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=BATCH_SIZE,
            help="Rows per DELETE (%(default)s).",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Print the count and delete nothing."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = options["dry_run"]
        try:
            count = prune_attempts(
                timedelta(days=options["days"]),
                batch_size=options["batch_size"],
                dry_run=dry_run,
            )
        except (ValueError, OverflowError) as exc:
            # A command error, not a traceback: an exit status and one line for a cron mail.
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"{'would delete' if dry_run else 'deleted'}: {count}")
