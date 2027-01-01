"""The Claude review of a pull request as a merge condition (caller input review_mode).

Source of truth: the Actions runs of .github/workflows/claude-pr-review.yml and the conclusions of its
result steps. Comments and check runs are never read here: both are written as github-actions[bot],
so any workflow of the repository could forge them. A run and its steps come from GitHub, and only the
run's own workflow file decides which result step succeeds.

A run counts for a PR when GitHub says: this workflow path, event pull_request, head repository = this
repository, head branch = the PR's, run title = RUN_TITLE with the PR's number, created after the PR. A PR
that changes a path of SELF_REVIEW_* can steer its own review, so its result never counts as a review
(untrusted), but a P1 in it still blocks.

gather() reads, everything else is pure. With review_mode "codex" (the default) nothing here is called.
"""

import datetime
from urllib.parse import quote

from .dependabot_merge import BLOCK_ON, is_dependabot
from .github_facts import ApiError, paged
from .marker import FULL_SHA_RE, sha_eq

CODEX, EITHER, BOTH, CLAUDE = "codex", "either", "both", "claude"
MODES = (CODEX, EITHER, BOTH, CLAUDE)
DEFAULT_WAIT_MINUTES = 60
MAX_WAIT_MINUTES = 1440

WORKFLOW_FILE = "claude-pr-review.yml"
WORKFLOW_PATH = ".github/workflows/" + WORKFLOW_FILE
JOB_NAME = "claude-pr-review"
RUN_TITLE = "Claude PR Review #%d"  # run-name of the workflow: 2 PRs can share a branch, and so a head
NONE, NO_P1, P1 = "none", "no_p1", "p1"
# The contract with the workflow: a finished review ends with exactly one of these steps successful.
RESULT_STEPS = {
    "Result: reviewed, no findings": NONE,
    "Result: reviewed, no P1": NO_P1,
    "Result: reviewed, P1 found": P1,
}
# A PR that changes one of these can steer its own review: the workflow, the instructions and settings that Claude
# Code knows (AGENTS.md: when there is no CLAUDE.md), or what git shows as a diff. The names and the directory
# below count at any depth. The workflow has flags against most of them, but a caller's copy may lack one.
SELF_REVIEW_PATHS = (".github/workflows/", ".github/actions/")
SELF_REVIEW_NAMES = frozenset({"claude.md", "claude.local.md", "agents.md", ".gitattributes", ".gitmodules"})
SELF_REVIEW_DIR = ".claude"

REVIEWED, IN_PROGRESS, FAILED, MISSING, UNKNOWN = "reviewed", "in_progress", "failed", "missing", "unknown"

REASONS = frozenset(
    {
        "claude_unresolved_p1",
        "claude_unresolved_findings",
        "claude_review_unknown",
        "claude_review_untrusted",
        "claude_review_in_progress",
        "claude_review_failed",
        "no_claude_review",
        "codex_review_wait",
    }
)


class ConfigError(ValueError):
    pass


class _RequestFailed(ApiError):
    """The request itself failed, so there is no payload to judge."""


def parse_mode(value):
    mode = (value or "").strip() or CODEX
    if mode not in MODES:
        raise ConfigError("review_mode must be codex, either, both or claude")
    return mode


def parse_wait(value):
    text = str(DEFAULT_WAIT_MINUTES if value is None else value).strip() or str(DEFAULT_WAIT_MINUTES)
    if not (text.isascii() and text.isdigit() and len(text) <= 4 and int(text) <= MAX_WAIT_MINUTES):
        raise ConfigError("either_wait_minutes must be 0..%d" % MAX_WAIT_MINUTES)
    return int(text)


def parse_block_on(value, default):
    """claude_block_on: which Claude findings block, p1 or any. Unset: default. A Claude P1 blocks with either value."""
    block_on = (value or "").strip() or default
    if block_on not in BLOCK_ON:
        raise ConfigError("claude_block_on must be p1 or any")
    return block_on


