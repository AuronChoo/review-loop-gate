"""Closing the issues that a merged PR links: which ones, idempotence, both merge sources, failures."""

import contextlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest
import urllib.error

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))
sys.path.insert(0, str(ROOT / "tests"))

import run_gate  # noqa: E402
from review_loop_gate import linked_issues as li  # noqa: E402
from test_auto_merge import HEAD, REPO, TOKEN, FakeGitHub, env  # noqa: E402

MERGE = "f" * 40      # the merge commit that FakeGitHub returns for a merge made by the gate
HUMAN_MERGE = "a1" * 20
MERGED_AT = "2026-03-01T10:00:00Z"


def issue_node(number, state="OPEN", repo=REPO, reopened=None):
    events = [{"createdAt": reopened}] if reopened else []
    return {"number": number, "state": state, "repository": {"nameWithOwner": repo}, "timelineItems": {"nodes": events}}


def pr_node(number, issues, base="main", merged=True, merged_at=MERGED_AT, sha=HUMAN_MERGE):
    return {
        "number": number, "merged": merged, "mergedAt": merged_at, "baseRefName": base,
        "mergeCommit": {"oid": sha} if sha else None,
        "closingIssuesReferences": {"totalCount": len(issues), "nodes": list(issues)},
    }


class Targets(unittest.TestCase):
    def verdicts(self, node, **kw):
        return li.targets(node, REPO, "main", **kw)

    def test_open_issue_of_the_same_repository_is_closed(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7)])), [(7, li.CLOSE)])

    def test_repository_name_compares_without_case(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, repo="Acme/Widgets")])), [(7, li.CLOSE)])

    def test_closed_issue_is_left_alone(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, state="CLOSED")])), [(7, li.CLOSED)])

    def test_issue_of_another_repository_is_ignored(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, repo="acme/other")])), [(7, li.CROSS_REPO)])
        self.assertEqual(self.verdicts(pr_node(5, [{"number": 7, "state": "OPEN"}])), [(7, li.CROSS_REPO)])

    def test_pr_not_merged_or_not_into_the_default_branch_closes_nothing(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7)], merged=False)), [])
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7)], base="release")), [])
        self.assertEqual(li.targets(pr_node(5, [issue_node(7)]), REPO, None), [])
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7)], base="release"), just_merged=True), [])

    def test_just_merged_does_not_wait_for_the_merged_flag(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7)], merged=False, merged_at=None), just_merged=True), [(7, li.CLOSE)])

    def test_issue_reopened_after_the_merge_stays_open(self):
        later, earlier = "2026-03-02T00:00:00Z", "2026-02-01T00:00:00Z"
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, reopened=later)])), [(7, li.REOPENED)])
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, reopened=earlier)])), [(7, li.CLOSE)])
        # merge time unknown: a reopened issue is a person's decision, keep it open
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, reopened=earlier)], merged_at=None)), [(7, li.REOPENED)])

    def test_reopen_after_a_merge_made_in_this_run_is_honored(self):
        """Other PRs are handled between the merge and the close step: a person may reopen meanwhile."""
        later, earlier = "2026-03-02T00:00:00Z", "2026-02-01T00:00:00Z"
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, reopened=later)]), just_merged=True), [(7, li.REOPENED)])
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, reopened=earlier)]), just_merged=True), [(7, li.CLOSE)])
        # merge time not shown yet: an old reopen must not keep the issue open
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7, reopened=earlier)], merged_at=None), just_merged=True), [(7, li.CLOSE)])

    def test_same_number_in_another_repository_does_not_hide_the_local_issue(self):
        for order in ([issue_node(8, repo="acme/other"), issue_node(8)], [issue_node(8), issue_node(8, repo="acme/other")]):
            self.assertEqual(sorted(self.verdicts(pr_node(5, order))), [(8, li.CLOSE), (8, li.CROSS_REPO)])
        twice = [issue_node(8, repo="acme/other"), issue_node(8, repo="acme/other"), issue_node(8), issue_node(8)]
        self.assertEqual(self.verdicts(pr_node(5, twice)), [(8, li.CROSS_REPO), (8, li.CLOSE)])

    def test_duplicates_and_garbage_do_not_raise(self):
        self.assertEqual(self.verdicts(pr_node(5, [issue_node(7), issue_node(7), None, {"number": True}, {"number": -1}])), [(7, li.CLOSE)])
        for junk in (None, [], "x", {}, {"number": 5}, {"number": 5, "merged": True, "baseRefName": "main"},
                     {"number": 5, "merged": True, "baseRefName": "main", "closingIssuesReferences": {"nodes": "x"}}):
            self.assertEqual(self.verdicts(junk), [])

    def test_comment_names_the_pr_and_the_merge_commit(self):
        text = li.close_comment(5, HUMAN_MERGE)
        self.assertTrue(text.startswith(li.COMMENT_MARKER))
        self.assertIn("pull request #5", text)
        self.assertIn("`%s`" % HUMAN_MERGE, text)
        self.assertIn("merge commit unknown", li.close_comment(5, None))
        self.assertIn("merge commit unknown", li.close_comment(5, "not a sha`@x"))

    def test_the_links_come_from_github_not_from_the_pr_body(self):
        for query in (li.ONE_QUERY, li.RECENT_QUERY):
            self.assertIn("closingIssuesReferences(first: %d)" % li.ISSUES_PER_PR, query)
            self.assertIn("defaultBranchRef", query)
            self.assertNotIn("body", query)
        self.assertIn("states: [MERGED]", li.RECENT_QUERY)
        source = (ROOT / "ops" / "review-loop-gate" / "review_loop_gate" / "linked_issues.py").read_text(encoding="utf-8")
        self.assertNotIn("import re", source)


