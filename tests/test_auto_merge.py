"""Auto-merge for ordinary PRs: tier boundaries, preconditions, labels (missing ones too), end to end."""

import contextlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

import run_gate  # noqa: E402
from review_loop_gate import auto_merge as am  # noqa: E402
from review_loop_gate import github_facts, model  # noqa: E402

HEAD = "d" * 40
OLD = "e" * 40
REPO = "acme/widgets"
CODEX = "chatgpt-codex-connector[bot]"
HUMAN = {"login": "alice", "type": "User"}
BOT = {"login": "dependabot[bot]", "type": "Bot"}
TOKEN = "tok-not-a-real-token-0123456789"


def marker_body(sha=HEAD, status="completed", unresolved=False):
    state = {"commit_sha": sha, "status": status}
    if status == "completed":
        state.update(has_any_findings=unresolved, has_unresolved_findings=unresolved)
    return "<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 %s -->\n" % json.dumps(
        {"code_review": state}
    )


def edits_page(bodies, cursor=None, total=None):
    """One GraphQL userContentEdits page: each body is the whole comment as one edit left it."""
    return {"data": {"node": {"userContentEdits": {
        "totalCount": len(bodies) if total is None else total,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        "nodes": [{"diff": b} for b in bodies],
    }}}}


def facts(**kw):
    f = {
        "repo": REPO,
        "pr": 9,
        "author": dict(HUMAN),
        "pr_state": "open",
        "from_fork": False,
        "draft": False,
        "head_sha": HEAD,
        "base_ref": "main",
        "default_branch": "main",
        "mergeable": True,
        "comments": [{"actor": CODEX, "body": marker_body()}],
        "reviewed": [HEAD],
        "reviewed_complete": True,
        "ci": model.CI_GREEN,
        "p1_open": 0,
        "codex_open": 0,
        "labels": [],
        "body": "Refactor the cart module.",
        "files": ["src/cart.py", "tests/test_cart.py"],
        "previous_files": [],
        "behind_by": 0,
        "base_overlap": [],
    }
    f.update(kw)
    return f


CFG = am.Config()


def verdict(f, cfg=CFG):
    return am.evaluate(f, cfg)


def reason(f, cfg=CFG):
    return verdict(f, cfg)["reason"]


class TierBoundaries(unittest.TestCase):
    def test_ordinary_l2_merges(self):
        v = verdict(facts())
        self.assertEqual((v["decision"], v["tier"], v["reason"]), ("merge", 2, am.READY))
        self.assertEqual(v["labels"], (["auto-merge"], []))

    def test_l0_and_l1_merge(self):
        for label, tier in (("risk:L0", 0), ("risk:L1", 1)):
            v = verdict(facts(labels=[label]))
            self.assertEqual((v["decision"], v["tier"]), ("merge", tier), label)

    def test_l2_label_and_body_line_still_merge(self):
        self.assertEqual(verdict(facts(labels=["risk:L2"]))["decision"], "merge")
        self.assertEqual(verdict(facts(body="risk_tier: L2"))["decision"], "merge")

    def test_l3_by_label_body_default_or_path_never_merges(self):
        cases = [
            facts(labels=["risk:L3"]),
            facts(body="risk_tier: L3\nrest"),
            facts(files=[".github/workflows/ci.yml"]),
            facts(files=["db/migrations/0004.sql"]),
            facts(files=["src/a.py"], previous_files=["migrations/a.py"]),
            facts(files=["src/a.py", "docs/b.md", "terraform/main.tf"]),
        ]
        for f in cases:
            v = verdict(f)
            self.assertEqual((v["decision"], v["tier"]), ("skip", 3), f)
            self.assertIn("tier_l3", v["reasons"])
            self.assertEqual(v["labels"][0][-1], "needs-approval", f)
            self.assertNotIn("auto-merge", v["labels"][0])
        self.assertEqual(verdict(facts(), am.Config(default_tier="L3"))["tier"], 3)

    def test_merge_l3_lets_l3_merge_with_the_auto_merge_label(self):
        cfg = am.Config(merge_l3=True)
        for f in (facts(labels=["risk:L3"]), facts(files=["db/migrations/0004.sql"]), facts(files=[".github/workflows/ci.yml"])):
            v = verdict(f, cfg)
            self.assertEqual((v["decision"], v["tier"], v["reason"]), ("merge", 3, am.READY), f)
            self.assertIn("auto-merge", v["labels"][0])
            self.assertNotIn("needs-approval", v["labels"][0])

    def test_merge_l3_keeps_human_holds_and_other_conditions(self):
        cfg = am.Config(merge_l3=True)
        l3 = dict(labels=["risk:L3"])
        self.assertEqual(reason(facts(labels=["risk:L3", "needs-approval"]), cfg), "approval_label")
        self.assertEqual(reason(facts(labels=["risk:L3", "hold"]), cfg), "hold_label")
        self.assertEqual(reason(facts(ci=model.CI_RED, **l3), cfg), "ci_red")
        self.assertEqual(reason(facts(p1_open=1, **l3), cfg), "unresolved_p1")
        self.assertEqual(reason(facts(comments=[{"actor": CODEX, "body": marker_body(sha=OLD)}], **l3), cfg), "codex_review_stale_head")
        self.assertEqual(reason(facts(reviewed=["1" * 40, "2" * 40, "3" * 40, HEAD], **l3), cfg), "over_round_cap")
        v = verdict(facts(labels=["risk:L3", "needs-approval"]), cfg)
        self.assertNotIn("auto-merge", v["labels"][0])

    def test_merge_l3_must_be_a_bool(self):
        for bad in ("true", 1, None):
            with self.assertRaises(am.ConfigError):
                am.Config(merge_l3=bad)

    def test_label_cannot_lower_a_path_l3(self):
        v = verdict(facts(labels=["risk:L0"], files=["migrations/1.sql"]))
        self.assertEqual((v["decision"], v["tier"]), ("skip", 3))

    def test_caller_l3_paths(self):
        cfg = am.Config(l3_paths="services/payments/")
        self.assertEqual(reason(facts(files=["services/payments/x.py"]), cfg), "tier_l3")
        self.assertEqual(reason(facts(files=["services/search/x.py"]), cfg), am.READY)

    def test_infra_only_path_is_not_l3(self):
        v = verdict(facts(files=["Dockerfile", "src/a.py"]))
        self.assertEqual((v["decision"], v["tier"]), ("merge", 2))
        self.assertEqual(v["labels"], (["infra", "auto-merge"], []))

    def test_workflow_change_gets_all_l3_labels(self):
        v = verdict(facts(files=[".github/workflows/ci.yml"]))
        self.assertEqual(v["labels"], (["infra", "needs-approval"], []))


ALLOW = am.Config(default_tier="L3", l0_paths="docs/,*.md", l1_paths="tests/,src/ui/", l2_paths="src/")


