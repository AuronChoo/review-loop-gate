import contextlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

import run_gate  # noqa: E402
from review_loop_gate import model  # noqa: E402
from review_loop_gate.decide import decide_pr_event, triage_event  # noqa: E402
from review_loop_gate.deliver import deliver  # noqa: E402
from review_loop_gate.payload import EVENT_ID_RE, build_payload, event_id  # noqa: E402
from review_loop_gate.signature import unwrap  # noqa: E402

REPO = "acme/widgets"
HEAD = "a" * 40
MOVED = "c" * 40
MERGE = "d" * 40
FORK = "someone/widgets"
HOOK = "https://hook.invalid/x"
SIGNING = "s" * 40
WEBKEY = "w" * 40
DISABLED_AT = "2026-01-02T03:04:05Z"
EVENT_ID_SHAPE = re.compile(r"\Arl1:[a-z_]+:[0-9]+:[0-9a-f]{12}:[0-9a-f]{20}\Z")


def raw_pr(state="open", merged=False, head=HEAD, head_repo=REPO, **kw):
    pr = {
        "number": 7,
        "state": state,
        "draft": False,
        "merged": merged,
        "merged_at": "2026-01-02T04:00:00Z" if merged else None,
        "merged_by": {"login": "approver"} if merged else None,
        "merge_commit_sha": MERGE,
        "updated_at": DISABLED_AT,
        "head": {"sha": head, "repo": {"full_name": head_repo} if head_repo else None},
        "base": {"repo": {"full_name": REPO}},
    }
    pr.update(kw)
    return pr


def merged_event(**kw):
    return {
        "action": "closed",
        "number": 7,
        "repository": {"full_name": REPO},
        "sender": {"login": "sender-login"},
        "pull_request": raw_pr(state="closed", merged=True, **kw),
    }


def disabled_event(updated_at=DISABLED_AT, **kw):
    return {
        "action": "auto_merge_disabled",
        "number": 7,
        "repository": {"full_name": REPO},
        "sender": {"login": "approver"},
        "reason": "Base branch was modified",
        "pull_request": raw_pr(updated_at=updated_at, **kw),
    }


def live_facts(state="open", head=HEAD, webhook=True, from_fork=False):
    return {
        "repo": REPO,
        "pr": 7,
        "head_sha": head,
        "pr_state": state,
        "draft": False,
        "from_fork": from_fork,
        "webhook_configured": webhook,
    }


def triaged(event):
    verdict, value = triage_event("pull_request", event)
    assert verdict == "pr_event", (verdict, value)
    return value


def rec_for(event, state, owner="alpha", cc=("beta",), webhook=True, head=HEAD):
    pr, decision, pr_event = triaged(event)
    return decide_pr_event(live_facts(state=state, head=head, webhook=webhook), decision, pr_event, owner, cc)


class Triage(unittest.TestCase):
    def test_closed_and_merged_is_a_merge_event(self):
        pr, decision, pr_event = triaged(merged_event())
        self.assertEqual((pr, decision), (7, model.NOTIFY_MERGED))
        self.assertEqual(pr_event["merge_commit_sha"], MERGE)
        self.assertEqual(pr_event["actor"], "approver")

    def test_merge_actor_falls_back_to_sender(self):
        event = merged_event()
        event["pull_request"]["merged_by"] = None
        self.assertEqual(triaged(event)[2]["actor"], "sender-login")

    def test_closed_not_merged_stays_on_the_existing_path(self):
        event = merged_event()
        event["pull_request"].update(merged=False, merged_at=None)
        self.assertEqual(triage_event("pull_request", event), ("target", 7))

    def test_auto_merge_disabled_is_accepted(self):
        pr, decision, pr_event = triaged(disabled_event())
        self.assertEqual((pr, decision), (7, model.NOTIFY_AUTO_MERGE_DISABLED))
        self.assertEqual(pr_event["at"], DISABLED_AT)
        self.assertEqual(pr_event["actor"], "approver")
        self.assertEqual(pr_event["reason"], "Base branch was modified")

    def test_fork_prs_stay_skipped(self):
        for event in (merged_event(head_repo=FORK), disabled_event(head_repo=FORK), disabled_event(head_repo=None)):
            verdict, rec = triage_event("pull_request", event)
            self.assertEqual(verdict, "skip")
            self.assertEqual((rec["decision"], rec["reason"], rec["pr"]), (model.SKIP, "pr_from_fork", 7))

    def test_other_actions_unchanged(self):
        event = disabled_event()
        event["action"] = "auto_merge_enabled"
        self.assertEqual(triage_event("pull_request", event)[1]["reason"], "unsupported_event")
        event["action"] = "synchronize"
        self.assertEqual(triage_event("pull_request", event), ("target", 7))


