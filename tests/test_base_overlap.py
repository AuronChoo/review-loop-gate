"""Base overlap: a later-merged PR that changes a file the base also changed must update its base and rerun
the gate (sweep rebase_required, auto-merge base_overlap / base_overlap_unknown). Fixtures only, no network.

Scenario: PR X and PR Y both change docs/agents/triage-labels.md; X merges first, so Y is behind its base
by one commit and shares that file with it.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helpers  # noqa: E402,F401  (puts the package on sys.path)

import run_gate  # noqa: E402
import test_auto_merge as tam  # noqa: E402
import test_sweep as tsw  # noqa: E402
from review_loop_gate import auto_merge as am  # noqa: E402
from review_loop_gate import sweep, sweep_facts  # noqa: E402
from review_loop_gate.github_facts import ApiError  # noqa: E402

SHARED = "docs/agents/triage-labels.md"
NOW, H = tsw.NOW, tsw.H


def compare(ahead_by, files):
    """GET compare/{head}...{base}: ahead_by = base commits the head lacks, files = base changes since the split."""
    return {"ahead_by": ahead_by, "behind_by": 1, "files": [f if isinstance(f, dict) else {"filename": f} for f in files]}


class Reader(object):
    def __init__(self, routes):
        self.routes, self.paths = routes, []

    def __call__(self, path):
        self.paths.append(path)
        if path not in self.routes:
            raise ApiError("not found")
        return self.routes[path]


def overlap(reply, pr_files=({"filename": SHARED}, {"filename": "src/app.py"}), base_ref="main"):
    path = "/repos/acme/widgets/compare/%s...main" % ("a" * 40)
    reader = Reader({} if reply is None else {path: reply})
    got = sweep_facts.base_overlap(reader, "acme/widgets", base_ref, "a" * 40, list(pr_files))
    return got, reader.paths


class BaseOverlapFacts(unittest.TestCase):
    def test_behind_with_shared_file(self):
        got, paths = overlap(compare(1, [SHARED, "README.md"]))
        self.assertEqual(got, (1, [SHARED]))
        self.assertEqual(paths, ["/repos/acme/widgets/compare/%s...main" % ("a" * 40)])

    def test_behind_without_shared_file(self):
        self.assertEqual(overlap(compare(3, ["README.md", "src/other.py"]))[0], (3, []))

    def test_up_to_date_ignores_files(self):
        # base merged or rebased into the head: nothing the base changed is missing from the head
        self.assertEqual(overlap(compare(0, [SHARED]))[0], (0, []))

    def test_renames_match_both_names(self):
        base_renamed = compare(1, [{"filename": "docs/new.md", "previous_filename": SHARED}])
        self.assertEqual(overlap(base_renamed)[0], (1, [SHARED]))
        pr_renamed = [{"filename": "docs/moved.md", "previous_filename": "docs/old.md"}]
        self.assertEqual(overlap(compare(1, ["docs/old.md"]), pr_renamed)[0], (1, ["docs/old.md"]))

    def test_compare_cap_is_unknown(self):
        files = [SHARED] + ["f%03d.txt" % i for i in range(sweep_facts.COMPARE_FILE_CAP - 1)]
        self.assertEqual(overlap(compare(5, files))[0], (5, None))
        self.assertEqual(overlap(compare(5, files[:-1]))[0], (5, [SHARED]))

    def test_unreadable_is_unknown(self):
        self.assertEqual(overlap(None)[0], (None, None))
        self.assertEqual(overlap({"ahead_by": "1"})[0], (None, None))
        self.assertEqual(overlap({"ahead_by": True, "files": []})[0], (None, None))
        self.assertEqual(overlap({"ahead_by": 2})[0], (2, None))
        self.assertEqual(overlap({"ahead_by": 2, "files": [{"name": SHARED}]})[0], (2, None))
        self.assertEqual(overlap(compare(1, [SHARED]), base_ref=None), ((None, None), []))


def sweep_facts_y(**kw):
    """PR Y after X merged: reviewed, green, mergeable, 5h since the review."""
    return tsw.facts(behind_by=1, base_overlap=[SHARED], **kw)


class SweepRebaseRequired(unittest.TestCase):
    def test_behind_with_overlap_requires_rebase_and_nothing_else(self):
        self.assertEqual(tsw.types(sweep_facts_y(marker_updated_at=NOW - 7 * H)), ["rebase_required"])
        # tiers that need approval get no approval_needed either
        self.assertEqual(tsw.types(sweep_facts_y(marker_updated_at=NOW - 7 * H, tier=3)), ["rebase_required"])
        # before conflict_hours (6h) nothing, and still no ready_unmerged / approval_needed
        self.assertEqual(tsw.types(sweep_facts_y()), [])
        self.assertEqual(tsw.types(sweep_facts_y(tier=3)), [])

    def test_event_names_the_shared_files(self):
        event = tsw.planned(sweep_facts_y(marker_updated_at=NOW - 7 * H))
        self.assertEqual((event["type"], event["audience"]), ("rebase_required", "owner"))
        self.assertIn("behind by 1; shared files: %s" % SHARED, event["summary"])
        many = ["d/%d.md" % i for i in range(7)]
        event = tsw.planned(tsw.facts(behind_by=2, base_overlap=many, marker_updated_at=NOW - 7 * H))
        self.assertIn("d/4.md and 2 more)", event["summary"])

    def test_reminds_like_other_owner_events(self):
        f = sweep_facts_y(marker_updated_at=NOW - 7 * H, ledger={"rebase_required": [NOW - 13 * H]})
        self.assertEqual(tsw.planned(f)["attempt"], 2)
        f["ledger"]["rebase_required"].append(NOW - 1 * H)
        self.assertIsNone(tsw.planned(f))

    def test_updated_head_lands_again(self):
        self.assertEqual(tsw.types(tsw.facts(behind_by=0, base_overlap=[])), ["ready_unmerged"])
        self.assertEqual(tsw.types(tsw.facts(behind_by=0, base_overlap=[], tier=3)), ["approval_needed"])

    def test_behind_without_overlap_does_not_block(self):
        self.assertEqual(tsw.types(tsw.facts(behind_by=4, base_overlap=[])), ["ready_unmerged"])

    def test_unknown_is_left_to_auto_merge(self):
        self.assertEqual(tsw.types(tsw.facts(behind_by=4, base_overlap=None)), ["ready_unmerged"])
        self.assertEqual(tsw.types(tsw.facts(behind_by=None, base_overlap=None)), ["ready_unmerged"])

    def test_mergeable_false_keeps_merge_conflict(self):
        got = tsw.types(sweep_facts_y(mergeable=False, marker_updated_at=NOW - 7 * H))
        self.assertEqual(got, ["merge_conflict"])

    def test_type_is_declared(self):
        self.assertEqual(sweep.TYPES["rebase_required"], (sweep.OWNER, sweep.REMIND))
        self.assertIn("rebase", sweep.SUMMARY["rebase_required"])


class AutoMergeBaseOverlap(unittest.TestCase):
    def test_behind_with_overlap_blocks(self):
        v = tam.verdict(tam.facts(behind_by=1, base_overlap=[SHARED]))
        self.assertEqual((v["decision"], v["reason"], v["reasons"]), ("skip", "base_overlap", ["base_overlap"]))

    def test_behind_with_unknown_overlap_blocks(self):
        for f in (tam.facts(behind_by=5, base_overlap=None), tam.facts(behind_by=None, base_overlap=None),
                  tam.facts(behind_by=1, base_overlap=[None])):
            self.assertEqual(tam.reason(f), "base_overlap_unknown")
        facts = tam.facts()
        del facts["behind_by"]
        self.assertEqual(tam.reason(facts), "base_overlap_unknown")

    def test_behind_without_overlap_merges(self):
        self.assertEqual(tam.verdict(tam.facts(behind_by=4, base_overlap=[]))["decision"], "merge")

    def test_updated_head_merges(self):
        self.assertEqual(tam.verdict(tam.facts(behind_by=0, base_overlap=[]))["decision"], "merge")
        self.assertEqual(tam.verdict(tam.facts(behind_by=0, base_overlap=None))["decision"], "merge")

    def test_mergeable_false_keeps_merge_conflict(self):
        v = tam.verdict(tam.facts(mergeable=False, behind_by=1, base_overlap=[SHARED]))
        self.assertEqual((v["reason"], v["reasons"]), ("merge_conflict", ["merge_conflict", "base_overlap"]))

    def test_reasons_declared(self):
        self.assertLessEqual({"base_overlap", "base_overlap_unknown"}, am.REASONS)


class AutoMergeEndToEnd(unittest.TestCase):
    """run_gate auto-merge against a fake GitHub: the compare read feeds the decision."""

    def run_it(self, gh):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out):
            rc = run_gate.main(["auto-merge"], env=tam.env(GITHUB_STEP_SUMMARY=os.path.join(tmp, "s.md")), http=gh)
        return rc, out.getvalue()

    def result(self, out, n):
        (line,) = [l for l in out.splitlines() if " pr=%d head=" % n in l]
        return line.rsplit("result=", 1)[1]

    def test_cases(self):
        gh = tam.FakeGitHub()
        gh.add_pr(1, [SHARED, "src/y.py"], compare=compare(1, [SHARED]))  # Y after X merged
        gh.add_pr(2, [SHARED], head="1" * 40, compare=compare(0, []))  # Y after updating its base
        gh.add_pr(3, ["src/z.py"], head="2" * 40, compare=compare(2, [SHARED]))  # behind, nothing shared
        cap = ["f%03d.txt" % i for i in range(300)]
        gh.add_pr(4, ["src/w.py"], head="3" * 40, compare=compare(9, cap))  # compare file cap
        rc, out = self.run_it(gh)
        self.assertEqual(rc, 0)
        self.assertEqual(self.result(out, 1), "skip:base_overlap")
        self.assertEqual(self.result(out, 2), "merged")
        self.assertEqual(self.result(out, 3), "merged")
        self.assertEqual(self.result(out, 4), "skip:base_overlap_unknown")
        self.assertEqual(sorted(p[0] for p in gh.puts), [2, 3])
        compares = [p for m, p in gh.calls if "/compare/" in p]
        self.assertIn("/repos/%s/compare/%s...main" % (tam.REPO, tam.HEAD), compares)
        summaries = {c[1]: c[2]["body"] for c in gh.comments()}
        self.assertTrue(any("- base: up to date" in body for body in summaries.values()), summaries)
        self.assertTrue(any("- base: behind by 2 commit(s), no file changed on both sides" in body
                            for body in summaries.values()), summaries)


class SweepEndToEnd(unittest.TestCase):
    """run_gate sweep-plan against a fake GitHub: Y behind with a shared file plans rebase_required."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plan = os.path.join(self.tmp.name, "plan.json")
        self.gh = tsw.FakeGitHub()
        route = "/repos/%s/pulls/7" % tsw.REPO
        pr = dict(self.gh.routes[route], base={"ref": "main", "repo": {"full_name": tsw.REPO}})
        self.gh.routes[route] = pr
        # Codex finished with nothing unresolved 7h ago
        comments = self.gh.routes["/repos/%s/issues/7/comments" % tsw.REPO]
        comments[0]["body"] = (tsw.CODEX_SUMMARY % tsw.HEAD).replace("true", "false")
        comments[0]["updated_at"] = tsw.iso(NOW - 7 * H)
        self.gh.routes["/repos/%s/pulls/7/files" % tsw.REPO] = [{"filename": SHARED}]

    def tearDown(self):
        self.tmp.cleanup()

    def plan_types(self, reply):
        self.gh.routes["/repos/%s/compare/%s...main" % (tsw.REPO, tsw.HEAD)] = reply
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                # the first plan replays the gate notification this head missed; once delivered, the
                # second plan holds only sweep events
                rc = run_gate.main(["sweep-plan", "--out", self.plan], env=tsw.env(), http=self.gh)
                self.assertEqual(rc, 0)
                with open(self.plan, encoding="utf-8") as fh:
                    plan = json.load(fh)
                if [i["mode"] for i in plan["items"]] != ["gate"]:
                    break
                run_gate.main(["sweep-deliver", "--in", self.plan], env=tsw.env(), http=self.gh)
        return [(i["payload"]["pr"], i["payload"].get("type")) for i in plan["items"] if i["mode"] == "sweep"]

    def test_behind_with_overlap(self):
        self.assertEqual(self.plan_types(compare(1, [SHARED])), [(7, "rebase_required")])

    def test_updated(self):
        self.assertEqual(self.plan_types(compare(0, [])), [(7, "ready_unmerged")])

    def test_behind_without_overlap(self):
        self.assertEqual(self.plan_types(compare(1, ["README.md"])), [(7, "ready_unmerged")])


if __name__ == "__main__":
    unittest.main()
