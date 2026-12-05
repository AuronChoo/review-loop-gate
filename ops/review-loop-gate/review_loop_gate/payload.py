"""Webhook body and its dedup key. Pure.

event_id = "rl1:<decision>:<pr>:<head12>:<digest20>"; the digest covers the casefolded repo, PR,
full head, decision, CI state (so a later green is not deduped by an earlier none on the same head)
and, for notify_failure, the failing set. The shape fits a receiver-side dedup key
[A-Za-z0-9._:-]{1,96}.
"""

import hashlib
import json
import re

from . import model

EVENT_ID_RE = re.compile(r"\A[A-Za-z0-9._:-]{1,96}\Z")


def event_id(repo, pr, head_sha, decision, ci, failing=()):
    if decision not in model.NOTIFY_DECISIONS:
        raise ValueError("only notify decisions get an event id")
    if not isinstance(ci, str) or not ci:
        raise ValueError("event id needs the CI state")
    head = head_sha.lower()
    parts = [repo.casefold(), str(int(pr)), head, decision, ci, *sorted(failing)]
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:20]
    out = "rl1:%s:%d:%s:%s" % (decision, int(pr), head[:12], digest)
    if not EVENT_ID_RE.match(out):
        raise ValueError("event id out of shape")
    return out


def summary(rec):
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
    return {
        "schema": model.SCHEMA_PAYLOAD,
        "event_id": event_id(
            rec["repo"], rec["pr"], rec["head_sha"], rec["decision"], rec["ci"], rec.get("failing") or ()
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


def encode(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
