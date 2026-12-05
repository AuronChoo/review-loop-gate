"""HMAC request signature shared by deliver() and the receiver adapter.

X-Review-Loop-Timestamp: Unix seconds, decimal.
X-Review-Loop-Signature: "sha256=" + lowercase hex HMAC-SHA256(key, timestamp + "." + raw body).

Signed envelope (the POST body), for receivers that only see the body:
{"payload": "<raw body as a string>", "schema": "review-loop-signed.v1", "signature": ..., "timestamp": ...}
"""

import hashlib
import hmac
import json
import re
import time

TIMESTAMP_HEADER = "X-Review-Loop-Timestamp"
SIGNATURE_HEADER = "X-Review-Loop-Signature"
PREFIX = "sha256="
MAX_SKEW_SECONDS = 300
ENVELOPE_SCHEMA = "review-loop-signed.v1"
_ENVELOPE_KEYS = frozenset({"schema", "timestamp", "signature", "payload"})

REASONS = frozenset(
    {
        "ok",
        "missing_key",
        "bad_body",
        "missing_timestamp",
        "missing_signature",
        "bad_timestamp",
        "expired",
        "bad_signature",
        "bad_envelope",
    }
)

_TIMESTAMP_RE = re.compile(r"\A[0-9]{1,12}\Z")
_SIGNATURE_RE = re.compile(r"\Asha256=[0-9a-f]{64}\Z")


class SignatureError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _key_bytes(key):
    if isinstance(key, str):
        key = key.encode("utf-8")
    if not isinstance(key, (bytes, bytearray)) or not key:
        return None
    return bytes(key)


def _digest(key, timestamp, body):
    mac = hmac.new(key, timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return PREFIX + mac.hexdigest()


def _now(now):
    if now is None:
        return int(time.time())
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        raise SignatureError("bad_timestamp")
    return int(now)


def sign(body, key, now=None):
    k = _key_bytes(key)
    if k is None:
        raise SignatureError("missing_key")
    if not isinstance(body, (bytes, bytearray)):
        raise SignatureError("bad_body")
    ts = str(_now(now))
    if not _TIMESTAMP_RE.match(ts):
        raise SignatureError("bad_timestamp")
    return ts, _digest(k, ts, bytes(body))


def verify(body, key, timestamp, signature, now=None, max_skew=MAX_SKEW_SECONDS):
    k = _key_bytes(key)
    if k is None:
        return "missing_key"
    if not isinstance(body, (bytes, bytearray)):
        return "bad_body"
    if timestamp is None or timestamp == "":
        return "missing_timestamp"
    if signature is None or signature == "":
        return "missing_signature"
    if not isinstance(timestamp, str) or not _TIMESTAMP_RE.match(timestamp):
        return "bad_timestamp"
    if not isinstance(signature, str) or not _SIGNATURE_RE.match(signature):
        return "bad_signature"
    try:
        current = _now(now)
    except SignatureError:
        return "bad_timestamp"
    if abs(current - int(timestamp)) > max_skew:
        return "expired"
    if not hmac.compare_digest(_digest(k, timestamp, bytes(body)), signature):
        return "bad_signature"
    return "ok"


def envelope(payload_bytes, timestamp, signature):
    return json.dumps(
        {
            "schema": ENVELOPE_SCHEMA,
            "timestamp": timestamp,
            "signature": signature,
            "payload": bytes(payload_bytes).decode("utf-8"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def wrap(payload_bytes, key, now=None):
    ts, sig = sign(payload_bytes, key, now)
    try:
        return envelope(payload_bytes, ts, sig)
    except UnicodeDecodeError:
        raise SignatureError("bad_body") from None


def _no_duplicates(pairs):
    out = {}
    for name, value in pairs:
        if name in out:
            raise ValueError("duplicate key")
        out[name] = value
    return out


def unwrap(envelope_bytes, key, now=None, max_skew=MAX_SKEW_SECONDS):
    """(reason, payload bytes); the bytes are returned only when reason == "ok"."""
    if not isinstance(envelope_bytes, (bytes, bytearray)):
        return "bad_body", None
    try:
        obj = json.loads(bytes(envelope_bytes).decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError):
        return "bad_envelope", None
    if (
        not isinstance(obj, dict)
        or not set(obj) <= _ENVELOPE_KEYS
        or obj.get("schema") != ENVELOPE_SCHEMA
        or not isinstance(obj.get("payload"), str)
    ):
        return "bad_envelope", None
    try:
        body = obj["payload"].encode("utf-8")
    except UnicodeEncodeError:
        return "bad_envelope", None
    reason = verify(body, key, obj.get("timestamp"), obj.get("signature"), now, max_skew)
    return reason, (body if reason == "ok" else None)
