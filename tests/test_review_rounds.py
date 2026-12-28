"""Review rounds: every commit Codex marked completed counts, also when a later edit of its summary
comment erased it (AuronChoo/agents#363), and an unreadable or partial edit history never merges."""

import contextlib
import io
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))
sys.path.insert(0, str(ROOT / "tests"))

import run_gate  # noqa: E402
import test_auto_merge as tam  # noqa: E402
import test_sweep as tsw  # noqa: E402
from review_loop_gate import auto_merge as am  # noqa: E402
from review_loop_gate import sweep, sweep_facts  # noqa: E402
from review_loop_gate.github_facts import ApiError  # noqa: E402

REPO, CODEX = tam.REPO, tam.CODEX
edits_page, marker_body = tam.edits_page, tam.marker_body

# The field case behind this fix (PR 353 of a caller repository): five completed Codex rounds (findings, clean, clean, findings, clean).
R1, R2, R3, R4, R5 = (prefix + "0" * 32 for prefix in ("2d1394b4", "9d2c9dea", "5e859372", "edfd483a", "af4a028b"))
ROUNDS = [R1, R2, R3, R4, R5]
FINDINGS = {R1, R4}  # Codex posts a PR review for these; a clean round only edits the summary comment
PR = 353
NODE = "IC_%d" % PR


def history(shas=ROUNDS):
    """Every version of the summary comment: per round a running marker, then the completed one."""
    out = []
    for sha in shas:
        out.append(marker_body(sha, status="in_progress"))
        out.append(marker_body(sha, unresolved=sha in FINDINGS))
    return out


T0, T1 = "2026-01-01T00:00:00Z", "2026-01-01T05:00:00Z"


def comment(body=None, node_id=NODE, created_at=T0, updated_at=T1):
    """The Codex summary comment as the REST API shows it; by default one that was edited."""
    return {"actor": CODEX, "node_id": node_id, "body": marker_body(R5) if body is None else body,
            "created_at": created_at, "updated_at": updated_at}


def poster(*replies):
    """An api_post that answers the edit-history query with `replies`, one per call, in order."""
    queue, calls = list(replies), []

    def post(path, obj):
        assert path == "/graphql" and "userContentEdits" in obj["query"], obj
        calls.append(obj["variables"])
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    post.calls = calls
    return post


