"""Auto-merge decision and PR labels for ordinary (L0/L1/L2) pull requests. Pure, no I/O.

Rule: a PR that is not L3 merges by itself when CI is green, no Codex P1 is unresolved, the PR has
no open decision item (body_items: the PR template's L0..L3 risk-tier boxes are not decision items), and the head is not behind its base on a file the base also changed since the PR
branched off (base_state: update the base and rerun the gate first). An L3 PR (any L3 path hit, a risk:L3 label, a risk_tier: L3 body line, a checked
"- [x] L3" risk-tier box, or an L3 default tier) is never merged here: it waits for a human. The tier comes from the PR's facts and
the path rules (risk_paths), never from the labels this job writes, so a label that is missing,
removed or added by hand can never let an L3 PR through.

merge_l3 (caller input, default off): the caller lets L3 PRs merge by themselves under the same
conditions as the other tiers. They get the auto-merge label, not the approval label. A human can
still hold any PR by adding the approval label or a hold label. Nothing else holds an L3 PR:
github.token can merge a PR that changes a workflow file (seen 2026-12-21, in a private caller,
which changed .github/workflows/auto-merge.yml), so with merge_l3 the gate can change and merge
its own caller and pin.

Labels (names are caller inputs): the infra label when an infra path is hit; the approval label on
an L3 PR; the auto-merge label on any other PR. The approval label is never removed by this job
(a human removes it), and while it is on a PR the PR is held and does not get the auto-merge label.
The auto-merge label is informational: adding it by hand merges nothing.

With the caller's l0/l1/l2_paths allowlists set, the tier is the highest over the changed files, a
file on no list is L3, and a risk:Lx label can only raise the tier (sweep.tier_of).

Input is the facts dict of sweep_facts.gather_pr (github_facts.gather_facts plus mergeable, labels,
body, files, previous_files, p1_open, codex_open, reviewed, reviewed_complete).

Review rounds are the distinct commits in `reviewed`. They gate the merge only when `reviewed_complete`
is True (sweep_facts.marker_history read the whole edit history of the Codex summary comment);
otherwise the count is a lower bound and the PR is held (review_rounds_unknown).

review_mode (caller input, default codex) says whose review counts: codex, either, both or claude. The
rules for the Claude review are in claude_review; it needs facts["claude"] (claude_review.attach).
"""

import hashlib
import re

from . import body_items, claude_review, model, risk_paths
from .dependabot_merge import BLOCK_ON_ANY, BLOCK_ON_P1, is_dependabot, parse_block_on
from .marker import CODEX_LOGIN, FULL_SHA_RE, MARKER, parse_review_state, review_failed, sha_eq
from .sweep import tier_of

MERGE = "merge"
SKIP = "skip"
READY = "auto_merge_ready"

DEFAULT_LABELS = {"auto_merge": "auto-merge", "approval": "needs-approval", "infra": "infra"}
DEFAULT_HOLD_LABELS = "do-not-merge,needs-decision,blocked,hold,wip"
LABEL_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,49}\Z")
LABEL_SPECS = {
    "auto_merge": ("0e8a16", "Not L3: merges by itself once CI is green, no Codex P1 is open and no decision is open"),
    "approval": ("b60205", "L3: a human must approve and merge; the review loop never auto-merges it"),
    "infra": ("5319e7", "Touches infrastructure or automation paths"),
}

CI_REASONS = {
    model.CI_NONE: "ci_none",
    model.CI_PENDING: "ci_pending",
    model.CI_UNKNOWN: "ci_unknown",
    model.CI_RED: "ci_red",
}

REASONS = frozenset(
    {
        "pr_not_open",
        "pr_from_fork",
        "pr_draft",
        "head_sha_not_full",
        "base_not_default_branch",
        "dependabot_pr",
        "files_unknown",
        "tier_l3",
        "approval_label",
        "hold_label",
        "open_decision_items",
        "no_codex_review",
        "ambiguous_marker",
        "codex_review_stale_head",
        "codex_review_in_progress",
        "over_round_cap",
        "review_rounds_unknown",
        "ci_not_green",
        "p1_unknown",
        "unresolved_p1",
        "unresolved_findings",
        "codex_findings_unknown",
        "merge_conflict",
        "mergeability_unknown",
        "base_overlap",
        "base_overlap_unknown",
    }
    | set(CI_REASONS.values())
    | claude_review.REASONS
)

