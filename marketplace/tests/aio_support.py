"""Helpers for driving coroutines from the suite's synchronous tests.

No async test plugin is installed, so tests are plain functions that run a coroutine to completion.
`async_to_sync` is used instead of `asyncio.run` for one reason: asgiref runs `thread_sensitive`
sync code, which is how the async walk reaches the ORM, on the thread that called it. That keeps the
walk on the test's own database connection and inside its transaction, as Django's own async test
support does; a plain `asyncio.run` would hand the ORM to a second thread with a connection of its own.
"""
from collections.abc import Awaitable
from typing import TypeVar

from asgiref.sync import async_to_sync

T = TypeVar("T")


def run(awaitable: Awaitable[T]) -> T:
    async def main() -> T:
        return await awaitable

    return async_to_sync(main)()


class RecordingPacer:
    """A `Pacer` that waits for nothing and remembers the bounds it was asked to wait for."""

    def __init__(self) -> None:
        self.waits: list[tuple[float, float]] = []

    async def wait(self, bounds: tuple[float, float]) -> None:
        self.waits.append(bounds)
