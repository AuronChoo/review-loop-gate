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
from review_loop_gate import model, sweep, sweep_facts  # noqa: E402
from review_loop_gate.signature import unwrap  # noqa: E402

HEAD = "a" * 40
OLD = "b" * 40
NOW = 1_800_000_000
H = 3600
M = 60
REPO = "acme/widgets"
CODEX = "chatgpt-codex-connector[bot]"


def cfg(**kw):
    base = dict(owner="alpha", cc=["beta"], supervisor="gamma", approval_tiers="L3", default_tier="L2")
    base.update(kw)
    return sweep.Config(**base)


def marker(sha=HEAD, status="completed", any_=False, unresolved=False):
    m = {"commit_sha": sha, "status": status}
    if status == "completed":
        m.update(has_any_findings=any_, has_unresolved_findings=unresolved)
    return m


def facts(**kw):
    f = {
        "repo": REPO,
        "pr": 7,
        "head_sha": HEAD,
        "pr_state": "open",
        "from_fork": False,
        "draft": False,
        "tier": 2,
        "reviewed": [HEAD],
        "reviewed_complete": True,
        "marker": marker(),
        "marker_updated_at": NOW - 5 * H,
        "head_pushed_at": NOW - 6 * H,
        "requested_at": None,
        "updated_at": NOW - 5 * H,
        "p1_open": 0,
        "ci": model.CI_GREEN,
        "mergeable": True,
        "ledger": {},
    }
    f.update(kw)
    return f


def types(f, c=None, now=NOW):
    return [k for k, _ in sweep.classify(f, now, c or cfg())]


def planned(f, c=None, now=NOW):
    got = sweep.plan_pr(f, now, c or cfg(), REPO)
    return None if got is None else got[1]


def gql_thread(resolved, login, body):
    return {"isResolved": resolved, "comments": {"nodes": [{"author": {"login": login}, "body": body}]}}


def gql_page(nodes, next_cursor=None, info=True):
    conn = {"nodes": nodes}
    if info:
        conn["pageInfo"] = {"hasNextPage": next_cursor is not None, "endCursor": next_cursor}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": conn}}}}


CODEX_GQL = "chatgpt-codex-connector"
P1_BODY = "![P1 Badge](x) open"


class ConfigTests(unittest.TestCase):
    def test_defaults_and_override(self):
        c = cfg(thresholds="ready_hours=8, max_reminders=3")
        self.assertEqual(c.t["ready_hours"], 8)
        self.assertEqual(c.t["max_reminders"], 3)
        self.assertEqual(c.t["draft_hours"], sweep.DEFAULTS["draft_hours"])

    def test_bad_thresholds(self):
        for bad in ("nope=1", "ready_hours", "ready_hours=-1", "ready_hours=0", "ready_hours=x", "max_events=1000"):
            with self.assertRaises(sweep.ConfigError, msg=bad):
                cfg(thresholds=bad)

    def test_slugs_and_tiers(self):
        with self.assertRaises(sweep.ConfigError):
            cfg(owner="Bad Owner")
        with self.assertRaises(sweep.ConfigError):
            cfg(supervisor="x y")
        with self.assertRaises(sweep.ConfigError):
            cfg(approval_tiers="L4")
        self.assertEqual(cfg(approval_tiers="").approval_tiers, frozenset())
        self.assertIsNone(cfg(supervisor="").supervisor)


class TierAndRounds(unittest.TestCase):
    def test_tier_sources(self):
        self.assertEqual(sweep.tier_of({}, 2), 2)
        self.assertEqual(sweep.tier_of({"labels": ["risk:L1"]}, 2), 1)
        self.assertEqual(sweep.tier_of({"body": "notes\nrisk_tier: L3\n"}, 1), 3)
        self.assertEqual(sweep.tier_of({"body": "- `risk_tier`: `L0`"}, 2), 2)
        self.assertEqual(sweep.tier_of({"labels": ["risk:L0"], "body": "risk_tier: L2"}, 2), 2)
        self.assertEqual(sweep.tier_of({"labels": ["risk:L0"]}, 2), 0)
        self.assertEqual(sweep.tier_of({"labels": ["risk:L1"], "files": [".github/workflows/x.yml"]}, 1), 3)
        self.assertEqual(sweep.tier_of({"labels": ["L3", 5], "body": None}, 1), 1)

    def test_rounds_prefix_dedup(self):
        self.assertEqual(sweep.rounds_of([HEAD, HEAD[:10], OLD, "c" * 7]), 3)
        self.assertEqual(sweep.rounds_of([]), 0)


