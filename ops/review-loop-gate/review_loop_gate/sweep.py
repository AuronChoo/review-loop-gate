"""Scheduled sweep: plan at most one signed event per open PR that the event-driven gate cannot move. Pure.

Input is one facts dict per open PR (sweep_facts.gather_pr), the time, and a Config. The ledger in the
facts is the set of earlier sweep events on the PR head: commit statuses with context
"review-loop/sweep-<slot>", state "success", created_at = when it was sent. A new head starts an empty
ledger, so every limit below is per head. A breaker entry in the ledger also keeps owner events off
that head (fired_breakers).

Audiences: "owner" (the owner bot and cc), "supervisor" (the dispatcher bot, when an owner bot stays
silent), "escalate" (the human approver; only the round cap, the approval tiers and the opt-in breakers
go there).
"""

import hashlib
import re

from . import body_items, claude_review, model, risk_paths
from .dependabot_merge import BLOCK_ON_ANY, BLOCK_ON_P1, is_dependabot
from .marker import FULL_SHA_RE, review_failed, sha_eq

SCHEMA = "review-loop-sweep.v1"
SOURCE = "github-action-review-loop-sweep"
CONTEXT_PREFIX = model.STATUS_CONTEXT_PREFIX + "sweep-"
EVENT_ID_RE = re.compile(r"\A[A-Za-z0-9._:-]{1,96}\Z")

OWNER = "owner"
SUPERVISOR = "supervisor"
ESCALATE = "escalate"

ONCE = "once"
REMIND = "remind"

# type -> (audience, policy). ONCE: at most one event per head. REMIND: up to max_reminders per head,
# spaced remind_every_hours apart; after the last one, one owner_unresponsive goes to the supervisor.
TYPES = {
    "codex_request": (OWNER, ONCE),
    "codex_unresponsive": (OWNER, REMIND),
    "findings_unaddressed": (OWNER, REMIND),
    "round_cap_reached": (OWNER, REMIND),
    "ci_red_stale": (OWNER, REMIND),
    "ci_stuck": (OWNER, REMIND),
    "merge_conflict": (OWNER, REMIND),
    "rebase_required": (OWNER, REMIND),
    "draft_idle": (OWNER, REMIND),
    # Only with a review_mode that reads the Claude review:
    "claude_review_missing": (OWNER, REMIND),
    "claude_p1_open": (OWNER, REMIND),
    "claude_findings_open": (OWNER, REMIND),  # only with claude_block_on any
    "ready_unmerged": (OWNER, REMIND),
    "round_cap_p1": (ESCALATE, ONCE),
    "round_cap_new_head": (ESCALATE, ONCE),
    "over_round_cap": (ESCALATE, ONCE),
    "approval_needed": (ESCALATE, ONCE),
    "breaker_line_bloat": (ESCALATE, ONCE),
    "breaker_fix_round_bloat": (ESCALATE, ONCE),
    "breaker_new_files": (ESCALATE, ONCE),
    "breaker_non_convergence": (ESCALATE, ONCE),
    "dependabot_behind": (OWNER, REMIND),
    "dependabot_unresponsive": (OWNER, REMIND),
    "dependabot_stale": (OWNER, REMIND),
    "dependabot_ci_failed": (OWNER, REMIND),
    "dependabot_conflicted": (OWNER, REMIND),
    "owner_unresponsive": (SUPERVISOR, ONCE),
}