class Allowlists(unittest.TestCase):
    """Caller l0/l1/l2_paths: highest tier over the changed files, unlisted files are L3, labels only raise."""

    def test_all_files_listed_as_l1_gives_l1(self):
        v = verdict(facts(files=["tests/test_cart.py", "tests/helpers.py"]), ALLOW)
        self.assertEqual((v["decision"], v["tier"]), ("merge", 1))
        self.assertEqual(v["paths"]["unlisted"], [])

    def test_highest_tier_over_files_wins(self):
        self.assertEqual(verdict(facts(files=["README.md"]), ALLOW)["tier"], 0)
        self.assertEqual(verdict(facts(files=["README.md", "tests/a.py"]), ALLOW)["tier"], 1)
        self.assertEqual(verdict(facts(files=["README.md", "tests/a.py", "src/cart.py"]), ALLOW)["tier"], 2)
        # src/ui/ is on both l1 and l2 (via src/): the higher list wins
        self.assertEqual(verdict(facts(files=["src/ui/button.js"]), ALLOW)["tier"], 2)

    def test_one_unlisted_file_gives_l3(self):
        v = verdict(facts(files=["tests/test_cart.py", "scripts/release.sh"]), ALLOW)
        self.assertEqual((v["decision"], v["tier"], v["reason"]), ("skip", 3, "tier_l3"))
        self.assertEqual(v["paths"]["unlisted"], ["scripts/release.sh"])
        self.assertEqual(v["labels"], (["needs-approval"], []))

    def test_unlisted_previous_name_of_rename_gives_l3(self):
        v = verdict(facts(files=["tests/moved.py"], previous_files=["scripts/moved.py"]), ALLOW)
        self.assertEqual(v["tier"], 3)

    def test_label_lowering_the_tier_is_ignored(self):
        for label in ("risk:L0", "risk:L1", "risk:L2"):
            v = verdict(facts(files=["scripts/release.sh"], labels=[label]), ALLOW)
            self.assertEqual((v["tier"], v["reason"]), (3, "tier_l3"), label)
        self.assertEqual(verdict(facts(files=["src/cart.py"], labels=["risk:L0"]), ALLOW)["tier"], 2)

    def test_label_and_body_can_raise(self):
        self.assertEqual(verdict(facts(files=["README.md"], labels=["risk:L2"]), ALLOW)["tier"], 2)
        self.assertEqual(verdict(facts(files=["README.md"], labels=["risk:L3"]), ALLOW)["reason"], "tier_l3")
        self.assertEqual(verdict(facts(files=["README.md"], body="risk_tier: L1"), ALLOW)["tier"], 1)

    def test_l3_rules_beat_the_allowlist(self):
        cfg = am.Config(l0_paths=".github/,docs/", l3_paths="docs/secret/")
        self.assertEqual(verdict(facts(files=[".github/workflows/ci.yml"]), cfg)["tier"], 3)
        self.assertEqual(verdict(facts(files=["docs/secret/a.md"]), cfg)["tier"], 3)
        self.assertEqual(verdict(facts(files=["docs/a.md"]), cfg)["tier"], 0)

    def test_matching_is_case_insensitive_and_anchored(self):
        self.assertEqual(verdict(facts(files=["TESTS/a.py"]), ALLOW)["tier"], 1)
        # same syntax as l3_paths: "tests/" (no inner "/") matches at any depth, "src/ui/" is anchored
        self.assertEqual(verdict(facts(files=["lib/tests/a.py"]), ALLOW)["tier"], 1)
        self.assertEqual(verdict(facts(files=["lib/src/ui/a.js"]), ALLOW)["tier"], 2)
        self.assertEqual(verdict(facts(files=["lib/a.py"]), ALLOW)["tier"], 3)

    def test_no_changed_files_falls_back_to_default_tier(self):
        self.assertEqual(verdict(facts(files=[]), ALLOW)["tier"], 3)
        self.assertEqual(verdict(facts(files=[]), am.Config(l1_paths="tests/"))["tier"], 2)

    def test_empty_lists_keep_current_behaviour(self):
        empty = am.Config(l0_paths="", l1_paths=" , \n", l2_paths="")
        self.assertFalse(empty.allow)
        for f in (
            facts(),
            facts(files=["scripts/release.sh"]),
            facts(labels=["risk:L0"]),
            facts(labels=["risk:L1"], files=["scripts/release.sh"]),
            facts(labels=["risk:L1"], body="risk_tier: L2"),
            facts(files=["migrations/1.sql"], labels=["risk:L0"]),
        ):
            self.assertEqual(verdict(f, empty), verdict(f, CFG))
        # a label still lowers the default tier when the allowlist is off
        self.assertEqual(verdict(facts(labels=["risk:L0"]), am.Config(default_tier="L3"))["tier"], 0)
        self.assertEqual(verdict(facts(files=["scripts/x.sh"]), CFG)["tier"], 2)

    def test_bad_allowlist_patterns_are_config_errors(self):
        for kw in (dict(l0_paths="*"), dict(l1_paths="../x"), dict(l2_paths="src/[ab]"), dict(l0_paths=",".join("d%d/" % i for i in range(101)))):
            with self.assertRaises(am.ConfigError, msg=kw):
                am.Config(**kw)


