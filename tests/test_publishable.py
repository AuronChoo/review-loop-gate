"""The whole tree stays publishable: only placeholder hosts, no address, home path or e-mail; a standard-library runtime."""

import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "ops" / "review-loop-gate"
RUNTIME = [PKG / "run_gate.py"] + sorted((PKG / "review_loop_gate").glob("*.py"))
TEXT_SUFFIXES = {".py", ".yml", ".yaml", ".md", ".txt"}

# Every host name in the tree must be one of these, as a whole name: no extra label before or after.
ALLOWED_HOSTS = frozenset({
    "github.com", "api.github.com",       # the public service that the gate reads
    "chatgpt.com",                        # a link in the text of a Codex review comment, copied into a fixture
    "api.anthropic.com",                  # the token audience in claude-pr-review.yml
    "registry.npmjs.org",                 # the source of the pinned Claude Code package in claude-pr-review.yml
    "example.com", "example.org",         # reserved for documentation
    "127.0.0.1",                          # the loopback servers of the transport tests
    "hook.invalid",                       # test receivers below the reserved .invalid name
    "hooks.example.invalid", "origin.example.invalid", "elsewhere.example.invalid",
})
SUFFIXES = "com|net|org|io|dev|app|ai|sh|cloud|internal|local|lan|corp|invalid"
PATTERNS = [
    ("e-mail address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    ("IP address", re.compile(r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("home path", re.compile(r"/Users/[A-Za-z0-9]|/home/[A-Za-z0-9]")),
]
# A host with a scheme, whatever its last label is.
URL_HOST = re.compile(r"https?://([A-Za-z0-9.-]+)")
# A host with no scheme: at least 2 labels and a common last label.
BARE_HOST = re.compile(r"(?<![A-Za-z0-9_.@/-])((?:[A-Za-z0-9-]+\.)+(?:%s))(?![A-Za-z0-9_-]|\.[A-Za-z0-9])" % SUFFIXES, re.I)
SELF = "tests/test_publishable.py"  # holds the samples that make the patterns fire


def hosts(text):
    found = {m.group(1).rstrip(".").lower() for m in URL_HOST.finditer(text)}
    found |= {m.group(1).lower() for m in BARE_HOST.finditer(text)}
    return found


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

    def test_no_address_home_path_or_email(self):
        seen = 0
        for rel, text in tracked_text_files():
            if rel == SELF:
                continue
            seen += 1
            for label, pattern in PATTERNS:
                self.assertEqual(pattern.findall(text), [], "%s: %s" % (rel, label))
        self.assertGreater(seen, 20)

    def test_every_host_name_is_an_allowed_placeholder(self):
        for rel, text in tracked_text_files():
            if rel != SELF:
                self.assertEqual(sorted(hosts(text) - ALLOWED_HOSTS), [], rel)

    def test_patterns_fire(self):
        samples = {"e-mail address": "a.b@example.org", "IP address": "10.1.2.3", "home path": "/home/x"}
        for label, pattern in PATTERNS:
            self.assertTrue(pattern.search(samples[label]), label)
        for text, want in (
            ("https://hooks.example.net/x", {"hooks.example.net"}),
            ("http://build-box:8080/x", {"build-box"}),                      # one label, with a scheme
            ("https://api.github.com.evil.example.net/", {"api.github.com.evil.example.net"}),  # suffix added
            ("https://evil-api.github.com/", {"evil-api.github.com"}),      # label added in front
            ("connect to box.example.ts.net now", {"box.example.ts.net"}),  # no scheme
            ("ssh build.corp", {"build.corp"}),
            ("https://github.com/${GATE_REPOSITORY}.git", {"github.com"}),
            ("see run_gate.py and README.md", set()),
        ):
            self.assertEqual(hosts(text), want, text)
            self.assertEqual(bool(hosts(text) - ALLOWED_HOSTS), text not in ("https://github.com/${GATE_REPOSITORY}.git",
                                                                        "see run_gate.py and README.md"), text)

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