SUMMARY = {
    "codex_request": "no Codex review on the live head; post a comment '@codex review' on the PR",
    "codex_unresponsive": "Codex was asked once by the sweep and still has not finished the live head",
    "findings_unaddressed": "Codex has unresolved findings on the live head; fix them or reply on each",
    "round_cap_reached": "round cap reached with no P1 open; record the rest as owner-accepted and land",
    "ci_red_stale": "CI is still red on the live head",
    "ci_stuck": "CI has no final result on the live head",
    "merge_conflict": "the PR does not merge cleanly into its base",
    "rebase_required": (
        "the base branch changed files this PR also changes since the PR branched off; update the branch"
        " from its base (rebase or merge the base in) and let the review loop run again on the new head"
    ),
    "draft_idle": "draft PR with no activity",
    "claude_review_missing": (
        "no finished Claude review counts for the live head and the review mode needs one; read the run of the"
        " Claude review workflow and run it again, or have a human decide when the PR changes a file that steers its own review"
    ),
    "claude_p1_open": "the latest Claude review found a P1; fix it and push, or run the review again if it is wrong",
    "claude_findings_open": (
        "the Claude review of the live head has findings below P1 and claude_block_on any holds the merge;"
        " fix them and push, or run the review again if they are wrong"
    ),
    "ready_unmerged": "Codex done, no unresolved findings, CI green or absent; merge it or say why not",
    "round_cap_p1": "round cap reached and a Codex P1 is still unresolved; needs a human decision",
    "round_cap_new_head": "round cap reached and a new head waits for review; another round needs approval",
    "over_round_cap": "Codex reviewed more heads than the round cap allows",
    "approval_needed": "ready to merge, but its risk tier needs human approval",
    "breaker_line_bloat": "the PR changes more lines than allowed (docs, tests and lockfiles not counted); needs a human decision",
    "breaker_fix_round_bloat": "the fix round since the last Codex review adds more lines than allowed; needs a human decision",
    "breaker_new_files": "the fix round since the last Codex review adds more new files than allowed; needs a human decision",
    "breaker_non_convergence": "Codex findings did not go down over the last rounds; the review loop is not converging",
    "dependabot_behind": "Dependabot PR is behind its base branch; ask Dependabot to rebase it",
    "dependabot_unresponsive": "a rebase or recreate request to Dependabot got no new commit and no reply",
    "dependabot_stale": "Dependabot PR has been open longer than the stale limit; land it or close it",
    "dependabot_ci_failed": (
        "Dependabot PR has failing CI checks on the live head; do not wait for Dependabot, have a coding agent"
        " check out the PR branch and fix the failing checks; after a non-Dependabot push the Dependabot"
        " auto-merge no longer lands the PR, so landing follows the normal review and merge rules for the PR:"
        " re-check the review result and unresolved P1 findings on the latest head, and a human decides"
        " where the rules require it"
    ),
    "dependabot_conflicted": (
        "Dependabot PR does not merge cleanly into its base; do not wait for Dependabot, have a coding agent"
        " rebase the PR branch or resolve the conflict; after a non-Dependabot push the Dependabot"
        " auto-merge no longer lands the PR, so landing follows the normal review and merge rules for the PR:"
        " re-check the review result and unresolved P1 findings on the latest head, and a human decides"
        " where the rules require it"
    ),
    "owner_unresponsive": "the owner bot did not act on the last reminders",
}

ROUND_CAPS = {0: 1, 1: 2, 2: 3, 3: 3}
FAILED_MARKER_STATUSES = frozenset({"failed", "error", "errored", "cancelled", "canceled"})

DEFAULTS = {
    "codex_wait_minutes": 45,
    "findings_hours": 3,
    "ci_red_hours": 3,
    "ci_stuck_hours": 6,
    "conflict_hours": 6,
    "ready_hours": 4,
    "draft_hours": 48,
    "remind_every_hours": 12,
    "max_reminders": 2,
    "max_events": 20,
    "dependabot_response_hours": 6,
    "dependabot_stale_days": 30,
    "max_total_lines": 0,
    "max_fix_round_lines": 0,
    "max_new_files_per_round": 0,
    "nonconverging_rounds": 0,
}
LIMITS = {
    "codex_wait_minutes": (10, 1440),
    "findings_hours": (1, 168),
    "ci_red_hours": (1, 168),
    "ci_stuck_hours": (1, 168),
    "conflict_hours": (1, 168),
    "ready_hours": (1, 168),
    "draft_hours": (1, 2160),
    "remind_every_hours": (1, 168),
    "max_reminders": (1, 10),
    "max_events": (1, 100),
    "dependabot_response_hours": (1, 168),
    "dependabot_stale_days": (1, 365),
    "max_total_lines": (1, 99999),
    "max_fix_round_lines": (1, 99999),
    "max_new_files_per_round": (1, 200),
    "nonconverging_rounds": (2, 10),
}

# type, threshold key (0 = off), measured value from the facts (None = unknown), fires at the threshold
# (True) or only above it (False)
BREAKERS = (
    ("breaker_line_bloat", "max_total_lines", lambda f: f.get("counted_lines"), False),
    ("breaker_fix_round_bloat", "max_fix_round_lines", lambda f: (f.get("fix_round") or {}).get("lines"), False),
    ("breaker_new_files", "max_new_files_per_round", lambda f: (f.get("fix_round") or {}).get("new_files"), False),
    ("breaker_non_convergence", "nonconverging_rounds", lambda f: nonconverging_run(f.get("round_findings")), True),
)
ROUND_CAP_TYPES = ("over_round_cap", "round_cap_p1", "round_cap_new_head")
LOCKFILES = frozenset({"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum"})

_TIER_RE = re.compile(r"\AL([0-3])\Z")
_LABEL_TIER_RE = re.compile(r"\Arisk[ :/_-]?L([0-3])\Z", re.IGNORECASE)
_BODY_TIER_RE = re.compile(r"^[ \t>*-]*`?risk_tier`?[ \t]*[:=][ \t]*`?L([0-3])\b", re.IGNORECASE | re.MULTILINE)


class ConfigError(ValueError):
    pass


def _slug(value):
    return isinstance(value, str) and model.SLUG_RE.match(value) is not None


def parse_tier(value):
    m = _TIER_RE.match(value.strip()) if isinstance(value, str) else None
    if m is None:
        raise ConfigError("tier must be L0..L3")
    return int(m.group(1))


def parse_tiers(value):
    text = (value or "").strip()
    return frozenset(parse_tier(part) for part in text.split(",")) if text else frozenset()