class Fake(FakeGitHub):
    """FakeGitHub plus issues, the closing-reference reads and the issue close."""

    def __init__(self):
        FakeGitHub.__init__(self)
        self.issues = {}          # number -> "OPEN" | "CLOSED"
        self.links = {}           # PR number -> PullRequest node (issue states are filled in at read time)
        self.recent = []          # PR numbers the sweep read returns
        self.patches, self.closing_reads = [], []
        self.close_code, self.comment_code, self.closing_reply = 200, 201, None

    def link(self, pr, issues, recent=True, **kw):
        for item in issues:
            if item["repository"]["nameWithOwner"] == REPO:
                self.issues.setdefault(item["number"], item["state"])
        self.links[pr] = pr_node(pr, issues, **kw)
        if recent:
            self.recent.append(pr)

    def _node(self, pr):
        node = self.links.get(pr)
        if node is None:
            return pr_node(pr, [], sha=None)
        for item in node["closingIssuesReferences"]["nodes"]:
            if item["repository"]["nameWithOwner"] == REPO:
                item["state"] = self.issues[item["number"]]
        return node

    def __call__(self, method, url, headers, body=None):
        path = url.split("api.github.com", 1)[1]
        data = json.loads(body.decode("utf-8")) if body else None
        if method == "POST" and path == "/graphql" and "closingIssuesReferences" in data["query"]:
            self.calls.append((method, path))
            self.closing_reads.append(data["variables"])
            if self.closing_reply is not None:
                return self.closing_reply
            assert (data["variables"]["owner"], data["variables"]["name"]) == tuple(REPO.split("/"))
            repo = {"defaultBranchRef": {"name": "main"}}
            if "number" in data["variables"]:
                repo["pullRequest"] = self._node(data["variables"]["number"])
            else:
                assert data["variables"]["first"] == li.SWEEP_WINDOW
                repo["pullRequests"] = {"nodes": [self._node(n) for n in self.recent]}
            return 200, json.dumps({"data": {"repository": repo}}).encode("utf-8")
        m = re.match(r"\A/repos/%s/issues/([0-9]+)\Z" % re.escape(REPO), path)
        if method == "PATCH" and m:
            self.calls.append((method, path))
            n = int(m.group(1))
            self.patches.append((n, data))
            if self.close_code != 200:
                return self.close_code, b""
            assert data == {"state": "closed", "state_reason": "completed"}, data
            self.issues[n] = "CLOSED"
            return 200, b"{}"
        m = re.match(r"\A/repos/%s/issues/([0-9]+)/comments\Z" % re.escape(REPO), path)
        if method == "POST" and m and int(m.group(1)) in self.issues and self.comment_code != 201:
            self.calls.append((method, path))
            return self.comment_code, b""
        return FakeGitHub.__call__(self, method, url, headers, body)

    def issue_comments(self):
        return [(c[1], c[2]["body"]) for c in self.comments() if c[1] in self.issues]

    def writes(self):
        return [c for c in self.calls if c[0] != "GET" and c[1] != "/graphql"]


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.gh = Fake()
        self.tmp = tempfile.TemporaryDirectory()
        self.summary = os.path.join(self.tmp.name, "summary.md")

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, argv=(), **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run_gate.main(["auto-merge"] + list(argv), env=env(GITHUB_STEP_SUMMARY=self.summary, **kw), http=self.gh)
        self.out = out.getvalue()
        return rc

    def summary_text(self):
        with open(self.summary, encoding="utf-8") as fh:
            return fh.read()

    def merge_result(self, n):
        (line,) = [l for l in self.out.splitlines() if " pr=%d head=" % n in l]
        return line.rsplit("result=", 1)[1]

    def counts(self):
        (line,) = [l for l in self.out.splitlines() if l.startswith("review-loop-issue-close: prs=")]
        return dict(kv.split("=") for kv in line.split(": ", 1)[1].split())

    # ---- source 1: a PR that the gate merges with github.token

    def test_gate_merge_closes_the_linked_open_issue_and_comments(self):
        self.gh.add_pr(1, ["src/a.py"], body="Fixes #7")
        self.gh.link(1, [issue_node(7)], recent=False, merged=False, merged_at=None, sha=None)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.merge_result(1), "merged")
        self.assertEqual(self.gh.patches, [(7, {"state": "closed", "state_reason": "completed"})])
        ((issue, text),) = self.gh.issue_comments()
        self.assertEqual(issue, 7)
        self.assertIn("pull request #1", text)
        self.assertIn("`%s`" % MERGE, text)  # the SHA of the merge reply, before GitHub shows mergeCommit
        self.assertIn("review-loop-issue-close: pr=1 issue=7 closed", self.out)
        self.assertIn("| #1 | #7 | `closed` |", self.summary_text())
        self.assertNotIn("WARNING", self.summary_text())
        self.assertIn("issue_close_warnings=0", self.out)
        # closed before commented, both after the merge
        order = [c for c in self.gh.calls if c[0] in ("PUT", "PATCH") or c == ("POST", "/repos/%s/issues/7/comments" % REPO)]
        self.assertEqual([c[0] for c in order], ["PUT", "PATCH", "POST"])

    def test_a_pr_merged_here_is_not_handled_twice_when_the_sweep_lists_it_too(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(1, [issue_node(7)], recent=True)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.patches), 1)
        self.assertEqual(len(self.gh.issue_comments()), 1)

    def test_nothing_is_closed_when_the_merge_is_refused(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(1, [issue_node(7)], recent=False, merged=False, merged_at=None, sha=None)
        self.gh.put_code = 405
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.merge_result(1), "merge_failed:405")
        self.assertEqual(self.gh.patches, [])
        self.assertEqual([v for v in self.gh.closing_reads if "number" in v], [])

    # ---- source 2: a PR that a person or another tool merged

    def test_pr_merged_by_someone_else_is_picked_up_by_the_sweep(self):
        self.gh.link(5, [issue_node(8)])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual([n for n, _ in self.gh.patches], [8])
        ((issue, text),) = self.gh.issue_comments()
        self.assertIn("pull request #5", text)
        self.assertIn("`%s`" % HUMAN_MERGE, text)
        self.assertEqual(self.counts()["closed"], "1")

    def test_closed_event_run_for_the_merged_pr_itself(self):
        """A caller may add `closed` to the auto-merge triggers: the run gets the merged PR's number."""
        pr = self.gh.add_pr(5, ["src/a.py"])
        pr.update(state="closed", merged=True, merge_commit_sha=HUMAN_MERGE)
        self.gh.listing.remove(pr)
        self.gh.link(5, [issue_node(8)])
        self.assertEqual(self.run_it(["--pr", "5"]), 0)
        self.assertEqual(self.merge_result(5), "skip:pr_not_open")
        self.assertEqual(self.gh.puts, [])
        self.assertEqual([n for n, _ in self.gh.patches], [8])

    # ---- which issues

    def test_rerun_is_idempotent(self):
        self.gh.link(5, [issue_node(8)])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.patches), 1)
        self.assertEqual(len(self.gh.issue_comments()), 1)
        self.assertEqual(self.counts()["already_closed"], "1")
        self.assertNotIn("issue=8", self.out)

    def test_closed_issue_is_not_touched(self):
        self.gh.link(5, [issue_node(8, state="CLOSED")])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.writes(), [])

    def test_cross_repository_issue_is_not_touched(self):
        self.gh.link(5, [issue_node(8, repo="acme/other"), issue_node(9)])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual([n for n, _ in self.gh.patches], [9])
        self.assertEqual(self.counts()["cross_repo"], "1")
        self.assertEqual({p for _m, p in self.gh.writes()}, {"/repos/%s/issues/9" % REPO, "/repos/%s/issues/9/comments" % REPO})

    def test_cross_repository_issue_with_the_same_number_end_to_end(self):
        self.gh.link(5, [issue_node(8, repo="acme/other"), issue_node(8)])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual([n for n, _ in self.gh.patches], [8])
        self.assertEqual(self.counts()["cross_repo"], "1")

    def test_non_closing_mention_closes_nothing(self):
        """"Refs #9" is not a closing keyword: GitHub lists no closing reference and the body is never parsed."""
        self.gh.issues[9] = "OPEN"
        self.gh.add_pr(1, ["src/a.py"], body="Refs #9\n\nSee also #9 and acme/widgets#9. Not fixed: closes nothing.")
        self.gh.link(1, [], recent=True)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.merge_result(1), "merged")
        self.assertEqual(self.gh.patches, [])
        self.assertEqual(self.gh.issue_comments(), [])
        self.assertEqual(self.gh.issues[9], "OPEN")

    def test_merge_into_a_branch_that_is_not_the_default_closes_nothing(self):
        self.gh.link(5, [issue_node(8)], base="release")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.writes(), [])

    def test_issue_reopened_after_the_merge_is_kept_open(self):
        self.gh.link(5, [issue_node(8, reopened="2026-03-05T00:00:00Z")])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.writes(), [])
        self.assertIn("pr=5 issue=8 kept_open:reopened_after_merge", self.out)
        self.assertEqual(self.counts()["failed"], "0")

    def test_one_issue_linked_by_two_prs_is_closed_once(self):
        shared = issue_node(8)
        self.gh.link(5, [shared])
        self.gh.link(6, [dict(shared)])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.patches), 1)
        self.assertEqual(len(self.gh.issue_comments()), 1)

    def test_at_most_the_cap_per_run_and_the_rest_next_run(self):
        self.gh.link(5, [issue_node(100 + i) for i in range(li.MAX_CLOSES)])
        self.gh.link(6, [issue_node(200 + i) for i in range(5)])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.patches), li.MAX_CLOSES)
        self.assertEqual(self.counts()["deferred"], "5")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.patches), li.MAX_CLOSES + 5)
        self.assertEqual(set(self.gh.issues.values()), {"CLOSED"})

    def test_one_pr_with_more_links_than_the_close_cap_makes_progress_every_run(self):
        """Closed links are read again each run, so the read must reach past them to the open ones."""
        total = 2 * li.MAX_CLOSES + 3
        self.assertGreaterEqual(li.ISSUES_PER_PR, total)
        self.gh.link(5, [issue_node(100 + i) for i in range(total)])
        for want in (li.MAX_CLOSES, 2 * li.MAX_CLOSES, total, total):
            self.assertEqual(self.run_it(), 0)
            self.assertEqual(len(self.gh.patches), want)
            self.assertEqual(self.counts()["deferred"], str(total - want))
        self.assertEqual(set(self.gh.issues.values()), {"CLOSED"})

    def test_links_beyond_the_read_page_are_a_warning_not_silence(self):
        self.gh.link(5, [issue_node(8)])
        self.gh.links[5]["closingIssuesReferences"]["totalCount"] = li.ISSUES_PER_PR + 4
        self.assertEqual(self.run_it(), 0)
        self.assertIn("pr=5 issue=- unread:%d" % (li.ISSUES_PER_PR + 3), self.out)
        self.assertIn("issue_close_warnings=1", self.out)
        self.assertIn("> [!WARNING]", self.summary_text())
        self.assertEqual([n for n, _ in self.gh.patches], [8])

    # ---- switches

    def test_dry_run_writes_nothing(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(1, [issue_node(7)], recent=False)
        self.gh.link(5, [issue_node(8)])
        self.assertEqual(self.run_it(REVIEW_LOOP_DRY_RUN="true"), 0)
        self.assertEqual(self.gh.writes(), [])
        self.assertIn("pr=5 issue=8 would_close", self.out)
        self.assertNotIn("issue=7", self.out)  # PR 1 was not merged in a dry run
        self.assertEqual(self.gh.issues, {7: "OPEN", 8: "OPEN"})

    def test_off_switch_reads_and_closes_nothing(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(1, [issue_node(7)])
        self.assertEqual(self.run_it(REVIEW_LOOP_CLOSE_LINKED_ISSUES="false"), 0)
        self.assertEqual(self.merge_result(1), "merged")
        self.assertEqual(self.gh.closing_reads, [])
        self.assertEqual(self.gh.patches, [])
        self.assertNotIn("review-loop-issue-close", self.out)

    def test_on_by_default_and_only_exact_false_turns_it_off(self):
        self.gh.link(5, [issue_node(8)])
        self.assertEqual(self.run_it(REVIEW_LOOP_CLOSE_LINKED_ISSUES="no"), 0)
        self.assertEqual(len(self.gh.patches), 1)

    def test_label_only_mode_still_closes_for_prs_merged_elsewhere(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(5, [issue_node(8)])
        self.assertEqual(self.run_it(REVIEW_LOOP_MERGE="false"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual([n for n, _ in self.gh.patches], [8])

    # ---- failures after a merge that succeeded

    CLAIM = "The merge itself succeeded and is not retried"
    NO_CLAIM = "This is not a merge result"

    def annotations(self):
        return [l for l in self.out.splitlines() if l.startswith("::")]

    def assert_merge_stands(self, warnings, claim=True):
        self.assertEqual(self.merge_result(1), "merged")
        self.assertEqual(len(self.gh.puts), 1)  # never merged again
        self.assertIn("merged=1 ", self.out)
        self.assertIn("issue_close_warnings=%d" % warnings, self.out)
        self.assertIn("::warning title=review-loop-issue-close::", self.out)
        self.assertIn("> [!WARNING]", self.summary_text())
        for text in ("\n".join(self.annotations()), self.summary_text()):
            self.assertEqual(self.CLAIM in text, claim)
            self.assertEqual(self.NO_CLAIM in text, not claim)

    def gate_merge_with_issue(self, *more):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(1, [issue_node(7)] + list(more), recent=False)

    def next_run_sees_pr_1_merged(self):
        pr = self.gh.routes["/repos/%s/pulls/1" % REPO]
        pr.update(state="closed", merged=True)
        self.gh.listing.remove(pr)
        self.gh.recent.append(1)

    def test_api_error_on_close_does_not_fail_the_merge(self):
        self.gate_merge_with_issue()
        self.gh.close_code = 500
        self.assertEqual(self.run_it(), 0)
        self.assert_merge_stands(1)
        self.assertIn("pr=1 issue=7 failed:500 error=ApiError", self.out)
        self.assertEqual(self.gh.issue_comments(), [])  # no comment on an issue that stayed open
        self.assertEqual(self.gh.issues[7], "OPEN")
        # the next run finds the PR in the sweep and finishes the job
        self.gh.close_code = 200
        self.next_run_sees_pr_1_merged()
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.issues[7], "CLOSED")
        self.assertEqual(len(self.gh.puts), 1)

    def test_403_is_a_warning_and_stops_further_close_attempts(self):
        self.gate_merge_with_issue(issue_node(9))
        self.gh.close_code = 403
        self.assertEqual(self.run_it(), 0)
        self.assert_merge_stands(1)
        self.assertEqual([n for n, _ in self.gh.patches], [7])  # one refused call, not one per issue
        self.assertIn("pr=1 issue=7 failed:403", self.out)
        self.assertEqual(self.counts()["deferred"], "1")
        self.assertIn("issues: write", self.summary_text())
        self.assertEqual(self.gh.issue_comments(), [])

    def test_comment_failure_leaves_the_issue_closed_and_is_not_repeated(self):
        self.gate_merge_with_issue()
        self.gh.comment_code = 502
        self.assertEqual(self.run_it(), 0)
        self.assert_merge_stands(1)
        self.assertIn("pr=1 issue=7 closed:comment_failed:502", self.out)
        self.assertEqual(self.gh.issues[7], "CLOSED")
        self.gh.comment_code = 201
        self.next_run_sees_pr_1_merged()
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.puts), 1)
        self.assertEqual(self.gh.issue_comments(), [])

    def test_link_read_failure_does_not_fail_the_merge(self):
        self.gate_merge_with_issue()
        self.gh.closing_reply = (502, b"")
        self.assertEqual(self.run_it(), 0)
        self.assert_merge_stands(2, claim=False)  # the read for PR 1 and the sweep read
        self.assertIn("pr=1 issue=- read_failed:502", self.out)
        self.assertIn("pr=- issue=- read_failed:502", self.out)
        self.assertEqual(self.gh.patches, [])

    def test_graphql_errors_and_odd_replies_close_nothing(self):
        self.gate_merge_with_issue()
        for reply in ({"errors": [{"message": "x"}], "data": {"repository": {"pullRequest": pr_node(1, [issue_node(7)])}}},
                      {"data": None}, {"data": {"repository": None}}, []):
            self.gh.closing_reply = (200, json.dumps(reply).encode("utf-8"))
            self.gh.puts[:] = []
            self.gh.routes["/repos/%s/pulls/1" % REPO].update(state="open", merged=False)
            self.assertEqual(self.run_it(), 0, reply)
            self.assertIn("read_failed:none", self.out)
            self.assertEqual(self.gh.patches, [])

    def test_unexpected_exception_is_contained(self):
        self.gate_merge_with_issue()
        original = li.close_linked_issues

        def boom(*a, **kw):
            raise RuntimeError("secret detail " + TOKEN)

        li.close_linked_issues = boom
        try:
            self.assertEqual(self.run_it(), 0)
        finally:
            li.close_linked_issues = original
        self.assert_merge_stands(1, claim=False)
        self.assertIn("failed:RuntimeError", self.out)
        self.assertNotIn(TOKEN, self.out + self.summary_text())

    def test_read_failure_of_another_pr_keeps_exit_1_and_still_closes(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.add_pr(2, ["src/b.py"], head="2" * 40)
        self.gh.fail[("GET", "/repos/%s/pulls/2" % REPO)] = 502
        self.gh.link(1, [issue_node(7)], recent=False)
        self.assertEqual(self.run_it(), 1)
        self.assertEqual(self.gh.issues[7], "CLOSED")

    # ---- failures with no HTTP status: what the log and the annotation say

    SECRET_TEXT = "https://api.github.com/x?access=query-secret Authorization: Bearer %s {\"body\": \"private\"}" % TOKEN

    def assert_nothing_leaks(self):
        text = self.out + self.summary_text() + json.dumps(self.gh.issue_comments())
        for secret in (TOKEN, "query-secret", "Authorization", "Bearer", "private", "?access"):
            self.assertNotIn(secret, text)

    def run_broken(self, broken, exc):
        """Raise exc in the transport, as urllib does, for the calls that broken(method, path, data) picks."""
        fake = self.gh

        def http(method, url, headers, body=None):
            if broken(method, url.split("api.github.com", 1)[1], json.loads(body.decode("utf-8")) if body else None):
                raise exc
            return fake(method, url, headers, body)

        self.gh = http
        try:
            return self.run_it()
        finally:
            self.gh = fake

    def test_read_failure_with_no_status_and_no_merge_does_not_claim_a_merge(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.link(5, [issue_node(8)])
        exc = urllib.error.URLError(TimeoutError(self.SECRET_TEXT))
        rc = self.run_broken(lambda m, path, data: path == "/graphql" or path.startswith("/repos/%s/pulls/1" % REPO), exc)
        self.assertEqual(rc, 1)
        self.assertEqual(self.merge_result(1), "read_failed")
        self.assertIn("review-loop-auto-merge: pr=1 read_failed status=none error=URLError/TimeoutError\n", self.out)
        self.assertIn("review-loop-issue-close: pr=- issue=- read_failed:none error=URLError/TimeoutError\n", self.out)
        self.assertIn(" merged=0 ", self.out)
        self.assertIn(" read_errors=1 ", self.out)
        (note,) = self.annotations()
        self.assertIn("1 read(s) of merged PRs and their linked issues failed", note)
        for text in (self.out, self.summary_text()):
            self.assertNotIn("merge itself succeeded", text)
            self.assertNotIn("after the merge", text)
        self.assertEqual(self.gh.writes(), [])
        self.assert_nothing_leaks()

    def test_close_failure_with_no_status_names_the_class_and_keeps_the_merge_claim(self):
        self.gate_merge_with_issue()
        rc = self.run_broken(lambda m, path, data: m == "PATCH", ConnectionResetError(self.SECRET_TEXT))
        self.assertEqual(rc, 0)
        self.assert_merge_stands(1)
        self.assertIn("pr=1 issue=7 failed:none error=ConnectionResetError\n", self.out)
        self.assertEqual(len(self.annotations()), 1)
        self.assertEqual(self.gh.issues[7], "OPEN")
        self.assert_nothing_leaks()

    def test_a_read_failure_and_a_close_failure_get_one_annotation_each(self):
        self.gate_merge_with_issue()
        self.gh.close_code = 500
        rc = self.run_broken(lambda m, path, data: path == "/graphql" and "first" in data["variables"] and "closingIssuesReferences" in data["query"],
                             TimeoutError(self.SECRET_TEXT))
        self.assertEqual(rc, 0)
        read, close = self.annotations()
        self.assertIn("::1 read(s) of merged PRs", read)
        self.assertNotIn(self.CLAIM, read)
        self.assertIn("::1 linked-issue step(s) failed after the merge", close)
        self.assertIn(self.CLAIM, close)
        self.assertIn("issue_close_warnings=2", self.out)
        self.assertEqual(self.summary_text().count("> [!WARNING]"), 2)
        self.assert_nothing_leaks()

    def test_success_has_no_annotation_and_no_error_text(self):
        self.gate_merge_with_issue()
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.merge_result(1), "merged")
        self.assertEqual(self.gh.issues[7], "CLOSED")
        self.assertEqual(self.annotations(), [])
        self.assertNotIn("error=", self.out)
        self.assertNotIn("WARNING", self.summary_text())

    def test_no_token_in_output_or_comment(self):
        self.gate_merge_with_issue()
        self.assertEqual(self.run_it(), 0)
        self.assertNotIn(TOKEN, self.out + self.summary_text() + json.dumps(self.gh.issue_comments()))


class Contracts(unittest.TestCase):
    def test_workflow_input_is_on_by_default_and_needs_no_new_permission(self):
        text = (ROOT / ".github" / "workflows" / "review-loop-auto-merge.yml").read_text(encoding="utf-8")
        block = text[text.index("      close_linked_issues:"):text.index("      merge_l3:")]
        self.assertIn("type: boolean", block)
        self.assertIn("default: true", block)
        self.assertIn("REVIEW_LOOP_CLOSE_LINKED_ISSUES: ${{ inputs.close_linked_issues }}", text)
        self.assertIn("      issues: write\n", text)

    def test_the_gate_and_the_other_jobs_keep_their_read_only_issue_permission(self):
        for name in ("review-loop-gate.yml", "review-loop-sweep.yml", "review-loop-dependabot-merge.yml"):
            text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
            self.assertIn("      issues: read\n", text, name)
            self.assertNotIn("issues: write", text, name)

    def test_readme_documents_it(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        for word in ("close_linked_issues", "closingIssuesReferences", "issues: write", "review-loop-issue-close"):
            self.assertIn(word, text, word)


if __name__ == "__main__":
    unittest.main()