class Classify(unittest.TestCase):
    def test_not_eligible(self):
        self.assertEqual(types(facts(pr_state="closed")), [])
        self.assertEqual(types(facts(from_fork=True)), [])
        self.assertEqual(types(facts(head_sha="abc1234")), [])

    def test_draft(self):
        self.assertEqual(types(facts(draft=True, updated_at=NOW - 49 * H)), ["draft_idle"])
        self.assertEqual(types(facts(draft=True, updated_at=NOW - 47 * H)), [])

    def test_codex_missing_waits_then_requests(self):
        f = facts(reviewed=[OLD], marker=marker(OLD), head_pushed_at=NOW - 30 * M)
        self.assertEqual(types(f), [])
        f["head_pushed_at"] = NOW - 50 * M
        self.assertEqual(types(f), ["codex_request", "codex_unresponsive"])
        f["requested_at"] = NOW - 10 * M
        self.assertEqual(types(f), [])

    def test_no_marker_at_all(self):
        f = facts(reviewed=[], marker=None, head_pushed_at=NOW - 2 * H)
        self.assertEqual(planned(f)["type"], "codex_request")

    def test_running_and_failed(self):
        f = facts(marker=marker(status="running"), reviewed=[OLD], marker_updated_at=NOW - 20 * M)
        self.assertEqual(types(f), [])
        f["marker_updated_at"] = NOW - 2 * H
        self.assertEqual(types(f)[0], "codex_request")
        f = facts(marker=marker(status="failed"), reviewed=[OLD], marker_updated_at=NOW)
        self.assertEqual(types(f)[0], "codex_request")

    def test_rerun_on_reviewed_head_counts_as_in_progress(self):
        f = facts(marker=marker(status="running"), reviewed=[HEAD], marker_updated_at=NOW - 10 * M)
        self.assertEqual(types(f), [])

    def test_round_cap_new_head_escalates_instead_of_requesting(self):
        f = facts(reviewed=["1" * 40, "2" * 40, "3" * 40], marker=marker("3" * 40), head_pushed_at=NOW - H)
        self.assertEqual(types(f), ["round_cap_new_head"])
        self.assertEqual(planned(f)["audience"], sweep.ESCALATE)

    def test_l1_cap_is_two(self):
        f = facts(tier=1, reviewed=["1" * 40, "2" * 40], marker=marker("2" * 40), head_pushed_at=NOW - H)
        self.assertEqual(types(f), ["round_cap_new_head"])

    def test_over_cap(self):
        f = facts(reviewed=["1" * 40, "2" * 40, "3" * 40, HEAD])
        self.assertEqual(types(f), ["over_round_cap"])

    def test_findings(self):
        f = facts(marker=marker(any_=True, unresolved=True), marker_updated_at=NOW - 2 * H)
        self.assertEqual(types(f), [])
        f["marker_updated_at"] = NOW - 4 * H
        self.assertEqual(types(f), ["findings_unaddressed"])

    def test_independent_open_p1_without_marker_flag(self):
        three = ["1" * 40, "2" * 40, HEAD]
        # at the cap: marker missing, or marker says no unresolved findings -> round_cap_p1, never ready/approval
        for tier, c in ((2, cfg()), (3, cfg()), (2, cfg(approval_tiers="L2,L3"))):
            for mk in (None, marker(any_=False, unresolved=False), marker(any_=True, unresolved=False)):
                f = facts(tier=tier, reviewed=three, marker=mk, p1_open=1, head_pushed_at=NOW - 6 * H, marker_updated_at=NOW - 6 * H)
                self.assertEqual(types(f, c), ["round_cap_p1"], (tier, mk))
                self.assertEqual(planned(f, c)["audience"], sweep.ESCALATE)
        # below the cap: findings_unaddressed after findings_hours, not ready_unmerged
        f = facts(reviewed=[HEAD], marker=None, p1_open=1, head_pushed_at=NOW - 6 * H)
        self.assertEqual(types(f), ["findings_unaddressed"])
        f = facts(marker=marker(), p1_open=2, marker_updated_at=NOW - 6 * H)
        self.assertEqual(types(f), ["findings_unaddressed"])
        f = facts(marker=marker(), p1_open=1, marker_updated_at=NOW - 2 * H)
        self.assertEqual(types(f), [])
        # no open P1 and no usable marker on the head: findings unknown, so no landing instruction
        f = facts(marker=None, reviewed=three, p1_open=0, head_pushed_at=NOW - 6 * H)
        self.assertEqual(types(f), [])

    def test_findings_at_cap(self):
        three = ["1" * 40, "2" * 40, HEAD]
        f = facts(reviewed=three, marker=marker(any_=True, unresolved=True), marker_updated_at=NOW - 60)
        self.assertEqual(types(f), ["round_cap_reached"])
        f["p1_open"] = 1
        self.assertEqual(types(f), ["round_cap_p1"])

    def test_ci(self):
        self.assertEqual(types(facts(ci=model.CI_RED)), ["ci_red_stale"])
        self.assertEqual(types(facts(ci=model.CI_RED, marker_updated_at=NOW - H)), [])
        self.assertEqual(types(facts(ci=model.CI_PENDING, marker_updated_at=NOW - 7 * H)), ["ci_stuck"])
        self.assertEqual(types(facts(ci=model.CI_UNKNOWN, marker_updated_at=NOW - 5 * H)), [])

    def test_conflict(self):
        self.assertEqual(types(facts(mergeable=False, marker_updated_at=NOW - 7 * H)), ["merge_conflict"])
        self.assertEqual(types(facts(mergeable=None)), ["ready_unmerged"])

    def test_ready(self):
        self.assertEqual(types(facts()), ["ready_unmerged"])
        self.assertEqual(types(facts(ci=model.CI_NONE)), ["ready_unmerged"])
        self.assertEqual(types(facts(marker_updated_at=NOW - 3 * H)), [])
        self.assertEqual(types(facts(tier=3)), ["approval_needed"])
        self.assertEqual(types(facts(tier=2), cfg(approval_tiers="L2,L3")), ["approval_needed"])

    def test_receipt_without_marker_counts_as_done(self):
        # done: no new Codex request; but without a marker on the head the findings are unknown, so no landing
        f = facts(marker=marker(OLD), reviewed=[OLD, HEAD], head_pushed_at=NOW - 6 * H)
        self.assertEqual(types(f), [])