class DecideAndPayload(unittest.TestCase):
    def test_merged_record_and_payload(self):
        rec = rec_for(merged_event(), "merged")
        self.assertEqual(
            (rec["decision"], rec["reason"], rec["kind"], rec["ci"]),
            (model.NOTIFY_MERGED, "pr_merged", "merged", model.CI_NOT_APPLICABLE),
        )
        self.assertEqual((rec["owner"], rec["cc"], rec["head_sha"], rec["findings"]), ("alpha", ["beta"], HEAD, {}))
        payload = build_payload(rec)
        self.assertEqual(payload["schema"], "review-loop-webhook.v1")
        self.assertEqual(payload["kind"], "merged")
        self.assertTrue(EVENT_ID_RE.match(payload["event_id"]))
        self.assertTrue(EVENT_ID_SHAPE.match(payload["event_id"]))
        self.assertTrue(payload["event_id"].startswith("rl1:notify_merged:7:aaaaaaaaaaaa:"))
        self.assertIn("merged as " + MERGE, payload["summary"])
        self.assertIn("by approver", payload["summary"])
        self.assertEqual(payload["pr_event"]["merge_commit_sha"], MERGE)
        self.assertEqual(payload["pr_event"]["actor"], "approver")
        self.assertEqual(payload["why"], {"codes": ["pr_merged"], "detail": None})

    def test_auto_merge_disabled_record_and_payload(self):
        rec = rec_for(disabled_event(), "open")
        self.assertEqual(
            (rec["decision"], rec["reason"], rec["kind"], rec["ci"]),
            (model.NOTIFY_AUTO_MERGE_DISABLED, "pr_auto_merge_disabled", "auto_merge_disabled", "n/a"),
        )
        payload = build_payload(rec)
        self.assertEqual((payload["schema"], payload["kind"]), ("review-loop-webhook.v1", "auto_merge_disabled"))
        self.assertTrue(EVENT_ID_RE.match(payload["event_id"]))
        self.assertIn("auto-merge disabled", payload["summary"])
        self.assertEqual(payload["pr_event"]["at"], DISABLED_AT)

    def test_codex_payload_has_no_pr_event_field(self):
        rec = model.record(model.NOTIFY_OWNER, "codex_completed_ci_green", repo=REPO, pr=7, head_sha=HEAD, owner="alpha", ci="green")
        self.assertNotIn("pr_event", rec)
        self.assertNotIn("pr_event", build_payload(rec))

    def test_live_state_must_match(self):
        self.assertEqual(rec_for(merged_event(), "open")["reason"], "pr_not_merged")
        self.assertEqual(rec_for(merged_event(), "closed")["reason"], "pr_not_merged")
        self.assertEqual(rec_for(disabled_event(), "closed")["reason"], "pr_closed")
        self.assertEqual(rec_for(disabled_event(), "merged")["reason"], "pr_closed")
        self.assertEqual(rec_for(disabled_event(), "open", head="abc")["reason"], "head_sha_not_full")

    def test_incomplete_event_is_skipped(self):
        event = merged_event(merge_commit_sha=None)
        self.assertEqual(rec_for(event, "merged")["reason"], "pr_event_incomplete")
        self.assertEqual(rec_for(disabled_event(updated_at=None), "open")["reason"], "pr_event_incomplete")

    def test_owner_unknown_and_unconfigured(self):
        for event, state in ((merged_event(), "merged"), (disabled_event(), "open")):
            self.assertEqual(rec_for(event, state, owner="")["reason"], "owner_unknown")
            self.assertEqual(rec_for(event, state, cc=("beta", ""))["reason"], "owner_unknown")
            rec = rec_for(event, state, webhook=False)
            self.assertEqual((rec["decision"], rec["reason"]), (model.SKIP, "webhook_unconfigured"))
            self.assertIn(rec["would_decide"], model.PR_EVENT_DECISIONS)

    def test_ci_token_is_not_a_ci_state(self):
        self.assertNotIn(model.CI_NOT_APPLICABLE, model.CI_STATES)
        with self.assertRaises(ValueError):
            event_id(REPO, 7, HEAD, model.NOTIFY_MERGED, "green", key=MERGE)
        with self.assertRaises(ValueError):
            event_id(REPO, 7, HEAD, model.NOTIFY_MERGED, "n/a")
        with self.assertRaises(ValueError):
            event_id(REPO, 7, HEAD, model.NOTIFY_OWNER, "green", key=MERGE)


