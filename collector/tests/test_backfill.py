import datetime
import threading
import unittest
import unittest.mock
from types import SimpleNamespace

import netguard  # noqa: F401  (blocks the network)

from collector import backfill, rtms_cache
from collector.backfill import Task
from collector.budget import Budget
from collector.rtms_cache import Month
from collector.rtms_client import MonthResult

TODAY = datetime.date(2026, 11, 2)
WINDOW = rtms_cache.window(TODAY, 12)       # 202611 ... 202512
ROW = {"d": 1, "p": 100000000, "a": 50.0, "u": "1111010100"}


def item(sgg, rtms):
    return SimpleNamespace(record={"sgg": sgg}, rtms=rtms)


def budget(day="2026-11-02", caps=None, **used):
    caps = caps or {"apt": 900, "land": 900, "rh": 900, "sh": 900}
    return Budget.load({"date": day, "used": used}, day, caps)


class FakeFetch:
    def __init__(self, fail=(), quota=()):
        self.calls = []
        self.fail, self.quota = set(fail), set(quota)

    def __call__(self, task, spent):
        if not spent.can_spend(task.api, 1):
            return MonthResult("capped", (), spent)
        spent = spent.spend(task.api)
        self.calls.append((task.api, task.lawd, task.ym))
        if (task.api, task.lawd, task.ym) in self.fail:
            return MonthResult("failed", (), spent, "x failed: HTTP 500")
        if task.api in self.quota:
            return MonthResult("quota", (), spent, "x failed: resultCode 22")
        return MonthResult("ok", (ROW,), spent)


def run(tasks, fetch, cache=None, spent=None, clock=lambda: 0.0, deadline=1800, today=TODAY.isoformat(),
        stage=3000, cancel=None, fetch_for=None):
    return backfill.run(tasks, fetch_for or (lambda api: fetch), cache or {}, spent or budget(), today, clock,
                        backfill.Deadlines(deadline, stage), cancel)


class PairsAndPlanTest(unittest.TestCase):
    def test_pairs_count_items_and_skip_items_without_api(self):
        items = [item("11500", "rh"), item("11500", "rh"), item("11500", "offi"), item("12210", "apt"),
                 item("11500", None)]
        self.assertEqual(backfill.pairs_of(items), {("rh", "11500"): 2, ("offi", "11500"): 1, ("apt", "12210"): 1})

    def test_old_and_new_codes_meet_in_one_current_pair(self):
        # D8: items already carry current codes (29110 -> 12210 in normalize), so one pair.
        self.assertEqual(backfill.pairs_of([item("12210", "apt"), item("12210", "apt")]), {("apt", "12210"): 2})

    def test_plan_refreshes_current_and_previous_month_first(self):
        tasks = backfill.plan({("land", "11110"): 1, ("land", "41461"): 5}, WINDOW, set())
        self.assertEqual([(t.lawd, t.ym, t.refresh) for t in tasks[:4]],
                         [("41461", "202611", True), ("41461", "202610", True),
                          ("11110", "202611", True), ("11110", "202610", True)])
        # then the sgg with more items, recent months first
        self.assertEqual([(t.lawd, t.ym) for t in tasks[4:6]], [("41461", "202609"), ("41461", "202608")])
        self.assertEqual(tasks[-1], Task("land", "11110", "202512", False))
        self.assertEqual(len(tasks), 24)

    def test_cached_older_months_are_not_fetched_again(self):
        cached = {("apt", "12210", ym) for ym in WINDOW}
        tasks = backfill.plan({("apt", "12210"): 3}, WINDOW, cached)
        self.assertEqual([t.ym for t in tasks], ["202611", "202610"])

    def test_plan_refuses_non_selectable_codes(self):
        with self.assertRaises(ValueError):
            backfill.plan({("apt", "29110"): 1}, WINDOW, set(), selectable=lambda code: code != "29110")


