"""Tier-1 auto-merge: the first, narrow stage of letting the review loop merge by itself. Pure, no I/O.

A caller turns it on with the `tier1` input (a comma-separated list of classes) on the auto-merge
and Dependabot-merge workflows. Off (empty) leaves both jobs exactly as they were. On, a PR can only
be merged when every changed file (and the previous name of a renamed file) belongs to an enabled
class, nothing hits the sensitive list, and every older condition of the job still holds:

  docs        files under docs/reviews/ only, added or modified; never a file named AGENTS.md or
              SKILL.md (any case), wherever it is.
  tests       test files that the PR adds (GitHub status "added"). A modified, removed or renamed
              test file is not tier 1, nor is an added one whose added lines bring a skip / xfail /
              only / todo / disabled marker, nor one whose patch GitHub did not return.
  dependabot  Dependabot PRs for npm or pip whose every updated dependency is a semver patch update
              (the "update-type: version-update:semver-patch" lines of Dependabot's own verified
              commit messages), that change only that ecosystem's manifest and lock files, and that
              were opened at least `cooldown_hours` ago. GitHub Actions updates are never tier 1.

Sensitive list (SENSITIVE in path_rules.json, `tier1_sensitive`): a hit on any changed path holds
the PR whatever its class. The shipped L3 path rules still apply on top.

Tier 1 starts in dry-run: unless the caller sets `tier1_enforce`, the jobs only log whether each PR
would merge and why, and write nothing (no label, no comment, no merge).

Labels can only raise the tier here (tier 1 is an allowlist, sweep.tier_of with `allow`).
"""

import json
import re

from . import risk_paths

DOCS = "docs"
TESTS = "tests"
DEPENDABOT = "dependabot"
CLASSES = (DOCS, TESTS, DEPENDABOT)

DOC_PATTERNS = ("docs/reviews/",)
DOC_EXCLUDED_NAMES = frozenset({"agents.md", "skill.md"})
DOC_STATUSES = frozenset({"added", "modified"})
TEST_PATTERNS = (
    "tests/",
    "test/",
    "__tests__/",
    "spec/",
    "*.test.*",
    "*.spec.*",
    "test_*.py",
    "*_test.py",
    "*_test.go",
    "*_spec.rb",
)

# Markers that switch a test off or focus a run on a few tests. Matched on the lines a patch adds.
# A false hit only holds a PR for a human, so the list leans wide.
SKIP_MARKER_RE = re.compile(
    r"(?:"
    r"\.(?:skip|only|todo|fixme|skipIf|runIf)\b"  # it.skip(, describe.only(, test.only.each(, test.skipIf(
    r"|(?<![\w.$])(?:xit|xtest|xdescribe|xcontext|xspecify|fit|fdescribe|fcontext|ftest)\s*\("
    r"|\bpytest\.(?:skip|xfail|importorskip)\b"
    r"|\bpytest\.mark\.(?:skip|skipif|xfail)\b"  # decorators and pytest.param(..., marks=...)
    r"|\bunittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b"
    r"|@(?:skip|skipIf|skipUnless|expectedFailure)\b"
    r"|\bskipTest\s*\("
    r"|\bt\.Skip(?:Now|f)?\s*\("
    r"|@(?:Disabled|Ignore)\b"
    r"|#\[ignore\]"
    r"|\b(?:skip|pending)\s*(?:\(|\bdo\b)"
    r"|\b(?:skip|todo|only)\s*:\s*(?!false\b|null\b|undefined\b|0\b)[^\s,}]"  # node:test { skip: true }
    r")"
)

DEPENDABOT_BRANCHES = {
    "dependabot/npm_and_yarn/": "npm",
    "dependabot/pip/": "pip",
}
EXCLUDED_BRANCHES = ("dependabot/github_actions/",)
ECOSYSTEM_FILES = {
    "npm": ("package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"),
    "pip": (
        "requirements*.txt",
        "requirements*.in",
        "constraints*.txt",
        "Pipfile",
        "Pipfile.lock",
        "pyproject.toml",
        "poetry.lock",
        "uv.lock",
        "pdm.lock",
    ),
}
ENTRY_RE = re.compile(r"^\s*-\s*dependency-name:", re.M)
UPDATE_TYPE_RE = re.compile(r"^\s*update-type:\s*version-update:semver-([a-z]+)\s*$", re.M)

DEFAULT_COOLDOWN_HOURS = 72
MAX_COOLDOWN_HOURS = 720