class EventIds(unittest.TestCase):
    def eid(self, event, state):
        return build_payload(rec_for(event, state))["event_id"]

    def test_rerun_of_one_event_is_one_id(self):
        self.assertEqual(self.eid(merged_event(), "merged"), self.eid(merged_event(), "merged"))
        self.assertEqual(self.eid(disabled_event(), "open"), self.eid(disabled_event(), "open"))

    def test_two_disables_on_one_head_are_two_ids(self):
        first = self.eid(disabled_event(), "open")
        second = self.eid(disabled_event(updated_at="2026-01-02T05:00:00Z"), "open")
        self.assertNotEqual(first, second)
        self.assertEqual(first.split(":")[:4], second.split(":")[:4])

    def test_merge_id_covers_the_merge_commit(self):
        self.assertNotEqual(self.eid(merged_event(), "merged"), self.eid(merged_event(merge_commit_sha="e" * 40), "merged"))

    def test_kinds_never_share_an_id(self):
        self.assertNotEqual(self.eid(merged_event(), "merged"), self.eid(disabled_event(), "open"))


class FakeApi(object):
    def __init__(self, live):
        self.live = live
        self.statuses = []
        self.posts = []

    def get(self, path):
        if path.startswith("/repos/%s/commits/" % REPO):
            return [s for s in self.statuses if path.split("/")[5] == s["sha"]] if "page=1" in path else []
        assert path == "/repos/%s/pulls/7" % REPO, path
        return self.live

    def post(self, path, obj):
        self.statuses.append(dict(obj, sha=path.rsplit("/", 1)[1]))
        return {}

    def http_post(self, url, body, headers):
        self.posts.append((url, body, headers))
        return 200


class Deliver(unittest.TestCase):
    def run_deliver(self, rec, live, api=None, url=HOOK):
        api = api or FakeApi(live)
        out = deliver(rec, build_payload(rec), url, api.get, api.post, api.http_post, SIGNING, WEBKEY)
        return out["outcome"], api

    def test_merged(self):
        rec = rec_for(merged_event(), "merged")
        outcome, api = self.run_deliver(rec, raw_pr(state="closed", merged=True))
        self.assertEqual(outcome, "posted")
        self.assertEqual(api.statuses, [{"state": "success", "context": "review-loop/notify_merged", "description": build_payload(rec)["event_id"], "sha": HEAD}])
        self.assertEqual(self.run_deliver(rec, None, api)[0], "duplicate")
        self.assertEqual(len(api.posts), 1)
        self.assertEqual(self.run_deliver(rec, raw_pr(state="closed", merged=True, head=MOVED))[0], "stale")
        self.assertEqual(self.run_deliver(rec, raw_pr(state="open"))[0], "stale")
        self.assertEqual(self.run_deliver(rec, raw_pr(state="closed"))[0], "stale")

    def test_auto_merge_disabled(self):
        rec = rec_for(disabled_event(), "open")
        outcome, api = self.run_deliver(rec, raw_pr(state="open"))
        self.assertEqual(outcome, "posted")
        self.assertEqual(api.statuses[0]["context"], "review-loop/notify_auto_merge_disabled")
        self.assertEqual(self.run_deliver(rec, None, api)[0], "duplicate")
        self.assertEqual(self.run_deliver(rec, raw_pr(state="open", head=MOVED))[0], "stale")
        self.assertEqual(self.run_deliver(rec, raw_pr(state="closed", merged=True))[0], "stale")
        self.assertEqual(self.run_deliver(rec, raw_pr(state="closed"))[0], "stale")

    def test_unconfigured_webhook(self):
        for rec in (rec_for(merged_event(), "merged"), rec_for(disabled_event(), "open")):
            outcome, api = self.run_deliver(rec, None, url="")
            self.assertEqual(outcome, "unconfigured")
            self.assertEqual((api.posts, api.statuses), ([], []))


