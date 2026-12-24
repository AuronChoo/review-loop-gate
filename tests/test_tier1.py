"""Tier-1 auto-merge: the narrow first-stage allowlist, its sensitive list, Dependabot rules and dry-run.

The three boundary cases the owner asked for are TestBoundaryCases (pure) and the EndToEnd* classes
(through run_gate, against a fake GitHub)."""

import contextlib
import io
import os
import pathlib
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))
sys.path.insert(0, str(ROOT / "tests"))

import run_gate  # noqa: E402
import test_auto_merge as tam  # noqa: E402
import test_dependabot_merge as tdm  # noqa: E402
from review_loop_gate import auto_merge as am  # noqa: E402
from review_loop_gate import dependabot_merge as dm  # noqa: E402
from review_loop_gate import tier1  # noqa: E402

NOW = 2_000_000_000
PATCH_OK = "@@ -0,0 +1,3 @@\n+def test_total():\n+    assert total([1, 2]) == 3\n+"
PATCH_SKIP = "\n".join(["@@ -0,0 +1,3 @@", "+" + "@pytest.mark.skip(reason='flaky')", "+def test_total():", "+    assert 1"])
PATCH_DOC = "@@ -0,0 +1 @@\n+# Review notes"


def meta(path, status="added", patch=PATCH_DOC, previous=None):
    return {"path": path, "status": status, "previous": previous, "patch": patch}


def facts(file_meta, **kw):
    f = tam.facts(
        files=[m["path"] for m in file_meta],
        previous_files=[m["previous"] for m in file_meta if m.get("previous")],
        file_meta=file_meta,
    )
    f.update(kw)
    return f


CFG = am.Config(tier1_classes="docs,tests")
COMMUNITY = am.Config(tier1_classes="docs,tests")


def verdict(f, cfg=CFG):
    return am.evaluate(f, cfg)


def bot_facts(**kw):
    f = tdm.facts(
        head_ref="dependabot/npm_and_yarn/lodash-4.17.21",
        files=["package.json", "package-lock.json"],
        previous_files=[],
        commit_messages=[
            "Bump lodash from 4.17.20 to 4.17.21\n\n---\nupdated-dependencies:\n- dependency-name: lodash\n"
            "  dependency-version: 4.17.21\n  dependency-type: direct:production\n"
            "  update-type: version-update:semver-patch\n...\n\nSigned-off-by: dependabot[bot]"
        ],
        created_at=NOW - 100 * 3600,
    )
    f.update(kw)
    return f


BOT_POLICY = tier1.Policy("dependabot")


def bot_verdict(f, policy=BOT_POLICY, now=NOW):
    return dm.evaluate(f, policy=policy, now=now)


class TestBoundaryCases(unittest.TestCase):
    """The owner's three required boundary cases."""

    def test_docs_reviews_mixed_with_agents_md_never_merges(self):
        v = verdict(facts([meta("docs/reviews/2026-12-15.md"), meta("docs/reviews/AGENTS.md", status="modified")]))
        self.assertEqual(v["decision"], "skip")
        self.assertIn("tier1_doc_excluded", v["reasons"])
        self.assertEqual(v["tier"], 3)
        # AGENTS.md / SKILL.md anywhere, any case
        for path in ("AGENTS.md", "src/agents.md", "docs/reviews/x/Skill.MD"):
            v = verdict(facts([meta("docs/reviews/a.md"), meta(path, status="modified")]))
            self.assertEqual(v["decision"], "skip", path)
            self.assertIn("tier1_doc_excluded", v["reasons"], path)

    def test_dependabot_github_actions_never_merges(self):
        v = bot_verdict(bot_facts(head_ref="dependabot/github_actions/actions/checkout-4.2.3",
                                  files=[".github/workflows/ci.yml"]))
        self.assertEqual(v["decision"], "skip")
        self.assertIn("tier1_dependabot_github_actions", v["reasons"])
        # a workflow file on an npm branch is still the github-actions case
        v = bot_verdict(bot_facts(files=["package.json", ".github/workflows/ci.yml"]))
        self.assertIn("tier1_dependabot_github_actions", v["reasons"])

    def test_added_test_with_skip_marker_never_merges(self):
        v = verdict(facts([meta("tests/test_total.py", patch=PATCH_SKIP)]))
        self.assertEqual(v["decision"], "skip")
        self.assertIn("tier1_test_skip_marker", v["reasons"])


