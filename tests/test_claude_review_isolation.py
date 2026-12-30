"""claude-pr-review.yml starts Claude in isolation: exact flags, exact variables, no token, read-only tools.

One test reads the command in the raw text of the workflow. Another runs the script of the review step with fake
programs and compares what Claude really gets. No test starts the real Claude or uses the network.
"""

import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest

WF = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"


def read(path):
    return path.read_text(encoding="utf-8")


def code_of(text):
    """The text with its comment lines removed."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


class ClaudeReviewIsolationTests(unittest.TestCase):
    """The PR must not control the review of itself. Without --restricted, a hook in the PR's .claude/settings.json
    runs on the runner."""

    # Each flag of the `claude` command. None: a tuning value that may change without a change here.
    # A flag that is not in this list fails the test. For example --settings can load the hooks of the PR.
    FLAGS = {
        "-p": True,
        "--model": None,
        "--max-turns": None,
        "--max-budget-usd": None,
        "--restricted": True,
        "--permission-mode": "dontAsk",
        "--tools": "Read,Grep,Glob",
        "--strict-mcp-config": True,
        "--no-session-persistence": True,
        "--output-format": "json",
        "--json-schema": "$SCHEMA",
    }

    ENV = ["ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID", "ANTHROPIC_SERVICE_ACCOUNT_ID",
           "ANTHROPIC_WORKSPACE_ID", "CLAUDE_CODE_DISABLE_CLAUDE_MDS", "PROMPT", "SCHEMA"]

    def setUp(self):
        # self.code has no comment lines. Use it only for YAML keys: in a script, bash reads a comment line in the
        # middle of a command as the end of that command, and in the prompt a "#" line is text. So self.step keeps them.
        self.text = read(WF / "claude-pr-review.yml")
        self.code = code_of(self.text)
        self.step = self.step_with("        id: review\n")
        start = self.step.index("\n        run: |\n")
        self.env, self.script = self.step[self.step.index("\n        env:\n"):start], textwrap.dedent(self.step[start + 15:])

    def step_with(self, line):
        """The text of the one step that has this line, with its comments."""
        steps = [step for step in re.split(r"(?m)^(?=      - )", self.text) if line in step]
        self.assertEqual(len(steps), 1, line)
        return steps[0]

    def command(self):
        """The words of the one command line that starts Claude: (the words before the binary, the words after it)."""
        self.assertEqual(self.text.count("claude-bin/claude"), 1)
        lines = [line for line in self.script.replace("\\\n", " ").splitlines() if "claude-bin/claude" in line]
        self.assertEqual(len(lines), 1)
        words = shlex.split(lines[0])
        self.assertEqual([word for word in words if word.startswith("#")], [], "a comment ends the command: bash drops the flags after it")
        start, end = words.index("$RUNNER_TEMP/claude-bin/claude"), words.index(">")
        # Bash also passes the words after a redirection to the command.
        self.assertEqual(words[end:], [">", "$RUNNER_TEMP/claude-review.json", "||", "code=$?"])
        return words[:start], words[start + 1:end]

    def test_the_claude_command_has_exactly_the_expected_flags(self):
        words, flags = self.command()[1], {}
        for i, word in enumerate(words):
            if word.startswith("-"):
                self.assertNotIn(word, flags, "%s is there twice" % word)
                flags[word] = True
            else:
                self.assertTrue(i and flags.get(words[i - 1]) is True, "unexpected word: %s" % word)
                flags[words[i - 1]] = word
        self.assertIn("--restricted", flags, "without --restricted, the hooks of a PR run on the runner")
        self.assertEqual(sorted(flags), sorted(self.FLAGS))
        for flag, want in self.FLAGS.items():
            if want is not None:
                self.assertEqual(flags[flag], want, flag)

    def test_claude_gets_no_actions_token_and_no_instructions_or_config_from_outside(self):
        before = self.command()[0]
        self.assertEqual(before[before.index("env"):before.index("timeout")],
                         ["env", "-u", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "-u", "ACTIONS_ID_TOKEN_REQUEST_URL"])
        self.assertIn("\n          CLAUDE_CODE_DISABLE_CLAUDE_MDS: '1'\n", self.env)
        # No other variable, for example a token, reaches Claude from the step, the job, the workflow or an earlier step.
        self.assertEqual(sorted(re.findall(r"(?m)^          ([^\s:]+):", self.env)), self.ENV)
        self.assertNotRegex(self.text, r"GITHUB_(ENV|PATH)\b")
        self.assertRegex(self.code, r"\n    env:\n      CLAUDE_REVIEW_MODEL: \S+\n    steps:\n")
        self.assertNotRegex(self.code, r"(?m)^env:")
        self.assertNotRegex(self.step, r"github\.token|\bsecrets\b")

    def test_bash_starts_claude_once_with_these_flags_and_variables(self):
        """Run the real script of the step with a fake Claude, which writes down what it gets."""
        # GitHub replaces an expression before bash reads the script, and another shell can read the script in another way.
        self.assertNotIn("${{", self.script)
        self.assertNotRegex(self.code, r"(?m)^ *(shell|defaults):")
        # jq reads its input: without that, curl can get SIGPIPE, and pipefail stops the script.
        fakes = {"curl": "echo '{}'", "jq": "cat > /dev/null; echo fake-jwt", "sleep": "exit 1", "timeout": 'shift; exec "$@"'}
        # The value of each variable is its own name, so the words that Claude gets are the words in the file.
        env = {name: "$" + name for name in self.ENV + ["CLAUDE_REVIEW_MODEL"]}
        env.update(CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fake", ACTIONS_ID_TOKEN_REQUEST_URL="fake")
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("bin", "claude-bin"):
                os.mkdir(os.path.join(tmp, name))
            fakes = {os.path.join(tmp, "bin", name): body for name, body in fakes.items()}
            out = os.path.join(tmp, "got")
            fakes[os.path.join(tmp, "claude-bin", "claude")] = (
                "{ echo CALL; printf '%%s\\n' \"$@\"; } >> '%s.args'; env > '%s.env'; cat > '%s.stdin'; echo '{}'" % (out, out, out))
            for path, body in fakes.items():
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\n%s\n" % body)
                os.chmod(path, 0o755)
            env.update(PATH=os.path.join(tmp, "bin") + ":/usr/bin:/bin", HOME=tmp, RUNNER_TEMP=tmp)
            done = subprocess.run(["/bin/bash", "-e", "-c", self.script], env=env, cwd=tmp, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(os.path.exists(out + ".args"), "the script does not start Claude")
            args, stdin = read(pathlib.Path(out + ".args")).splitlines(), read(pathlib.Path(out + ".stdin"))
            got = dict(line.split("=", 1) for line in read(pathlib.Path(out + ".env")).splitlines())
        self.assertEqual(args, ["CALL"] + self.command()[1])
        self.assertEqual(stdin, "$PROMPT")
        want = dict(env, CLAUDE_CONFIG_DIR=tmp + "/claude-config", ANTHROPIC_IDENTITY_TOKEN_FILE=tmp + "/claude-wif/identity-token")
        for name in ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL"):
            del want[name]
        shell = ("PWD", "OLDPWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING")  # bash and macOS set these
        self.assertEqual({name: value for name, value in got.items() if name not in shell}, want)

    def test_the_job_has_three_permissions_and_the_checkout_keeps_no_token(self):
        self.assertIn("\npermissions: {}\n", self.code)
        # The whole block up to the next key of the job, so a fourth line fails also when it ends with a comment.
        self.assertIn("\n    permissions:\n      contents: read\n      pull-requests: write\n      id-token: write\n    env:\n", self.code)
        self.assertEqual(self.code.count("permissions:"), 2)
        self.assertEqual(self.code.count("uses: actions/checkout@"), 1)
        self.assertRegex(code_of(self.step_with("        uses: actions/checkout@")),
                         r"\n        with:\n(          (ref|fetch-depth): .+\n)+          persist-credentials: false\s*$")


if __name__ == "__main__":
    unittest.main()
