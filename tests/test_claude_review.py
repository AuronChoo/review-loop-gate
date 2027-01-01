"""review_mode: whose review allows a merge. Mode "either" has the most cases: one side may land a PR alone."""

import contextlib
import datetime
import io
import itertools
import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

import run_gate  # noqa: E402
import test_auto_merge as tam  # noqa: E402
import test_sweep as tsw  # noqa: E402
from review_loop_gate import auto_merge as am  # noqa: E402
from review_loop_gate import claude_review as cr  # noqa: E402
from review_loop_gate import sweep  # noqa: E402
from review_loop_gate.github_facts import ApiError, gather_facts  # noqa: E402

HEAD, OLD, REPO, CODEX = tam.HEAD, tam.OLD, tam.REPO, tam.CODEX
NOW = 1_800_000_000
M, H = 60, 3600
PUSHED = NOW - 10 * M  # the default wait for Codex (60 minutes) is not over
LONG_AGO = NOW - 61 * M
STEP = {v: k for k, v in cr.RESULT_STEPS.items()}


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def claude(status=cr.REVIEWED, findings=cr.NONE, **kw):
    reviewed = status == cr.REVIEWED
    base = {"status": status, "findings": findings if reviewed else None, "p1": reviewed and findings == cr.P1,
            "at": NOW - 5 * M if reviewed else None, "since": None if status == cr.MISSING else PUSHED,
            "commits": [HEAD] if reviewed else [], "untrusted": False}
    base.update(kw)
    return base


def codex(**kw):
    return [{"actor": CODEX, "body": tam.marker_body(**kw)}]


def failed(sha=HEAD, unresolved=True):
    """The marker Codex leaves when it did not review, for example over its usage limit: both flags true."""
    state = {"commit_sha": sha, "status": "failed", "has_any_findings": unresolved, "has_unresolved_findings": unresolved}
    return [{"actor": CODEX, "body": "<!-- codex-review-state:v1 %s -->" % json.dumps({"code_review": state})}]


CODEX_STATES = {  # name -> (comments, codex-mode reason)
    "done": (codex(), None),
    "running": (codex(status="in_progress"), "codex_review_in_progress"),
    "failed": (codex(status="failed"), "codex_review_in_progress"),
    "stale": (codex(sha=OLD), "codex_review_stale_head"),
    "absent": ([], "no_codex_review"),
}
CLAUDE_STATES = {
    "done": claude(),
    "minor": claude(findings=cr.NO_P1),
    "p1": claude(findings=cr.P1),
    "running": claude(cr.IN_PROGRESS),
    "failed": claude(cr.FAILED),
    "missing": claude(cr.MISSING),
    "unknown": claude(cr.UNKNOWN),
    "untrusted": claude(untrusted=True),
}


def pr(codex_state="done", claude_state="done", pushed=PUSHED, **kw):
    comments = CODEX_STATES[codex_state][0]
    got = dict(CLAUDE_STATES[claude_state])
    if got["since"] is not None:
        got["since"] = pushed
    base = dict(comments=comments, reviewed=[HEAD] if codex_state == "done" else [], head_pushed_at=pushed,
                created_at=pushed, claude=got)
    base.update(kw)
    return tam.facts(**base)


def reasons(f, mode, now=NOW, **kw):
    return am.evaluate(f, am.Config(review_mode=mode, **kw), now)["reasons"]


class Modes(unittest.TestCase):
    def test_every_combination_of_states_in_every_mode(self):
        """The whole decision table, before and after the wait for Codex, against an independent model."""
        for (c, k), waited in itertools.product(itertools.product(CODEX_STATES, CLAUDE_STATES), (False, True)):
            f = pr(c, k, pushed=LONG_AGO if waited else PUSHED)
            codex_ok, claude_ok = c == "done", k in ("done", "minor")
            expect = {
                "codex": codex_ok,
                "both": codex_ok and claude_ok,
                "claude": claude_ok,
                "either": k not in ("p1", "running", "unknown") and (codex_ok or (claude_ok and (waited or c == "failed"))),
            }
            for mode, ok in expect.items():
                self.assertEqual(reasons(f, mode) == [], ok, (mode, c, k, waited, reasons(f, mode)))

    def test_an_open_codex_p1_blocks_every_mode_that_uses_codex(self):
        for c, k in itertools.product(CODEX_STATES, CLAUDE_STATES):
            f = pr(c, k, pushed=LONG_AGO, p1_open=1)
            for mode in ("codex", "either", "both"):
                self.assertIn("unresolved_p1", reasons(f, mode), (mode, c, k))
        self.assertEqual(reasons(pr(p1_open=1), "claude"), [])
        self.assertIn("p1_unknown", reasons(pr("absent", pushed=LONG_AGO, p1_open=None), "either"))

    def test_the_other_conditions_hold_in_every_mode(self):
        for mode in cr.MODES:
            for kw, why in (({"ci": "pending"}, "ci_pending"), ({"labels": ["hold"]}, "hold_label"), ({"labels": ["risk:L3"]}, "tier_l3"),
                            ({"draft": True}, "pr_draft"), ({"mergeable": False}, None), ({"body": "- [ ] decide"}, "open_decision_items")):
                got = reasons(pr(pushed=LONG_AGO, **kw), mode)
                self.assertTrue(got, (mode, kw))
                if why:
                    self.assertIn(why, got, mode)

    def test_the_default_mode_ignores_every_claude_state(self):
        self.assertEqual(am.Config().review_mode, "codex")
        for c, k in itertools.product(CODEX_STATES, CLAUDE_STATES):
            f = pr(c, k)
            plain = {x: v for x, v in f.items() if x != "claude"}
            want = [] if CODEX_STATES[c][1] is None else [CODEX_STATES[c][1]]
            self.assertEqual(am.evaluate(f, am.Config()), am.evaluate(plain, am.Config()))
            self.assertEqual(reasons(plain, ""), want, c)

    def test_absent_claude_facts_fail_closed(self):
        f = {x: v for x, v in pr().items() if x != "claude"}
        for mode in ("either", "both", "claude"):
            self.assertEqual(reasons(f, mode), ["claude_review_unknown", "review_rounds_unknown"])

    def test_every_reason_is_in_the_closed_set(self):
        for c, k, mode in itertools.product(CODEX_STATES, CLAUDE_STATES, cr.MODES):
            self.assertLessEqual(set(reasons(pr(c, k, p1_open=1), mode, block_on="any")), am.REASONS)

    def test_config(self):
        for bad in ("Either", "any", "codex,claude", "none"):
            with self.assertRaises(am.ConfigError):
                am.Config(review_mode=bad)
            with self.assertRaises(sweep.ConfigError):
                tsw.cfg(review_mode=bad)
        for bad in ("-1", "1441", "60.5", "1e3", "x", "99999"):
            with self.assertRaises(am.ConfigError):
                am.Config(either_wait_minutes=bad)
        self.assertEqual([am.Config(either_wait_minutes=v).either_wait_minutes for v in (None, "", "0", "1440", 5)], [60, 60, 0, 1440, 5])


