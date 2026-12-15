"""The "no action needed" filter: deterministic, fail-open, every held notification audited."""

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

import run_gate  # noqa: E402
from review_loop_gate import model, quiet  # noqa: E402
from review_loop_gate.payload import build_payload  # noqa: E402

REPO = "acme/widgets"
HEAD = "a" * 40
MERGE = "d" * 40
CODEX = "chatgpt-codex-connector[bot]"
AUTHORS = "alice,Bob"


def raw_pr(author="alice", merged_by="bob", head=HEAD, merged=True):
    return {
        "number": 7,
        "state": "closed",
        "draft": False,
        "merged": merged,
        "merged_at": "2026-01-02T04:00:00Z" if merged else None,
        "merged_by": {"login": merged_by},
        "merge_commit_sha": MERGE,
        "updated_at": "2026-01-02T04:00:00Z",
        "user": {"login": author, "type": "User"},
        "head": {"sha": head, "ref": "feature", "repo": {"full_name": REPO}},
        "base": {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}},
    }


def merged_event(**kw):
    return {
        "action": "closed",
        "number": 7,
        "repository": {"full_name": REPO},
        "sender": {"login": "bob"},
        "pull_request": raw_pr(**kw),
    }


class FakeGitHub(object):
    def __init__(self, live, ci="success", p1_threads=0, codex_p1_body=False, status_code=201, fail=()):
        self.live, self.ci, self.p1_threads = live, ci, p1_threads
        self.codex_p1_body, self.status_code, self.fail = codex_p1_body, status_code, set(fail)
        self.calls, self.statuses, self.webhook_posts = [], [], []

    def __call__(self, method, url, headers, body=None):
        parts = urllib.parse.urlsplit(url)
        if parts.netloc != "api.github.com":
            self.webhook_posts.append(body)
            return 200, b""
        path = parts.path
        self.calls.append((method, path))
        if path in self.fail:
            return 500, b""
        if method == "POST" and path == "/graphql":
            nodes = [
                {"isResolved": False, "comments": {"nodes": [{"author": {"login": CODEX}, "body": "![P1 Badge](x) bug"}]}}
            ] * self.p1_threads
            page = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
            return 200, json.dumps(page).encode()
        if method == "POST" and path == "/repos/%s/statuses/%s" % (REPO, HEAD):
            self.statuses.append(json.loads(body.decode()))
            return self.status_code, b"{}"
        assert method == "GET", (method, path)
        if path == "/repos/%s/pulls/7" % REPO:
            data = self.live
        elif path == "/repos/%s/commits/%s/check-runs" % (REPO, HEAD):
            runs = [] if self.ci is None else [{"id": 1, "name": "test", "status": "completed", "conclusion": self.ci}]
            data = {"check_runs": runs}
        elif path == "/repos/%s/commits/%s/status" % (REPO, HEAD):
            data = {"statuses": []}
        elif path == "/repos/%s/commits/%s/statuses" % (REPO, HEAD):
            data = []
        elif path == "/repos/%s/pulls/7/reviews" % REPO:
            body = "![P1 Badge](x) must fix" if self.codex_p1_body else "looks fine"
            data = [{"user": {"login": CODEX}, "commit_id": HEAD, "body": body}]
        elif path == "/repos/%s/pulls/7/comments" % REPO:
            data = []
        else:
            return 404, b""
        return 200, json.dumps(data).encode()


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.event = os.path.join(self.tmp.name, "event.json")
        self.rec = os.path.join(self.tmp.name, "rec.json")
        self.output = os.path.join(self.tmp.name, "output")
        self.summary = os.path.join(self.tmp.name, "summary")

    def decide(self, event, gh, authors=AUTHORS):
        with open(self.event, "w", encoding="utf-8") as fh:
            json.dump(event, fh)
        env = {
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.event,
            "GITHUB_OUTPUT": self.output,
            "GITHUB_STEP_SUMMARY": self.summary,
            "HAS_WEBHOOK": "true",
            "REVIEW_LOOP_OWNER": "alpha",
            "REVIEW_LOOP_QUIET_AUTHORS": authors,
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run_gate.main(["decide", "--out", self.rec], env=env, http=gh), 0)
        self.log = out.getvalue()
        with open(self.rec, encoding="utf-8") as fh:
            rec = json.load(fh)
        with open(self.output, encoding="utf-8") as fh:
            post = fh.read().strip().splitlines()[-1]
        return rec, post

    def assert_sent(self, rec, post, gh):
        self.assertEqual((rec["decision"], post), (model.NOTIFY_MERGED, "post=true"))
        self.assertNotIn("quiet", rec)
        self.assertEqual(gh.statuses, [])
        self.assertIn("review-loop-quiet: sent event_id=", self.log)

    def test_held_when_every_rule_holds_and_audited_first(self):
        gh = FakeGitHub(raw_pr())
        rec, post = self.decide(merged_event(), gh)
        self.assertEqual((rec["decision"], rec["reason"], rec["would_decide"], post),
                         (model.SKIP, "no_action_needed", model.NOTIFY_MERGED, "post=false"))
        eid = rec["quiet"]["event_id"]
        self.assertTrue(eid.startswith("rl1:notify_merged:7:aaaaaaaaaaaa:"))
        self.assertEqual(gh.statuses, [{"state": "success", "context": "review-loop/quiet-notify_merged",
                                        "description": "no_action_needed " + eid}])
        self.assertIn("review-loop-quiet: held event_id=%s reason=no_action_needed" % eid, self.log)
        with open(self.summary, encoding="utf-8") as fh:
            self.assertIn("held event_id=%s" % eid, fh.read())
        self.assertEqual([c["name"] for c in rec["quiet"]["checks"]],
                         ["decision", "author", "merged_by", "pr_state", "head", "p1_open", "ci"])
        self.assertTrue(all(c["ok"] for c in rec["quiet"]["checks"]))

    def test_author_not_listed_is_sent(self):
        gh = FakeGitHub(raw_pr(author="carol"))
        rec, post = self.decide(merged_event(author="carol"), gh)
        self.assert_sent(rec, post, gh)
        self.assertIn("author=carol:no", self.log)

    def test_merged_by_someone_else_is_sent(self):
        gh = FakeGitHub(raw_pr(merged_by="carol"))
        rec, post = self.decide(merged_event(merged_by="carol"), gh)
        self.assert_sent(rec, post, gh)

    def test_open_p1_is_sent(self):
        for gh in (FakeGitHub(raw_pr(), p1_threads=1), FakeGitHub(raw_pr(), codex_p1_body=True)):
            rec, post = self.decide(merged_event(), gh)
            self.assert_sent(rec, post, gh)
            self.assertIn("p1_open=1:no", self.log)

    def test_ci_not_green_is_sent(self):
        for ci in ("failure", None):
            gh = FakeGitHub(raw_pr(), ci=ci)
            rec, post = self.decide(merged_event(), gh)
            self.assert_sent(rec, post, gh)

    def test_unreadable_facts_fail_open(self):
        gh = FakeGitHub(raw_pr(), fail={"/repos/%s/pulls/7/reviews" % REPO})
        rec, post = self.decide(merged_event(), gh)
        self.assert_sent(rec, post, gh)
        self.assertIn("why=facts_unreadable", self.log)

    def test_graphql_failure_counts_conservatively_and_still_holds_only_without_p1(self):
        gh = FakeGitHub(raw_pr(), fail={"/graphql"})
        rec, _post = self.decide(merged_event(), gh)
        self.assertEqual(rec["reason"], "no_action_needed")

    def test_audit_status_not_written_means_sent(self):
        gh = FakeGitHub(raw_pr(), status_code=403)
        rec, post = self.decide(merged_event(), gh)
        self.assertEqual((rec["decision"], post), (model.NOTIFY_MERGED, "post=true"))
        self.assertIn("why=audit_not_written:403", self.log)

    def test_filter_off_or_bad_list_reads_nothing_extra(self):
        for authors, warn in (("", False), ("alice,not a login", True)):
            gh = FakeGitHub(raw_pr())
            rec, post = self.decide(merged_event(), gh, authors=authors)
            self.assertEqual((rec["decision"], post), (model.NOTIFY_MERGED, "post=true"))
            self.assertEqual(gh.calls, [("GET", "/repos/%s/pulls/7" % REPO)])
            self.assertEqual("bad_quiet_authors" in self.log, warn)