class Ledger(unittest.TestCase):
    def test_once(self):
        f = facts(tier=3)
        self.assertEqual(planned(f)["type"], "approval_needed")
        f["ledger"] = {"approval_needed": [NOW - 100 * H]}
        self.assertIsNone(planned(f))

    def test_reminders_spacing_cap_and_supervisor(self):
        f = facts()
        e1 = planned(f)
        self.assertEqual((e1["type"], e1["attempt"], e1["audience"]), ("ready_unmerged", 1, "owner"))
        f["ledger"] = {"ready_unmerged": [NOW - 2 * H]}
        self.assertIsNone(planned(f))
        f["ledger"] = {"ready_unmerged": [NOW - 13 * H]}
        e2 = planned(f)
        self.assertEqual(e2["attempt"], 2)
        self.assertNotEqual(e1["event_id"], e2["event_id"])
        f["ledger"] = {"ready_unmerged": [NOW - 30 * H, NOW - 13 * H]}
        e3 = planned(f)
        self.assertEqual((e3["type"], e3["audience"], e3["about"]), ("owner_unresponsive", "supervisor", "ready_unmerged"))
        f["ledger"]["owner_unresponsive.ready_unmerged"] = [NOW - H]
        self.assertIsNone(planned(f))
        f["ledger"].pop("owner_unresponsive.ready_unmerged")
        self.assertIsNone(planned(f, cfg(supervisor="")))

    def test_codex_request_once_then_unresponsive(self):
        f = facts(reviewed=[OLD], marker=marker(OLD), head_pushed_at=NOW - 3 * H)
        self.assertEqual(planned(f)["type"], "codex_request")
        f["ledger"] = {"codex_request": [NOW - 20 * M]}
        self.assertIsNone(planned(f))
        f["ledger"] = {"codex_request": [NOW - 50 * M]}
        self.assertEqual(planned(f)["type"], "codex_unresponsive")

    def test_one_event_per_pr(self):
        f = facts(reviewed=["1" * 40, "2" * 40, "3" * 40, HEAD])
        self.assertEqual(planned(f)["type"], "over_round_cap")
        f["ledger"] = {"over_round_cap": [NOW]}
        self.assertIsNone(planned(f))


class EventShape(unittest.TestCase):
    def test_fields(self):
        e = planned(facts(marker=marker(any_=True, unresolved=True), marker_updated_at=NOW - 4 * H))
        self.assertRegex(e["event_id"], r"\Ars1:findings_unaddressed:7:aaaaaaaaaaaa:[0-9a-f]{16}\Z")
        self.assertTrue(sweep.EVENT_ID_RE.match(e["event_id"]))
        self.assertEqual(e["schema"], sweep.SCHEMA)
        self.assertEqual(e["findings"], {"has_any_findings": True, "has_unresolved_findings": True})
        self.assertEqual((e["owner"], e["cc"], e["supervisor"], e["tier"], e["round_cap"]), ("alpha", ["beta"], "gamma", "L2", 3))
        self.assertEqual(e["age_minutes"], 240)
        self.assertNotIn("title", e)

    def test_ids_are_stable_and_scoped(self):
        a = sweep.event_id(REPO, 7, HEAD, "x", "x", 0)
        self.assertEqual(a, sweep.event_id(REPO.upper(), 7, HEAD.upper(), "x", "x", 0))
        self.assertNotEqual(a, sweep.event_id(REPO, 7, OLD, "x", "x", 0))
        self.assertNotEqual(a, sweep.event_id("acme/other", 7, HEAD, "x", "x", 0))
        longest = sweep.event_id(REPO, 999999, HEAD, "owner_unresponsive", "owner_unresponsive.findings_unaddressed", 9)
        self.assertLessEqual(len(longest), 96)

    def test_every_type_has_summary_and_known_audience(self):
        for kind, (aud, pol) in sweep.TYPES.items():
            self.assertIn(kind, sweep.SUMMARY)
            self.assertIn(aud, (sweep.OWNER, sweep.SUPERVISOR, sweep.ESCALATE))
            self.assertIn(pol, (sweep.ONCE, sweep.REMIND))
        escalate = sorted(k for k, (a, _) in sweep.TYPES.items() if a == sweep.ESCALATE)
        self.assertEqual(escalate, [
            "approval_needed", "breaker_fix_round_bloat", "breaker_line_bloat", "breaker_new_files",
            "breaker_non_convergence", "over_round_cap", "round_cap_new_head", "round_cap_p1",
        ])