def _epoch(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if stamp.tzinfo is None else int(stamp.timestamp())


def _facts(status, **kw):
    out = {"status": status, "findings": None, "p1": None, "at": None, "since": None, "commits": [], "untrusted": False}
    out.update(kw)
    return out


def _job_verdict(job):
    """(findings, completed at) of one attempt of the review job, or None when it reviewed nothing.

    A P1 counts whatever the job's conclusion is: a job can be cancelled or fail after its P1 step. A result
    without a P1 needs a successful job.
    """
    if job.get("name") != JOB_NAME or job.get("status") != "completed":
        return None
    steps = job.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ApiError("unexpected job steps")
    hits = [RESULT_STEPS[s["name"]] for s in steps if s.get("name") in RESULT_STEPS and s.get("conclusion") == "success"]
    if not hits or (job.get("conclusion") != "success" and P1 not in hits):
        return None
    at = _epoch(job.get("completed_at"))
    if len(hits) != 1 or at is None:
        raise ApiError("ambiguous review result")
    return hits[0], at


def _pr_runs(api_get, repo, pr, branch, created_at):
    path = "/repos/%s/actions/workflows/%s/runs?event=pull_request&branch=%s" % (repo, WORKFLOW_FILE, quote(branch, safe=""))
    items = paged(api_get, path, key="workflow_runs")  # a 404 too is "unknown": an existing P1 may be behind it
    out = []
    for run in items:
        if not isinstance(run, dict):
            raise ApiError("unexpected run payload")
        head_repo = (run.get("head_repository") or {}).get("full_name")
        if (
            run.get("path") != WORKFLOW_PATH
            or run.get("event") != "pull_request"
            or run.get("head_branch") != branch
            or run.get("display_title") != RUN_TITLE % pr
            or not isinstance(head_repo, str)
            or head_repo.casefold() != repo.casefold()
        ):
            continue
        sha, rid, at = run.get("head_sha"), run.get("id"), _epoch(run.get("created_at"))
        if not isinstance(sha, str) or not FULL_SHA_RE.match(sha.lower()) or not isinstance(rid, int) or at is None:
            raise ApiError("unexpected run payload")
        if at >= created_at:
            out.append({"id": rid, "sha": sha.lower(), "at": at, "done": run.get("status") == "completed",
                        "skipped": run.get("conclusion") == "skipped" and run.get("run_attempt") == 1})
    return out


def _untrusted(facts):
    paths = [p for p in (facts.get("files") or []) + (facts.get("previous_files") or []) if isinstance(p, str)]
    for path in (p.casefold() for p in paths):
        parts = path.split("/")
        if path.startswith(SELF_REVIEW_PATHS) or parts[-1] in SELF_REVIEW_NAMES or SELF_REVIEW_DIR in parts:
            return True
    return False


def _why_unknown(step, exc):
    """The reason category for the log: names and an HTTP status only, never text of a reply."""
    if isinstance(exc, _RequestFailed):
        return "%s_no_answer" % step if exc.status is None else "%s_http_%d" % (step, exc.status)
    return step + "_bad_payload"


def gather(api_get, repo, facts):
    """The Claude facts of one PR: {"status", "findings", "p1", "at", "since", "commits", "untrusted"}.

    status, for the live head: reviewed (its newest result), in_progress (a run has not ended), failed (runs
    ended, none has a result), missing (no run), unknown (unreadable, no such workflow, or odd payload: fail closed).
    p1: only a trusted result on the live head clears a P1: there the newest result decides. Else any P1 of
    any head stays open. A clean result of an earlier head is no proof: that head may have changed the
    workflow, also when the PR no longer does. Every attempt of a run is read, so a failed
    re-run does not hide the P1 of the attempt before it. commits: each commit with a result (rounds).
    since: when the newest run for the live head was created. at: when the deciding result was completed.
    unknown_why: only with status unknown, the reason category (_why_unknown, or pr_facts).
    """

    def read(path):
        try:
            return api_get(path)
        except ApiError as exc:
            raise _RequestFailed(str(exc), status=exc.status) from None

    pr, head, branch, created = facts.get("pr"), facts.get("head_sha"), facts.get("head_ref"), facts.get("created_at")
    if not (isinstance(head, str) and FULL_SHA_RE.match(head.lower()) and isinstance(branch, str) and branch):
        return _facts(UNKNOWN, unknown_why="pr_facts")
    if not isinstance(pr, int) or not isinstance(created, int) or not isinstance(facts.get("files"), list):
        return _facts(UNKNOWN, unknown_why="pr_facts")
    head = head.lower()
    step = "runs"
    try:
        runs = _pr_runs(read, repo, pr, branch, created)
        step = "jobs"
        results = []
        for run in runs:
            if run["skipped"]:  # draft, fork or bot PR at that time: the job never ran
                continue
            for job in paged(read, "/repos/%s/actions/runs/%d/jobs?filter=all" % (repo, run["id"]), key="jobs"):
                if not isinstance(job, dict):
                    raise ApiError("unexpected job payload")
                got = _job_verdict(job)
                if got is not None:
                    results.append((got[1], run["id"], run["sha"], got[0]))
    except (ApiError, AttributeError, TypeError) as exc:
        return _facts(UNKNOWN, unknown_why=_why_unknown(step, exc))
    results.sort()
    on_head = [r for r in results if r[2] == head]
    untrusted = _untrusted(facts)
    deciding = (on_head or [None])[-1]
    if deciding is None or untrusted:
        deciding = ([r for r in results if r[3] == P1] or [deciding])[-1]
    live = [r for r in runs if r["sha"] == head]
    if any(not r["done"] for r in live):
        status = IN_PROGRESS
    elif on_head:
        status = REVIEWED
    else:
        status = FAILED if any(not r["skipped"] for r in live) else MISSING
    return _facts(
        status,
        findings=on_head[-1][3] if on_head else None,
        p1=deciding is not None and deciding[3] == P1,
        at=deciding[0] if deciding else None,
        since=max(r["at"] for r in live) if live else None,
        commits=sorted({r[2] for r in results}),
        untrusted=untrusted,
    )


def not_ci(mode):
    """For gather_pr(review=...): with a mode that needs the Claude workflow, its green check is not CI. Else a
    repository without CI, or a head whose CI did not start, would look green. Codex mode: no change."""
    return None if mode == CODEX else (JOB_NAME, WORKFLOW_PATH)


def attach(api_get, repo, facts, mode):
    """Add facts["claude"] when the mode needs it. Not for a PR that nothing lands here: closed, draft, fork, Dependabot."""
    if mode == CODEX or facts.get("pr_state") != "open" or facts.get("draft") or facts.get("from_fork"):
        return
    if not is_dependabot(facts.get("author")):
        facts["claude"] = gather(api_get, repo, facts)


def claude_facts(facts):
    got = facts.get("claude")
    return got if isinstance(got, dict) else _facts(UNKNOWN)


def unknown_why(facts):
    """The reason category when the Claude review was read for this PR and is unknown, else None."""
    got = facts.get("claude")
    return got.get("unknown_why") if isinstance(got, dict) and got["status"] == UNKNOWN else None


def missing_reason(claude):
    """None when Claude finished a trusted review of the live head, else why not."""
    status = claude["status"]
    if status == UNKNOWN:
        return "claude_review_unknown"
    if status == IN_PROGRESS:
        return "claude_review_in_progress"
    if claude["untrusted"]:
        return "claude_review_untrusted"
    return {FAILED: "claude_review_failed", MISSING: "no_claude_review"}.get(status)


def waited(facts, now, wait_minutes):
    """Whether Codex had wait_minutes for the live head, so that a Claude review alone may count (either).

    Codex has no run that shows "not started yet", so only time tells that from "Codex is down". The clock
    starts at the latest of: the head push, the PR's creation, the newest Claude run for the head (which
    the same event starts: opened, ready for review, push). An unknown time never counts as waited.
    There is nothing to wait for when Codex says that it failed on the live head (codex_failed below).
    """
    times = [facts.get("head_pushed_at"), facts.get("created_at"), claude_facts(facts)["since"]]
    if not all(isinstance(t, (int, float)) for t in times + [now]):
        return False
    return now - max(times) >= wait_minutes * 60


def review_reasons(facts, mode, codex_why, now, wait_minutes, codex_failed=False):
    """Why the reviews do not allow a merge; [] when they do. codex_why: None when Codex finished the head.
    codex_failed: its marker names the live head and has status failed, so either does not wait for it.

    The Codex P1 count is a separate condition of the caller (not in mode claude).
    """
    if mode == CODEX:
        return [] if codex_why is None else [codex_why]
    claude = claude_facts(facts)
    why = missing_reason(claude)
    out = ["claude_unresolved_p1"] if claude["p1"] is True else []
    if mode == EITHER:
        if why in ("claude_review_in_progress", "claude_review_unknown"):
            out.append(why)  # its P1 may still come, or cannot be read
        elif codex_why is not None and why is not None:
            out += [codex_why, why]
        elif codex_why is not None and not codex_failed and not waited(facts, now, wait_minutes):
            out.append("codex_review_wait")
        return out
    if mode == BOTH and codex_why is not None:
        out.append(codex_why)
    if why is not None:
        out.append(why)
    return out


def rounds(facts, mode):
    """(reviewed commits that count for the round cap, whether that list is complete)."""
    codex, complete = list(facts.get("reviewed") or []), facts.get("reviewed_complete") is True
    if mode == CODEX or is_dependabot(facts.get("author")):  # a Dependabot PR always stays with Codex
        return codex, complete
    claude = claude_facts(facts)
    known = claude["status"] != UNKNOWN
    if mode == CLAUDE:
        return list(claude["commits"]), known
    extra = [c for c in claude["commits"] if not any(sha_eq(c, r) for r in codex)]
    return codex + extra, complete and known
