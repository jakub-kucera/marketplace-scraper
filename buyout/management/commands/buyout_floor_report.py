"""What `buyout_floor` would have let through over the last N days, and how the margin moves it.

The digest shows the day's top five; this is the full list, for choosing the margin before
shadow mode is switched off. Read-only: it compares without storing links.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from buyout.floor import checks_since, report_lines


class Command(BaseCommand):
    help = "List ads from the last N days asking at least the margin below mp.cz's bid."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=14)

    def handle(self, *args, **options):
        checks = checks_since(timezone.now() - timedelta(days=options["days"]), persist=False)
        for line in report_lines(checks):
            self.stdout.write(line)
