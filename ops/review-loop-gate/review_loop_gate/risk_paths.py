"""Path rules: which changed files make a PR L3 and which add the infra label. Pure, no network.

The rules live in one data file, path_rules.json, next to this module. A caller adds rules with the
l3_paths / infra_paths inputs (extend only: a caller can never remove or weaken a shipped rule).

Pattern syntax (paths are repository-relative with "/", matched without regard to case, so a
differently cased directory never escapes a rule):
  - "*" matches within one path segment, "?" one character, "**" any number of whole directories.
  - A pattern with no "/" (other than a trailing one) matches at any depth: "*.tf", "Dockerfile".
  - A pattern that ends in "/" matches everything below that directory: ".github/workflows/".
  - Any other pattern is anchored at the repository root: ".github/labeler.yml".
  - "[", "]", "{", "}", "\\", "..", a leading "/" and control characters are refused (ConfigError).

A renamed file counts under both its new and its previous name, so moving a migration out of
migrations/ is still L3.

Allowlists (l0_paths / l1_paths / l2_paths, auto-merge only): when a caller sets any of them, every
changed path gets the highest tier among the lists it matches, a path on none of them is L3, and the
PR's path tier is the highest over all of its paths. Empty lists leave the tier rules unchanged.
"""

import json
import os
import re

RULES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "path_rules.json")
SCHEMA = "review-loop-path-rules.v1"
TIER_L3 = "L3"
CALLER_L3 = "caller_l3"
CALLER_INFRA = "caller_infra"
MAX_PATTERN = 200
MAX_EXTRA = 100
_BAD = re.compile(r"[\[\]{}\\\x00-\x1f\x7f]")


class ConfigError(ValueError):
    pass


def compile_pattern(pattern):
    """A compiled regex for one pattern, or ConfigError."""
    if not isinstance(pattern, str):
        raise ConfigError("path pattern must be a string")
    p = pattern.strip()
    if not p or len(p) > MAX_PATTERN or _BAD.search(p) or p.startswith("/") or ".." in p.split("/"):
        raise ConfigError("bad path pattern %r" % (pattern,))
    if p.strip("/*") == "":
        raise ConfigError("path pattern %r matches every file" % (pattern,))
    under = p.endswith("/")
    body = p.rstrip("/")
    if "/" not in body:
        body = "**/" + body
    if under:
        body += "/**"
    out, i = [], 0
    while i < len(body):
        if body.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif body.startswith("**", i):
            out.append(".*")
            i += 2
        elif body[i] == "*":
            out.append("[^/]*")
            i += 1
        elif body[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(body[i]))
            i += 1
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


class Rule(object):
    def __init__(self, rule_id, tier, infra, paths, why=""):
        if not isinstance(rule_id, str) or not re.match(r"\A[a-z][a-z0-9_]{0,39}\Z", rule_id):
            raise ConfigError("bad rule id %r" % (rule_id,))
        if tier not in (TIER_L3, None):
            raise ConfigError("rule %s: tier must be L3 or null" % rule_id)
        if not isinstance(infra, bool):
            raise ConfigError("rule %s: infra must be true or false" % rule_id)
        if not isinstance(paths, list) or not paths:
            raise ConfigError("rule %s: paths must be a non-empty list" % rule_id)
        if tier is None and not infra:
            raise ConfigError("rule %s: a rule must set tier L3 or infra" % rule_id)
        self.id, self.tier, self.infra, self.why = rule_id, tier, infra, why
        self.paths = [p.strip() for p in paths]
        self._compiled = [compile_pattern(p) for p in paths]

    def match(self, path):
        """The first pattern that matches path, or None."""
        for pattern, rx in zip(self.paths, self._compiled):
            if rx.fullmatch(path):
                return pattern
        return None


