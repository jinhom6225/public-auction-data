"""Which real-transaction months to fetch today, within the daily caps (plan D17, D29 ②).

Pairs = (API, sgg) that have at least one item today. Order:
  1. refresh: current and previous month of every pair (always, even
     past the backfill deadline), pairs with more items first;
  2. backfill: months of the 12-month window not yet cached, pairs with
     more items first, recent months first. Months 2-11 back that are
     cached are never fetched again (late cancellations are accepted, D17).
Progress persists through the cache itself (a cached month is done) plus
`cache/backfill_state.json` (counts per API, for the log and the runbook).

A month whose call fails (after one retry, rtms_client) keeps yesterday's
file; more than 10% failed months in a run, or more than half of one
API's, fails the run (D29 ②). An API that reaches our daily cap or the
provider's daily limit (code 22 / HTTP 429) stops for today and is not
counted as failed; an auth error (codes 30-32) stops it and counts as
failed. Each attempt, retries included, spends one call of the API's
budget. A15: a "down" month (provider outage, rtms_client) is provisional;
an API whose first min(RTMS_DOWN_AFTER, its tasks) months are all down,
with nothing fetched or failed, is down for the day (`blocked: "down"`):
it keeps yesterday's months and counts neither as failed nor as attempted,
so the run still publishes. Otherwise its down months are ordinary
failures. A pair whose items are gone keeps its cached months for 14 days
(`pairsLastSeen`), so a briefly missing item does not cost a backfill.
"""

from __future__ import annotations

import datetime
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Callable, Iterable, Mapping

from collector.budget import Budget
from collector.config import (
    PAIR_RETENTION_DAYS, RTMS_APIS, RTMS_DOWN_AFTER, RTMS_MAX_FAILURE_SHARE, SCHEMA_VERSION,
)
from collector.rtms_cache import Month, Slot
from collector.rtms_client import MonthResult

Pair = tuple[str, str]   # (api, lawd)


@dataclass(frozen=True)
class Task:
    api: str
    lawd: str
    ym: str
    refresh: bool


@dataclass(frozen=True)
class ApiStats:
    fetched: int = 0
    failed: int = 0
    deferred: int = 0
    blocked: str | None = None     # "cap" | "quota" | "auth" | "down"
    code: str | None = None        # most common result code of the failed (or down) months (A16)
    down: int = 0                  # months of a declared-down API (A15)


@dataclass(frozen=True)
class Outcome:
    cache: Mapping[Slot, Month]
    budget: Budget
    stats: Mapping[str, ApiStats]
    errors: tuple[str, ...]


Fetch = Callable[[Task, Budget], MonthResult]


def pairs_of(items: Iterable) -> dict[Pair, int]:
    """(api, sgg) -> number of items; items without an RTMS API are skipped."""
    counts: dict[Pair, int] = {}
    for item in items:
        if item.rtms:
            pair = (item.rtms, item.record["sgg"])
            counts[pair] = counts.get(pair, 0) + 1
    return counts


def _ordered(pairs: Mapping[Pair, int]) -> list[Pair]:
    return sorted(pairs, key=lambda pair: (-pairs[pair], pair[1], pair[0]))


def plan(pairs: Mapping[Pair, int], months: tuple[str, ...], cached: set[Slot],
         selectable: Callable[[str], bool] = lambda code: True) -> tuple[Task, ...]:
    """Tasks in priority order; months[0] is the current month."""
    bad = [lawd for _, lawd in pairs if not selectable(lawd)]
    if bad:
        raise ValueError("real-transaction pairs must use current, selectable codes")
    order = _ordered(pairs)
    refresh = [Task(api, lawd, ym, True) for api, lawd in order for ym in months[:2]]
    missing = [Task(api, lawd, ym, False) for api, lawd in order for ym in months[2:]
               if (api, lawd, ym) not in cached]
    return tuple(refresh + missing)


@dataclass(frozen=True)
class Deadlines:
    """Clock values: backfill starts no new month after [backfill]; nothing is fetched after [stage]."""

    backfill: float
    stage: float


