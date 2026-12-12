import contextlib
import io
import json
import os
import tempfile
import unittest

from test_sweep import CODEX, CODEX_GQL, CODEX_SUMMARY, H, HEAD, NOW, OLD, REPO, FakeGitHub, cfg, env, facts, iso, marker, planned, types

from review_loop_gate import sweep, sweep_facts  # noqa: E402

import run_gate  # noqa: E402

BOT = {"login": "dependabot[bot]", "type": "Bot"}
C1, C2 = "1" * 40, "2" * 40
KEYS = ("max_total_lines", "max_fix_round_lines", "max_new_files_per_round", "nonconverging_rounds")
ALL_ON = "max_total_lines=600,max_fix_round_lines=150,max_new_files_per_round=3,nonconverging_rounds=2"
FAR_ABOVE = dict(counted_lines=10 ** 6, fix_round={"lines": 10 ** 6, "new_files": 10 ** 4}, round_findings=[1, 2, 3, 4, 5, 6])

# breaker type, threshold setting, facts past the threshold, measured value there, facts that stay quiet
CASES = (
    ("breaker_line_bloat", "max_total_lines=600", dict(counted_lines=601), 601, dict(counted_lines=600)),
    ("breaker_fix_round_bloat", "max_fix_round_lines=150", dict(fix_round={"lines": 151, "new_files": 0}), 151, dict(fix_round={"lines": 150, "new_files": 0})),
    ("breaker_new_files", "max_new_files_per_round=3", dict(fix_round={"lines": 0, "new_files": 4}), 4, dict(fix_round={"lines": 0, "new_files": 3})),
    ("breaker_non_convergence", "nonconverging_rounds=3", dict(round_findings=[5, 2, 2, 3]), 3, dict(round_findings=[5, 2, 3])),
)


class Thresholds(unittest.TestCase):
    def test_off_by_default_and_zero_accepted(self):
        self.assertEqual([cfg().t[k] for k in KEYS], [0, 0, 0, 0])
        c = cfg(thresholds=ALL_ON)
        self.assertEqual([c.t[k] for k in KEYS], [600, 150, 3, 2])
        c = cfg(thresholds=",".join(k + "=0" for k in KEYS))
        self.assertEqual([c.t[k] for k in KEYS], [0, 0, 0, 0])

    def test_ranges(self):
        c = cfg(thresholds="max_total_lines=99999,max_fix_round_lines=1,max_new_files_per_round=200,nonconverging_rounds=10")
        self.assertEqual([c.t[k] for k in KEYS], [99999, 1, 200, 10])
        bad = (
            "max_total_lines=100000",
            "max_fix_round_lines=-1",
            "max_new_files_per_round=201",
            "nonconverging_rounds=1",
            "nonconverging_rounds=11",
            "ready_hours=0",
            "max_reminders=0",
        )
        for entry in bad:
            with self.assertRaises(sweep.ConfigError, msg=entry):
                cfg(thresholds=entry)


