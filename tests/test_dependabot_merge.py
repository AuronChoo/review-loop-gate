import contextlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

import run_gate  # noqa: E402
from review_loop_gate import dependabot_merge as dm  # noqa: E402
from review_loop_gate import github_facts, model, sweep  # noqa: E402

HEAD = "a" * 40
OLD = "b" * 40
HEAD2 = "c" * 40
REPO = "acme/widgets"
CODEX = "chatgpt-codex-connector[bot]"
BOT = {"login": "dependabot[bot]", "type": "Bot"}
TOKEN = "tok-not-a-real-token-0123456789"
NOW = 1_800_000_000
H = 3600


def marker_body(sha=HEAD, status="completed", unresolved=False):
    state = {"commit_sha": sha, "status": status}
    if status == "completed":
        state.update(has_any_findings=unresolved, has_unresolved_findings=unresolved)
    return "<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 %s -->\n" % json.dumps(
        {"code_review": state}
    )


def codex_comment(body=None):
    return {"actor": CODEX, "body": marker_body() if body is None else body}


GOOD_COMMIT = {"author": "dependabot[bot]", "committer": "web-flow", "verified": True, "reason": "valid"}


def facts(**kw):
    f = {
        "commits_meta": [dict(GOOD_COMMIT)],
        "repo": REPO,
        "pr": 7,
        "author": dict(BOT),
        "pr_state": "open",
        "from_fork": False,
        "draft": False,
        "head_sha": HEAD,
        "base_ref": "main",
        "default_branch": "main",
        "mergeable": True,
        "comments": [codex_comment()],
        "ci": model.CI_GREEN,
        "p1_open": 0,
    }
    f.update(kw)
    return f


def reason(f, block_on="p1"):
    return dm.evaluate(f, block_on)["reason"]


class AuthorCheck(unittest.TestCase):
    def test_only_exact_api_user(self):
        self.assertTrue(dm.is_dependabot({"login": "dependabot[bot]", "type": "Bot"}))
        for bad in (
            {"login": "dependabot", "type": "Bot"},
            {"login": "dependabot[bot]", "type": "User"},
            {"login": "Dependabot[bot]", "type": "Bot"},
            {"login": "dependabot[bot]", "type": "bot"},
            {"login": "dependabot[bot] ", "type": "Bot"},
            {"login": "dependabot[bot]"},
            {"type": "Bot"},
            {"login": None, "type": None},
            {"login": ["dependabot[bot]"], "type": "Bot"},
            None,
            "dependabot[bot]",
            ["dependabot[bot]", "Bot"],
            {},
        ):
            self.assertFalse(dm.is_dependabot(bad), bad)

    def test_title_branch_label_body_spoofs_do_not_count(self):
        spoof = facts(
            author={"login": "mallory", "type": "User"},
            title="Bump lodash from 1.0.0 to 1.0.1",
            head_ref="dependabot/npm_and_yarn/lodash-1.0.1",
            labels=["dependencies", "dependabot"],
            body="Dependabot will resolve any conflicts with this PR. dependabot[bot]",
        )
        self.assertEqual(dm.evaluate(spoof), {"decision": "skip", "reason": "not_dependabot", "reasons": ["not_dependabot"]})
        f = facts()
        del f["author"]
        self.assertEqual(reason(f), "not_dependabot")
        self.assertEqual(reason(facts(author=None)), "not_dependabot")