class Docs(unittest.TestCase):
    def test_docs_reviews_only_merges(self):
        v = verdict(facts([meta("docs/reviews/2026-12-15.md"), meta("docs/reviews/q4/notes.md", status="modified")]))
        self.assertEqual((v["decision"], v["tier"], v["tier1"]), ("merge", 0, []))

    def test_other_docs_are_not_tier1(self):
        for path in ("docs/guide.md", "README.md", "docs/reviewsx/a.md", "x/docs/reviews/a.md"):
            v = verdict(facts([meta(path)]))
            self.assertEqual(v["decision"], "skip", path)
            self.assertIn("tier1_path_not_allowed", v["reasons"], path)

    def test_removed_or_renamed_review_doc_is_not_tier1(self):
        self.assertIn("tier1_doc_status", verdict(facts([meta("docs/reviews/a.md", status="removed")]))["reasons"])
        moved = meta("docs/reviews/b.md", status="renamed", previous="docs/reviews/a.md")
        self.assertIn("tier1_doc_status", verdict(facts([moved]))["reasons"])
        out_of = meta("docs/reviews/b.md", status="renamed", previous="src/a.md")
        self.assertIn("tier1_path_not_allowed", verdict(facts([out_of]))["reasons"])

    def test_docs_class_off_means_not_allowed(self):
        cfg = am.Config(tier1_classes="tests")
        self.assertIn("tier1_path_not_allowed", verdict(facts([meta("docs/reviews/a.md")]), cfg)["reasons"])


class Tests(unittest.TestCase):
    def test_added_test_merges_as_l1(self):
        for path in ("tests/test_total.py", "src/__tests__/total.test.ts", "pkg/total_test.go", "web/total.spec.js"):
            v = verdict(facts([meta(path, patch=PATCH_OK)]))
            self.assertEqual((v["decision"], v["tier"]), ("merge", 1), path)

    def test_modified_removed_renamed_tests_are_not_tier1(self):
        for m in (
            meta("tests/test_total.py", status="modified", patch=PATCH_OK),
            meta("tests/test_total.py", status="removed", patch=None),
            meta("tests/test_new.py", status="renamed", patch=PATCH_OK, previous="tests/test_old.py"),
        ):
            v = verdict(facts([m]))
            self.assertEqual(v["decision"], "skip", m)
            self.assertIn("tier1_test_not_added", v["reasons"], m)

    def test_unknown_patch_is_not_tier1(self):
        self.assertIn("tier1_test_patch_unknown", verdict(facts([meta("tests/t.py", patch=None)]))["reasons"])

    def test_skip_markers(self):
        hits = [
            "it.skip('x', () => {})", "describe.only('x', () => {})", "test.todo('later')", "xit('x', fn)",
            "fdescribe('x', fn)", "@pytest.mark.xfail", "pytest.skip('no')", "@unittest.skip('no')",
            "self.skipTest('no')", "t.Skip(\"later\")", "@Disabled", "#[ignore]", "test.skipIf(cond)('x', fn)",
            "@pytest.mark.skipif(True, reason='x')", "it.only(`x`, fn)",
            "test.only.each([1, 2])('x %i', fn)", "describe.skip.each([1])('x', fn)",
            "pytest.param(1, marks=pytest.mark.xfail(reason='x'))", "pytest.param(2, marks=[pytest.mark.skip])",
            "test('disabled', { skip: true }, () => {})", "test('later', { todo: 'not yet' }, fn)",
            "it('x', { only: true }, fn)", "test('x', {skip:1}, fn)",
        ]
        for line in hits:
            self.assertEqual(len(tier1.skip_markers("+" + line)), 1, line)
        for line in ("assert skipped == 0", "model.fit(x)", "const only = 1", "def test_skip_list_is_empty():",
                     "test('x', { skip: false }, fn)"):
            self.assertEqual(tier1.skip_markers("+" + line), [], line)
        # removed lines and file headers do not count
        self.assertEqual(tier1.skip_markers("-it.skip('x')\n+++ b/it.skip\n context"), [])

    def test_mixed_docs_and_new_tests_merge(self):
        v = verdict(facts([meta("docs/reviews/a.md"), meta("tests/test_a.py", patch=PATCH_OK)]))
        self.assertEqual((v["decision"], v["tier"]), ("merge", 1))


