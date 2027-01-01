"""The review-state marker that the Codex GitHub app writes into its single PR summary comment.

<!-- codex-review-state:v1 {"commit_sha": ..., "status": ..., "has_any_findings": ..., "has_unresolved_findings": ...} -->
or the current form, with the same four keys inside a "code_review" object. Other keys are ignored. Pure.
"""

import json
import re

CODEX_LOGIN = "chatgpt-codex-connector[bot]"
MARKER = "codex-review-state:v1"
_OPENER_RE = re.compile(r"<!--\s*" + re.escape(MARKER))
_MARKER_RE = re.compile(_OPENER_RE.pattern + r"(.*?)-->", re.DOTALL)
FULL_SHA_RE = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
FINDING_FLAGS = ("has_any_findings", "has_unresolved_findings")


def parse_review_state(body):
    """{commit_sha, status, has_*_findings?} or None.

    None for: no marker, more than one opener (parseable or not), an opener not closed by "-->",
    invalid JSON, a non-object, or a missing/non-string commit_sha or status. Flags are kept only
    when they are real booleans.
    """
    if not isinstance(body, str):
        return None
    if len(_OPENER_RE.findall(body)) != 1:
        return None
    found = _MARKER_RE.search(body)
    if found is None:
        return None
    try:
        data = json.loads(found.group(1).strip())
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if "commit_sha" not in data and "status" not in data:
        data = data.get("code_review")
        if not isinstance(data, dict):
            return None
    sha, status = data.get("commit_sha"), data.get("status")
    if not isinstance(sha, str) or not isinstance(status, str):
        return None
    marker = {"commit_sha": sha, "status": status}
    marker.update({k: data[k] for k in FINDING_FLAGS if isinstance(data.get(k), bool)})
    return marker


def review_failed(marker):
    """Codex ended without a review (status failed, for example over its usage limit). The finding flags of
    such a marker prove nothing: it can say has_unresolved_findings true with no review on the PR."""
    return isinstance(marker, dict) and marker.get("status") == "failed"


def sha_eq(a, b):
    """Prefix match: the shorter SHA must be at least 7 characters and a prefix of the longer."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    a, b = a.lower(), b.lower()
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 7 and long_.startswith(short)
