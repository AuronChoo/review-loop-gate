import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest

from helpers import (
    API, CODEX, HEAD, NEW, OLD, PR, REPO, FakeHttp, check_run, codex_body, marker, runtime_signing_key,
    runtime_token, runtime_webhook_key, runtime_webhook_url, sent_payload, workflow,
)
from review_loop_gate.signature import sign, wrap

import run_gate


class Runner:
    def __init__(self, test, http, event_name, event, has_webhook=True, webhook=None, signing_key=None,
                 webhook_key=None):
        self.dir = tempfile.mkdtemp(prefix="review-loop-test-")
        test.addCleanup(shutil.rmtree, self.dir, True)
        self.http = http
        self.token = runtime_token()
        self.webhook = webhook
        self.signing_key = runtime_signing_key() if signing_key is None else signing_key
        self.webhook_key = runtime_webhook_key() if webhook_key is None else webhook_key
        event_path = os.path.join(self.dir, "event.json")
        with open(event_path, "w", encoding="utf-8") as fh:
            json.dump(event, fh)
        self.env = {
            "GITHUB_EVENT_NAME": event_name,
            "GITHUB_EVENT_PATH": event_path,
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_API_URL": API,
            "GH_TOKEN": self.token,
            "HAS_WEBHOOK": "true" if has_webhook else "false",
            "REVIEW_LOOP_OWN_WORKFLOWS": "Review Loop",
            "REVIEW_LOOP_OWNER": "alpha",
            "GITHUB_OUTPUT": os.path.join(self.dir, "output"),
            "GITHUB_STEP_SUMMARY": os.path.join(self.dir, "summary"),
        }
        self.decision = os.path.join(self.dir, "decision.json")
        self.out = ""

    def _main(self, argv, env):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = run_gate.main(argv, env, self.http)
        self.out += buf.getvalue()
        return code

    def decide(self):
        code = self._main(["decide", "--out", self.decision], self.env)
        with open(self.decision, encoding="utf-8") as fh:
            return code, json.load(fh)

    def outputs(self):
        with open(self.env["GITHUB_OUTPUT"], encoding="utf-8") as fh:
            return fh.read().splitlines()

    def deliver(self):
        env = dict(self.env)
        env.pop("HAS_WEBHOOK")
        if self.webhook:
            env["REVIEW_LOOP_WEBHOOK"] = self.webhook
        if self.signing_key:
            env["REVIEW_LOOP_SIGNING_KEY"] = self.signing_key
        if self.webhook_key:
            env["REVIEW_LOOP_WEBHOOK_KEY"] = self.webhook_key
        return self._main(["deliver", "--in", self.decision], env)


def comment_event(actor=CODEX):
    return {"action": "edited", "repository": {"full_name": REPO},
            "issue": {"number": PR, "pull_request": {}},
            "comment": {"user": {"login": actor}, "body": "x"}}


def ci_done_event():
    return {"action": "completed", "repository": {"full_name": REPO},
            "workflow_run": {"name": "Main CI", "pull_requests": [{"number": PR}]}}