class SensitiveAndRules(unittest.TestCase):
    def test_sensitive_list_holds_any_class(self):
        for path in (".env.example", "tests/config/test_x.py", "tests/schema/test_x.py", "tests/app.config.test.js",
                     "scripts/ci/test_run.py", "infra/tests/test_x.py", ".claude/tests/test_x.py", "docs/reviews/CODEOWNERS",
                     "tests/schemas/test_a.py"):
            v = verdict(facts([meta(path, patch=PATCH_OK)]))
            self.assertEqual(v["decision"], "skip", path)
            self.assertIn("tier1_sensitive_path", v["reasons"], path)

    def test_renamed_from_a_sensitive_path_is_held(self):
        m = meta("docs/reviews/a.md", status="renamed", previous="config/a.md")
        self.assertIn("tier1_sensitive_path", verdict(facts([m]))["reasons"])

    def test_any_other_file_holds(self):
        v = verdict(facts([meta("docs/reviews/a.md"), meta("src/cart.py", status="modified")]))
        self.assertEqual(v["decision"], "skip")
        self.assertIn("tier1_path_not_allowed", v["reasons"])

    def test_labels_only_raise(self):
        f = facts([meta("docs/reviews/a.md")], labels=["risk:L0"])
        self.assertEqual(verdict(f)["tier"], 0)
        f = facts([meta("src/cart.py", status="modified")], labels=["risk:L0"])
        self.assertEqual(verdict(f)["tier"], 3)
        f = facts([meta("docs/reviews/a.md")], labels=["risk:L3"])
        self.assertEqual(verdict(f)["reason"], "tier_l3")

    def test_merge_l3_does_not_widen_tier1(self):
        cfg = am.Config(tier1_classes="docs,tests", merge_l3=True)
        v = verdict(facts([meta("docs/reviews/a.md"), meta("src/cart.py", status="modified")]), cfg)
        self.assertEqual(v["decision"], "skip")
        self.assertIn("tier1_path_not_allowed", v["reasons"])
        v = verdict(facts([meta("tests/test_a.py", patch=PATCH_SKIP)]), cfg)
        self.assertIn("tier1_test_skip_marker", v["reasons"])

    def test_unknown_file_meta_holds(self):
        f = facts([meta("docs/reviews/a.md")])
        del f["file_meta"]
        v = verdict(f)
        self.assertEqual(v["decision"], "skip")
        self.assertIn("tier1_files_unknown", v["reasons"])

    def test_older_conditions_still_apply(self):
        f = facts([meta("docs/reviews/a.md")], ci="red", p1_open=1)
        reasons = verdict(f)["reasons"]
        self.assertIn("ci_red", reasons)
        self.assertIn("unresolved_p1", reasons)

    def test_off_changes_nothing(self):
        f = facts([meta("src/cart.py", status="modified")])
        self.assertEqual(am.evaluate(f, am.Config())["decision"], "merge")
        self.assertIsNone(am.evaluate(f, am.Config())["tier1"])

    def test_config_errors(self):
        for kw in (dict(tier1_classes="docs,code"), dict(tier1_classes="dependabot"),
                   dict(tier1_classes="docs", l0_paths="docs/")):
            with self.assertRaises(am.ConfigError, msg=kw):
                am.Config(**kw)
        for bad in ("-1", "x", "721"):
            with self.assertRaises(tier1.ConfigError):
                tier1.Policy("dependabot", cooldown_hours=bad)
        self.assertEqual(tier1.Policy("dependabot").cooldown_hours, 72)
        self.assertEqual(tier1.Policy("dependabot", cooldown_hours="0").cooldown_hours, 0)