class Either(unittest.TestCase):
    def test_codex_done_waits_for_a_running_claude_however_long_it_takes(self):
        for pushed in (PUSHED, LONG_AGO, NOW - 24 * H):
            self.assertEqual(reasons(pr("done", "running", pushed=pushed), "either"), ["claude_review_in_progress"])

    def test_codex_done_does_not_wait_for_a_claude_that_failed_or_never_ran(self):
        for k in ("failed", "missing", "untrusted"):
            self.assertEqual(reasons(pr("done", k), "either"), [], k)

    def test_claude_done_waits_for_codex_and_then_lands(self):
        for c in ("running", "stale", "absent"):
            f = pr(c, "done", pushed=NOW - 60 * M)
            self.assertEqual(reasons(f, "either", now=NOW - 1), ["codex_review_wait"], c)
            self.assertEqual(reasons(f, "either", now=NOW), [], c)

    def test_codex_that_finishes_inside_the_wait_decides_at_once(self):
        self.assertEqual(reasons(pr("absent"), "either"), ["codex_review_wait"])
        self.assertEqual(reasons(pr("done"), "either"), [])
        self.assertEqual(reasons(pr("done", p1_open=1), "either"), ["unresolved_p1"])

    def test_a_late_codex_p1_blocks_until_it_is_resolved(self):
        self.assertEqual(reasons(pr("absent", pushed=LONG_AGO, p1_open=1), "either"), ["unresolved_p1"])

    def test_a_late_claude_p1_blocks_a_pr_that_codex_passed(self):
        self.assertEqual(reasons(pr("done", "running"), "either"), ["claude_review_in_progress"])
        self.assertEqual(reasons(pr("done", "p1"), "either"), ["claude_unresolved_p1"])

    def test_a_claude_p1_of_an_earlier_head_blocks_until_claude_reviews_again(self):
        for status in (cr.FAILED, cr.MISSING, cr.IN_PROGRESS):
            f = pr("done", claude=claude(status, p1=True, commits=[OLD]))
            self.assertIn("claude_unresolved_p1", reasons(f, "either"), status)

    def test_the_wait_starts_at_the_latest_known_time_and_unknown_never_ends(self):
        old = NOW - 9 * H
        for key in ("head_pushed_at", "created_at"):
            self.assertEqual(reasons(pr("absent", pushed=old, **{key: PUSHED}), "either"), ["codex_review_wait"], key)
            self.assertEqual(reasons(pr("absent", pushed=old, **{key: None}), "either"), ["codex_review_wait"], key)
        # an old commit that is pushed later keeps its old commit time; the Claude run shows the push
        self.assertEqual(reasons(pr("absent", pushed=old, claude=claude(since=PUSHED)), "either"), ["codex_review_wait"])
        self.assertEqual(reasons(pr("absent", pushed=old), "either", now=None), ["codex_review_wait"])

    def test_a_wait_of_zero(self):
        self.assertEqual(reasons(pr("absent", pushed=NOW), "either", either_wait_minutes="0"), [])

    def test_untrusted_claude_cannot_land_alone_but_its_p1_blocks(self):
        self.assertEqual(reasons(pr("absent", "untrusted", pushed=LONG_AGO), "either"), ["no_codex_review", "claude_review_untrusted"])
        f = pr("done", claude=claude(findings=cr.P1, untrusted=True))
        self.assertEqual(reasons(f, "either"), ["claude_unresolved_p1"])

    def test_block_on_any(self):
        self.assertEqual(reasons(pr("done", "minor"), "either", block_on="any"), ["claude_unresolved_findings"])
        self.assertEqual(reasons(pr("absent", "done", pushed=LONG_AGO), "either", block_on="any"), [])
        f = pr("done", comments=codex(unresolved=True))
        self.assertEqual(reasons(f, "either", block_on="any"), ["unresolved_findings"])
        self.assertEqual(reasons(f, "claude", block_on="any"), [])
        self.assertEqual(reasons(pr("done", "failed"), "either", block_on="any"), [])
        for c in (codex(sha=OLD, unresolved=True), codex(unresolved=True) * 2):  # a stale marker, two markers
            self.assertIn("unresolved_findings", reasons(pr("absent", pushed=LONG_AGO, comments=c), "either", block_on="any"))


class CodexFailed(unittest.TestCase):
    """A marker with status failed: its finding flags prove nothing, so the open Codex threads decide."""

    def f(self, k="done", comments=None, **kw):
        return pr("failed", k, **dict(dict(pushed=LONG_AGO, comments=failed() if comments is None else comments), **kw))

    def why(self, mode="either", **kw):
        return reasons(self.f(**kw), mode, block_on="any")

    def test_no_open_thread_lands_on_the_claude_review(self):
        for sha, flag in itertools.product((HEAD, OLD), (True, False)):
            self.assertEqual(self.why(comments=failed(sha, flag)), [], (sha, flag))

    def test_an_open_thread_of_any_level_blocks_whatever_the_flag_says(self):
        for sha, flag in itertools.product((HEAD, OLD), (True, False)):
            self.assertEqual(self.why(comments=failed(sha, flag), codex_open=1), ["unresolved_findings"], (sha, flag))

    def test_unread_threads_block(self):
        for bad in (None, "0", False, -1):
            self.assertEqual(self.why(codex_open=bad), ["codex_findings_unknown"], bad)

    def test_a_failure_on_the_live_head_does_not_wait(self):
        for block_on, pushed in itertools.product(("p1", "any"), (PUSHED, NOW, None)):
            self.assertEqual(reasons(self.f(pushed=pushed), "either", block_on=block_on), [], (block_on, pushed))
        self.assertEqual(self.why(pushed=PUSHED, codex_open=1), ["unresolved_findings"])
        self.assertEqual(self.why(pushed=PUSHED, codex_open=None), ["codex_findings_unknown"])
        self.assertEqual(self.why(pushed=PUSHED, p1_open=1, codex_open=1), ["unresolved_p1", "unresolved_findings"])

    def test_everything_else_still_waits(self):
        other = failed()
        other[0]["body"] = other[0]["body"].replace('"failed"', '"error"')
        for c in (failed(OLD), other, [], codex(status="in_progress"), codex(sha=OLD), failed() * 2):
            self.assertIn("codex_review_wait", self.why(pushed=PUSHED, comments=c), c)

    def test_without_the_wait_the_claude_review_must_still_be_finished_and_clean(self):
        for k, want in (("p1", ["claude_unresolved_p1"]), ("running", ["claude_review_in_progress"]),
                        ("unknown", ["claude_review_unknown", "review_rounds_unknown"]),
                        ("failed", ["codex_review_in_progress", "claude_review_failed"]),
                        ("missing", ["codex_review_in_progress", "no_claude_review"]),
                        ("untrusted", ["codex_review_in_progress", "claude_review_untrusted"])):
            self.assertEqual(reasons(self.f(k, pushed=PUSHED), "either"), want, k)

    def test_the_claude_review_still_decides(self):
        for k, want in (("p1", "claude_unresolved_p1"), ("minor", "claude_unresolved_findings"), ("running", "claude_review_in_progress"),
                        ("failed", "claude_review_failed"), ("missing", "no_claude_review"), ("untrusted", "claude_review_untrusted"),
                        ("unknown", "claude_review_unknown")):
            self.assertIn(want, self.why(k=k), k)

    def test_the_flag_of_every_other_status_still_counts(self):
        for status in ("completed", "in_progress", "error", "cancelled"):
            c = failed()
            c[0]["body"] = c[0]["body"].replace('"failed"', '"%s"' % status)
            self.assertEqual(self.why(comments=c), ["unresolved_findings"], status)

    def test_the_other_modes_do_not_change(self):
        for count in (0, 1, None):
            for mode in ("codex", "both"):
                self.assertEqual(self.why(mode, codex_open=count), ["codex_review_in_progress", "unresolved_findings"], (mode, count))
            self.assertEqual(self.why("claude", codex_open=count), [], count)

    def test_block_on_p1_does_not_read_the_count(self):
        for count in (0, 1, None):
            self.assertEqual(reasons(self.f(codex_open=count), "either"), [], count)