class RunTest(unittest.TestCase):
    def test_all_months_fetched(self):
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, set())
        outcome = run(tasks, FakeFetch())
        self.assertEqual(len(outcome.cache), 12)
        self.assertEqual(outcome.cache[("apt", "12210", "202611")].fetched, "2026-11-02")
        self.assertEqual(outcome.stats["apt"].fetched, 12)
        self.assertEqual(outcome.budget.used_of("apt"), 12)
        self.assertIsNone(backfill.failure_problem(outcome))

    def test_land_cap_stops_and_continues_the_next_day_refresh_first(self):
        caps = {"land": 30}
        pairs = {("land", f"{41000 + i}"): 10 - i for i in range(5)}     # 5 pairs x 12 = 60 months
        day1 = run(backfill.plan(pairs, WINDOW, set()), FakeFetch(), spent=budget(caps=caps))
        self.assertEqual(day1.stats["land"].blocked, "cap")
        self.assertEqual(len(day1.cache), 30)
        refreshed = {slot for slot in day1.cache if slot[2] in WINDOW[:2]}
        self.assertEqual(len(refreshed), 10)                    # every current + previous month first
        self.assertEqual({slot[1] for slot in day1.cache if slot[2] not in WINDOW[:2]}, {"41000", "41001"})
        fetch = FakeFetch()
        day2 = run(backfill.plan(pairs, WINDOW, set(day1.cache)), fetch, cache=day1.cache,
                   spent=budget(day="2026-11-03", caps=caps), today="2026-11-03")
        self.assertEqual(fetch.calls[:10], [("land", lawd, ym) for lawd in sorted(
            (p[1] for p in pairs), key=lambda code: -pairs[("land", code)]) for ym in WINDOW[:2]])
        self.assertEqual(len(day2.cache), 50)
        self.assertEqual(day2.cache[("land", "41000", "202611")].fetched, "2026-11-03")   # refreshed
        self.assertEqual(day2.cache[("land", "41000", "202609")].fetched, "2026-11-02")   # not fetched again
        self.assertEqual({slot[1] for slot in day2.cache if slot[2] not in WINDOW[:2]},
                         {"41000", "41001", "41002", "41003"})

    def test_highest_item_count_is_backfilled_first(self):
        pairs = {("rh", "11500"): 85, ("rh", "11470"): 26}
        fetch = FakeFetch()
        run(backfill.plan(pairs, WINDOW, set()), fetch, spent=budget(caps={"rh": 14}))
        older = [call for call in fetch.calls if call[2] not in WINDOW[:2]]
        self.assertEqual({call[1] for call in older}, {"11500"})
        self.assertEqual([call[2] for call in older], list(WINDOW[2:12]))

    def test_failed_month_keeps_the_previous_cache(self):
        old = Month("apt", "12210", "202610", "2026-10-31", ({**ROW, "d": 9},))
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, {old.slot})
        outcome = run(tasks, FakeFetch(fail={old.slot}), cache={old.slot: old})
        self.assertEqual(outcome.cache[old.slot], old)
        self.assertEqual(outcome.stats["apt"].failed, 1)

    def test_more_than_10_percent_failed_months_is_a_problem(self):
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, set())       # 12 months
        one = run(tasks, FakeFetch(fail={("apt", "12210", "202611")}))
        self.assertIsNone(backfill.failure_problem(one))                 # 1/12 = 8.3%
        two = run(tasks, FakeFetch(fail={("apt", "12210", "202611"), ("apt", "12210", "202610")}))
        # two failures pass the failure budget (10% of 12 planned): the API stops early and the run fails
        self.assertIn("apt: 2 of 2", backfill.failure_problem(two))
        self.assertEqual(two.stats["apt"].deferred, 10)

    def test_exactly_10_percent_passes(self):
        pairs = {("apt", "12210"): 2, ("rh", "12210"): 1}
        tasks = backfill.plan(pairs, rtms_cache.window(TODAY, 5), set())   # 10 months
        outcome = run(tasks, FakeFetch(fail={("apt", "12210", "202611")}))
        self.assertIsNone(backfill.failure_problem(outcome))

    def test_quota_code_blocks_the_api_without_counting_failures(self):
        tasks = backfill.plan({("land", "41461"): 1, ("apt", "12210"): 1}, WINDOW, set())
        fetch = FakeFetch(quota={"land"})
        outcome = run(tasks, fetch)
        self.assertEqual(outcome.stats["land"].blocked, "quota")
        self.assertEqual(sum(1 for call in fetch.calls if call[0] == "land"), 1)
        self.assertEqual(outcome.stats["apt"].fetched, 12)
        self.assertIsNone(backfill.failure_problem(outcome))

    def test_deadline_stops_backfill_but_not_refresh(self):
        ticks = iter(range(1000, 100_000, 1000))     # one clock reading per task: 1000, 2000, ...
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, set())
        outcome = run(tasks, FakeFetch(), clock=lambda: next(ticks), deadline=3500, stage=10**9)
        # refresh at 1000 and 2000, one backfill month at 3000, the rest after the backfill deadline
        self.assertEqual(sorted(slot[2] for slot in outcome.cache), ["202609", "202610", "202611"])
        self.assertEqual(outcome.stats["apt"].deferred, 9)

    def test_stage_deadline_defers_refresh_too_and_keeps_yesterday(self):
        old = Month("apt", "12210", "202611", "2026-11-01", (ROW,))
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, {old.slot})
        fetch = FakeFetch()
        outcome = run(tasks, fetch, cache={old.slot: old}, clock=lambda: 5000.0)   # past both deadlines
        self.assertEqual(fetch.calls, [])
        self.assertEqual(outcome.cache, {old.slot: old})
        self.assertEqual((outcome.stats["apt"].deferred, outcome.stats["apt"].failed), (12, 0))
        self.assertIsNone(backfill.failure_problem(outcome))

    def test_failure_budget_cancels_every_api(self):
        cancel = threading.Event()
        apt_calls = []

        def fetch_for(api):
            if api == "rh":
                return FakeFetch(fail={("rh", "11500", ym) for ym in WINDOW})
            def waiting(task, spent):                       # holds until the cancel event is set
                cancel.wait(5)
                apt_calls.append(task)
                return MonthResult("ok", (ROW,), spent.spend("apt"))
            return waiting
        tasks = backfill.plan({("apt", "12210"): 2, ("rh", "11500"): 1}, WINDOW, set())   # 24 planned -> budget 2.4
        outcome = run(tasks, None, fetch_for=fetch_for, cancel=cancel)
        self.assertTrue(cancel.is_set())
        self.assertEqual(outcome.stats["rh"].failed, 3)                       # stopped at the third failure
        self.assertEqual(len(apt_calls), 1)                                    # the other thread stops too
        self.assertIn("rh", backfill.failure_problem(outcome))

    def test_exception_in_one_api_stops_the_others_and_is_raised(self):
        cancel = threading.Event()
        apt_calls = []

        def fetch_for(api):
            if api == "rh":
                def broken(task, spent):
                    raise RuntimeError("bug")
                return broken
            def waiting(task, spent):
                cancel.wait(5)
                apt_calls.append(task)
                return MonthResult("ok", (ROW,), spent.spend("apt"))
            return waiting
        tasks = backfill.plan({("apt", "12210"): 2, ("rh", "11500"): 1}, WINDOW, set())
        with self.assertRaises(RuntimeError):
            run(tasks, None, fetch_for=fetch_for, cancel=cancel)
        self.assertEqual(len(apt_calls), 1)

    def test_auth_error_stops_the_api_and_counts_as_failed(self):
        class Auth(FakeFetch):
            def __call__(self, task, spent):
                self.calls.append(task)
                return MonthResult("auth", (), spent.spend(task.api), "x failed: HTTP 403, resultCode 30")
        tasks = backfill.plan({("rh", "11500"): 1, ("apt", "12210"): 9}, WINDOW, set())
        fetch_for = lambda api: Auth() if api == "rh" else FakeFetch()      # noqa: E731
        outcome = run(tasks, None, fetch_for=fetch_for)
        self.assertEqual((outcome.stats["rh"].failed, outcome.stats["rh"].blocked), (1, "auth"))
        self.assertIn("rh: 1 of 1", backfill.failure_problem(outcome))         # 1 of 13 overall, but all of rh

    def test_more_than_half_of_one_api_failing_fails_the_run(self):
        stats = {api: backfill.ApiStats() for api in backfill.RTMS_APIS}
        ok = backfill.Outcome({}, budget(), {**stats, "apt": backfill.ApiStats(fetched=100),
                                              "rh": backfill.ApiStats(fetched=1, failed=1)}, ())
        self.assertIsNone(backfill.failure_problem(ok))                        # 1 of 2 = half
        bad = backfill.Outcome({}, budget(), {**stats, "apt": backfill.ApiStats(fetched=100),
                                               "rh": backfill.ApiStats(fetched=1, failed=2)}, ())
        self.assertIn("rh: 2 of 3", backfill.failure_problem(bad))

    def test_state_document(self):
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, set())
        outcome = run(tasks, FakeFetch(fail={("apt", "12210", "202512")}))
        state = backfill.state(outcome, {("apt", "12210"): 1}, WINDOW, TODAY.isoformat(),
                               {("apt", "12210"): "2026-11-02", ("rh", "11500"): "2026-10-25"})
        self.assertEqual(state["window"], list(WINDOW))
        self.assertEqual(state["apis"]["apt"], {"pairs": 1, "months": 12, "cached": 11, "fetched": 11,
                                                "failed": 1, "deferred": 0, "blocked": None,
                                                "down": 0, "downSince": None})
        self.assertEqual(state["apis"]["land"]["pairs"], 0)
        self.assertEqual(state["pairsLastSeen"], {"apt/12210": "2026-11-02", "rh/11500": "2026-10-25"})