class EditsPage(unittest.TestCase):
    def test_usable_page(self):
        self.assertEqual(sweep_facts.edits_page(edits_page(["a", "b"])), (["a", "b"], None, 2))
        self.assertEqual(sweep_facts.edits_page(edits_page(["a"], "c1", total=3)), (["a"], "c1", 3))
        self.assertEqual(sweep_facts.edits_page(edits_page([])), ([], None, 0))

    def test_unusable_pages(self):
        good = edits_page(["a"])
        conn = lambda **kw: {"data": {"node": {"userContentEdits": dict(good["data"]["node"]["userContentEdits"], **kw)}}}
        for name, reply in (
            ("not an object", None),
            ("errors only", {"errors": [{"message": "x"}]}),
            ("errors beside data", dict(good, errors=[{"message": "x"}])),
            ("node is null", {"data": {"node": None}}),
            ("node is not an issue comment", {"data": {"node": {}}}),
            ("no totalCount", {"data": {"node": {"userContentEdits": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}),
            ("odd totalCount", conn(totalCount="1")),
            ("no pageInfo", conn(pageInfo=None)),
            ("hasNextPage not a bool", conn(pageInfo={"hasNextPage": None})),
            ("next page without a cursor", conn(pageInfo={"hasNextPage": True, "endCursor": None})),
            ("nodes not a list", conn(nodes=None)),
            ("an edit without its body", conn(nodes=[{"diff": None}])),
            ("an edit that is not an object", conn(nodes=[None])),
        ):
            self.assertIsNone(sweep_facts.edits_page(reply), name)


class EditHistory(unittest.TestCase):
    def test_reads_every_page(self):
        post = poster(edits_page(["a"], "c1", total=3), edits_page(["b"], "c2", total=3), edits_page(["c"], total=3))
        self.assertEqual(sweep_facts.comment_edit_bodies(post, NODE), ["a", "b", "c"])
        self.assertEqual(post.calls, [{"id": NODE, "after": None}, {"id": NODE, "after": "c1"}, {"id": NODE, "after": "c2"}])

    def test_unreadable_history_is_none(self):
        for name, post in (
            ("api error", poster(ApiError("POST /graphql -> HTTP 502", status=502))),
            ("graphql errors", poster({"errors": [{"message": "x"}]})),
            ("comment not found", poster({"data": {"node": None}})),
        ):
            self.assertIsNone(sweep_facts.comment_edit_bodies(post, NODE), name)

    def test_incomplete_pagination_is_none(self):
        endless = lambda path, obj: edits_page(["a"], "again", total=99)
        for name, post, kw in (
            ("pages run out", endless, {"max_pages": 3}),
            ("next page without a cursor", poster({"data": {"node": {"userContentEdits": {
                "totalCount": 2, "pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": [{"diff": "a"}]}}}}), {}),
            ("second page fails", poster(edits_page(["a"], "c1", total=2), ApiError("x")), {}),
            ("second page has errors", poster(edits_page(["a"], "c1", total=2), {"errors": [{"message": "x"}]}), {}),
            ("fewer edits than totalCount", poster(edits_page(["a"], total=2)), {}),
            ("more edits than totalCount", poster(edits_page(["a", "b"], total=1)), {}),
        ):
            self.assertIsNone(sweep_facts.comment_edit_bodies(post, NODE, **kw), name)


class MarkerHistory(unittest.TestCase):
    def test_collects_every_completed_round_including_overwritten_ones(self):
        got = sweep_facts.marker_history(poster(edits_page(history())), [comment()], ROUNDS)
        self.assertEqual(got, (ROUNDS, True))

    def test_short_sha_resolves_to_the_pr_commit(self):
        post = poster(edits_page([marker_body(R2[:10]), marker_body(R5)]))
        self.assertEqual(sweep_facts.marker_history(post, [comment()], ROUNDS), ([R2, R5], True))

    def test_in_progress_versions_and_bodies_without_a_marker_are_not_rounds(self):
        now = marker_body(R2, status="failed")
        post = poster(edits_page(["Codex is thinking", marker_body(R1, status="in_progress"), now]))
        self.assertEqual(sweep_facts.marker_history(post, [comment(now)], ROUNDS), ([], True))

    def test_nothing_to_read_without_a_codex_marker_comment(self):
        never = poster()
        comments = [{"actor": "alice", "node_id": "IC_1", "body": marker_body(R1)}, {"actor": CODEX, "node_id": "IC_2", "body": "hello"}]
        self.assertEqual(sweep_facts.marker_history(never, comments, ROUNDS), ([], True))
        self.assertEqual(sweep_facts.marker_history(None, [], ROUNDS), ([], True))
        self.assertEqual(never.calls, [])

    def test_never_edited_comment_is_complete(self):
        never = comment(updated_at=T0)
        self.assertEqual(sweep_facts.marker_history(poster(edits_page([])), [never], ROUNDS), ([], True))

    def test_empty_history_of_an_edited_comment_is_incomplete(self):
        for name, c in (
            ("edited", comment()),
            ("no timestamps", {k: v for k, v in comment().items() if k not in ("created_at", "updated_at")}),
            ("no created_at", comment(created_at=None, updated_at=None)),
            ("empty timestamps", comment(created_at="", updated_at="")),
        ):
            self.assertEqual(sweep_facts.marker_history(poster(edits_page([])), [c], ROUNDS), ([], False), name)

    def test_history_without_the_current_body_is_incomplete(self):
        for name, bodies, want in (
            ("fragments without the marker", ["@@ -1 +1 @@", "+ Codex Review"], []),
            ("older versions only", history()[:-1], ROUNDS[:4]),
            ("the body with a changed character", [marker_body(R5) + " "], [R5]),
        ):
            for c in (comment(), comment(updated_at=T0)):
                self.assertEqual(sweep_facts.marker_history(poster(edits_page(bodies)), [c], ROUNDS), (want, False), name)

    def test_a_newer_edit_since_the_rest_read_is_still_complete(self):
        bodies = history() + [marker_body("f" * 40, status="in_progress")]
        self.assertEqual(sweep_facts.marker_history(poster(edits_page(bodies)), [comment()], ROUNDS), (ROUNDS, True))

    def test_the_same_commit_completed_twice_is_one_round(self):
        bodies = [marker_body(R4, unresolved=True), marker_body(R4, status="in_progress"), marker_body(R4), marker_body(R5)]
        got, complete = sweep_facts.marker_history(poster(edits_page(bodies)), [comment()], ROUNDS)
        self.assertEqual((sweep.rounds_of(got), complete), (2, True))

    def test_a_completed_commit_no_longer_in_the_pr_still_counts(self):
        gone = "ab" * 20  # force-pushed away after Codex finished it
        bodies = [marker_body(gone), marker_body(R5)]
        got, complete = sweep_facts.marker_history(poster(edits_page(bodies)), [comment()], [R4, R5])
        self.assertEqual((got, complete), ([gone, R5], True))

    def test_unreadable_history_is_incomplete(self):
        for name, post, c in (
            ("no graphql access", None, comment()),
            ("no node id", poster(), comment(node_id=None)),
            ("empty node id", poster(), comment(node_id="")),
            ("api error", poster(ApiError("x")), comment()),
            ("graphql errors", poster({"errors": [{"message": "x"}]}), comment()),
            ("partial pages", poster(edits_page(history()[:4], total=10)), comment()),
        ):
            self.assertEqual(sweep_facts.marker_history(post, [c], ROUNDS), ([], False), name)

    def test_unparsable_old_marker_is_incomplete_but_keeps_what_it_read(self):
        broken = "<!-- codex-review-state:v1 {not json -->"
        post = poster(edits_page([marker_body(R1, unresolved=True), broken, marker_body(R5)]))
        self.assertEqual(sweep_facts.marker_history(post, [comment()], ROUNDS), ([R1, R5], False))

    def test_every_marker_comment_is_read(self):
        post = poster(edits_page([marker_body(R1)]), {"errors": [{"message": "x"}]})
        got = sweep_facts.marker_history(post, [comment(), comment(node_id="IC_other")], ROUNDS)
        self.assertEqual(got, ([R1], False))
        self.assertEqual([v["id"] for v in post.calls], [NODE, "IC_other"])


class Evaluate(unittest.TestCase):
    def facts(self, **kw):
        base = dict(head_sha=R5, comments=[{"actor": CODEX, "body": marker_body(R5)}], reviewed=[R1, R4, R5])
        base.update(kw)
        return tam.facts(**base)

    def test_three_known_rounds_merge_only_when_the_history_is_complete(self):
        v = am.evaluate(self.facts(), tam.CFG)
        self.assertEqual((v["decision"], v["rounds"], v["round_cap"], v["rounds_complete"]), ("merge", 3, 3, True))
        for value in (False, None, "true", 1):
            v = am.evaluate(self.facts(reviewed_complete=value), tam.CFG)
            self.assertEqual((v["decision"], v["reason"], v["rounds_complete"]), ("skip", "review_rounds_unknown", False), value)
        f = self.facts()
        del f["reviewed_complete"]
        self.assertEqual(am.evaluate(f, tam.CFG)["reason"], "review_rounds_unknown")

    def test_five_rounds_are_over_the_cap_at_every_tier(self):
        for labels, cap in ((["risk:L0"], 1), (["risk:L1"], 2), ([], 3)):
            v = am.evaluate(self.facts(reviewed=ROUNDS, labels=labels), tam.CFG)
            self.assertEqual((v["decision"], v["reason"], v["rounds"], v["round_cap"]), ("skip", "over_round_cap", 5, cap))

    def test_over_the_cap_on_a_partial_count_is_still_over_the_cap(self):
        v = am.evaluate(self.facts(reviewed=ROUNDS[:4], reviewed_complete=False), tam.CFG)
        self.assertEqual((v["reason"], v["reasons"].count("review_rounds_unknown")), ("over_round_cap", 0))

    def test_caps_are_unchanged(self):
        self.assertEqual(am.ROUND_CAPS, {0: 1, 1: 2, 2: 3, 3: 3})
        self.assertEqual(sweep.ROUND_CAPS, am.ROUND_CAPS)
        self.assertIn("review_rounds_unknown", am.REASONS)


class FieldCase353(unittest.TestCase):
    """End to end against a fake GitHub: the PR as it stood when the gate merged it at "review rounds: 3"."""

    def setUp(self):
        self.gh = tam.FakeGitHub()
        self.tmp = tempfile.TemporaryDirectory()
        self.summary = os.path.join(self.tmp.name, "summary.md")
        self.gh.add_pr(PR, ["src/arena.py"], head=R5)
        self.gh.routes["/repos/%s/pulls/%d/commits" % (REPO, PR)] = [
            {"sha": sha, "parents": [{"sha": "p"}], "author": {"login": "alice"}, "committer": {"login": "alice"},
             "commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}}
            for sha in ROUNDS
        ]
        self.gh.routes["/repos/%s/pulls/%d/reviews" % (REPO, PR)] = [
            {"user": {"login": CODEX}, "commit_id": sha, "body": "Codex Review: here are some suggestions."} for sha in sorted(FINDINGS)
        ]
        self.gh.routes["/repos/%s/pulls/%d/comments" % (REPO, PR)] = [
            {"user": {"login": CODEX}, "original_commit_id": sha, "body": "![P2 Badge](x) nit"} for sha in sorted(FINDINGS)
        ]
        self.gh.edits[NODE] = edits_page(history())

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run_gate.main(["auto-merge"], env=tam.env(GITHUB_STEP_SUMMARY=self.summary), http=self.gh)
        self.out = out.getvalue()
        (self.line,) = [l for l in self.out.splitlines() if " pr=%d head=" % PR in l]
        return rc

    def merges(self):
        return [c for c in self.gh.calls if c[0] == "PUT" and c[1].endswith("/merge")]

    def gather(self):
        gh = run_gate.GitHub(tam.env(), self.gh)
        return sweep_facts.gather_pr(gh.get, REPO, PR, api_post=gh.post)

    def test_five_rounds_are_counted_and_the_pr_is_not_merged(self):
        self.assertEqual(self.run_it(), 0)
        self.assertTrue(self.line.endswith(" rounds=5 cap=3 result=skip:over_round_cap"), self.line)
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.gh.comments(), [])
        with open(self.summary) as fh:
            table = fh.read()
        self.assertIn("| PR | head | tier | labels | rounds | cap | result |", table)
        self.assertIn("| 5 | 3 | `skip:over_round_cap` |", table)

    def test_facts_hold_all_five_commits(self):
        f = self.gather()
        self.assertEqual(sorted(set(f["reviewed"])), sorted(ROUNDS))
        self.assertIs(f["reviewed_complete"], True)
        self.assertEqual(sweep.rounds_of(f["reviewed"]), 5)
        self.assertEqual(f["round_findings"], [1, 0, 0, 1, 0])

    def test_without_the_edit_history_the_old_sources_count_three(self):
        # The three sources before this fix: two PR reviews and the marker now on the comment.
        f = self.gather()
        old = sweep_facts.reviewed_commits(f["comments"], self.gh.routes["/repos/%s/pulls/%d/reviews" % (REPO, PR)], f["marker"], ROUNDS)
        self.assertEqual(sorted(set(old)), sorted([R1, R4, R5]))
        self.assertEqual(sweep.rounds_of(old), 3)

    def test_sweep_reads_the_same_set_and_escalates(self):
        f = self.gather()
        f["tier"] = 2
        cfg = sweep.Config(owner="alpha", approval_tiers="L3")
        self.assertEqual(sweep.classify(f, 1767225600 + 3600, cfg)[0], ("over_round_cap", 0))

    def test_unreadable_history_fails_closed(self):
        comments = "/repos/%s/issues/%d/comments" % (REPO, PR)
        stored = self.gh.routes[comments]
        cases = (
            ("graphql errors", {NODE: {"errors": [{"message": "Resource not accessible by integration"}]}}, stored),
            ("comment not found", {NODE: {"data": {"node": None}}}, stored),
            ("an edit lost its body", {NODE: {"data": {"node": {"userContentEdits": {
                "totalCount": 1, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"diff": None}]}}}}}, stored),
            ("no node id on the comment", {}, [{k: v for k, v in stored[0].items() if k != "node_id"}]),
        )
        for name, edits, route in cases:
            self.gh.edits, self.gh.routes[comments] = edits, route
            self.assertEqual(self.run_it(), 0, name)
            self.assertTrue(self.line.endswith(" rounds=unknown cap=3 result=skip:review_rounds_unknown"), (name, self.line))
            self.assertEqual(self.merges(), [], name)
            self.assertIs(self.gather()["reviewed_complete"], False, name)

    def test_history_that_does_not_match_the_comment_fails_closed(self):
        # Well-formed replies that would count 3 (the old sources) and merge if they were trusted.
        comments = "/repos/%s/issues/%d/comments" % (REPO, PR)
        self.gh.routes[comments] = [dict(self.gh.routes[comments][0], created_at=T0, updated_at=T1)]
        for name, reply in (
            ("edited comment, empty history", edits_page([])),
            ("fragments without the marker", edits_page(["@@ -1 +1 @@", "+ text"])),
            ("history without the current body", edits_page(history()[:2])),
        ):
            self.gh.edits = {NODE: reply}
            self.assertEqual(self.run_it(), 0, name)
            self.assertTrue(self.line.endswith(" rounds=unknown cap=3 result=skip:review_rounds_unknown"), (name, self.line))
            self.assertEqual(self.merges(), [], name)
        self.gh.edits = {NODE: edits_page(history())}
        self.assertEqual(self.run_it(), 0)
        self.assertTrue(self.line.endswith(" rounds=5 cap=3 result=skip:over_round_cap"), self.line)

    def test_incomplete_pagination_fails_closed(self):
        first = history()[:4]
        cases = (
            ("totalCount says more than was read", edits_page(first, total=10)),
            ("next page without a cursor", {"data": {"node": {"userContentEdits": {
                "totalCount": 10, "pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": [{"diff": b} for b in first]}}}}),
            ("second page unreadable", {"pages": {None: edits_page(first, "c1", total=10), "c1": {"errors": [{"message": "x"}]}}}),
            ("pages never end", {"pages": {None: edits_page(first, "c1", total=4000), "c1": edits_page(first, "c1", total=4000)}}),
        )
        for name, reply in cases:
            self.gh.edits = {NODE: reply}
            self.assertEqual(self.run_it(), 0, name)
            self.assertTrue(self.line.endswith(" rounds=unknown cap=3 result=skip:review_rounds_unknown"), (name, self.line))
            self.assertEqual(self.merges(), [], name)

    def test_complete_history_over_two_pages_counts_five(self):
        bodies = history()
        self.gh.edits = {NODE: {"pages": {None: edits_page(bodies[:6], "c1", total=10), "c1": edits_page(bodies[6:], total=10)}}}
        self.assertEqual(self.run_it(), 0)
        self.assertTrue(self.line.endswith(" rounds=5 cap=3 result=skip:over_round_cap"), self.line)

    def test_a_pr_within_the_cap_still_merges_and_prints_its_rounds(self):
        self.gh.routes["/repos/%s/pulls/%d/reviews" % (REPO, PR)] = []
        self.gh.routes["/repos/%s/pulls/%d/comments" % (REPO, PR)] = []
        self.gh.edits = {NODE: edits_page(history([R4, R5]))}
        self.assertEqual(self.run_it(), 0)
        self.assertTrue(self.line.endswith(" rounds=2 cap=3 result=merged"), self.line)
        self.assertEqual(len(self.merges()), 1)
        self.assertIn("review rounds: 2", self.gh.comments()[0][2]["body"])