class ClaudeBlockOn(unittest.TestCase):
    """block_on is for the findings of Codex, claude_block_on for those of Claude."""

    LEVELS = ("p1", "any")

    def test_every_pair_of_values_in_every_mode(self):
        """Which findings below P1 hold the PR, against an independent model."""
        for mode, codex_on, claude_on, open_, k in itertools.product(
                cr.MODES, self.LEVELS, ("",) + self.LEVELS, (False, True), ("done", "minor")):
            want = []
            if codex_on == "any" and open_ and mode != "claude":
                want.append("unresolved_findings")
            if (claude_on or codex_on) == "any" and k == "minor" and mode != "codex":
                want.append("claude_unresolved_findings")
            f = pr("done", k, comments=codex(unresolved=open_))
            self.assertEqual(reasons(f, mode, block_on=codex_on, claude_block_on=claude_on), want, (mode, codex_on, claude_on, open_, k))

    def test_no_value_lets_a_claude_p1_through(self):
        cases = {
            "p1 on the head": claude(findings=cr.P1),
            "p1 of an earlier head": claude(cr.FAILED, p1=True, commits=[OLD]),
            "p1, then a clean untrusted result": claude(p1=True, untrusted=True),
            "p1, then an untrusted result with minor findings": claude(findings=cr.NO_P1, p1=True, untrusted=True),
        }
        for (name, c), mode, codex_on, claude_on in itertools.product(
                cases.items(), ("either", "both", "claude"), self.LEVELS, ("",) + self.LEVELS):
            for state in ("done", "absent"):
                got = reasons(pr(state, claude=c, pushed=LONG_AGO), mode, block_on=codex_on, claude_block_on=claude_on)
                self.assertIn("claude_unresolved_p1", got, (name, mode, codex_on, claude_on, state))

    def test_unset_is_the_same_as_the_value_of_block_on(self):
        for c, k, mode, level in itertools.product(CODEX_STATES, CLAUDE_STATES, cr.MODES, self.LEVELS):
            f = pr(c, k, pushed=LONG_AGO)
            want = reasons(f, mode, block_on=level, claude_block_on=level)
            for unset in ("", " ", None):
                self.assertEqual(reasons(f, mode, block_on=level, claude_block_on=unset), want, (c, k, mode, level))

    def test_mode_codex_ignores_it(self):
        for c, k, level in itertools.product(CODEX_STATES, CLAUDE_STATES, self.LEVELS):
            f = pr(c, k)
            for claude_on in self.LEVELS:
                self.assertEqual(reasons(f, "codex", block_on=level, claude_block_on=claude_on), reasons(f, "codex", block_on=level))

    def test_claude_alone_with_minor_findings(self):
        f = pr("absent", "minor", pushed=LONG_AGO)
        self.assertEqual(reasons(f, "either", block_on="any", claude_block_on="p1"), [])
        self.assertEqual(reasons(f, "either", block_on="p1", claude_block_on="any"), ["claude_unresolved_findings"])

    def test_a_bad_value_is_a_configuration_error_in_every_mode(self):
        for bad, mode in itertools.product(("P1", "p2", "none", "all", "p1,any", "false"), cr.MODES):
            with self.assertRaises(am.ConfigError):
                am.Config(review_mode=mode, claude_block_on=bad)
            with self.assertRaises(sweep.ConfigError):
                tsw.cfg(review_mode=mode, claude_block_on=bad)


class Rounds(unittest.TestCase):
    A, B, C = "1" * 40, "2" * 40, "3" * 40

    def test_which_reviews_count(self):
        f = pr(reviewed=[self.A[:10], HEAD], claude=claude(commits=[self.A, self.B, self.C, HEAD]))
        want = {"codex": 2, "either": 4, "both": 4, "claude": 4}
        for mode, n in want.items():
            v = am.evaluate(f, am.Config(review_mode=mode), NOW)
            self.assertEqual(v["rounds"], n, mode)
            self.assertEqual("over_round_cap" in v["reasons"], n > 3, mode)

    def test_an_incomplete_codex_history_holds_every_mode_but_claude(self):
        f = pr(reviewed_complete=False)
        for mode in ("codex", "either", "both"):
            self.assertEqual(reasons(f, mode), ["review_rounds_unknown"])
        self.assertEqual(reasons(f, "claude"), [])


def run(rid=1, sha=HEAD, at=PUSHED, status="completed", conclusion="success", **kw):
    r = {"id": rid, "path": cr.WORKFLOW_PATH, "event": "pull_request", "head_branch": "feature", "head_sha": sha, "display_title": "Claude PR Review #1",
         "status": status, "conclusion": conclusion, "run_attempt": 1, "created_at": iso(at),
         "head_repository": {"full_name": REPO}}
    r.update(kw)
    return r


def cr_runs_path():
    return "/repos/%s/actions/workflows/%s/runs" % (REPO, cr.WORKFLOW_FILE)


def job(result=cr.NONE, at=NOW - 5 * M, **kw):
    steps = [{"name": "Post the review comment", "conclusion": "success"}]
    steps += [{"name": n, "conclusion": "success" if v == result else "skipped"} for n, v in cr.RESULT_STEPS.items()]
    j = {"name": cr.JOB_NAME, "status": "completed", "conclusion": "success", "completed_at": iso(at), "steps": steps}
    j.update(kw)
    return j


