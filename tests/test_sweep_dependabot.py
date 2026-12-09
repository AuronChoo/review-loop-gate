import contextlib
import io
import json
import os
import re
import tempfile
import unittest

from test_sweep import CODEX, H, HEAD, NOW, OLD, REPO, FakeGitHub, cfg, env, facts, iso, marker, planned, types

from review_loop_gate import model, sweep, sweep_facts  # noqa: E402

import run_gate  # noqa: E402

DAY = 24 * H
BOT = {"login": "dependabot[bot]", "type": "Bot"}
THREE = ["1" * 40, "2" * 40, HEAD]


def dfacts(**kw):
    base = dict(
        author=BOT,
        base_ref="main",
        created_at=NOW - 2 * DAY,
        behind_by=0,
        rebase_requests=[],
        dependabot_comment_at=None,
        head_pushed_at=NOW - 20 * H,
    )
    base.update(kw)
    return facts(**base)


def flags(f, c=None, now=NOW):
    return sweep.dependabot_flags(f, now, c or cfg())


class DependabotThresholds(unittest.TestCase):
    def test_defaults_and_ranges(self):
        c = cfg()
        self.assertEqual((c.t["dependabot_response_hours"], c.t["dependabot_stale_days"]), (6, 30))
        c = cfg(thresholds="dependabot_response_hours=168,dependabot_stale_days=365")
        self.assertEqual((c.t["dependabot_response_hours"], c.t["dependabot_stale_days"]), (168, 365))
        for bad in ("dependabot_response_hours=0", "dependabot_response_hours=169", "dependabot_stale_days=0", "dependabot_stale_days=366"):
            with self.assertRaises(sweep.ConfigError, msg=bad):
                cfg(thresholds=bad)


