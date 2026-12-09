"""Text contracts of the 3 reusable workflows, the caller examples and the test workflow."""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"
SECRETS = ("REVIEW_LOOP_WEBHOOK", "REVIEW_LOOP_WEBHOOK_KEY", "REVIEW_LOOP_SIGNING_KEY")
SECRET_LINE = re.compile(r"^\s+([A-Z_]+): \$\{\{ secrets\.([A-Z_]+) \}\}$", re.M)
REUSABLE = ("review-loop-gate.yml", "review-loop-sweep.yml", "review-loop-dependabot-merge.yml")
EXAMPLES = ("caller.yml", "sweep-caller.yml", "dependabot-merge-caller.yml")
TEST_COMMAND = "python3 -I -S -B -m unittest discover -s tests -p 'test_*.py'"


def read(path):
    return path.read_text(encoding="utf-8")


class ReusableWorkflowTests(unittest.TestCase):
    def test_the_workflow_set_is_the_expected_one(self):
        self.assertEqual(sorted(p.name for p in WF.glob("*.yml")), sorted(REUSABLE + ("tests.yml",)))

    def test_each_is_call_only_and_never_runs_pull_request_code(self):
        for name in REUSABLE:
            text = read(WF / name)
            on = text[text.index("\non:\n"):text.index("\n    inputs:")]
            self.assertEqual(on, "\non:\n  workflow_call:", name)
            for banned in ("pull_request_target", "actions/checkout", "head.sha", "head.ref", "secrets: inherit", "@main"):
                self.assertNotIn(banned, text, "%s: %s" % (name, banned))
            self.assertIn("\npermissions: {}\n", text, name)

    def test_gate_source_is_a_required_input_with_no_default(self):
        for name in REUSABLE:
            text = read(WF / name)
            for key in ("gate_repository", "gate_ref"):
                block = "\n".join(text[text.index("      %s:" % key):].split("\n      ", 4)[:4])
                self.assertIn("required: true", block, "%s: %s" % (name, key))
                self.assertNotIn("default:", block, "%s: %s" % (name, key))
            self.assertIn('https://github.com/${GATE_REPOSITORY}.git', text, name)

    def test_gate_writes_only_statuses(self):
        gate = read(WF / "review-loop-gate.yml")
        self.assertEqual(re.findall(r"^\s+([a-z-]+): write\s*$", gate, re.M), ["statuses"])
        self.assertIn("    permissions:\n      actions: read\n      contents: read\n      pull-requests: read\n"
                      "      issues: read\n      checks: read\n      statuses: write\n", gate)

    def test_gate_owner_and_cc_reach_only_decide(self):
        gate = read(WF / "review-loop-gate.yml")
        decide_at, deliver_at = gate.index("- name: Decide"), gate.index("- name: Deliver")
        self.assertIn("REVIEW_LOOP_OWNER: ${{ inputs.owner }}", gate[decide_at:deliver_at])
        self.assertIn("REVIEW_LOOP_CC: ${{ inputs.cc }}", gate[decide_at:deliver_at])
        self.assertNotIn("inputs.owner", gate[deliver_at:])

    def test_gate_has_exactly_three_named_secrets_and_only_deliver_reads_their_values(self):
        gate = read(WF / "review-loop-gate.yml")
        declared = gate[gate.index("    secrets:"):gate.index("\npermissions:")]
        self.assertEqual(re.findall(r"^      ([A-Z_]+):$", declared, re.M), list(SECRETS))
        decide_at, deliver_at = gate.index("- name: Decide"), gate.index("- name: Deliver")
        self.assertNotIn("secrets.", gate[:decide_at])
        self.assertEqual(re.findall(r"secrets\.[A-Z_]+ \}\}", gate[decide_at:deliver_at]), [])
        self.assertEqual(re.findall(r"secrets\.(REVIEW_LOOP_[A-Z_]+) !=", gate[decide_at:deliver_at]), ["REVIEW_LOOP_WEBHOOK"])
        deliver = gate[deliver_at:]
        self.assertEqual(sorted(re.findall(r"secrets\.([A-Z_]+) \}\}", gate)), sorted(SECRETS))
        for name in SECRETS:
            self.assertIn("          %s: ${{ secrets.%s }}" % (name, name), deliver)
        run_at = deliver.index("run_gate.py deliver")
        self.assertLess(deliver.index('if [ "$HAS_SIGNING_KEY" != "true" ]'), run_at)
        self.assertLess(deliver.index('if [ "$HAS_WEBHOOK_KEY" != "true" ]'), run_at)
        self.assertNotRegex(gate, r"echo .*\$REVIEW_LOOP_(WEBHOOK|SIGNING_KEY)")
        for line in declared.splitlines():
            self.assertNotRegex(line, r"https?://")

    def test_no_reusable_workflow_prints_a_secret_value(self):
        for name in REUSABLE:
            self.assertNotRegex(read(WF / name), r"echo .*\$REVIEW_LOOP_(WEBHOOK|WEBHOOK_KEY|SIGNING_KEY)\b", name)


class ExampleCallerTests(unittest.TestCase):
    def test_examples_pin_a_full_sha_placeholder_and_pass_named_secrets(self):
        for name in EXAMPLES:
            text = read(ROOT / "examples" / name)
            for banned in ("secrets: inherit", "pull_request_target", "@main"):
                self.assertNotIn(banned, text, "%s: %s" % (name, banned))
            self.assertIn("permissions: {}", text, name)
            self.assertRegex(text, r"(?m)^    uses: \S+/\.github/workflows/review-loop-[a-z-]+\.yml@<[A-Z]+_SHA_40_HEX>$", name)
            self.assertRegex(text, r"(?m)^      gate_ref: <[A-Z]+_SHA_40_HEX>$", name)
            for left, right in SECRET_LINE.findall(text):
                self.assertEqual(left, right, name)
                self.assertIn(left, SECRETS, name)


class TestWorkflowTests(unittest.TestCase):
    def test_tests_run_read_only_with_no_secret(self):
        text = read(WF / "tests.yml")
        self.assertIn("\npermissions:\n  contents: read\n", text)
        self.assertIn("persist-credentials: false", text)
        self.assertRegex(text, r"uses: actions/checkout@[0-9a-f]{40} ")
        self.assertEqual(re.findall(r"(?m)^\s+(?:- )?uses: (\S+)@", text), ["actions/checkout"])
        self.assertIn("run: " + TEST_COMMAND, text)
        self.assertIn("runs-on: ubuntu-24.04", text)
        for banned in ("secrets.", "pull_request_target", "workflow_run", ": write", "self-hosted"):
            self.assertNotIn(banned, text, banned)


if __name__ == "__main__":
    unittest.main()
