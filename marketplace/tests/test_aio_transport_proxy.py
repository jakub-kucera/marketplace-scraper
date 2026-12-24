"""The async client against a real SOCKS socket that misbehaves.

`test_aio_transport.py` injects a transport, which takes the proxy out of the picture. What Tor does
between accepting a connection and having a circuit ready only shows up through a socket.
"""
import asyncio
import socket
import threading
import time
from unittest.mock import patch

import httpx
import pytest

from marketplace.const import MAX_ATTEMPTS
from marketplace.scraping.aio import transport
from marketplace.scraping.aio.transport import AsyncClient
from marketplace.tests.aio_support import run

URL = "http://example.invalid/"
CONNECT, READ = 0.2, 0.6


class FakeTor:
    """A SOCKS5 server that takes the credential and then does what `mode` says."""

    def __init__(self, mode: str):
        self.mode = mode
        self.connections: list[socket.socket] = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            self.connections.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.recv(4096)
            if self.mode == "closes before the greeting":
                return conn.close()
            conn.sendall(b"\x05\x02")
            conn.recv(4096)
            conn.sendall(b"\x01\x00")
            conn.recv(4096)
            if self.mode == "closes instead of a circuit":
                return conn.close()
            if self.mode == "never builds the circuit":
                return
            if self.mode == "has no route":
                conn.sendall(b"\x05\x04\x00\x01" + bytes(6))
                return conn.close()
            conn.sendall(b"\x05\x00\x00\x01" + bytes(6))
            conn.recv(4096)
            if self.mode == "answers slower than the connect budget":
                time.sleep(CONNECT * 2)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        except OSError:
            pass

    def close(self) -> None:
        for sock in (self._server, *self.connections):
            sock.close()


@pytest.fixture
def client_through(request):
    tor = FakeTor(request.param)
    with patch.object(transport, "BAZOS_REQUEST_TIMEOUT", (CONNECT, READ)), \
            patch.object(AsyncClient, "proxy_url", f"socks5h://id:x@127.0.0.1:{tor.port}"):
        yield AsyncClient(use_tor=True), tor
    tor.close()


async def bounded(awaitable):
    """Fails instead of hanging the suite when nothing in the client gives up."""
    return await asyncio.wait_for(awaitable, timeout=5)


@pytest.mark.parametrize("client_through", [
    "closes before the greeting", "closes instead of a circuit", "never builds the circuit", "has no route",
], indirect=True)
def test_a_circuit_that_never_comes_up_is_retried_and_given_up_on(client_through):
    client, tor = client_through

    assert run(bounded(client.get(URL))) is None
    assert len(tor.connections) == MAX_ATTEMPTS


@pytest.mark.parametrize("client_through, error", [
    ("never builds the circuit", httpx.ConnectTimeout),
    ("closes instead of a circuit", httpx.ProxyError),
], indirect=["client_through"])
def test_a_single_attempt_raises_the_httpx_error_its_callers_catch(client_through, error):
    client, _ = client_through

    with pytest.raises(error):
        run(bounded(client.get_once(URL)))


@pytest.mark.parametrize("client_through", ["never builds the circuit"], indirect=True)
def test_a_request_with_its_own_timeout_is_bounded_by_that_one(client_through):
    client, _ = client_through
    began = time.monotonic()

    with pytest.raises(httpx.ConnectTimeout):
        run(bounded(client.get_once(URL, timeout=CONNECT * 4)))

    assert time.monotonic() - began >= CONNECT * 4


@pytest.mark.parametrize("client_through", ["answers slower than the connect budget"], indirect=True)
def test_the_connect_budget_does_not_cut_off_a_slow_answer(client_through):
    client, tor = client_through

    response = run(bounded(client.get(URL)))

    assert response is not None and response.text == "ok"
    assert len(tor.connections) == 1
