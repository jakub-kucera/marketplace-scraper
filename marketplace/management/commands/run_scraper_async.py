import asyncio
import logging
import os
import traceback
from time import sleep, strftime

from django.conf import settings
from django.core.management.base import BaseCommand

from marketplace.scraping.aio.runner import AsyncScrapeRunner
from marketplace.scraping.aio.sites import validate_async_sites
from scraper.settings import parse_async_scraper_sites

logger = logging.getLogger(__name__)

RESTART_AFTER_SECONDS = 60


class Command(BaseCommand):
    help = (
        "Runs the async scraper for the marketplaces in ASYNC_SCRAPER_SITES (or --sites): one task per site, "
        "each on its own schedule. With no sites it idles, so the compose service can stay up unused."
    )

    def add_arguments(self, parser):
        parser.add_argument("--sites", help="comma-separated marketplaces; default ASYNC_SCRAPER_SITES")
        parser.add_argument("--once", action="store_true", help="one pass per site, then exit")
        parser.add_argument(
            "--shadow", action="store_true",
            help="write nothing and post nothing; record the ids parsed to ASYNC_SHADOW_LOG_PATH",
        )
        parser.add_argument(
            "--unsafe", action="store_true",
            help="stop running if a pass raises, instead of skipping to the next one",
        )

    def handle(self, *args, **options):
        # First, and outside the restart loop below, which would otherwise swallow it and retry a
        # bad configuration forever: the old scraper refuses the same values.
        sites = validate_async_sites(
            parse_async_scraper_sites(options["sites"]) if options["sites"] is not None
            else settings.ASYNC_SCRAPER_SITES
        )
        if not os.path.exists(settings.LOG_DIRECTORY_PATH):
            os.makedirs(settings.LOG_DIRECTORY_PATH)

        def new_runner() -> AsyncScrapeRunner:
            return AsyncScrapeRunner(sites, unsafe=options["unsafe"], once=options["once"], shadow=options["shadow"])

        if options["once"] or options["unsafe"]:
            # Crash-fast, like `run_scraper --unsafe`, and a single pass has nothing to restart.
            asyncio.run(new_runner().run())
            return

        while True:
            try:
                asyncio.run(new_runner().run())
                return  # it only returns once it has been asked to stop
            except Exception as e:
                current_time = strftime("%Y%m%d-%H%M%S")
                logger.exception("AsyncScrapeRunner crashed: %s", e)
                with open(f"{settings.LOG_DIRECTORY_PATH}{current_time}", "w") as log_file:
                    log_file.write(f"{type(e).__name__}: {e}")
                    log_file.write(traceback.format_exc())
                print(f"Sleeping for {RESTART_AFTER_SECONDS} seconds")
                sleep(RESTART_AFTER_SECONDS)
