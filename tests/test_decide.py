import ast
import os
import unittest

from helpers import CODEX, HEAD, OLD, OWNER, PKG_ROOT, codex_body, codex_comment, facts, marker

from review_loop_gate import model
from review_loop_gate.decide import decide


def run(**over):
    return decide(facts(**over), OWNER)


class NotifyTests(unittest.TestCase):
    def test_completed_at_live_head_with_green_ci_notifies_owner(self):
        rec = run()
        self.assertEqual(rec["decision"], "notify_owner")
        self.assertEqual(rec["reason"], "codex_completed_ci_green")
        self.assertEqual(rec["kind"], "codex_done")
        self.assertEqual((rec["repo"], rec["pr"], rec["head_sha"]), ("acme/widgets", 41, HEAD))
        self.assertEqual((rec["owner"], rec["cc"], rec["ci"]), ("alpha", [], "green"))
        self.assertEqual(
            rec["findings"], {"has_any_findings": False, "has_unresolved_findings": False}
        )

    def test_full_sha_in_marker_and_uppercase_head_also_match(self):
        rec = run(head_sha=HEAD.upper(), comments=[codex_comment(marker(sha=HEAD))])
        self.assertEqual(rec["decision"], "notify_owner")
        self.assertEqual(rec["head_sha"], HEAD)

    def test_owner_and_cc_come_from_the_caller_inputs(self):
        for owner, cc in (("alpha", []), ("beta", ["gamma"]), ("a", ["b-2", "c"]), ("x" * 32, ())):
            rec = decide(facts(repo="someone/anything"), owner, cc)
            self.assertEqual(rec["decision"], "notify_owner", owner)
            self.assertEqual((rec["owner"], rec["cc"]), (owner, list(cc)))

    def test_findings_flags_pass_through(self):
        rec = run(comments=[codex_comment(marker(any_findings=True, unresolved=True))])
        self.assertEqual(rec["decision"], "notify_owner")
        self.assertEqual(rec["findings"], {"has_any_findings": True, "has_unresolved_findings": True})
        rec = run(comments=[codex_comment(marker(any_findings=None, unresolved=None))])
        self.assertEqual(rec["findings"], {})


class FailureTests(unittest.TestCase):
    def test_red_ci_after_codex_completed_at_live_head_is_a_failure_notice(self):
        rec = run(ci="red")
        self.assertEqual(rec["decision"], "notify_failure")
        self.assertEqual(rec["reason"], "ci_red_after_codex_completed")
        self.assertEqual(rec["kind"], "notice")
        self.assertEqual(rec["owner"], "alpha")

    def test_failure_record_carries_the_sorted_failing_set(self):
        rec = run(ci="red", failing=["status:b:2:error", "check:a:1:failure"])
        self.assertEqual(rec["failing"], ["check:a:1:failure", "status:b:2:error"])
        self.assertEqual(run()["failing"], [])

    def test_red_ci_without_completed_marker_is_not_a_failure_notice(self):
        for over in (
            {"comments": [codex_comment(marker(status="in_progress"))]},
            {"comments": [codex_comment(marker(sha=OLD[:12]))]},
            {"comments": []},
        ):
            rec = run(ci="red", **over)
            self.assertEqual(rec["decision"], "skip", over)

    def test_pending_or_unknown_ci_skips(self):
        self.assertEqual(run(ci="pending")["reason"], "ci_pending")
        self.assertEqual(run(ci="unknown")["reason"], "ci_unknown")
        self.assertEqual(run(ci="weird")["reason"], "ci_unknown")
        self.assertEqual(run(ci="pending")["decision"], "skip")

    def test_no_ci_at_all_notifies_the_owner_and_never_a_failure(self):
        rec = run(ci="none")
        self.assertEqual((rec["decision"], rec["reason"], rec["kind"]), ("notify_owner", "codex_completed_no_ci", "codex_done"))
        self.assertEqual((rec["ci"], rec["failing"]), ("none", []))
        self.assertEqual(run(ci="none", failing=["check:a:1:failure"])["decision"], "notify_owner")
        rec = run(ci="none", webhook_configured=False)
        self.assertEqual((rec["reason"], rec["would_decide"]), ("webhook_unconfigured", "notify_owner"))