class FactsParsing(unittest.TestCase):
    def test_epoch(self):
        self.assertEqual(sweep_facts.epoch("1970-01-01T00:01:00Z"), 60)
        self.assertIsNone(sweep_facts.epoch("2026-12-05T05:20:47"))
        self.assertIsNone(sweep_facts.epoch(None))
        self.assertIsNone(sweep_facts.epoch("yesterday"))

    def test_reviewed_and_requests(self):
        comments = [
            {"actor": CODEX, "body": "Codex Review ...\n**Reviewed commit:** `%s`" % HEAD[:10], "created_at": "2026-01-01T00:00:00Z"},
            {"actor": "someone", "body": "tests green\n@codex review", "created_at": "2026-01-01T01:00:00Z"},
            {"actor": CODEX, "body": "Comment '@codex review' to rerun", "created_at": "2026-01-01T02:00:00Z"},
            {"actor": "someone", "body": "mail@codex reviewers", "created_at": "2026-01-01T03:00:00Z"},
        ]
        reviews = [{"user": {"login": CODEX}, "commit_id": OLD, "body": "x"}, {"user": {"login": "someone"}, "commit_id": "c" * 40}]
        got = sweep_facts.reviewed_commits(comments, reviews, marker(HEAD), [OLD, HEAD])
        self.assertEqual(sorted(set(got)), sorted({OLD, HEAD}))
        self.assertEqual(sweep_facts.requested_at(comments), sweep_facts.epoch("2026-01-01T01:00:00Z"))

    def test_p1_open_and_ledger(self):
        rc = [
            {"user": {"login": CODEX}, "original_commit_id": HEAD, "body": "![P1 Badge](x) bad"},
            {"user": {"login": CODEX}, "original_commit_id": OLD, "body": "![P1 Badge](x) old"},
            {"user": {"login": CODEX}, "original_commit_id": HEAD, "body": "![P2 Badge](x)"},
            {"user": {"login": "someone"}, "original_commit_id": HEAD, "body": "![P1 Badge](x) spoof"},
        ]
        reviews = [
            {"user": {"login": CODEX}, "commit_id": HEAD, "body": "summary ![P1 Badge](x)"},
            {"user": {"login": CODEX}, "commit_id": OLD, "body": "summary ![P1 Badge](x)"},
            {"user": {"login": "someone"}, "commit_id": HEAD, "body": "![P1 Badge](x)"},
        ]
        # no thread data: every Codex inline P1 from any round counts (fail closed) + review body on head
        self.assertEqual(sweep_facts.p1_open(rc, reviews, HEAD, None), 3)
        self.assertEqual(sweep_facts.p1_open(rc, reviews, HEAD, 0), 1)

        def thread(resolved, login, body):
            return gql_thread(resolved, login, body)

        page = gql_page([
            thread(False, CODEX_GQL, "![P1 Badge](x) round one, never fixed"),
            thread(True, CODEX_GQL, "![P1 Badge](x) fixed"),
            thread(False, CODEX_GQL, "![P2 Badge](x)"),
            thread(False, "someone", "![P1 Badge](x)"),
        ])
        self.assertEqual(sweep_facts.threads_page(page), (1, 2, None))
        self.assertIsNone(sweep_facts.threads_page({"errors": [{"message": "x"}]}))
        self.assertIsNone(sweep_facts.threads_page(dict(page, errors=[{"message": "x"}])))
        self.assertIsNone(sweep_facts.threads_page(gql_page([], info=False)))
        broken = gql_page([])
        broken["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"] = {"hasNextPage": True, "endCursor": None}
        self.assertIsNone(sweep_facts.threads_page(broken))

    def test_thread_pagination(self):
        calls = []
        pages = {
            None: gql_page([gql_thread(False, CODEX_GQL, "![P2 Badge](x)")], "c1"),
            "c1": gql_page([gql_thread(True, CODEX_GQL, P1_BODY)], "c2"),
            "c2": gql_page([gql_thread(False, CODEX_GQL, P1_BODY)]),
        }

        def post(path, obj):
            self.assertEqual(path, "/graphql")
            self.assertIn("pageInfo{hasNextPage endCursor}", obj["query"])
            calls.append(obj["variables"]["after"])
            return pages[obj["variables"]["after"]]

        self.assertEqual(sweep_facts.unresolved_threads(post, "acme", "widgets", 7), (1, 2))
        self.assertEqual(calls, [None, "c1", "c2"])

    def test_an_unclear_thread_makes_only_the_count_of_every_level_unknown(self):
        p1 = gql_thread(False, CODEX_GQL, P1_BODY)
        no_author = {"isResolved": False, "comments": {"nodes": [{"author": None, "body": "x"}]}}
        for odd in (None, {"comments": {"nodes": []}}, {"isResolved": False, "comments": {"nodes": []}}, no_author):
            self.assertEqual(sweep_facts.threads_page(gql_page([p1, odd])), (1, None, None), odd)
            pages = {None: gql_page([odd], "c1"), "c1": gql_page([p1])}
            got = sweep_facts.unresolved_threads(lambda p, o: pages[o["variables"]["after"]], "acme", "widgets", 7)
            self.assertEqual(got, (1, None), odd)
        self.assertEqual(sweep_facts.threads_page(gql_page([dict(no_author, isResolved=True)])), (0, 0, None))

    def test_thread_pagination_fails_closed(self):
        endless = lambda path, obj: gql_page([], "again")
        self.assertEqual(sweep_facts.unresolved_threads(endless, "acme", "widgets", 7, max_pages=3), (None, None))
        self.assertEqual(sweep_facts.unresolved_threads(lambda p, o: gql_page([], info=False), "acme", "widgets", 7), (None, None))

        def boom(path, obj):
            raise sweep_facts.ApiError("x")

        self.assertEqual(sweep_facts.unresolved_threads(boom, "acme", "widgets", 7), (None, None))
        second_bad = {None: gql_page([], "c1"), "c1": {"errors": [{"message": "x"}]}}
        self.assertEqual(sweep_facts.unresolved_threads(lambda p, o: second_bad[o["variables"]["after"]], "acme", "widgets", 7), (None, None))
        # a partial count is never used: the conservative REST fallback counts every Codex inline P1
        rc = [{"user": {"login": CODEX}, "original_commit_id": OLD, "body": P1_BODY}]
        self.assertEqual(sweep_facts.p1_open(rc, [], HEAD, None), 1)

    def test_pushed_at_uses_first_check_run(self):
        commit = {"commit": {"committer": {"date": "1970-01-01T00:01:00Z"}}}
        runs = [{"started_at": "1970-01-01T01:00:00Z"}, {"started_at": "1970-01-01T00:30:00Z"}, {"started_at": None}]
        self.assertEqual(sweep_facts.pushed_at(commit, runs), 1800)
        self.assertEqual(sweep_facts.pushed_at(commit, []), 60)
        self.assertIsNone(sweep_facts.pushed_at({}, []))

    def test_ledger(self):
        statuses = [
            {"context": "review-loop/sweep-ready_unmerged", "state": "success", "created_at": "1970-01-01T00:01:00Z"},
            {"context": "review-loop/sweep-ready_unmerged", "state": "failure", "created_at": "1970-01-01T00:02:00Z"},
            {"context": "review-loop/notify_owner", "state": "success", "description": "rl1:x", "created_at": "1970-01-01T00:02:00Z"},
            {"context": "ci/test", "state": "success", "description": "rl1:y"},
        ]
        self.assertEqual(sweep_facts.ledger(statuses), {"ready_unmerged": [60]})
        self.assertEqual(sweep_facts.gate_sent(statuses), ["rl1:x"])


