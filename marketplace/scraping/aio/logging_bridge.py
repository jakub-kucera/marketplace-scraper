"""Keeps the database log handler off the event loop.

`django-db-logger`'s handler writes every record of the app loggers to `StatusLog` with a plain ORM
call. Called from a coroutine that raises `SynchronousOnlyOperation` out of `logger.info(...)`, so the
first log line of the async runner would take the runner down; and even where it was allowed it would
block the loop on a database round trip per line. For the duration of a run the handler is moved
behind a queue and a thread of its own, which is the one place a blocking write is fine.

The test suite replaces that handler's `emit` with a no-op, so only a test that stands in for it can
see this; `test_aio_logging.py` does, and so did a real run with no sites assigned.
"""
import copy
import logging
import logging.handlers
import queue
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from django.conf import settings
from django.db import connection
from django_db_logger.db_log_handler import DatabaseLogHandler

logger = logging.getLogger(__name__)


class _ResolvingQueueHandler(logging.handlers.QueueHandler):
    """Hands the listener a record whose message is already formatted.

    The arguments are often model instances (`"Query %s blacklisted"`) whose `__str__` reads related
    rows. Formatting here, on the loop, uses the rows the runner loaded up front; formatting on the
    listener thread would lazily fetch them there. The traceback is left on the record, because the
    database handler stores it in a column of its own.
    """

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        record = copy.copy(record)
        record.msg = record.getMessage()
        record.args = None
        return record


class _GuardedHandler(logging.Handler):
    """`DatabaseLogHandler` that cannot kill the thread it runs on.

    A queue listener does not catch what a handler raises, so one failed insert would end database
    logging for the rest of the process while the queue filled. A failure is reported on stderr like
    any logging error, and the thread's connection is dropped so the next record reconnects.
    """

    def __init__(self, inner: logging.Handler):
        super().__init__(level=inner.level)
        self._inner = inner

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._inner.emit(record)
        except Exception:
            self.handleError(record)
            try:
                connection.close()
            except Exception:
                pass


def _app_loggers() -> list[logging.Logger]:
    configured = list(cast(dict[str, Any], settings.LOGGING)["loggers"])
    return [logging.getLogger(name) for name in ["", *configured]]


@contextmanager
def offloaded_db_logging() -> Iterator[None]:
    """Route every `DatabaseLogHandler` through a queue and a listener thread until the block ends."""
    queues: dict[logging.Handler, queue.SimpleQueue] = {}
    listeners: dict[logging.Handler, logging.handlers.QueueListener] = {}
    swaps: list[tuple[logging.Logger, logging.Handler, logging.Handler]] = []

    for log in _app_loggers():
        for handler in list(log.handlers):
            if not isinstance(handler, DatabaseLogHandler):
                continue
            if handler not in queues:
                queues[handler] = queue.SimpleQueue()
                listeners[handler] = logging.handlers.QueueListener(queues[handler], _GuardedHandler(handler))
            replacement = _ResolvingQueueHandler(queues[handler])
            replacement.setLevel(handler.level)
            log.removeHandler(handler)
            log.addHandler(replacement)
            swaps.append((log, handler, replacement))

    for listener in listeners.values():
        listener.start()
    try:
        yield
    finally:
        for log, original, offloaded in swaps:
            log.removeHandler(offloaded)
            log.addHandler(original)
        for listener in listeners.values():
            listener.stop()  # drains the queue first