class G6SkipTests(unittest.TestCase):
    def assertSkip(self, rec, reason):
        self.assertEqual((rec["decision"], rec["reason"], rec["kind"]), ("skip", reason, None))

    def test_review_not_completed(self):
        for status in ("in_progress", "pending", "queued", "COMPLETED", ""):
            self.assertSkip(
                run(comments=[codex_comment(marker(status=status))]), "codex_review_in_progress"
            )

    def test_marker_for_an_older_sha_is_not_live(self):
        self.assertSkip(run(comments=[codex_comment(marker(sha=OLD))]), "summary_for_older_sha")
        self.assertSkip(run(comments=[codex_comment(marker(sha=HEAD[:6]))]), "summary_for_older_sha")

    def test_closed_or_merged_pr(self):
        self.assertSkip(run(pr_state="closed"), "pr_closed")
        self.assertSkip(run(pr_state="merged"), "pr_closed")
        self.assertSkip(run(pr_state=None), "pr_closed")

    def test_fork_pr_never_reaches_the_secret_path(self):
        self.assertSkip(run(from_fork=True), "pr_from_fork")
        self.assertSkip(run(from_fork=None), "pr_from_fork")

    def test_draft_pr(self):
        self.assertSkip(run(draft=True), "pr_draft")

    def test_head_sha_must_be_full(self):
        for head in (HEAD[:12], None, "z" * 40, HEAD + "0"):
            self.assertSkip(run(head_sha=head), "head_sha_not_full")
        self.assertEqual(run(head_sha="ab" * 32, comments=[codex_comment(marker(sha="ab" * 32))])["decision"], "notify_owner")

    def test_missing_marker(self):
        self.assertSkip(run(comments=[]), "no_review_marker")
        self.assertSkip(run(comments=[{"actor": CODEX, "body": "Codex: thanks!"}]), "no_review_marker")

    def test_marker_pasted_by_someone_else_is_ignored(self):
        spoof = [codex_comment(actor="alice")]
        self.assertSkip(run(comments=spoof), "no_review_marker")
        self.assertSkip(run(comments=[codex_comment(actor="chatgpt-codex-connector")]), "no_review_marker")

    def test_two_codex_marker_comments_are_ambiguous(self):
        self.assertSkip(run(comments=[codex_comment(), codex_comment()]), "ambiguous_review_marker")

    def test_bad_marker_fails_closed(self):
        good = codex_body()
        for body in (
            good + "\n<!-- codex-review-state:v1 {} -->",
            "<!-- codex-review-state:v1 {\"commit_sha\": \"%s\", \"status\": \"completed\"}" % HEAD,
            codex_body("{not json"),
            codex_body("[1, 2]"),
            codex_body({"status": "completed"}),
            codex_body({"commit_sha": HEAD, "status": 1}),
        ):
            self.assertSkip(run(comments=[{"actor": CODEX, "body": body}]), "invalid_review_marker")

    def test_missing_or_invalid_owner_or_cc_has_no_owner(self):
        for owner, cc in (
            ("", ()), (None, ()), ("Alpha", ()), ("1abc", ()), ("a" * 33, ()), ("a b", ()), ("a\n", ()),
            ("alpha", ["Gamma"]), ("alpha", [""]), ("alpha", [None]), (["alpha"], ()),
        ):
            rec = decide(facts(), owner, cc)
            self.assertSkip(rec, "owner_unknown")
            self.assertEqual((rec["owner"], rec["cc"]), (None, []), (owner, cc))

    def test_missing_webhook_skips_but_says_what_it_would_have_done(self):
        rec = run(webhook_configured=False)
        self.assertSkip(rec, "webhook_unconfigured")
        self.assertEqual(rec["would_decide"], "notify_owner")
        rec = run(webhook_configured=False, ci="red")
        self.assertEqual(rec["would_decide"], "notify_failure")
        self.assertSkip(run(webhook_configured=False, ci="pending"), "ci_pending")


class ClosedSetTests(unittest.TestCase):
    def test_every_output_uses_the_closed_sets(self):
        variants = [{}, {"ci": "red"}, {"ci": "pending"}, {"pr_state": "closed"}, {"comments": []}]
        for over in variants:
            rec = run(**over)
            self.assertIn(rec["decision"], model.DECISIONS)
            self.assertIn(rec["reason"], model.REASONS)
            self.assertIn(rec["kind"], model.KINDS | {None})

    def test_record_rejects_values_outside_the_sets(self):
        with self.assertRaises(ValueError):
            model.record("notify_everyone", "codex_completed_ci_green")
        with self.assertRaises(ValueError):
            model.record("skip", "because")
        with self.assertRaises(ValueError):
            model.record("notify_owner", "ci_pending")


class PurityTests(unittest.TestCase):
    FORBIDDEN = {"os", "sys", "socket", "urllib", "http", "subprocess", "time", "datetime", "io",
                 "pathlib", "random", "secrets", "requests"}

    def test_pure_modules_import_nothing_that_does_io(self):
        for name in ("decide.py", "model.py", "payload.py"):
            path = os.path.join(PKG_ROOT, "review_loop_gate", name)
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    roots = {a.name.split(".")[0] for a in node.names}
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    roots = {node.module.split(".")[0]}
                else:
                    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "open":
                        self.fail("%s calls open()" % name)
                    continue
                self.assertFalse(roots & self.FORBIDDEN, "%s imports %s" % (name, roots))


if __name__ == "__main__":
    unittest.main()