@dataclass(frozen=True)
class _ApiRun:
    months: Mapping[Slot, Month]
    used: int
    stats: ApiStats
    errors: tuple[str, ...]


class _Shared:
    """Cancel flag and failure count shared by the API threads (review HIGH-1)."""

    def __init__(self, cancel: threading.Event, planned: int) -> None:
        self.cancel = cancel
        self._limit = planned * RTMS_MAX_FAILURE_SHARE
        self._failed = 0
        self._lock = threading.Lock()

    def failed(self) -> None:
        with self._lock:
            self._failed += 1
            if self._failed > self._limit + 1e-9:   # the run fails anyway: stop spending calls
                self.cancel.set()


def _skip(task: Task, clock: Callable[[], float], deadlines: Deadlines, shared: _Shared) -> bool:
    if shared.cancel.is_set():
        return True
    now = clock()
    return now > deadlines.stage or (not task.refresh and now > deadlines.backfill)


@dataclass(frozen=True)
class _Down:
    """A15: one API's provisional down months, until it is declared down or they become failures."""

    needed: int                               # min(RTMS_DOWN_AFTER, the API's tasks today)
    codes: tuple[str | None, ...] = ()
    settled: bool = False                     # fetched or failed otherwise: down months are failures

    @property
    def declared(self) -> bool:
        return not self.settled and len(self.codes) >= self.needed


def _settle(stats: ApiStats, down: _Down, codes: tuple[str | None, ...],
            shared: _Shared) -> tuple[ApiStats, _Down, tuple[str | None, ...]]:
    """A15: the provisional down months become ordinary failures; later ones count as failures at once."""
    for _ in down.codes:
        shared.failed()
    return replace(stats, failed=stats.failed + len(down.codes)), _Down(down.needed, settled=True), codes + down.codes


def _error_line(task: Task, result: MonthResult) -> str:
    return f"{task.api} {task.lawd} {task.ym}: {result.error}"


def _run_api(tasks: list[Task], fetch: Fetch, budget: Budget, today: str, clock: Callable[[], float],
             deadlines: Deadlines, shared: _Shared) -> _ApiRun:
    """One API's tasks, in order, sequentially (its budget is only touched here)."""
    months: dict[Slot, Month] = {}
    stats, errors, codes, down = ApiStats(), [], (), _Down(min(RTMS_DOWN_AFTER, len(tasks)))
    try:
        for task in tasks:
            if stats.blocked:
                break
            if _skip(task, clock, deadlines, shared):
                stats = replace(stats, deferred=stats.deferred + 1)
                continue
            result = fetch(task, budget)
            budget = result.budget
            if result.status == "down" and not down.settled:     # provisional: not failed, not counted
                errors.append(_error_line(task, result))
                down = replace(down, codes=down.codes + (result.code,))
                stats = replace(stats, blocked="down", down=len(down.codes)) if down.declared else stats
                continue
            if not down.settled:
                stats, down, codes = _settle(stats, down, codes, shared)
            if result.status == "ok":
                months[(task.api, task.lawd, task.ym)] = Month(task.api, task.lawd, task.ym, today, result.rows)
                stats = replace(stats, fetched=stats.fetched + 1)
                continue
            if result.status in ("failed", "auth", "down"):
                stats = replace(stats, failed=stats.failed + 1)
                errors.append(_error_line(task, result))
                codes += (result.code,)
                shared.failed()
            if result.status not in ("failed", "down"):
                stats = replace(stats, blocked={"capped": "cap"}.get(result.status, result.status))
        if not down.settled and stats.blocked != "down":       # left undeclared (cancel, deadline, quota, cap)
            stats, down, codes = _settle(stats, down, codes, shared)
    except BaseException:
        shared.cancel.set()     # a collector bug in one thread stops the others
        raise
    api = tasks[0].api if tasks else ""
    stats = replace(stats, code=_most_common(down.codes if stats.blocked == "down" else codes))
    return _ApiRun(months, budget.used_of(api) if api else 0, stats, tuple(errors))


def _most_common(codes: tuple[str | None, ...]) -> str | None:
    """Most frequent code (None counts too); a tie goes to the code seen first."""
    return Counter(codes).most_common(1)[0][0] if codes else None