class DependabotRules(unittest.TestCase):
    def test_npm_patch_after_cooldown_merges(self):
        v = bot_verdict(bot_facts())
        self.assertEqual((v["decision"], v["tier1"]), ("merge", []))

    def test_pip_patch_merges(self):
        f = bot_facts(head_ref="dependabot/pip/requests-2.32.4", files=["requirements.txt", "requirements-dev.in"])
        self.assertEqual(bot_verdict(f)["decision"], "merge")

    def test_minor_or_major_or_mixed_group_is_held(self):
        for kinds in (["minor"], ["major"], ["patch", "minor"]):
            msgs = ["Bump group\n" + "".join("- dependency-name: d%d\n  update-type: version-update:semver-%s\n" % (i, k)
                                              for i, k in enumerate(kinds))]
            v = bot_verdict(bot_facts(commit_messages=msgs))
            self.assertIn("tier1_dependabot_not_patch", v["reasons"], kinds)

    def test_group_with_an_entry_missing_its_update_type_is_held(self):
        msg = ("Bump the deps group\n\n---\nupdated-dependencies:\n"
               "- dependency-name: a\n  update-type: version-update:semver-patch\n"
               "- dependency-name: b\n  dependency-type: direct:production\n...\n")
        self.assertIn("tier1_dependabot_update_type_unknown", bot_verdict(bot_facts(commit_messages=[msg]))["reasons"])
        two = msg.replace("dependency-type: direct:production", "update-type: version-update:semver-patch")
        self.assertEqual(bot_verdict(bot_facts(commit_messages=[two]))["decision"], "merge")

    def test_missing_update_type_is_held(self):
        for msgs in (["Bump lodash from 4.17.20 to 4.17.21"], [None], None, []):
            self.assertIn("tier1_dependabot_update_type_unknown", bot_verdict(bot_facts(commit_messages=msgs))["reasons"])

    def test_cooldown(self):
        self.assertIn("tier1_dependabot_cooldown", bot_verdict(bot_facts(created_at=NOW - 71 * 3600))["reasons"])
        self.assertEqual(bot_verdict(bot_facts(created_at=NOW - 72 * 3600))["decision"], "merge")
        self.assertIn("tier1_dependabot_cooldown", bot_verdict(bot_facts(created_at=None))["reasons"])
        short = tier1.Policy("dependabot", cooldown_hours="24")
        self.assertEqual(bot_verdict(bot_facts(created_at=NOW - 25 * 3600), policy=short)["decision"], "merge")

    def test_other_ecosystems_and_files_are_held(self):
        for ref in ("dependabot/docker/python-3.13", "dependabot/bundler/rails-7.2.1", "feature/x", None):
            self.assertIn("tier1_dependabot_ecosystem", bot_verdict(bot_facts(head_ref=ref))["reasons"], ref)
        v = bot_verdict(bot_facts(files=["package.json", "src/index.js"]))
        self.assertIn("tier1_dependabot_files", v["reasons"])
        v = bot_verdict(bot_facts(head_ref="dependabot/pip/x-1.0.1", files=["package.json"]))
        self.assertIn("tier1_dependabot_files", v["reasons"])

    def test_sensitive_path_on_a_dependabot_pr_is_held(self):
        v = bot_verdict(bot_facts(files=["infra/package.json"]))
        self.assertIn("tier1_sensitive_path", v["reasons"])

    def test_shipped_l3_paths_hold_a_dependabot_pr(self):
        for path in ("auth/package.json", "production/package.json", "services/billing/package-lock.json"):
            v = bot_verdict(bot_facts(files=[path]))
            self.assertEqual(v["decision"], "skip", path)
            self.assertIn("tier1_l3_path", v["reasons"], path)

    def test_class_off_holds(self):
        f = bot_facts()
        self.assertIn("tier1_dependabot_off", dm.evaluate(f, policy=tier1.Policy("docs"), now=NOW)["reasons"])

    def test_off_changes_nothing(self):
        self.assertEqual(dm.evaluate(tdm.facts()), {"decision": "merge", "reason": "dependabot_ready", "reasons": []})