class DependabotFlags(unittest.TestCase):
    def test_behind_positive(self):
        f = dfacts(behind_by=3)
        self.assertEqual(flags(f), {"behind": True, "rebase_unanswered": False, "stale_30d": False})
        self.assertEqual(types(f), ["ready_unmerged", "dependabot_behind"])
        # a higher-priority event wins the slot; the flag gets it once that one is gated by the ledger
        self.assertEqual(planned(f)["type"], "ready_unmerged")
        f["ledger"] = {"ready_unmerged": [NOW - H]}
        e = planned(f)
        self.assertEqual((e["type"], e["audience"], e["dependabot"]["behind"]), ("dependabot_behind", "owner", True))

    def test_behind_negative_and_unknown(self):
        self.assertFalse(flags(dfacts(behind_by=0))["behind"])
        self.assertNotIn("dependabot_behind", types(dfacts(behind_by=0)))
        # compare API failure: unknown, never behind
        self.assertIsNone(flags(dfacts(behind_by=None))["behind"])
        self.assertNotIn("dependabot_behind", types(dfacts(behind_by=None)))

    def test_rebase_unanswered_positive(self):
        f = dfacts(rebase_requests=[NOW - 7 * H], head_pushed_at=NOW - 20 * H, dependabot_comment_at=NOW - 30 * H)
        self.assertTrue(flags(f)["rebase_unanswered"])
        self.assertIn("dependabot_unresponsive", types(f))
        # an older request still unanswered counts even when a newer one is young
        f = dfacts(rebase_requests=[NOW - 9 * H, NOW - H])
        self.assertTrue(flags(f)["rebase_unanswered"])

    def test_rebase_unanswered_negative(self):
        # too young
        self.assertFalse(flags(dfacts(rebase_requests=[NOW - 5 * H]))["rebase_unanswered"])
        # a newer commit on the head answered it
        self.assertFalse(flags(dfacts(rebase_requests=[NOW - 7 * H], head_pushed_at=NOW - 6 * H))["rebase_unanswered"])
        # a later Dependabot comment answered it
        self.assertFalse(flags(dfacts(rebase_requests=[NOW - 7 * H], dependabot_comment_at=NOW - 6 * H))["rebase_unanswered"])
        # threshold override
        f = dfacts(rebase_requests=[NOW - 7 * H])
        self.assertFalse(flags(f, cfg(thresholds="dependabot_response_hours=8"))["rebase_unanswered"])
        self.assertNotIn("dependabot_unresponsive", types(f, cfg(thresholds="dependabot_response_hours=8")))
        self.assertFalse(flags(dfacts())["rebase_unanswered"])

    def test_stale_positive_and_negative(self):
        f = dfacts(created_at=NOW - 31 * DAY)
        self.assertTrue(flags(f)["stale_30d"])
        self.assertEqual(types(f)[-1], "dependabot_stale")
        self.assertFalse(flags(dfacts(created_at=NOW - 29 * DAY))["stale_30d"])
        self.assertFalse(flags(dfacts(created_at=None))["stale_30d"])
        self.assertFalse(flags(f, cfg(thresholds="dependabot_stale_days=40"))["stale_30d"])

    def test_several_flags_in_fixed_order_after_existing_candidates(self):
        f = dfacts(behind_by=1, rebase_requests=[NOW - 8 * H], created_at=NOW - 40 * DAY)
        self.assertEqual(types(f), ["ready_unmerged", "dependabot_behind", "dependabot_unresponsive", "dependabot_stale"])
        # draft Dependabot PR: flags still apply after draft handling
        self.assertEqual(types(dict(f, draft=True)), ["dependabot_behind", "dependabot_unresponsive", "dependabot_stale"])

    def test_reminders_then_owner_unresponsive(self):
        f = dfacts(created_at=NOW - 40 * DAY, ledger={"ready_unmerged": [NOW - H]})
        self.assertEqual(planned(f)["type"], "dependabot_stale")
        f["ledger"]["dependabot_stale"] = [NOW - 30 * H, NOW - 13 * H]
        e = planned(f)
        self.assertEqual((e["type"], e["about"], e["audience"]), ("owner_unresponsive", "dependabot_stale", sweep.SUPERVISOR))

    def test_non_dependabot_never_flagged(self):
        bad = dict(behind_by=9, rebase_requests=[NOW - 30 * H], created_at=NOW - 90 * DAY, ledger={"ready_unmerged": [NOW - H]})
        for author in ({"login": "someone", "type": "User"}, {"login": "dependabot[bot]", "type": "User"}, None):
            f = dfacts(author=author, **bad)
            self.assertIsNone(flags(f), author)
            self.assertEqual([t for t in types(f) if t.startswith("dependabot_")], [], author)
            self.assertIsNone(planned(f), author)
        e = planned(facts())
        self.assertIsNone(e["dependabot"])

    def test_summaries_have_no_approval_instruction(self):
        for kind in ("dependabot_behind", "dependabot_unresponsive", "dependabot_stale"):
            self.assertEqual(sweep.TYPES[kind], (sweep.OWNER, sweep.REMIND))
            self.assertNotIn("approv", sweep.SUMMARY[kind])