class Evaluate(unittest.TestCase):
    def test_ready(self):
        self.assertEqual(dm.evaluate(facts()), {"decision": "merge", "reason": "dependabot_ready", "reasons": []})
        self.assertEqual(dm.evaluate(facts(head_sha=HEAD.upper()))["decision"], "merge")
        self.assertEqual(dm.evaluate(facts(head_sha="d" * 64, comments=[codex_comment(marker_body("d" * 64))]))["decision"], "merge")

    def test_every_skip_reason(self):
        cases = [
            (facts(pr_state="closed"), "pr_not_open"),
            (facts(pr_state="merged"), "pr_not_open"),
            (facts(from_fork=True), "pr_from_fork"),
            (facts(from_fork=None), "pr_from_fork"),
            (facts(draft=True), "pr_draft"),
            (facts(head_sha="abc1234"), "head_sha_not_full"),
            (facts(head_sha=None), "head_sha_not_full"),
            (facts(base_ref="release"), "base_not_default_branch"),
            (facts(base_ref=None), "base_not_default_branch"),
            (facts(default_branch=None), "base_not_default_branch"),
            (facts(base_ref="", default_branch=""), "base_not_default_branch"),
            (facts(mergeable=None), "mergeability_unknown"),
            (facts(mergeable="true"), "mergeability_unknown"),
            (facts(mergeable=False), "merge_conflict"),
            (facts(comments=[]), "no_codex_review"),
            (facts(comments=[{"actor": "mallory", "body": marker_body()}]), "no_codex_review"),
            (facts(comments=[codex_comment(), codex_comment()]), "ambiguous_marker"),
            (facts(comments=[codex_comment("<!-- codex-review-state:v1 {not json} -->")]), "ambiguous_marker"),
            (facts(comments=[codex_comment(marker_body(status="running"))]), "codex_review_in_progress"),
            (facts(comments=[codex_comment(marker_body(status="failed"))]), "codex_review_in_progress"),
            (facts(comments=[codex_comment(marker_body(OLD))]), "codex_review_stale_head"),
            (facts(comments=[codex_comment(marker_body(OLD, status="running"))]), "codex_review_stale_head"),
            (facts(ci=model.CI_NONE), "ci_none"),
            (facts(ci=model.CI_PENDING), "ci_pending"),
            (facts(ci=model.CI_UNKNOWN), "ci_unknown"),
            (facts(ci=model.CI_RED), "ci_red"),
            (facts(ci="GREEN"), "ci_not_green"),
            (facts(ci=None), "ci_not_green"),
            (facts(p1_open=None), "p1_unknown"),
            (facts(p1_open="0"), "p1_unknown"),
            (facts(p1_open=False), "p1_unknown"),
            (facts(p1_open=-1), "p1_unknown"),
            (facts(p1_open=0.0), "p1_unknown"),
            (facts(p1_open=1), "unresolved_p1"),
        ]
        for f, want in cases:
            got = dm.evaluate(f)
            self.assertEqual((got["decision"], got["reason"]), ("skip", want), want)
            self.assertIn(want, dm.REASONS)
        f = facts()
        del f["p1_open"]
        self.assertEqual(reason(f), "p1_unknown")
        f = facts()
        del f["ci"]
        self.assertEqual(reason(f), "ci_not_green")

    def test_reasons_lists_every_failure_first_wins(self):
        got = dm.evaluate(facts(author=None, draft=True, ci=model.CI_RED, p1_open=2))
        self.assertEqual(got["reason"], "not_dependabot")
        self.assertEqual(got["reasons"], ["not_dependabot", "pr_draft", "ci_red", "unresolved_p1"])
        self.assertTrue(set(got["reasons"]) <= dm.REASONS)

    def test_block_on(self):
        findings = facts(comments=[codex_comment(marker_body(unresolved=True))])
        self.assertEqual(dm.evaluate(findings)["decision"], "merge")  # p1 is the default
        self.assertEqual(dm.evaluate(findings, "p1")["decision"], "merge")
        self.assertEqual(reason(findings, "any"), "unresolved_findings")
        self.assertEqual(dm.evaluate(facts(), "any")["decision"], "merge")
        no_flag = facts(comments=[codex_comment('<!-- codex-review-state:v1 {"commit_sha": "%s", "status": "completed"} -->' % HEAD)])
        self.assertEqual(dm.evaluate(no_flag, "p1")["decision"], "merge")
        self.assertEqual(reason(no_flag, "any"), "unresolved_findings")
        self.assertEqual(reason(facts(p1_open=1), "any"), "unresolved_p1")
        for bad in ("P1", "all", "", "none", 1):
            with self.assertRaises(dm.ConfigError, msg=bad):
                dm.evaluate(facts(), bad)

    def test_codex_review_default_is_required(self):
        self.assertEqual(dm.parse_codex_review(None), "required")
        self.assertEqual(reason(facts(comments=[])), "no_codex_review")
        self.assertEqual(dm.evaluate(facts(comments=[]), "p1", "required")["reason"], "no_codex_review")
        self.assertEqual(dm.evaluate(facts(), "p1", "required")["decision"], "merge")
        for bad in ("Optional", "OPTIONAL", "", "none", "optional ", 1, True, False):
            with self.assertRaises(dm.ConfigError, msg=repr(bad)):
                dm.evaluate(facts(comments=[]), "p1", bad)

    def test_codex_review_optional_passes_a_pr_with_no_marker(self):
        ready = {"decision": "merge", "reason": "dependabot_ready", "reasons": []}
        no_marker = [
            [],
            [{"actor": "alice", "body": "looks fine"}],
            [{"actor": CODEX, "body": "To use Codex here, create an environment for this repo."}],
            # a marker from another account is not a Codex review; it does not count in either mode
            [{"actor": "mallory", "body": marker_body(OLD, status="running")}],
            [None, "text", {"actor": CODEX}],
        ]
        for comments in no_marker:
            self.assertEqual(dm.evaluate(facts(comments=comments), "p1", "optional"), ready, comments)
            self.assertEqual(dm.evaluate(facts(comments=comments), "any", "optional"), ready, comments)
            self.assertEqual(dm.evaluate(facts(comments=comments), "p1", "required")["reason"], "no_codex_review")
        # a reviewed PR is still ready
        self.assertEqual(dm.evaluate(facts(), "p1", "optional"), ready)

    def test_codex_review_optional_fails_closed_when_comments_were_not_read(self):
        for comments in (None, "", "x", {}, 0, ()):
            got = dm.evaluate(facts(comments=comments), "p1", "optional")
            self.assertEqual((got["decision"], got["reason"]), ("skip", "no_codex_review"), repr(comments))
        f = facts()
        del f["comments"]
        self.assertEqual(dm.evaluate(f, "p1", "optional")["reason"], "no_codex_review")
        self.assertEqual(dm.evaluate(f, "any", "optional")["reasons"], ["no_codex_review", "unresolved_findings"])

    def test_codex_review_optional_still_checks_a_marker_that_exists(self):
        cases = [
            (facts(comments=[codex_comment(), codex_comment()]), "ambiguous_marker"),
            (facts(comments=[codex_comment("<!-- codex-review-state:v1 {not json} -->")]), "ambiguous_marker"),
            (facts(comments=[codex_comment(marker_body(status="running"))]), "codex_review_in_progress"),
            (facts(comments=[codex_comment(marker_body(status="failed"))]), "codex_review_in_progress"),
            (facts(comments=[codex_comment(marker_body(OLD))]), "codex_review_stale_head"),
            (facts(comments=[codex_comment(marker_body(OLD, status="running"))]), "codex_review_stale_head"),
        ]
        for f, want in cases:
            for mode in ("required", "optional"):
                got = dm.evaluate(f, "p1", mode)
                self.assertEqual((got["decision"], got["reason"]), ("skip", want), (want, mode))
        findings = facts(comments=[codex_comment(marker_body(unresolved=True))])
        self.assertEqual(dm.evaluate(findings, "p1", "optional")["decision"], "merge")
        self.assertEqual(dm.evaluate(findings, "any", "optional")["reason"], "unresolved_findings")

    def test_codex_review_optional_relaxes_nothing_else(self):
        cases = [
            (facts(comments=[], author={"login": "alice", "type": "User"}), "not_dependabot"),
            (facts(comments=[], pr_state="closed"), "pr_not_open"),
            (facts(comments=[], from_fork=True), "pr_from_fork"),
            (facts(comments=[], draft=True), "pr_draft"),
            (facts(comments=[], head_sha="abc1234"), "head_sha_not_full"),
            (facts(comments=[], base_ref="release"), "base_not_default_branch"),
            (facts(comments=[], mergeable=None), "mergeability_unknown"),
            (facts(comments=[], mergeable=False), "merge_conflict"),
            (facts(comments=[], commits_meta=[]), "commits_unknown"),
            (facts(comments=[], commits_meta=[dict(GOOD_COMMIT, author="alice")]), "foreign_commits"),
            (facts(comments=[], ci=model.CI_NONE), "ci_none"),
            (facts(comments=[], ci=model.CI_PENDING), "ci_pending"),
            (facts(comments=[], ci=model.CI_UNKNOWN), "ci_unknown"),
            (facts(comments=[], ci=model.CI_RED), "ci_red"),
            (facts(comments=[], ci=None), "ci_not_green"),
            (facts(comments=[], p1_open=None), "p1_unknown"),
            (facts(comments=[], p1_open=1), "unresolved_p1"),
        ]
        for f, want in cases:
            for block_on in ("p1", "any"):
                got = dm.evaluate(f, block_on, "optional")
                self.assertEqual((got["decision"], got["reasons"]), ("skip", [want]), (want, block_on))

    def test_merge_method(self):
        self.assertEqual(dm.parse_merge_method(""), "squash")
        for m in ("squash", "merge", "rebase"):
            self.assertEqual(dm.parse_merge_method(m), m)
        for bad in ("Squash", "fast-forward", "squash "):
            with self.assertRaises(dm.ConfigError):
                dm.parse_merge_method(bad)