def parse_thresholds(value):
    """'key=int,key=int' over DEFAULTS keys only; unknown keys, bad numbers and out-of-range values fail (0 turns a breaker off)."""
    out = dict(DEFAULTS)
    text = (value or "").strip()
    if not text:
        return out
    for part in text.split(","):
        key, sep, raw = part.partition("=")
        key, raw = key.strip(), raw.strip()
        if not sep or key not in DEFAULTS or not re.match(r"\A[0-9]{1,5}\Z", raw):
            raise ConfigError("bad threshold entry")
        low, high = LIMITS[key]
        off = int(raw) == 0 and any(key == b[1] for b in BREAKERS)
        if not (low <= int(raw) <= high or off):
            raise ConfigError("threshold %s out of range" % key)
        out[key] = int(raw)
    return out


class Config(object):
    def __init__(
        self, owner, cc=(), supervisor="", approval_tiers="L2,L3", default_tier="L2", thresholds="", l3_paths="",
        review_mode="", either_wait_minutes=None, claude_block_on="",
    ):
        cc = list(cc or ())
        if not _slug(owner) or not all(_slug(c) for c in cc):
            raise ConfigError("owner and cc must be slugs")
        if supervisor and not _slug(supervisor):
            raise ConfigError("supervisor must be a slug")
        self.owner = owner
        self.cc = cc
        self.supervisor = supervisor or None
        self.approval_tiers = parse_tiers(approval_tiers)
        self.default_tier = parse_tier(default_tier)
        self.t = parse_thresholds(thresholds)
        try:
            self.review_mode = claude_review.parse_mode(review_mode)
            self.either_wait_minutes = claude_review.parse_wait(either_wait_minutes)
            # The sweep has no block_on, so unset is p1 here, also when the auto-merge caller has block_on any.
            self.claude_block_on = claude_review.parse_block_on(claude_block_on, BLOCK_ON_P1)
        except claude_review.ConfigError as exc:
            raise ConfigError(str(exc)) from None
        try:
            self.rules = risk_paths.ruleset(l3_paths)
        except risk_paths.ConfigError as exc:
            raise ConfigError(str(exc)) from None


def tier_of(facts, default_tier, rules=None, allow=None):
    """A 'risk:Lx' label sets the tier (lower included); a 'risk_tier: Lx' body line or a checked
    risk-tier option box ('- [x] L3: ...', body_items) can only raise it (several: the highest);
    any file (or the previous name of a renamed file) that hits an L3 path rule (risk_paths,
    path_rules.json: workflows, gate rules, migrations, public API / auth contracts, deploy, IaC,
    secrets, billing, firmware, plus the caller's l3_paths) makes it L3. Without a label the caller's
    default_tier is the base.

    With a non-empty allowlist (risk_paths.Allowlist, the caller's l0/l1/l2_paths) the base is the
    highest tier over the changed paths, a path on no list counting as L3 (default_tier only when the
    PR has no changed path), and a 'risk:Lx' label can only raise the tier, never lower it."""
    labels = []
    for name in facts.get("labels") or []:
        m = _LABEL_TIER_RE.match(name) if isinstance(name, str) else None
        if m:
            labels.append(int(m.group(1)))
    if allow:
        path_tier = allow.classify(risk_paths.changed_paths(facts))["tier"]
        tiers = [default_tier if path_tier is None else path_tier] + labels
    else:
        tiers = [max(labels) if labels else default_tier]
    body = facts.get("body")
    if isinstance(body, str):
        tiers.extend(int(m.group(1)) for m in _BODY_TIER_RE.finditer(body))
        tiers.extend(body_items.checked_tiers(body))
    if risk_paths.classify(risk_paths.changed_paths(facts), rules)["l3"]:
        tiers.append(3)
    return max(tiers)


def rounds_of(reviewed):
    """Distinct reviewed commits; two SHAs that sha_eq() are one round."""
    seen = []
    for sha in reviewed or []:
        if isinstance(sha, str) and not any(sha_eq(sha, s) for s in seen):
            seen.append(sha.lower())
    return len(seen)


def _age(now, ts):
    return None if not isinstance(ts, (int, float)) else max(0, int(now - ts))


def _count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def counted_file(path):
    """Whether a changed file counts toward the size breakers: not docs, tests, Markdown or a lockfile."""
    if not isinstance(path, str) or path.startswith(("docs/", "tests/")) or path.endswith(".md"):
        return False
    if any(part in path for part in ("/tests/", "/test/", ".test.", ".spec.")):
        return False
    return path.rsplit("/", 1)[-1] not in LOCKFILES


def nonconverging_run(counts):
    """Rounds in the trailing run whose Codex finding count never drops; 0 if the last round has none."""
    if not isinstance(counts, list) or not counts or not all(_count(n) for n in counts) or counts[-1] == 0:
        return 0
    run = 1
    while run < len(counts) and counts[-run - 1] <= counts[-run]:
        run += 1
    return run