class CodedFetch:
    """[answers] maps (api, ym) to (status, code); anything else is ok."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, task, spent):
        if not spent.can_spend(task.api, 1):
            return MonthResult("capped", (), spent)
        spent = spent.spend(task.api)
        self.calls.append((task.api, task.lawd, task.ym))
        status, code = self.answers.get((task.api, task.ym), ("ok", None))
        if status == "ok":
            return MonthResult("ok", (ROW,), spent)
        text = f"x failed: HTTP 200, resultCode {code}" if code else "x failed: HTTP 500"
        return MonthResult(status, (), spent, text, code)


def stats_outcome(**by_api):
    stats = {api: backfill.ApiStats() for api in backfill.RTMS_APIS}
    return backfill.Outcome({}, budget(), {**stats, **by_api}, ())


class FailureReportTest(unittest.TestCase):
    """A16: say which API failed, how often and with which result code."""

    def test_api_stats_keep_the_most_common_failure_code(self):
        answers = {("apt", WINDOW[0]): ("failed", "04"), ("apt", WINDOW[1]): ("failed", "04"),
                   ("apt", WINDOW[2]): ("failed", "99"), ("rh", WINDOW[0]): ("failed", None)}
        pairs = {("apt", "12210"): 9, ("rh", "11500"): 1, **{("land", f"4100{i}"): 1 for i in range(3)}}
        outcome = run(backfill.plan(pairs, WINDOW, set()), CodedFetch(answers))     # 60 planned: no cancel
        self.assertEqual((outcome.stats["apt"].failed, outcome.stats["apt"].code), (3, "04"))
        self.assertEqual((outcome.stats["rh"].failed, outcome.stats["rh"].code), (1, None))
        self.assertIsNone(outcome.stats["land"].code)

    def test_code_ties_go_to_the_first_failure_and_no_failure_means_no_code(self):
        answers = {("apt", WINDOW[0]): ("failed", None), ("apt", WINDOW[1]): ("failed", "04")}
        outcome = run(backfill.plan({("apt", "12210"): 1}, WINDOW, set()), CodedFetch(answers))
        self.assertIsNone(outcome.stats["apt"].code)
        answers = {("apt", WINDOW[0]): ("auth", "30")}
        outcome = run(backfill.plan({("apt", "12210"): 1}, WINDOW, set()), CodedFetch(answers))
        self.assertEqual((outcome.stats["apt"].blocked, outcome.stats["apt"].code), ("auth", "30"))
        quota = run(backfill.plan({("apt", "12210"): 1}, WINDOW, set()),
                    CodedFetch({("apt", WINDOW[0]): ("quota", "22")}))
        self.assertIsNone(quota.stats["apt"].code)        # not a failure

    def test_failure_summary_names_each_api_over_half(self):
        outcome = stats_outcome(apt=backfill.ApiStats(failed=27, code="04"),
                                rh=backfill.ApiStats(fetched=1, failed=3),
                                land=backfill.ApiStats(fetched=100, failed=1, code="04"))
        self.assertEqual(backfill.failure_summary(outcome), "rtms apt 27/27 failed (resultCode 04), rh 3/4 failed")

    def test_failure_summary_for_the_overall_10_percent_rule(self):
        outcome = stats_outcome(apt=backfill.ApiStats(fetched=10, failed=3, code="04"),
                                land=backfill.ApiStats(fetched=10, failed=2), rh=backfill.ApiStats(fetched=5))
        self.assertIsNotNone(backfill.failure_problem(outcome))
        self.assertEqual(backfill.failure_summary(outcome),
                         "rtms 5/30 failed in total (more than 10%): apt 3 (resultCode 04), land 2")

    def test_no_problem_no_summary(self):
        self.assertIsNone(backfill.failure_summary(stats_outcome(apt=backfill.ApiStats(fetched=12))))

    def test_api_counts_list_every_api_in_order(self):
        outcome = stats_outcome(apt=backfill.ApiStats(failed=27, code="04"),
                                indu=backfill.ApiStats(fetched=3, deferred=2))
        text = backfill.api_counts(outcome)
        self.assertEqual(text, "apt fetched 0 failed 27 deferred 0 code 04, rh fetched 0 failed 0 deferred 0 code -, "
                               "offi fetched 0 failed 0 deferred 0 code -, land fetched 0 failed 0 deferred 0 code -, "
                               "sh fetched 0 failed 0 deferred 0 code -, nrg fetched 0 failed 0 deferred 0 code -, "
                               "indu fetched 3 failed 0 deferred 2 code -")
        self.assertNotIn("failed=", text)          # the workflow sums `failed=` of `rtms <api>:` lines only

    def test_refresh_failure_message_lists_all_seven_apis(self):
        from collector import compare_hook
        from collector.errors import RtmsFailed
        from collector.region_index import RegionIndex
        outcome = stats_outcome(apt=backfill.ApiStats(failed=2, code="04"))
        outcome = backfill.Outcome({}, budget(), outcome.stats, ("apt 12210 202611: x failed: resultCode 04",))
        with unittest.mock.patch.object(backfill, "run", return_value=outcome):
            with self.assertRaises(RtmsFailed) as caught:
                compare_hook.refresh(lambda: None, [item("12210", "apt")], {}, budget(), TODAY, RegionIndex.load(),
                                     lambda: 0.0)
        message = str(caught.exception)
        self.assertTrue(message.startswith("real-transaction months failed — apt: 2 of 2 (more than half); "
                                           "first failures: apt 12210 202611: x failed: resultCode 04"), message)
        positions = [message.index(f"{api} fetched ") for api in backfill.RTMS_APIS]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("apt fetched 0 failed 2 deferred 0 code 04", message)
        self.assertEqual(caught.exception.summary, "rtms apt 2/2 failed (resultCode 04)")


DOWN = ("down", "04")
BIG = {("land", f"4100{i}"): 1 for i in range(4)}     # 48 more planned months: no 10% cancel in these tests


def all_down(api, months=WINDOW):
    return {(api, ym): DOWN for ym in months}


class ProviderDownTest(unittest.TestCase):
    """A15: an API whose gateway answers 04 from the start is down, not failed."""

    def test_down_is_declared_at_three_and_the_api_stops(self):
        fetch = CodedFetch(all_down("apt"))
        outcome = run(backfill.plan({("apt", "12210"): 1}, WINDOW, set()), fetch)
        s = outcome.stats["apt"]
        self.assertEqual((s.fetched, s.failed, s.down, s.blocked, s.code, s.deferred), (0, 0, 3, "down", "04", 0))
        self.assertEqual(len(fetch.calls), 3)
        self.assertEqual(len(outcome.errors), 3)                          # the error text is kept
        self.assertIn("resultCode 04", outcome.errors[0])
        self.assertIsNone(backfill.failure_problem(outcome))
        self.assertEqual(outcome.cache, {})

    def test_down_is_declared_at_two_when_the_api_has_only_two_tasks(self):
        cached = {("apt", "12210", ym) for ym in WINDOW}
        tasks = backfill.plan({("apt", "12210"): 1}, WINDOW, cached)
        self.assertEqual(len(tasks), 2)
        old = {slot: Month(*slot, "2026-11-01", (ROW,)) for slot in cached}
        outcome = run(tasks, CodedFetch(all_down("apt")), cache=old)
        self.assertEqual((outcome.stats["apt"].down, outcome.stats["apt"].blocked), (2, "down"))
        self.assertEqual(outcome.cache, old)                               # yesterday's months stay
        self.assertIsNone(backfill.failure_problem(outcome))

    def test_one_task_is_declared_at_one(self):
        cached = {("apt", "12210", ym) for ym in WINDOW[1:]}
        tasks = [t for t in backfill.plan({("apt", "12210"): 1}, WINDOW, cached) if t.ym == WINDOW[0]]
        outcome = run(tasks, CodedFetch(all_down("apt")))
        self.assertEqual((outcome.stats["apt"].down, outcome.stats["apt"].blocked), (1, "down"))

    def test_down_down_then_ok_makes_both_failures_and_the_api_goes_on(self):
        answers = {("apt", WINDOW[0]): DOWN, ("apt", WINDOW[1]): DOWN}
        outcome = run(backfill.plan({("apt", "12210"): 1, **BIG}, WINDOW, set()), CodedFetch(answers))
        s = outcome.stats["apt"]
        self.assertEqual((s.fetched, s.failed, s.down, s.blocked, s.code), (10, 2, 0, None, "04"))
        self.assertIsNone(backfill.failure_problem(outcome))               # 2 of 60

    def test_down_then_another_failure_makes_failures(self):
        answers = {("apt", WINDOW[0]): DOWN, ("apt", WINDOW[1]): ("failed", None), ("apt", WINDOW[2]): DOWN}
        outcome = run(backfill.plan({("apt", "12210"): 1, **BIG}, WINDOW, set()), CodedFetch(answers))
        s = outcome.stats["apt"]
        self.assertEqual((s.fetched, s.failed, s.down, s.blocked), (9, 3, 0, None))
        self.assertEqual(len([e for e in outcome.errors if e.startswith("apt ")]), 3)

    def test_down_then_auth_counts_both_and_blocks_auth(self):
        answers = {("apt", WINDOW[0]): DOWN, ("apt", WINDOW[1]): ("auth", "30")}
        outcome = run(backfill.plan({("apt", "12210"): 1, **BIG}, WINDOW, set()), CodedFetch(answers))
        s = outcome.stats["apt"]
        self.assertEqual((s.fetched, s.failed, s.down, s.blocked), (0, 2, 0, "auth"))

    def test_an_api_that_fetched_first_is_never_down(self):
        answers = all_down("apt", WINDOW[1:])
        outcome = run(backfill.plan({("apt", "12210"): 1, **BIG}, WINDOW, set()), CodedFetch(answers))
        s = outcome.stats["apt"]
        self.assertEqual((s.fetched, s.down, s.blocked), (1, 0, None))
        self.assertGreaterEqual(s.failed, 4)                                   # until the 10% cancel
        self.assertIn("apt", backfill.failure_problem(outcome))

    def test_provisional_downs_then_quota_or_cap_become_failures(self):
        answers = {("apt", WINDOW[0]): DOWN, ("apt", WINDOW[1]): ("quota", "22")}
        outcome = run(backfill.plan({("apt", "12210"): 1, **BIG}, WINDOW, set()), CodedFetch(answers))
        self.assertEqual((outcome.stats["apt"].failed, outcome.stats["apt"].down, outcome.stats["apt"].blocked),
                         (1, 0, "quota"))
        capped = run(backfill.plan({("apt", "12210"): 1, **BIG}, WINDOW, set()), CodedFetch(all_down("apt")),
                     spent=budget(caps={"apt": 2, "land": 900}))
        self.assertEqual((capped.stats["apt"].failed, capped.stats["apt"].down, capped.stats["apt"].blocked),
                         (2, 0, "cap"))

    def test_provisional_downs_left_by_the_deadline_become_failures(self):
        ticks = iter([0.0, 0.0] + [5000.0] * 50)            # two tasks in time, then past both deadlines
        outcome = run(backfill.plan({("apt", "12210"): 1}, WINDOW, set()), CodedFetch(all_down("apt")),
                      clock=lambda: next(ticks))
        s = outcome.stats["apt"]
        self.assertEqual((s.failed, s.down, s.blocked, s.deferred), (2, 0, None, 10))
        self.assertIn("apt: 2 of 2", backfill.failure_problem(outcome))

    def test_declared_down_api_never_counts_toward_the_10_percent_cancel(self):
        cancel = threading.Event()
        apt_done = threading.Event()
        rh_calls = []

        def fetch_for(api):
            if api == "apt":
                inner = CodedFetch(all_down("apt"))
                def apt(task, spent):
                    result = inner(task, spent)
                    if len(inner.calls) == 3:
                        apt_done.set()
                    return result
                return apt
            def rh(task, spent):
                apt_done.wait(5)                             # runs only after apt was declared down
                rh_calls.append(task)
                return MonthResult("ok", (ROW,), spent.spend("rh"))
            return rh
        tasks = backfill.plan({("apt", "12210"): 1, ("rh", "11500"): 1}, WINDOW, set())   # 24 planned: limit 2.4
        outcome = run(tasks, None, fetch_for=fetch_for, cancel=cancel)
        self.assertFalse(cancel.is_set())
        self.assertEqual((len(rh_calls), outcome.stats["rh"].fetched), (12, 12))
        self.assertEqual(outcome.stats["apt"].blocked, "down")

    def test_converted_downs_do_count_toward_the_cancel(self):
        answers = {("apt", WINDOW[0]): DOWN, ("apt", WINDOW[1]): DOWN}
        outcome = run(backfill.plan({("apt", "12210"): 1}, WINDOW, set()), CodedFetch(answers))
        # 2 failures pass 10% of 12 once the third month succeeded: the API stops there
        self.assertEqual((outcome.stats["apt"].fetched, outcome.stats["apt"].failed), (1, 2))

    def test_failure_problem_and_summary_leave_down_apis_out(self):
        outcome = stats_outcome(apt=backfill.ApiStats(down=3, blocked="down", code="04"),
                                land=backfill.ApiStats(fetched=20, failed=1))
        self.assertIsNone(backfill.failure_problem(outcome))
        self.assertIsNone(backfill.failure_summary(outcome))

    def test_failure_message_skips_down_api_errors_and_marks_the_down_api(self):
        from collector import compare_hook
        from collector.errors import RtmsFailed
        from collector.region_index import RegionIndex
        stats = stats_outcome(apt=backfill.ApiStats(down=2, blocked="down", code="04"),
                              rh=backfill.ApiStats(failed=2, code=None)).stats
        errors = ("apt 12210 202611: x failed: HTTP 200, resultCode 04", "apt 12210 202610: x failed: HTTP 200, "
                  "resultCode 04", "rh 11500 202611: y failed: HTTP 500", "rh 11500 202610: y failed: HTTP 500")
        outcome = backfill.Outcome({}, budget(), stats, errors)
        self.assertEqual(backfill.failure_errors(outcome), errors[2:])
        with unittest.mock.patch.object(backfill, "run", return_value=outcome):
            with self.assertRaises(RtmsFailed) as caught:
                compare_hook.refresh(lambda: None, [item("12210", "apt"), item("11500", "rh")], {}, budget(), TODAY,
                                     RegionIndex.load(), lambda: 0.0)
        message = str(caught.exception)
        self.assertIn("first failures: rh 11500 202611: y failed: HTTP 500 | rh 11500 202610: y failed: HTTP 500;",
                      message)
        self.assertNotIn("apt 12210", message)
        self.assertIn("apt fetched 0 failed 0 deferred 0 code 04 down 2, rh fetched 0 failed 2", message)
        self.assertEqual(caught.exception.summary, "rtms rh 2/2 failed")

    def test_report_errors_lists_real_failures_before_one_line_per_down_api(self):
        stats = stats_outcome(apt=backfill.ApiStats(down=3, blocked="down", code="04"),
                              rh=backfill.ApiStats(down=3, blocked="down", code="04"),
                              land=backfill.ApiStats(fetched=20, failed=1, code=None)).stats
        down = tuple(f"{api} 12210 2026{month}: x failed: HTTP 200, resultCode 04"
                     for api in ("apt", "rh") for month in ("11", "10", "09"))
        real = ("land 11500 202611: y failed: HTTP 500",)
        outcome = backfill.Outcome({}, budget(), stats, down + real)
        self.assertEqual(backfill.report_errors(outcome), real + (down[0], down[3]))
        self.assertEqual(backfill.report_errors(outcome, limit=2), real + (down[0],))
        self.assertEqual(backfill.report_errors(backfill.Outcome({}, budget(), stats, ())), ())

    def test_all_seven_down_is_not_a_failure(self):
        pairs = {(api, "11110"): 1 for api in backfill.RTMS_APIS}
        answers = {key: DOWN for api in backfill.RTMS_APIS for key in all_down(api)}
        caps = {api: 900 for api in backfill.RTMS_APIS}
        outcome = run(backfill.plan(pairs, WINDOW, set()), CodedFetch(answers), spent=budget(caps=caps))
        self.assertEqual({s.blocked for s in outcome.stats.values()}, {"down"})
        self.assertIsNone(backfill.failure_problem(outcome))


class DownStateTest(unittest.TestCase):
    """A15: `down` and `downSince` per API in backfill_state.json."""

    PAIRS = {("apt", "12210"): 1, ("rh", "11500"): 1}

    def state(self, previous, answers=None):
        answers = all_down("apt") if answers is None else answers
        outcome = run(backfill.plan(self.PAIRS, WINDOW, set()), CodedFetch(answers))
        return backfill.state(outcome, self.PAIRS, WINDOW, TODAY.isoformat(), {}, previous)

    def test_first_down_day_is_today(self):
        state = self.state(None)
        self.assertEqual((state["apis"]["apt"]["down"], state["apis"]["apt"]["downSince"]), (3, "2026-11-02"))
        self.assertEqual((state["apis"]["rh"]["down"], state["apis"]["rh"]["downSince"]), (0, None))
        self.assertEqual(state["apis"]["apt"]["blocked"], "down")

    def test_down_since_is_kept_while_the_api_stays_down(self):
        previous = {"apis": {"apt": {"blocked": "down", "down": 2, "downSince": "2026-10-30"}}}
        self.assertEqual(self.state(previous)["apis"]["apt"]["downSince"], "2026-10-30")
        today = {"apis": {"apt": {"blocked": "down", "downSince": "2026-11-02"}}}
        self.assertEqual(self.state(today)["apis"]["apt"]["downSince"], "2026-11-02")

    def test_down_since_clears_on_recovery(self):
        previous = {"apis": {"apt": {"blocked": "down", "down": 2, "downSince": "2026-10-30"}}}
        state = self.state(previous, answers={})
        self.assertEqual((state["apis"]["apt"]["down"], state["apis"]["apt"]["downSince"]), (0, None))

    def test_previous_entry_not_down_starts_today(self):
        for entry in ({"blocked": None, "downSince": "2026-10-30"}, {"blocked": "quota", "downSince": "2026-10-30"},
                      {"downSince": "2026-10-30"}):
            self.assertEqual(self.state({"apis": {"apt": entry}})["apis"]["apt"]["downSince"], "2026-11-02", entry)

    def test_old_format_and_garbage_previous_state_load_as_not_down_before(self):
        old_format = {"apis": {"apt": {"pairs": 1, "months": 12, "cached": 12, "fetched": 2, "failed": 0,
                                       "deferred": 0, "blocked": None}}, "date": "2026-11-01"}
        bad_dates = ["2026-11-03", "20261030", "2026-W44-1", "2026-13-01", "2026-10-30T00:00", " 2026-10-30",
                     "", 20261030, None, True, ["2026-10-30"], {"d": 1}, "２０２６-10-30"]
        garbage = [None, [], "x", 5, {"apis": []}, {"apis": "apt"}, {"apis": {"apt": "down"}},
                   {"apis": {"apt": None}}, {"apis": {"apt": {"blocked": ["down"], "downSince": "2026-10-30"}}},
                   old_format] + [{"apis": {"apt": {"blocked": "down", "downSince": day}}} for day in bad_dates]
        for previous in garbage:
            state = self.state(previous)
            self.assertEqual(state["apis"]["apt"]["downSince"], "2026-11-02", previous)
            self.assertIsNone(state["apis"]["rh"]["downSince"])

    def test_the_old_state_signature_still_works(self):
        outcome = run(backfill.plan(self.PAIRS, WINDOW, set()), CodedFetch(all_down("apt")))
        state = backfill.state(outcome, self.PAIRS, WINDOW, TODAY.isoformat(), {})
        self.assertEqual(state["apis"]["apt"]["downSince"], "2026-11-02")


class RetentionTest(unittest.TestCase):
    """Review MEDIUM-3: a pair keeps its months for 14 days after its last item."""

    def test_today_pairs_are_seen_today_and_gone_pairs_keep_their_date_for_14_days(self):
        previous = {"pairsLastSeen": {"apt/12210": "2026-10-19", "rh/11500": "2026-10-18", "land/41461": "2026-11-01"}}
        seen = backfill.last_seen(previous, {("offi", "11500"): 1, ("land", "41461"): 2}, TODAY)
        self.assertEqual(seen, {("apt", "12210"): "2026-10-19",          # 14 days ago: kept
                                ("land", "41461"): "2026-11-02", ("offi", "11500"): "2026-11-02"})

    def test_unreadable_previous_state_is_ignored(self):
        for previous in (None, [], {"pairsLastSeen": []}, {"pairsLastSeen": {"x": "2026-11-01"}},
                         {"pairsLastSeen": {"apt/12210": "yesterday"}}, {"pairsLastSeen": {"car/12210": "2026-11-01"}},
                         {"pairsLastSeen": {"apt/12210": "2026-12-01"}}):
            self.assertEqual(backfill.last_seen(previous, {}, TODAY), {}, previous)


if __name__ == "__main__":
    unittest.main()
