import unittest

from helpers import CODEX, REPO

from review_loop_gate.decide import triage_event

REPOSITORY = {"full_name": REPO}


def comment_event(actor=CODEX, action="edited", on_pr=True, number=41):
    issue = {"number": number}
    if on_pr:
        issue["pull_request"] = {"url": "https://api.github.com/repos/x/y/pulls/41"}
    return {"action": action, "issue": issue, "comment": {"user": {"login": actor}, "body": "x"},
            "repository": REPOSITORY}


def run_event(name="Main CI", prs=({"number": 41},), action="completed"):
    return {"action": action, "workflow_run": {"name": name, "pull_requests": list(prs)},
            "repository": REPOSITORY}


class TriageTests(unittest.TestCase):
    def assertSkip(self, out, reason):
        self.assertEqual(out[0], "skip")
        self.assertEqual((out[1]["decision"], out[1]["reason"]), ("skip", reason))

    def test_codex_comment_created_or_edited_targets_the_pr(self):
        self.assertEqual(triage_event("issue_comment", comment_event()), ("target", 41))
        self.assertEqual(triage_event("issue_comment", comment_event(action="created")), ("target", 41))

    def test_comment_from_anyone_else_is_untrusted(self):
        self.assertSkip(triage_event("issue_comment", comment_event(actor="alice")),
                        "untrusted_comment_author")
        self.assertSkip(triage_event("issue_comment", comment_event(actor=None)),
                        "untrusted_comment_author")

    def test_comment_on_a_plain_issue_or_deleted_is_ignored(self):
        self.assertSkip(triage_event("issue_comment", comment_event(on_pr=False)), "not_pull_request")
        self.assertSkip(triage_event("issue_comment", comment_event(action="deleted")),
                        "unsupported_event")

    def test_pull_request_actions(self):
        for action in ("opened", "synchronize", "reopened", "ready_for_review", "closed"):
            ev = {"action": action, "pull_request": {"number": 7}, "repository": REPOSITORY}
            self.assertEqual(triage_event("pull_request", ev), ("target", 7))
        ev = {"action": "labeled", "pull_request": {"number": 7}, "repository": REPOSITORY}
        self.assertSkip(triage_event("pull_request", ev), "unsupported_event")

    def test_workflow_run_for_exactly_one_pr(self):
        self.assertEqual(triage_event("workflow_run", run_event()), ("target", 41))
        self.assertSkip(triage_event("workflow_run", run_event(prs=())), "no_single_pull_request")
        self.assertSkip(triage_event("workflow_run", run_event(prs=({"number": 1}, {"number": 2}))),
                        "no_single_pull_request")
        self.assertSkip(triage_event("workflow_run", run_event(action="requested")), "unsupported_event")

    def test_own_workflow_runs_are_ignored_to_avoid_recursion(self):
        out = triage_event("workflow_run", run_event(name="Review Loop"),
                           own_workflow_names=["Review Loop"])
        self.assertSkip(out, "own_workflow_run")

    def test_other_events_are_unsupported(self):
        self.assertSkip(triage_event("push", {"repository": REPOSITORY}), "unsupported_event")
        self.assertSkip(triage_event("issue_comment", None), "unsupported_event")
        self.assertSkip(triage_event("pull_request", {"action": "opened", "pull_request": {"number": True}}),
                        "not_pull_request")


if __name__ == "__main__":
    unittest.main()
