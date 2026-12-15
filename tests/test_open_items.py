"""Open decision items vs. the PR template's risk-tier boxes, checked tier boxes, and the deduped notice.

The two caller PR templates are used byte for byte. Template B is this repository's own
.github/PULL_REQUEST_TEMPLATE.md; template A differs from it only in the hint comment under the
risk-tier heading. Both are checked against the MD5 digests of the caller repositories' files, so the
fixtures are verbatim without copying owner names into tests/ (see DESENSE-SCAN.txt).
"""

import contextlib
import hashlib
import io
import json
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))
sys.path.insert(0, str(ROOT / "tests"))

import run_gate  # noqa: E402
from review_loop_gate import auto_merge as am  # noqa: E402
from review_loop_gate import body_items, sweep  # noqa: E402
from test_auto_merge import CFG, REPO, FakeGitHub, env, facts, verdict  # noqa: E402

TEMPLATE_B = (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
HINT_B = "<!-- 勾一個。L2／L3 加 needs-"
HINT_A = "<!-- 勾一個。只有 L3 加 needs-"
TAIL_B = "approval；L0／L1 才可加 auto-merge。 -->"
TAIL_A = "approval；L0／L1／一般 L2 才可加 auto-merge。 -->"


def _template_a(b):
    (line,) = [l for l in b.split("\n") if l.startswith(HINT_B)]
    new = HINT_A + line[len(HINT_B):-len(TAIL_B)] + TAIL_A
    return b.replace(line, new)


TEMPLATE_A = _template_a(TEMPLATE_B)
TEMPLATES = {"A": TEMPLATE_A, "B": TEMPLATE_B}
MD5 = {"A": "c455e7cdc9f47d62ef1c2c8e41e8e9e3", "B": "ce0bfe9b00ce215f5a3ae4364bec3bda"}
BOX = re.compile(r"^- \[ \] (L[0-3])：", re.MULTILINE)


def check(template, level):
    """The template with exactly one risk-tier box checked, the way an author fills it in."""
    out, n = re.subn(r"^- \[ \] (%s：)" % level, r"- [x] \1", template, flags=re.MULTILINE)
    assert n == 1, level
    return out


def fill(template, level, extra=""):
    """A filled-in PR body: every section written, one tier checked, optional extra lines."""
    body = check(template, level)
    body = body.replace("## 驗證結果\n", "## 驗證結果\n\npytest: 12 passed, 0 failed\n")
    return body.replace("## 變更摘要\n", "## 變更摘要\n\nFix the cart total. Closes #7\n" + extra)


# The shape of the two field PRs (#426, #425 in the caller): template A, only L2 checked, every
# section filled, prose that names the approver, no other task item. Before this change both
# counted 3 open decision items and were skipped with skip:open_decision_items.
FIELD_BODY = (
    TEMPLATE_A.replace("- [ ] L2：", "- [x] L2：")
    .replace(
        "## 變更摘要\n",
        "## 變更摘要\n\nRefs #420. Adds the members page filter; the export is still open.\n"
        "Owner review: the approver confirmed the scope in the thread.\n",
    )
    .replace("## 驗證結果\n", "## 驗證結果\n\n- npm test: 48 passed, 0 failed\n- lint: clean\n")
    .replace("## 回滾方式\n", "## 回滾方式\n\ngit revert <merge commit>\n")
)


class TemplatesAreVerbatim(unittest.TestCase):
    def test_md5_matches_the_caller_files(self):
        for name, text in TEMPLATES.items():
            self.assertEqual(hashlib.md5(text.encode("utf-8")).hexdigest(), MD5[name], name)

    def test_each_has_the_four_unchecked_tier_boxes(self):
        for name, text in TEMPLATES.items():
            self.assertEqual(BOX.findall(text), ["L0", "L1", "L2", "L3"], name)


class TemplateRegression(unittest.TestCase):
    def test_untouched_template_has_no_open_item(self):
        for name, text in TEMPLATES.items():
            self.assertEqual(am.open_decision_items(text), 0, name)

    def test_one_tier_checked_gives_no_open_item_and_merges(self):
        for name, text in TEMPLATES.items():
            for level in ("L0", "L1", "L2"):
                body = fill(text, level)
                self.assertEqual(am.open_decision_items(body), 0, (name, level))
                v = verdict(facts(body=body))
                self.assertEqual((v["decision"], v["reason"]), ("merge", am.READY), (name, level))
                self.assertEqual(v["tier"], 2, (name, level))  # a checked L0/L1 never lowers default L2

    def test_crlf_template(self):
        for name, text in TEMPLATES.items():
            self.assertEqual(am.open_decision_items(fill(text, "L1").replace("\n", "\r\n")), 0, name)

    def test_field_pr_shape(self):
        self.assertEqual(am.open_decision_items(FIELD_BODY), 0)
        v = verdict(facts(body=FIELD_BODY))
        self.assertEqual((v["decision"], v["reason"], v["tier"]), ("merge", am.READY, 2))
        self.assertEqual(am.plan_open_items_comment(facts(body=FIELD_BODY), v), ("none", None))

    def test_checked_l3_raises_the_tier(self):
        for name, text in TEMPLATES.items():
            v = verdict(facts(body=fill(text, "L3")))
            self.assertEqual((v["decision"], v["tier"]), ("skip", 3), name)
            self.assertEqual(v["reason"], "tier_l3", name)
            self.assertNotIn("open_decision_items", v["reasons"], name)
            self.assertEqual(v["labels"][0][-1], "needs-approval", name)

    def test_real_decision_item_still_counts_and_is_listed(self):
        ask = "- [ ] 請 owner 確認 L3 範圍\n"
        for name, text in TEMPLATES.items():
            body = fill(text, "L2", extra=ask)
            v = verdict(facts(body=body))
            self.assertEqual(v["reason"], "open_decision_items", name)
            self.assertEqual(v["open_items"], 1, name)
            (item,) = v["open_item_list"]
            self.assertEqual(item["text"], ask[6:-1], name)
            self.assertEqual(body.split("\n")[item["line"] - 1], ask[:-1], name)
            action, notice = am.plan_open_items_comment(facts(body=body), v)
            self.assertEqual(action, "write", name)
            self.assertIn("line %d: " % item["line"], notice)
            self.assertIn(ask[6:-1], notice)


class TierOptionRule(unittest.TestCase):
    def test_option_text_forms(self):
        for text in ("L0：只動文件", "L3: deploy", "l2 shared", "L1", "**L3**: x", "`L2` x", "L3（x）", "L3-x"):
            self.assertIsNotNone(body_items.tier_option(text), text)
        for text in ("請 owner 確認 L3", "L30", "L3x", "L4: no", "Level 3", "xL3", "L_3", "L3_x"):
            self.assertIsNone(body_items.tier_option(text), text)

    def test_group_forms(self):
        cases = {
            "- [ ] L0: a\n- [ ] L1: b\n- [x] L2: c\n- [ ] L3: d": 0,
            "- [ ] L0：a\n- [ ] l1 b\n- [x] L2\n- [ ] L3": 0,
            "* [ ] L0: a\n* [x] L1: b": 0,
            "1. [ ] L0: a\n2. [x] L3: b": 0,
            "> - [ ] L0: a\n> - [x] L1: b": 0,
            "- [ ] L0: a\n\n- [x] L1: b": 0,  # loose list: blank lines keep the group
            "- [ ] L0: a\n- [ ] L1: b": 0,  # nothing checked yet: still the template choice
        }
        for body, n in cases.items():
            self.assertEqual(am.open_decision_items(body), n, body)

    def test_conservative_edges(self):
        cases = {
            "- [ ] L3 scope to be decided": 1,  # a lone tier-looking item is not a choice
            "- [ ] L0: a\ntext\n- [ ] L1: b": 2,  # separated by prose: two lone items
            "- [ ] L0: a\n- [ ] L3: b\n- [ ] L3 scope to be decided": 3,  # repeated level: no group
            "- [ ] L0: a\n- [x] L1: b\n- [ ] owner to confirm": 1,  # real item inside a group counts
            "- [ ] please confirm L3\n- [x] L2: b": 1,
            "- [ ] L0: a\n- [ ] L0: b": 2,
        }
        for body, n in cases.items():
            self.assertEqual(am.open_decision_items(body), n, body)

    def test_comments_and_code_still_ignored_and_lines_kept(self):
        body = "<!--\n- [ ] hint\n-->\n```\n- [ ] code\n```\n- [ ] real"
        self.assertEqual(body_items.open_items(body), [{"line": 7, "text": "real"}])

    def test_checked_tiers(self):
        self.assertEqual(body_items.checked_tiers("- [x] L3: d\n- [X] l1\n- [ ] L2"), [3, 1])
        self.assertEqual(body_items.checked_tiers("<!-- - [x] L3 -->\n```\n- [x] L3\n```"), [])
        self.assertEqual(body_items.checked_tiers("- [x] please confirm L3"), [])
        self.assertEqual(body_items.checked_tiers(None), [])


class CheckedTierMerge(unittest.TestCase):
    def test_highest_checked_wins_and_lower_never_lowers(self):
        self.assertEqual(verdict(facts(body="- [x] L1: a\n- [x] L3: b"))["tier"], 3)
        self.assertEqual(verdict(facts(body="- [x] L0: a", labels=["risk:L1"]))["tier"], 1)
        self.assertEqual(verdict(facts(body="- [x] L2: a", labels=["risk:L1"]))["tier"], 2)
        self.assertEqual(verdict(facts(body="- [x] L0: a", files=["migrations/1.sql"]))["tier"], 3)

    def test_with_allowlists(self):
        cfg = am.Config(default_tier="L3", l0_paths="docs/", l1_paths="tests/", l2_paths="src/")
        self.assertEqual(verdict(facts(files=["docs/a.md"], body="- [x] L0: a"), cfg)["tier"], 0)
        self.assertEqual(verdict(facts(files=["docs/a.md"], body="- [x] L3: a"), cfg)["tier"], 3)
        self.assertEqual(verdict(facts(files=["src/a.py"], body="- [x] L1: a"), cfg)["tier"], 2)

    def test_sweep_shares_the_rule(self):
        self.assertEqual(sweep.tier_of({"body": "- [x] L3: a", "labels": ["risk:L1"]}, 2), 3)
        self.assertEqual(sweep.tier_of({"body": "- [x] L0: a"}, 2), 2)


class NoticePlan(unittest.TestCase):
    BODY = "- [ ] pick a cache size\n- [x] L1: low\n- [ ] L0: docs"

    def bot(self, body):
        return {"actor": "github-actions[bot]", "actor_type": "Bot", "body": body}

    def test_first_time_writes(self):
        f = facts(body=self.BODY)
        action, notice = am.plan_open_items_comment(f, verdict(f))
        self.assertEqual(action, "write")
        self.assertTrue(notice.startswith(am.OPEN_ITEMS_PREFIX))
        self.assertIn("1. line 1: pick a cache size", notice)
        self.assertNotIn("L0: docs", notice)

    def test_same_items_are_not_written_again(self):
        f = facts(body=self.BODY)
        _, notice = am.plan_open_items_comment(f, verdict(f))
        f["comments"].append(self.bot(notice))
        self.assertEqual(am.plan_open_items_comment(f, verdict(f)), ("same", None))

    def test_changed_items_write_again(self):
        f = facts(body=self.BODY)
        _, notice = am.plan_open_items_comment(f, verdict(f))
        g = facts(body=self.BODY + "\n- [ ] and the TTL", comments=f["comments"] + [self.bot(notice)])
        action, new = am.plan_open_items_comment(g, verdict(g))
        self.assertEqual(action, "write")
        self.assertNotEqual(am.open_items_marker(new), am.open_items_marker(notice))

    def test_a_person_cannot_suppress_it(self):
        f = facts(body=self.BODY)
        _, notice = am.plan_open_items_comment(f, verdict(f))
        f["comments"].append({"actor": "mallory", "actor_type": "User", "body": notice})
        self.assertEqual(am.plan_open_items_comment(f, verdict(f))[0], "write")

    def test_no_items_no_notice(self):
        f = facts(body="- [x] done")
        self.assertEqual(am.plan_open_items_comment(f, verdict(f)), ("none", None))

    def test_mentions_and_html_are_neutralised(self):
        notice = am.open_items_comment([{"line": 3, "text": "ask @alice <b>now</b> " + "x" * 400}])
        self.assertNotIn("@alice", notice)
        self.assertNotIn("<b>", notice)
        self.assertLess(max(len(l) for l in notice.split("\n")), 400)


class NoticeEndToEnd(unittest.TestCase):
    ASK = "- [ ] owner to confirm the scope"

    def setUp(self):
        self.gh = FakeGitHub()
        self.gh.patches = []
        self.next_id = 100
        orig = self.gh.__call__

        def http(method, url, headers, body=None):
            path = url.split("api.github.com", 1)[1].split("?")[0]
            m = re.match(r"\A/repos/%s/issues/([0-9]+)/comments\Z" % re.escape(REPO), path)
            if method == "POST" and m:
                if ("POST", path) in self.gh.fail:
                    return self.gh.fail[("POST", path)], b""
                self.gh.posts.append(("comment", int(m.group(1)), json.loads(body)))
                self.next_id += 1
                self.stored.append({"id": self.next_id, "user": {"login": "github-actions[bot]", "type": "Bot"},
                                    "body": json.loads(body)["body"]})
                return 201, b"{}"
            m = re.match(r"\A/repos/%s/issues/comments/([0-9]+)\Z" % re.escape(REPO), path)
            if method == "PATCH" and m:
                cid, text = int(m.group(1)), json.loads(body)["body"]
                self.gh.patches.append((cid, text))
                for c in self.stored:
                    if c.get("id") == cid:
                        c["body"] = text
                return 200, b"{}"
            return orig(method, url, headers, body)

        self.http = http

    def add(self, body, **kw):
        self.gh.add_pr(1, ["src/a.py"], body=body, **kw)
        self.stored = self.gh.routes["/repos/%s/issues/1/comments" % REPO]

    def run_it(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run_gate.main(["auto-merge"], env=env(**kw), http=self.http)
        self.out = out.getvalue()
        return rc

    def notices(self):
        return [c for c in self.stored if am.open_items_marker(c.get("body"))]

    def test_template_pr_merges_without_a_notice(self):
        self.add(fill(TEMPLATE_A, "L2"))
        self.assertEqual(self.run_it(), 0)
        self.assertIn("result=merged", self.out)
        self.assertEqual(self.notices(), [])

    def test_one_notice_then_dedupe_then_edit_in_place(self):
        self.add(fill(TEMPLATE_B, "L1", extra=self.ASK + "\n"))
        self.assertEqual(self.run_it(), 0)
        self.assertIn("result=skip:open_decision_items", self.out)
        self.assertIn("open-items comment posted (1 item(s))", self.out)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.gh.puts, [])

        self.assertEqual(self.run_it(), 0)  # same items: nothing written
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.gh.patches, [])
        self.assertIn("open-items comment unchanged", self.out)

        pr = self.gh.routes["/repos/%s/pulls/1" % REPO]
        pr["body"] = fill(TEMPLATE_B, "L1", extra=self.ASK + "\n- [ ] and the rollout date\n")
        self.assertEqual(self.run_it(), 0)
        (notice,) = self.notices()
        self.assertEqual(len(self.gh.patches), 1)
        self.assertIn("rollout date", notice["body"])
        self.assertIn("open-items comment updated (2 item(s))", self.out)

        pr["body"] = fill(TEMPLATE_B, "L1")  # cleared: no new comment, and the PR merges
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(len(self.gh.patches), 1)
        self.assertIn("result=merged", self.out)

    def test_dry_run_writes_nothing(self):
        self.add(self.ASK)
        self.assertEqual(self.run_it(REVIEW_LOOP_DRY_RUN="true"), 0)
        self.assertEqual(self.notices(), [])
        self.assertIn("would be written (dry run)", self.out)

    def test_comment_failure_is_a_warning_only(self):
        self.add(self.ASK)
        self.gh.fail[("POST", "/repos/%s/issues/1/comments" % REPO)] = 403
        self.assertEqual(self.run_it(), 0)
        self.assertIn("result=skip:open_decision_items", self.out)
        self.assertIn("warning: pr=1 open-items comment not written (403); verdict unchanged", self.out)
        self.assertIn("label_warnings=0", self.out)
        self.assertIn("notice_warnings=1", self.out)

    def test_l3_by_checked_box_end_to_end(self):
        self.add(fill(TEMPLATE_A, "L3"))
        self.assertEqual(self.run_it(), 0)
        self.assertIn("tier=L3", self.out)
        self.assertIn("result=skip:tier_l3", self.out)
        self.assertEqual(self.gh.labels_on(1), ["needs-approval"])
        self.assertEqual(self.notices(), [])


if __name__ == "__main__":
    unittest.main()