class OwnCheck(unittest.TestCase):
    def test_merge_job_is_never_ci(self):
        self.assertEqual(model.DEPENDABOT_MERGE_JOB_NAME, "review-loop-dependabot-merge")
        for name in ("review-loop-dependabot-merge", "Dependabot Merge / review-loop-dependabot-merge", "review-loop-gate", "x / review-loop-gate"):
            self.assertTrue(github_facts._is_own_check(name), name)
        for name in ("review-loop-dependabot-merge-2", "test", "review-loop-dependabot-merge / test", None):
            self.assertFalse(github_facts._is_own_check(name), name)
        own = {"id": 2, "name": "Dependabot Merge / review-loop-dependabot-merge", "status": "in_progress", "conclusion": None}
        ci = {"id": 1, "name": "test", "status": "completed", "conclusion": "success"}
        self.assertEqual(github_facts.ci_state([own, ci], []), (model.CI_GREEN, []))
        self.assertEqual(github_facts._foreign_runs([own]), [])

    def test_gather_facts_identity(self):
        raw = {
            "state": "open",
            "user": {"login": "dependabot[bot]", "type": "Bot"},
            "head": {"sha": "zz", "repo": {"full_name": REPO}},
            "base": {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}},
        }
        got = github_facts.gather_facts(lambda p: [], REPO, 7, False, raw_pr=raw)
        self.assertEqual((got["author"], got["base_ref"], got["default_branch"]), (BOT, "main", "main"))
        got = github_facts.gather_facts(lambda p: [], REPO, 7, False, raw_pr={"state": "closed", "user": None, "base": None})
        self.assertEqual((got["author"], got["base_ref"], got["default_branch"]), ({"login": None, "type": None}, None, None))