def tripped_breakers(f, cfg):
    """[(type, {"name", "value", "threshold"}), ...] for each enabled breaker past its threshold, in table order."""
    if f.get("draft") is not False or is_dependabot(f.get("author")):
        return []
    out = []
    for kind, key, measure, at_threshold in BREAKERS:
        limit, value = cfg.t[key], measure(f)
        if limit and _count(value) and (value >= limit if at_threshold else value > limit):
            out.append((kind, {"name": key, "value": value, "threshold": limit}))
    return out


def fired_breakers(f, cfg):
    """Enabled breaker types whose event is already in this head's ledger, in table order.

    A measurement can stop tripping on the same head: Codex finishes the head (no fix round is left,
    the finding counts change), a compare read fails, the base or a threshold changes. The ledger entry
    stays, so the head stays closed to owner reminders until a new head starts an empty ledger. A draft
    head counts too. A threshold of 0 turns the breaker and this record off; a Dependabot PR never has one.
    """
    if is_dependabot(f.get("author")):
        return []
    return [kind for kind, key, _measure, _at in BREAKERS if cfg.t[key] and _sent(f.get("ledger"), kind)]


def dependabot_flags(f, now, cfg):
    """{"behind": bool|None, "rebase_unanswered": bool, "stale_30d": bool, "ci_failed": bool,
    "conflicted": bool} for an open Dependabot PR, else None.

    behind is None when the compare API could not be read: unknown is never counted as behind. A rebase
    or recreate request is answered by a later head push or a later Dependabot comment. ci_failed is
    only a red head CI and conflicted only mergeable False: pending, unknown or absent CI and an unknown
    mergeable state (None) never count.
    """
    if f.get("pr_state") != "open" or not is_dependabot(f.get("author")):
        return None
    behind = f.get("behind_by")
    behind = behind > 0 if isinstance(behind, int) and not isinstance(behind, bool) else None
    answers = [x for x in (f.get("head_pushed_at"), f.get("dependabot_comment_at")) if isinstance(x, (int, float))]
    wait = cfg.t["dependabot_response_hours"] * 3600
    unanswered = any(
        isinstance(r, (int, float)) and now - r > wait and not any(a > r for a in answers)
        for r in f.get("rebase_requests") or []
    )
    created = f.get("created_at")
    stale = isinstance(created, (int, float)) and now - created > cfg.t["dependabot_stale_days"] * 86400
    return {
        "behind": behind,
        "rebase_unanswered": unanswered,
        "stale_30d": stale,
        "ci_failed": f.get("ci") == model.CI_RED,
        "conflicted": f.get("mergeable") is False,
    }


# Generic review candidate that a Dependabot stuck candidate replaces for the same condition.
_DEPENDABOT_REPLACES = {"dependabot_ci_failed": "ci_red_stale", "dependabot_conflicted": "merge_conflict"}


def _dependabot_stuck_applies(f):
    """Whether dependabot_ci_failed / dependabot_conflicted can be emitted for this PR at all: not for a
    draft, and not while Codex finished the head with an unknown conclusion."""
    return f.get("draft") is False and not _review_conclusion_unknown(f)


def _dependabot_stuck_candidates(f, now, cfg):
    """dependabot_ci_failed / dependabot_conflicted once the state has held ci_red_hours / conflict_hours
    since the head was pushed (Dependabot may still push a new head before that). Without a known head
    push time nothing is emitted.

    Like the review path, nothing is emitted while Codex finished the head but its conclusion is unknown
    (no usable marker, no open P1): a PR that Codex has not reviewed yet is still covered. Nothing is
    emitted for a draft either: drafts are handled by draft_idle, and their review facts are not read."""
    flags = dependabot_flags(f, now, cfg)
    if flags is None or not _dependabot_stuck_applies(f):
        return []
    age = _age(now, f.get("head_pushed_at"))
    if age is None:
        return []
    out = []
    if flags["ci_failed"] and age >= cfg.t["ci_red_hours"] * 3600:
        out.append(("dependabot_ci_failed", age))
    if flags["conflicted"] and age >= cfg.t["conflict_hours"] * 3600:
        out.append(("dependabot_conflicted", age))
    return out


def _dependabot_candidates(f, now, cfg):
    flags = dependabot_flags(f, now, cfg)
    if flags is None:
        return []
    out = []
    # A PR with red CI or a conflict is handed to a coding agent (dependabot_ci_failed /
    # dependabot_conflicted); asking Dependabot to rebase the same branch would be a conflicting instruction.
    # Where those events never apply (draft, conclusion unknown) the behind reminder is kept.
    handed_off = (flags["ci_failed"] or flags["conflicted"]) and _dependabot_stuck_applies(f)
    if flags["behind"] is True and not handed_off:
        out.append(("dependabot_behind", _age(now, f.get("head_pushed_at")) or 0))
    if flags["rebase_unanswered"]:
        asked = [r for r in f.get("rebase_requests") or [] if isinstance(r, (int, float))]
        out.append(("dependabot_unresponsive", _age(now, min(asked)) or 0))
    if flags["stale_30d"]:
        out.append(("dependabot_stale", _age(now, f.get("created_at"))))
    return out