class EventHead(unittest.TestCase):
    """The event's own pull_request.head.sha pins head_sha and event_id, not the live PR read."""

    def test_rerun_after_the_head_moved_posts_nothing(self):
        api = FakeApi(raw_pr(state="open", head=HEAD))
        rec = rec_for(disabled_event(head=HEAD), "open", head=HEAD)
        first = deliver(rec, build_payload(rec), HOOK, api.get, api.post, api.http_post, SIGNING, WEBKEY)
        self.assertEqual(first["outcome"], "posted")
        api.live = raw_pr(state="open", head=MOVED)
        rerun = rec_for(disabled_event(head=HEAD), "open", head=MOVED)
        second = deliver(rerun, build_payload(rerun), HOOK, api.get, api.post, api.http_post, SIGNING, WEBKEY)
        self.assertIn(second["outcome"], ("stale", "duplicate"))
        self.assertEqual(second["event_id"], first["event_id"])
        self.assertEqual(len(api.posts), 1)
        self.assertEqual([s["sha"] for s in api.statuses], [HEAD])

    def test_event_id_uses_the_event_head(self):
        for event, state in ((merged_event(head=HEAD), "merged"), (disabled_event(head=HEAD), "open")):
            pinned = rec_for(event, state, head=HEAD)
            moved = rec_for(event, state, head=MOVED)
            self.assertEqual(moved["head_sha"], HEAD)
            self.assertEqual(build_payload(moved)["event_id"], build_payload(pinned)["event_id"])
            self.assertIn(":aaaaaaaaaaaa:", build_payload(moved)["event_id"])

    def test_event_head_is_lower_cased(self):
        rec = rec_for(disabled_event(head="A" * 40), "open")
        self.assertEqual(rec["head_sha"], HEAD)

    def test_missing_or_short_event_head_is_incomplete(self):
        for head in (None, "", "abc1234", "g" * 40, 7):
            for make, state in ((merged_event, "merged"), (disabled_event, "open")):
                rec = rec_for(make(head=head), state)
                self.assertEqual((rec["decision"], rec["reason"]), (model.SKIP, "pr_event_incomplete"), head)
        event = disabled_event()
        del event["pull_request"]["head"]["sha"]
        self.assertEqual(rec_for(event, "open")["reason"], "pr_event_incomplete")

    def test_payload_shape_is_unchanged(self):
        payload = build_payload(rec_for(disabled_event(), "open"))
        self.assertEqual(sorted(payload["pr_event"]), ["action", "actor", "at", "merge_commit_sha", "reason"])