class SweepNeverAsksApprovalForDependabot(unittest.TestCase):
    def facts(self, author):
        return {
            "repo": REPO, "pr": 7, "head_sha": HEAD, "pr_state": "open", "from_fork": False, "draft": False,
            "tier": 3, "reviewed": [HEAD], "reviewed_complete": True, "marker": {"commit_sha": HEAD, "status": "completed",
            "has_any_findings": False, "has_unresolved_findings": False}, "marker_updated_at": NOW - 5 * H,
            "head_pushed_at": NOW - 6 * H, "p1_open": 0, "ci": model.CI_GREEN, "mergeable": True, "ledger": {},
            "author": author,
        }

    def test_classify(self):
        cfg = sweep.Config("alpha", approval_tiers="L2,L3")
        types = lambda f: [k for k, _ in sweep.classify(f, NOW, cfg)]
        self.assertEqual(types(self.facts(dict(BOT))), ["ready_unmerged"])
        for other in ({"login": "alice", "type": "User"}, {"login": "dependabot", "type": "User"}, None):
            self.assertEqual(types(self.facts(other)), ["approval_needed"], other)
        f = self.facts(None)
        del f["author"]
        self.assertEqual(types(f), ["approval_needed"])
        # the other rules still apply to Dependabot
        self.assertEqual(types(dict(self.facts(dict(BOT)), p1_open=1)), ["findings_unaddressed"])


# ---- end to end through run_gate with a fake GitHub ----

def pr_payload(number, head, user):
    return {
        "number": number,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "user": user,
        "title": "Bump something",
        "head": {"sha": head, "ref": "dependabot/pip/something", "repo": {"full_name": REPO}},
        "base": {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}},
        "merge_commit_sha": None,
        "updated_at": "2026-01-01T00:00:00Z",
        "labels": [],
        "body": "",
    }