def classify(f, now, cfg):
    """Candidate (type, age_seconds) pairs in priority order, before the ledger is applied.

    A Dependabot PR with red CI or a merge conflict is stuck: Dependabot fixes neither by itself, and the
    review candidates (codex_request, codex_unresponsive, ...) would hold the one slot for a day or more
    without moving it. So dependabot_ci_failed / dependabot_conflicted come ahead of every owner-audience
    review candidate (escalate-audience ones such as round_cap_p1 stay first), and the generic
    ci_red_stale / merge_conflict are never emitted for a Dependabot PR whose flags show ci_failed /
    conflicted, even before the Dependabot event is due (one reminder chain per problem).
    The other Dependabot flags (behind, unresponsive, stale) come after every review/CI/landing
    candidate, so they only get the slot when nothing earlier is due. Other PRs are unaffected.

    A tripped breaker follows the round-cap escalations and replaces every owner candidate. A breaker
    that already fired on this head (fired_breakers) removes the owner candidates too, even when it no
    longer trips, so the head gets no owner reminder once a breaker has fired. Breakers never apply to a
    Dependabot PR, so they never meet the stuck candidates above.
    """
    head = f.get("head_sha")
    if f.get("pr_state") != "open" or f.get("from_fork") is not False:
        return []
    if not isinstance(head, str) or not FULL_SHA_RE.match(head.lower()):
        return []
    stuck = _dependabot_stuck_candidates(f, now, cfg)
    # Drop the generic candidate on the stuck state itself, not on whether the Dependabot event is due:
    # during the grace period or without a known head push time the generic one must not start a
    # second reminder chain either.
    flags = dependabot_flags(f, now, cfg) or {}
    replaced = set()
    if flags.get("ci_failed"):
        replaced.add(_DEPENDABOT_REPLACES["dependabot_ci_failed"])
    if flags.get("conflicted"):
        replaced.add(_DEPENDABOT_REPLACES["dependabot_conflicted"])
    review = [c for c in _mode_candidates(f, now, cfg) if c[0] not in replaced]
    tripped = tripped_breakers(f, cfg)
    if tripped or fired_breakers(f, cfg):
        age = _age(now, f.get("head_pushed_at")) or 0
        kept = [c for c in review if TYPES[c[0]][0] != OWNER]
        cap = [c for c in kept if c[0] in ROUND_CAP_TYPES]
        review = cap + [(kind, age) for kind, _ in tripped] + [c for c in kept if c[0] not in ROUND_CAP_TYPES]
        return review + _dependabot_candidates(f, now, cfg)
    # Escalations (round_cap_p1, over_round_cap, ...) keep the slot ahead of the stuck reminders, so the
    # human approver does not miss them if a new head is pushed before the next sweep.
    escalate = [c for c in review if TYPES[c[0]][0] == ESCALATE]
    rest = [c for c in review if TYPES[c[0]][0] != ESCALATE]
    return escalate + stuck + rest + _dependabot_candidates(f, now, cfg)


def _head_review(f):
    """(marker, on_head, status, in_progress, done) for the live head's Codex review."""
    head = f["head_sha"]
    marker = f.get("marker")
    on_head = isinstance(marker, dict) and sha_eq(marker.get("commit_sha"), head)
    status = marker.get("status") if on_head else None
    # reviewed_now leaves out rounds that only the summary comment's edit history still has: a head that
    # was reviewed once and whose marker has since moved on or failed is not "done" (it needs a review).
    now = f.get("reviewed_now")
    reviewed_head = any(sha_eq(s, head) for s in (f.get("reviewed") if now is None else now) or [])
    in_progress = on_head and status != "completed" and status not in FAILED_MARKER_STATUSES
    done = (on_head and status == "completed") or (reviewed_head and not in_progress)
    return marker, on_head, status, in_progress, done


def _review_conclusion_unknown(f):
    """Codex finished the live head but no usable marker on it says whether its findings are resolved,
    and no open P1 is known. _review_candidates says nothing about CI or landing in this state."""
    marker, on_head, _status, _in_progress, done = _head_review(f)
    if not done or (f.get("p1_open") or 0) > 0:
        return False
    unresolved = marker.get("has_unresolved_findings") if on_head else None
    return unresolved is not True and unresolved is not False


def base_overlap_files(f):
    """Files both the PR and its base changed since the PR branched off, when the head is behind its base;
    [] when up to date, unknown (None facts) or without a shared file. Unknown never counts here; the
    auto-merge job blocks on it instead (base_overlap_unknown)."""
    behind, overlap = f.get("behind_by"), f.get("base_overlap")
    if not _count(behind) or behind == 0 or not isinstance(overlap, list):
        return []
    return [p for p in overlap if isinstance(p, str)]


_LANDING = ("ready_unmerged", "approval_needed", "round_cap_reached")
_ASK_CODEX = ("codex_request", "codex_unresponsive")


