"""Deliver one notify record at most once per event_id.

The POST body is the signed envelope (signature.wrap), keyed by the signing key. The receiver
authenticates its sender with its own generated webhook secret, sent only as "Authorization: Bearer
<webhook_key>". The two keys must differ (else keys_not_distinct before any call); the signing key
never appears in a header or the body.

The dedup record is a commit status on the PR head: context "review-loop/<decision>" (or the
caller's context, e.g. the sweep's "review-loop/sweep-<slot>"), state "success", description =
event_id. It is written only after a 2xx POST, so a failure before that leaves nothing and a rerun
re-POSTs the same event_id and bytes; the receiver dedups by event_id.
"""

import hmac

from . import model
from .github_facts import paged, pr_facts
from .payload import encode
from .signature import SIGNATURE_HEADER, TIMESTAMP_HEADER, SignatureError, envelope, sign

ERROR_CODES = frozenset(
    {
        "dedup_read_failed",
        "pr_read_failed",
        "webhook_url_invalid",
        "unsigned_refused",
        "unauthenticated_refused",
        "keys_not_distinct",
        "sign_failed",
        "post_failed",
        "record_failed",
    }
)


class DeliveryError(RuntimeError):
    def __init__(self, code, note=""):
        if code not in ERROR_CODES:
            raise ValueError("unknown delivery error %r" % (code,))
        self.code = code
        super().__init__("%s%s" % (code, (": " + note) if note else ""))


def _safe_note(exc):
    """Class and HTTP status only: str(exc) may echo a URL."""
    code = getattr(exc, "code", None) or getattr(exc, "status", None)
    return type(exc).__name__ + (" %s" % code if isinstance(code, int) else "")


def deliver(
    rec, payload, webhook_url, api_get, api_post, http_post, signing_key="", webhook_key="", now=None, context=None
):
    eid = payload["event_id"]
    if not webhook_url:
        return {"outcome": "unconfigured", "event_id": eid}
    if not isinstance(webhook_url, str) or not webhook_url.startswith("https://"):
        raise DeliveryError("webhook_url_invalid", "secret is not an https URL")
    if not isinstance(signing_key, str) or not signing_key:
        raise DeliveryError("unsigned_refused", "REVIEW_LOOP_SIGNING_KEY is not set")
    if not isinstance(webhook_key, str) or not webhook_key:
        raise DeliveryError("unauthenticated_refused", "REVIEW_LOOP_WEBHOOK_KEY is not set")
    if hmac.compare_digest(webhook_key.encode("utf-8", "surrogatepass"), signing_key.encode("utf-8", "surrogatepass")):
        raise DeliveryError("keys_not_distinct", "REVIEW_LOOP_WEBHOOK_KEY equals REVIEW_LOOP_SIGNING_KEY")
    repo, pr, sha = rec["repo"], rec["pr"], rec["head_sha"]
    context = context or (model.STATUS_CONTEXT_PREFIX + rec["decision"])
    try:
        statuses = paged(api_get, "/repos/%s/commits/%s/statuses" % (repo, sha))
    except Exception as exc:
        raise DeliveryError("dedup_read_failed", _safe_note(exc)) from None
    if any(
        isinstance(s, dict)
        and s.get("context") == context
        and s.get("state") == "success"
        and s.get("description") == eid
        for s in statuses
    ):
        return {"outcome": "duplicate", "event_id": eid}

    payload_bytes = encode(payload)
    try:
        timestamp, signature = sign(payload_bytes, signing_key, now)
        body = envelope(payload_bytes, timestamp, signature)
    except SignatureError as exc:
        raise DeliveryError("sign_failed", exc.reason) from None
    except UnicodeDecodeError:
        raise DeliveryError("sign_failed", "bad_body") from None
    headers = {
        "Content-Type": "application/json",
        "User-Agent": model.SOURCE,
        "X-Review-Loop-Event-Id": eid,
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: signature,
        "Authorization": "Bearer " + webhook_key,
    }

    try:
        live = pr_facts(api_get("/repos/%s/pulls/%d" % (repo, pr)))
    except Exception as exc:
        raise DeliveryError("pr_read_failed", _safe_note(exc)) from None
    live_head = live["head_sha"].lower() if isinstance(live["head_sha"], str) else None
    # A merge notification is about a merged PR; everything else needs the PR still open.
    expected = "merged" if rec["decision"] == model.NOTIFY_MERGED else "open"
    if live["pr_state"] != expected or live_head != sha:
        return {"outcome": "stale", "event_id": eid}

    try:
        code = http_post(webhook_url, body, headers)
    except Exception as exc:
        raise DeliveryError("post_failed", _safe_note(exc)) from None
    if not isinstance(code, int) or not 200 <= code < 300:
        raise DeliveryError("post_failed", "HTTP %s" % (code,))

    try:
        api_post(
            "/repos/%s/statuses/%s" % (repo, sha),
            {"state": "success", "context": context, "description": eid},
        )
    except Exception as exc:
        note = _safe_note(exc) + "; a rerun re-posts the same event_id"
        raise DeliveryError("record_failed", note) from None
    return {"outcome": "posted", "event_id": eid}
