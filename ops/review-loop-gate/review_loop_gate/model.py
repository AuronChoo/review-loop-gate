import re

SCHEMA_DECISION = "review-loop-decision.v1"
SCHEMA_PAYLOAD = "review-loop-webhook.v1"
SOURCE = "github-action-review-loop"
STATUS_CONTEXT_PREFIX = "review-loop/"
GATE_JOB_NAME = "review-loop-gate"
DEPENDABOT_MERGE_JOB_NAME = "review-loop-dependabot-merge"
AUTO_MERGE_JOB_NAME = "review-loop-auto-merge"
# Check runs of these jobs are the review loop itself and never count as CI.
OWN_JOB_NAMES = (GATE_JOB_NAME, DEPENDABOT_MERGE_JOB_NAME, AUTO_MERGE_JOB_NAME)

NOTIFY_OWNER = "notify_owner"
NOTIFY_FAILURE = "notify_failure"
NOTIFY_MERGED = "notify_merged"
NOTIFY_AUTO_MERGE_DISABLED = "notify_auto_merge_disabled"
SKIP = "skip"
# Taken from the pull_request event itself: no Codex marker, no CI state.
PR_EVENT_DECISIONS = frozenset({NOTIFY_MERGED, NOTIFY_AUTO_MERGE_DISABLED})
NOTIFY_DECISIONS = frozenset({NOTIFY_OWNER, NOTIFY_FAILURE}) | PR_EVENT_DECISIONS
DECISIONS = NOTIFY_DECISIONS | frozenset({SKIP})

KIND_BY_DECISION = {
    NOTIFY_OWNER: "codex_done",
    NOTIFY_FAILURE: "notice",
    NOTIFY_MERGED: "merged",
    NOTIFY_AUTO_MERGE_DISABLED: "auto_merge_disabled",
    SKIP: None,
}
KINDS = frozenset({"codex_done", "notice", "merged", "auto_merge_disabled"})

CI_GREEN = "green"
CI_RED = "red"
CI_PENDING = "pending"
CI_UNKNOWN = "unknown"
CI_NONE = "none"
CI_STATES = frozenset({CI_GREEN, CI_RED, CI_PENDING, CI_UNKNOWN, CI_NONE})
# The `ci` of PR_EVENT_DECISIONS. Not in CI_STATES on purpose: it is not a CI state.
CI_NOT_APPLICABLE = "n/a"

SLUG_RE = re.compile(r"\A[a-z][a-z0-9-]{0,31}\Z")

NOTIFY_REASONS = frozenset(
    {
        "codex_completed_ci_green",
        "codex_completed_no_ci",
        "ci_red_after_codex_completed",
        "pr_merged",
        "pr_auto_merge_disabled",
    }
)
REASONS = NOTIFY_REASONS | frozenset(
    {
        "unsupported_event",
        "not_pull_request",
        "untrusted_comment_author",
        "own_workflow_run",
        "no_single_pull_request",
        "head_sha_not_full",
        "pr_closed",
        "pr_from_fork",
        "pr_draft",
        "no_review_marker",
        "ambiguous_review_marker",
        "invalid_review_marker",
        "codex_review_in_progress",
        "summary_for_older_sha",
        "owner_unknown",
        "ci_pending",
        "ci_unknown",
        "webhook_unconfigured",
        "pr_not_merged",
        "pr_event_incomplete",
        "no_action_needed",
    }
)

def record(decision, reason, repo=None, pr=None, head_sha=None, **extra):
    if decision not in DECISIONS:
        raise ValueError("unknown decision %r" % (decision,))
    if reason not in REASONS:
        raise ValueError("unknown reason %r" % (reason,))
    if (decision in NOTIFY_DECISIONS) != (reason in NOTIFY_REASONS):
        raise ValueError("reason %s does not fit decision %s" % (reason, decision))
    out = {
        "schema": SCHEMA_DECISION,
        "decision": decision,
        "reason": reason,
        "kind": KIND_BY_DECISION[decision],
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "owner": None,
        "cc": [],
        "ci": None,
        "failing": [],
        "findings": {},
        "marker_status": None,
        "would_decide": None,
    }
    if decision in PR_EVENT_DECISIONS:
        out["pr_event"] = None
    for key, value in extra.items():
        if key not in out:
            raise ValueError("unknown record field %r" % (key,))
        out[key] = value
    return out


def skip(reason, **fields):
    return record(SKIP, reason, **fields)