def _claude_findings_hold(claude, cfg):
    """claude_block_on any: the newest result for the live head has findings below P1, so auto-merge holds the PR.

    Not while a new review runs, not with an open P1 (claude_p1_open), and not when the mode needs a trusted
    review and this one is not (claude_review_missing).
    """
    why = claude_review.missing_reason(claude)
    counts = why is None or (cfg.review_mode == claude_review.EITHER and why == "claude_review_untrusted")
    return cfg.claude_block_on == BLOCK_ON_ANY and counts and claude["findings"] == claude_review.NO_P1 and claude["p1"] is not True


def _mode_candidates(f, now, cfg):
    """_review_candidates for the caller's review_mode. Mode codex (the default) changes nothing.

    Where the Claude review alone may land the PR (mode claude, or either after the wait for Codex or its failure), it takes
    the place of the Codex marker, so the CI, conflict and landing reminders keep working without Codex.
    While the auto-merge job holds the PR for the Claude review, nothing asks the owner to land it.
    """
    mode = cfg.review_mode
    if mode == claude_review.CODEX or f.get("draft") is not False or is_dependabot(f.get("author")):
        return _review_candidates(f, now, cfg)
    claude = claude_review.claude_facts(f)
    why = claude_review.missing_reason(claude)
    g = dict(f)
    if g.get("reviewed_now") is None:  # "Codex finished the head" must not come from the Claude commits below
        g["reviewed_now"] = list(f.get("reviewed") or [])
    total, g["reviewed_complete"] = claude_review.rounds(f, mode)
    only_claude = mode == claude_review.CLAUDE
    if only_claude:
        g["p1_open"] = 0
    # Like the auto-merge job: only a completed marker on the head counts for Codex, not a review receipt alone.
    _marker, on_head, status, _in_progress, _done = _head_review(f)
    codex_done = on_head and status == "completed"
    no_wait = on_head and review_failed(f.get("marker"))  # Codex ended on this head without a review
    alone = mode == claude_review.EITHER and why is None and not codex_done and (
        no_wait or claude_review.waited(f, now, cfg.either_wait_minutes))
    if only_claude or alone:
        done = {"commit_sha": f["head_sha"], "status": "completed", "has_unresolved_findings": False}
        if alone and review_failed(f.get("marker")):
            # Like the auto-merge job with block_on any (the sweep has no block_on): the open Codex threads
            # decide. An unread count holds the PR there too, so remind the owner instead of staying silent.
            # A P1 of the Claude review is more urgent and has its own reminder.
            done["has_unresolved_findings"] = f.get("codex_open") != 0 and claude["p1"] is not True
        g.update(marker=done if why is None else None, marker_updated_at=claude["at"], reviewed_now=[])
    # While a review of the live head is still missing, that review is part of this head's round. So the other
    # side's review of the head must not use up the cap (round_cap_new_head) and stop the request for it.
    finished = why is None and (only_claude or alone)
    own = [] if only_claude else f.get("reviewed") or []
    g["reviewed"] = [c for c in total if finished or c in own or not sha_eq(c, f["head_sha"])]
    # Open Claude findings take the way of open Codex findings: a reminder below the round cap, and at the cap
    # round_cap_reached. The marker flag of Codex decides that way, so set it when Codex itself has none open.
    marker = g.get("marker")
    held = _claude_findings_hold(claude, cfg) and isinstance(marker, dict) and marker.get("has_unresolved_findings") is False
    if held:
        times = [x for x in (g.get("marker_updated_at"), claude["at"]) if isinstance(x, (int, float))]
        g.update(marker=dict(marker, has_unresolved_findings=True), marker_updated_at=max(times, default=None))
    out = _review_candidates(g, now, cfg)
    if held and not g.get("p1_open"):
        out = [("claude_findings_open", age) if kind == "findings_unaddressed" else (kind, age) for kind, age in out]
    if only_claude:
        out = [c for c in out if c[0] not in _ASK_CODEX]
    required = mode in (claude_review.BOTH, claude_review.CLAUDE)
    waiting = why in ("claude_review_in_progress", "claude_review_unknown")
    if claude["p1"] is not True and not (why is not None and (required or waiting)):
        return out
    out = [c for c in out if c[0] not in _LANDING]
    if claude["p1"] is True:
        if why == "claude_review_in_progress":
            return out  # the P1 may be of an earlier head, and this review may clear it
        times = (claude["at"], f.get("head_pushed_at"), claude["since"])
        age = _age(now, max([x for x in times if isinstance(x, (int, float))], default=None))
        capped = rounds_of(total) >= ROUND_CAPS[f["tier"]]
        if capped and not any(c[0] in ROUND_CAP_TYPES for c in out):
            out.append(("round_cap_p1", age))
        elif not capped and age is not None and age >= cfg.t["findings_hours"] * 3600:
            out.append(("claude_p1_open", age))
    elif required and not any(c[0] == "round_cap_new_head" for c in out):
        starts = [x for x in (f.get("head_pushed_at"), claude["since"]) if isinstance(x, (int, float))]
        age = _age(now, max(starts)) if starts else None
        if age is not None and age >= cfg.t["codex_wait_minutes"] * 60:
            out.append(("claude_review_missing", age))
    return out