REASONS = frozenset(
    {
        "tier1_files_unknown",
        "tier1_sensitive_path",
        "tier1_l3_path",
        "tier1_doc_excluded",
        "tier1_doc_status",
        "tier1_test_not_added",
        "tier1_test_patch_unknown",
        "tier1_test_skip_marker",
        "tier1_path_not_allowed",
        "tier1_dependabot_off",
        "tier1_dependabot_ecosystem",
        "tier1_dependabot_github_actions",
        "tier1_dependabot_files",
        "tier1_dependabot_update_type_unknown",
        "tier1_dependabot_not_patch",
        "tier1_dependabot_cooldown",
    }
)


class ConfigError(ValueError):
    pass


def _compile(patterns):
    return [risk_paths.compile_pattern(p) for p in patterns]


_DOCS = _compile(DOC_PATTERNS)
_TESTS = _compile(TEST_PATTERNS)
_ECO = {k: _compile(v) for k, v in ECOSYSTEM_FILES.items()}


def _any(compiled, path):
    return any(rx.fullmatch(path) for rx in compiled)


def load_sensitive(text=None):
    """The tier-1 sensitive patterns from path_rules.json (key `tier1_sensitive`)."""
    if text is None:
        with open(risk_paths.RULES_FILE, encoding="utf-8") as fh:
            text = fh.read()
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("path rules are not valid JSON") from None
    block = data.get("tier1_sensitive") if isinstance(data, dict) else None
    paths = block.get("paths") if isinstance(block, dict) else None
    if not isinstance(paths, list) or not paths:
        raise ConfigError("path rules: tier1_sensitive.paths must be a non-empty list")
    try:
        return list(paths), _compile(paths)
    except risk_paths.ConfigError as exc:
        raise ConfigError(str(exc)) from None


def parse_classes(value):
    """frozenset of enabled classes; empty means tier 1 is off."""
    parts = [p.strip().lower() for p in (value or "").split(",") if p.strip()]
    for p in parts:
        if p not in CLASSES:
            raise ConfigError("tier1 classes must be among docs, tests, dependabot")
    return frozenset(parts)


def parse_cooldown(value):
    text = "" if value is None else str(value).strip()
    if text == "":
        return DEFAULT_COOLDOWN_HOURS
    if not text.isdigit() or int(text) > MAX_COOLDOWN_HOURS:
        raise ConfigError("cooldown_hours must be an integer 0..%d" % MAX_COOLDOWN_HOURS)
    return int(text)


class Policy(object):
    """Falsy when tier 1 is off."""

    def __init__(self, classes="", enforce=False, cooldown_hours=None):
        self.classes = parse_classes(classes)
        self.enforce = bool(enforce)
        self.cooldown_hours = parse_cooldown(cooldown_hours)
        self.sensitive_patterns, self._sensitive = load_sensitive()

    def __bool__(self):
        return bool(self.classes)

    def sensitive(self, path):
        for pattern, rx in zip(self.sensitive_patterns, self._sensitive):
            if rx.fullmatch(path):
                return pattern
        return None


def added_lines(patch):
    """The lines a unified diff adds (without the leading '+'), or None when the patch is unknown."""
    if not isinstance(patch, str):
        return None
    return [l[1:] for l in patch.split("\n") if l.startswith("+") and not l.startswith("+++")]


def skip_markers(patch):
    """The added lines that carry a skip / xfail / only marker; None when the patch is unknown."""
    lines = added_lines(patch)
    if lines is None:
        return None
    return [l.strip()[:120] for l in lines if SKIP_MARKER_RE.search(l)]


def _basename(path):
    return path.rsplit("/", 1)[-1].casefold()


def file_verdict(meta, policy):
    """(tier 0|1|3, reason or None, class or None) for one changed file of an ordinary PR."""
    path = meta.get("path") if isinstance(meta, dict) else None
    if not isinstance(path, str) or not path:
        return 3, "tier1_files_unknown", None
    prev = meta.get("previous")
    names = [path] + ([prev] if isinstance(prev, str) and prev else [])
    if any(policy.sensitive(n) for n in names):
        return 3, "tier1_sensitive_path", None
    status = meta.get("status")
    if DOCS in policy.classes and all(_any(_DOCS, n) for n in names):
        if any(_basename(n) in DOC_EXCLUDED_NAMES for n in names):
            return 3, "tier1_doc_excluded", DOCS
        if status not in DOC_STATUSES:
            return 3, "tier1_doc_status", DOCS
        return 0, None, DOCS
    if any(_basename(n) in DOC_EXCLUDED_NAMES for n in names):
        return 3, "tier1_doc_excluded", None
    if TESTS in policy.classes and any(_any(_TESTS, n) for n in names):
        if status != "added" or prev:
            return 3, "tier1_test_not_added", TESTS
        found = skip_markers(meta.get("patch"))
        if found is None:
            return 3, "tier1_test_patch_unknown", TESTS
        if found:
            return 3, "tier1_test_skip_marker", TESTS
        return 1, None, TESTS
    return 3, "tier1_path_not_allowed", None


