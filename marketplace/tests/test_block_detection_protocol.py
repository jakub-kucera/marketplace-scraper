"""`MarketplaceBlockedError.from_response` reads one attribute, `.text`, so it accepts anything
that has one. The async transport hands it an httpx response rather than a `requests.Response`;
annotating the parameter as the latter would make every such call a type error that works at
runtime, which is the kind of mismatch that gets silenced with a cast.

Nothing here can fail on the old code: the behaviour was always duck-typed and only the annotation
changes. mypy's `arg-type` check is switched off for test modules, so the annotation itself is
checked by `mypy .` over the callers (`geo.py`, both Bazos scrapers) rather than by these tests.
"""
import requests

from marketplace.exceptions import HasText, MarketplaceBlockedError

HTML_BODY = "<H1>Forbidden</H1>You don't have permission to access this server. IP: 91.203.4.17"
JSON_BODY = '{"error_code":"403","message":"You don\'t have permission to access this server. IP: 2001:db8::7"}'


class _TextOnly:
    """The least a response can be: no status, no headers, no url."""

    def __init__(self, text: str) -> None:
        self.text = text


def _blocked_by(response: HasText) -> MarketplaceBlockedError:
    return MarketplaceBlockedError.from_response(response)


def _requests_response(body: str) -> requests.Response:
    response = requests.Response()
    response.status_code = 403
    response.encoding = "utf-8"
    response._content = body.encode("utf-8")
    return response


def test_from_response_accepts_an_object_with_only_text() -> None:
    assert _blocked_by(_TextOnly(HTML_BODY)).exit_ip == "91.203.4.17"


def test_from_response_reads_the_api_body_shape_from_a_text_only_object() -> None:
    assert _blocked_by(_TextOnly(JSON_BODY)).exit_ip == "2001:db8::7"


def test_a_body_that_names_no_ip_leaves_the_exit_ip_empty() -> None:
    assert _blocked_by(_TextOnly("<H1>Forbidden</H1>")).exit_ip == ""


def test_a_requests_response_still_satisfies_the_protocol() -> None:
    """The property `Response.text` has to count as `text: str`, or every existing caller breaks."""
    assert _blocked_by(_requests_response(HTML_BODY)).exit_ip == "91.203.4.17"