class Breakers(unittest.TestCase):
    def test_off_by_default_even_far_above(self):
        f = facts(**FAR_ABOVE)
        self.assertEqual(types(f), ["ready_unmerged"])
        self.assertIsNone(planned(f)["breaker"])

    def test_fires_above_the_threshold_and_not_at_it(self):
        for kind, setting, over, value, quiet in CASES:
            c = cfg(thresholds=setting)
            self.assertEqual(types(facts(**over), c), [kind], kind)
            self.assertEqual(types(facts(**quiet), c), ["ready_unmerged"], kind)

    def test_event_shape(self):
        normal = planned(facts())
        self.assertIsNone(normal["breaker"])
        for kind, setting, over, value, _quiet in CASES:
            name, threshold = setting.split("=")
            e = planned(facts(**over), cfg(thresholds=setting))
            self.assertEqual((e["type"], e["audience"], e["schema"]), (kind, "escalate", "review-loop-sweep.v1"))
            self.assertEqual(e["breaker"], {"name": name, "value": value, "threshold": int(threshold)})
            self.assertEqual(sorted(e), sorted(normal))
            self.assertTrue(sweep.EVENT_ID_RE.match(e["event_id"]))
            self.assertTrue(e["summary"].endswith("(%s: %d, threshold %s)." % (name, value, threshold)), e["summary"])

    def test_all_four_in_table_order(self):
        self.assertEqual(
            types(facts(**FAR_ABOVE), cfg(thresholds=ALL_ON)),
            ["breaker_line_bloat", "breaker_fix_round_bloat", "breaker_new_files", "breaker_non_convergence"],
        )

    def test_once_per_head_and_owner_reminders_stay_quiet(self):
        c = cfg(thresholds="max_total_lines=600")
        f = facts(counted_lines=742)
        self.assertEqual(planned(f, c)["type"], "breaker_line_bloat")
        f["ledger"] = {"breaker_line_bloat": [NOW - 100 * H]}
        self.assertIsNone(planned(f, c))
        # the same head without the breaker would get the owner reminder
        self.assertEqual(planned(f)["type"], "ready_unmerged")
        # an approval tier still asks for approval after the breaker went out
        f = facts(counted_lines=742, tier=3, ledger={"breaker_line_bloat": [NOW - H]})
        self.assertEqual(types(f, c), ["breaker_line_bloat", "approval_needed"])
        self.assertEqual(planned(f, c)["type"], "approval_needed")

    def test_never_for_dependabot_or_draft(self):
        c = cfg(thresholds=ALL_ON)
        self.assertEqual(types(facts(author=BOT, **FAR_ABOVE), c), ["ready_unmerged"])
        self.assertEqual(types(facts(draft=True, updated_at=NOW - 49 * H, **FAR_ABOVE), c), ["draft_idle"])
        person = {"login": "someone", "type": "User"}
        self.assertEqual(types(facts(author=person, **FAR_ABOVE), c)[0], "breaker_line_bloat")

    def test_unknown_values_send_nothing(self):
        c = cfg(thresholds=ALL_ON)
        cases = (
            facts(),
            facts(counted_lines=None, fix_round=None, round_findings=None),
            facts(counted_lines="900", fix_round={"lines": "900", "new_files": None}, round_findings=[True, True]),
            facts(fix_round={}, round_findings=[3, -1, 4]),
        )
        for f in cases:
            self.assertEqual(types(f, c), ["ready_unmerged"])

    def test_round_cap_escalations_lead_and_owner_types_are_replaced(self):
        c = cfg(thresholds="nonconverging_rounds=2")
        stuck = dict(round_findings=[2, 2])
        b = "breaker_non_convergence"
        f = facts(reviewed=[C1, C2, "3" * 40, HEAD], **stuck)
        self.assertEqual(types(f, c), ["over_round_cap", b])
        f = facts(reviewed=[C1, C2, "3" * 40, "4" * 40], marker=marker("4" * 40), head_pushed_at=NOW - H, **stuck)
        self.assertEqual(types(f, c), ["over_round_cap", "round_cap_new_head", b])
        f = facts(reviewed=[C1, C2, HEAD], p1_open=1, **stuck)
        self.assertEqual(types(f, c), ["round_cap_p1", b])
        self.assertEqual(planned(f, c)["type"], "round_cap_p1")
        f["ledger"] = {"round_cap_p1": [NOW]}
        self.assertEqual(planned(f, c)["type"], b)
        owner_cases = (
            (facts(marker=marker(any_=True, unresolved=True), marker_updated_at=NOW - 4 * H, **stuck), ["findings_unaddressed"]),
            (facts(reviewed=[OLD], marker=marker(OLD), head_pushed_at=NOW - 3 * H, **stuck), ["codex_request", "codex_unresponsive"]),
            (facts(reviewed=[C1, C2, HEAD], marker=marker(any_=True, unresolved=True), **stuck), ["round_cap_reached"]),
        )
        for f, before in owner_cases:
            self.assertEqual(types(f), before)
            self.assertEqual(types(f, c), [b])