class EndToEndTests(unittest.TestCase):
    def assertNoSecrets(self, r):
        self.assertNotIn(r.token, r.out)
        self.assertNotIn(r.signing_key or "\0", r.out)
        self.assertNotIn(r.webhook_key or "\0", r.out)
        if r.webhook:
            self.assertNotIn(r.webhook, r.out)
            self.assertNotIn(r.webhook.rsplit("/", 1)[1], r.out)

    def test_g6_not_completed_dies_in_the_action(self):
        http = FakeHttp(comments=[{"user": {"login": CODEX}, "body": codex_body(marker(status="in_progress"))}])
        r = Runner(self, http, "issue_comment", comment_event())
        code, rec = r.decide()
        self.assertEqual(code, 0)
        self.assertEqual((rec["decision"], rec["reason"]), ("skip", "codex_review_in_progress"))
        self.assertEqual(r.outputs(), ["post=false"])
        self.assertFalse([c for c in http.calls if c[0] == "POST"])
        self.assertNoSecrets(r)

    def test_g6_sha_not_live_dies_in_the_action(self):
        http = FakeHttp(comments=[{"user": {"login": CODEX}, "body": codex_body(marker(sha=OLD[:12]))}])
        r = Runner(self, http, "workflow_run", ci_done_event())
        code, rec = r.decide()
        self.assertEqual((code, rec["reason"], r.outputs()), (0, "summary_for_older_sha", ["post=false"]))

    def test_human_comment_is_skipped_without_any_api_call(self):
        http = FakeHttp()
        r = Runner(self, http, "issue_comment", comment_event(actor="alice"))
        code, rec = r.decide()
        self.assertEqual((code, rec["reason"], rec["repo"]), (0, "untrusted_comment_author", REPO))
        self.assertEqual(http.calls, [])

    def test_closed_and_fork_prs_skip(self):
        for kw, reason in (({"state": "closed", "merged": True}, "pr_closed"), ({"fork": True}, "pr_from_fork")):
            http = FakeHttp(**kw)
            r = Runner(self, http, "pull_request", {"action": "closed", "pull_request": {"number": PR}})
            code, rec = r.decide()
            self.assertEqual((code, rec["reason"]), (0, reason))
            self.assertEqual(len(http.calls), 1)

    def test_notify_posts_once_across_reruns(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url)
        for attempt in range(3):
            r = Runner(self, http, "issue_comment", comment_event(), webhook=url)
            code, rec = r.decide()
            self.assertEqual((code, rec["decision"]), (0, "notify_owner"))
            self.assertEqual(r.outputs(), ["post=true"])
            self.assertEqual(r.deliver(), 0)
            self.assertIn("posted" if attempt == 0 else "duplicate", r.out)
            self.assertNoSecrets(r)
        self.assertEqual(len(http.posts), 1)
        body = sent_payload(http.posts[0][1])
        self.assertEqual((body["owner"], body["kind"], body["head_sha"]), ("alpha", "codex_done", HEAD))

    def test_own_status_does_not_turn_ci_pending_or_red(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url, check_runs=[
            {"id": 1, "name": "ci-stage-a", "status": "completed", "conclusion": "success"},
            {"id": 2, "name": "review-loop / review-loop-gate", "status": "in_progress", "conclusion": None},
        ])
        r = Runner(self, http, "workflow_run", ci_done_event(), webhook=url)
        self.assertEqual(r.decide()[1]["reason"], "codex_completed_ci_green")
        self.assertEqual(r.deliver(), 0)
        r2 = Runner(self, http, "workflow_run", ci_done_event(), webhook=url)
        self.assertEqual(http.written()[0]["context"], "review-loop/notify_owner")
        self.assertEqual(r2.decide()[1]["ci"], "green")

    def test_no_checks_yet_skips_without_a_record_and_the_later_green_still_posts(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url, check_runs=[])
        r = Runner(self, http, "issue_comment", comment_event(), webhook=url)
        code, rec = r.decide()
        self.assertEqual((code, rec["decision"], rec["reason"]), (0, "skip", "ci_pending"))
        self.assertEqual(r.outputs(), ["post=false"])
        self.assertEqual(([c for c in http.calls if c[0] == "POST"], http.store), ([], {}))

        http.check_runs[HEAD] = [check_run()]
        r2 = Runner(self, http, "workflow_run", ci_done_event(), webhook=url)
        self.assertEqual(r2.decide()[1]["reason"], "codex_completed_ci_green")
        self.assertEqual(r2.deliver(), 0)
        self.assertIn("posted", r2.out)
        self.assertEqual(len(http.posts), 1)

    def test_head_moved_or_pr_closed_before_post_is_a_green_no_op(self):
        for change in ({"head": NEW}, {"state": "closed"}):
            url = runtime_webhook_url()
            http = FakeHttp(webhook_url=url)
            r = Runner(self, http, "issue_comment", comment_event(), webhook=url)
            self.assertEqual(r.decide()[1]["decision"], "notify_owner")
            for key, value in change.items():
                setattr(http, key, value)
            self.assertEqual(r.deliver(), 0)
            self.assertIn("stale", r.out)
            self.assertEqual((http.posts, http.store), ([], {}))

    def test_missing_secret_is_a_green_skip(self):
        http = FakeHttp()
        r = Runner(self, http, "issue_comment", comment_event(), has_webhook=False)
        code, rec = r.decide()
        self.assertEqual((code, rec["reason"], rec["would_decide"]), (0, "webhook_unconfigured", "notify_owner"))
        self.assertEqual(r.outputs(), ["post=false"])

    def test_deliver_without_secret_exits_zero(self):
        http = FakeHttp()
        r = Runner(self, http, "issue_comment", comment_event())
        r.decide()
        self.assertEqual(r.deliver(), 0)
        self.assertIn("unconfigured", r.out)
        self.assertEqual([c for c in http.calls if c[0] == "POST"], [])

    def test_api_failure_is_red_and_quiet(self):
        http = FakeHttp(repo="acme/other")
        r = Runner(self, http, "issue_comment", comment_event())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = run_gate.main(["decide", "--out", r.decision], r.env, http)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 404", buf.getvalue())
        self.assertNotIn(r.token, buf.getvalue())

    def test_failed_post_is_red_without_leaking(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url)
        http.fail.add("webhook")
        r = Runner(self, http, "issue_comment", comment_event(), webhook=url)
        r.decide()
        self.assertEqual(r.deliver(), 1)
        self.assertIn("post_failed", r.out)
        self.assertNoSecrets(r)

    def test_webhook_without_signing_key_is_red_and_never_posts(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url)
        r = Runner(self, http, "issue_comment", comment_event(), webhook=url, signing_key="")
        r.decide()
        self.assertEqual(r.deliver(), 1)
        self.assertIn("unsigned_refused", r.out)
        self.assertEqual(http.posts, [])
        self.assertNoSecrets(r)

    def test_webhook_without_webhook_key_is_red_and_never_posts(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url)
        r = Runner(self, http, "issue_comment", comment_event(), webhook=url, webhook_key="")
        r.decide()
        calls = len(http.calls)
        self.assertEqual(r.deliver(), 1)
        self.assertIn("unauthenticated_refused", r.out)
        self.assertEqual(http.calls[calls:], [])
        self.assertEqual(http.posts, [])
        self.assertNoSecrets(r)

    def test_signed_post_verifies_with_the_cli(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url)
        r = Runner(self, http, "issue_comment", comment_event(), webhook=url)
        r.decide()
        self.assertEqual(r.deliver(), 0)
        self.assertNoSecrets(r)
        headers, body = http.posts[0]
        self.assertEqual(headers["Authorization"], "Bearer " + r.webhook_key)
        self.assertNotIn("X-Automation-Key", headers)
        self.assertNotIn(r.signing_key, json.dumps(headers))
        self.assertNotIn(r.token, json.dumps(headers))
        env_path = os.path.join(r.dir, "envelope")
        with open(env_path, "wb") as fh:
            fh.write(body)
        env = {"REVIEW_LOOP_SIGNING_KEY": r.signing_key}
        r.out = ""
        self.assertEqual(r._main(["verify", "--envelope", "--body", env_path], env), 0)
        self.assertEqual(r.out, "ok\n")
        r.out = ""
        self.assertEqual(r._main(["verify", "--envelope", "--body", env_path], dict(env, REVIEW_LOOP_SIGNING_KEY=runtime_signing_key())), 1)
        self.assertEqual(r.out, "bad_signature\n")
        r.out = ""
        self.assertEqual(r._main(["verify", "--envelope", "--body", env_path], dict(env, REVIEW_LOOP_SIGNING_KEY=r.webhook_key)), 1)
        self.assertEqual(r.out, "bad_signature\n")

        body_path = os.path.join(r.dir, "body")
        with open(body_path, "wb") as fh:
            fh.write(json.loads(body)["payload"].encode("utf-8"))
        env = dict(env, REVIEW_LOOP_TIMESTAMP=headers["X-Review-Loop-Timestamp"],
                   REVIEW_LOOP_SIGNATURE=headers["X-Review-Loop-Signature"])
        r.out = ""
        self.assertEqual(r._main(["verify", "--body", body_path], env), 0)
        self.assertEqual(r.out, "ok\n")

    def test_owner_and_cc_come_from_the_workflow_inputs(self):
        url = runtime_webhook_url()
        http = FakeHttp(webhook_url=url)
        r = Runner(self, http, "issue_comment", comment_event(), webhook=url)
        r.env.update(REVIEW_LOOP_OWNER=" beta ", REVIEW_LOOP_CC=" gamma , b-2 ")
        code, rec = r.decide()
        self.assertEqual((code, rec["owner"], rec["cc"]), (0, "beta", ["gamma", "b-2"]))
        self.assertEqual(r.deliver(), 0)
        self.assertEqual(sent_payload(http.posts[0][1])["cc"], ["gamma", "b-2"])

    def test_missing_or_invalid_owner_input_skips(self):
        for owner, cc in ((None, ""), ("", ""), ("Bad Owner", ""), ("alpha", "ok,NOPE"), ("alpha", "gamma,,other"),
                          ("alpha", "gamma, ,other"), ("alpha", "gamma,"), ("alpha", ",gamma"), ("alpha", ",")):
            http = FakeHttp()
            r = Runner(self, http, "issue_comment", comment_event())
            r.env.pop("REVIEW_LOOP_OWNER")
            if owner is not None:
                r.env["REVIEW_LOOP_OWNER"] = owner
            r.env["REVIEW_LOOP_CC"] = cc
            code, rec = r.decide()
            self.assertEqual((code, rec["decision"], rec["reason"]), (0, "skip", "owner_unknown"), (owner, cc))
            self.assertEqual(r.outputs(), ["post=false"])

    def test_empty_cc_input_means_no_cc(self):
        for cc in (None, "", "   "):
            r = Runner(self, FakeHttp(), "issue_comment", comment_event())
            if cc is not None:
                r.env["REVIEW_LOOP_CC"] = cc
            code, rec = r.decide()
            self.assertEqual((code, rec["decision"], rec["owner"], rec["cc"]), (0, "notify_owner", "alpha", []), cc)