# ---------------------------------------------------------------- end to end


class EndToEndAutoMerge(unittest.TestCase):
    def setUp(self):
        self.gh = tam.FakeGitHub()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.summary = os.path.join(self.tmp.name, "summary.md")

    def add(self, n, items, head):
        self.gh.add_pr(n, [i["filename"] for i in items], head=head)
        self.gh.routes["/repos/%s/pulls/%d/files" % (tam.REPO, n)] = items

    def run_it(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            kw.setdefault("REVIEW_LOOP_TIER1", "docs,tests")
            rc = run_gate.main(["auto-merge"], env=tam.env(GITHUB_STEP_SUMMARY=self.summary, **kw), http=self.gh)
        self.out = out.getvalue()
        return rc

    def line(self, n, kind):
        found = [l for l in self.out.splitlines() if " pr=%d " % n in l and l.startswith("review-loop-auto-merge: " + kind)]
        self.assertEqual(len(found), 1, self.out)
        return found[0]

    def prs(self):
        self.add(1, [{"filename": "docs/reviews/r1.md", "status": "added", "patch": PATCH_DOC}], "1" * 40)
        self.add(2, [{"filename": "docs/reviews/r2.md", "status": "added", "patch": PATCH_DOC},
                     {"filename": "docs/reviews/AGENTS.md", "status": "modified", "patch": PATCH_DOC}], "2" * 40)
        self.add(3, [{"filename": "tests/test_a.py", "status": "added", "patch": PATCH_SKIP}], "3" * 40)
        self.add(4, [{"filename": "tests/test_b.py", "status": "added", "patch": PATCH_OK}], "4" * 40)
        self.add(5, [{"filename": "tests/test_c.py", "status": "removed"}], "5" * 40)

    def test_dry_run_by_default_logs_every_verdict_and_writes_nothing(self):
        self.prs()
        self.assertEqual(self.run_it(), 0)
        self.assertEqual((self.gh.puts, self.gh.posts, self.gh.deletes), ([], [], []))
        self.assertIn("mode=dry_run would_merge=true reasons=none", self.line(1, "tier1"))
        self.assertTrue(self.line(1, "pr=").endswith("result=tier1_dry_run_would_merge"))
        self.assertIn("would_merge=false", self.line(2, "tier1"))
        self.assertIn("tier1_doc_excluded", self.line(2, "tier1"))
        self.assertIn("result=skip:tier1_doc_excluded", self.line(2, "pr="))
        self.assertIn("result=skip:tier1_test_skip_marker", self.line(3, "pr="))
        self.assertTrue(self.line(4, "pr=").endswith("result=tier1_dry_run_would_merge"))
        self.assertIn("result=skip:tier1_test_not_added", self.line(5, "pr="))
        self.assertIn("tier1=docs,tests tier1_mode=dry_run", self.out)

    def test_enforce_merges_only_the_tier1_prs(self):
        self.prs()
        self.assertEqual(self.run_it(REVIEW_LOOP_TIER1_ENFORCE="true"), 0)
        self.assertEqual(sorted(p[0] for p in self.gh.puts), [1, 4])
        self.assertIn("mode=enforce", self.line(1, "tier1"))
        self.assertIn("needs-approval", self.gh.labels_on(2))

    def test_bad_class_is_a_configuration_error(self):
        self.assertEqual(self.run_it(REVIEW_LOOP_TIER1="docs,everything"), 2)


class EndToEndDependabot(unittest.TestCase):
    def setUp(self):
        self.gh = tdm.FakeGitHub()
        pr = self.gh.routes["/repos/%s/pulls/7" % tdm.REPO]
        pr["head"]["ref"] = "dependabot/npm_and_yarn/lodash-4.17.21"
        pr["created_at"] = "2020-01-01T00:00:00Z"
        commits = self.gh.routes["/repos/%s/pulls/7/commits" % tdm.REPO]
        commits[0]["commit"]["message"] = "Bump lodash\n\n- dependency-name: lodash\n  update-type: version-update:semver-patch\n"
        self.gh.routes["/repos/%s/pulls/7/files" % tdm.REPO] = [{"filename": "package.json"}, {"filename": "package-lock.json"}]

    def run_merge(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            kw.setdefault("REVIEW_LOOP_TIER1", "dependabot")
            rc = run_gate.main(["dependabot-merge"], env=tdm.env(**kw), http=self.gh)
        self.out = out.getvalue()
        return rc

    def test_dry_run_by_default(self):
        self.assertEqual(self.run_merge(), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("review-loop-dependabot: tier1 pr=7 head=aaaaaaaaaaaa mode=dry_run would_merge=true reasons=none", self.out)
        self.assertIn("result=tier1_dry_run_would_merge", self.out)
        self.assertIn("tier1=dependabot tier1_mode=dry_run cooldown_hours=72", self.out)

    def test_enforce_merges(self):
        self.assertEqual(self.run_merge(REVIEW_LOOP_TIER1_ENFORCE="true"), 0)
        self.assertEqual(len(self.gh.puts), 1)

    def test_github_actions_is_held_even_when_enforced(self):
        self.gh.routes["/repos/%s/pulls/7" % tdm.REPO]["head"]["ref"] = "dependabot/github_actions/actions/checkout-4.2.3"
        self.gh.routes["/repos/%s/pulls/7/files" % tdm.REPO] = [{"filename": ".github/workflows/ci.yml"}]
        self.assertEqual(self.run_merge(REVIEW_LOOP_TIER1_ENFORCE="true"), 0)
        self.assertEqual(self.gh.puts, [])
        self.assertIn("result=skip:tier1_dependabot_github_actions", self.out)

    def test_cooldown_is_configurable(self):
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 10 * 3600))
        self.gh.routes["/repos/%s/pulls/7" % tdm.REPO]["created_at"] = recent
        self.run_merge(REVIEW_LOOP_TIER1_ENFORCE="true")
        self.assertIn("result=skip:tier1_dependabot_cooldown", self.out)
        self.gh.puts.clear()
        self.run_merge(REVIEW_LOOP_TIER1_ENFORCE="true", REVIEW_LOOP_COOLDOWN_HOURS="6")
        self.assertEqual(len(self.gh.puts), 1)

    def test_docs_class_here_is_a_configuration_error(self):
        self.assertEqual(self.run_merge(REVIEW_LOOP_TIER1="dependabot,docs"), 2)


if __name__ == "__main__":
    unittest.main()


class WorkflowContract(unittest.TestCase):
    def read(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_tier1_is_off_and_dry_run_by_default(self):
        for name, extra in (("review-loop-auto-merge.yml", ()), ("review-loop-dependabot-merge.yml", ("REVIEW_LOOP_COOLDOWN_HOURS",))):
            text = self.read(name)
            self.assertIn('      tier1:\n', text)
            self.assertIn('        type: string\n        default: ""\n      tier1_enforce:', text)
            self.assertIn('      tier1_enforce:\n', text)
            enforce = text[text.index("      tier1_enforce:"):]
            self.assertIn("        type: boolean\n        default: false\n", enforce[:400])
            for var in ("REVIEW_LOOP_TIER1: ${{ inputs.tier1 }}", "REVIEW_LOOP_TIER1_ENFORCE: ${{ inputs.tier1_enforce }}") + extra:
                self.assertIn(var, text)
        self.assertIn('default: "72"', self.read("review-loop-dependabot-merge.yml"))

    def test_quiet_authors_reaches_only_the_decide_step(self):
        text = self.read("review-loop-gate.yml")
        decide_at, deliver_at = text.index("- name: Decide"), text.index("- name: Deliver")
        self.assertIn("REVIEW_LOOP_QUIET_AUTHORS: ${{ inputs.quiet_authors }}", text[decide_at:deliver_at])
        self.assertNotIn("quiet_authors", text[deliver_at:])
        quiet_input = text[text.index("      quiet_authors:"):]
        self.assertIn('        type: string\n        default: ""\n', quiet_input[:800])