def load_rules(text=None):
    """The shipped rules (or the rules in `text`, a JSON document of the same schema)."""
    if text is None:
        with open(RULES_FILE, encoding="utf-8") as fh:
            text = fh.read()
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("path rules are not valid JSON") from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("rules"), list):
        raise ConfigError("path rules: wrong schema")
    rules, seen = [], set()
    for raw in data["rules"]:
        if not isinstance(raw, dict):
            raise ConfigError("path rules: a rule is not an object")
        rule = Rule(raw.get("id"), raw.get("tier"), raw.get("infra"), raw.get("paths"), raw.get("why") or "")
        if rule.id in seen or rule.id in (CALLER_L3, CALLER_INFRA):
            raise ConfigError("path rules: duplicate or reserved id %s" % rule.id)
        seen.add(rule.id)
        rules.append(rule)
    return rules


def split_patterns(value):
    """Caller patterns: comma or newline separated; empty parts dropped."""
    parts = [p.strip() for p in re.split(r"[,\n]", value or "")]
    parts = [p for p in parts if p]
    if len(parts) > MAX_EXTRA:
        raise ConfigError("too many caller path patterns")
    return parts


def ruleset(l3_paths="", infra_paths="", base=None):
    """The shipped rules plus the caller's extra L3 and infra patterns."""
    rules = list(load_rules() if base is None else base)
    extra_l3 = split_patterns(l3_paths)
    extra_infra = split_patterns(infra_paths)
    if extra_l3:
        rules.append(Rule(CALLER_L3, TIER_L3, False, extra_l3, "caller red line"))
    if extra_infra:
        rules.append(Rule(CALLER_INFRA, None, True, extra_infra, "caller infra path"))
    return rules


class Allowlist(object):
    """The caller's l0/l1/l2 path lists. Falsy when every list is empty (the allowlist is off)."""

    def __init__(self, l0_paths="", l1_paths="", l2_paths=""):
        self.lists = []
        for level, value in ((0, l0_paths), (1, l1_paths), (2, l2_paths)):
            patterns = split_patterns(value)
            if patterns:
                self.lists.append((level, patterns, [compile_pattern(p) for p in patterns]))

    def __bool__(self):
        return bool(self.lists)

    def path_tier(self, path):
        """The highest tier among the lists that match path; 3 when none does."""
        levels = [level for level, _p, compiled in self.lists if any(rx.fullmatch(path) for rx in compiled)]
        return max(levels) if levels else 3

    def classify(self, paths):
        """{"tier": highest path tier, or None without paths, "unlisted": [paths on no list]}"""
        tiers, unlisted = [], []
        for path in paths or []:
            if not isinstance(path, str) or not path:
                continue
            t = self.path_tier(path)
            tiers.append(t)
            if t == 3 and path not in unlisted:
                unlisted.append(path)
        return {"tier": max(tiers) if tiers else None, "unlisted": unlisted}


def allowlist(l0_paths="", l1_paths="", l2_paths=""):
    return Allowlist(l0_paths, l1_paths, l2_paths)


_DEFAULT = []


def default_rules():
    if not _DEFAULT:
        _DEFAULT.extend(load_rules())
    return list(_DEFAULT)


def changed_paths(facts):
    """Every path a PR touches: new names plus the previous names of renamed files."""
    out = []
    for key in ("files", "previous_files"):
        for path in facts.get(key) or []:
            if isinstance(path, str) and path and path not in out:
                out.append(path)
    return out


def classify(paths, rules=None):
    """{"l3": bool, "infra": bool, "hits": [{"rule", "tier", "infra", "path", "pattern"}]}

    Every rule is checked against every path; a path can hit several rules.
    """
    rules = default_rules() if rules is None else rules
    hits = []
    for path in paths or []:
        if not isinstance(path, str) or not path:
            continue
        for rule in rules:
            pattern = rule.match(path)
            if pattern is not None:
                hits.append({"rule": rule.id, "tier": rule.tier, "infra": rule.infra, "path": path, "pattern": pattern})
    return {
        "l3": any(h["tier"] == TIER_L3 for h in hits),
        "infra": any(h["infra"] for h in hits),
        "hits": hits,
    }


def summarize(hits, limit=10):
    """'rule: path' lines, one per rule (its first path), for logs and the merge summary."""
    seen, out = set(), []
    for h in hits:
        if h["rule"] not in seen:
            seen.add(h["rule"])
            out.append("%s%s: %s" % (h["rule"], " (L3)" if h["tier"] == TIER_L3 else "", h["path"]))
    return out[:limit]
