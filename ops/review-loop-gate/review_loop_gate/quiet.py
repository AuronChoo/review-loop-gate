"""The "no action needed" filter: a few notifications that nobody has to act on are not sent. Pure.

Deterministic rules only (no model call), and fail-open: when any fact is missing, unreadable or
not exactly what a rule needs, the notification is sent as before. Off unless the caller sets the
`quiet_authors` input of the gate workflow.

Rule `merged_quiet_author` (the only rule): a merge notification (decision notify_merged) is not
sent when all of these hold:
  - the PR author (GitHub API user, type "User") is one of quiet_authors;
  - whoever merged it (the event's actor) is one of quiet_authors;
  - the live PR is merged and its head is the event's head;
  - no Codex P1 is unresolved (the sweep's count: GraphQL review threads plus P1 badges in Codex
    reviews of the head; a partial read counts every Codex inline P1 of any round);
  - CI on the head is green (none, pending, red or unknown is not).

Every notification it holds back leaves an audit trail before it is held back: a commit status on
the head (context review-loop/quiet-notify_merged, description "no_action_needed <event_id>"), a
log line and a step-summary line. When the status cannot be written the notification is sent.
"""

import re

from . import model

RULE_MERGED_QUIET_AUTHOR = "merged_quiet_author"
REASON = "no_action_needed"
AUDIT_CONTEXT_PREFIX = model.STATUS_CONTEXT_PREFIX + "quiet-"
LOGIN_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\Z")
MAX_AUTHORS = 20


def parse_authors(value):
    """(frozenset of casefolded logins, error or None). A bad list turns the filter off (fail-open)."""
    parts = [p.strip() for p in (value or "").split(",") if p.strip()]
    if len(parts) > MAX_AUTHORS or not all(LOGIN_RE.match(p) for p in parts):
        return frozenset(), "bad_quiet_authors"
    return frozenset(p.casefold() for p in parts), None


def applies(rec, authors):
    """True when a rule could hold this record back, so the extra facts are worth reading."""
    return bool(authors) and isinstance(rec, dict) and rec.get("decision") == model.NOTIFY_MERGED


def _login_in(value, authors):
    return isinstance(value, str) and value.casefold() in authors


def check(rec, info, authors):
    """(hold, checks). checks: [(name, observed value, ok)] in a fixed order, for the audit line.

    info: {"author": {"login", "type"}, "pr_state", "live_head", "p1_open", "ci"}."""
    info = info if isinstance(info, dict) else {}
    author = info.get("author") if isinstance(info.get("author"), dict) else {}
    event = rec.get("pr_event") if isinstance(rec.get("pr_event"), dict) else {}
    head = rec.get("head_sha")
    p1 = info.get("p1_open")
    checks = [
        ("decision", rec.get("decision"), rec.get("decision") == model.NOTIFY_MERGED),
        ("author", author.get("login"), _login_in(author.get("login"), authors) and author.get("type") == "User"),
        ("merged_by", event.get("actor"), _login_in(event.get("actor"), authors)),
        ("pr_state", info.get("pr_state"), info.get("pr_state") == "merged"),
        ("head", (info.get("live_head") or "")[:12], isinstance(head, str) and info.get("live_head") == head),
        ("p1_open", p1, isinstance(p1, int) and not isinstance(p1, bool) and p1 == 0),
        ("ci", info.get("ci"), info.get("ci") == model.CI_GREEN),
    ]
    return bool(authors) and all(ok for _n, _v, ok in checks), checks


def checks_text(checks):
    return ",".join("%s=%s:%s" % (n, v, "ok" if ok else "no") for n, v, ok in checks)


def audit_status(event_id):
    """The commit status that records a held-back notification."""
    return {
        "state": "success",
        "context": AUDIT_CONTEXT_PREFIX + model.NOTIFY_MERGED,
        "description": ("%s %s" % (REASON, event_id))[:140],
    }


def held_record(rec, event_id, checks):
    """The skip record that replaces a held-back notification; it keeps what would have been sent."""
    out = model.skip(
        REASON,
        repo=rec.get("repo"),
        pr=rec.get("pr"),
        head_sha=rec.get("head_sha"),
        owner=rec.get("owner"),
        cc=list(rec.get("cc") or []),
        ci=rec.get("ci"),
        would_decide=rec.get("decision"),
    )
    out["quiet"] = {
        "rule": RULE_MERGED_QUIET_AUTHOR,
        "event_id": event_id,
        "checks": [{"name": n, "value": v, "ok": ok} for n, v, ok in checks],
        "audit": audit_status(event_id)["context"],
    }
    return out