# ---- end to end through run_gate with a fake GitHub ----

CODEX_SUMMARY = (
    '<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 {"code_review":{"commit_sha":"%s",'
    '"has_any_findings":true,"has_unresolved_findings":true,"status":"completed"},"security_review":{"commit_sha":null,'
    '"has_any_findings":null,"has_unresolved_findings":null,"status":null}} -->\n'
)


def iso(ts):
    import datetime

    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub(object):
    def __init__(self):
        self.statuses = []
        self.posts = []
        self.webhook_codes = [200]
        self.graphql = {None: gql_page([])}
        self.edits = None
        pr = {
            "number": 7,
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": True,
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
            "base": {"repo": {"full_name": REPO}},
            "merge_commit_sha": None,
            "updated_at": iso(NOW - 5 * H),
            "labels": [],
            "body": "",
        }
        draft = dict(pr, number=8, draft=True, head={"sha": OLD, "repo": {"full_name": REPO}}, updated_at=iso(NOW - 3 * H))
        self.routes = {
            "/repos/%s/pulls?state=open" % REPO: [pr, draft],
            "/repos/%s/pulls/7" % REPO: pr,
            "/repos/%s/pulls/8" % REPO: draft,
            "/repos/%s/issues/7/comments" % REPO: [
                {"user": {"login": CODEX}, "node_id": "IC_7", "body": CODEX_SUMMARY % HEAD, "created_at": iso(NOW - 9 * H), "updated_at": iso(NOW - 5 * H)}
            ],
            "/repos/%s/issues/8/comments" % REPO: [],
            "/repos/%s/commits/%s/check-runs" % (REPO, HEAD): {"check_runs": []},
            "/repos/%s/commits/%s/check-runs" % (REPO, OLD): {"check_runs": []},
            "/repos/%s/commits/%s/status" % (REPO, HEAD): {"statuses": []},
            "/repos/%s/commits/%s/status" % (REPO, OLD): {"statuses": []},
            "/repos/%s/actions/workflows" % REPO: {"workflows": [{"name": "Review Loop", "state": "active", "path": ".github/workflows/review-loop.yml"}, {"name": "Review Loop Sweep", "state": "active", "path": ".github/workflows/review-loop-sweep.yml"}]},
            "/repos/%s/pulls/7/files" % REPO: [{"filename": "src/app.py"}],
            "/repos/%s/pulls/7/commits" % REPO: [{"sha": HEAD, "commit": {"committer": {"date": iso(NOW - 10 * H)}}}],
            "/repos/%s/pulls/7/reviews" % REPO: [{"user": {"login": CODEX}, "commit_id": HEAD, "body": "x"}],
            "/repos/%s/pulls/7/comments" % REPO: [{"user": {"login": CODEX}, "original_commit_id": HEAD, "body": "![P2 Badge](x)"}],
        }

    def __call__(self, method, url, headers, body=None):
        assert url.startswith("https://api.github.com") or url == "https://hook.invalid/x", url
        if url == "https://hook.invalid/x":
            self.posts.append((headers, body))
            return self.webhook_codes.pop(0) if self.webhook_codes else 200, b""
        path = url[len("https://api.github.com"):]
        if method == "POST" and path == "/graphql" and "userContentEdits" in json.loads(body.decode("utf-8"))["query"]:
            # The edit history of the Codex summary comment: one version, the body as it is now.
            reply = self.edits
            if reply is None:
                bodies = [c["body"] for c in self.routes["/repos/%s/issues/7/comments" % REPO] if isinstance(c, dict) and c.get("node_id")]
                reply = {"data": {"node": {"userContentEdits": {
                    "totalCount": len(bodies), "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"diff": b} for b in bodies]}}}}
            return 200, json.dumps(reply).encode("utf-8")
        if method == "POST" and path == "/graphql":
            self.graphql_calls = getattr(self, "graphql_calls", 0) + 1
            after = json.loads(body.decode("utf-8"))["variables"]["after"]
            reply = self.graphql.get(after) if isinstance(self.graphql, dict) and "errors" not in self.graphql else self.graphql
            return 200, json.dumps(reply).encode("utf-8")
        if method == "POST":
            m = re.match(r"\A/repos/%s/statuses/([0-9a-f]{40})\Z" % re.escape(REPO), path)
            assert m, path
            obj = json.loads(body.decode("utf-8"))
            obj.update(sha=m.group(1), created_at=iso(NOW))
            self.statuses.append(obj)
            return 201, b"{}"
        base = path.split("?")[0] if "state=open" not in path else path.split("&")[0]
        m = re.match(r"\A/repos/%s/commits/([0-9a-f]{40})/statuses\Z" % re.escape(REPO), base)
        if m:
            data = [s for s in self.statuses if s["sha"] == m.group(1)]
        elif base in self.routes:
            data = self.routes[base]
        else:
            return 404, b""
        page = re.search(r"[?&]page=([0-9]+)", path)
        if page and page.group(1) != "1":
            data = [] if isinstance(data, list) else {k: ([] if isinstance(v, list) else v) for k, v in data.items()}
        return 200, json.dumps(data).encode("utf-8")


SIGNING = "s" * 40
WEBKEY = "w" * 40


def env(**kw):
    e = {
        "GITHUB_REPOSITORY": REPO,
        "REVIEW_LOOP_OWNER": "alpha",
        "REVIEW_LOOP_CC": "beta",
        "REVIEW_LOOP_SUPERVISOR": "gamma",
        "REVIEW_LOOP_APPROVAL_TIERS": "L3",
        "REVIEW_LOOP_OWN_WORKFLOWS": "Review Loop,Review Loop Sweep",
        "REVIEW_LOOP_NOW": str(NOW),
        "REVIEW_LOOP_WEBHOOK": "https://hook.invalid/x",
        "REVIEW_LOOP_SIGNING_KEY": SIGNING,
        "REVIEW_LOOP_WEBHOOK_KEY": WEBKEY,
    }
    e.update(kw)
    return e


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plan = os.path.join(self.tmp.name, "plan.json")
        self.gh = FakeGitHub()
        # keep run_gate's stdout out of the test report so the unittest summary stays last
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        self.tmp.cleanup()

    def run_plan(self, **kw):
        rc = run_gate.main(["sweep-plan", "--out", self.plan], env=env(**kw), http=self.gh)
        with open(self.plan, encoding="utf-8") as fh:
            return rc, json.load(fh)

    def deliver(self, **kw):
        return run_gate.main(["sweep-deliver", "--in", self.plan], env=env(**kw), http=self.gh)

    def test_missed_gate_notify_then_findings_reminder_then_quiet(self):
        rc, plan = self.run_plan()
        self.assertEqual(rc, 0)
        self.assertEqual([i["mode"] for i in plan["items"]], ["gate"])
        self.assertEqual(self.deliver(), 0)
        self.assertEqual(self.gh.statuses[0]["context"], "review-loop/notify_owner")
        rc, plan = self.run_plan()
        self.assertEqual([i["payload"].get("type") for i in plan["items"]], ["findings_unaddressed"])
        self.assertEqual(self.deliver(), 0)
        self.assertEqual(len(self.gh.posts), 2)
        headers, body = self.gh.posts[1]
        self.assertEqual(headers["Authorization"], "Bearer " + WEBKEY)
        self.assertNotIn(SIGNING, json.dumps(headers))
        reason, payload = unwrap(body, SIGNING)
        self.assertEqual(reason, "ok")
        self.assertEqual(json.loads(payload.decode("utf-8"))["type"], "findings_unaddressed")
        self.assertEqual(self.gh.statuses[1]["context"], "review-loop/sweep-findings_unaddressed")
        # rerunning the same plan is a duplicate, not a second POST
        self.deliver()
        self.assertEqual(len(self.gh.posts), 2)
        # the next sweep inside the reminder spacing plans nothing
        rc, plan = self.run_plan()
        self.assertEqual(plan["items"], [])

    def test_gate_replay_when_notify_was_missed(self):
        self.gh.routes["/repos/%s/issues/7/comments" % REPO][0]["body"] = (CODEX_SUMMARY % HEAD).replace("true", "false")
        rc, plan = self.run_plan()
        self.assertEqual([i["mode"] for i in plan["items"]], ["gate"])
        self.assertEqual(plan["items"][0]["payload"]["decision"], model.NOTIFY_OWNER)
        run_gate.main(["sweep-deliver", "--in", self.plan], env=env(), http=self.gh)
        self.assertEqual(self.gh.statuses[0]["context"], "review-loop/notify_owner")
        rc, plan = self.run_plan()
        self.assertEqual([i["payload"].get("type") for i in plan["items"]], ["ready_unmerged"])

    def test_failed_post_leaves_no_ledger_and_retries(self):
        self.gh.webhook_codes = [500]
        self.run_plan()
        rc = run_gate.main(["sweep-deliver", "--in", self.plan], env=env(), http=self.gh)
        self.assertEqual(rc, 1)
        self.assertEqual(self.gh.statuses, [])
        rc, plan = self.run_plan()
        self.assertEqual(len(plan["items"]), 1)

    def test_stale_head_not_posted(self):
        self.run_plan()
        self.gh.routes["/repos/%s/pulls/7" % REPO] = dict(self.gh.routes["/repos/%s/pulls/7" % REPO], head={"sha": "c" * 40, "repo": {"full_name": REPO}})
        run_gate.main(["sweep-deliver", "--in", self.plan], env=env(), http=self.gh)
        self.assertEqual(self.gh.posts, [])

    def test_foreign_context_refused(self):
        self.run_plan()
        self.deliver()
        self.run_plan()
        with open(self.plan, encoding="utf-8") as fh:
            plan = json.load(fh)
        self.assertEqual(plan["items"][0]["mode"], "sweep")
        plan["items"][0]["context"] = "ci/test"
        with open(self.plan, "w", encoding="utf-8") as fh:
            json.dump(plan, fh)
        posts = len(self.gh.posts)
        self.assertEqual(self.deliver(), 1)
        self.assertEqual(len(self.gh.posts), posts)

    def test_unconfigured_webhook_posts_nothing(self):
        self.run_plan()
        rc = run_gate.main(["sweep-deliver", "--in", self.plan], env=env(REVIEW_LOOP_WEBHOOK=""), http=self.gh)
        self.assertEqual(rc, 0)
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(self.gh.statuses, [])

    def test_bad_config_exit_2(self):
        rc = run_gate.main(["sweep-plan", "--out", self.plan], env=env(REVIEW_LOOP_THRESHOLDS="bogus=1"), http=self.gh)
        self.assertEqual(rc, 2)

    def test_earlier_round_p1_escalates_at_cap(self):
        self.run_plan()
        self.deliver()  # the missed gate notify goes first
        self.gh.routes["/repos/%s/pulls/7/reviews" % REPO] = [
            {"user": {"login": CODEX}, "commit_id": c, "body": "x"} for c in ("1" * 40, "2" * 40, HEAD)
        ]
        rc, plan = self.run_plan()
        self.assertEqual([i["payload"]["type"] for i in plan["items"]], ["round_cap_reached"])
        self.gh.graphql = {None: gql_page([gql_thread(False, CODEX_GQL, "![P1 Badge](x)")])}
        rc, plan = self.run_plan()
        self.assertEqual([(i["payload"]["type"], i["payload"]["audience"], i["payload"]["p1_open"]) for i in plan["items"]], [("round_cap_p1", "escalate", 1)])
        self.gh.graphql = {"errors": [{"message": "x"}]}
        self.gh.routes["/repos/%s/pulls/7/comments" % REPO] = [{"user": {"login": CODEX}, "original_commit_id": "1" * 40, "body": "![P1 Badge](x)"}]
        rc, plan = self.run_plan()
        self.assertEqual([i["payload"]["type"] for i in plan["items"]], ["round_cap_p1"])

    def test_open_p1_on_a_later_thread_page_escalates(self):
        self.run_plan()
        self.deliver()
        self.gh.routes["/repos/%s/pulls/7/reviews" % REPO] = [
            {"user": {"login": CODEX}, "commit_id": c, "body": "x"} for c in ("1" * 40, "2" * 40, HEAD)
        ]
        self.gh.graphql = {
            None: gql_page([gql_thread(False, CODEX_GQL, "![P2 Badge](x)")], "c1"),
            "c1": gql_page([gql_thread(False, CODEX_GQL, "![P1 Badge](x)")]),
        }
        rc, plan = self.run_plan()
        self.assertEqual([(i["payload"]["type"], i["payload"]["p1_open"]) for i in plan["items"]], [("round_cap_p1", 1)])
        # a truncated or broken second page falls back to the REST count instead of trusting a partial zero
        self.gh.graphql = {None: gql_page([], "c1"), "c1": {"errors": [{"message": "x"}]}}
        self.gh.routes["/repos/%s/pulls/7/comments" % REPO] = [{"user": {"login": CODEX}, "original_commit_id": "1" * 40, "body": "![P1 Badge](x)"}]
        rc, plan = self.run_plan()
        self.assertEqual([i["payload"]["type"] for i in plan["items"]], ["round_cap_p1"])

    def test_one_bad_pr_does_not_stop_the_others(self):
        self.gh.routes["/repos/%s/issues/7/comments" % REPO] = [{"user": "not-an-object", "body": "x"}]
        self.gh.routes["/repos/%s/pulls/8" % REPO] = dict(self.gh.routes["/repos/%s/pulls/8" % REPO], updated_at=iso(NOW - 50 * H))
        rc, plan = self.run_plan()
        self.assertEqual(rc, 1)
        self.assertEqual([i["payload"].get("type") for i in plan["items"]], ["draft_idle"])

    def test_max_events(self):
        rc, plan = self.run_plan(REVIEW_LOOP_THRESHOLDS="max_events=1,draft_hours=1")
        self.assertEqual(len(plan["items"]), 1)
        self.assertEqual(plan["deferred"], 1)


class Publishable(unittest.TestCase):
    RUNTIME = [
        "ops/review-loop-gate/review_loop_gate/sweep.py",
        "ops/review-loop-gate/review_loop_gate/sweep_facts.py",
        "ops/review-loop-gate/run_gate.py",
        "ops/review-loop-gate/review_loop_gate/dependabot_merge.py",
        "ops/review-loop-gate/review_loop_gate/github_facts.py",
        "ops/review-loop-gate/review_loop_gate/model.py",
        "ops/review-loop-gate/review_loop_gate/auto_merge.py",
        "ops/review-loop-gate/review_loop_gate/risk_paths.py",
        "ops/review-loop-gate/review_loop_gate/linked_issues.py",
        "ops/review-loop-gate/review_loop_gate/claude_review.py",
        "ops/review-loop-gate/review_loop_gate/path_rules.json",
    ]
    FILES = RUNTIME + [
        "examples/auto-merge-caller.yml",
        ".github/workflows/review-loop-auto-merge.yml",
        "examples/dependabot-merge-caller.yml",
        ".github/workflows/review-loop-sweep.yml",
        "examples/sweep-caller.yml",
        ".github/workflows/review-loop-dependabot-merge.yml",
    ]
    PATTERNS = [
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
        r"\.ts\.net\b",
        r"/Users/|/home/",
        r"https?://(?!github\.com/\$\{|api\.github\.com)[A-Za-z0-9]",
    ]

    def test_no_private_identifiers(self):
        for rel in self.FILES:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for pat in self.PATTERNS:
                hits = [h for h in re.findall(pat, text) if h not in ("@codex review", "@codex")]
                self.assertEqual(hits, [], "%s matches %s" % (rel, pat))

    def test_runtime_ascii(self):
        for rel in self.RUNTIME:
            (ROOT / rel).read_bytes().decode("ascii")


if __name__ == "__main__":
    unittest.main()
