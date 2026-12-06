"""Merge decision for Dependabot pull requests. Pure, no I/O.

Owner rule: a Dependabot PR merges when CI is green and no Codex P1 is unresolved. It bypasses the
L0/L1-only auto-merge limit and the L2/L3 human approval. The author is identified only by the
GitHub API pull-request user (login and type), never by title, label, branch name or body.

Input is the facts dict of sweep_facts.gather_pr (github_facts.gather_facts plus mergeable, p1_open).
"""

from . import model
from .marker import CODEX_LOGIN, FULL_SHA_RE, MARKER, parse_review_state, sha_eq

DEPENDABOT_LOGIN = "dependabot[bot]"
DEPENDABOT_TYPE = "Bot"

MERGE = "merge"
SKIP = "skip"
READY = "dependabot_ready"

BLOCK_ON_P1 = "p1"
BLOCK_ON_ANY = "any"
BLOCK_ON = frozenset({BLOCK_ON_P1, BLOCK_ON_ANY})
MERGE_METHODS = frozenset({"squash", "merge", "rebase"})

CI_REASONS = {
    model.CI_NONE: "ci_none",
    model.CI_PENDING: "ci_pending",
    model.CI_UNKNOWN: "ci_unknown",
    model.CI_RED: "ci_red",
}

REASONS = frozenset(
    {
        "not_dependabot",
        "pr_not_open",
        "pr_from_fork",
        "pr_draft",
        "head_sha_not_full",
        "base_not_default_branch",
        "mergeability_unknown",
        "merge_conflict",
        "no_codex_review",
        "ambiguous_marker",
        "codex_review_in_progress",
        "codex_review_stale_head",
        "ci_not_green",
        "p1_unknown",
        "unresolved_p1",
        "unresolved_findings",
        "commits_unknown",
        "foreign_commits",
    }
    | set(CI_REASONS.values())
)


class ConfigError(ValueError):
    pass


def parse_block_on(value):
    if value is None:
        return BLOCK_ON_P1
    if value not in BLOCK_ON:
        raise ConfigError("block_on must be p1 or any")
    return value


def parse_merge_method(value):
    if value is None or value == "":
        return "squash"
    if value not in MERGE_METHODS:
        raise ConfigError("merge_method must be squash, merge or rebase")
    return value


def is_dependabot(author):
    """Exact match on the API user: login 'dependabot[bot]' and type 'Bot'. Anything else is False."""
    if not isinstance(author, dict):
        return False
    login, kind = author.get("login"), author.get("type")
    return (
        isinstance(login, str)
        and isinstance(kind, str)
        and login == DEPENDABOT_LOGIN
        and kind == DEPENDABOT_TYPE
    )


def _codex_marker(comments):
    """(marker, failing reason or None) from the single Codex marker comment."""
    marked = [
        c
        for c in comments or []
        if isinstance(c, dict)
        and c.get("actor") == CODEX_LOGIN
        and isinstance(c.get("body"), str)
        and MARKER in c["body"]
    ]
    if not marked:
        return None, "no_codex_review"
    if len(marked) != 1:
        return None, "ambiguous_marker"
    marker = parse_review_state(marked[0]["body"])
    if marker is None:
        return None, "ambiguous_marker"
    return marker, None


WEB_FLOW_LOGIN = "web-flow"


def commits_are_dependabot(commits):
    """True only when there is at least one commit and every one is authored by dependabot[bot] (API
    login), committed by web-flow, with a valid verified signature. A human push onto the branch fails this."""
    if not isinstance(commits, list) or not commits:
        return None
    for c in commits:
        if not isinstance(c, dict):
            return False
        if not (
            c.get("author") == DEPENDABOT_LOGIN
            and c.get("committer") == WEB_FLOW_LOGIN
            and c.get("verified") is True
            and c.get("reason") == "valid"
        ):
            return False
    return True


def _full_head(value):
    return value.lower() if isinstance(value, str) and FULL_SHA_RE.match(value.lower()) else None


def evaluate(facts, block_on=BLOCK_ON_P1):
    """{"decision": "merge"|"skip", "reason": first failing reason or "dependabot_ready", "reasons": [...]}"""
    block_on = parse_block_on(block_on)
    f = facts if isinstance(facts, dict) else {}
    reasons = []

    if not is_dependabot(f.get("author")):
        reasons.append("not_dependabot")
    if f.get("pr_state") != "open":
        reasons.append("pr_not_open")
    if f.get("from_fork") is not False:
        reasons.append("pr_from_fork")
    if f.get("draft") is not False:
        reasons.append("pr_draft")
    head = _full_head(f.get("head_sha"))
    if head is None:
        reasons.append("head_sha_not_full")
    base, default = f.get("base_ref"), f.get("default_branch")
    if not (isinstance(base, str) and base and isinstance(default, str) and base == default):
        reasons.append("base_not_default_branch")
    mergeable = f.get("mergeable")
    if mergeable is False:
        reasons.append("merge_conflict")
    elif mergeable is not True:
        reasons.append("mergeability_unknown")

    provenance = commits_are_dependabot(f.get("commits_meta"))
    if provenance is None:
        reasons.append("commits_unknown")
    elif provenance is False:
        reasons.append("foreign_commits")

    marker, why = _codex_marker(f.get("comments"))
    if why is not None:
        reasons.append(why)
    elif head is None or not sha_eq(marker.get("commit_sha"), head):
        reasons.append("codex_review_stale_head")
    elif marker.get("status") != "completed":
        reasons.append("codex_review_in_progress")

    ci = f.get("ci")
    if ci != model.CI_GREEN:
        reasons.append(CI_REASONS.get(ci, "ci_not_green") if isinstance(ci, str) else "ci_not_green")

    p1 = f.get("p1_open")
    if not isinstance(p1, int) or isinstance(p1, bool) or p1 < 0:
        reasons.append("p1_unknown")
    elif p1 > 0:
        reasons.append("unresolved_p1")

    if block_on == BLOCK_ON_ANY and (marker is None or marker.get("has_unresolved_findings") is not False):
        reasons.append("unresolved_findings")

    if reasons:
        return {"decision": SKIP, "reason": reasons[0], "reasons": reasons}
    return {"decision": MERGE, "reason": READY, "reasons": []}