class Gather(unittest.TestCase):
    def gather(self, runs, jobs=None, **kw):
        self.calls = []

        def api_get(path):
            self.calls.append(path)
            if "/actions/workflows/" in path:
                if isinstance(runs, Exception):
                    raise runs
                return {"workflow_runs": runs}
            got = (jobs or {})[int(path.split("/runs/")[1].split("/")[0])]
            if isinstance(got, Exception):
                raise got
            return {"jobs": got}

        f = dict(pr=1, head_sha=HEAD, head_ref="feature", created_at=NOW - 9 * H, files=["src/a.py"], previous_files=[])
        f.update(kw)
        return cr.gather(api_get, REPO, f)

    def state(self, *a, **kw):
        g = self.gather(*a, **kw)
        return g["status"], g["findings"], g["p1"]

    def test_the_three_results(self):
        for result in (cr.NONE, cr.NO_P1, cr.P1):
            self.assertEqual(self.state([run()], {1: [job(result)]}), (cr.REVIEWED, result, result == cr.P1))

    def test_no_review_failed_and_running(self):
        self.assertEqual(self.state([]), (cr.MISSING, None, False))
        self.assertEqual(self.state([run()], {1: [job(None)]}), (cr.FAILED, None, False))  # green job, no result step
        self.assertEqual(self.state([run(conclusion="cancelled")], {1: [job(conclusion="cancelled")]}), (cr.FAILED, None, False))
        self.assertEqual(self.state([run(status="queued", conclusion=None)], {1: []}), (cr.IN_PROGRESS, None, False))

    def test_a_p1_counts_whatever_happens_to_the_job_after_it(self):
        for conclusion in ("cancelled", "failure", "timed_out", None):
            kw = {"conclusion": conclusion}
            self.assertEqual(self.state([run(**kw)], {1: [job(cr.P1, **kw)]}), (cr.REVIEWED, cr.P1, True), conclusion)
            for result in (cr.NONE, cr.NO_P1):  # a result that would allow a merge needs a successful job
                self.assertEqual(self.state([run(**kw)], {1: [job(result, **kw)]}), (cr.FAILED, None, False), conclusion)
        # an earlier attempt of the live head, and an earlier head
        self.assertTrue(self.state([run(run_attempt=2)], {1: [job(cr.P1, conclusion="cancelled"), job(None)]})[2])
        self.assertTrue(self.state([run(sha=OLD)], {1: [job(cr.P1, conclusion="cancelled")]})[2])

    def test_a_skipped_run_is_no_review_and_costs_no_call(self):
        self.assertEqual(self.state([run(conclusion="skipped")]), (cr.MISSING, None, False))
        self.assertEqual(len(self.calls), 1)

    def test_a_review_of_an_older_head_does_not_count_but_its_p1_stays(self):
        self.assertEqual(self.state([run(sha=OLD)], {1: [job()]}), (cr.MISSING, None, False))
        self.assertEqual(self.state([run(sha=OLD)], {1: [job(cr.P1)]}), (cr.MISSING, None, True))
        both = [run(2), run(1, sha=OLD)]
        self.assertEqual(self.state(both, {1: [job(cr.P1, at=NOW - H)], 2: [job()]}), (cr.REVIEWED, cr.NONE, False))
        # the old head's result may even end later: the live head decides
        self.assertEqual(self.state(both, {1: [job(cr.P1, at=NOW)], 2: [job(at=NOW - H)]}), (cr.REVIEWED, cr.NONE, False))

    def test_another_pr_of_the_same_branch_and_head_does_not_hide_a_p1(self):
        runs = [run(2, display_title="Claude PR Review #2"), run(1)]
        jobs = {1: [job(cr.P1, at=NOW - H)], 2: [job()]}
        self.assertEqual(self.state(runs, jobs), (cr.REVIEWED, cr.P1, True))
        self.assertEqual(self.state(runs, jobs, pr=2), (cr.REVIEWED, cr.NONE, False))

    def test_two_runs_of_the_same_head(self):
        runs = [run(2, at=NOW - 3 * H), run(1, at=NOW - 4 * H)]
        for old, new, want in ((cr.P1, cr.NONE, False), (cr.NONE, cr.P1, True), (cr.P1, None, True)):
            jobs = {1: [job(old, at=NOW - 4 * H)], 2: [job(new, at=NOW - 3 * H)]}
            for listed in (runs, runs[::-1]):  # the order of the list does not matter
                self.assertEqual(self.gather(listed, jobs)["p1"], want, (old, new))
        jobs = {1: [job(cr.NONE, at=NOW - 4 * H)], 2: []}
        got = self.gather([run(2, at=NOW - M, status="in_progress", conclusion=None), runs[1]], jobs)
        self.assertEqual((got["status"], got["since"]), (cr.IN_PROGRESS, NOW - M))

    def test_a_force_push_back_to_an_older_head(self):
        b = "b" * 40  # heads: HEAD, then b, then HEAD again
        runs = [run(2, sha=b, at=NOW - 3 * H), run(1, at=NOW - 4 * H)]
        for first, second, want in ((cr.NONE, cr.P1, (cr.REVIEWED, cr.NONE, False)), (cr.P1, cr.NONE, (cr.REVIEWED, cr.P1, True))):
            jobs = {1: [job(first, at=NOW - 4 * H)], 2: [job(second, at=NOW - 3 * H)], 3: []}
            self.assertEqual(self.state(runs, jobs), want)  # the results of the live commit itself decide
            again = [run(3, at=NOW - M, status="queued", conclusion=None)] + runs
            self.assertEqual(self.state(again, jobs)[0], cr.IN_PROGRESS)  # the push starts a new review

    def test_pages(self):
        filler = [run(100 + i, head_branch="other") for i in range(100)]

        def read(pages):
            def api_get(path):
                if "/jobs?" in path:
                    return {"jobs": [job(cr.P1)]}
                n = int(path.rsplit("page=", 1)[1])
                return {"workflow_runs": pages[n - 1] if n <= len(pages) else []}
            return cr.gather(api_get, REPO, dict(pr=1, head_sha=HEAD, head_ref="feature", created_at=NOW - 9 * H, files=["a.py"], previous_files=[]))

        self.assertIs(read([filler, [run()]])["p1"], True)  # a P1 on page 2 is found
        self.assertEqual(read([filler] * 9 + [[run()]])["status"], cr.REVIEWED)
        self.assertEqual(read([filler] * 10 + [[run()]])["status"], cr.UNKNOWN)  # over the limit: blocks

    def test_a_short_or_similar_sha_is_not_the_live_head(self):
        self.assertEqual(self.state([run(sha=HEAD[:-1] + "0")], {1: [job()]})[0], cr.MISSING)
        self.assertEqual(self.state([run(sha=HEAD[:12])], {1: [job()]})[0], cr.UNKNOWN)

    def test_the_newest_attempt_with_a_result_decides(self):
        self.assertEqual(self.state([run(run_attempt=2)], {1: [job(cr.P1, at=NOW - H), job(None)]}), (cr.REVIEWED, cr.P1, True))
        self.assertEqual(self.state([run(run_attempt=2)], {1: [job(cr.P1, at=NOW - H), job()]}), (cr.REVIEWED, cr.NONE, False))
        self.assertTrue(any("filter=all" in c for c in self.calls))
        # a re-run that has not ended: its result may differ, and the earlier P1 still holds
        self.assertEqual(self.state([run(status="in_progress", run_attempt=2)], {1: [job(cr.P1)]}), (cr.IN_PROGRESS, cr.P1, True))

    def test_forged_runs_and_jobs_do_not_count(self):
        for kw in ({"path": ".github/workflows/other.yml"}, {"event": "workflow_dispatch"}, {"event": "push"},
                   {"head_branch": "other"}, {"display_title": "Claude PR Review #12"}, {"display_title": "Change"}, {"head_repository": {"full_name": "mallory/widgets"}}, {"head_repository": None},
                   {"at": NOW - 10 * H}):
            self.assertEqual(self.state([run(**kw)], {1: [job()]})[0], cr.MISSING, kw)
        for kw in ({"name": "other"}, {"conclusion": "failure"}, {"status": "in_progress"}):
            self.assertEqual(self.state([run()], {1: [job(**kw)]})[0], cr.FAILED, kw)

    def test_no_comment_or_check_run_is_ever_read(self):
        self.gather([run()], {1: [job()]})
        self.assertTrue(self.calls)
        for path in self.calls:
            self.assertTrue(path.startswith("/repos/%s/actions/" % REPO), path)

    def test_a_pr_that_changes_a_workflow_or_an_action_is_untrusted(self):
        for kw in ({"files": [".github/workflows/x.yml"]}, {"files": [".GitHub/Workflows/x.yml"]}, {"files": [".github/actions/a/action.yml"]},
                   {"previous_files": [".github/workflows/claude-pr-review.yml"]}):
            self.assertTrue(self.gather([run()], {1: [job()]}, **kw)["untrusted"], kw)
        self.assertFalse(self.gather([run()], {1: [job()]}, files=["docs/.github/workflows/x.yml"])["untrusted"])

    def test_a_pr_that_changes_what_claude_or_git_reads_is_untrusted(self):
        for path in ("CLAUDE.md", "CLAUDE.local.md", "src/CLAUDE.md", "claude.MD", ".claude", ".claude/CLAUDE.md", ".claude/rules/a.md",
                     ".claude/settings.json", ".claude/settings.local.json", "src/.claude/rules/a.md", ".gitattributes", "src/.gitattributes", ".gitmodules", "AGENTS.md", "src/AGENTS.md"):
            for kw in ({"files": ["src/a.py", path]}, {"previous_files": [path]}):
                self.assertTrue(self.gather([run()], {1: [job()]}, **kw)["untrusted"], (path, kw))
            self.assertEqual(self.state([run()], {1: [job(cr.P1)]}, files=[path]), (cr.REVIEWED, cr.P1, True), path)
        for path in ("docs/CLAUDE.md.txt", "docs/claude.py", "src/claude/a.py", ".claude-pr-review/x", "a.gitattributes", ".gitignore"):
            self.assertFalse(self.gather([run()], {1: [job()]}, files=[path])["untrusted"], path)

    def test_an_untrusted_result_never_clears_a_p1(self):
        kw = {"files": [".github/workflows/x.yml"]}
        same = {1: [job(cr.P1, at=NOW - H), job()]}
        self.assertEqual(self.state([run(run_attempt=2)], same, **kw), (cr.REVIEWED, cr.NONE, True))
        older = [run(2), run(1, sha=OLD)]
        jobs = {1: [job(cr.P1, at=NOW - H)], 2: [job()]}
        self.assertEqual(self.state(older, jobs, **kw), (cr.REVIEWED, cr.NONE, True))
        self.assertEqual(self.state(older, jobs), (cr.REVIEWED, cr.NONE, False))
        self.assertEqual(self.state([run()], {1: [job()]}, **kw), (cr.REVIEWED, cr.NONE, False))

    def test_a_clean_result_of_an_earlier_head_does_not_clear_a_p1(self):
        # the middle head could have rewritten the workflow, also when the PR does not change it any more
        runs = [run(2, sha="1" * 40), run(1, sha=OLD)]
        jobs = {1: [job(cr.P1, at=NOW - H)], 2: [job()], 3: [job(None)]}
        self.assertEqual(self.state(runs, jobs), (cr.MISSING, None, True))
        self.assertEqual(self.state([run(3)] + runs, jobs), (cr.FAILED, None, True))
        jobs[3] = [job()]
        self.assertEqual(self.state([run(3)] + runs, jobs), (cr.REVIEWED, cr.NONE, False))

    def test_unreadable_or_odd_payloads_are_unknown(self):
        two = job()
        two["steps"] = [{"name": n, "conclusion": "success"} for n in cr.RESULT_STEPS]
        cases = [(ApiError("x"), {}), (ApiError("x", status=404), {}), ([run()], {1: ApiError("x", status=404)}), ([run()], {1: ApiError("x")}), ([None], {}), ([run(created_at=None)], {}), ([run(id="1")], {}),
                 ([run()], {1: [None]}), ([run()], {1: [two]}), ([run()], {1: [job(steps=None)]}), ([run()], {1: [job(completed_at="x")]})]
        for runs, jobs in cases:
            self.assertEqual(self.state(runs, jobs), (cr.UNKNOWN, None, None), (runs, jobs))
        for kw in ({"head_sha": None}, {"head_ref": None}, {"head_ref": ""}, {"created_at": None}, {"files": None}):
            self.assertEqual(self.gather([run()], {1: [job()]}, **kw)["status"], cr.UNKNOWN, kw)

    def test_the_branch_name_is_quoted_in_the_query(self):
        self.gather([], head_ref="a&event=push#x")
        self.assertIn("branch=a%26event%3Dpush%23x", self.calls[0])

    def test_attach_reads_nothing_when_the_gate_would_not_merge_or_the_mode_is_codex(self):
        def boom(path):
            raise AssertionError(path)
        ok = dict(pr_state="open", draft=False, from_fork=False, author=tam.HUMAN)
        for mode, kw in (("codex", {}), ("either", {"pr_state": "closed"}), ("either", {"draft": True}), ("either", {"from_fork": True}),
                         ("either", {"author": tam.BOT})):
            f = dict(ok, **kw)
            cr.attach(boom, REPO, f, mode)
            self.assertNotIn("claude", f)