class Preconditions(unittest.TestCase):
    def test_ci_must_be_green(self):
        for ci, why in ((model.CI_RED, "ci_red"), (model.CI_PENDING, "ci_pending"), (model.CI_UNKNOWN, "ci_unknown"),
                        (model.CI_NONE, "ci_none"), (None, "ci_not_green"), ("weird", "ci_not_green")):
            self.assertEqual(reason(facts(ci=ci)), why, ci)

    def test_unresolved_p1_blocks(self):
        self.assertEqual(reason(facts(p1_open=1)), "unresolved_p1")
        for bad in (None, -1, True, "0"):
            self.assertEqual(reason(facts(p1_open=bad)), "p1_unknown", bad)

    def test_open_decision_items_block(self):
        for body in ("- [ ] decide the cache size", "Notes\n* [ ] pick one", "1. [ ] approve", "> - [ ] quoted"):
            v = verdict(facts(body=body))
            self.assertEqual(v["reason"], "open_decision_items", body)
            self.assertEqual(v["open_items"], 1)

    def test_closed_items_comments_and_code_do_not_block(self):
        for body in ("- [x] done", "- [X] done", "<!-- - [ ] template hint -->", "```\n- [ ] in code\n```", "- [] not a box", ""):
            self.assertEqual(reason(facts(body=body)), am.READY, body)
        self.assertEqual(am.open_decision_items(None), 0)

    def test_crlf_bodies(self):
        self.assertEqual(am.open_decision_items("Plan\r\n- [ ] pick\r\n- [x] done\r\n"), 1)
        self.assertEqual(am.open_decision_items("```\r\n- [ ] code\r\n```\r\nok"), 0)

    def test_hold_and_approval_labels_block(self):
        for label in ("do-not-merge", "Needs-Decision", "blocked", "hold", "WIP"):
            self.assertEqual(reason(facts(labels=[label])), "hold_label", label)
        v = verdict(facts(labels=["needs-approval", "auto-merge"]))
        self.assertEqual(v["reason"], "approval_label")
        self.assertEqual(v["labels"], ([], ["auto-merge"]))
        self.assertEqual(reason(facts(labels=["blocked"]), am.Config(hold_labels="")), am.READY)

    def test_auto_merge_label_alone_proves_nothing(self):
        v = verdict(facts(labels=["auto-merge"], files=["migrations/1.sql"]))
        self.assertEqual(v["reason"], "tier_l3")
        self.assertEqual(v["labels"], (["needs-approval"], ["auto-merge"]))

    def test_codex_review_required_on_head(self):
        self.assertEqual(reason(facts(comments=[])), "no_codex_review")
        self.assertEqual(reason(facts(comments=[{"actor": "alice", "body": marker_body()}])), "no_codex_review")
        two = [{"actor": CODEX, "body": marker_body()}] * 2
        self.assertEqual(reason(facts(comments=two)), "ambiguous_marker")
        self.assertEqual(reason(facts(comments=[{"actor": CODEX, "body": marker_body(sha=OLD)}])), "codex_review_stale_head")
        self.assertEqual(reason(facts(comments=[{"actor": CODEX, "body": marker_body(status="in_progress")}])), "codex_review_in_progress")

    def test_block_on_any(self):
        f = facts(comments=[{"actor": CODEX, "body": marker_body(unresolved=True)}])
        self.assertEqual(reason(f), am.READY)
        self.assertEqual(reason(f, am.Config(block_on="any")), "unresolved_findings")

    def test_round_cap(self):
        many = ["%040x" % i for i in range(1, 5)]
        self.assertEqual(reason(facts(reviewed=many)), "over_round_cap")
        self.assertEqual(reason(facts(reviewed=many[:3])), am.READY)
        self.assertEqual(reason(facts(reviewed=many[:2], labels=["risk:L0"])), "over_round_cap")

    def test_state_checks(self):
        cases = {
            "pr_not_open": dict(pr_state="closed"),
            "pr_from_fork": dict(from_fork=True),
            "pr_draft": dict(draft=True),
            "head_sha_not_full": dict(head_sha="abc"),
            "base_not_default_branch": dict(base_ref="release"),
            "dependabot_pr": dict(author=dict(BOT)),
            "files_unknown": dict(files=None),
            "merge_conflict": dict(mergeable=False),
            "mergeability_unknown": dict(mergeable=None),
        }
        for why, over in cases.items():
            self.assertEqual(reason(facts(**over)), why, over)

    def test_every_reason_is_declared_and_all_are_listed(self):
        f = facts(ci=model.CI_RED, p1_open=2, body="- [ ] x", labels=["hold"], mergeable=False)
        v = verdict(f)
        self.assertEqual(v["reasons"], ["hold_label", "open_decision_items", "ci_red", "unresolved_p1", "merge_conflict"])
        for r in v["reasons"]:
            self.assertIn(r, am.REASONS)

    def test_garbage_facts_do_not_raise(self):
        self.assertEqual(am.evaluate(None, CFG)["decision"], "skip")


class LabelPlan(unittest.TestCase):
    def test_existing_labels_are_not_re_added(self):
        v = verdict(facts(labels=["Auto-Merge"]))
        self.assertEqual(v["labels"], ([], []))
        v = verdict(facts(labels=["infra", "needs-approval"], files=[".github/workflows/x.yml"]))
        self.assertEqual(v["labels"], ([], []))

    def test_approval_label_is_never_removed(self):
        v = verdict(facts(labels=["needs-approval"]))
        self.assertNotIn("needs-approval", v["labels"][1])
        self.assertEqual(v["labels"], ([], []))

    def test_custom_names(self):
        cfg = am.Config(auto_merge_label="lane:auto", approval_label="needs-owner-approval", infra_label="area:infra")
        self.assertEqual(verdict(facts(files=["migrations/x.sql", "Dockerfile"]), cfg)["labels"],
                         (["area:infra", "needs-owner-approval"], []))

    def test_config_validation(self):
        for kw in (dict(default_tier="L4"), dict(auto_merge_label="bad\nname"), dict(approval_label="auto-merge"),
                   dict(hold_labels="ok,bad\tname"), dict(hold_labels="auto-merge"), dict(block_on="all"),
                   dict(l3_paths="../x")):
            with self.assertRaises(am.ConfigError, msg=kw):
                am.Config(**kw)


# ---------------------------------------------------------------- end to end, against a fake GitHub


def pr_payload(n, head=HEAD, user=None, labels=(), body="", draft=False, ref="feature", head_repo=REPO):
    return {
        "number": n,
        "state": "open",
        "draft": draft,
        "merged": False,
        "mergeable": True,
        "user": user or dict(HUMAN),
        "title": "Change",
        "head": {"sha": head, "ref": ref, "repo": {"full_name": head_repo}},
        "base": {"ref": "main", "repo": {"full_name": REPO, "default_branch": "main"}},
        "merge_commit_sha": None,
        "updated_at": "2026-01-01T00:00:00Z",
        "created_at": "2026-01-01T00:00:00Z",
        "labels": [{"name": l} for l in labels],
        "body": body,
    }


