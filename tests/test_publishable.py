"""The whole tree stays publishable: no host, address, home path or e-mail; a standard-library runtime."""

import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "ops" / "review-loop-gate"
RUNTIME = [PKG / "run_gate.py"] + sorted((PKG / "review_loop_gate").glob("*.py"))
TEXT_SUFFIXES = {".py", ".yml", ".yaml", ".md", ".txt"}

# Placeholder hosts that the tests and the documents may use.
ALLOWED_HOSTS = (
    r"github\.com/\$\{", r"github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/security/advisories", r"api\.github\.com",
    r"[a-z]+\.example\.invalid", r"127\.0\.0\.1:%d", r"example\.(?:com|org)",
    r"chatgpt\.com/codex/",  # a link in the text of a Codex review comment, copied into a fixture
)
PATTERNS = [
    ("e-mail address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    ("IP address", re.compile(r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("tailnet host", re.compile(r"\.ts\.net\b", re.I)),
    ("home path", re.compile(r"/Users/[A-Za-z0-9]|/home/[A-Za-z0-9]")),
    ("URL", re.compile(r"https?://(?!%s)[A-Za-z0-9]" % "|".join(ALLOWED_HOSTS))),
]
# Files whose own text holds the patterns or their test samples.
PATTERN_FILES = {"tests/test_publishable.py", "tests/test_sweep.py", "tests/test_dependabot_merge.py",
                 "tests/test_merge_notify.py"}
STDLIB = frozenset({"argparse", "datetime", "hashlib", "hmac", "json", "os", "re", "sys", "time", "urllib"})


def tracked_text_files():
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if path.is_file() and rel.parts[0] != ".git" and "__pycache__" not in rel.parts and path.suffix in TEXT_SUFFIXES:
            yield rel.as_posix(), path.read_text(encoding="utf-8")


class PublishableTests(unittest.TestCase):
    def test_runtime_files_are_the_expected_set(self):
        names = [p.relative_to(PKG).as_posix() for p in RUNTIME]
        self.assertIn("run_gate.py", names)
        self.assertIn("review_loop_gate/marker.py", names)
        self.assertGreaterEqual(len(names), 12)

    def test_no_host_address_home_path_or_email(self):
        seen = 0
        for rel, text in tracked_text_files():
            if rel in PATTERN_FILES:
                continue
            seen += 1
            for label, pattern in PATTERNS:
                self.assertEqual(pattern.findall(text), [], "%s: %s" % (rel, label))
        self.assertGreater(seen, 20)

    def test_patterns_fire(self):
        samples = {
            "e-mail address": "a.b@example.org",
            "IP address": "10.1.2.3",
            "tailnet host": "box.tail1a2b3c.ts.net",
            "home path": "/home/x",
            "URL": "https://hooks.example.net/x",
        }
        for label, pattern in PATTERNS:
            self.assertTrue(pattern.search(samples[label]), label)
        url = dict(PATTERNS)["URL"]
        for allowed in ("https://github.com/${GATE_REPOSITORY}.git", "https://api.github.com/repos/x/y",
                        "https://hooks.example.invalid/review-loop", "http://127.0.0.1:%d"):
            self.assertIsNone(url.search(allowed), allowed)

    def test_runtime_is_ascii(self):
        for path in RUNTIME:
            path.read_bytes().decode("ascii")

    def test_runtime_imports_only_the_standard_library_and_itself(self):
        for path in RUNTIME:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    roots = {a.name.split(".")[0] for a in node.names}
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    roots = {node.module.split(".")[0]}
                else:
                    continue
                for root in roots - {"review_loop_gate"}:
                    self.assertIn(root, STDLIB, "%s imports %s" % (path.name, root))


if __name__ == "__main__":
    unittest.main()