class AutoMergeEndToEnd(unittest.TestCase):
    RUNS = cr_runs_path()

    def setUp(self):
        self.gh = tam.FakeGitHub()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def add(self, runs, jobs, comments=None, files=("src/cart.py",)):
        self.gh.add_pr(1, list(files))
        if comments is not None:
            self.gh.routes["/repos/%s/issues/1/comments" % REPO] = comments
        self.gh.routes[self.RUNS] = {"workflow_runs": runs}
        for rid, items in jobs.items():
            self.gh.routes["/repos/%s/actions/runs/%d/jobs" % (REPO, rid)] = {"jobs": items}

    def result(self, mode=None, now=NOW, **kw):
        if mode is not None:
            kw["REVIEW_LOOP_REVIEW_MODE"] = mode
        out = io.StringIO()
        summary = os.path.join(self.tmp.name, "s.md")
        with contextlib.redirect_stdout(out):
            self.rc = run_gate.main(["auto-merge"], env=tam.env(GITHUB_STEP_SUMMARY=summary, **kw), http=self.gh, clock=lambda: now)
        self.out = out.getvalue()
        got = [l.rsplit("result=", 1)[1] for l in self.out.splitlines() if " pr=1 head=" in l]
        return got[0] if got else None

    def test_either_lands_on_claude_alone_after_the_wait(self):
        self.add([run()], {1: [job(cr.NO_P1)]}, comments=[])
        self.assertEqual(self.result("either"), "skip:codex_review_wait")
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.result("either", now=PUSHED + 60 * M), "merged")
        text = json.dumps(self.gh.posts)
        self.assertIn("review mode: `either`; Codex review: not completed on this head", text)
        self.assertIn("Claude review: completed on this head, no P1", text)

    def test_a_failed_codex_review_from_the_api_to_the_merge(self):
        comments = [{"user": {"login": CODEX}, "node_id": "IC_1", "body": failed()[0]["body"],
                     "created_at": iso(PUSHED), "updated_at": iso(PUSHED)}]
        p2 = tsw.gql_thread(False, tsw.CODEX_GQL, "![P2 Badge](x)")
        kw = dict(now=NOW, REVIEW_LOOP_BLOCK_ON="any")  # inside the wait for Codex
        for threads, want in (([p2], "skip:unresolved_findings"), (None, "skip:codex_findings_unknown"),
                              ([dict(p2, isResolved=True)], "merged")):
            self.add([run()], {1: [job()]}, comments=comments)
            self.gh.threads = threads
            self.assertEqual(self.result("either", **kw), want)

    def test_a_forged_comment_or_check_does_not_replace_a_review(self):
        forged = [{"user": {"login": "github-actions[bot]"}, "node_id": "IC_f", "body": "<!-- claude-pr-review-trial -->\n## P1 0 head `%s`" % HEAD}]
        self.add([], {}, comments=forged)
        self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)]["check_runs"].append(
            {"id": 9, "name": "claude-pr-review", "status": "completed", "conclusion": "success", "started_at": iso(PUSHED)})
        for mode, why in (("either", "no_codex_review"), ("both", "no_codex_review"), ("claude", "no_claude_review")):
            self.assertEqual(self.result(mode, now=NOW + 9 * H), "skip:" + why, mode)

    def test_a_workflow_change_cannot_approve_itself(self):
        self.add([run()], {1: [job()]}, comments=[], files=[".github/workflows/claude-pr-review.yml"])
        for mode in ("either", "claude"):
            self.assertTrue(self.result(mode, now=NOW + 9 * H, REVIEW_LOOP_MERGE_L3="true").startswith("skip:"), mode)

    def test_each_mode_with_a_claude_p1(self):
        for mode, want in (("either", "skip:claude_unresolved_p1"), ("both", "skip:claude_unresolved_p1"),
                           ("claude", "skip:claude_unresolved_p1"), ("codex", "merged")):
            self.gh = tam.FakeGitHub()
            self.add([run()], {1: [job(cr.P1)]})
            self.assertEqual(self.result(mode), want)

    def test_unreadable_runs_block(self):
        self.add([run()], {1: [job()]})
        self.gh.fail[("GET", self.RUNS)] = 500
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.result(mode), "skip:claude_review_unknown", mode)

    def test_a_404_for_the_runs_does_not_hide_a_p1(self):
        self.add([run()], {1: [job(cr.P1)]})
        self.assertEqual(self.result("either"), "skip:claude_unresolved_p1")
        del self.gh.routes[self.RUNS]  # the fake answers 404
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.result(mode), "skip:claude_review_unknown", mode)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.result("codex"), "merged")

    def test_the_default_mode_makes_no_new_call(self):
        self.add([run()], {1: [job(cr.P1)]})
        self.assertEqual(self.result(), "merged")
        self.assertFalse([p for _m, p in self.gh.calls if "claude-pr-review" in p or p.endswith("filter=all")])
        self.assertIn("Codex review: completed on this head; review rounds: 1", json.dumps(self.gh.posts))

    def test_the_green_check_of_the_claude_review_is_not_ci(self):
        ci = {"id": 1, "name": "test", "status": "completed", "conclusion": "success"}
        mine = {"id": 5, "name": cr.JOB_NAME, "status": "completed", "conclusion": "success"}
        main_ci = {"name": "Main CI", "path": ".github/workflows/ci.yml", "state": "active"}
        review = {"name": "Claude PR Review", "path": cr.WORKFLOW_PATH, "state": "active"}
        cases = [  # check runs, workflows of the repository, result
            ([mine], [review], "skip:ci_none"),
            ([mine], [review, main_ci], "skip:ci_pending"),
            ([mine, ci], [review, main_ci], "merged"),
            ([dict(mine, status="in_progress", conclusion=None), ci], [review, main_ci], "skip:ci_pending"),
            ([dict(mine, conclusion="failure"), ci], [review, main_ci], "skip:ci_red"),
            ([dict(mine, conclusion="failure")], [review], "skip:ci_red"),
        ]
        for mode, (checks, workflows, want) in itertools.product(("either", "both", "claude"), cases):
            self.gh = tam.FakeGitHub()
            self.add([run()], {1: [job()]})
            self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)] = {"check_runs": checks}
            self.gh.routes["/repos/%s/actions/workflows" % REPO] = {"workflows": workflows}
            self.assertEqual(self.result(mode), want, (mode, want))
        # a failed Claude review has a green check too: Codex alone does not make up for the missing CI
        self.gh = tam.FakeGitHub()
        self.add([run()], {1: [job(None)]})
        self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)] = {"check_runs": [mine]}
        self.gh.routes["/repos/%s/actions/workflows" % REPO] = {"workflows": [review]}
        self.assertEqual(self.result("either"), "skip:ci_none")
        self.assertEqual(self.result("codex"), "merged")  # as before this input existed

    def test_both_and_claude_from_the_api_to_the_merge(self):
        done, absent = None, []
        cases = [  # Codex comments, Claude result (None: the review failed), result in both, result in claude
            (done, cr.NONE, "merged", "merged"),
            (done, cr.NO_P1, "merged", "merged"),
            (done, cr.P1, "skip:claude_unresolved_p1", "skip:claude_unresolved_p1"),
            (done, None, "skip:claude_review_failed", "skip:claude_review_failed"),
            (absent, cr.NONE, "skip:no_codex_review", "merged"),
            (absent, None, "skip:no_codex_review", "skip:claude_review_failed"),
        ]
        for comments, found, both, only in cases:
            for mode, want in (("both", both), ("claude", only)):
                self.gh = tam.FakeGitHub()
                self.add([run()], {1: [job(found)]}, comments=comments)
                self.assertEqual(self.result(mode, now=NOW + 9 * H), want, (mode, found))
                self.assertEqual(len(self.gh.puts), want == "merged")

    def test_a_cancelled_job_with_a_p1_blocks_a_pr_that_codex_passed(self):
        self.add([run(conclusion="cancelled")], {1: [job(cr.P1, conclusion="cancelled")]})
        self.assertEqual(self.result("either"), "skip:claude_unresolved_p1")

    def test_a_dependabot_pr_is_the_same_in_every_mode(self):
        for mode in cr.MODES:
            self.gh = tam.FakeGitHub()
            self.gh.add_pr(1, ["package.json"], user=dict(tam.BOT))
            self.assertEqual(self.result(mode), "skip:dependabot_pr", mode)
            self.assertFalse([p for _m, p in self.gh.calls if cr.WORKFLOW_FILE in p], mode)
            f = tsw.facts(author=dict(tam.BOT), created_at=NOW - 9 * H, marker=None, marker_updated_at=None, reviewed=[], reviewed_now=[])
            self.assertEqual(tsw.types(f, tsw.cfg(review_mode=mode)), tsw.types(f), mode)

    def test_claude_block_on_reaches_the_decision(self):
        for block_on, claude_on, want in (("any", "p1", "merged"), ("any", "", "skip:claude_unresolved_findings"),
                                          ("p1", "any", "skip:claude_unresolved_findings"), ("p1", "", "merged")):
            self.gh = tam.FakeGitHub()
            self.add([run()], {1: [job(cr.NO_P1)]})
            got = self.result("either", REVIEW_LOOP_BLOCK_ON=block_on, REVIEW_LOOP_CLAUDE_BLOCK_ON=claude_on)
            self.assertEqual(got, want, (block_on, claude_on))

    def test_a_bad_claude_block_on_merges_nothing(self):
        self.add([run()], {1: [job()]})
        for mode in cr.MODES:
            self.assertIsNone(self.result(mode, REVIEW_LOOP_CLAUDE_BLOCK_ON="p2"))
            self.assertEqual(self.rc, 2)
        self.assertEqual(self.gh.puts, [])

    def test_a_bad_mode_is_a_configuration_error(self):
        self.add([run()], {1: [job()]})
        for kw in ({"REVIEW_LOOP_REVIEW_MODE": "any"}, {"REVIEW_LOOP_EITHER_WAIT_MINUTES": "soon"}):
            self.assertIsNone(self.result(**kw))
            self.assertEqual(self.rc, 2)
        self.assertEqual(self.gh.puts, [])