class FakeGitHub(object):
    def __init__(self, existing_labels=("auto-merge", "needs-approval", "infra")):
        self.calls, self.puts, self.posts, self.deletes = [], [], [], []
        self.routes, self.listing, self.fail = {}, [], {}
        self.labels = set(existing_labels)
        self.label_create_code = 201
        self.put_code = 200
        self.refs, self.ref_deletes, self.update_refs_error = {}, [], None
        self.closed, self.protected, self.edits = [], set(), {}
        self.threads = []  # the review threads of every PR; None: an unusable reply
        self.routes["/repos/%s" % REPO] = {"node_id": "R_repo", "full_name": REPO}

    def add_pr(self, n, files, previous=None, compare=None, **kw):
        pr = pr_payload(n, **kw)
        head = pr["head"]["sha"]
        self.refs.setdefault(pr["head"]["ref"], head)
        self.listing.append(pr)
        file_items = [{"filename": f} for f in files]
        for item, prev in zip(file_items, previous or []):
            if prev:
                item["previous_filename"] = prev
        self.routes.update(
            {
                "/repos/%s/pulls/%d" % (REPO, n): pr,
                "/repos/%s/issues/%d/comments" % (REPO, n): [{"user": {"login": CODEX}, "node_id": "IC_%d" % n, "body": marker_body(head)}],
                "/repos/%s/commits/%s/check-runs" % (REPO, head): {
                    "check_runs": [
                        {"id": 1, "name": "test", "status": "completed", "conclusion": "success", "started_at": "2026-01-01T00:00:00Z"},
                        {"id": 2, "name": "Auto Merge / review-loop-auto-merge", "status": "in_progress", "conclusion": None},
                    ]
                },
                "/repos/%s/commits/%s/status" % (REPO, head): {"statuses": []},
                "/repos/%s/commits/%s/statuses" % (REPO, head): [],
                "/repos/%s/pulls/%d/commits" % (REPO, n): [{"sha": head, "author": {"login": "alice"}, "committer": {"login": "alice"}, "commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}}],
                "/repos/%s/pulls/%d/reviews" % (REPO, n): [],
                "/repos/%s/pulls/%d/comments" % (REPO, n): [],
                "/repos/%s/pulls/%d/files" % (REPO, n): file_items,
                "/repos/%s/compare/%s...main" % (REPO, head): compare or {"ahead_by": 0, "files": []},
            }
        )
        return pr

    def bodies_of(self, node_id):
        """The current body of the stored issue comment with this node id, as a one-version history."""
        return [
            c["body"]
            for path, items in self.routes.items()
            if path.endswith("/comments") and "/issues/" in path
            for c in items
            if isinstance(c, dict) and c.get("node_id") == node_id
        ]

    def labels_on(self, n):
        return [l["name"] for l in self.routes["/repos/%s/pulls/%d" % (REPO, n)]["labels"]]

    def __call__(self, method, url, headers, body=None):
        parts = urllib.parse.urlsplit(url)
        assert (parts.scheme, parts.netloc) == ("https", "api.github.com"), url
        path = parts.path + ("?" + parts.query if parts.query else "")
        self.calls.append((method, path))
        base = path.split("&")[0] if "state=open" in path else path.split("?")[0]
        if (method, base) in self.fail:
            return self.fail[(method, base)], b""
        data = json.loads(body.decode("utf-8")) if body else None
        if method == "POST" and path == "/graphql" and "updateRefs" in data["query"]:
            (u,) = data["variables"]["updates"]
            assert data["variables"]["repo"] == "R_repo" and u["afterOid"] == "0" * 40, data
            name = u["name"][len("refs/heads/"):]
            if self.update_refs_error:
                return self.update_refs_error
            if self.refs.get(name) != u["beforeOid"]:
                return 200, json.dumps({"data": {"updateRefs": None}, "errors": [{"message": "refused"}]}).encode()
            del self.refs[name]
            self.ref_deletes.append(name)
            return 200, json.dumps({"data": {"updateRefs": {"clientMutationId": None}}}).encode()
        if method == "POST" and path == "/graphql" and "closingIssuesReferences" in data["query"]:
            return 200, json.dumps({"data": {"repository": {
                "defaultBranchRef": {"name": "main"}, "pullRequest": None, "pullRequests": {"nodes": []}}}}).encode("utf-8")
        if method == "POST" and path == "/graphql" and "userContentEdits" in data["query"]:
            # The edit history of the Codex summary comment: by default one version, the body as it is now.
            reply = self.edits.get(data["variables"]["id"])
            if reply is None:
                reply = edits_page(self.bodies_of(data["variables"]["id"]))
            if isinstance(reply, dict) and "pages" in reply:
                reply = reply["pages"][data["variables"]["after"]]
            return 200, json.dumps(reply).encode("utf-8")
        if method == "POST" and path == "/graphql":
            page = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": self.threads, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
            return 200, b"{}" if self.threads is None else json.dumps(page).encode("utf-8")
        m = re.match(r"\A/repos/%s/labels/(.+)\Z" % re.escape(REPO), base)
        if method == "GET" and m:
            name = urllib.parse.unquote(m.group(1))
            return (200, json.dumps({"name": name}).encode()) if name in self.labels else (404, b"")
        if method == "POST" and base == "/repos/%s/labels" % REPO:
            self.posts.append(("create", data))
            if self.label_create_code == 201:
                self.labels.add(data["name"])
            return self.label_create_code, b"{}"
        m = re.match(r"\A/repos/%s/issues/([0-9]+)/labels\Z" % re.escape(REPO), base)
        if method == "POST" and m:
            n = int(m.group(1))
            self.posts.append(("label", n, data))
            for name in data["labels"]:
                assert name in self.labels, "a label must exist before it is added"
                self.routes["/repos/%s/pulls/%d" % (REPO, n)]["labels"].append({"name": name})
            return 200, b"[]"
        m = re.match(r"\A/repos/%s/issues/([0-9]+)/labels/(.+)\Z" % re.escape(REPO), base)
        if method == "DELETE" and m:
            n, name = int(m.group(1)), urllib.parse.unquote(m.group(2))
            self.deletes.append((n, name))
            pr = self.routes["/repos/%s/pulls/%d" % (REPO, n)]
            pr["labels"] = [l for l in pr["labels"] if l["name"] != name]
            return 200, b"[]"
        m = re.match(r"\A/repos/%s/issues/([0-9]+)/comments\Z" % re.escape(REPO), base)
        if method == "POST" and m:
            self.posts.append(("comment", int(m.group(1)), data))
            return 201, b"{}"
        assert not (method == "DELETE" and "/git/refs/" in base), "no non-atomic ref delete"
        m = re.match(r"\A/repos/%s/git/ref/heads/(.+)\Z" % re.escape(REPO), base)
        if m and method == "GET":
            name = urllib.parse.unquote(m.group(1))
            if name not in self.refs:
                return 404, b""
            return 200, json.dumps({"ref": "refs/heads/" + name, "object": {"sha": self.refs[name]}}).encode("utf-8")
        if method == "PUT":
            m = re.match(r"\A/repos/%s/pulls/([0-9]+)/merge\Z" % re.escape(REPO), path)
            assert m, path
            self.puts.append((int(m.group(1)), data))
            code = self.put_code
            return code, (json.dumps({"merged": True, "sha": "f" * 40}).encode("utf-8") if code == 200 else b"")
        assert method == "GET", (method, path)
        m = re.match(r"\A/repos/%s/pulls\?base=([^&]+)\Z" % re.escape(REPO), base)
        if m:
            name = urllib.parse.unquote(m.group(1))
            open_prs = [p for p in self.listing if p["state"] == "open" and p["base"]["ref"] == name]
            return 200, json.dumps(open_prs[:1]).encode("utf-8")
        m = re.match(r"\A/repos/%s/pulls\?head=([^&]+)\Z" % re.escape(REPO), base)
        if m:
            owner, _, name = urllib.parse.unquote(m.group(1)).partition(":")
            merged = {n for n, _ in self.puts} if self.put_code == 200 else set()
            open_prs = [p for p in self.listing if p["state"] == "open" and p["number"] not in merged
                        and p["head"]["ref"] == name and p["head"]["repo"]["full_name"].split("/")[0] == owner]
            return 200, json.dumps(open_prs[:1]).encode("utf-8")
        if base == "/repos/%s/pulls" % REPO and "state=closed" in path:
            return 200, json.dumps(self.closed).encode("utf-8")
        m = re.match(r"\A/repos/%s/branches/(.+)\Z" % re.escape(REPO), base)
        if m:
            name = urllib.parse.unquote(m.group(1))
            if name not in self.refs:
                return 404, b""
            return 200, json.dumps({"name": name, "commit": {"sha": self.refs[name]},
                                    "protected": name in self.protected}).encode("utf-8")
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

    def comments(self):
        return [p for p in self.posts if p[0] == "comment"]


def env(**kw):
    e = {"GITHUB_REPOSITORY": REPO, "GH_TOKEN": TOKEN,
         "REVIEW_LOOP_OWN_WORKFLOWS": "Review Loop,Review Loop Sweep,Dependabot Merge,Auto Merge"}
    e.update(kw)
    return e


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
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

    def result(self, n):
        line = [l for l in self.out.splitlines() if " pr=%d head=" % n in l]
        self.assertEqual(len(line), 1, self.out)
        return line[0].rsplit("result=", 1)[1]

    def test_delete_head_branch_after_merge(self):
        self.gh.add_pr(1, ["src/cart.py"], ref="claude/x")
        self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true"), 0)
        self.assertEqual(self.result(1), "merged")
        self.assertEqual(self.gh.ref_deletes, ["claude/x"])
        self.assertIn("pr=1 head branch deleted", self.out)

    def test_delete_head_branch_off_by_default_and_only_exact_true(self):
        for value in (None, "", "false", "TRUE", "1"):
            self.gh = FakeGitHub()
            self.gh.add_pr(1, ["src/cart.py"], ref="claude/x")
            kw = {} if value is None else {"REVIEW_LOOP_DELETE_HEAD_BRANCH": value}
            self.assertEqual(self.run_it(**kw), 0)
            self.assertEqual(self.result(1), "merged", value)
            self.assertEqual(self.gh.ref_deletes, [], value)
            self.assertNotIn("head branch", self.out)

    def test_delete_head_branch_keeps_moved_base_and_unmerged(self):
        self.gh.add_pr(1, ["src/cart.py"], ref="moved")
        self.gh.refs["moved"] = "9" * 40  # someone pushed after the merge
        self.gh.add_pr(2, ["src/b.py"], ref="main", head="2" * 40)
        self.gh.add_pr(3, ["migrations/1.sql"], ref="l3", head="3" * 40)
        self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true"), 0)
        self.assertIn("pr=1 head branch kept:moved", self.out)
        self.assertIn("pr=2 head branch kept:base_branch", self.out)
        self.assertEqual(self.result(3), "skip:tier_l3")
        self.assertNotIn("pr=3 head branch", self.out)
        self.assertEqual(self.gh.ref_deletes, [])

    def test_delete_head_branch_gone_and_failure_do_not_fail_the_job(self):
        self.gh.add_pr(1, ["src/cart.py"], ref="already-gone")
        del self.gh.refs["already-gone"]
        self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true"), 0)
        self.assertIn("pr=1 head branch gone", self.out)
        # Refused (for example HTTP 422) while the branch still points at the head: a warning, never "gone".
        for error, want in (((200, b'{"data": {"updateRefs": null}, "errors": [{"message": "x"}]}'), "failed:refused"),
                            ((422, b""), "failed:422"), ((403, b""), "failed:403")):
            self.gh = FakeGitHub()
            self.gh.add_pr(2, ["src/b.py"], ref="refused", head="2" * 40)
            self.gh.update_refs_error = error
            self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true"), 0)
            self.assertIn("pr=2 head branch %s" % want, self.out)
            self.assertIn("refused", self.gh.refs)

    def test_delete_head_branch_keeps_the_base_of_a_stacked_pr(self):
        """PR 2 targets PR 1's head branch: deleting it could close PR 2, so the branch is kept."""
        self.gh.add_pr(1, ["src/cart.py"], ref="feature/a")
        stacked = self.gh.add_pr(2, ["src/b.py"], ref="feature-b", head="2" * 40, draft=True)
        stacked["base"]["ref"] = "feature/a"
        self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true", REVIEW_LOOP_CLOSE_LINKED_ISSUES="false"), 0)
        self.assertEqual(self.result(1), "merged")
        self.assertIn("pr=1 head branch kept:in_use", self.out)
        self.assertEqual(self.gh.ref_deletes, [])
        stacked_read = ("GET", "/repos/%s/pulls?base=feature%%2Fa&state=open&per_page=1" % REPO)
        after = self.gh.calls[self.gh.calls.index(stacked_read):]
        self.assertNotIn(("POST", "/graphql"), after)  # no updateRefs call

    def test_delete_head_branch_keeps_a_branch_another_open_pr_uses_as_head(self):
        self.gh.add_pr(1, ["src/cart.py"], ref="claude/x")
        other = self.gh.add_pr(2, ["src/b.py"], ref="claude/x", draft=True)
        other["base"]["ref"] = "release"
        self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true"), 0)
        self.assertEqual(self.result(1), "merged")
        self.assertIn("pr=1 head branch kept:in_use", self.out)
        self.assertEqual(self.gh.ref_deletes, [])

    def test_delete_head_branch_keeps_the_branch_when_the_stacked_read_fails(self):
        self.gh.add_pr(1, ["src/cart.py"], ref="claude/x")
        self.gh.fail[("GET", "/repos/%s/pulls?base=claude%%2Fx" % REPO)] = 502
        self.assertEqual(self.run_it(REVIEW_LOOP_DELETE_HEAD_BRANCH="true"), 0)
        self.assertEqual(self.result(1), "merged")
        self.assertIn("pr=1 head branch failed:502", self.out)
        self.assertIn("label_warnings=1", self.out)
        self.assertEqual(self.gh.ref_deletes, [])
        self.assertIn("claude/x", self.gh.refs)

    def test_delete_head_branch_is_atomic_against_a_push_after_the_merge(self):
        """The compare and the delete are one call: a branch moved at any time before it is kept."""
        m = __import__("run_gate")
        gh = FakeGitHub()
        gh.refs["race"] = "9" * 40
        f = {"head_ref": "race", "from_fork": False, "base_ref": "main", "default_branch": "main"}
        self.assertEqual(m._delete_head_branch(m.GitHub(env(), gh), REPO, f, HEAD), "kept:moved")
        self.assertEqual(gh.refs["race"], "9" * 40)
        # No read-then-delete: the first ref operation is the conditional updateRefs call.
        self.assertEqual([c for c in gh.calls if "/git/" in c[1] or c[1] == "/graphql"][0], ("POST", "/graphql"))

    def test_delete_head_branch_never_for_bad_ref(self):
        m = __import__("run_gate")
        gh = FakeGitHub()
        for ref in ("", "a..b", "/x", "x/", "a b", "x" * 256, None):
            f = {"head_ref": ref, "from_fork": False, "base_ref": "main", "default_branch": "main"}
            self.assertEqual(m._delete_head_branch(gh, REPO, f, HEAD), "kept:bad_ref", ref)
        self.assertEqual(m._delete_head_branch(gh, REPO, {"head_ref": "x", "from_fork": True}, HEAD), "kept:fork")
        self.assertEqual(m._delete_head_branch(gh, REPO, {"head_ref": "x"}, HEAD), "kept:fork")
        self.assertEqual(gh.calls, [])

    def test_merge_l3_env_merges_an_l3_pr_and_says_so(self):
        self.gh.add_pr(3, ["src/x.py", "migrations/0005_add.sql"], head="1" * 40)
        self.assertEqual(self.run_it(REVIEW_LOOP_MERGE_L3="true"), 0)
        self.assertEqual(self.gh.labels_on(3), ["auto-merge"])
        self.assertEqual(self.result(3), "merged")
        self.assertTrue(any("tier L3; the caller set merge_l3" in c[2]["body"] for c in self.gh.comments()), self.out)

    def test_merge_l3_env_other_values_keep_l3_blocked(self):
        for value in ("", "false", "TRUE", "1", "yes"):
            self.gh = FakeGitHub()
            self.gh.add_pr(3, ["migrations/0005_add.sql"], head="1" * 40)
            self.assertEqual(self.run_it(REVIEW_LOOP_MERGE_L3=value), 0)
            self.assertEqual(self.result(3), "skip:tier_l3", value)

    def test_field_test_l2_labeled_and_merged_l3_labeled_and_blocked(self):
        """The done_when field test: one ordinary L2 PR, one workflow PR, one migration PR."""
        self.gh.add_pr(1, ["src/cart.py", "tests/test_cart.py"])
        self.gh.add_pr(2, [".github/workflows/ci.yml"], head=OLD)
        self.gh.add_pr(3, ["src/x.py", "migrations/0005_add.sql"], head="1" * 40)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.labels_on(1), ["auto-merge"])
        self.assertEqual(self.gh.labels_on(2), ["infra", "needs-approval"])
        self.assertEqual(self.gh.labels_on(3), ["needs-approval"])
        self.assertEqual(self.result(1), "merged")
        self.assertEqual(self.result(2), "skip:tier_l3")
        self.assertEqual(self.result(3), "skip:tier_l3")
        self.assertEqual([p[0] for p in self.gh.puts], [1])
        self.assertEqual(self.gh.puts[0][1], {"sha": HEAD, "merge_method": "squash"})
        self.assertIn("tier=L3", [l for l in self.out.splitlines() if " pr=2 head=" in l][0])
        self.assertIn("path db_migration (L3): migrations/0005_add.sql", self.out)

    def test_post_merge_summary(self):
        self.gh.add_pr(1, ["src/cart.py", "Dockerfile"])
        self.assertEqual(self.run_it(), 0)
        (comment,) = self.gh.comments()
        text = comment[2]["body"]
        self.assertTrue(text.startswith(am.SUMMARY_MARKER))
        self.assertIn("tier L2", text)
        self.assertIn("`%s`" % HEAD[:12], text)
        self.assertIn("`%s`" % ("f" * 12), text)
        self.assertIn("unresolved Codex P1: 0", text)
        self.assertIn("infra: Dockerfile", text)
        self.assertNotIn(TOKEN, text)
        with open(self.summary, encoding="utf-8") as fh:
            self.assertIn(am.SUMMARY_MARKER, fh.read())

    def test_no_summary_when_not_merged(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.put_code = 405
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.result(1), "merge_failed:405")
        self.assertEqual(self.gh.comments(), [])

    def test_missing_label_is_created(self):
        self.gh.labels = set()
        self.gh.add_pr(1, ["src/a.py"])
        self.assertEqual(self.run_it(), 0)
        creates = [p[1] for p in self.gh.posts if p[0] == "create"]
        self.assertEqual([c["name"] for c in creates], ["auto-merge"])
        self.assertRegex(creates[0]["color"], r"\A[0-9a-f]{6}\Z")
        self.assertEqual(self.gh.labels_on(1), ["auto-merge"])
        self.assertIn("created label 'auto-merge'", self.out)

    def test_missing_label_that_cannot_be_created_warns_and_l3_still_blocks(self):
        self.gh.labels = set()
        self.gh.label_create_code = 403
        self.gh.add_pr(2, [".github/workflows/ci.yml"])
        self.gh.add_pr(1, ["src/a.py"], head=OLD)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.labels_on(2), [])
        self.assertEqual(self.result(2), "skip:tier_l3")
        self.assertEqual(self.result(1), "merged")
        self.assertEqual([p[0] for p in self.gh.puts], [1])
        self.assertIn("warning: label 'needs-approval' is missing and could not be created (403); not applied", self.out)
        self.assertIn("label_warnings=3", self.out)
        # one creation attempt per label per run, not per PR
        self.assertEqual(sum(1 for p in self.gh.posts if p[0] == "create"), 3)

    def test_create_labels_off_warns(self):
        self.gh.labels = set()
        self.gh.add_pr(1, ["src/a.py"])
        self.assertEqual(self.run_it(REVIEW_LOOP_CREATE_LABELS="false"), 0)
        self.assertIn("does not exist in acme/widgets and create_labels is off", self.out)
        self.assertEqual([p for p in self.gh.posts if p[0] in ("create", "label")], [])
        self.assertEqual(self.result(1), "merged")

    def test_label_create_race_422_counts_as_existing(self):
        self.gh.labels = set()
        self.gh.label_create_code = 422
        self.gh.add_pr(1, ["src/a.py"])
        orig = self.gh.__call__

        def racing(method, url, headers, body=None):
            code, raw = orig(method, url, headers, body)
            if method == "POST" and url.endswith("/repos/%s/labels" % REPO):
                self.gh.labels.add(json.loads(body)["name"])
            return code, raw

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_gate.main(["auto-merge"], env=env(), http=racing), 0)
        self.assertEqual(self.gh.labels_on(1), ["auto-merge"])

    def test_label_read_and_write_errors_never_fail_the_job(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.fail[("POST", "/repos/%s/issues/1/labels" % REPO)] = 403
        self.assertEqual(self.run_it(), 0)
        self.assertIn("warning: pr=1 label 'auto-merge' not added (403)", self.out)
        self.gh.fail = {("GET", "/repos/%s/labels/auto-merge" % REPO): 500}
        self.gh.add_pr(4, ["src/b.py"], head="4" * 40)
        self.assertEqual(self.run_it(["--pr", "4"]), 0)
        self.assertIn("label 'auto-merge' could not be read (500)", self.out)

    def test_stale_auto_merge_label_removed_when_pr_becomes_l3(self):
        self.gh.add_pr(1, ["src/a.py", "migrations/1.sql"], labels=["auto-merge"])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.deletes, [(1, "auto-merge")])
        self.assertEqual(self.gh.labels_on(1), ["needs-approval"])

    def test_rename_out_of_migrations_is_l3(self):
        self.gh.add_pr(1, ["archive/1.sql"], previous=["migrations/1.sql"])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.result(1), "skip:tier_l3")

    def test_draft_is_labeled_not_merged(self):
        self.gh.add_pr(1, [".github/workflows/ci.yml"], draft=True)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.labels_on(1), ["infra", "needs-approval"])
        self.assertEqual(self.result(1), "skip:pr_draft")

    def test_preconditions_end_to_end(self):
        self.gh.add_pr(1, ["src/a.py"], body="- [ ] choose a default")
        self.gh.add_pr(2, ["src/b.py"], head=OLD, labels=["do-not-merge"])
        self.gh.add_pr(3, ["src/c.py"], head="3" * 40)
        self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, "3" * 40)]["check_runs"][0]["conclusion"] = "failure"
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.result(1), "skip:open_decision_items")
        self.assertEqual(self.result(2), "skip:hold_label")
        self.assertEqual(self.result(3), "skip:ci_red")
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.gh.labels_on(1), ["auto-merge"])

    def test_unresolved_p1_thread_blocks(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.routes["/repos/%s/pulls/1/reviews" % REPO] = [{"user": {"login": CODEX}, "commit_id": HEAD, "body": "![P1 Badge](x)"}]
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.result(1), "skip:unresolved_p1")

    def test_dry_run_writes_nothing(self):
        self.gh.labels = set()
        self.gh.add_pr(1, ["src/a.py"])
        self.assertEqual(self.run_it(REVIEW_LOOP_DRY_RUN="true"), 0)
        self.assertEqual(self.result(1), "dry_run_would_merge")
        self.assertEqual([c for c in self.gh.calls if c[0] != "GET" and c[1] != "/graphql"], [])
        self.assertIn("labels=+auto-merge -none", self.out)

    def test_merge_off_labels_only(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.assertEqual(self.run_it(REVIEW_LOOP_MERGE="false"), 0)
        self.assertEqual(self.result(1), "label_only_would_merge")
        self.assertEqual(self.gh.puts, [])
        self.assertEqual(self.gh.labels_on(1), ["auto-merge"])

    def test_read_failure_is_exit_1_after_the_others(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.add_pr(2, ["src/b.py"], head=OLD)
        self.gh.fail[("GET", "/repos/%s/pulls/1/files" % REPO)] = 502
        self.assertEqual(self.run_it(), 1)
        self.assertEqual(self.result(1), "read_failed")
        self.assertIn("review-loop-auto-merge: pr=1 read_failed status=502 error=ApiError\n", self.out)
        self.assertEqual(self.result(2), "merged")

    def test_single_pr_and_custom_labels(self):
        self.gh.labels = set()
        self.gh.add_pr(5, ["migrations/1.sql"])
        self.assertEqual(self.run_it(["--pr", "5"], REVIEW_LOOP_APPROVAL_LABEL="needs-owner-approval"), 0)
        self.assertEqual(self.gh.labels_on(5), ["needs-owner-approval"])

    def test_caller_l3_paths_from_env(self):
        self.gh.add_pr(1, ["tools/flasher/main.c"])
        self.assertEqual(self.run_it(REVIEW_LOOP_L3_PATHS="tools/flasher/"), 0)
        self.assertEqual(self.result(1), "skip:tier_l3")

    def test_allowlist_from_env(self):
        self.gh.add_pr(1, ["tests/test_a.py"])
        self.gh.add_pr(2, ["tests/test_b.py", "scripts/x.sh"], head=OLD, labels=["risk:L1"])
        self.assertEqual(self.run_it(REVIEW_LOOP_DEFAULT_TIER="L3", REVIEW_LOOP_L1_PATHS="tests/", REVIEW_LOOP_L0_PATHS="",
                                     REVIEW_LOOP_L2_PATHS="src/\nlib/"), 0)
        self.assertEqual(self.result(1), "merged")
        self.assertEqual(self.result(2), "skip:tier_l3")
        self.assertIn("tier=L1", self.out)

    def test_bad_config_exit_2_before_any_call(self):
        for kw in (dict(REVIEW_LOOP_L3_PATHS="../x"), dict(REVIEW_LOOP_L1_PATHS="**"), dict(REVIEW_LOOP_DEFAULT_TIER="L9"), dict(REVIEW_LOOP_MERGE_METHOD="ff"),
                   dict(REVIEW_LOOP_BLOCK_ON="all")):
            self.gh.calls = []
            self.assertEqual(self.run_it(**kw), 2, kw)
            self.assertEqual(self.gh.calls, [])
            self.assertIn("review-loop-auto-merge: bad configuration", self.out)

    def test_own_job_check_is_not_ci(self):
        self.assertIn("review-loop-auto-merge", model.OWN_JOB_NAMES)
        self.gh.add_pr(1, ["src/a.py"])
        self.gh.routes["/repos/%s/commits/%s/check-runs" % (REPO, HEAD)]["check_runs"] = [
            {"id": 2, "name": "Auto Merge / review-loop-auto-merge", "status": "in_progress", "conclusion": None}
        ]
        self.gh.routes["/repos/%s/actions/workflows" % REPO] = {"workflows": [{"name": "Auto Merge", "state": "active", "path": ".github/workflows/auto-merge.yml"}]}
        self.assertEqual(self.run_it(), 0)
        # only the review loop's own workflow exists: no CI, and no CI never auto-merges
        self.assertEqual(self.result(1), "skip:ci_none")

    def test_no_token_in_output(self):
        self.gh.add_pr(1, ["src/a.py"])
        self.run_it()
        self.assertNotIn(TOKEN, self.out)


class WorkflowFile(unittest.TestCase):
    def text(self):
        return (ROOT / ".github" / "workflows" / "review-loop-auto-merge.yml").read_text(encoding="utf-8")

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
            {"actions": "read", "checks": "read", "contents": "write", "issues": "write", "pull-requests": "write", "statuses": "read"},
        )
        self.assertIn("    name: review-loop-auto-merge", lines)
        self.assertIn("      group: review-loop-auto-merge-${{ github.repository }}", lines)

    def test_every_input_reaches_the_env_and_no_input_is_interpolated_in_run(self):
        text = self.text()
        run = text[text.index("        run: |\n          set -euo pipefail\n          args=(auto-merge)"):]
        self.assertNotIn("${{", run)
        for name in ("default_tier", "l3_paths", "l0_paths", "l1_paths", "l2_paths", "infra_paths", "auto_merge_label", "approval_label", "infra_label",
                     "hold_labels", "create_labels", "merge", "merge_l3", "delete_head_branch", "close_linked_issues", "block_on", "merge_method", "own_workflows", "dry_run", "pr_number",
                     "review_mode", "either_wait_minutes", "claude_block_on"):
            self.assertIn(": ${{ inputs.%s }}" % name, text, name)

    def test_caller_example_permissions_match(self):
        text = (ROOT / "examples" / "auto-merge-caller.yml").read_text(encoding="utf-8")
        self.assertIn("permissions: {actions: read, checks: read, contents: write, issues: write, pull-requests: write, statuses: read}", text)
        self.assertIn("name: Auto Merge\n", text)
        for name in ("l0_paths", "l1_paths", "l2_paths"):
            self.assertIn("      %s: " % name, text)
            self.assertIn("`%s`" % name, (ROOT / "README.md").read_text(encoding="utf-8"))


def merged_pr(n, ref, head=HEAD, head_repo=REPO, merged=True):
    pr = pr_payload(n, head=head, ref=ref, head_repo=head_repo)
    pr["state"] = "closed"
    pr["merged_at"] = "2026-12-22T00:00:00Z" if merged else None
    return pr


class BranchCleanup(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()

    def run_it(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run_gate.main(["branch-cleanup"], env=env(**kw), http=self.gh)
        self.out = out.getvalue()
        return rc

    def left_behind(self, n, ref, head=HEAD, **kw):
        self.gh.closed.append(merged_pr(n, ref, head=head, **kw))
        self.gh.refs[ref] = head

    def test_deletes_a_branch_a_merged_pr_left_behind(self):
        self.left_behind(1, "claude/x")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.ref_deletes, ["claude/x"])
        self.assertIn("pr=1 branch=claude/x deleted", self.out)
        self.assertIn("checked=1 deleted=1 absent=0 moved=0 kept=0 failed=0 deferred=0 dry_run=false", self.out)

    def test_keeps_the_base_of_a_stacked_pr_until_that_pr_closes(self):
        self.left_behind(1, "feature/a")
        stacked = self.gh.add_pr(2, ["src/b.py"], ref="feature-b", head="2" * 40)
        stacked["base"]["ref"] = "feature/a"
        self.assertEqual(self.run_it(), 0)
        self.assertIn("pr=1 branch=feature/a kept:in_use", self.out)
        self.assertEqual(self.gh.ref_deletes, [])
        stacked["state"] = "closed"
        self.assertEqual(self.run_it(), 0)
        self.assertIn("pr=1 branch=feature/a deleted", self.out)
        self.assertEqual(self.gh.ref_deletes, ["feature/a"])

    def test_keeps_a_branch_that_an_open_pr_uses_as_its_head(self):
        self.left_behind(1, "claude/x")
        again = self.gh.add_pr(2, ["src/b.py"], ref="claude/x")
        again["base"]["ref"] = "release"
        self.assertEqual(self.run_it(), 0)
        self.assertIn("pr=1 branch=claude/x kept:in_use", self.out)
        self.assertEqual(self.gh.ref_deletes, [])

    def test_never_deletes_moved_protected_default_fork_or_unmerged(self):
        self.left_behind(1, "moved")
        self.gh.refs["moved"] = "9" * 40  # pushed after the merge
        self.left_behind(2, "guarded", head="2" * 40)
        self.gh.protected.add("guarded")
        self.left_behind(3, "main", head="3" * 40)
        self.left_behind(4, "fork-branch", head="4" * 40, head_repo="someone/widgets")
        self.left_behind(5, "closed-unmerged", head="5" * 40, merged=False)
        self.gh.closed.append(merged_pr(6, "already-gone", head="6" * 40))
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.ref_deletes, [])
        self.assertIn("pr=2 branch=guarded kept:protected", self.out)
        self.assertIn("pr=3 branch=main kept:base_branch", self.out)
        self.assertNotIn("moved", [l.split("branch=")[-1] for l in self.out.splitlines()])
        self.assertNotIn("fork-branch", self.out)
        self.assertNotIn("closed-unmerged", self.out)
        self.assertIn("checked=4 deleted=0 absent=1 moved=1 kept=2 failed=0 deferred=0", self.out)

    def test_only_the_newest_merged_pr_of_a_branch_decides(self):
        self.left_behind(2, "reused", head="2" * 40)
        self.gh.closed.append(merged_pr(1, "reused", head="1" * 40))  # older head of the same branch
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.ref_deletes, ["reused"])
        self.assertIn("checked=1 deleted=1", self.out)

    def test_the_latest_merge_decides_even_when_an_older_pr_was_updated_later(self):
        older = merged_pr(1, "reused", head="1" * 40)
        older["merged_at"] = "2026-12-01T00:00:00Z"
        self.gh.closed.append(older)  # a later comment put the older PR first in the update order
        self.left_behind(2, "reused", head="2" * 40)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.gh.ref_deletes, ["reused"])
        self.assertIn("pr=2 branch=reused deleted", self.out)
        self.assertIn("checked=1 deleted=1 absent=0 moved=0", self.out)

    def test_dry_run_deletes_nothing(self):
        self.left_behind(1, "claude/x")
        self.assertEqual(self.run_it(REVIEW_LOOP_DRY_RUN="true"), 0)
        self.assertIn("pr=1 branch=claude/x would_delete", self.out)
        self.assertEqual(self.gh.ref_deletes, [])
        self.assertNotIn(("POST", "/graphql"), self.gh.calls)
        self.assertIn("dry_run=true", self.out)

    def test_deletes_at_most_the_cap_per_run(self):
        cap = run_gate.CLEANUP_MAX_DELETES
        for n in range(1, cap + 6):
            self.left_behind(n, "b%d" % n, head="%040x" % n)
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.gh.ref_deletes), cap)
        self.assertIn("deleted=%d" % cap, self.out)
        self.assertIn("deferred=5", self.out)

    def test_a_failed_read_keeps_the_branch_and_a_failed_list_fails_the_job(self):
        self.left_behind(1, "claude/x")
        self.gh.fail[("GET", "/repos/%s/branches/claude%%2Fx" % REPO)] = 502
        self.assertEqual(self.run_it(), 0)
        self.assertIn("pr=1 branch=claude/x failed:502", self.out)
        self.assertIn("failed=1", self.out)
        self.assertEqual(self.gh.ref_deletes, [])
        self.gh.fail[("GET", "/repos/%s/pulls" % REPO)] = 502
        self.assertEqual(self.run_it(), 1)
        self.assertEqual(self.gh.ref_deletes, [])


if __name__ == "__main__":
    unittest.main()
