"""`register_digest_section`: other apps add a section to the daily digest without `marketplace`
importing them."""
import pytest

from marketplace.digest import collect as collect_module
from marketplace.digest.collect import DigestSection, collect, register_digest_section
from marketplace.digest.render import render


@pytest.fixture
def no_sections(monkeypatch):
    """An empty registry, so these tests do not depend on which apps are installed."""
    sections: list = []
    monkeypatch.setattr(collect_module, "SECTION_COLLECTORS", sections)
    return sections


def _titles(embeds):
    return [e["title"] for e in embeds]


@pytest.mark.django_db
def test_a_contributed_section_is_rendered_last(no_sections):
    register_digest_section(lambda since, now: DigestSection("From an app", ["line one", "line two"]))

    embeds = render(collect(), charts=False)

    assert embeds[-1]["title"] == "From an app"
    assert embeds[-1]["description"] == "line one\nline two"


@pytest.mark.django_db
def test_a_collector_with_nothing_to_say_adds_no_section(no_sections):
    """Absent when empty, like every other optional section: one that reliably says
    "nothing" is one you stop reading."""
    baseline = _titles(render(collect(), charts=False))
    register_digest_section(lambda since, now: None)
    register_digest_section(lambda since, now: DigestSection("Empty", []))

    assert _titles(render(collect(), charts=False)) == baseline


@pytest.mark.django_db
def test_a_collector_that_raises_is_left_out_and_the_digest_still_goes(no_sections, monkeypatch):
    logged = []
    monkeypatch.setattr(collect_module.logger, "exception", lambda msg, *args: logged.append(msg % args))

    def broken(since, now):
        raise ValueError("boom")

    register_digest_section(broken)
    register_digest_section(lambda since, now: DigestSection("Still here", ["x"]))

    assert _titles(render(collect(), charts=False))[-1] == "Still here"
    assert len(logged) == 1 and "broken" in logged[0]


@pytest.mark.django_db
def test_the_collector_is_given_the_digest_window(no_sections):
    seen: dict = {}

    def spy(since, now):
        seen.update(since=since, now=now)

    register_digest_section(spy)
    data = collect()

    assert seen["now"] - seen["since"] == collect_module.timedelta(hours=data.window_hours)


def test_registering_twice_keeps_one(no_sections):
    def section(since, now):
        return None

    register_digest_section(section)
    register_digest_section(section)
    assert no_sections == [section]
