"""An async HTTP client for one site task: its own Tor circuit, retry, rotation and pacing.

The rules mirror the synchronous path (`BazosScraper.run_request`, `session.with_rotation`,
`TorIPChanger`), because the block rate and the pacing were measured under them: a fresh SOCKS
credential is a fresh circuit, a 403 is a *response* the caller turns into a block, and the waits
are the same jittered constants at the same points.
"""
import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from secrets import token_hex
from typing import TypeVar

import httpx
import requests_random_user_agent  # type: ignore
from django.conf import settings
from socksio.exceptions import SOCKSError

import ip_changer.tor  # noqa: F401  importing it strips the phone and tablet agents from the shared pool
from marketplace.const import ASYNC_SOCKS_SCHEME, BAZOS_REQUEST_TIMEOUT, MAX_ATTEMPTS, MAX_BLACKLIST_RETRIES
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.scraping.session import AllCircuitsBlocked

logger = logging.getLogger(__name__)

T = TypeVar("T")


def desktop_user_agent() -> str:
    """One agent from the pool `ip_changer.tor` has already stripped of phones and tablets.

    The `requests` patch that draws from that pool does not reach httpx, which would send
    `python-httpx/...`, so every client sets its own. Desktop only, for the same reason as there:
    Bazos serves mobile agents a page this parser cannot read.
    """
    return random.choice(requests_random_user_agent.USER_AGENTS)


class AsyncClient:
    """An `httpx.AsyncClient` bound to one Tor circuit, which `rotate` replaces."""

    def __init__(self, *, use_tor: bool, transport: httpx.AsyncBaseTransport | None = None):
        self.use_tor = use_tor
        # Tests inject a transport. httpx lets a proxy mount win over an injected transport, so the
        # proxy is left off whenever one is given: the circuit id still changes on rotation.
        self._transport = transport
        self.circuit_id = token_hex(8) if use_tor else ""
        self._client = self._build()

    @property
    def proxy_url(self) -> str | None:
        if not self.use_tor:
            return None
        return f"{ASYNC_SOCKS_SCHEME}://{self.circuit_id}:x@{settings.TOR_PROXY_IP}:9050"

    def _build(self) -> httpx.AsyncClient:
        connect, read = BAZOS_REQUEST_TIMEOUT
        self._connect_timeout = connect
        return httpx.AsyncClient(
            proxy=self.proxy_url if self._transport is None else None,
            transport=self._transport,
            timeout=httpx.Timeout(connect=connect, read=read, write=read, pool=read),
            follow_redirects=True,
            headers={"User-Agent": desktop_user_agent()},
        )

    async def get_once(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """One attempt; transport errors propagate. For callers whose sync twin does not retry.

        The connect budget is enforced here because httpcore applies its own to the TCP connect and
        to TLS but not to the SOCKS handshake between them, and that is where Tor holds a request
        while it builds a circuit. It also lets a malformed handshake out as a bare `SOCKSError`.
        """
        budget = self._connect_timeout if timeout is None else timeout
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(budget) as connecting:

                async def trace(event: str, info: dict) -> None:
                    # Armed again for each new connection, since a redirect can open a second one.
                    if event.endswith("connect_tcp.started"):
                        connecting.reschedule(loop.time() + budget)
                    elif event.endswith("send_request_headers.started"):
                        connecting.reschedule(None)

                return await self._client.get(
                    url, params=params, headers=headers,
                    timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
                    extensions={"trace": trace},
                )
        except TimeoutError as e:
            raise httpx.ConnectTimeout(f"no connection within {budget:g} s") from e
        except SOCKSError as e:
            raise httpx.ProxyError(f"SOCKS handshake failed: {e}") from e

    async def get(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        timeout: float | None = None,
    ) -> httpx.Response | None:
        """GET with up to `MAX_ATTEMPTS` tries on a transport error; None when every try failed.

        A 403 is returned, not raised: it is a response, so retrying it here would only repeat it
        on the circuit that was rejected. `with_rotation` is what answers a block.
        """
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return await self.get_once(url, params=params, headers=headers, timeout=timeout)
            except httpx.TransportError as e:
                logger.warning("Request to %s failed (attempt %d/%d): %s", url, attempt, MAX_ATTEMPTS, e)
        return None

    async def rotate(self) -> bool:
        """Move onto a fresh circuit; False when there is no Tor to draw one from."""
        if not self.use_tor:
            return False
        self.circuit_id = token_hex(8)
        old, self._client = self._client, self._build()
        await old.aclose()
        logger.info("Rotated to Tor circuit %s", self.circuit_id)
        return True

    async def aclose(self) -> None:
        await self._client.aclose()


async def with_rotation(
    client: AsyncClient,
    operation: Callable[[AsyncClient], Awaitable[T]],
    *,
    what: str,
    attempts: int = MAX_BLACKLIST_RETRIES,
) -> T:
    """Run `operation`, moving to a new circuit on each block. The async twin of `session.with_rotation`.

    Raises `AllCircuitsBlocked` once the budget is spent, or as soon as `rotate` reports there is no
    other egress. The operation is handed the client rather than closing over one, because rotating
    replaces what is inside it. Anything but a block propagates untouched.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await operation(client)
        except MarketplaceBlockedError as e:
            logger.warning(
                "%s blocked on exit %s (attempt %d/%d)",
                what, e.exit_ip or "unknown", attempt, attempts,
            )
            if not await client.rotate():
                raise AllCircuitsBlocked(
                    f"{what}: blocked, and this transport has no other egress"
                ) from e
    raise AllCircuitsBlocked(f"{what}: blocked on all {attempts} circuits")


class Pacer:
    """The jittered waits between requests, behind an injectable clock so tests can run on a fake."""

    def __init__(
        self,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ):
        self._sleep = sleep
        self._uniform = uniform

    async def wait(self, bounds: tuple[float, float]) -> None:
        await self._sleep(self._uniform(*bounds))