class FakeGitHub(object):
    def __init__(self):
        self.calls = []
        self.puts = []
        self.put_codes = {}
        self.fail = {}
        self.routes = {}
        self.listing = []
        self.thread_nodes = []
        self.endless = set()
        self.add_pr(7, HEAD, dict(BOT))

    def add_pr(self, n, head, user, listed=True):
        pr = pr_payload(n, head, user)
        if listed:
            self.listing.append(pr)
        self.routes.update(
            {
                "/repos/%s/pulls/%d" % (REPO, n): pr,
                "/repos/%s/issues/%d/comments" % (REPO, n): [{"user": {"login": CODEX}, "body": marker_body(head)}],
                "/repos/%s/commits/%s/check-runs" % (REPO, head): {
                    "check_runs": [
                        {"id": 1, "name": "test", "status": "completed", "conclusion": "success", "started_at": "2026-01-01T00:00:00Z"},
                        {"id": 2, "name": "Dependabot Merge / review-loop-dependabot-merge", "status": "in_progress", "conclusion": None},
                    ]
                },
                "/repos/%s/commits/%s/status" % (REPO, head): {"statuses": []},
                "/repos/%s/commits/%s/statuses" % (REPO, head): [],
                "/repos/%s/pulls/%d/commits" % (REPO, n): [{"sha": head, "author": {"login": "dependabot[bot]"}, "committer": {"login": "web-flow"}, "commit": {"committer": {"date": "2026-01-01T00:00:00Z"}, "verification": {"verified": True, "reason": "valid"}}}],
                "/repos/%s/pulls/%d/reviews" % (REPO, n): [],
                "/repos/%s/pulls/%d/comments" % (REPO, n): [],
                "/repos/%s/pulls/%d/files" % (REPO, n): [{"filename": "requirements.txt"}],
            }
        )

    def __call__(self, method, url, headers, body=None):
        assert url.startswith("https://api.github.com"), url
        path = url[len("https://api.github.com"):]
        self.calls.append((method, path))
        base = path.split("&")[0] if "state=open" in path else path.split("?")[0]
        if base in self.fail:
            return self.fail[base], b""
        if method == "POST" and path == "/graphql":
            page = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": self.thread_nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
            return 200, json.dumps(page).encode("utf-8")
        if method == "PUT":
            m = re.match(r"\A/repos/%s/pulls/([0-9]+)/merge\Z" % re.escape(REPO), path)
            assert m, path
            self.puts.append((int(m.group(1)), json.loads(body.decode("utf-8")), headers))
            code = self.put_codes.get(int(m.group(1)), 200)
            return code, (json.dumps({"merged": True, "sha": "f" * 40}).encode("utf-8") if code == 200 else b"")
        assert method == "GET", (method, path)
        if base in self.endless:
            # a list that never ends: every page is full
            return 200, json.dumps([{"user": {"login": "alice"}, "body": "x"}] * github_facts.PER_PAGE).encode("utf-8")
        if base == "/repos/%s/pulls?state=open" % REPO:
            data = self.listing
        elif base in self.routes:
            data = self.routes[base]
        else:
            return 404, b""
        page = re.search(r"[?&]page=([0-9]+)", path)
        if page and page.group(1) != "1":
            data = [] if isinstance(data, list) else {k: ([] if isinstance(v, list) else v) for k, v in data.items()}
        return 200, json.dumps(data).encode("utf-8")

    def read(self, n):
        return any(p == "/repos/%s/pulls/%d" % (REPO, n) for _m, p in self.calls)


