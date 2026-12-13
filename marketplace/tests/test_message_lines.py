"""`register_message_line`: other apps add a notification line without `marketplace` importing them."""
import pytest

from marketplace import models as marketplace_models
from marketplace.models import register_message_line


@pytest.fixture
def no_lines(monkeypatch):
    """An empty registry, so these tests do not depend on which apps are installed."""
    lines: list = []
    monkeypatch.setattr(marketplace_models, "MESSAGE_LINES", lines)
    return lines


@pytest.fixture
def ad(query, make_ad):
    ad = make_ad(query, 1)
    ad.save()
    return ad


@pytest.mark.django_db
def test_a_registered_line_is_appended_after_the_built_in_ones(no_lines, ad):
    before = ad.message
    register_message_line(lambda a: f"extra for {a.external_id}")

    assert ad.message == before + "\nextra for 1"


@pytest.mark.django_db
def test_an_empty_line_adds_nothing(no_lines, ad):
    """The common case - an ad the provider has no opinion on - must leave the message
    byte-identical, which is what keeps test_pipeline_e2e's golden messages stable."""
    before = ad.message
    register_message_line(lambda a: "")

    assert ad.message == before


@pytest.mark.django_db
def test_a_provider_that_raises_is_left_out_and_logged(no_lines, ad, monkeypatch):
    # The `marketplace` logger does not propagate (console + DB handlers), so caplog cannot
    # see it; record the call instead.
    logged = []
    monkeypatch.setattr(marketplace_models.logger, "exception", lambda msg, *args: logged.append(msg % args))

    def broken(a):
        raise ValueError("boom")

    before = ad.message
    register_message_line(broken)
    register_message_line(lambda a: "still here")

    assert ad.message == before + "\nstill here"
    assert len(logged) == 1 and "broken" in logged[0]


def test_registering_twice_keeps_one(no_lines):
    def line(a):
        return "x"

    register_message_line(line)
    register_message_line(line)
    assert no_lines == [line]
