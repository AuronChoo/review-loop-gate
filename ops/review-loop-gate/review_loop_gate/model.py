import re

SCHEMA_DECISION = "review-loop-decision.v1"
SCHEMA_PAYLOAD = "review-loop-webhook.v1"
SOURCE = "github-action-review-loop"
STATUS_CONTEXT_PREFIX = "review-loop/"
GATE_JOB_NAME = "review-loop-gate"
DEPENDABOT_MERGE_JOB_NAME = "review-loop-dependabot-merge"
# Check runs of these jobs are the review loop itself and never count as CI.
OWN_JOB_NAMES = (GATE_JOB_NAME, DEPENDABOT_MERGE_JOB_NAME)

NOTIFY_OWNER = "notify_owner"
NOTIFY_FAILURE = "notify_failure"
SKIP = "skip"
DECISIONS = frozenset({NOTIFY_OWNER, NOTIFY_FAILURE, SKIP})
NOTIFY_DECISIONS = frozenset({NOTIFY_OWNER, NOTIFY_FAILURE})

KIND_BY_DECISION = {NOTIFY_OWNER: "codex_done", NOTIFY_FAILURE: "notice", SKIP: None}
KINDS = frozenset({"codex_done", "notice"})

CI_GREEN = "green"
CI_RED = "red"
CI_PENDING = "pending"
CI_UNKNOWN = "unknown"
CI_NONE = "none"
CI_STATES = frozenset({CI_GREEN, CI_RED, CI_PENDING, CI_UNKNOWN, CI_NONE})

SLUG_RE = re.compile(r"\A[a-z][a-z0-9-]{0,31}\Z")

NOTIFY_REASONS = frozenset({"codex_completed_ci_green", "codex_completed_no_ci", "ci_red_after_codex_completed"})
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
    for key, value in extra.items():
        if key not in out:
            raise ValueError("unknown record field %r" % (key,))
        out[key] = value
    return out


def skip(reason, **fields):
    return record(SKIP, reason, **fields)