ROUND_CAPS = {0: 1, 1: 2, 2: 3, 3: 3}



class ConfigError(ValueError):
    pass


def parse_label(value, default):
    text = (value or "").strip() or default
    if not LABEL_RE.match(text):
        raise ConfigError("bad label name")
    return text


def parse_hold_labels(value):
    text = DEFAULT_HOLD_LABELS if value is None else value
    out = [p.strip() for p in text.split(",") if p.strip()]
    for name in out:
        if not LABEL_RE.match(name):
            raise ConfigError("bad hold label name")
    return frozenset(n.casefold() for n in out)


class Config(object):
    def __init__(
        self,
        default_tier="L2",
        l3_paths="",
        infra_paths="",
        auto_merge_label="",
        approval_label="",
        infra_label="",
        hold_labels=None,
        block_on=BLOCK_ON_P1,
        l0_paths="",
        l1_paths="",
        l2_paths="",
        merge_l3=False,
        review_mode="",
        either_wait_minutes=None,
        claude_block_on="",
    ):
        if not isinstance(merge_l3, bool):
            raise ConfigError("merge_l3 must be a bool")
        self.merge_l3 = merge_l3
        try:
            self.review_mode = claude_review.parse_mode(review_mode)
            self.either_wait_minutes = claude_review.parse_wait(either_wait_minutes)
        except claude_review.ConfigError as exc:
            raise ConfigError(str(exc)) from None
        tier = (default_tier or "L2").strip()
        m = re.match(r"\AL([0-3])\Z", tier)
        if m is None:
            raise ConfigError("default_tier must be L0..L3")
        self.default_tier = int(m.group(1))
        try:
            self.rules = risk_paths.ruleset(l3_paths, infra_paths)
            self.allow = risk_paths.allowlist(l0_paths, l1_paths, l2_paths)
        except risk_paths.ConfigError as exc:
            raise ConfigError(str(exc)) from None
        self.labels = {
            "auto_merge": parse_label(auto_merge_label, DEFAULT_LABELS["auto_merge"]),
            "approval": parse_label(approval_label, DEFAULT_LABELS["approval"]),
            "infra": parse_label(infra_label, DEFAULT_LABELS["infra"]),
        }
        if len({v.casefold() for v in self.labels.values()}) != 3:
            raise ConfigError("the three label names must differ")
        self.hold_labels = parse_hold_labels(hold_labels)
        if self.labels["auto_merge"].casefold() in self.hold_labels:
            raise ConfigError("the auto-merge label cannot be a hold label")
        try:
            self.block_on = parse_block_on(block_on or BLOCK_ON_P1)
            self.claude_block_on = claude_review.parse_block_on(claude_block_on, self.block_on)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None


def open_decision_items(body):
    """Unchecked task-list items in the PR body, ignoring HTML comments, fenced code and the
    unchecked boxes of a risk-tier option group (the template's L0..L3 choice; body_items)."""
    return len(body_items.open_items(body))


def _label_names(facts):
    return [n for n in facts.get("labels") or [] if isinstance(n, str)]


def _has(labels, name):
    return name.casefold() in {n.casefold() for n in labels}


def tier(facts, cfg):
    """(tier 0..3, path classification). The tier rules are sweep.tier_of, shared with the sweep."""
    paths = risk_paths.changed_paths(facts)
    cls = risk_paths.classify(paths, cfg.rules)
    cls["unlisted"] = cfg.allow.classify(paths)["unlisted"] if cfg.allow else []
    return tier_of(facts, cfg.default_tier, cfg.rules, cfg.allow), cls


