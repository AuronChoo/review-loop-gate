"""Text contracts of the reusable workflows, the caller examples and the test workflow."""

import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

from review_loop_gate import claude_review  # noqa: E402

WF = ROOT / ".github" / "workflows"
SECRETS = ("REVIEW_LOOP_WEBHOOK", "REVIEW_LOOP_WEBHOOK_KEY", "REVIEW_LOOP_SIGNING_KEY")
SECRET_LINE = re.compile(r"^\s+([A-Z_]+): \$\{\{ secrets\.([A-Z_]+) \}\}$", re.M)
REUSABLE = ("review-loop-gate.yml", "review-loop-sweep.yml", "review-loop-dependabot-merge.yml", "review-loop-auto-merge.yml",
            "review-loop-branch-cleanup.yml")
# Example caller -> the secrets that it must pass, in order. The Dependabot merge takes none.
EXAMPLES = {"caller.yml": SECRETS, "sweep-caller.yml": SECRETS, "dependabot-merge-caller.yml": (), "auto-merge-caller.yml": ()}
# Every way to read a secret in an expression: secrets.NAME, secrets['NAME'], secrets[...], secrets.*
SECRET_READ = re.compile(r"\bsecrets(?:\.([A-Za-z_*][A-Za-z0-9_]*)|\s*\[)")
TEST_COMMAND = "python3 -I -S -B -m unittest discover -s tests -p 'test_*.py'"


def read(path):
    return path.read_text(encoding="utf-8")


class ReusableWorkflowTests(unittest.TestCase):
    def test_the_workflow_set_is_the_expected_one(self):
        self.assertEqual(sorted(p.name for p in WF.glob("*.yml")), sorted(REUSABLE + ("tests.yml", "claude-pr-review.yml")))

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
        self.assertEqual([m.group(1) for m in SECRET_READ.finditer(gate[decide_at:deliver_at])], ["REVIEW_LOOP_WEBHOOK"])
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

    def test_secrets_are_read_only_by_name_with_the_dot_form(self):
        for bad in ("secrets['REVIEW_LOOP_SIGNING_KEY']", 'secrets["X"]', "secrets[format('{0}', 'X')]", "secrets.*",
                    "toJSON(secrets)"):
            hits = [m.group(1) for m in SECRET_READ.finditer(bad)]
            self.assertTrue(hits == [None] or hits == ["*"] or "toJSON(secrets)" in bad, bad)
        for name in REUSABLE:
            text = read(WF / name)
            self.assertNotIn("toJSON(secrets", text.replace(" ", ""), name)
            self.assertNotRegex(text, r"\(\s*secrets\s*\)", name)
            for match in SECRET_READ.finditer(text):
                self.assertIn(match.group(1), SECRETS, "%s: %s" % (name, match.group(0)))

    def test_sweep_declares_the_three_secrets_and_reads_them_in_one_step(self):
        sweep = read(WF / "review-loop-sweep.yml")
        declared = sweep[sweep.index("    secrets:"):sweep.index("\npermissions:")]
        self.assertEqual(re.findall(r"^      ([A-Z_]+):$", declared, re.M), list(SECRETS))
        reads = [m.start() for m in SECRET_READ.finditer(sweep)]
        steps = [m.start() for m in re.finditer(r"(?m)^      - ", sweep)]
        owners = {max(s for s in steps if s < at) for at in reads}
        self.assertEqual(len(owners), 1)
        self.assertEqual(len(reads), 6)

    def test_dependabot_merge_takes_no_secret(self):
        text = read(WF / "review-loop-dependabot-merge.yml")
        self.assertEqual(SECRET_READ.findall(text), [])
        self.assertNotRegex(text, r"(?m)^    secrets:")

    def test_auto_merge_takes_no_secret(self):
        text = read(WF / "review-loop-auto-merge.yml")
        self.assertEqual(SECRET_READ.findall(text), [])
        self.assertNotRegex(text, r"(?m)^    secrets:")

    def test_branch_cleanup_takes_no_secret_and_writes_only_contents(self):
        text = read(WF / "review-loop-branch-cleanup.yml")
        self.assertEqual(SECRET_READ.findall(text), [])
        self.assertNotRegex(text, r"(?m)^    secrets:")
        self.assertIn("    permissions:\n      contents: write\n      pull-requests: read\n    concurrency:", text)
        self.assertEqual(re.findall(r"^\s+([a-z-]+): write\s*$", text, re.M), ["contents"])
        self.assertIn("run_gate.py branch-cleanup\n", text)

    def test_own_workflows_defaults_agree(self):
        for name in REUSABLE[:4]:  # branch cleanup reads no CI, so it has no own_workflows input
            self.assertIn("default: Review Loop,Review Loop Sweep,Dependabot Merge,Auto Merge\n", read(WF / name), name)

    def test_no_reusable_workflow_prints_a_secret_value(self):
        for name in REUSABLE:
            self.assertNotRegex(read(WF / name), r"echo .*\$REVIEW_LOOP_(WEBHOOK|WEBHOOK_KEY|SIGNING_KEY)\b", name)