def env(**kw):
    e = {"GITHUB_REPOSITORY": REPO, "GH_TOKEN": TOKEN, "REVIEW_LOOP_OWN_WORKFLOWS": "Review Loop,Review Loop Sweep,Dependabot Merge"}
    e.update(kw)
    return e


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.tmp = tempfile.TemporaryDirectory()
        self.summary = os.path.join(self.tmp.name, "summary.md")

    def tearDown(self):
        self.tmp.cleanup()

    def run_merge(self, argv=(), **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run_gate.main(["dependabot-merge"] + list(argv), env=env(GITHUB_STEP_SUMMARY=self.summary, **kw), http=self.gh)
        self.out = out.getvalue()
        return rc

    def lines(self):
        return [l for l in self.out.splitlines() if " pr=" in l]

    def test_merges_with_pinned_sha_and_method(self):
        self.assertEqual(self.run_merge(), 0)
        self.assertEqual(len(self.gh.puts), 1)
        pr, body, headers = self.gh.puts[0]
        self.assertEqual(pr, 7)
        self.assertEqual(body, {"sha": HEAD, "merge_method": "squash"})
        self.assertNotIn("commit_title", body)
        self.assertNotIn("commit_message", body)
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=merged"])
        with open(self.summary, encoding="utf-8") as fh:
            self.assertIn("| #7 | `aaaaaaaaaaaa` | `merged` |", fh.read())
        # the GraphQL review threads were read for the unresolved-P1 count
        self.assertIn(("POST", "/graphql"), self.gh.calls)

    def test_method_from_env(self):
        self.assertEqual(self.run_merge(REVIEW_LOOP_MERGE_METHOD="rebase"), 0)
        self.assertEqual(self.gh.puts[0][1], {"sha": HEAD, "merge_method": "rebase"})

    def test_merge_refusals_are_outcomes(self):
        for code in (405, 409, 403, 422):
            self.gh = FakeGitHub()
            self.gh.put_codes[7] = code
            self.assertEqual(self.run_merge(), 0, code)
            self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=merge_failed:%d" % code])

    def test_read_failure_exit_1(self):
        self.gh.fail["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)] = 500
        self.assertEqual(self.run_merge(), 1)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=- result=read_failed"])
        self.gh = FakeGitHub()
        self.gh.fail["/repos/%s/pulls?state=open" % REPO] = 502
        self.assertEqual(self.run_merge(), 1)
        self.assertEqual(self.gh.puts, [])

    def test_dry_run_never_puts(self):
        self.assertEqual(self.run_merge(REVIEW_LOOP_DRY_RUN="true"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertFalse(any(m == "PUT" for m, _p in self.gh.calls))
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=dry_run_would_merge"])

    def test_skip_is_reported(self):
        self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)]["check_runs"][0]["conclusion"] = "failure"
        self.assertEqual(self.run_merge(), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=skip:ci_red"])

    def test_open_p1_thread_blocks(self):
        self.gh.routes["/repos/%s/pulls/7/reviews" % REPO] = [{"user": {"login": CODEX}, "commit_id": HEAD, "body": "![P1 Badge](x)"}]
        self.assertEqual(self.run_merge(), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("result=skip:unresolved_p1", self.out)

    def test_one_pr_raising_does_not_stop_the_others(self):
        self.gh.add_pr(8, HEAD2, dict(BOT))
        self.gh.routes["/repos/%s/issues/7/comments" % REPO] = [{"user": "not-an-object", "body": "x"}]
        self.assertEqual(self.run_merge(), 1)
        self.assertEqual([p for p, _b, _h in self.gh.puts], [8])
        self.assertEqual(
            self.lines(),
            [
                "review-loop-dependabot: pr=7 head=- result=read_failed",
                "review-loop-dependabot: pr=8 head=cccccccccccc result=merged",
            ],
        )

    def test_prefilter_skips_non_dependabot_without_reading_them(self):
        self.gh.add_pr(9, HEAD2, {"login": "dependabot", "type": "User"})
        self.gh.listing[-1]["title"] = "Bump x from 1 to 2"
        self.assertEqual(self.run_merge(), 0)
        self.assertFalse(self.gh.read(9))
        self.assertEqual([p for p, _b, _h in self.gh.puts], [7])

    def test_author_from_gather_when_list_lacks_it(self):
        self.gh.listing[0] = {"number": 7}  # no user in the list payload: decided after gather_pr
        self.gh.add_pr(9, HEAD2, {"login": "alice", "type": "User"})
        self.gh.listing[-1] = {"number": 9}
        self.assertEqual(self.run_merge(), 0)
        self.assertEqual([p for p, _b, _h in self.gh.puts], [7])
        self.assertEqual(len(self.lines()), 1)

    def test_single_pr_flag(self):
        self.gh.add_pr(9, HEAD2, {"login": "alice", "type": "User"})
        self.assertEqual(self.run_merge(["--pr", "9"]), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=9 head=cccccccccccc result=skip:not_dependabot"])
        self.assertFalse(any("state=open" in p for _m, p in self.gh.calls))
        self.assertEqual(self.run_merge(["--pr", "7"]), 0)
        self.assertEqual([p for p, _b, _h in self.gh.puts], [7])

    def test_bad_config_exit_2_before_any_call(self):
        self.assertEqual(self.run_merge(REVIEW_LOOP_BLOCK_ON="everything"), 2)
        self.assertEqual(self.run_merge(REVIEW_LOOP_MERGE_METHOD="fast-forward"), 2)
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="Optional"), 2)
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="off"), 2)
        self.assertEqual(self.gh.calls, [])

    def no_codex_comment(self, n=7):
        self.gh.routes["/repos/%s/issues/%d/comments" % (REPO, n)] = [{"user": {"login": "alice"}, "body": "hi"}]

    def test_codex_review_env_default_and_empty_are_required(self):
        self.no_codex_comment()
        for kw in ({}, {"REVIEW_LOOP_CODEX_REVIEW": ""}, {"REVIEW_LOOP_CODEX_REVIEW": "required"}):
            self.gh.puts[:] = []
            self.assertEqual(self.run_merge(**kw), 0, kw)
            self.assertEqual(self.gh.puts, [], kw)
            self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=skip:no_codex_review"])
            self.assertTrue(self.out.rstrip().endswith(" dry_run=false codex_review=required"), self.out)

    def test_codex_review_optional_merges_an_unreviewed_pr(self):
        self.no_codex_comment()
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual([(p, b) for p, b, _h in self.gh.puts], [(7, {"sha": HEAD, "merge_method": "squash"})])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=merged"])
        self.assertTrue(self.out.rstrip().endswith(" dry_run=false codex_review=optional"), self.out)
        # the unresolved-P1 count was still read
        self.assertIn(("POST", "/graphql"), self.gh.calls)

    def test_codex_review_optional_still_blocks(self):
        # an open Codex P1 on the head, with no marker comment
        self.no_codex_comment()
        self.gh.routes["/repos/%s/pulls/7/reviews" % REPO] = [{"user": {"login": CODEX}, "commit_id": HEAD, "body": "![P1 Badge](x)"}]
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("result=skip:unresolved_p1", self.out)
        # red CI
        self.gh = FakeGitHub()
        self.no_codex_comment()
        self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)]["check_runs"][0]["conclusion"] = "failure"
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("result=skip:ci_red", self.out)
        # a review that is running for this head
        self.gh = FakeGitHub()
        self.gh.routes["/repos/%s/issues/7/comments" % REPO] = [{"user": {"login": CODEX}, "body": marker_body(HEAD, status="running")}]
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("result=skip:codex_review_in_progress", self.out)
        # a human author is never merged, also with --pr
        self.gh = FakeGitHub()
        self.gh.add_pr(9, HEAD2, {"login": "alice", "type": "User"})
        self.no_codex_comment(9)
        self.assertEqual(self.run_merge(["--pr", "9"], REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("result=skip:not_dependabot", self.out)

    def test_codex_review_optional_comment_read_failure_is_read_failed(self):
        self.gh.fail["/repos/%s/issues/7/comments" % REPO] = 500
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 1)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=- result=read_failed"])

    def test_codex_review_optional_unusable_comment_list_is_read_failed(self):
        path = "/repos/%s/issues/7/comments" % REPO
        # the API answers 200 with something that is not a list
        for payload in ({"message": "x"}, "text", None, 7):
            self.gh = FakeGitHub()
            self.gh.routes[path] = payload
            self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 1, repr(payload))
            self.assertEqual(self.gh.puts, [], repr(payload))
            self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=- result=read_failed"])
        # more comment pages than the reader accepts: the marker could be on a page that was not read
        self.gh = FakeGitHub()
        self.gh.endless.add(path)
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 1)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=- result=read_failed"])
        pages = [p for m, p in self.gh.calls if m == "GET" and p.startswith(path)]
        self.assertEqual(
            [int(re.search(r"[?&]page=([0-9]+)", p).group(1)) for p in pages],
            list(range(1, github_facts.MAX_PAGES + 1)),
        )

    def test_codex_review_optional_unresolved_p1_thread_blocks_with_no_marker(self):
        thread = {"isResolved": False, "comments": {"nodes": [{"author": {"login": CODEX}, "body": "![P1 Badge](x) fix this"}]}}
        self.no_codex_comment()
        self.gh.thread_nodes = [thread]
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.lines(), ["review-loop-dependabot: pr=7 head=aaaaaaaaaaaa result=skip:unresolved_p1"])
        # the same thread, resolved: the PR merges
        self.gh = FakeGitHub()
        self.no_codex_comment()
        self.gh.thread_nodes = [dict(thread, isResolved=True)]
        self.assertEqual(self.run_merge(REVIEW_LOOP_CODEX_REVIEW="optional"), 0)
        self.assertEqual([p for p, _b, _h in self.gh.puts], [7])

    def test_no_token_or_headers_in_output(self):
        self.gh.add_pr(8, HEAD2, dict(BOT))
        self.gh.put_codes[8] = 403
        self.gh.fail["/repos/%s/pulls/%d/files" % (REPO, 7)] = 500
        self.run_merge()
        self.assertEqual(self.gh.puts[0][2]["Authorization"], "Bearer " + TOKEN)
        with open(self.summary, encoding="utf-8") as fh:
            text = self.out + fh.read()
        for secret in (TOKEN, "Bearer", "Authorization", "Bump", "dependabot/pip"):
            self.assertNotIn(secret, text)


