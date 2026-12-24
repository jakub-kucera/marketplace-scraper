from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from marketplace.models import Query
from marketplace.scraping.aio.shadow import compare, format_report, parse_moment, read_shadow_log


class Command(BaseCommand):
    help = (
        "Did the async runner's shadow passes see the ads the live runner stored? Per site and per query: "
        "recall over the ads stored since --since, and every miss. Read-only."
    )

    def add_arguments(self, parser):
        parser.add_argument("--since", required=True, help="ISO datetime; a time with no zone is read as UTC")
        parser.add_argument("--site", choices=sorted(settings.ASYNC_SCRAPER_SITE_CHOICES), help="only this marketplace")
        parser.add_argument("--path", default=None, help="shadow log, default ASYNC_SHADOW_LOG_PATH")

    def handle(self, *args, **options):
        try:
            since = parse_moment(options["since"])
        except ValueError as e:
            raise CommandError(f"--since is not an ISO datetime: {e}")
        path = options["path"] or settings.ASYNC_SHADOW_LOG_PATH
        passes = read_shadow_log(path)
        if not passes:
            self.stdout.write(f"No shadow passes in {path}. Run `run_scraper_async --shadow` first.")
            return
        reports = compare(passes, since, options["site"])
        labels = {q.pk: str(q) for q in Query.objects.filter(pk__in={r.query_id for r in reports})}
        self.stdout.write(format_report(reports, since, labels, path, len(passes)))