class NoCiTests(unittest.TestCase):
    def runner(self, http, url):
        return Runner(self, http, "issue_comment", comment_event(), webhook=url)

    def test_repo_without_any_other_workflow_notifies_with_ci_none(self):
        url = runtime_webhook_url()
        wfs = [workflow("Review Loop"), workflow("Old CI", state="disabled_manually"),
               workflow("Inactive", state="disabled_inactivity")]
        http = FakeHttp(webhook_url=url, check_runs=[], workflows=wfs)
        r = self.runner(http, url)
        code, rec = r.decide()
        self.assertEqual((code, rec["decision"], rec["reason"], rec["ci"]), (0, "notify_owner", "codex_completed_no_ci", "none"))
        self.assertEqual(r.deliver(), 0)
        sent = sent_payload(http.posts[0][1])
        self.assertEqual((sent["ci"], sent["decision"]), ("none", "notify_owner"))
        self.assertEqual(len(http.posts), 1)

    def test_no_workflows_at_all_and_own_check_only_is_ci_none(self):
        own = [check_run("review-loop / review-loop-gate", status="in_progress", conclusion=None)]
        http = FakeHttp(check_runs=own, workflows=[])
        r = Runner(self, http, "issue_comment", comment_event())
        self.assertEqual(r.decide()[1]["ci"], "none")

    def test_another_active_workflow_means_ci_is_still_pending(self):
        http = FakeHttp(check_runs=[], workflows=[workflow("Review Loop"), workflow("Tests")])
        rec = Runner(self, http, "issue_comment", comment_event()).decide()[1]
        self.assertEqual((rec["decision"], rec["reason"]), ("skip", "ci_pending"))

    def test_only_dependabot_dynamic_workflows_are_ignored(self):
        wfs = [workflow("Review Loop", path=".github/workflows/review-loop.yml"),
               workflow("Dependabot Updates", path="dynamic/dependabot/dependabot-updates"),
               workflow("Dependabot Auto", path="dynamic/dependabot/other")]
        http = FakeHttp(check_runs=[], workflows=wfs)
        self.assertEqual(Runner(self, http, "issue_comment", comment_event()).decide()[1]["ci"], "none")

    def test_other_active_dynamic_workflows_count_as_pending(self):
        for path in ("dynamic/github-code-scanning/codeql",
                     "dynamic/dependency-graph/auto-submission",
                     "dynamic/copilot-pull-request-reviewer/copilot-pull-request-reviewer",
                     "dynamic/dependabotx/y"):
            wfs = [workflow("Review Loop", path=".github/workflows/review-loop.yml"),
                   workflow("Dependabot Updates", path="dynamic/dependabot/dependabot-updates"),
                   workflow("Managed", path=path)]
            http = FakeHttp(check_runs=[], workflows=wfs)
            rec = Runner(self, http, "issue_comment", comment_event()).decide()[1]
            self.assertEqual((rec["decision"], rec["reason"], rec["ci"]), ("skip", "ci_pending", "pending"), path)

    def test_disabled_codeql_dynamic_workflow_is_ci_none(self):
        wfs = [workflow("CodeQL", state="disabled_manually", path="dynamic/github-code-scanning/codeql")]
        http = FakeHttp(check_runs=[], workflows=wfs)
        self.assertEqual(Runner(self, http, "issue_comment", comment_event()).decide()[1]["ci"], "none")

    def test_pr_adding_a_workflow_is_pending(self):
        for status in ("added", "modified", "renamed", "removed"):
            files = [{"filename": "README.md", "status": "modified"},
                     {"filename": ".github/workflows/ci.yml", "status": status}]
            http = FakeHttp(check_runs=[], workflows=[workflow("Review Loop")], files=files)
            rec = Runner(self, http, "issue_comment", comment_event()).decide()[1]
            self.assertEqual((rec["decision"], rec["reason"], rec["ci"]), ("skip", "ci_pending", "pending"), status)

    def test_pr_touching_only_other_files_is_ci_none(self):
        files = [{"filename": "README.md", "status": "added"},
                 {"filename": ".github/dependabot.yml", "status": "added"},
                 {"filename": "docs/.github/workflows/x.yml", "status": "added"}]
        http = FakeHttp(check_runs=[], workflows=[workflow("Review Loop")], files=files)
        self.assertEqual(Runner(self, http, "issue_comment", comment_event()).decide()[1]["ci"], "none")

    def test_pr_files_are_read_across_pages(self):
        files = [{"filename": "f%d" % i, "status": "added"} for i in range(100)]
        http = FakeHttp(check_runs=[], workflows=[workflow("Review Loop")], files=files)
        real = http.__call__

        def paged_http(method, url, headers, body=None):
            if "/files?" in url and "page=2" in url:
                return 200, json.dumps([{"filename": ".github/workflows/ci.yml", "status": "added"}]).encode()
            return real(method, url, headers, body)

        r = Runner(self, paged_http, "issue_comment", comment_event())
        self.assertEqual(r.decide()[1]["ci"], "pending")

    def test_unreadable_or_odd_pr_files_are_ci_unknown(self):
        cases = [("fail", None), ("shape", [{"filename": 3}]), ("shape", ["x"]), ("shape", [{}])]
        for kind, files in cases:
            http = FakeHttp(check_runs=[], workflows=[workflow("Review Loop")], files=files)
            if kind == "fail":
                http.fail.add("files")
            r = Runner(self, http, "issue_comment", comment_event())
            code, rec = r.decide()
            self.assertEqual((code, rec["decision"], rec["reason"], rec["ci"]), (0, "skip", "ci_unknown", "unknown"), files)
            self.assertEqual(r.outputs(), ["post=false"])

    def test_one_active_repo_workflow_beside_dynamic_ones_is_pending(self):
        wfs = [workflow("Dependabot Updates", path="dynamic/dependabot/dependabot-updates"),
               workflow("X", path=".github/workflows/x.yml")]
        http = FakeHttp(check_runs=[], workflows=wfs)
        rec = Runner(self, http, "issue_comment", comment_event()).decide()[1]
        self.assertEqual((rec["decision"], rec["reason"]), ("skip", "ci_pending"))

    def test_disabled_repo_workflow_beside_dynamic_ones_is_ci_none(self):
        wfs = [workflow("Dependabot Updates", path="dynamic/dependabot/dependabot-updates"),
               workflow("X", state="disabled_manually", path=".github/workflows/x.yml")]
        http = FakeHttp(check_runs=[], workflows=wfs)
        self.assertEqual(Runner(self, http, "issue_comment", comment_event()).decide()[1]["ci"], "none")

    def test_non_string_path_counts_as_not_dependabot(self):
        http = FakeHttp(check_runs=[], workflows=[workflow("Odd", path=["dynamic/x"])])
        self.assertEqual(Runner(self, http, "issue_comment", comment_event()).decide()[1]["reason"], "ci_pending")

    def test_unreadable_workflow_list_fails_closed(self):
        http = FakeHttp(check_runs=[], workflows=[])
        http.fail.add("workflows")
        r = Runner(self, http, "issue_comment", comment_event())
        code, rec = r.decide()
        self.assertEqual((code, rec["decision"], rec["reason"]), (0, "skip", "ci_unknown"))
        self.assertEqual(r.outputs(), ["post=false"])

    def test_own_workflow_names_come_from_the_recursion_guard_input(self):
        http = FakeHttp(check_runs=[], workflows=[workflow("Gate Caller")])
        r = Runner(self, http, "issue_comment", comment_event())
        self.assertEqual(r.decide()[1]["reason"], "ci_pending")
        r = Runner(self, http, "issue_comment", comment_event())
        r.env["REVIEW_LOOP_OWN_WORKFLOWS"] = "Review Loop, Gate Caller"
        self.assertEqual(r.decide()[1]["ci"], "none")

    def test_a_later_real_check_takes_precedence(self):
        for conclusion, want in (("success", ("notify_owner", "green")), ("failure", ("notify_failure", "red"))):
            http = FakeHttp(check_runs=[], workflows=[])
            http.check_runs[HEAD] = [check_run("external-ci", conclusion=conclusion)]
            rec = Runner(self, http, "issue_comment", comment_event()).decide()[1]
            self.assertEqual((rec["decision"], rec["ci"]), want)
            self.assertNotIn("/actions/workflows", " ".join(u for _m, u in http.calls))
        http = FakeHttp(check_runs=[], workflows=[], statuses=[{"id": 1, "context": "ext", "state": "pending"}])
        self.assertEqual(Runner(self, http, "issue_comment", comment_event()).decide()[1]["reason"], "ci_pending")