class WorkflowFile(unittest.TestCase):
    def text(self):
        for rel in (".github/workflows/review-loop-dependabot-merge.yml", "gh-workflows/review-loop-dependabot-merge.yml"):
            if (ROOT / rel).exists():
                return (ROOT / rel).read_text(encoding="utf-8")
        self.fail("workflow file missing")

    def test_permissions_exact(self):
        lines = self.text().splitlines()
        self.assertIn("permissions: {}", lines)
        start = lines.index("    permissions:")
        perms = {}
        for line in lines[start + 1:]:
            if not line.startswith("      ") or not line.strip():
                break
            key, _sep, value = line.strip().partition(":")
            perms[key] = value.strip()
        self.assertEqual(
            perms,
            {"actions": "read", "checks": "read", "contents": "write", "issues": "read", "pull-requests": "write", "statuses": "read"},
        )
        self.assertEqual(sum(1 for l in lines if l.strip().startswith("permissions:")), 2)
        self.assertIn("      group: review-loop-dependabot-merge-${{ github.repository }}", lines)
        self.assertIn("    name: review-loop-dependabot-merge", lines)
        self.assertFalse(any(l.strip().startswith("secrets:") or re.search(r"\$\{\{\s*secrets\.", l) for l in lines))

    def test_no_input_interpolation_in_run(self):
        lines = self.text().splitlines()
        runs = 0
        i = 0
        while i < len(lines):
            line = lines[i]
            m = re.match(r"\A(\s*)(?:- )?run:(.*)\Z", line)
            if m:
                runs += 1
                block = [m.group(2)]
                indent = len(m.group(1))
                i += 1
                while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                    block.append(lines[i])
                    i += 1
                text = "\n".join(block)
                self.assertNotIn("${{", text)
                continue
            i += 1
        self.assertEqual(runs, 2)
        self.assertIn("gate/ops/review-loop-gate/run_gate.py", self.text())

    def test_codex_review_input_defaults_to_required_and_reaches_the_env(self):
        lines = self.text().splitlines()
        start = lines.index("      codex_review:")
        block = []
        for line in lines[start + 1:]:
            if not line.startswith("        "):
                break
            block.append(line.strip())
        self.assertIn("type: string", block)
        self.assertIn("default: required", block)
        self.assertEqual(sum(1 for l in lines if "REVIEW_LOOP_CODEX_REVIEW" in l), 1)
        self.assertIn("          REVIEW_LOOP_CODEX_REVIEW: ${{ inputs.codex_review }}", lines)