def run(tasks: Iterable[Task], fetch_for: Callable[[str], Fetch], cache: Mapping[Slot, Month], budget: Budget,
        today: str, clock: Callable[[], float], deadlines: Deadlines,
        cancel: threading.Event | None = None) -> Outcome:
    """Fetch [tasks]; each API runs in its own thread, in task order.

    MOLIT answers in about 1 s per call, so the seven APIs run side by side
    (each with its own client from [fetch_for], see RTMS_TPS); within an API
    the order and the budget stay sequential. Backfill tasks are skipped
    after `deadlines.backfill`, every task after `deadlines.stage` (yesterday's
    months stay, not counted as failed). All threads stop once failures pass
    10% of the planned months or a thread raises (the exception is re-raised).
    Returns the updated cache (never mutates [cache]).
    """
    tasks = list(tasks)
    by_api: dict[str, list[Task]] = {}
    for task in tasks:
        by_api.setdefault(task.api, []).append(task)
    shared = _Shared(cancel or threading.Event(), len(tasks))
    with ThreadPoolExecutor(max_workers=max(1, len(by_api))) as pool:
        futures = {api: pool.submit(_run_api, api_tasks, fetch_for(api), budget, today, clock, deadlines, shared)
                   for api, api_tasks in by_api.items()}
        results = {api: future.result() for api, future in futures.items()}
    updated = dict(cache)
    used = dict(budget.used)
    stats = {api: ApiStats() for api in RTMS_APIS}
    errors: list[str] = []
    for api in sorted(results, key=RTMS_APIS.index):
        result = results[api]
        updated.update(result.months)
        used[api] = result.used
        stats[api] = result.stats
        errors.extend(result.errors)
    merged = Budget(budget.date, MappingProxyType(used), budget.caps)
    return Outcome(MappingProxyType(updated), merged, MappingProxyType(stats), tuple(errors))


def _counted(outcome: Outcome) -> list[tuple[str, ApiStats]]:
    """APIs in RTMS_APIS order, without the declared-down ones (A15)."""
    return [(api, outcome.stats[api]) for api in RTMS_APIS if outcome.stats[api].blocked != "down"]


def failure_problem(outcome: Outcome) -> str | None:
    """D29 ②: more than half of one API's attempted months, or more than 10% of all, failed (down APIs left out)."""
    stats = _counted(outcome)
    for api, s in stats:
        if s.failed * 2 > s.failed + s.fetched:
            return f"real-transaction months failed — {api}: {s.failed} of {s.failed + s.fetched} (more than half)"
    failed = sum(s.failed for _, s in stats)
    attempted = failed + sum(s.fetched for _, s in stats)
    if attempted and failed > attempted * RTMS_MAX_FAILURE_SHARE + 1e-9:
        return f"real-transaction months failed: {failed} of {attempted} (more than 10%)"
    return None


def _with_code(text: str, code: str | None) -> str:
    return f"{text} (resultCode {code})" if code else text


def failure_summary(outcome: Outcome) -> str | None:
    """A16: short reason for the workflow, e.g. `rtms apt 27/27 failed (resultCode 04)`."""
    if failure_problem(outcome) is None:
        return None
    stats = _counted(outcome)
    over = [_with_code(f"{api} {s.failed}/{s.failed + s.fetched} failed", s.code)
            for api, s in stats if s.failed * 2 > s.failed + s.fetched]
    if over:
        return "rtms " + ", ".join(over)
    failed = sum(s.failed for _, s in stats)
    attempted = failed + sum(s.fetched for _, s in stats)
    parts = [_with_code(f"{api} {s.failed}", s.code) for api, s in stats if s.failed]
    return f"rtms {failed}/{attempted} failed in total (more than 10%): " + ", ".join(parts)


def api_counts(outcome: Outcome) -> str:
    """A16: every API in RTMS_APIS order (no `failed=`: the workflow sums those of the report lines)."""
    return ", ".join(f"{api} fetched {s.fetched} failed {s.failed} deferred {s.deferred} code {s.code or '-'}"
                     + (f" down {s.down}" if s.blocked == "down" else "")
                     for api, s in ((api, outcome.stats[api]) for api in RTMS_APIS))