class VerifyCliTests(unittest.TestCase):
    def setUp(self):
        self.r = Runner(self, FakeHttp(), "issue_comment", comment_event())
        self.body = os.path.join(self.r.dir, "body")
        with open(self.body, "wb") as fh:
            fh.write(b'{"a":1}')

    def run_verify(self, env, *flags):
        self.r.out = ""
        code = self.r._main(["verify", "--body", self.body, *flags], env)
        return code, self.r.out

    def test_flags_override_env_and_only_the_reason_is_printed(self):
        key = runtime_signing_key()
        ts, sig = sign(b'{"a":1}', key)
        env = {"REVIEW_LOOP_SIGNING_KEY": key}
        self.assertEqual(self.run_verify(env, "--timestamp", ts, "--signature", sig), (0, "ok\n"))
        stale = str(int(ts) - 301)
        self.assertEqual(self.run_verify(env, "--timestamp", stale, "--signature", sig), (1, "expired\n"))
        self.assertEqual(self.run_verify({}, "--timestamp", ts, "--signature", sig), (1, "missing_key\n"))
        self.assertEqual(self.run_verify(env), (1, "missing_timestamp\n"))
        self.assertEqual(self.run_verify(env, "--timestamp", ts), (1, "missing_signature\n"))
        self.assertEqual(self.run_verify(env, "--timestamp", ts, "--signature", sig[7:]), (1, "bad_signature\n"))
        self.assertEqual(self.r.http.calls, [])

    def test_envelope_mode_reads_everything_from_the_body(self):
        key = runtime_signing_key()
        env = {"REVIEW_LOOP_SIGNING_KEY": key}
        with open(self.body, "wb") as fh:
            fh.write(wrap(b'{"a":1}', key))
        self.assertEqual(self.run_verify(env, "--envelope"), (0, "ok\n"))
        self.assertEqual(self.run_verify({}, "--envelope"), (1, "missing_key\n"))
        self.assertEqual(self.run_verify({"REVIEW_LOOP_SIGNING_KEY": runtime_signing_key()}, "--envelope"),
                         (1, "bad_signature\n"))
        with open(self.body, "wb") as fh:
            fh.write(wrap(b'{"a":1}', key, now=int(sign(b"", key)[0]) - 301))
        self.assertEqual(self.run_verify(env, "--envelope"), (1, "expired\n"))
        with open(self.body, "wb") as fh:
            fh.write(b'{"a":1}')
        self.assertEqual(self.run_verify(env, "--envelope"), (1, "bad_envelope\n"))
        self.assertEqual(self.r.http.calls, [])

    def test_envelope_mode_rejects_header_flags(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            self.run_verify({}, "--envelope", "--timestamp", "1")
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