class CommitProvenance(unittest.TestCase):
    def test_good_commit_merges(self):
        self.assertEqual(dm.evaluate(facts())["decision"], "merge")

    def test_foreign_or_unsigned_commit_blocks(self):
        bad = (
            dict(GOOD_COMMIT, author="someone"),
            dict(GOOD_COMMIT, committer="someone"),
            dict(GOOD_COMMIT, verified=False),
            dict(GOOD_COMMIT, reason="unsigned"),
            dict(GOOD_COMMIT, author=None),
        )
        for c in bad:
            self.assertEqual(reason(facts(commits_meta=[dict(GOOD_COMMIT), c])), "foreign_commits", c)

    def test_missing_commits_block(self):
        self.assertEqual(reason(facts(commits_meta=[])), "commits_unknown")
        self.assertEqual(reason(facts(commits_meta=None)), "commits_unknown")

    def test_commits_meta_extraction(self):
        from review_loop_gate import sweep_facts

        raw = [{"author": {"login": "dependabot[bot]"}, "committer": {"login": "web-flow"},
                "commit": {"verification": {"verified": True, "reason": "valid"}}}, {}, None]
        meta = sweep_facts.commits_meta(raw)
        self.assertTrue(dm.commits_are_dependabot(meta[:1]))
        self.assertFalse(dm.commits_are_dependabot(meta))


if __name__ == "__main__":
    unittest.main()