def failure_errors(outcome: Outcome) -> tuple[str, ...]:
    """Error lines without those of declared-down APIs (A15: their months are not failures)."""
    down = {api for api, s in outcome.stats.items() if s.blocked == "down"}
    return tuple(error for error in outcome.errors if error.split(" ", 1)[0] not in down)


def report_errors(outcome: Outcome, limit: int = 5) -> tuple[str, ...]:
    """Error lines for the log: real failures first, then one line per declared-down API,
    so a down API's repeated lines cannot crowd a real failure out of the [limit]."""
    real = failure_errors(outcome)
    first_of_down: dict[str, str] = {}
    for error in outcome.errors:
        if error not in real:
            first_of_down.setdefault(error.split(" ", 1)[0], error)
    return (real + tuple(first_of_down.values()))[:limit]


def _pair_of(text: object) -> Pair | None:
    if not isinstance(text, str) or text.count("/") != 1:
        return None
    api, lawd = text.split("/")
    return (api, lawd) if api in RTMS_APIS and len(lawd) == 5 and lawd.isascii() and lawd.isdigit() else None


def last_seen(previous_state: object, pairs: Mapping[Pair, int], today: datetime.date) -> dict[Pair, str]:
    """Review MEDIUM-3: pair -> last day it had an item; gone pairs are kept PAIR_RETENTION_DAYS."""
    seen: dict[Pair, str] = {}
    old = previous_state.get("pairsLastSeen") if isinstance(previous_state, dict) else None
    for text, day in (old.items() if isinstance(old, dict) else ()):
        pair = _pair_of(text)
        try:
            date = datetime.date.fromisoformat(day) if isinstance(day, str) else None
        except ValueError:
            date = None
        if pair and date and 0 <= (today - date).days <= PAIR_RETENTION_DAYS:
            seen[pair] = date.isoformat()
    return {**seen, **{pair: today.isoformat() for pair in pairs}}


_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _previous_down_since(previous_state: object, api: str, today: datetime.date) -> datetime.date | None:
    """`downSince` of yesterday's entry if that entry was down (`blocked: "down"`) and the date is sane."""
    apis = previous_state.get("apis") if isinstance(previous_state, dict) else None
    entry = apis.get(api) if isinstance(apis, dict) else None
    text = entry.get("downSince") if isinstance(entry, dict) and entry.get("blocked") == "down" else None
    if not isinstance(text, str) or not _DATE.fullmatch(text):
        return None
    try:
        day = datetime.date.fromisoformat(text)
    except ValueError:
        return None
    return day if day <= today else None


def down_since(previous_state: object, api: str, stats: ApiStats, today: str) -> str | None:
    """A15: first day of the current outage while the API is down today, else None (cleared on recovery)."""
    if stats.blocked != "down":
        return None
    day = datetime.date.fromisoformat(today)
    return (_previous_down_since(previous_state, api, day) or day).isoformat()


def state(outcome: Outcome, pairs: Mapping[Pair, int], months: tuple[str, ...], today: str,
          seen: Mapping[Pair, str], previous_state: object = None) -> dict:
    """`cache/backfill_state.json`; [previous_state] is yesterday's (untrusted) copy of it."""
    apis = {}
    for api in RTMS_APIS:
        lawds = {lawd for pair_api, lawd in pairs if pair_api == api}
        cached = sum(1 for slot in outcome.cache if slot[0] == api and slot[1] in lawds and slot[2] in months)
        s = outcome.stats[api]
        apis[api] = {"pairs": len(lawds), "months": len(lawds) * len(months), "cached": cached,
                     "fetched": s.fetched, "failed": s.failed, "deferred": s.deferred, "blocked": s.blocked,
                     "down": s.down, "downSince": down_since(previous_state, api, s, today)}
    return {"schemaVersion": SCHEMA_VERSION, "date": today, "window": list(months), "apis": apis,
            "pairsLastSeen": {f"{api}/{lawd}": day for (api, lawd), day in sorted(seen.items())}}
