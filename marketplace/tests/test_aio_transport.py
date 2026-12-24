"""The async Tor transport: one client per site task, rotation as a retry, and pacing.

Every test serves its responses from `httpx.MockTransport`, so nothing here opens a socket. The
one test that does is marked `live` and lives in `live/test_aio_transport_contract.py`.
"""
import re
from unittest.mock import patch

import httpx
import pytest
from django.conf import settings

from ip_changer.tor import MOBILE_UA_MARKERS
from marketplace.const import ASYNC_SOCKS_SCHEME, BAZOS_REQUEST_TIMEOUT, MAX_ATTEMPTS, MAX_BLACKLIST_RETRIES
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.scraping.aio.transport import AsyncClient, Pacer, with_rotation
from marketplace.scraping.session import AllCircuitsBlocked
from marketplace.tests.aio_support import run

BLOCK_BODY = "<H1>Forbidden</H1>You don't have permission to access this server. IP: 91.203.4.17"
URL = "https://pc.bazos.cz/notebook/0/?hledat=thinkpad"


def serving(*responses):
    """A transport that answers each request in turn with the next response or exception."""
    queue = list(responses)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    mock = httpx.MockTransport(handler)
    mock.seen = seen  # type: ignore[attr-defined]
    return mock


def blocked() -> httpx.Response:
    return httpx.Response(403, text=BLOCK_BODY)


async def fetch_or_raise_blocked(client: AsyncClient) -> httpx.Response:
    """What a site adapter does: a 403 is a response, and the caller turns it into a block."""
    response = await client.get(URL)
    assert response is not None
    if response.status_code == 403:
        raise MarketplaceBlockedError.from_response(response)
    return response


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------

def test_a_403_is_returned_as_a_response_and_names_the_exit_ip():
    client = AsyncClient(use_tor=False, transport=serving(blocked()))

    response = run(client.get(URL))

    assert response is not None and response.status_code == 403
    assert MarketplaceBlockedError.from_response(response).exit_ip == "91.203.4.17"
    run(client.aclose())


def test_params_and_headers_reach_the_request_and_redirects_are_followed():
    final = httpx.Response(200, text="listing")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            assert request.url.params["hledat"] == "thinkpad x230"
            assert request.headers["accept"] == "application/json"
            return httpx.Response(302, headers={"Location": "https://pc.bazos.cz/new/0/"})
        return final

    client = AsyncClient(use_tor=False, transport=httpx.MockTransport(handler))

    response = run(client.get("https://pc.bazos.cz/old", params={"hledat": "thinkpad x230"}, headers={"Accept": "application/json"}))

    assert response is not None and response.text == "listing"
    assert str(response.url).startswith("https://pc.bazos.cz/new/0/"), "page URLs are made absolute from the final URL"
    run(client.aclose())


def test_a_transport_that_times_out_twice_is_retried_until_it_answers():
    mock = serving(httpx.ConnectTimeout("circuit build"), httpx.ReadTimeout("stalled"), httpx.Response(200, text="ok"))
    client = AsyncClient(use_tor=False, transport=mock)

    response = run(client.get(URL))

    assert response is not None and response.text == "ok"
    assert len(mock.seen) == 3  # type: ignore[attr-defined]
    run(client.aclose())


def test_every_attempt_failing_returns_none_after_max_attempts():
    mock = serving(*[httpx.ConnectError("refused") for _ in range(MAX_ATTEMPTS + 3)])
    client = AsyncClient(use_tor=False, transport=mock)

    assert run(client.get(URL)) is None
    assert len(mock.seen) == MAX_ATTEMPTS  # type: ignore[attr-defined]
    run(client.aclose())


def test_get_once_makes_one_attempt_and_lets_the_error_through():
    mock = serving(httpx.ConnectError("refused"), httpx.Response(200))
    client = AsyncClient(use_tor=False, transport=mock)

    with pytest.raises(httpx.ConnectError):
        run(client.get_once(URL))
    assert len(mock.seen) == 1  # type: ignore[attr-defined]
    run(client.aclose())


def test_the_timeout_is_the_bazos_one_and_a_request_can_override_it():
    connect, read = BAZOS_REQUEST_TIMEOUT
    client = AsyncClient(use_tor=False, transport=serving(httpx.Response(200)))

    assert client._client.timeout == httpx.Timeout(connect=connect, read=read, write=read, pool=read)
    run(client.aclose())


def test_a_request_can_override_the_clients_timeout_and_the_default_is_used_otherwise():
    timeouts = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200)

    client = AsyncClient(use_tor=False, transport=httpx.MockTransport(handler))

    run(client.get(URL))
    run(client.get(URL, timeout=30))

    connect, read = BAZOS_REQUEST_TIMEOUT
    assert timeouts[0] == {"connect": connect, "read": read, "write": read, "pool": read}
    assert timeouts[1] == {"connect": 30, "read": 30, "write": 30, "pool": 30}
    run(client.aclose())


# ---------------------------------------------------------------------------
# The proxy and the User-Agent
# ---------------------------------------------------------------------------

def test_a_tor_client_proxies_through_a_credential_of_its_own():
    first, second = AsyncClient(use_tor=True), AsyncClient(use_tor=True)

    pattern = rf"{ASYNC_SOCKS_SCHEME}://[0-9a-f]{{16}}:x@{re.escape(settings.TOR_PROXY_IP)}:9050"
    assert re.fullmatch(pattern, first.proxy_url or "")
    assert first.proxy_url != second.proxy_url
    run(first.aclose())
    run(second.aclose())