class SweepModes(unittest.TestCase):
    """The sweep must not ask anyone to land a PR that the auto-merge job holds, or ask Codex when it is not used."""

    def f(self, c=None, codex_done=True, **kw):
        base = dict(created_at=NOW - 9 * H, claude=c or claude(commits=[tsw.HEAD], at=NOW - 5 * H, since=NOW - 6 * H), reviewed_now=[tsw.HEAD])
        if not codex_done:
            base.update(marker=None, marker_updated_at=None, reviewed=[], reviewed_now=[])
        base.update(kw)
        return tsw.facts(**base)

    def types(self, f, mode):
        return tsw.types(f, tsw.cfg(review_mode=mode))

    def test_both_done_is_ready_in_every_mode(self):
        for mode in cr.MODES:
            self.assertEqual(self.types(self.f(), mode), ["ready_unmerged"], mode)

    def test_codex_absent(self):
        f = self.f(codex_done=False)
        for mode, want in (("codex", ["codex_request", "codex_unresponsive"]), ("both", ["codex_request", "codex_unresponsive"]),
                           ("either", ["ready_unmerged"]), ("claude", ["ready_unmerged"])):
            self.assertEqual(self.types(f, mode), want, mode)

    def test_codex_failed_says_what_is_known_and_a_claude_p1_goes_first(self):
        c, m = tsw.cfg(review_mode="either"), dict(tsw.marker(unresolved=True), status="failed")
        for count, words in ((None, "could not be read"), (2, "2 of its review threads")):
            f = self.f(codex_done=False, marker=m, codex_open=count)
            self.assertIn(words, tsw.planned(f, c)["summary"])
            f["claude"] = claude(findings=cr.P1, at=NOW - 5 * H, since=NOW - 6 * H, commits=[tsw.HEAD])
            self.assertEqual(tsw.types(f, c), ["claude_p1_open"], count)
        done = self.f(marker=tsw.marker(unresolved=True), codex_open=1)
        self.assertIn(sweep.SUMMARY["findings_unaddressed"], tsw.planned(done, c)["summary"])

    def test_codex_absent_without_the_split_review_list(self):
        f = self.f(codex_done=False)
        del f["reviewed_now"]
        self.assertEqual(self.types(f, "both"), ["codex_request", "codex_unresponsive"])

    def test_codex_failed_with_open_or_unread_threads(self):
        for count, want in ((0, ["ready_unmerged"]), (1, ["findings_unaddressed"]), (None, ["findings_unaddressed"])):
            f = self.f(codex_done=False, marker=dict(tsw.marker(unresolved=True), status="failed"), codex_open=count)
            self.assertEqual(self.types(f, "either"), want, count)
            self.assertEqual(self.types(f, "both"), ["codex_request", "codex_unresponsive"], count)

    def test_codex_failed_on_the_live_head_is_ready_without_the_wait(self):
        c = tsw.cfg(review_mode="either", either_wait_minutes="1440")
        for sha, want in ((tsw.HEAD, ["ready_unmerged"]), (tsw.OLD, ["codex_request", "codex_unresponsive"])):
            f = self.f(codex_done=False, marker=dict(tsw.marker(sha), status="failed"), codex_open=0)
            self.assertEqual(tsw.types(f, c), want, sha)

    def test_a_codex_receipt_without_a_marker_does_not_stop_the_claude_fallback(self):
        f = self.f(marker=None, marker_updated_at=None)  # reviewed_now still has the head
        self.assertEqual(self.types(f, "either"), ["ready_unmerged"])
        self.assertEqual(self.types(f, "codex"), [])

    def test_the_claude_review_of_the_live_head_does_not_use_up_the_round_of_codex(self):
        f = self.f(codex_done=False, tier=0)  # cap 1
        self.assertEqual(self.types(f, "both"), ["codex_request", "codex_unresponsive"])
        f.update(head_pushed_at=NOW - 50 * M, claude=claude(commits=[tsw.HEAD], since=NOW - 50 * M))
        self.assertEqual(self.types(f, "either"), ["codex_request", "codex_unresponsive"])
        f["claude"]["commits"] = [tsw.OLD, tsw.HEAD]  # a real second round
        self.assertEqual(self.types(f, "both"), ["round_cap_new_head"])

    def test_a_dependabot_pr_keeps_the_codex_rounds(self):
        f = self.f(author=tam.BOT)
        del f["claude"]
        for mode in cr.MODES:
            self.assertEqual(sweep.build_event(f, "ready_unmerged", "ready_unmerged", 0, 1, tsw.cfg(review_mode=mode), tsw.REPO)["rounds"], 1, mode)

    def test_claude_p1(self):
        f = self.f(claude(findings=cr.P1, at=NOW - 5 * H, since=NOW - 6 * H, commits=[tsw.HEAD]))
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.types(f, mode), ["claude_p1_open"], mode)
        self.assertEqual(self.types(f, "codex"), ["ready_unmerged"])

    def test_an_earlier_p1_is_not_reported_right_after_a_new_push(self):
        old = dict(p1=True, at=NOW - 9 * H, commits=[tsw.OLD])
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.types(self.f(claude(cr.IN_PROGRESS, since=NOW - 5 * H, **old)), mode), [], mode)
            self.assertEqual(self.types(self.f(claude(cr.FAILED, since=NOW - H, **old)), mode), [], mode)
            self.assertEqual(self.types(self.f(claude(cr.FAILED, since=NOW - 5 * H, **old)), mode), ["claude_p1_open"], mode)

    def test_claude_p1_at_the_round_cap_goes_to_a_human(self):
        commits = ["1" * 40, "2" * 40, tsw.HEAD]
        f = self.f(claude(findings=cr.P1, at=NOW - 5 * H, since=NOW - 6 * H, commits=commits))
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.types(f, mode), ["round_cap_p1"], mode)

    def test_claude_not_done(self):
        for status in (cr.FAILED, cr.MISSING, cr.IN_PROGRESS, cr.UNKNOWN):
            f = self.f(claude(status, since=None))
            for mode in ("both", "claude"):
                self.assertEqual(self.types(f, mode), ["claude_review_missing"], (mode, status))
            want = ["ready_unmerged"] if status in (cr.FAILED, cr.MISSING) else []
            self.assertEqual(self.types(f, "either"), want, status)

    def test_the_green_claude_check_is_not_ci_and_the_gate_is_not_replayed_twice(self):
        """Main CI never started. The sweep must not ask to merge, and must not notify again for the gate."""
        case = tsw.EndToEnd("run_plan")
        case.setUp()
        self.addCleanup(case.tearDown)
        gh, base = case.gh, "/repos/%s" % REPO
        pr7 = gh.routes[base + "/pulls/7"]
        pr7.update(created_at=iso(NOW - 9 * H), user=tam.HUMAN)
        pr7["head"]["ref"] = "feature"
        gh.routes[base + "/issues/7/comments"][0]["body"] = tam.marker_body(tsw.HEAD)
        gh.routes["%s/commits/%s/check-runs" % (base, tsw.HEAD)] = {"check_runs": [
            {"id": 5, "name": cr.JOB_NAME, "status": "completed", "conclusion": "success", "started_at": iso(NOW - 9 * H)}]}
        gh.routes[base + "/actions/workflows"] = {"workflows": [
            {"name": "Main CI", "path": ".github/workflows/ci.yml", "state": "active"},
            {"name": "Claude PR Review", "path": cr.WORKFLOW_PATH, "state": "active"}]}
        gh.routes[cr_runs_path()] = {"workflow_runs": [run(sha=tsw.HEAD, at=NOW - 8 * H, display_title="Claude PR Review #7")]}
        gh.routes[base + "/actions/runs/1/jobs"] = {"jobs": [job(at=NOW - 7 * H)]}
        kw = {"REVIEW_LOOP_THRESHOLDS": "ci_stuck_hours=2"}
        rc, plan = case.run_plan(**kw)  # the gate saw a green check; its missed event goes first
        self.assertEqual([i["mode"] for i in plan["items"]], ["gate"])
        event = plan["items"][0]["payload"]["event_id"]
        rc, plan = case.run_plan(REVIEW_LOOP_REVIEW_MODE="either", **kw)
        self.assertEqual([i["payload"]["event_id"] for i in plan["items"]], [event])
        self.assertEqual(case.deliver(), 0)
        for mode, want in (("codex", "ready_unmerged"), ("either", "ci_stuck"), ("both", "ci_stuck"), ("claude", "ci_stuck")):
            rc, plan = case.run_plan(REVIEW_LOOP_REVIEW_MODE=mode, **kw)
            self.assertEqual([i["payload"].get("type") for i in plan["items"]], [want], mode)

    def test_the_gate_ci_state_is_the_one_without_a_review_mode(self):
        """gate_ci with a review mode = ci without one, whatever is on the head and in the workflow list."""
        mine = {"id": 5, "name": cr.JOB_NAME, "status": "completed", "conclusion": "success"}
        other = dict(mine, id=6, name="test")
        review = {"name": "Claude PR Review", "path": cr.WORKFLOW_PATH, "state": "active"}
        main_ci = {"name": "Main CI", "path": ".github/workflows/ci.yml", "state": "active"}
        for checks, workflows in itertools.product(([], [mine], [other], [mine, other]), ([], [review], [review, main_ci])):
            gh = tam.FakeGitHub()
            gh.add_pr(1, ["src/a.py"])
            gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)] = {"check_runs": checks}
            gh.routes["/repos/%s/actions/workflows" % REPO] = {"workflows": workflows}
            get = run_gate.GitHub(tam.env(), gh).get
            plain = gather_facts(get, REPO, 1, True)
            strict = gather_facts(get, REPO, 1, True, review=cr.not_ci("either"))
            self.assertNotIn("gate_ci", plain)
            self.assertEqual(strict.get("gate_ci", strict["ci"]), plain["ci"], (checks, workflows))

    def test_ready_unmerged_says_who_reviewed(self):
        minor = claude(findings=cr.NO_P1, commits=[tsw.HEAD], at=NOW - 5 * H, since=NOW - 6 * H)
        cases = [
            (self.f(), "codex", "Codex done, no unresolved findings, CI green"),
            (self.f(), "both", "Codex done, no unresolved findings; Claude done, no findings, CI green"),
            (self.f(minor, codex_done=False), "either", "Codex did not finish this head; Claude done, no P1 but other findings, CI green"),
            (self.f(claude(cr.FAILED, since=None)), "either", "Codex done, no unresolved findings; no Claude review counts, CI green"),
            (self.f(minor, codex_done=False), "claude", ": Claude done, no P1 but other findings, CI green"),
        ]
        for f, mode, want in cases:
            event = tsw.planned(f, tsw.cfg(review_mode=mode))
            self.assertEqual(event["type"], "ready_unmerged")
            self.assertIn(want, event["summary"], mode)

    def minor(self, codex_done=True, claude_kw=None, **kw):
        got = dict(findings=cr.NO_P1, commits=[tsw.HEAD], at=NOW - 5 * H, since=NOW - 6 * H)
        got.update(claude_kw or {})
        return self.f(claude(**got), codex_done, **kw)

    def held(self, f, mode, level="any"):
        return tsw.types(f, tsw.cfg(review_mode=mode, claude_block_on=level))

    def test_minor_claude_findings_are_ready_unless_claude_block_on_is_any(self):
        for mode in ("either", "both", "claude"):
            for level in ("", "p1"):
                self.assertEqual(self.held(self.minor(), mode, level), ["ready_unmerged"], (mode, level))
            self.assertEqual(self.held(self.minor(), mode), ["claude_findings_open"], mode)
            self.assertEqual(self.held(self.f(), mode), ["ready_unmerged"], mode)  # no findings
        self.assertEqual(self.held(self.minor(), "codex"), ["ready_unmerged"])
        for mode in ("either", "claude"):  # Claude alone
            self.assertEqual(self.held(self.minor(codex_done=False), mode), ["claude_findings_open"], mode)

    def test_held_claude_findings_wait_for_findings_hours_after_the_newest_review(self):
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.held(self.minor(claude_kw={"at": NOW - H}), mode), [], mode)

    def test_held_claude_findings_at_the_round_cap(self):
        f = self.minor(claude_kw={"commits": ["1" * 40, "2" * 40, tsw.HEAD]})
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.held(f, mode), ["round_cap_reached"], mode)
            self.assertEqual(self.held(dict(f, ci="red"), mode), ["ci_red_stale"], mode)
            event = tsw.planned(f, tsw.cfg(review_mode=mode, claude_block_on="any"))
            self.assertIn("(the Claude review has findings below P1)", event["summary"])

    def test_the_more_urgent_signals_stay(self):
        p1 = self.minor(claude_kw={"p1": True, "untrusted": True})
        for mode in ("either", "both", "claude"):
            self.assertEqual(self.held(p1, mode), ["claude_p1_open"], mode)
        self.assertEqual(self.held(self.minor(p1_open=1), "either"), ["findings_unaddressed"])
        self.assertEqual(self.held(self.minor(marker=tsw.marker(any_=True, unresolved=True)), "either"), ["findings_unaddressed"])
        running = self.minor(claude_kw={"status": cr.IN_PROGRESS, "findings": cr.NO_P1})
        self.assertEqual(self.held(running, "either"), [])
        untrusted = self.minor(claude_kw={"untrusted": True})
        self.assertEqual(self.held(untrusted, "either"), ["claude_findings_open"])
        self.assertEqual(self.held(untrusted, "both"), ["claude_review_missing"])

    def test_the_sweep_never_asks_to_land_what_the_same_setting_holds(self):
        """Sweep against auto-merge, over all states: ready_unmerged only for a PR without a reason to skip."""
        ready = 0
        for c, k, mode, level in itertools.product(CODEX_STATES, CLAUDE_STATES, cr.MODES, ("p1", "any")):
            got = dict(CLAUDE_STATES[k], commits=[tsw.HEAD] if CLAUDE_STATES[k]["commits"] else [])
            if got["since"] is not None:
                got.update(since=NOW - 6 * H, at=NOW - 5 * H if got["at"] else None)
            if c == "absent":
                codex_side = dict(marker=None, marker_updated_at=None)
            else:
                codex_side = dict(marker=tsw.marker(tsw.OLD if c == "stale" else tsw.HEAD, {"running": "in_progress", "failed": "failed"}.get(c, "completed")))
            f = self.f(got, reviewed=[tsw.HEAD] if c == "done" else [], reviewed_now=[tsw.HEAD] if c == "done" else [], **codex_side)
            if "ready_unmerged" in self.held(f, mode, level):
                ready += 1
                self.assertEqual(reasons(pr(c, k, pushed=NOW - 6 * H), mode, claude_block_on=level), [], (c, k, mode, level))
        self.assertGreater(ready, 20)

    def test_claude_block_on_reaches_the_sweep(self):
        case = tsw.EndToEnd("run_plan")
        case.setUp()
        self.addCleanup(case.tearDown)
        for level, want in (("any", "any"), ("p1", "p1"), ("", "p1")):
            self.assertEqual(run_gate._sweep_config(tsw.env(REVIEW_LOOP_CLAUDE_BLOCK_ON=level)).claude_block_on, want)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = os.path.join(tmp.name, "plan.json")
        rc = run_gate.main(["sweep-plan", "--out", out], env=tsw.env(REVIEW_LOOP_CLAUDE_BLOCK_ON="p2"), http=case.gh)
        self.assertEqual((rc, case.gh.posts, os.path.exists(out)), (2, [], False))
        text = (ROOT / ".github" / "workflows" / "review-loop-sweep.yml").read_text(encoding="utf-8")
        self.assertIn("REVIEW_LOOP_CLAUDE_BLOCK_ON: ${{ inputs.claude_block_on }}", text)

    def test_the_default_payload_keeps_its_keys(self):
        f = self.f()
        plain = {k: v for k, v in f.items() if k != "claude"}
        self.assertEqual(tsw.planned(f), tsw.planned(plain))
        self.assertNotIn("claude", tsw.planned(f))
        self.assertEqual(tsw.planned(f, tsw.cfg(review_mode="either"))["claude"], {"status": "reviewed", "p1": False, "untrusted": False})


