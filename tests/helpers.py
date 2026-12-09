import json
import os
import re
import secrets
import sys
import urllib.parse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_ROOT = os.path.join(REPO_ROOT, "ops", "review-loop-gate")
if PKG_ROOT not in sys.path:
    sys.path.insert(0, PKG_ROOT)

OWNER = "alpha"
CODEX = "chatgpt-codex-connector[bot]"
HEAD = "a73b72eb22b0c4f1e9d8a7b6c5d4e3f2a1b0c9d8"
OLD = "77a9935b33c9" + "0" * 28
NEW = "c0ffee" + "1" * 34
MERGE = "e1e1e1" + "2" * 34
REPO = "acme/widgets"
PR = 41
API = "https://api.github.com"

CODEX_TEXT = (
    "### Codex Review\n\n"
    "Codex Review: Didn't find any major issues. :+1:\n\n"
    "<details><summary>About Codex in GitHub</summary>\n\n"
    "Codex has been enabled to automatically review pull requests in this repo.\n"
    "</details>"
)


def marker(status="completed", sha=None, any_findings=False, unresolved=False):
    data = {"commit_sha": HEAD[:12] if sha is None else sha, "status": status}
    if any_findings is not None:
        data["has_any_findings"] = any_findings
    if unresolved is not None:
        data["has_unresolved_findings"] = unresolved
    return data


def codex_body(data=None, text=CODEX_TEXT):
    raw = data if isinstance(data, str) else json.dumps(marker() if data is None else data)
    return "%s\n\n<!-- codex-review-state:v1 %s -->" % (text, raw)


def codex_comment(data=None, actor=CODEX, text=CODEX_TEXT):
    return {"actor": actor, "body": codex_body(data, text)}


def check_run(name="ci-stage-a", conclusion="success", rid=10, status="completed"):
    return {"id": rid, "name": name, "status": status, "conclusion": conclusion}


def workflow(name, state="active", path=None):
    w = {"id": sum(map(ord, name)), "name": name, "state": state}
    if path is not None:
        w["path"] = path
    return w


def sent_payload(body):
    return json.loads(json.loads(body)["payload"])


def facts(**over):
    out = {
        "repo": REPO,
        "pr": PR,
        "head_sha": HEAD,
        "pr_state": "open",
        "draft": False,
        "from_fork": False,
        "comments": [
            {"actor": "alice", "body": "@codex review"},
            codex_comment(),
        ],
        "ci": "green",
        "failing": [],
        "webhook_configured": True,
    }
    out.update(over)
    return out


def runtime_webhook_url():
    return "https://hooks.example.invalid/review-loop/" + secrets.token_hex(20)


def runtime_signing_key():
    return secrets.token_urlsafe(32)


def runtime_webhook_key():
    return "w" + secrets.token_urlsafe(32)


def runtime_token():
    return "t" + secrets.token_hex(20)


SHA_PATH = re.compile(r"\A/repos/(?P<repo>[^/]+/[^/]+)/(?P<kind>commits|statuses|git/commits)/(?P<sha>[0-9a-f]{40})(?P<rest>/[a-z-]+)?\Z")


class FakeHttp:
    def __init__(
        self,
        repo=REPO,
        pr=PR,
        head=HEAD,
        state="open",
        merged=False,
        fork=False,
        draft=False,
        comments=None,
        check_runs=None,
        statuses=None,
        merge_sha=None,
        webhook_url=None,
        workflows=None,
        files=None,
    ):
        self.repo, self.pr, self.head = repo, pr, head
        self.state, self.merged, self.fork, self.draft = state, merged, fork, draft
        self.comments = (
            comments if comments is not None else [{"user": {"login": CODEX}, "body": codex_body()}]
        )
        self.check_runs = {head: [check_run()] if check_runs is None else check_runs}
        self.ci_statuses = {head: list(statuses or [])}
        self.merge_sha = merge_sha
        self.merge_parents = {merge_sha: ["b" * 40, head]} if merge_sha else {}
        self.store = {}
        self.webhook_url = webhook_url
        self.workflows = (
            [workflow("Main CI"), workflow("Review Loop")] if workflows is None else workflows
        )
        self.files = [{"filename": "README.md", "status": "modified"}] if files is None else files
        self.posts = []
        self.calls = []
        self.fail = set()
        self.pr_reads = 0

    def written(self, sha=HEAD):
        return self.store.get(sha, [])

    def _pr_json(self):
        head_repo = "someone/fork" if self.fork else self.repo
        return {
            "number": self.pr,
            "state": self.state,
            "merged": self.merged,
            "draft": self.draft,
            "merge_commit_sha": self.merge_sha,
            "head": {"sha": self.head, "repo": {"full_name": head_repo}},
            "base": {"repo": {"full_name": self.repo}},
        }

    def __call__(self, method, url, headers, body=None):
        self.calls.append((method, url))
        if self.webhook_url is not None and url == self.webhook_url:
            assert method == "POST"
            assert "X-Automation-Key" not in headers
            assert headers["Authorization"].startswith("Bearer ")
            if "webhook" in self.fail:
                raise ConnectionError("cannot reach " + url)
            if "webhook_500" in self.fail:
                return 500, b"upstream says " + url.encode()
            self.posts.append((dict(headers), body))
            return 200, b"ok"
        assert url.startswith(API + "/"), url
        path, _, query = url[len(API) :].partition("?")
        page = int(urllib.parse.parse_qs(query).get("page", ["1"])[0])
        r = "/repos/%s" % self.repo
        if method == "GET" and path == "%s/pulls/%d" % (r, self.pr):
            self.pr_reads += 1
            if "pr_reread" in self.fail and self.pr_reads > 1:
                return 502, b""
            return 200, json.dumps(self._pr_json()).encode()
        if method == "GET" and path == "%s/issues/%d/comments" % (r, self.pr):
            return 200, json.dumps(self.comments if page == 1 else []).encode()
        if method == "GET" and path == "%s/pulls/%d/files" % (r, self.pr):
            if "files" in self.fail:
                return 502, b""
            return 200, json.dumps(self.files if page == 1 else []).encode()
        if method == "GET" and path == "%s/actions/workflows" % r:
            if "workflows" in self.fail:
                return 403, b""
            items = self.workflows if page == 1 else []
            return 200, json.dumps({"total_count": len(items), "workflows": items}).encode()
        m = SHA_PATH.match(path)
        if m is None or m["repo"] != self.repo:
            return 404, b""
        sha, route = m["sha"], (method, m["kind"], m["rest"])
        if route == ("GET", "commits", "/check-runs"):
            runs = self.check_runs.get(sha, []) if page == 1 else []
            return 200, json.dumps({"total_count": len(runs), "check_runs": runs}).encode()
        if route == ("GET", "commits", "/status"):
            return 200, json.dumps({"statuses": self.ci_statuses.get(sha, []) + self.written(sha)}).encode()
        if route == ("GET", "commits", "/statuses"):
            if "status_read" in self.fail:
                return 502, b""
            return 200, json.dumps(self.written(sha) if page == 1 else []).encode()
        if route == ("GET", "git/commits", None) and sha in self.merge_parents:
            parents = [{"sha": p} for p in self.merge_parents[sha]]
            return 200, json.dumps({"sha": sha, "parents": parents}).encode()
        if route == ("POST", "statuses", None):
            if "status_write" in self.fail:
                return 403, b""
            self.store.setdefault(sha, []).insert(0, json.loads(body))
            return 201, b"{}"
        return 404, b""