class DependabotFacts(unittest.TestCase):
    def test_rebase_requests(self):
        comments = [
            {"actor": "someone", "actor_type": "User", "body": "please\n@dependabot rebase", "created_at": iso(NOW - 3 * H)},
            {"actor": "other", "actor_type": "User", "body": "@Dependabot RECREATE", "created_at": iso(NOW - 2 * H)},
            {"actor": "helper[bot]", "actor_type": "Bot", "body": "@dependabot rebase", "created_at": iso(NOW - H)},
            {"actor": "someone", "actor_type": "User", "body": "mail@dependabot rebase", "created_at": iso(NOW - H)},
            {"actor": "someone", "actor_type": "User", "body": "@dependabot rebased it", "created_at": iso(NOW - H)},
            {"actor": "someone", "actor_type": "User", "body": "@dependabot merge", "created_at": iso(NOW - H)},
            {"actor": "dependabot[bot]", "actor_type": "Bot", "body": "Sure, rebasing", "created_at": iso(NOW - 30 * 60)},
        ]
        self.assertEqual(sweep_facts.rebase_requests(comments), [NOW - 3 * H, NOW - 2 * H])
        self.assertEqual(sweep_facts.dependabot_comment_at(comments), NOW - 30 * 60)
        self.assertIsNone(sweep_facts.dependabot_comment_at(comments[:2]))

    def test_behind_by(self):
        def get(path):
            self.assertEqual(path, "/repos/%s/compare/main...%s" % (REPO, HEAD))
            return {"behind_by": 4}

        self.assertEqual(sweep_facts.behind_by(get, REPO, "main", HEAD), 4)

        def boom(path):
            raise sweep_facts.ApiError("x", 404)

        self.assertIsNone(sweep_facts.behind_by(boom, REPO, "main", HEAD))
        self.assertIsNone(sweep_facts.behind_by(lambda p: {"behind_by": "3"}, REPO, "main", HEAD))
        self.assertIsNone(sweep_facts.behind_by(lambda p: [], REPO, "main", HEAD))
        self.assertIsNone(sweep_facts.behind_by(get, REPO, None, HEAD))


class FindingsUnknown(unittest.TestCase):
    """B1: Codex finished the head but no usable marker is on it, so finding resolution is unknown."""

    def test_no_landing_instruction_without_a_usable_marker(self):
        cases = [
            facts(marker=None, reviewed=[HEAD]),
            facts(marker=marker(OLD), reviewed=[OLD, HEAD]),
            facts(marker={"commit_sha": HEAD, "status": "completed"}, reviewed=[HEAD]),
            facts(marker=None, reviewed=THREE),
            facts(marker=None, reviewed=[HEAD], tier=3),
            facts(marker=None, reviewed=[HEAD], ci=model.CI_NONE),
        ]
        for f in cases:
            self.assertEqual(types(f), [], f["marker"])
            self.assertEqual(types(f, cfg(approval_tiers="L2,L3")), [], f["marker"])

    def test_open_p1_still_handled(self):
        self.assertEqual(types(facts(marker=None, reviewed=[HEAD], p1_open=1)), ["findings_unaddressed"])
        self.assertEqual(types(facts(marker=None, reviewed=THREE, p1_open=1)), ["round_cap_p1"])


class RoundCapWaitsForCi(unittest.TestCase):
    """B2: round_cap_reached only when CI is green or absent; CI checks come first."""

    def at_cap(self, ci, age):
        return facts(reviewed=THREE, marker=marker(any_=True, unresolved=True), marker_updated_at=NOW - age, ci=ci)

    def test_ci_first(self):
        self.assertEqual(types(self.at_cap(model.CI_RED, 4 * H)), ["ci_red_stale"])
        self.assertEqual(types(self.at_cap(model.CI_RED, H)), [])
        self.assertEqual(types(self.at_cap(model.CI_PENDING, 7 * H)), ["ci_stuck"])
        self.assertEqual(types(self.at_cap(model.CI_UNKNOWN, H)), [])
        self.assertEqual(types(self.at_cap(model.CI_GREEN, 60)), ["round_cap_reached"])
        self.assertEqual(types(self.at_cap(model.CI_NONE, 60)), ["round_cap_reached"])

    def test_never_requests_review_at_cap(self):
        for ci in (model.CI_RED, model.CI_PENDING, model.CI_GREEN):
            got = types(self.at_cap(ci, 10 * H))
            self.assertNotIn("codex_request", got)
            self.assertNotIn("findings_unaddressed", got)


