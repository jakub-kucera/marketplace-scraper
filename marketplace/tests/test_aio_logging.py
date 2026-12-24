"""The database log handler must not run on the event loop.

`conftest.py` replaces `DatabaseLogHandler.emit` with a no-op for the whole session, so the real
failure (a `SynchronousOnlyOperation` out of the first `logger.info` in a coroutine) can only be seen
here, by standing in for the handler with one that records where it was called.
"""
import asyncio
import logging
import threading

import pytest
from django_db_logger.db_log_handler import DatabaseLogHandler

from marketplace.scraping.aio.logging_bridge import offloaded_db_logging
from marketplace.scraping.aio.runner import AsyncScrapeRunner

app_log = logging.getLogger("marketplace.scraping.aio.test_probe")


class Probe(DatabaseLogHandler):
    """Stands in for the handler: remembers the thread, whether a loop ran there, and what it got."""

    def __init__(self, level: int = logging.NOTSET) -> None:
        super().__init__(level)
        self.calls: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            asyncio.get_running_loop()
            on_a_loop = True
        except RuntimeError:
            on_a_loop = False
        self.calls.append({
            "thread": threading.get_ident(), "on_a_loop": on_a_loop, "message": record.getMessage(),
            "level": record.levelno, "exc_info": bool(record.exc_info), "name": record.name,
        })


@pytest.fixture
def probe():
    handler = Probe()
    logger = logging.getLogger("marketplace")
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


def test_records_logged_inside_a_coroutine_reach_the_handler_on_another_thread_with_no_loop(probe):
    class Needs:
        def __str__(self) -> str:
            return "a model whose __str__ reads related rows"

    async def main() -> int:
        with offloaded_db_logging():
            app_log.info("Query %s found %d new ads", Needs(), 3)
            try:
                raise ValueError("boom")
            except ValueError:
                app_log.exception("it failed")
            app_log.debug("below the handler's level is still the handler's business")
        return threading.get_ident()

    loop_thread = asyncio.run(main())

    info, failure = [c for c in probe.calls if c["name"] == app_log.name and c["level"] >= logging.INFO]
    assert info["message"] == "Query a model whose __str__ reads related rows found 3 new ads"
    assert failure["exc_info"] is True, "the traceback survives, since the handler stores it in its own column"
    for call in probe.calls:
        assert call["thread"] != loop_thread and call["on_a_loop"] is False


def test_the_original_handler_is_back_on_its_loggers_afterwards_even_if_the_block_raises(probe):
    logger = logging.getLogger("marketplace")
    before = list(logger.handlers)

    with pytest.raises(RuntimeError):
        with offloaded_db_logging():
            assert probe not in logger.handlers and any(
                type(h).__name__ == "_ResolvingQueueHandler" for h in logger.handlers
            )
            raise RuntimeError("the run crashed")

    assert logger.handlers == before and probe in logger.handlers


def test_everything_queued_is_written_before_the_block_returns(probe):
    with offloaded_db_logging():
        for number in range(200):
            app_log.info("line %d", number)

    assert [c["message"] for c in probe.calls if c["name"] == app_log.name] == [f"line {n}" for n in range(200)]


def test_a_handler_that_fails_once_does_not_end_logging_for_the_rest_of_the_run(probe, capsys):
    real_emit = probe.emit
    seen = []

    def flaky(record):
        seen.append(record.getMessage())
        if record.getMessage() == "second":
            raise RuntimeError("the database went away")
        real_emit(record)

    probe.emit = flaky  # type: ignore[method-assign]

    with offloaded_db_logging():
        for message in ("first", "second", "third"):
            app_log.info(message)

    assert seen == ["first", "second", "third"], "the record after the failure was still handled"
    assert "the database went away" in capsys.readouterr().err, "reported like any logging error"


def test_the_runner_logs_through_the_offloaded_handler(probe):
    runner = AsyncScrapeRunner([], once=True)

    async def main() -> int:
        await runner.run()
        return threading.get_ident()

    loop_thread = asyncio.run(main())

    idle = [c for c in probe.calls if "idling" in c["message"]]
    assert len(idle) == 1 and idle[0]["thread"] != loop_thread and idle[0]["on_a_loop"] is False