def _who_reviewed(f, claude, mode):
    """The first words of ready_unmerged when Claude can stand in for Codex: say which side finished this head."""
    _marker, on_head, status, _in_progress, _done = _head_review(f)
    out = []
    if mode != claude_review.CLAUDE:
        out.append("Codex done, no unresolved findings" if on_head and status == "completed" else "Codex did not finish this head")
    if claude_review.missing_reason(claude) is None:
        out.append("Claude done, " + ("no findings" if claude["findings"] == claude_review.NONE else "no P1 but other findings"))
    else:
        out.append("no Claude review counts")
    return "; ".join(out)


def _review_candidates(f, now, cfg):
    t = cfg.t
    hour = 3600
    if f.get("draft") is not False:
        age = _age(now, f.get("updated_at"))
        return [("draft_idle", age)] if age is not None and age >= t["draft_hours"] * hour else []

    tier = f["tier"]
    cap = ROUND_CAPS[tier]
    rounds = rounds_of(f.get("reviewed"))
    # False: the Codex review history was not read in full (sweep_facts.marker_history), so `rounds` is a
    # lower bound. Then nothing that asks for another round or for landing is sent (codex_request,
    # round_cap_reached, ready_unmerged): the auto-merge job holds such a PR (review_rounds_unknown).
    rounds_known = f.get("reviewed_complete") is True
    out = []
    if rounds > cap:
        out.append(("over_round_cap", 0))

    marker, on_head, status, in_progress, done = _head_review(f)

    if not done:
        if in_progress:
            since = f.get("marker_updated_at")
        elif on_head and status in FAILED_MARKER_STATUSES:
            since = 0
        else:
            known = [x for x in (f.get("head_pushed_at"), f.get("requested_at")) if isinstance(x, (int, float))]
            since = max(known) if known else None
        age = _age(now, since)
        if age is None or age < t["codex_wait_minutes"] * 60:
            return out
        if rounds >= cap:
            out.append(("round_cap_new_head", age))
        else:
            if rounds_known:
                out.append(("codex_request", age))
            out.append(("codex_unresponsive", age))
        return out

    if rounds > cap:
        return out
    done_at = f.get("marker_updated_at") if on_head else f.get("head_pushed_at")
    age = _age(now, done_at)
    if age is None:
        return out
    unresolved = marker.get("has_unresolved_findings") if on_head else None
    p1_open = (f.get("p1_open") or 0) > 0
    cap_findings = False
    if unresolved is True or p1_open:
        if rounds < cap:
            if age >= t["findings_hours"] * hour:
                out.append(("findings_unaddressed", age))
            return out
        if p1_open:
            out.append(("round_cap_p1", age))
            return out
        cap_findings = True
    elif unresolved is not False:
        # Codex finished the head (a review or receipt) but no usable marker is on it, so whether its
        # findings are resolved is unknown. Most conservative choice: say nothing about landing or CI
        # (no ready_unmerged, approval_needed or round_cap_reached); an open P1 was handled above.
        return out
    ci = f.get("ci")
    if ci == model.CI_RED:
        if age >= t["ci_red_hours"] * hour:
            out.append(("ci_red_stale", age))
        return out
    if ci not in (model.CI_GREEN, model.CI_NONE):
        if age >= t["ci_stuck_hours"] * hour:
            out.append(("ci_stuck", age))
        return out
    if cap_findings:
        # Only once CI is green or absent: accept the remaining non-P1 findings at the cap and land.
        if rounds_known:
            out.append(("round_cap_reached", age))
        return out
    if f.get("mergeable") is False:
        if age >= t["conflict_hours"] * hour:
            out.append(("merge_conflict", age))
        return out
    if base_overlap_files(f):
        # Merges cleanly, but files it changes also changed on the base after it branched off: the review
        # and CI saw an older version of them. Update the base and rerun the gate before landing.
        if age >= t["conflict_hours"] * hour:
            out.append(("rebase_required", age))
        return out
    if age >= t["ready_hours"] * hour:
        # Dependabot PRs never wait for human approval (owner rule); dependabot-merge lands them.
        needs_approval = tier in cfg.approval_tiers and not is_dependabot(f.get("author"))
        if needs_approval:
            out.append(("approval_needed", age))
        elif rounds_known:
            out.append(("ready_unmerged", age))
    return out


def _sent(ledger, slot):
    return sorted(x for x in (ledger or {}).get(slot) or [] if isinstance(x, (int, float)))


