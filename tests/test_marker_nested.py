import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "ops" / "review-loop-gate"))

from review_loop_gate import decide, marker  # noqa: E402

NESTED_COMPLETED = '<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 {"code_review":{"commit_sha":"a734b38a5cec1bab59b411bce974d4b524ca2513","has_any_findings":false,"has_unresolved_findings":false,"status":"completed"},"security_review":{"commit_sha":null,"has_any_findings":null,"has_unresolved_findings":null,"status":null}} -->\n\n<details>\n<summary><strong>Codex Review Summary</strong>: ✅ Completed</summary>\n\nThis comment shows the latest Codex review activity on this pull request.\n\n| Review | Status | Commit | Review trigger |\n| --- | --- | --- | --- |\n| 📝 **Code Review** | ✅ **Completed** <relative-time datetime="2026-12-05T06:53:13.203882Z">2026-12-05T06:53:13.203882Z</relative-time> | `a734b38` | New commits |\n\n\n\n<details> <summary>ℹ️ About Codex in GitHub</summary>\n<br/>\n\n[Your team has set up Codex to review pull requests in this repo](https://chatgpt.com/codex/cloud/settings/general). Reviews are triggered when you\n- Open a pull request for review\n- Mark a draft as ready\n- Comment "@codex review" or "@codex security review".\n\nCodex reacts with 👀 while any review is running, comments if it has suggestions, and reacts with 👍 once all reviews finish with no findings.\n\n</details>\n\n</details>'
NESTED_RUNNING = NESTED_COMPLETED.replace(
    "a734b38a5cec1bab59b411bce974d4b524ca2513", "d9a92503acbd023345f4993c014ae9af1ca934fd"
).replace(
    '"has_any_findings":false,"has_unresolved_findings":false,"status":"completed"',
    '"has_any_findings":null,"has_unresolved_findings":null,"status":"running"',
)
HEAD = "a734b38a5cec1bab59b411bce974d4b524ca2513"


def wrap(payload):
    return "<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 " + payload + " -->\n"


class NestedMarker(unittest.TestCase):
    def test_current_completed(self):
        self.assertEqual(
            marker.parse_review_state(NESTED_COMPLETED),
            {"commit_sha": HEAD, "status": "completed", "has_any_findings": False, "has_unresolved_findings": False},
        )

    def test_current_running_has_no_flags(self):
        self.assertEqual(
            marker.parse_review_state(NESTED_RUNNING),
            {"commit_sha": "d9a92503acbd023345f4993c014ae9af1ca934fd", "status": "running"},
        )

    def test_old_top_level_form(self):
        got = marker.parse_review_state(wrap('{"commit_sha": "%s", "status": "completed", "has_any_findings": true}' % HEAD))
        self.assertEqual(got, {"commit_sha": HEAD, "status": "completed", "has_any_findings": True})
        self.assertEqual(
            marker.parse_review_state(wrap('{"commit_sha": "%s", "status": "completed"}' % HEAD)),
            {"commit_sha": HEAD, "status": "completed"},
        )

    def test_top_level_wins_and_bad_top_level_does_not_fall_back(self):
        nested = '"code_review": {"commit_sha": "%s", "status": "completed"}' % HEAD
        got = marker.parse_review_state(wrap('{"commit_sha": "1234567", "status": "running", %s}' % nested))
        self.assertEqual(got, {"commit_sha": "1234567", "status": "running"})
        self.assertIsNone(marker.parse_review_state(wrap('{"status": "completed", %s}' % nested)))

    def test_nested_rejects(self):
        for payload in (
            '{"code_review": {"commit_sha": null, "status": null}}',
            '{"code_review": {"commit_sha": "%s", "status": null}}' % HEAD,
            '{"code_review": "completed"}',
            '{"code_review": [1]}',
            '{"security_review": {"commit_sha": "%s", "status": "completed"}}' % HEAD,
            "{}",
        ):
            self.assertIsNone(marker.parse_review_state(wrap(payload)), payload)

    def test_two_openers_rejected(self):
        self.assertIsNone(marker.parse_review_state(NESTED_COMPLETED + NESTED_COMPLETED))

    def test_security_review_is_ignored(self):
        payload = (
            '{"code_review": {"commit_sha": "%s", "status": "running"},'
            ' "security_review": {"commit_sha": "%s", "status": "completed", "has_unresolved_findings": true}}' % (HEAD, HEAD)
        )
        self.assertEqual(marker.parse_review_state(wrap(payload)), {"commit_sha": HEAD, "status": "running"})

    def test_non_boolean_flags_dropped(self):
        payload = '{"code_review": {"commit_sha": "%s", "status": "completed", "has_any_findings": "no", "has_unresolved_findings": 0}}' % HEAD
        self.assertEqual(marker.parse_review_state(wrap(payload)), {"commit_sha": HEAD, "status": "completed"})

    def test_sha_prefix(self):
        self.assertTrue(marker.sha_eq(HEAD[:7], HEAD))
        self.assertFalse(marker.sha_eq(HEAD[:6], HEAD))


class DecideWithNestedMarker(unittest.TestCase):
    def facts(self, body, head=HEAD, ci="none"):
        return {
            "repo": "o/r",
            "pr": 1,
            "head_sha": head,
            "pr_state": "open",
            "from_fork": False,
            "draft": False,
            "ci": ci,
            "webhook_configured": True,
            "comments": [{"actor": marker.CODEX_LOGIN, "body": body}],
        }

    def test_completed_on_live_head_notifies(self):
        out = decide.decide(self.facts(NESTED_COMPLETED), "owner-a", ["cc-a"])
        self.assertEqual((out["decision"], out["reason"]), ("notify_owner", "codex_completed_no_ci"))
        self.assertEqual(out["owner"], "owner-a")
        self.assertEqual(out["cc"], ["cc-a"])

    def test_completed_with_green_ci_notifies(self):
        out = decide.decide(self.facts(NESTED_COMPLETED, ci="green"), "owner-a")
        self.assertEqual(out["reason"], "codex_completed_ci_green")

    def test_running_review_skips(self):
        head = "d9a92503acbd023345f4993c014ae9af1ca934fd"
        out = decide.decide(self.facts(NESTED_RUNNING, head=head), "owner-a")
        self.assertEqual((out["decision"], out["reason"]), ("skip", "codex_review_in_progress"))

    def test_completed_for_older_head_skips(self):
        out = decide.decide(self.facts(NESTED_COMPLETED, head="b" * 40), "owner-a")
        self.assertEqual(out["reason"], "summary_for_older_sha")


if __name__ == "__main__":
    unittest.main()