H = 3600
NOW = 1767225600 + 10 * H  # 10h after T0


class SweepHistory(unittest.TestCase):
    """The sweep on the same facts: what it sends when the history is unreadable or names the head."""

    cfg = sweep.Config(owner="alpha", cc=["beta"], supervisor="gamma", approval_tiers="L3")

    def facts(self, **kw):
        f = tsw.facts(head_sha=R5, tier=2, reviewed=[R1, R4, R5], reviewed_now=[R1, R4, R5], marker=tsw.marker(R5),
                      marker_updated_at=NOW - 6 * H, head_pushed_at=NOW - 7 * H, updated_at=NOW - 6 * H)
        f.update(kw)
        return f

    def kinds(self, f):
        return [k for k, _age in sweep.classify(f, NOW, self.cfg)]

    def planned(self, f):
        got = sweep.plan_pr(f, NOW, self.cfg, tsw.REPO)
        return None if got is None else got[1]["type"]

    def test_unreadable_history_never_asks_to_land_or_for_another_round(self):
        for value in (False, None):
            ready = self.facts(reviewed_complete=value)
            self.assertEqual((self.kinds(ready), self.planned(ready)), ([], None), value)
            capped = self.facts(reviewed_complete=value, marker=tsw.marker(R5, any_=True, unresolved=True))
            self.assertEqual(self.kinds(capped), [], value)
            unreviewed = self.facts(reviewed_complete=value, reviewed=[R1], reviewed_now=[R1], marker=tsw.marker(R1))
            self.assertEqual(self.kinds(unreviewed), ["codex_unresponsive"], value)
            self.assertIsNone(self.planned(unreviewed), value)  # never sent: no codex_request went out first
        f = self.facts()
        del f["reviewed_complete"]
        self.assertEqual(self.kinds(f), [])

    def test_readable_history_sends_them_as_before(self):
        self.assertEqual(self.planned(self.facts()), "ready_unmerged")
        self.assertEqual(self.planned(self.facts(marker=tsw.marker(R5, any_=True, unresolved=True))), "round_cap_reached")
        self.assertEqual(self.planned(self.facts(reviewed=[R1], reviewed_now=[R1], marker=tsw.marker(R1))), "codex_request")

    def test_escalations_do_not_depend_on_a_readable_history(self):
        for value in (True, False):
            over = self.facts(reviewed=ROUNDS, reviewed_complete=value)
            self.assertEqual(self.planned(over), "over_round_cap", value)
            p1 = self.facts(reviewed_complete=value, p1_open=1)
            self.assertEqual(self.planned(p1), "round_cap_p1", value)
            new_head = self.facts(reviewed_complete=value, head_sha="f" * 40)
            self.assertEqual(self.planned(new_head), "round_cap_new_head", value)
            l3 = self.facts(reviewed_complete=value, tier=3)
            self.assertEqual(self.planned(l3), "approval_needed", value)

    def test_head_reviewed_only_in_the_history_still_needs_a_review(self):
        # Force push back to a commit Codex once found clean; the marker stayed on another commit.
        back = self.facts(head_sha=R2, reviewed=[R1, R2], reviewed_now=[R1], marker=tsw.marker(R1))
        self.assertEqual(self.planned(back), "codex_request")
        # The same head: completed once, then re-reviewed and failed.
        failed = self.facts(reviewed=[R4, R5], reviewed_now=[R4], marker=tsw.marker(R5, status="failed"))
        self.assertEqual(self.planned(failed), "codex_request")
        # Without reviewed_now (facts from before this field) the sweep reads reviewed, as it did.
        old = self.facts(head_sha=R2, reviewed=[R1, R2], marker=tsw.marker(R1))
        del old["reviewed_now"]
        self.assertIsNone(self.planned(old))

    def test_gather_pr_keeps_history_only_rounds_out_of_reviewed_now(self):
        gh = tam.FakeGitHub()
        gh.add_pr(PR, ["src/arena.py"], head=R5)
        gh.routes["/repos/%s/pulls/%d/commits" % (REPO, PR)] = [{"sha": sha, "parents": [{"sha": "p"}]} for sha in ROUNDS]
        gh.edits[NODE] = edits_page(history())
        api = run_gate.GitHub(tam.env(), gh)
        f = sweep_facts.gather_pr(api.get, REPO, PR, api_post=api.post)
        self.assertEqual((f["reviewed_now"], sweep.rounds_of(f["reviewed"]), f["reviewed_complete"]), ([R5], 5, True))


class DependabotMerge(unittest.TestCase):
    def test_history_read_failure_does_not_change_the_dependabot_verdict(self):
        import test_dependabot_merge as tdm
        from review_loop_gate import dependabot_merge as dm

        want = dm.evaluate(tdm.facts(), dm.BLOCK_ON_P1)
        self.assertEqual(want["decision"], "merge")
        for extra in (dict(reviewed_complete=False), dict(reviewed_complete=True, reviewed=ROUNDS), dict(reviewed=None)):
            self.assertEqual(dm.evaluate(tdm.facts(**extra), dm.BLOCK_ON_P1), want, extra)


if __name__ == "__main__":
    unittest.main()