class RotatingWindow(unittest.TestCase):
    """B3: more than MAX_OPEN_PRS open PRs rotate through hourly windows instead of starving the newest."""

    @staticmethod
    def lister(count):
        items = [{"number": n} for n in range(1, count + 1)]

        def get(path):
            page = int(re.search(r"[?&]page=([0-9]+)", path).group(1))
            return items[(page - 1) * 100 : page * 100]

        return get

    def test_120_prs_covered_once_per_cycle(self):
        get = self.lister(120)
        start = NOW - NOW % (3 * H) + 2 * H  # any three consecutive hours make one cycle
        seen = []
        for hour in range(3):
            nums, dropped = sweep_facts.open_prs(get, REPO, now=start + hour * H + 59 * 60)
            self.assertLessEqual(len(nums), sweep_facts.MAX_OPEN_PRS)
            self.assertEqual(dropped, 120 - len(nums))
            seen.extend(nums)
        self.assertEqual(len(seen), 120)
        self.assertEqual(sorted(seen), list(range(1, 121)))
        # the next hour starts the cycle again
        again, _ = sweep_facts.open_prs(get, REPO, now=start + 3 * H)
        first, _ = sweep_facts.open_prs(get, REPO, now=start)
        self.assertEqual(again, first)

    def test_small_repo_unchanged(self):
        nums, dropped = sweep_facts.open_prs(self.lister(50), REPO, now=NOW + 7 * H)
        self.assertEqual((nums, dropped), (list(range(1, 51)), 0))
        nums, dropped = sweep_facts.open_prs(self.lister(3), REPO)
        self.assertEqual((nums, dropped), ([1, 2, 3], 0))


def add_pr(gh, num, sha, user, created, comments=(), compare=None, committed=None):
    pr7 = gh.routes["/repos/%s/pulls/7" % REPO]
    pr = dict(
        pr7,
        number=num,
        user=user,
        created_at=iso(created),
        head={"sha": sha, "repo": {"full_name": REPO}},
        base={"ref": "main", "repo": {"full_name": REPO}},
    )
    gh.routes["/repos/%s/pulls?state=open" % REPO].append(pr)
    r = "/repos/%s" % REPO
    gh.routes.update(
        {
            "%s/pulls/%d" % (r, num): pr,
            "%s/issues/%d/comments" % (r, num): list(comments),
            "%s/commits/%s/check-runs" % (r, sha): {"check_runs": []},
            "%s/commits/%s/status" % (r, sha): {"statuses": []},
            "%s/pulls/%d/files" % (r, num): [{"filename": "requirements.txt"}],
            "%s/pulls/%d/commits" % (r, num): [{"sha": sha, "commit": {"committer": {"date": iso(committed or created)}}}],
            "%s/pulls/%d/reviews" % (r, num): [],
            "%s/pulls/%d/comments" % (r, num): [],
        }
    )
    if compare is not None:
        gh.routes["%s/compare/main...%s" % (r, sha)] = {"behind_by": compare}


class DependabotCounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plan = os.path.join(self.tmp.name, "plan.json")
        self.summary = os.path.join(self.tmp.name, "summary.md")
        self.gh = FakeGitHub()
        self.urls = []

    def tearDown(self):
        self.tmp.cleanup()

    def http(self, method, url, headers, body=None):
        self.urls.append(url)
        return self.gh(method, url, headers, body)

    def run_plan(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run_gate.main(["sweep-plan", "--out", self.plan], env=env(GITHUB_STEP_SUMMARY=self.summary), http=self.http)
        with open(self.plan, encoding="utf-8") as fh:
            plan = json.load(fh)
        with open(self.summary, encoding="utf-8") as fh:
            summary = fh.read()
        return rc, plan, out.getvalue(), summary

    def test_zero_counts_always_printed(self):
        rc, plan, stdout, summary = self.run_plan()
        self.assertEqual(rc, 0)
        line = "dependabot: open=0 behind=0 unresponsive=0 stale_30d=0"
        self.assertIn(line, stdout.splitlines())
        self.assertIn(line, summary.splitlines())
        self.assertEqual(plan["dependabot"], {"open": 0, "behind": 0, "unresponsive": 0, "stale_30d": 0})
        self.assertEqual(plan["dropped_prs"], 0)

    def test_mixed_counts(self):
        human = {"login": "someone", "type": "User"}
        # stale and behind
        add_pr(self.gh, 9, "d" * 40, BOT, NOW - 45 * DAY, compare=2)
        # rebase asked 10h ago, nothing since; compare fails (no route) -> unknown, not behind
        asked = [{"user": human, "body": "@dependabot rebase", "created_at": iso(NOW - 10 * H)}]
        add_pr(self.gh, 10, "e" * 40, BOT, NOW - 3 * DAY, comments=asked, committed=NOW - 20 * H)
        # healthy Dependabot PR: up to date, request answered by a Dependabot comment
        answered = asked + [{"user": BOT, "body": "rebasing", "created_at": iso(NOW - 9 * H)}]
        add_pr(self.gh, 11, "f" * 40, BOT, NOW - 2 * DAY, comments=answered, compare=0, committed=NOW - 20 * H)
        # human PR that is old, behind and has a rebase request: never counted
        add_pr(self.gh, 12, "9" * 40, human, NOW - 90 * DAY, comments=asked, compare=7, committed=NOW - 20 * H)
        rc, plan, stdout, summary = self.run_plan()
        line = "dependabot: open=3 behind=1 unresponsive=1 stale_30d=1"
        self.assertIn(line, stdout.splitlines())
        self.assertIn(line, summary.splitlines())
        self.assertEqual(plan["dependabot"], {"open": 3, "behind": 1, "unresponsive": 1, "stale_30d": 1})
        by_pr = {i["payload"]["pr"]: i["payload"] for i in plan["items"] if i["mode"] == "sweep"}
        for pr, payload in by_pr.items():
            if pr in (9, 10, 11):
                self.assertIsInstance(payload["dependabot"], dict)
            else:
                self.assertIsNone(payload["dependabot"])
        # the compare API is read for Dependabot PRs only
        compares = sorted(u.rsplit("...", 1)[1] for u in self.urls if "/compare/" in u)
        self.assertEqual(compares, ["d" * 40, "e" * 40, "f" * 40])

    def test_draft_answered_by_newer_head_commit(self):
        human = {"login": "someone", "type": "User"}
        asked = [{"user": human, "body": "@dependabot rebase", "created_at": iso(NOW - 10 * H)}]
        # draft, asked 10h ago, Dependabot pushed 2h ago without commenting: answered
        add_pr(self.gh, 20, "a" * 40, BOT, NOW - 3 * DAY, comments=asked, compare=0, committed=NOW - 2 * H)
        # draft, asked 10h ago, head older than the request: still unanswered
        add_pr(self.gh, 21, "b" * 40, BOT, NOW - 3 * DAY, comments=asked, compare=0, committed=NOW - 20 * H)
        # draft by a person: its commits and check runs are still not read
        add_pr(self.gh, 22, "c" * 40, human, NOW - 3 * DAY, comments=asked, committed=NOW - 20 * H)
        for num in (20, 21, 22):
            self.gh.routes["/repos/%s/pulls/%d" % (REPO, num)]["draft"] = True
        rc, plan, stdout, summary = self.run_plan()
        self.assertEqual(rc, 0)
        self.assertEqual(plan["dependabot"], {"open": 2, "behind": 0, "unresponsive": 1, "stale_30d": 0})
        unresponsive = [
            i["payload"]["pr"]
            for i in plan["items"]
            if i["mode"] == "sweep" and i["payload"].get("type") == "dependabot_unresponsive"
        ]
        self.assertEqual(unresponsive, [21])
        self.assertTrue(any("/pulls/20/commits" in u for u in self.urls))
        # the person's draft still stops before the commit list (and the second check-run read)
        self.assertFalse(any("/pulls/22/commits" in u for u in self.urls))
        runs = "/commits/%s/check-runs"
        self.assertEqual(sum(runs % ("c" * 40) in u for u in self.urls), 1)


if __name__ == "__main__":
    unittest.main()