class NonconvergingRun(unittest.TestCase):
    def test_examples(self):
        cases = (
            ([3, 3], 2), ([5, 3, 3, 4], 3), ([3, 2], 1), ([0, 0], 0), ([2, 0, 1], 2),
            ([0, 2], 2), ([4], 1), ([], 0), (None, 0), ([1, True], 0), ([2, -1, 3], 0),
        )
        for counts, want in cases:
            self.assertEqual(sweep.nonconverging_run(counts), want, counts)


class CountedFile(unittest.TestCase):
    def test_rule(self):
        counted = (
            "src/app.py", "lib/testing.py", "src/tests.py", "src/contest/x.py", "docsite/index.html",
            "package.json", "go.mod", "src/spec_helper.rb", "Makefile", "src/lockfile.py",
        )
        excluded = (
            None, 7, "docs/guide.txt", "tests/test_app.py", "pkg/tests/unit.py", "src/test/Main.java",
            "web/app.test.ts", "web/app.spec.js", "README.md", "src/notes.md", "package-lock.json",
            "web/pnpm-lock.yaml", "yarn.lock", "poetry.lock", "uv.lock", "crates/x/Cargo.lock", "go.sum",
        )
        for path in counted:
            self.assertTrue(sweep.counted_file(path), path)
        for path in excluded:
            self.assertFalse(sweep.counted_file(path), path)


class CountedLines(unittest.TestCase):
    def test_sum_over_counted_files(self):
        files = [
            {"filename": "src/app.py", "additions": 10, "deletions": 5},
            {"filename": "tests/test_app.py", "additions": 500, "deletions": 0},
            {"filename": "docs/x.txt", "additions": "n/a"},
            {"filename": "lib/b.py", "additions": 0, "deletions": 7},
        ]
        self.assertEqual(sweep_facts.counted_lines(files), 22)
        self.assertEqual(sweep_facts.counted_lines(files, ("additions",)), 10)
        self.assertEqual(sweep_facts.counted_lines([]), 0)

    def test_unusable_entries_give_none(self):
        good = {"filename": "src/app.py", "additions": 1, "deletions": 1}
        bad = (
            None,
            {"files": []},
            [good, None],
            [good, {"additions": 1, "deletions": 1}],
            [good, {"filename": "a.py", "additions": True, "deletions": 0}],
            [good, {"filename": "a.py", "additions": -1, "deletions": 0}],
            [good, {"filename": "a.py", "additions": 1}],
        )
        for files in bad:
            self.assertIsNone(sweep_facts.counted_lines(files), files)


def commit(sha, parents=1):
    return {"sha": sha, "parents": [{"sha": "0" * 40}] * parents}


COMPARE_FILES = [
    {"filename": "src/a.py", "status": "added", "additions": 40, "deletions": 0},
    {"filename": "src/b.py", "status": "modified", "additions": 12, "deletions": 30},
    {"filename": "src/c.py", "status": "renamed", "additions": 3, "deletions": 0},
    {"filename": "tests/test_a.py", "status": "added", "additions": 90, "deletions": 0},
    {"filename": "docs/a.txt", "status": "added", "additions": 20, "deletions": 0},
    {"filename": "uv.lock", "status": "added", "additions": 300, "deletions": 0},
]