def plan_labels(facts, cfg, pr_tier, cls):
    """(add, remove): label names to add to and remove from the PR. Pure."""
    current = _label_names(facts)
    names = cfg.labels
    add, remove = [], []
    if cls["infra"] and not _has(current, names["infra"]):
        add.append(names["infra"])
    l3_held = pr_tier == 3 and not cfg.merge_l3
    held = l3_held or _has(current, names["approval"])
    if l3_held and not _has(current, names["approval"]):
        add.append(names["approval"])
    if held:
        if _has(current, names["auto_merge"]):
            remove.append(next(n for n in current if n.casefold() == names["auto_merge"].casefold()))
    elif not _has(current, names["auto_merge"]):
        add.append(names["auto_merge"])
    return add, remove


def _codex_marker(comments):
    marked = [
        c
        for c in comments or []
        if isinstance(c, dict) and c.get("actor") == CODEX_LOGIN and isinstance(c.get("body"), str) and MARKER in c["body"]
    ]
    if not marked:
        return None, "no_codex_review"
    if len(marked) != 1:
        return None, "ambiguous_marker"
    marker = parse_review_state(marked[0]["body"])
    if marker is None:
        return None, "ambiguous_marker"
    return marker, None


def _rounds(reviewed):
    seen = []
    for sha in reviewed or []:
        if isinstance(sha, str) and not any(sha_eq(sha, s) for s in seen):
            seen.append(sha.lower())
    return len(seen)


def base_state(f):
    """None when the head is up to date with its base (rebased or with the base merged in) or behind it
    without a shared file; "base_overlap" when it is behind and the base changed a file the PR changes;
    "base_overlap_unknown" when either is unknown (compare unreadable, or the base changed too many files
    to list). Being behind alone never blocks: that would hold nearly every PR after each merge."""
    behind, overlap = f.get("behind_by"), f.get("base_overlap")
    if not isinstance(behind, int) or isinstance(behind, bool) or behind < 0:
        return "base_overlap_unknown"
    if behind == 0:
        return None
    if not isinstance(overlap, list) or not all(isinstance(p, str) for p in overlap):
        return "base_overlap_unknown"
    return "base_overlap" if overlap else None


def _any_findings(f, cfg, marker, codex_why):
    """The findings below P1 that block: of Codex with block_on any, of Claude with claude_block_on any."""
    mode, out = cfg.review_mode, []
    flag = marker.get("has_unresolved_findings") if marker is not None else None
    if cfg.block_on == BLOCK_ON_ANY and mode == claude_review.EITHER and review_failed(marker):
        # The flag of a failed review proves nothing, true or false. The open Codex threads of every round
        # and level decide instead; a count that could not be read blocks.
        count = f.get("codex_open")
        known = isinstance(count, int) and not isinstance(count, bool) and count >= 0
        if not known:
            out.append("codex_findings_unknown")
        flag = known and count > 0
    # either: a head that Codex did not finish may land on the Claude review. A known open finding still
    # blocks, and so do several markers: any of them may have one.
    silent = mode == claude_review.EITHER and codex_why not in (None, "ambiguous_marker") and flag is not True
    if cfg.block_on == BLOCK_ON_ANY and mode != claude_review.CLAUDE and flag is not False and not silent:
        out.append("unresolved_findings")
    findings = claude_review.claude_facts(f)["findings"]
    if cfg.claude_block_on == BLOCK_ON_ANY and mode != claude_review.CODEX and findings not in (None, claude_review.NONE):
        out.append("claude_unresolved_findings")
    return out