def _file_meta(facts):
    meta = facts.get("file_meta")
    if not isinstance(meta, list) or not all(isinstance(m, dict) for m in meta):
        return None
    return meta


class FileAllow(object):
    """sweep.tier_of's `allow` for one PR under tier 1: the tier is the highest per-file tier, a file
    outside tier 1 counting as L3, and a risk:Lx label can only raise it."""

    def __init__(self, facts, policy):
        self.meta = _file_meta(facts)
        self.policy = policy
        self.files = []
        for m in self.meta or []:
            t, why, cls = file_verdict(m, policy)
            self.files.append({"path": m.get("path"), "tier": t, "reason": why, "class": cls})

    def __bool__(self):
        return True

    def classify(self, _paths):
        if self.meta is None:
            return {"tier": 3, "unlisted": []}
        tiers = [f["tier"] for f in self.files]
        return {
            "tier": max(tiers) if tiers else None,
            "unlisted": [f["path"] for f in self.files if f["tier"] == 3],
        }

    def reasons(self):
        if self.meta is None:
            return ["tier1_files_unknown"]
        out = []
        for f in self.files:
            if f["reason"] and f["reason"] not in out:
                out.append(f["reason"])
        return out


def ordinary_reasons(facts, policy):
    """Tier-1 reasons for an ordinary (not Dependabot) PR, in file order, deduplicated."""
    return FileAllow(facts, policy).reasons()


def ecosystem_of(head_ref):
    """("npm"|"pip", None), (None, reason)."""
    if not isinstance(head_ref, str):
        return None, "tier1_dependabot_ecosystem"
    for prefix in EXCLUDED_BRANCHES:
        if head_ref.startswith(prefix):
            return None, "tier1_dependabot_github_actions"
    for prefix, eco in DEPENDABOT_BRANCHES.items():
        if head_ref.startswith(prefix):
            return eco, None
    return None, "tier1_dependabot_ecosystem"


def update_types(messages):
    """The semver update type of every dependency entry in Dependabot's commit messages, or None
    when any message has no entry or any entry has no recognized update type (unknown never
    inherits the eligibility of the entries next to it)."""
    if not isinstance(messages, list) or not messages or not all(isinstance(m, str) for m in messages):
        return None
    found = []
    for m in messages:
        entries = ENTRY_RE.split(m)[1:]
        if not entries:
            return None
        for entry in entries:
            kinds = UPDATE_TYPE_RE.findall(entry)
            if len(kinds) != 1:
                return None
            found.append(kinds[0])
    return found


def dependabot_reasons(facts, policy, now):
    """Tier-1 reasons for a Dependabot PR (author and commit provenance are checked by dependabot_merge)."""
    if DEPENDABOT not in policy.classes:
        return ["tier1_dependabot_off"]
    reasons = []
    eco, why = ecosystem_of(facts.get("head_ref"))
    if why:
        reasons.append(why)
    files = facts.get("files")
    prev = facts.get("previous_files") or []
    if not isinstance(files, list) or not files or not all(isinstance(p, str) for p in files):
        reasons.append("tier1_files_unknown")
    else:
        paths = list(files) + [p for p in prev if isinstance(p, str)]
        if any(policy.sensitive(p) for p in paths):
            reasons.append("tier1_sensitive_path")
        if risk_paths.classify(paths)["l3"]:
            # The shipped L3 path rules apply on top, as they do for ordinary PRs (sweep.tier_of).
            reasons.append("tier1_l3_path")
        if any(p.casefold().startswith(".github/") for p in paths):
            if "tier1_dependabot_github_actions" not in reasons:
                reasons.append("tier1_dependabot_github_actions")
        elif eco and not all(_any(_ECO[eco], p) for p in paths):
            reasons.append("tier1_dependabot_files")
    kinds = update_types(facts.get("commit_messages"))
    if kinds is None:
        reasons.append("tier1_dependabot_update_type_unknown")
    elif any(k != "patch" for k in kinds):
        reasons.append("tier1_dependabot_not_patch")
    created = facts.get("created_at")
    if not isinstance(created, (int, float)) or isinstance(created, bool) or not isinstance(now, (int, float)):
        reasons.append("tier1_dependabot_cooldown")
    elif now - created < policy.cooldown_hours * 3600:
        reasons.append("tier1_dependabot_cooldown")
    return reasons


def log_line(prefix, pr, head, would_merge, reasons, policy):
    """One audit line per PR evaluated under tier 1."""
    return "%s: tier1 pr=%s head=%s mode=%s would_merge=%s reasons=%s" % (
        prefix,
        pr,
        head or "-",
        "enforce" if policy.enforce else "dry_run",
        "true" if would_merge else "false",
        ",".join(reasons) or "none",
    )