class FakeGitHub(object):
    def __init__(self, live):
        self.live = live
        self.statuses = []
        self.posts = []
        self.reads = []

    def __call__(self, method, url, headers, body=None):
        if url == HOOK:
            self.posts.append((headers, body))
            return 200, b""
        assert url.startswith("https://api.github.com"), url
        path = url[len("https://api.github.com"):]
        self.reads.append((method, path.split("?")[0]))
        if method == "POST":
            m = re.match(r"\A/repos/%s/statuses/([0-9a-f]{40})\Z" % re.escape(REPO), path)
            assert m, path
            self.statuses.append(dict(json.loads(body.decode("utf-8")), sha=m.group(1)))
            return 201, b"{}"
        m = re.match(r"\A/repos/%s/commits/([0-9a-f]{40})/statuses\?" % re.escape(REPO), path)
        if m:
            data = [s for s in self.statuses if s["sha"] == m.group(1)] if "page=1" in path else []
        elif path == "/repos/%s/pulls/7" % REPO:
            data = self.live
        else:
            return 404, b""
        return 200, json.dumps(data).encode("utf-8")


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.event = os.path.join(self.tmp.name, "event.json")
        self.rec = os.path.join(self.tmp.name, "rec.json")
        self.output = os.path.join(self.tmp.name, "output")
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **kw):
        e = {
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": self.event,
            "GITHUB_OUTPUT": self.output,
            "HAS_WEBHOOK": "true",
            "REVIEW_LOOP_OWNER": "alpha",
            "REVIEW_LOOP_CC": "beta",
            "REVIEW_LOOP_WEBHOOK": HOOK,
            "REVIEW_LOOP_SIGNING_KEY": SIGNING,
            "REVIEW_LOOP_WEBHOOK_KEY": WEBKEY,
        }
        e.update(kw)
        return e

    def decide(self, event, gh, **kw):
        with open(self.event, "w", encoding="utf-8") as fh:
            json.dump(event, fh)
        self.assertEqual(run_gate.main(["decide", "--out", self.rec], env=self.env(**kw), http=gh), 0)
        with open(self.rec, encoding="utf-8") as fh:
            rec = json.load(fh)
        with open(self.output, encoding="utf-8") as fh:
            post = fh.read().strip().splitlines()[-1]
        return rec, post

    def deliver(self, gh):
        return run_gate.main(["deliver", "--in", self.rec], env=self.env(), http=gh)

    def check_end_to_end(self, event, live, decision, kind):
        gh = FakeGitHub(live)
        rec, post = self.decide(event, gh)
        self.assertEqual((rec["decision"], post), (decision, "post=true"))
        # neither a Codex marker nor CI is read for these decisions
        self.assertEqual(gh.reads, [("GET", "/repos/%s/pulls/7" % REPO)])
        self.assertEqual(self.deliver(gh), 0)
        self.assertEqual(len(gh.posts), 1)
        headers, body = gh.posts[0]
        self.assertEqual(headers["Authorization"], "Bearer " + WEBKEY)
        self.assertNotIn(SIGNING, json.dumps(headers))
        reason, raw = unwrap(body, SIGNING)
        self.assertEqual(reason, "ok")
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual((payload["schema"], payload["kind"], payload["decision"]), ("review-loop-webhook.v1", kind, decision))
        self.assertEqual(headers["X-Review-Loop-Event-Id"], payload["event_id"])
        self.assertEqual(
            gh.statuses,
            [{"state": "success", "context": "review-loop/" + decision, "description": payload["event_id"], "sha": HEAD}],
        )
        # a re-run of the same workflow run is the same event: no second POST, no second record
        rec2, _ = self.decide(event, gh)
        self.assertEqual(build_payload(rec2)["event_id"], payload["event_id"])
        self.assertEqual(self.deliver(gh), 0)
        self.assertEqual((len(gh.posts), len(gh.statuses)), (1, 1))
        return payload

    def test_merged(self):
        payload = self.check_end_to_end(
            merged_event(), raw_pr(state="closed", merged=True), model.NOTIFY_MERGED, "merged"
        )
        self.assertEqual(payload["pr_event"]["merge_commit_sha"], MERGE)

    def test_auto_merge_disabled(self):
        payload = self.check_end_to_end(
            disabled_event(), raw_pr(state="open"), model.NOTIFY_AUTO_MERGE_DISABLED, "auto_merge_disabled"
        )
        self.assertEqual(payload["pr_event"]["at"], DISABLED_AT)

    def test_closed_not_merged_is_still_pr_closed(self):
        event = merged_event()
        event["pull_request"].update(merged=False, merged_at=None, merged_by=None)
        rec, post = self.decide(event, FakeGitHub(raw_pr(state="closed")))
        self.assertEqual((rec["decision"], rec["reason"], post), (model.SKIP, "pr_closed", "post=false"))

    def test_unconfigured_and_owner_unknown_do_not_post(self):
        gh = FakeGitHub(raw_pr(state="closed", merged=True))
        rec, post = self.decide(merged_event(), gh, HAS_WEBHOOK="false")
        self.assertEqual((rec["reason"], rec["would_decide"], post), ("webhook_unconfigured", model.NOTIFY_MERGED, "post=false"))
        rec, post = self.decide(disabled_event(), FakeGitHub(raw_pr(state="open")), REVIEW_LOOP_OWNER="Not A Slug")
        self.assertEqual((rec["reason"], post), ("owner_unknown", "post=false"))
        self.assertEqual(gh.posts, [])


if __name__ == "__main__":
    unittest.main()
