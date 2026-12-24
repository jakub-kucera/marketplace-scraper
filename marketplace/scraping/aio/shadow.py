"""Shadow mode: run the async walk beside the live runner, write nothing, and see what it would have found.

A shadow walk fetches the listing pages and reads the database for the stop rules, so it stops where
the live runner's data says to; its writer discards every command. What it keeps is one JSON line per
site, query and pass: the external ids it parsed, in order. `compare_shadow` then asks, for every ad
the live runner stored, whether the shadow also saw it, which is the only fair test of "does the new
path find everything the old one does" that does not need the two to run at the same instant.

The question is recall, not equality: the shadow's "is it known?" check reads rows the live runner
has just written, and listings appear between the two runs, so the same new ads are not expected.
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from marketplace.const import API_PAGE_SIZE, PAGE_SIZE, SBAZAR_PAGE_SIZE
from marketplace.models import AdDelivery, AdStatus, QueryRun

logger = logging.getLogger(__name__)

#: How many shadow passes after an ad was stored are allowed to find it before it counts as missed.
PASSES_TO_FIND = 2
SITE_PAGE_SIZE = {"bazos": PAGE_SIZE, "bazos_api": API_PAGE_SIZE, "sbazar": SBAZAR_PAGE_SIZE}


class NullWriter:
    """What a shadow walk writes to: commands are accepted and dropped, so nothing is written."""

    async def __aenter__(self) -> "NullWriter":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def submit(self, command: Any) -> None:
        return None

    async def flush(self, tracker: Any) -> None:
        return None

    def pop_max_depth(self) -> int:
        return 0


class ShadowRecorder:
    """Appends one JSON line per completed query walk to the shadow log."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    async def record(self, site: str, query_id: int, pass_started_at: datetime, external_ids: list[int]) -> None:
        line = json.dumps({
            "site": site,
            "query_id": query_id,
            "pass_started_at": pass_started_at.isoformat(),
            "external_ids": external_ids,
        })
        await asyncio.to_thread(self._append, line)

    def _append(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")


@dataclass(frozen=True)
class ShadowPass:
    site: str
    query_id: int
    started_at: datetime
    external_ids: frozenset[int]


def read_shadow_log(path: str | Path) -> list[ShadowPass]:
    """Every line of the log; a line that is not valid JSON (a write cut short) is skipped, not fatal."""
    passes: list[ShadowPass] = []
    log = Path(path)
    if not log.exists():
        return passes
    for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            passes.append(ShadowPass(
                site=raw["site"],
                query_id=int(raw["query_id"]),
                started_at=parse_moment(raw["pass_started_at"]),
                external_ids=frozenset(int(i) for i in raw["external_ids"]),
            ))
        except (ValueError, KeyError, TypeError):
            logger.warning("Skipping line %d of %s: not a shadow record", number, log)
    return passes


def parse_moment(text: str) -> datetime:
    """An ISO datetime; one with no zone is read as UTC, which is what the log is written in."""
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Miss:
    site: str
    query_id: int
    external_id: int
    stored_at: datetime
    passes_checked: tuple[datetime, ...]


@dataclass
class QueryRecall:
    site: str
    query_id: int
    hits: int = 0
    pending: int = 0
    out_of_reach: int = 0
    misses: list[Miss] = field(default_factory=list)

    @property
    def judged(self) -> int:
        return self.hits + len(self.misses)

    @property
    def recall(self) -> float | None:
        return self.hits / self.judged if self.judged else None


def _out_of_reach(
    created: datetime, shadow: ShadowPass, stored_at: list[datetime], live_runs: list[tuple[datetime, datetime]]
) -> bool:
    """Whether at least a page of newer ads sat above this one when `shadow` read the listing.

    Sites list newest first and the live walk stores in that order, so what is newer is what the
    same live pass stored before this ad, plus everything later passes stored. A full page is the
    floor however little the shadow read, or a parser dropping rows would excuse its own misses.
    """
    run = next(((start, end) for start, end in live_runs if start <= created <= end), None)
    if run is None:
        return False
    start, end = run
    above = sum(1 for moment in stored_at if start <= moment < created or end < moment < shadow.started_at)
    return above >= max(len(shadow.external_ids), SITE_PAGE_SIZE[shadow.site])


def compare(passes: list[ShadowPass], since: datetime, site: str | None = None) -> list[QueryRecall]:
    """Per query in the log: of the ads the live runner stored since `since`, how many the shadow saw.

    An ad counts as seen if its id is in that query's shadow lines for either of the next
    `PASSES_TO_FIND` passes that started after it was stored, or for any pass before that. With fewer
    later passes than that and no sighting, it is *pending*, not missed: the shadow has not had its
    chances. One that sat below the page those passes stopped on is *out of reach*: the live runner
    had already stored the ads above it, so the shadow met a known ad and rightly stopped.
    Deliveries from a first run (SUPPRESSED with no reason) are left out, since the shadow walk
    stops where the live one has already been and cannot be expected to re-see a whole catalog.
    """
    by_query: dict[int, list[ShadowPass]] = {}
    for shadow_pass in passes:
        if site is None or shadow_pass.site == site:
            by_query.setdefault(shadow_pass.query_id, []).append(shadow_pass)
    for lines in by_query.values():
        lines.sort(key=lambda p: p.started_at)

    deliveries = (
        AdDelivery.objects.filter(query_id__in=by_query, created__gte=since)
        .exclude(status=AdStatus.SUPPRESSED, filter_reason__isnull=True)
        .select_related("ad")
        .order_by("query_id", "created", "pk")
    )
    stored_at: dict[int, list[datetime]] = {}
    for query_id, created in (
        AdDelivery.objects.filter(query_id__in=by_query).order_by("created").values_list("query_id", "created")
    ):
        stored_at.setdefault(query_id, []).append(created)
    live_runs: dict[int, list[tuple[datetime, datetime]]] = {}
    for query_id, start, end in (
        QueryRun.objects.filter(query_id__in=by_query, run_end__gte=since).values_list("query_id", "run_start", "run_end")
    ):
        if end is not None:
            live_runs.setdefault(query_id, []).append((start, end))

    reports = {query_id: QueryRecall(site=lines[0].site, query_id=query_id) for query_id, lines in by_query.items()}
    for delivery in deliveries:
        report = reports[delivery.query_id]
        lines = by_query[delivery.query_id]
        later = [p for p in lines if p.started_at >= delivery.created][:PASSES_TO_FIND]
        if any(delivery.ad.external_id in p.external_ids for p in lines if p.started_at < delivery.created or p in later):
            report.hits += 1
        elif len(later) < PASSES_TO_FIND:
            report.pending += 1
        elif all(
            _out_of_reach(delivery.created, p, stored_at[delivery.query_id], live_runs.get(delivery.query_id, []))
            for p in later
        ):
            report.out_of_reach += 1
        else:
            report.misses.append(Miss(
                site=report.site, query_id=delivery.query_id, external_id=delivery.ad.external_id,
                stored_at=delivery.created, passes_checked=tuple(p.started_at for p in later),
            ))
    return sorted(reports.values(), key=lambda r: (r.site, r.query_id))


def format_report(reports: list[QueryRecall], since: datetime, labels: dict[int, str], path: str | Path, passes: int) -> str:
    lines = [f"Shadow recall since {since.isoformat()} ({path}, {passes} shadow query passes)", ""]
    sites = sorted({r.site for r in reports})
    for site in sites:
        mine = [r for r in reports if r.site == site]
        hits, misses = sum(r.hits for r in mine), sum(len(r.misses) for r in mine)
        pending = sum(r.pending for r in mine)
        out_of_reach = sum(r.out_of_reach for r in mine)
        lines.append(
            f"{site:10s} recall {_percent(hits, hits + misses)}   {hits} seen, {misses} missed, {pending} pending, "
            f"{out_of_reach} out of reach"
        )
        for report in mine:
            label = labels.get(report.query_id, "")
            lines.append(
                f"  query {report.query_id:<5d} {_percent(report.hits, report.judged):>6s}   {report.hits} seen, "
                f"{len(report.misses)} missed, {report.pending} pending, {report.out_of_reach} out of reach   {label}"
            )
    if not reports:
        lines.append("No shadow passes match.")
    misses_all = [miss for report in reports for miss in report.misses]
    if misses_all:
        lines += ["", f"Missed: stored by the live runner, absent from the next {PASSES_TO_FIND} shadow passes"]
        for miss in misses_all:
            checked = ", ".join(p.strftime("%H:%M:%S") for p in miss.passes_checked)
            lines.append(
                f"  {miss.site} query {miss.query_id} ad {miss.external_id}, stored {miss.stored_at.isoformat()}; "
                f"passes at {checked}"
            )
    return "\n".join(lines)


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"