class SweepSaysClaudeIsUnknown(unittest.TestCase):
    """An unreadable Claude review holds back ready_unmerged, so the sweep must name it. It once was silent."""

    RUNS = cr_runs_path()
    JOBS = "/repos/%s/actions/runs/1/jobs" % REPO

    def setUp(self):
        self.gh = tsw.FakeGitHub()
        self.pr = self.gh.routes["/repos/%s/pulls/7" % REPO]
        self.pr.update(created_at=iso(tsw.NOW - 11 * H), user={"login": "human", "type": "User"})
        self.pr["head"]["ref"] = "feature"
        self.pr["base"] = {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}}
        self.gh.routes["/repos/%s/pulls?state=open" % REPO] = [self.pr]
        summary = self.gh.routes["/repos/%s/issues/7/comments" % REPO][0]
        summary["body"] = summary["body"].replace("true", "false")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.good = {"workflow_runs": [run(sha=tsw.HEAD, at=tsw.NOW - 9 * H, display_title="Claude PR Review #7")]}
        self.replies = {self.RUNS: self.good, self.JOBS: {"jobs": [job(at=tsw.NOW - 8 * H)]}}

    def http(self, method, url, headers, body=None):
        path = url.replace("https://api.github.com", "").split("?")[0]
        if path not in self.replies:
            return self.gh(method, url, headers, body)
        reply = self.replies[path]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return reply, b""
        return 200, reply if isinstance(reply, bytes) else json.dumps(reply).encode("utf-8")

    def plan(self, mode="either"):
        """(exit code, plan, log lines, step summary) of one sweep-plan."""
        out, summary = os.path.join(self.tmp.name, "plan.json"), os.path.join(self.tmp.name, "summary.md")
        pathlib.Path(summary).write_text("", encoding="utf-8")
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = run_gate.main(["sweep-plan", "--out", out], env=tsw.env(REVIEW_LOOP_REVIEW_MODE=mode, GITHUB_STEP_SUMMARY=summary), http=self.http)
        plan = json.loads(pathlib.Path(out).read_text(encoding="utf-8"))
        return rc, plan, log.getvalue().splitlines(), pathlib.Path(summary).read_text(encoding="utf-8")

    def after_the_gate_event(self):
        """Record the gate event on the head, so that the next plan is about reminders."""
        self.plan()
        with contextlib.redirect_stdout(io.StringIO()):
            run_gate.main(["sweep-deliver", "--in", os.path.join(self.tmp.name, "plan.json")], env=tsw.env(), http=self.http)

    def test_every_failure_is_named_and_counted(self):
        self.after_the_gate_event()
        head = tsw.HEAD[:12]
        for path, reply, why in (
            (self.RUNS, 500, "runs_http_500"), (self.RUNS, 403, "runs_http_403"), (self.RUNS, 404, "runs_http_404"),
            (self.RUNS, TimeoutError(), "runs_no_answer"), (self.RUNS, b"<html>", "runs_no_answer"),
            (self.RUNS, {"x": 1}, "runs_bad_payload"), (self.RUNS, {"workflow_runs": [None]}, "runs_bad_payload"),
            (self.JOBS, 403, "jobs_http_403"), (self.JOBS, 404, "jobs_http_404"), (self.JOBS, TimeoutError(), "jobs_no_answer"),
            (self.JOBS, {"jobs": [job(steps=None)]}, "jobs_bad_payload"),
        ):
            good, self.replies[path] = self.replies[path], reply
            rc, plan, log, summary = self.plan()
            self.replies[path] = good
            line = "pr=7 head=%s claude=unknown why=%s" % (head, why)
            self.assertEqual(log, [
                "review-loop-sweep: pr=7 head=%s plan=none why=codex_completed_no_ci" % head,
                "review-loop-sweep: " + line,
                "review-loop-sweep: claude_unknown=1",
                "dependabot: open=0 behind=0 unresponsive=0 stale_30d=0",
                "review-loop-sweep: planned=0 deferred=0 dropped_prs=0 read_errors=0",
            ], why)
            self.assertIn("- `%s`\n- `claude_unknown=1`\n" % line, summary)
            self.assertEqual((rc, plan["items"], plan["claude_unknown"], plan["read_errors"]), (0, [], 1, 0), why)

    def test_a_normal_run_prints_what_it_always_printed(self):
        self.after_the_gate_event()
        want = [
            "review-loop-sweep: pr=7 head=%s plan=ready_unmerged why=owner" % tsw.HEAD[:12],
            "dependabot: open=0 behind=0 unresponsive=0 stale_30d=0",
            "review-loop-sweep: planned=1 deferred=0 dropped_prs=0 read_errors=0",
        ]
        for runs in (self.good, {"workflow_runs": []}):  # reviewed; no run at all is "missing", not "unknown"
            self.replies[self.RUNS] = runs
            rc, plan, log, summary = self.plan()
            self.assertEqual((rc, log), (0, want))
            self.assertNotIn("claude_unknown", plan)
            self.assertNotIn("claude", summary)

    def test_it_is_said_also_when_the_gate_event_is_sent_again(self):
        self.replies[self.RUNS] = 500
        _rc, plan, log, _summary = self.plan()
        self.assertEqual([i["mode"] for i in plan["items"]], ["gate"])
        self.assertIn("review-loop-sweep: claude_unknown=1", log)

    def test_nothing_is_said_when_the_claude_review_is_not_read(self):
        self.replies[self.RUNS] = 500
        self.assertNotIn("claude", "\n".join(self.plan(mode="codex")[2]))
        self.pr["head"] = dict(self.pr["head"], repo={"full_name": "mallory/widgets"})  # a fork
        self.assertNotIn("claude", "\n".join(self.plan()[2]))

    def test_missing_pr_facts_have_their_own_reason(self):
        got = cr.gather(None, REPO, {"pr": 1, "head_sha": HEAD, "head_ref": "feature", "created_at": NOW, "files": None})
        self.assertEqual((got["status"], got["unknown_why"]), (cr.UNKNOWN, "pr_facts"))


if __name__ == "__main__":
    unittest.main()