class Pure(unittest.TestCase):
    def rec(self):
        return {"decision": model.NOTIFY_MERGED, "head_sha": HEAD, "pr_event": {"actor": "bob"}}

    def info(self, **kw):
        out = {"author": {"login": "alice", "type": "User"}, "pr_state": "merged", "live_head": HEAD, "p1_open": 0, "ci": "green"}
        out.update(kw)
        return out

    def test_only_merge_notifications_are_candidates(self):
        authors, _ = quiet.parse_authors(AUTHORS)
        for decision in (model.NOTIFY_OWNER, model.NOTIFY_FAILURE, model.NOTIFY_AUTO_MERGE_DISABLED, model.SKIP):
            self.assertFalse(quiet.applies({"decision": decision}, authors))
            self.assertFalse(quiet.check(dict(self.rec(), decision=decision), self.info(), authors)[0])

    def test_each_uncertain_fact_sends(self):
        authors, _ = quiet.parse_authors(AUTHORS)
        self.assertTrue(quiet.check(self.rec(), self.info(), authors)[0])
        for kw in (
            dict(author={"login": "alice", "type": "Bot"}),
            dict(author={}),
            dict(pr_state="closed"),
            dict(live_head="b" * 40),
            dict(p1_open=None),
            dict(p1_open=True),
            dict(ci="none"),
            dict(ci="unknown"),
        ):
            self.assertFalse(quiet.check(self.rec(), self.info(**kw), authors)[0], kw)
        self.assertFalse(quiet.check(self.rec(), self.info(), frozenset())[0])

    def test_logins_are_case_insensitive_and_validated(self):
        self.assertEqual(quiet.parse_authors(" Alice , bob ")[0], frozenset({"alice", "bob"}))
        self.assertEqual(quiet.parse_authors("a@b")[1], "bad_quiet_authors")
        self.assertEqual(quiet.parse_authors(",".join("u%d" % i for i in range(21)))[1], "bad_quiet_authors")

    def test_held_record_is_a_valid_skip_and_builds_no_payload(self):
        rec = {"decision": model.NOTIFY_MERGED, "repo": REPO, "pr": 7, "head_sha": HEAD, "owner": "alpha", "cc": [], "ci": "n/a"}
        held = quiet.held_record(rec, "rl1:notify_merged:7:aaaaaaaaaaaa:" + "0" * 20, [])
        self.assertEqual((held["decision"], held["reason"], held["would_decide"]), ("skip", "no_action_needed", "notify_merged"))
        self.assertNotIn(held["decision"], model.NOTIFY_DECISIONS)
        with self.assertRaises(Exception):
            build_payload(held)


if __name__ == "__main__":
    unittest.main()
