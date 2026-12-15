"""Task-list items in a PR body: open decision items and risk-tier option boxes. Pure, no I/O.

HTML comments and fenced code blocks are ignored (blanked, so line numbers stay those of the body).

A task item is a list line with a box: "- [ ] text", "* [x] text", "1. [X] text", optionally quoted
with ">". Its text must not be empty.

Risk-tier option box: an item whose text starts with L0..L3 (any case, optionally wrapped in ** __ or
a backtick) followed by anything that is not a letter, digit or "_": "L0<full-width colon>docs only",
"L3: deploy", "l2 shared scripts", "**L1**", "L3". "please confirm the L3 scope" is not one (it does not
start with the level), nor is "L30" or "L3x".

Open decision items are the unchecked items, except the unchecked tier options of a "tier option
group": a run of task items with only blank lines between them that holds at least two tier
options with pairwise different levels. That is the PR template's four mutually exclusive boxes
(under its risk-tier heading),
of which the author checks one. The rules are conservative on purpose:
  - a lone unchecked "- [ ] L3 ..." (no group) still counts;
  - a run whose tier options repeat a level ("- [ ] L3: deploy" next to "- [ ] L3 scope to be decided")
    excludes nothing: every unchecked item in it counts;
  - ordinary items inside a group ("- [ ] owner to confirm") always count.

Checked tier options ("- [x] L3 ...") are tier claims; sweep.tier_of lets them raise the tier only.
"""

import re

_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[^\n]*$", re.DOTALL | re.MULTILINE)
_ITEM_RE = re.compile(r"\A[ \t>]*(?:[-*+]|[0-9]+[.)])[ \t]+\[([ xX])\][ \t]+(\S.*?)[ \t]*\Z")
_TIER_RE = re.compile(r"\A(?:\*\*|__|`)?L([0-3])(?![0-9A-Za-z_])", re.IGNORECASE)


def _blank(match):
    return "\n" * match.group(0).count("\n")


def visible_lines(body):
    """The body's lines with HTML comments and fenced code blanked; [] when body is not a string."""
    if not isinstance(body, str):
        return []
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    text = _FENCE_RE.sub(_blank, _COMMENT_RE.sub(_blank, text))
    return text.split("\n")


def tier_option(text):
    """The level 0..3 when an item's text is a risk-tier option, else None."""
    m = _TIER_RE.match(text) if isinstance(text, str) else None
    return int(m.group(1)) if m else None


def task_items(body):
    """[{"line": 1-based line number, "checked": bool, "text": str, "tier": 0..3 or None}]"""
    out = []
    for n, line in enumerate(visible_lines(body), 1):
        m = _ITEM_RE.match(line)
        if m:
            text = m.group(2)
            out.append({"line": n, "checked": m.group(1) != " ", "text": text, "tier": tier_option(text)})
    return out


def _runs(items, lines):
    """Items grouped into runs: consecutive item lines with only blank lines between them."""
    runs = []
    for item in items:
        if runs:
            prev = runs[-1][-1]["line"]
            if all(not lines[i].strip() for i in range(prev, item["line"] - 1)):
                runs[-1].append(item)
                continue
        runs.append([item])
    return runs


def tier_option_lines(body):
    """Line numbers of the tier options that sit in a tier option group (see the module doc)."""
    lines = visible_lines(body)
    out = set()
    for run in _runs(task_items(body), lines):
        options = [i for i in run if i["tier"] is not None]
        levels = [i["tier"] for i in options]
        if len(options) >= 2 and len(set(levels)) == len(levels):
            out.update(i["line"] for i in options)
    return out


def open_items(body):
    """[{"line", "text"}]: unchecked items that are not grouped tier options, in body order."""
    grouped = tier_option_lines(body)
    return [
        {"line": i["line"], "text": i["text"]}
        for i in task_items(body)
        if not i["checked"] and i["line"] not in grouped
    ]


def checked_tiers(body):
    """Levels of every checked tier option ("- [x] L3 ..."), grouped or not."""
    return [i["tier"] for i in task_items(body) if i["checked"] and i["tier"] is not None]