def evaluate(facts, cfg, now=None):
    """{"decision": "merge"|"skip", "reason": first failing reason or READY, "reasons": [...],
    "tier": 0..3, "paths": classification, "labels": (add, remove), "open_items": n,
    "open_item_list": [{"line", "text"}], "rounds": n, "round_cap": n, "rounds_complete": bool}"""
    f = facts if isinstance(facts, dict) else {}
    reasons = []
    if f.get("pr_state") != "open":
        reasons.append("pr_not_open")
    if f.get("from_fork") is not False:
        reasons.append("pr_from_fork")
    if f.get("draft") is not False:
        reasons.append("pr_draft")
    raw_head = f.get("head_sha")
    head = raw_head.lower() if isinstance(raw_head, str) and FULL_SHA_RE.match(raw_head.lower()) else None
    if head is None:
        reasons.append("head_sha_not_full")
    base, default = f.get("base_ref"), f.get("default_branch")
    if not (isinstance(base, str) and base and isinstance(default, str) and base == default):
        reasons.append("base_not_default_branch")
    if is_dependabot(f.get("author")):
        # Dependabot PRs keep their own rules (dependabot-merge: author and commit provenance checks).
        reasons.append("dependabot_pr")

    files_known = isinstance(f.get("files"), list) and all(isinstance(x, str) for x in f["files"])
    if not files_known:
        reasons.append("files_unknown")
    pr_tier, cls = tier(f, cfg)
    labels_now = _label_names(f)
    if pr_tier == 3 and not cfg.merge_l3:
        reasons.append("tier_l3")
    if _has(labels_now, cfg.labels["approval"]):
        reasons.append("approval_label")
    if any(n.casefold() in cfg.hold_labels for n in labels_now):
        reasons.append("hold_label")
    item_list = body_items.open_items(f.get("body"))
    items = len(item_list)
    if items:
        reasons.append("open_decision_items")

    mode = cfg.review_mode
    marker, codex_why = _codex_marker(f.get("comments"))
    if codex_why is None:
        if head is None or not sha_eq(marker.get("commit_sha"), head):
            codex_why = "codex_review_stale_head"
        elif marker.get("status") != "completed":
            codex_why = "codex_review_in_progress"
    codex_failed = review_failed(marker) and codex_why != "codex_review_stale_head"
    reasons.extend(claude_review.review_reasons(f, mode, codex_why, now, cfg.either_wait_minutes, codex_failed))
    reviewed, rounds_complete = claude_review.rounds(f, mode)
    rounds, cap = _rounds(reviewed), ROUND_CAPS[pr_tier]
    if rounds > cap:
        # Already over the cap on what is known; rounds that could not be read only add to it.
        reasons.append("over_round_cap")
    elif not rounds_complete:
        # The edit history of the Codex summary comment was not read in full, so `rounds` is a lower
        # bound. Fail closed: never merge on a partial count.
        reasons.append("review_rounds_unknown")

    ci = f.get("ci")
    if ci != model.CI_GREEN:
        reasons.append(CI_REASONS.get(ci, "ci_not_green") if isinstance(ci, str) else "ci_not_green")

    if mode != claude_review.CLAUDE:
        p1 = f.get("p1_open")
        if not isinstance(p1, int) or isinstance(p1, bool) or p1 < 0:
            reasons.append("p1_unknown")
        elif p1 > 0:
            reasons.append("unresolved_p1")
    reasons.extend(_any_findings(f, cfg, marker, codex_why))

    mergeable = f.get("mergeable")
    if mergeable is False:
        reasons.append("merge_conflict")
    elif mergeable is not True:
        reasons.append("mergeability_unknown")
    overlap = base_state(f)
    if overlap is not None:
        reasons.append(overlap)

    out = {
        "tier": pr_tier,
        "paths": cls,
        "labels": plan_labels(f, cfg, pr_tier, cls),
        "open_items": items,
        "open_item_list": item_list,
        "rounds": rounds,
        "round_cap": cap,
        "rounds_complete": rounds_complete,
        "review_mode": mode,
        "codex_done": codex_why is None,
    }
    if reasons:
        out.update(decision=SKIP, reason=reasons[0], reasons=reasons)
    else:
        out.update(decision=MERGE, reason=READY, reasons=[])
    return out


SUMMARY_MARKER = "<!-- review-loop-auto-merge:v1 -->"


def _base_line(facts):
    behind = facts.get("behind_by")
    if behind == 0:
        return "up to date"
    return "behind by %s commit(s), no file changed on both sides" % behind


def _review_line(facts, verdict):
    mode = verdict["review_mode"]
    ci, p1, rounds = facts.get("ci"), int(facts.get("p1_open") or 0), verdict["rounds"]
    if mode == claude_review.CODEX:
        return "- CI: `%s`; unresolved Codex P1: %d; Codex review: completed on this head; review rounds: %d" % (ci, p1, rounds)
    claude = claude_review.missing_reason(claude_review.claude_facts(facts)) or "completed on this head, no P1"
    codex = "not used" if mode == claude_review.CLAUDE else "%s on this head, unresolved P1: %d" % (
        "completed" if verdict["codex_done"] else "not completed", p1)
    return "- CI: `%s`; review mode: `%s`; Codex review: %s; Claude review: %s; review rounds: %d" % (ci, mode, codex, claude, rounds)