class ExampleCallerTests(unittest.TestCase):
    def test_examples_pin_a_full_sha_placeholder_and_pass_named_secrets(self):
        self.assertEqual(sorted(p.name for p in (ROOT / "examples").glob("*.yml")), sorted(EXAMPLES))
        for name, wanted in EXAMPLES.items():
            text = read(ROOT / "examples" / name)
            self.assertEqual([left for left, _ in SECRET_LINE.findall(text)], list(wanted), name)
            self.assertEqual([m.group(1) for m in SECRET_READ.finditer(text)], list(wanted), name)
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
        self.assertIn("\non:\n  pull_request:\n    branches: [main]\n  push:\n    branches: [main]\n", text)
        self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):\n    branches: \[main\]$", text), ["pull_request", "push"])
        self.assertIn("\npermissions:\n  contents: read\n", text)
        self.assertIn("persist-credentials: false", text)
        self.assertRegex(text, r"uses: actions/checkout@[0-9a-f]{40} ")
        self.assertEqual(re.findall(r"(?m)^\s+(?:- )?uses: (\S+)@", text), ["actions/checkout"])
        self.assertIn("run: " + TEST_COMMAND, text)
        self.assertIn("runs-on: ubuntu-24.04", text)
        for banned in ("secrets.", "pull_request_target", "workflow_run", ": write", "self-hosted"):
            self.assertNotIn(banned, text, banned)