class FixRound(unittest.TestCase):
    def run_fix(self, commits, reviewed, reply=None):
        calls = []

        def get(path):
            calls.append(path)
            if isinstance(reply, Exception):
                raise reply
            return {"files": COMPARE_FILES} if reply is None else reply

        return sweep_facts.fix_round(get, REPO, commits, reviewed, HEAD), calls

    def test_measures_from_the_latest_reviewed_pr_commit(self):
        commits = [commit(C1), commit(C2), commit(HEAD)]
        got, calls = self.run_fix(commits, [C2[:10], C1])
        self.assertEqual(got, {"lines": 55, "new_files": 1})
        self.assertEqual(calls, ["/repos/%s/compare/%s...%s" % (REPO, C2, HEAD)])
        # a merge commit before the base does not matter
        got, calls = self.run_fix([commit(C1, parents=2), commit(C2), commit(HEAD)], [C2])
        self.assertEqual(got, {"lines": 55, "new_files": 1})

    def test_not_applicable(self):
        commits = [commit(C1), commit(C2), commit(HEAD)]
        for reviewed in ([C1, HEAD], [HEAD[:12]], [], [OLD]):
            got, calls = self.run_fix(commits, reviewed)
            self.assertEqual((got, calls), (None, []), reviewed)

    def test_merge_or_unknown_parents_after_the_base(self):
        for later in ([commit(C2, parents=2), commit(HEAD)], [commit(C2), commit(HEAD, parents=0)], [commit(C2), {"sha": HEAD}], [None, commit(HEAD)]):
            got, calls = self.run_fix([commit(C1)] + later, [C1])
            self.assertEqual((got, calls), (None, []), later)

    def test_read_failure_or_odd_payload(self):
        commits = [commit(C1), commit(HEAD)]
        odd = (
            sweep_facts.ApiError("x", 404),
            [],
            {},
            {"files": None},
            {"files": [None]},
            {"files": [{"filename": "src/a.py", "status": "added"}]},
        )
        for reply in odd:
            got, calls = self.run_fix(commits, [C1], reply)
            self.assertIsNone(got, reply)
            self.assertEqual(len(calls), 1)


def rc(sha, login=CODEX, reply_to=None):
    c = {"user": {"login": login}, "original_commit_id": sha, "body": "![P2 Badge](x)"}
    if reply_to is not None:
        c["in_reply_to_id"] = reply_to
    return c


class RoundFindings(unittest.TestCase):
    def test_grouping(self):
        comments = [
            rc(C1), rc(C1), rc(HEAD), rc(HEAD, login=CODEX_GQL),
            rc(C1, reply_to=11), rc(C2, login="someone"), rc("9" * 40, login="someone"),
            {"user": "not-an-object", "original_commit_id": "9" * 40},
        ]
        self.assertEqual(sweep_facts.round_findings(comments, [C1, C2, HEAD[:10]], [C1, C2, HEAD]), [2, 0, 2])
        self.assertEqual(sweep_facts.round_findings([], [], [C1, HEAD]), [])

    def test_not_judgeable(self):
        full = [C1, C2, HEAD]
        self.assertIsNone(sweep_facts.round_findings([rc("9" * 40)], [C1, HEAD], full))
        self.assertIsNone(sweep_facts.round_findings([rc(C2)], [C1, HEAD], full))
        self.assertIsNone(sweep_facts.round_findings([rc(None)], [C1, HEAD], full))
        self.assertIsNone(sweep_facts.round_findings(["x"], [C1, HEAD], full))
        # a reviewed commit is no longer in the PR (force push)
        self.assertIsNone(sweep_facts.round_findings([rc(HEAD)], [OLD, HEAD], full))


class RecordingGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.paths = []

    def __call__(self, method, url, headers, body=None):
        self.paths.append(url)
        return super().__call__(method, url, headers, body)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plan = os.path.join(self.tmp.name, "plan.json")
        self.gh = RecordingGitHub()
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        self.tmp.cleanup()

    def run_plan(self, **kw):
        rc_ = run_gate.main(["sweep-plan", "--out", self.plan], env=env(**kw), http=self.gh)
        with open(self.plan, encoding="utf-8") as fh:
            return rc_, json.load(fh)

    def compares(self):
        return [u for u in self.gh.paths if "/compare/" in u]

    def fix_round_pr(self):
        """PR 7: Codex reviewed C1; the unreviewed head adds 200 counted lines and a 400-line test file."""
        r = "/repos/%s" % REPO
        self.gh.routes["%s/issues/7/comments" % r][0]["body"] = CODEX_SUMMARY % C1
        self.gh.routes["%s/pulls/7/reviews" % r] = [{"user": {"login": CODEX}, "commit_id": C1, "body": "x"}]
        self.gh.routes["%s/pulls/7/comments" % r] = [rc(C1)]
        self.gh.routes["%s/pulls/7/commits" % r] = [
            dict(commit(C1), commit={"committer": {"date": iso(NOW - 12 * H)}}),
            dict(commit(HEAD), commit={"committer": {"date": iso(NOW - 10 * H)}}),
        ]
        self.gh.routes["%s/compare/%s...%s" % (r, C1, HEAD)] = {
            "files": [
                {"filename": "src/app.py", "status": "modified", "additions": 200, "deletions": 3},
                {"filename": "tests/test_app.py", "status": "added", "additions": 400, "deletions": 0},
            ]
        }

    def test_default_thresholds_read_no_compare_and_plan_as_before(self):
        rc_, plan = self.run_plan()
        self.assertEqual((rc_, [i["mode"] for i in plan["items"]]), (0, ["gate"]))
        self.assertEqual(run_gate.main(["sweep-deliver", "--in", self.plan], env=env(), http=self.gh), 0)
        rc_, plan = self.run_plan()
        self.assertEqual([(i["payload"]["type"], i["payload"]["breaker"]) for i in plan["items"]], [("findings_unaddressed", None)])
        self.fix_round_pr()
        rc_, plan = self.run_plan()
        self.assertEqual([i["payload"]["type"] for i in plan["items"]], ["codex_request"])
        # breakers that need no compare do not read it either
        self.run_plan(REVIEW_LOOP_THRESHOLDS="max_total_lines=600,nonconverging_rounds=2")
        self.assertEqual(self.compares(), [])

    def test_fix_round_breaker_planned_once(self):
        self.fix_round_pr()
        rc_, plan = self.run_plan(REVIEW_LOOP_THRESHOLDS="max_fix_round_lines=150")
        self.assertEqual(rc_, 0)
        self.assertEqual(len(plan["items"]), 1)
        item = plan["items"][0]
        self.assertEqual(item["context"], "review-loop/sweep-breaker_fix_round_bloat")
        self.assertEqual(item["payload"]["audience"], "escalate")
        self.assertEqual(item["payload"]["breaker"], {"name": "max_fix_round_lines", "value": 200, "threshold": 150})
        self.assertEqual(self.compares(), ["https://api.github.com/repos/%s/compare/%s...%s" % (REPO, C1, HEAD)])
        self.assertEqual(run_gate.main(["sweep-deliver", "--in", self.plan], env=env(), http=self.gh), 0)
        self.assertEqual(self.gh.statuses[-1]["context"], "review-loop/sweep-breaker_fix_round_bloat")
        rc_, plan = self.run_plan(REVIEW_LOOP_THRESHOLDS="max_fix_round_lines=150")
        self.assertEqual(plan["items"], [])

    def test_compare_failure_sends_nothing_and_is_not_a_read_error(self):
        self.fix_round_pr()
        del self.gh.routes["/repos/%s/compare/%s...%s" % (REPO, C1, HEAD)]
        rc_, plan = self.run_plan(REVIEW_LOOP_THRESHOLDS="max_fix_round_lines=150")
        self.assertEqual((rc_, plan["read_errors"]), (0, 0))
        self.assertEqual([i["payload"]["type"] for i in plan["items"]], ["codex_request"])
        self.assertEqual(len(self.compares()), 1)

    def test_dependabot_pr_never_reads_the_fix_round(self):
        self.fix_round_pr()
        self.gh.routes["/repos/%s/pulls/7" % REPO]["user"] = BOT
        rc_, plan = self.run_plan(REVIEW_LOOP_THRESHOLDS="max_fix_round_lines=150")
        self.assertEqual([i["payload"]["type"] for i in plan["items"]], ["codex_request"])
        self.assertEqual(self.compares(), [])


if __name__ == "__main__":
    unittest.main()