def _gate(kind, ledger, now, cfg):
    """(slot, attempt) to send for this candidate type, or None when the ledger forbids it."""
    _audience, policy = TYPES[kind]
    sent = _sent(ledger, kind)
    if kind == "codex_unresponsive":
        asked = _sent(ledger, "codex_request")
        if not asked or now - asked[-1] < cfg.t["codex_wait_minutes"] * 60:
            return None
    if policy == ONCE:
        return None if sent else (kind, 0)
    if not sent:
        return (kind, 0)
    if now - sent[-1] < cfg.t["remind_every_hours"] * 3600:
        return None
    if len(sent) < cfg.t["max_reminders"]:
        return (kind, len(sent))
    slot = "owner_unresponsive." + kind
    if cfg.supervisor is None or _sent(ledger, slot):
        return None
    return (slot, 0)


def event_id(repo, pr, head_sha, kind, slot, attempt):
    parts = [repo.casefold(), str(int(pr)), head_sha.lower(), slot, str(int(attempt))]
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]
    out = "rs1:%s:%d:%s:%s" % (kind, int(pr), head_sha.lower()[:12], digest)
    if not EVENT_ID_RE.match(out):
        raise ValueError("event id out of shape")
    return out


def build_event(f, kind, slot, attempt, age, cfg, repo, dependabot=None, breaker=None):
    audience = TYPES[kind][0]
    head = f["head_sha"].lower()
    tier = f.get("tier")
    marker = f.get("marker") if isinstance(f.get("marker"), dict) else {}
    on_head = sha_eq(marker.get("commit_sha"), head)
    findings = {k: marker[k] for k in ("has_any_findings", "has_unresolved_findings") if on_head and isinstance(marker.get(k), bool)}
    about = slot.split(".", 1)[1] if kind == "owner_unresponsive" else None
    text = SUMMARY[kind] + (" (%s)" % about if about else "")
    if breaker:
        text += " (%(name)s: %(value)d, threshold %(threshold)d)" % breaker
    if kind == "rebase_required":
        shared = base_overlap_files(f)
        more = " and %d more" % (len(shared) - 5) if len(shared) > 5 else ""
        text += " (behind by %d; shared files: %s%s)" % (f["behind_by"], ", ".join(shared[:5]), more)
    claude = f.get("claude") if cfg.review_mode != claude_review.CODEX else None
    if kind == "ready_unmerged" and claude:
        text = _who_reviewed(f, claude, cfg.review_mode) + ", CI green or absent; merge it or say why not"
    if kind == "findings_unaddressed" and cfg.review_mode == claude_review.EITHER and review_failed(f.get("marker")):
        count = f.get("codex_open")
        if count is None:
            text = "the Codex review failed and its review threads could not be read; check them on the PR"
        elif count > 0:
            text = "the Codex review failed and %d of its review threads (any round) are unresolved; fix and resolve each" % count
    if kind == "round_cap_p1" and claude and claude["p1"] is True:
        text += " (a P1 of the Claude review)"
    if kind == "round_cap_reached" and claude and _claude_findings_hold(claude, cfg):
        text += " (the Claude review has findings below P1)"
    event = {
        "schema": SCHEMA,
        "event_id": event_id(repo, f["pr"], head, kind, slot, attempt),
        "source": SOURCE,
        "kind": "sweep",
        "type": kind,
        "about": about,
        "audience": audience,
        "repo": repo,
        "pr": f["pr"],
        "head_sha": head,
        "draft": f.get("draft") is True,
        "owner": cfg.owner,
        "cc": list(cfg.cc),
        "supervisor": cfg.supervisor,
        "tier": "L%d" % tier if isinstance(tier, int) else None,
        "rounds": rounds_of(claude_review.rounds(f, cfg.review_mode)[0]),
        "round_cap": ROUND_CAPS.get(tier),
        "p1_open": int(f.get("p1_open") or 0),
        "ci": f.get("ci"),
        "findings": findings,
        "codex": {"status": marker.get("status") if on_head else None, "on_head": bool(on_head)},
        "dependabot": dependabot,
        "breaker": breaker,
        "age_minutes": int((age or 0) // 60),
        "attempt": int(attempt) + 1,
        "summary": "%s #%d @ %s: %s." % (repo, f["pr"], head[:12], text),
    }
    if claude:  # only with a review_mode that reads it, so the default payload keeps its keys
        event["review_mode"] = cfg.review_mode
        event["claude"] = {"status": claude["status"], "p1": claude["p1"], "untrusted": claude["untrusted"]}
    return event


def plan_pr(f, now, cfg, repo):
    """The one event to send for this PR, or None."""
    flags = dependabot_flags(f, now, cfg)
    breakers = dict(tripped_breakers(f, cfg))
    for kind, age in classify(f, now, cfg):
        got = _gate(kind, f.get("ledger"), now, cfg)
        if got is None:
            continue
        slot, attempt = got
        if slot.startswith("owner_unresponsive."):
            return slot, build_event(f, "owner_unresponsive", slot, 0, age, cfg, repo, flags)
        return slot, build_event(f, kind, slot, attempt, age, cfg, repo, flags, breakers.get(kind))
    return None


def context_for(slot):
    return CONTEXT_PREFIX + slot