def merge_summary(facts, verdict, merge_sha):
    """The post-merge summary comment. Facts only: no token, no URL other than the PR's own context."""
    head = (facts.get("head_sha") or "").lower()
    hits = risk_paths.summarize(verdict["paths"]["hits"])
    lines = [
        SUMMARY_MARKER,
        (
            "**Auto-merged by the review loop** (tier L3; the caller set merge_l3)."
            if verdict["tier"] == 3
            else "**Auto-merged by the review loop** (tier L%d, not L3)." % verdict["tier"]
        ),
        "",
        "- head: `%s`" % head[:12],
        "- merge commit: `%s`" % ((merge_sha or "unknown")[:12]),
        _review_line(facts, verdict),
        "- open decision items: none; hold labels: none",
        "- base: %s" % _base_line(facts),
        "- path rules hit: %s" % ("; ".join("`%s`" % h for h in hits) if hits else "none (ordinary change)"),
        "",
        "Revert with a new PR if this should not have landed.",
    ]
    return "\n".join(lines) + "\n"


OPEN_ITEMS_PREFIX = "<!-- review-loop-open-items:v1 "
_OPEN_ITEMS_MARKER_RE = re.compile(r"\A<!-- review-loop-open-items:v1 digest=([0-9a-f]{16}) -->")
MAX_LISTED_ITEMS = 50
MAX_ITEM_CHARS = 200


def open_items_digest(items):
    """16 hex chars over the items' line numbers and texts, in order."""
    text = "\n".join("%d\t%s" % (i["line"], i["text"]) for i in items)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _quiet(text):
    """Item text safe to echo: one line, bounded, no @mention that would ping, no raw HTML."""
    text = " ".join(text.split())
    if len(text) > MAX_ITEM_CHARS:
        text = text[: MAX_ITEM_CHARS - 1] + "\u2026"
    return text.replace("@", "@\u200b").replace("<", "&lt;")


def open_items_comment(items):
    """The comment listing a PR's open decision items. Its first line is the dedupe marker."""
    lines = [
        "%sdigest=%s -->" % (OPEN_ITEMS_PREFIX, open_items_digest(items)),
        "**Review loop auto-merge: held by %d open decision item(s)** (`skip:open_decision_items`)." % len(items),
        "",
        "Unchecked task-list items in the PR description:",
        "",
    ]
    for n, item in enumerate(items[:MAX_LISTED_ITEMS], 1):
        lines.append("%d. line %d: %s" % (n, item["line"], _quiet(item["text"])))
    if len(items) > MAX_LISTED_ITEMS:
        lines.append("%d more not listed." % (len(items) - MAX_LISTED_ITEMS))
    lines += [
        "",
        "Check each item (`- [x]`) or remove it once it is decided; this comment is edited in place when "
        "the list changes. The L0..L3 risk-tier boxes of the PR template are not decision items.",
    ]
    return "\n".join(lines) + "\n"


def open_items_marker(body):
    """The digest in a comment written by open_items_comment, else None."""
    m = _OPEN_ITEMS_MARKER_RE.match(body) if isinstance(body, str) else None
    return m.group(1) if m else None


def plan_open_items_comment(facts, verdict):
    """(action, body). action: "none" (no open item, or not held by them), "same" (the latest
    marker comment already lists exactly these items) or "write" (post, or edit the marker comment).

    Only comments by a Bot account count, so a person cannot suppress the notice by pasting a marker."""
    items = verdict.get("open_item_list") or []
    if "open_decision_items" not in (verdict.get("reasons") or []) or not items:
        return "none", None
    digest = None
    for c in facts.get("comments") or []:
        if isinstance(c, dict) and c.get("actor_type") == "Bot":
            found = open_items_marker(c.get("body"))
            if found:
                digest = found
    if digest == open_items_digest(items):
        return "same", None
    return "write", open_items_comment(items)
