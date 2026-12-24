---
title: Async Scraper Loop
status: proposal
updated: 2026-12-21
verified: 2026-12-21
---

# Async Scraper Loop

> **Nothing here has been built yet.** This records the proposed shape and the order of work, so
> each step can be reviewed against a plan rather than on its own. It supersedes
> [`JOB_QUEUE.md`](JOB_QUEUE.md) §6 Phase 4, which went the opposite way (see §1).

## 1. What and why

`ScrapeRunner` walks every enabled query of every marketplace one after another, then sleeps. A
slow query, or one that has to retry on a new circuit, delays every query behind it, including
those on unrelated sites. Inside a query, fetching and saving alternate in one loop, so a database
write also holds up the next request.

The proposal is asyncio inside the scraper process only: one task per site, an async fetcher, and
one database writer. The filter, the sender and the django-q2 job cluster are unchanged, and
`AdDelivery.status` stays the hand-off between stages.

**Expect a modest gain.** Most of the delay between a listing appearing and a notification is the
sleep between passes, not the pass. What changes is that sites stop waiting for each other and can
later run on their own schedules, which the single global interval does not allow today. A query's
own walk stays sequential, because the dedup rule depends on the order of the pages. That, and the
small gain, is why [`BACKLOG_IDEAS.md`](../backlog/BACKLOG_IDEAS.md) §2 advised against retrofitting
async onto the HTML scraper. This proposal is about decoupling the sites, not parallelising a walk.

**Against `JOB_QUEUE.md` §6 Phase 4**, which would make each query's scrape a django-q job: that
puts fetching behind the cluster's single worker, and raising the worker count first means
guarding two chunked jobs that write without a lock (see the `Q_CLUSTER` bullet in
[`CLAUDE.md`](../../CLAUDE.md)). A separate process with its own loop leaves the cluster alone.

## 2. Design

**Transport.**
- httpx `AsyncClient` with SOCKS for the sites that go through Tor, one Tor credential per site
  task, drawn and rotated as the synchronous path does it (a fresh credential is a fresh circuit;
  see IP rotation in `CLAUDE.md`).
- Rotation is an async retry. The operation is handed the client rather than closing over it, the
  rule `with_rotation` in `marketplace/scraping/session.py` already follows; the old client is
  closed on rotation, and `AllCircuitsBlocked` is raised once the budget is spent.
- Host names must resolve through Tor, as `socks5h` does for `requests`. That has to be checked
  for httpx's SOCKS transport before anything relies on it.
- `requests_random_user_agent` patches `requests` only, so each httpx client sets a desktop
  User-Agent itself, from the same filtered pool.
- Pacing stays as it is: the same jittered waits at the same points with the same constants, as
  `asyncio.sleep` through an injectable clock so tests run on a fake one.

**Fetch and write.**
- The fetcher is async. It fetches a page, reads once from the database for the page's ids,
  applies the three stop rules (the dedup streak, the first-run cap and the per-pass flood cap),
  fetches details and postcodes for the new ads, and puts write commands on a queue. The fetcher
  owns the stop rules: a queue in front of the existing walk would only stop at the end of the
  result set.
- One writer thread takes from a bounded `asyncio.Queue` and runs the existing ORM logic for `Ad`,
  `AdDelivery`, `PriceChange` and `QueryRun`. The bound is the backpressure, and every ORM write
  stays in this one place.

**Per site, per pass.** The zero-results canaries, the failure streaks, the end-of-pass digest, the
night slowdown, the egress leak check, the distance-filter centres, disabling generated queries and
the force-run button all need a decision about whether they are per site or shared. Force-run
changes shape: today the first sleeper to see the flag file deletes it, so with a task per site
only one would wake. `QueryRun` rows are written exactly as now, because the watchdog and the
Market page read them.

**Shutdown.** On SIGTERM, through `loop.add_signal_handler`, stop taking new queries, let the
writer drain the queue, close the clients and exit. That needs the handler and a grace period long
enough to drain. The init process PR 1 adds to every app container is for the processes that
install no handler: as PID 1 they would ignore SIGTERM and be killed when the grace period ran out.

## 3. Verification

- **Same rows.** The same recorded responses go through the existing walk and the new one, and the
  resulting `Ad`, `AdDelivery` and `PriceChange` rows must match.
- **Shadow run.** The async runner fetches and parses alongside the existing one but writes
  nothing, and logs the ad ids it parsed. A recall check then asks whether every ad the existing
  runner stored was also seen by the shadow within a pass or two. It cannot ask for identical new
  ads, since the two runs happen at different moments and listings appear in between.
- **A site at a time.** `ASYNC_SCRAPER_SITES` names the marketplaces that run on the async runner,
  and the existing runner skips them. Switching, and rolling back, is a settings edit rather than a
  deploy. Cycle time per marketplace is read from the Market page before and after.
  **Redeploying a tag from before the async runner needs that rollback first:** empty the setting,
  then `docker compose rm -sf marketplace_scraper_async`. The older compose file does not know the
  service, so `docker compose down` leaves it running, and the older `run_scraper` ignores the
  setting, so both would scrape the same marketplace.

## 4. Phases and PRs

| PR | What it is |
|---|---|
| 1. Groundwork | Compose fixes (one shared app block, an init process), the stale single-worker explanation corrected, and this proposal. |
| 2. Sync refactor | Parsers split from HTTP, and the walk's stop rules and writes pulled out as reusable pieces. No behaviour change; existing tests pass unedited. |
| 3. Async core | The httpx transport, async site adapters, the async walk and writer, and the same-rows test. Nothing calls it yet. |
| 4. Async runner | `run_scraper_async`, `ASYNC_SCRAPER_SITES`, shadow mode and its comparison command, and the compose service. |
| 5. Removal | After the cutover and once Vinted's place is decided, the old walk and the switch setting are deleted, and `run_scraper` runs the async loop. |

The refactors in PR 2 deploy and run on the existing path before any async code is merged. Per-site
schedules come after PR 5, measured against the cycle times recorded before the switch.

## 5. Not in scope

- **A message broker.** The ads in transit would live in the broker rather than in Postgres, where
  the delivery status column already is the queue.
- **Moving the django-q jobs into the async process.** They keep the admin actions that queue
  them, the Run-a-job page and the Success/Failure history.
- **Vinted.** It has its own client and does not go through Tor, so it stays on the existing
  runner for now. Removing that runner (PR 5) waits for a decision: port Vinted once it can be
  reached, run its synchronous client in a thread on the async runner, or disable its queries.