def test_a_client_without_tor_has_no_proxy_and_no_circuit():
    client = AsyncClient(use_tor=False)

    assert client.proxy_url is None and client.circuit_id == ""
    run(client.aclose())


def test_the_user_agent_sent_is_never_a_phone_or_a_tablet():
    agents = set()

    def handler(request: httpx.Request) -> httpx.Response:
        agents.add(request.headers["user-agent"])
        return httpx.Response(200)

    mock = httpx.MockTransport(handler)
    for _ in range(300):
        client = AsyncClient(use_tor=False, transport=mock)
        run(client.get(URL))
        run(client.aclose())

    assert len(agents) > 5, "the pool is being drawn from, not one fixed agent"
    assert not [ua for ua in agents if any(marker in ua for marker in MOBILE_UA_MARKERS)]
    assert not [ua for ua in agents if ua.startswith("python-httpx")]


# ---------------------------------------------------------------------------
# rotate and with_rotation
# ---------------------------------------------------------------------------

def test_a_403_then_a_200_rotates_once_and_closes_the_first_inner_client():
    mock = serving(blocked(), httpx.Response(200, text="through"))
    client = AsyncClient(use_tor=True, transport=mock)
    first_inner, first_circuit = client._client, client.circuit_id

    response = run(with_rotation(client, fetch_or_raise_blocked, what="query x"))

    assert response.text == "through"
    assert first_inner.is_closed
    assert client._client is not first_inner and not client._client.is_closed
    assert client.circuit_id != first_circuit
    run(client.aclose())


def test_eight_blocks_raise_all_circuits_blocked_and_rotate_every_time():
    mock = serving(*[blocked() for _ in range(MAX_BLACKLIST_RETRIES + 2)])
    client = AsyncClient(use_tor=True, transport=mock)
    circuits = {client.circuit_id}
    rotated = []

    original = client.rotate

    async def counting_rotate() -> bool:
        result = await original()
        circuits.add(client.circuit_id)
        rotated.append(result)
        return result

    with patch.object(client, "rotate", counting_rotate):
        with pytest.raises(AllCircuitsBlocked, match=f"blocked on all {MAX_BLACKLIST_RETRIES} circuits"):
            run(with_rotation(client, fetch_or_raise_blocked, what="query x"))

    assert len(mock.seen) == MAX_BLACKLIST_RETRIES  # type: ignore[attr-defined]
    assert rotated == [True] * MAX_BLACKLIST_RETRIES
    assert len(circuits) == MAX_BLACKLIST_RETRIES + 1, "every rotation drew a credential not seen before"
    run(client.aclose())


def test_the_attempt_budget_can_be_lowered():
    mock = serving(*[blocked() for _ in range(5)])
    client = AsyncClient(use_tor=True, transport=mock)

    with pytest.raises(AllCircuitsBlocked, match="blocked on all 3 circuits"):
        run(with_rotation(client, fetch_or_raise_blocked, what="query x", attempts=3))

    assert len(mock.seen) == 3  # type: ignore[attr-defined]
    run(client.aclose())


def test_without_tor_the_first_block_ends_it_because_there_is_no_other_egress():
    mock = serving(blocked(), httpx.Response(200))
    client = AsyncClient(use_tor=False, transport=mock)

    assert run(client.rotate()) is False
    with pytest.raises(AllCircuitsBlocked, match="no other egress"):
        run(with_rotation(client, fetch_or_raise_blocked, what="query x"))

    assert len(mock.seen) == 1  # type: ignore[attr-defined]
    run(client.aclose())


def test_an_error_that_is_not_a_block_propagates_and_does_not_rotate():
    class Boom(RuntimeError):
        pass

    async def operation(_client: AsyncClient):
        raise Boom("not a block")

    client = AsyncClient(use_tor=True, transport=serving())
    circuit = client.circuit_id

    with pytest.raises(Boom):
        run(with_rotation(client, operation, what="query x"))

    assert client.circuit_id == circuit
    run(client.aclose())


def test_the_operation_is_handed_the_client_so_a_retry_never_reuses_a_rejected_one():
    """`rotate` swaps the inner client; an operation that closed over it would retry on the
    circuit that was just rejected."""
    inner_clients = []
    mock = serving(blocked(), httpx.Response(200))
    client = AsyncClient(use_tor=True, transport=mock)

    async def operation(c: AsyncClient):
        inner_clients.append(c._client)
        return await fetch_or_raise_blocked(c)

    run(with_rotation(client, operation, what="query x"))

    assert len(inner_clients) == 2 and inner_clients[0] is not inner_clients[1]
    run(client.aclose())


# ---------------------------------------------------------------------------
# Pacer
# ---------------------------------------------------------------------------

def test_the_pacer_sleeps_for_a_draw_from_the_bounds_it_is_given():
    slept: list[float] = []
    drawn: list[tuple[float, float]] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    def fake_uniform(low: float, high: float) -> float:
        drawn.append((low, high))
        return (low + high) / 2

    pacer = Pacer(sleep=fake_sleep, uniform=fake_uniform)

    run(pacer.wait((2, 5)))
    run(pacer.wait((1.0, 3.0)))

    assert drawn == [(2, 5), (1.0, 3.0)]
    assert slept == [3.5, 2.0]


def test_the_default_pacer_really_sleeps():
    run(Pacer().wait((0.0, 0.001)))