class ClaudeReviewWorkflowTests(unittest.TestCase):
    """This repository is public: the review job must never run fork code, read a secret or use a self-hosted runner."""

    def setUp(self):
        self.text = read(WF / "claude-pr-review.yml")

    def test_only_pull_request_starts_it_and_fork_draft_and_bot_prs_are_skipped(self):
        on = self.text[self.text.index("\non:\n"):self.text.index("\npermissions: {}\n")]
        self.assertIn("  group: claude-pr-review-${{ github.event.pull_request.number }}\n  cancel-in-progress: true\n", self.text)
        self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):", on), ["pull_request"])
        self.assertIn("    types: [opened, reopened, synchronize, ready_for_review]", on)
        self.assertNotIn("pull_request_target", self.text)
        self.assertIn("    if: ${{ !github.event.pull_request.draft && github.event.pull_request.head.repo.full_name == "
                      "github.repository && github.event.pull_request.user.type != 'Bot' }}\n", self.text)

    def test_it_reads_no_secret_and_runs_on_a_github_hosted_runner(self):
        self.assertEqual(SECRET_READ.findall(self.text), [])
        self.assertNotRegex(self.text.replace(" ", ""), r"\(secrets\)")
        self.assertEqual(re.findall(r"(?m)^    runs-on: (\S+)", self.text), ["ubuntu-24.04"])
        self.assertEqual(re.findall(r"(?m)^      ([a-z-]+): (read|write)$", self.text),
                         [("contents", "read"), ("pull-requests", "write"), ("id-token", "write")])

    def test_an_empty_rule_variable_skips_the_review(self):
        checkout = self.text[self.text.index("        id: checkout\n"):self.text.index("        id: diff\n")]
        self.assertIn("        if: ${{ vars.CLAUDE_REVIEW_FEDERATION_RULE_ID != '' }}", checkout)
        for step, needs in (("diff", "checkout"), ("install", "diff"), ("review", "install"), ("comment", "review")):
            self.assertIn("        id: %s\n        if: ${{ steps.%s.outcome == 'success' }}\n" % (step, needs), self.text)
        self.assertIn("          ANTHROPIC_FEDERATION_RULE_ID: ${{ vars.CLAUDE_REVIEW_FEDERATION_RULE_ID }}\n", self.text)
        self.assertNotIn("fdrl_", self.text)

    def test_claude_gets_only_read_tools_inside_the_checkout(self):
        self.assertIn('--restricted --permission-mode dontAsk --tools "Read,Grep,Glob" \\\n', self.text)
        self.assertNotIn("allowedTools", self.text)
        self.assertIn("          CLAUDE_CODE_DISABLE_CLAUDE_MDS: '1'\n", self.text)
        self.assertIn("env -u ACTIONS_ID_TOKEN_REQUEST_TOKEN -u ACTIONS_ID_TOKEN_REQUEST_URL", self.text)

    def test_a_pr_cannot_hide_its_diff_with_gitattributes_or_gitmodules(self):
        """Run the git commands of the workflow on a repository whose head tries to hide its change, and adds binary files."""
        commands = re.search(r"(?ms)^          no_attributes=.+?> \.claude-pr-review/commits\.txt$", self.text).group()
        script = """set -euo pipefail
        git() { command git -c user.name=a -c user.email=none -c commit.gpgsign=false "$@"; }
        git init -q .; echo one > f.txt
        printf 'OLD\\0\\n' > 'was [x].png'; cp 'was [x].png' gone.png; cp 'was [x].png' x.png
        { printf '\\0\\n'; seq 200; } > moved.png; { echo; seq 300 500; } > note.txt; git add .
        git update-index --add --cacheinfo 160000,1111111111111111111111111111111111111111,mod
        git commit -qm base; sha=$(git rev-parse HEAD)
        echo '* -diff' > .gitattributes; echo HIDDEN-CHANGE >> f.txt
        printf '[submodule "mod"]\\n\\tpath = mod\\n\\turl = ./x\\n\\tignore = all\\n' > .gitmodules
        echo TEXT-IN-PNG > text.png; mkdir sub; echo '*.md binary' > sub/.gitattributes; echo NESTED-CHANGE > sub/a.md
        printf '\\211PNG\\r\\n\\032\\n\\0\\0\\0\\rIHDR\\nRAW-BYTES\\n' > real.png
        printf '# \\0\\necho x\\n' > nul.py
        echo TEXT-REPLACES-BINARY > 'was [x].png'; git rm -q gone.png
        git mv moved.png moved.sql; { seq 200; echo TEXT-IN-RENAMED-BINARY; } > moved.sql; git add moved.sql; git mv -- note.txt $'-\\t-\\tnote'
        git add .gitattributes .gitmodules f.txt text.png real.png nul.py sub 'was [x].png'
        git update-index --cacheinfo 160000,2222222222222222222222222222222222222222,mod
        git commit -qm change; mkdir .claude-pr-review
        """
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp, "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}
            work = pathlib.Path(tmp) / "repo"
            work.mkdir()
            subprocess.run(["/bin/bash", "-c", script + commands], cwd=work, env=env, check=True, capture_output=True)
            diff = read(work / ".claude-pr-review" / "changes.diff")
            log = read(work / ".claude-pr-review" / "commits.txt")
        self.assertIn("+HIDDEN-CHANGE", diff)
        self.assertIn("+Subproject commit " + "2" * 40, diff)
        self.assertIn("+TEXT-IN-PNG", diff)  # the content decides, not the extension
        self.assertIn("+NESTED-CHANGE", diff)
        self.assertIn("+TEXT-REPLACES-BINARY", diff)
        self.assertIn("+TEXT-IN-RENAMED-BINARY", diff)
        self.assertIn("rename from moved.png\nrename to moved.sql\n", diff)  # else the case above is not tested
        self.assertNotIn("+400\n", diff)  # a renamed text file is not repeated, whatever its name is
        self.assertNotIn("RAW-BYTES", diff)  # a real binary file: its path here, its size in the log
        new = ["Binary files /dev/null and b/%s differ" % name for name in ("nul.py", "real.png")]
        self.assertEqual(re.findall(r"(?m)^Binary files .+$", diff),
                         ["Binary files a/gone.png and /dev/null differ", "Binary files a/moved.png and b/moved.sql differ"] + new +
                         ["Binary files a/was [x].png and b/was [x].png differ"] + new)  # not x.png, which did not change
        self.assertRegex(log, r"(?m)^ real\.png +\| +Bin 0 -> 27 bytes$")
        self.assertIn("a NUL byte can hide a text change from the diff", self.text)  # so the prompt sends Claude to the file
        self.assertRegex(log, r"(?m)^ mod +\|")

    def test_the_review_rules_come_from_the_merge_base(self):
        self.assertIn('git show "$sha:REVIEW.md" > .claude-pr-review/REVIEW.md\n', self.text)
        self.assertIn("            Read .claude-pr-review/REVIEW.md first", self.text)

    def test_the_result_steps_are_the_ones_the_gate_reads(self):
        self.assertEqual(pathlib.PurePosixPath(claude_review.WORKFLOW_PATH).name, "claude-pr-review.yml")
        self.assertIn("  %s:\n    name: %s\n" % (claude_review.JOB_NAME, claude_review.JOB_NAME), self.text)
        self.assertIn("\nrun-name: '%s'" % claude_review.RUN_TITLE.replace("%d", "${{ github.event.pull_request.number }}"), self.text)
        self.assertNotIn("outputs.result", self.text)  # github-script overwrites its own output "result"
        steps = self.text[self.text.index("      - name: 'Result: "):self.text.index("      - name: Show a failed review")]
        self.assertEqual(steps, "".join(
            "      - name: '%s'\n        if: ${{ %ssteps.comment.outputs.verdict == '%s' }}\n"
            "        run: 'true'\n" % (name, "" if verdict == claude_review.P1 else "steps.comment.outcome == 'success' && ", verdict)
            for name, verdict in claude_review.RESULT_STEPS.items()) + "\n")
        self.assertLess(self.text.index("core.setOutput('verdict'"), self.text.index("issues.createComment("))  # a failed comment keeps a P1
        self.assertIn("core.setOutput('verdict', of('P1').length ? 'p1' : findings.length ? 'no_p1' : 'none');", self.text)


if __name__ == "__main__":
    unittest.main()
