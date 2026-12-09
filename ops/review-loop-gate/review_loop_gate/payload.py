"""Webhook body and its dedup key. Pure.

event_id = "rl1:<decision>:<pr>:<head12>:<digest20>"; the digest covers the casefolded repo, PR,
full head, decision, CI state (so a later green is not deduped by an earlier none on the same head)
and, for notify_failure, the failing set. For the PR-event decisions (notify_merged,
notify_auto_merge_disabled) the CI state is the fixed model.CI_NOT_APPLICABLE and the digest also
covers event_key: the merge commit, or the event's pull_request.updated_at. The shape fits a
receiver-side dedup key [A-Za-z0-9._:-]{1,96}.
"""

import hashlib
import json
import re

from . import model

EVENT_ID_RE = re.compile(r"\A[A-Za-z0-9._:-]{1,96}\Z")
PR_EVENT_FIELDS = ("action", "actor", "at", "merge_commit_sha", "reason")


def event_key(decision, pr_event):
    """What tells two events of one PR-event decision on one head apart."""
    field = "merge_commit_sha" if decision == model.NOTIFY_MERGED else "at"
    value = (pr_event or {}).get(field)
    return value if isinstance(value, str) and value else None


def event_id(repo, pr, head_sha, decision, ci, failing=(), key=None):
    if decision not in model.NOTIFY_DECISIONS:
        raise ValueError("only notify decisions get an event id")
    if not isinstance(ci, str) or not ci:
        raise ValueError("event id needs the CI state")
    if (decision in model.PR_EVENT_DECISIONS) != (key is not None):
        raise ValueError("an event key is required exactly for PR-event decisions")
    if decision in model.PR_EVENT_DECISIONS and ci != model.CI_NOT_APPLICABLE:
        raise ValueError("PR-event decisions carry no CI state")
    head = head_sha.lower()
    parts = [repo.casefold(), str(int(pr)), head, decision, ci, *sorted(failing)]
    if key is not None:
        parts.append(key)
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:20]
    out = "rl1:%s:%d:%s:%s" % (decision, int(pr), head[:12], digest)
    if not EVENT_ID_RE.match(out):
        raise ValueError("event id out of shape")
    return out


def _pr_event_summary(rec):
    ev = rec.get("pr_event") or {}
    if rec["decision"] == model.NOTIFY_MERGED:
        what = "merged as %s" % ev.get("merge_commit_sha")
    else:
        what = "auto-merge disabled"
        if ev.get("reason"):
            what += " (%s)" % ev["reason"]
    return "%s #%d @ %s: %s by %s." % (
        rec["repo"],
        rec["pr"],
        rec["head_sha"][:12],
        what,
        ev.get("actor") or "unknown",
    )


def summary(rec):
    if rec["decision"] in model.PR_EVENT_DECISIONS:
        return _pr_event_summary(rec)
    if rec["decision"] == model.NOTIFY_OWNER:
        what = "Codex finished reviewing the live head"
    else:
        what = "CI is red on the live head after Codex finished reviewing it"
    flags = rec.get("findings") or {}
    if flags.get("has_unresolved_findings"):
        finding = "unresolved findings"
    elif flags.get("has_any_findings"):
        finding = "findings (all resolved)"
    elif flags:
        finding = "no findings"
    else:
        finding = "findings unknown"
    return "%s #%d @ %s: %s; CI %s; %s." % (
        rec["repo"],
        rec["pr"],
        rec["head_sha"][:12],
        what,
        rec["ci"],
        finding,
    )


def build_payload(rec):
    if rec.get("decision") not in model.NOTIFY_DECISIONS:
        raise ValueError("skip records are never posted")
    pr_event = rec.get("pr_event") if rec["decision"] in model.PR_EVENT_DECISIONS else None
    key = event_key(rec["decision"], pr_event)
    out = {
        "schema": model.SCHEMA_PAYLOAD,
        "event_id": event_id(
            rec["repo"], rec["pr"], rec["head_sha"], rec["decision"], rec["ci"], rec.get("failing") or (), key
        ),
        "source": model.SOURCE,
        "kind": rec["kind"],
        "decision": rec["decision"],
        "repo": rec["repo"],
        "pr": rec["pr"],
        "head_sha": rec["head_sha"],
        "owner": rec["owner"],
        "cc": list(rec.get("cc") or []),
        "ci": rec["ci"],
        "findings": {k: bool(v) for k, v in (rec.get("findings") or {}).items()},
        "why": {"codes": [rec["reason"]], "detail": None},
        "summary": summary(rec),
    }
    if pr_event is not None:
        out["pr_event"] = {k: pr_event.get(k) for k in PR_EVENT_FIELDS}
    return out


def encode(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
