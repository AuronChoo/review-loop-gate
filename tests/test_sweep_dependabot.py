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
        self.assertEqual(
            flags(f),
            {"behind": True, "rebase_unanswered": False, "stale_30d": False, "ci_failed": False, "conflicted": False},
        )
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


STUCK = ("dependabot_ci_failed", "dependabot_conflicted")
HUMAN = {"login": "someone", "type": "User"}
# Codex never reviewed the head: the generic candidates are codex_request / codex_unresponsive.
UNREVIEWED = dict(reviewed=[], marker=None)


def stuck_types(f, c=None):
    return [t for t in types(f, c) if t in STUCK]


class DependabotStuck(unittest.TestCase):
    def test_ci_red_is_ci_failed(self):
        f = dfacts(ci=model.CI_RED)
        self.assertTrue(flags(f)["ci_failed"])
        self.assertFalse(flags(f)["conflicted"])
        self.assertEqual(types(f), ["dependabot_ci_failed"])
        e = planned(f)
        self.assertEqual((e["type"], e["audience"], e["attempt"], e["about"]), ("dependabot_ci_failed", sweep.OWNER, 1, None))
        self.assertEqual(e["ci"], model.CI_RED)
        self.assertEqual(
            e["dependabot"],
            {"behind": False, "rebase_unanswered": False, "stale_30d": False, "ci_failed": True, "conflicted": False},
        )
        self.assertEqual(e["age_minutes"], 20 * 60)
        self.assertTrue(e["event_id"].startswith("rs1:dependabot_ci_failed:7:"))
        self.assertIn(sweep.SUMMARY["dependabot_ci_failed"], e["summary"])

    def test_conflict_is_conflicted(self):
        f = dfacts(mergeable=False)
        self.assertTrue(flags(f)["conflicted"])
        self.assertFalse(flags(f)["ci_failed"])
        self.assertEqual(types(f), ["dependabot_conflicted"])
        e = planned(f)
        self.assertEqual((e["type"], e["audience"]), ("dependabot_conflicted", sweep.OWNER))
        self.assertTrue(e["dependabot"]["conflicted"])

    def test_both_in_fixed_order(self):
        f = dfacts(ci=model.CI_RED, mergeable=False)
        self.assertEqual(stuck_types(f), ["dependabot_ci_failed", "dependabot_conflicted"])
        self.assertEqual(planned(f)["type"], "dependabot_ci_failed")
        f["ledger"] = {"dependabot_ci_failed": [NOW - H]}
        self.assertEqual(planned(f)["type"], "dependabot_conflicted")

    def test_unknown_states_never_count(self):
        for ci in (model.CI_GREEN, model.CI_PENDING, model.CI_UNKNOWN, model.CI_NONE, None):
            f = dfacts(ci=ci)
            self.assertFalse(flags(f)["ci_failed"], ci)
            self.assertEqual(stuck_types(f), [], ci)
            self.assertEqual(stuck_types(dict(f, **UNREVIEWED)), [], ci)
        for mergeable in (True, None):
            f = dfacts(mergeable=mergeable)
            self.assertFalse(flags(f)["conflicted"], mergeable)
            self.assertEqual(stuck_types(f), [], mergeable)
        self.assertFalse(flags(dfacts(mergeable="false"))["conflicted"])
        self.assertFalse(flags(dfacts(ci="RED"))["ci_failed"])

    def test_grace_period_from_head_push(self):
        # a fresh head: Dependabot may still push again; wait ci_red_hours / conflict_hours
        f = dfacts(ci=model.CI_RED, mergeable=False, head_pushed_at=NOW - 2 * H)
        self.assertTrue(flags(f)["ci_failed"] and flags(f)["conflicted"])
        self.assertEqual(stuck_types(f), [])
        self.assertEqual(stuck_types(dict(f, head_pushed_at=NOW - 3 * H)), ["dependabot_ci_failed"])
        self.assertEqual(stuck_types(dict(f, head_pushed_at=NOW - 6 * H)), list(STUCK))
        self.assertEqual(stuck_types(f, cfg(thresholds="ci_red_hours=1,conflict_hours=1")), list(STUCK))
        # unknown push time: nothing
        self.assertEqual(stuck_types(dict(f, head_pushed_at=None)), [])

    def test_non_dependabot_never_flagged(self):
        for author in (HUMAN, {"login": "dependabot[bot]", "type": "User"}, None):
            for f in (
                dfacts(author=author, ci=model.CI_RED),
                dfacts(author=author, mergeable=False),
                dfacts(author=author, ci=model.CI_RED, mergeable=False, **UNREVIEWED),
            ):
                self.assertIsNone(flags(f), author)
                self.assertEqual(stuck_types(f), [], author)
        # behaviour for other PRs is unchanged: the generic candidates still fire
        self.assertEqual(types(dfacts(author=HUMAN, ci=model.CI_RED)), ["ci_red_stale"])
        self.assertEqual(types(dfacts(author=HUMAN, mergeable=False, marker_updated_at=NOW - 7 * H)), ["merge_conflict"])
        self.assertEqual(types(dfacts(author=HUMAN, ci=model.CI_RED, **UNREVIEWED)), ["codex_request", "codex_unresponsive"])

    def test_closed_fork_or_bad_head(self):
        for kw in (dict(pr_state="closed"), dict(from_fork=True), dict(from_fork=None), dict(head_sha="abc")):
            f = dfacts(ci=model.CI_RED, mergeable=False, **kw)
            self.assertEqual(types(f), [], kw)
            self.assertIsNone(planned(f), kw)
        self.assertIsNone(flags(dfacts(pr_state="closed", ci=model.CI_RED)))

    def test_draft_dependabot_pr(self):
        # drafts are handled by draft_idle; their review facts are not read, so no stuck events
        for kw in (dict(ci=model.CI_RED), dict(mergeable=False), dict(ci=model.CI_RED, mergeable=False)):
            f = dfacts(draft=True, **kw)
            self.assertEqual(stuck_types(f), [], kw)
            self.assertEqual(types(f), [], kw)
            self.assertIsNone(planned(f), kw)
            # a reviewed draft as read by sweep_facts (review facts left empty): still nothing
            self.assertEqual(types(dfacts(draft=True, reviewed=[], marker=None, **kw)), [], kw)
            # idle draft: draft_idle as for any draft
            self.assertEqual(types(dfacts(draft=True, updated_at=NOW - 50 * H, **kw)), ["draft_idle"], kw)
            # the flags still report the state, and non-draft behaviour is unchanged
            self.assertEqual(flags(f)["ci_failed"], "ci" in kw)
            self.assertTrue(stuck_types(dfacts(**kw)), kw)
        # the other Dependabot flags still apply to drafts
        f = dfacts(draft=True, rebase_requests=[NOW - 8 * H], created_at=NOW - 40 * DAY, ci=model.CI_RED)
        self.assertEqual(types(f), ["dependabot_unresponsive", "dependabot_stale"])

    def test_reminders_then_owner_unresponsive(self):
        for kind, kw in (("dependabot_ci_failed", dict(ci=model.CI_RED)), ("dependabot_conflicted", dict(mergeable=False))):
            f = dfacts(ledger={kind: [NOW - H]}, **kw)
            # inside remind_every_hours: nothing (the generic ci_red_stale / merge_conflict is replaced)
            self.assertIsNone(planned(f), kind)
            f["ledger"] = {kind: [NOW - 13 * H]}
            e = planned(f)
            self.assertEqual((e["type"], e["attempt"]), (kind, 2), kind)
            f["ledger"] = {kind: [NOW - 30 * H, NOW - 13 * H]}
            e = planned(f)
            self.assertEqual((e["type"], e["about"], e["audience"]), ("owner_unresponsive", kind, sweep.SUPERVISOR), kind)
            self.assertIn("(%s)" % kind, e["summary"])
            self.assertTrue(e["dependabot"]["ci_failed"] or e["dependabot"]["conflicted"])
            got = sweep.plan_pr(f, NOW, cfg(), REPO)
            self.assertEqual(got[0], "owner_unresponsive." + kind)
            self.assertEqual(sweep.context_for(got[0]), "review-loop/sweep-owner_unresponsive." + kind)
            # without a supervisor, or once escalated: no more on this condition
            self.assertIsNone(planned(f, cfg(supervisor="")), kind)
            f["ledger"]["owner_unresponsive." + kind] = [NOW - H]
            self.assertIsNone(planned(f), kind)

    def test_max_reminders_override(self):
        f = dfacts(ci=model.CI_RED, ledger={"dependabot_ci_failed": [NOW - 30 * H, NOW - 13 * H]})
        e = planned(f, cfg(thresholds="max_reminders=3"))
        self.assertEqual((e["type"], e["attempt"]), ("dependabot_ci_failed", 3))

    def test_priority_over_generic_review_candidates(self):
        # Codex never reviewed the head: before this change codex_request and codex_unresponsive held the slot
        for kw, kind in ((dict(ci=model.CI_RED), "dependabot_ci_failed"), (dict(mergeable=False), "dependabot_conflicted")):
            f = dfacts(**dict(UNREVIEWED, **kw))
            self.assertEqual(types(f), [kind, "codex_request", "codex_unresponsive"])
            self.assertEqual(planned(f)["type"], kind)
            f["ledger"] = {"codex_request": [NOW - 2 * H], "codex_unresponsive": [NOW - H]}
            self.assertEqual(planned(f)["type"], kind)
        # Codex reviewed, CI red: the Dependabot event replaces ci_red_stale (no second chain for it)
        self.assertEqual(types(dfacts(ci=model.CI_RED)), ["dependabot_ci_failed"])
        f = dfacts(ci=model.CI_RED, ledger={"ci_red_stale": [NOW - H]})
        self.assertEqual(planned(f)["type"], "dependabot_ci_failed")
        # conflict on a reviewed head: replaces merge_conflict
        self.assertEqual(types(dfacts(mergeable=False)), ["dependabot_conflicted"])
        # red CI hides the conflict from the review path, but the Dependabot conflict is still raised
        self.assertEqual(types(dfacts(ci=model.CI_RED, mergeable=False)), list(STUCK))
        # findings_unaddressed is not replaced; it stays after the stuck candidate
        f = dfacts(ci=model.CI_RED, p1_open=1)
        self.assertEqual(types(f), ["dependabot_ci_failed", "findings_unaddressed"])
        # the other Dependabot flags stay last
        f = dfacts(ci=model.CI_RED, behind_by=2, created_at=NOW - 40 * DAY)
        self.assertEqual(types(f), ["dependabot_ci_failed", "dependabot_stale"])

    def test_escalations_keep_priority_over_stuck(self):
        # at the round cap with an open P1: the human must see round_cap_p1 before the owner reminder
        for kw, kind in ((dict(ci=model.CI_RED), "dependabot_ci_failed"), (dict(mergeable=False), "dependabot_conflicted")):
            f = dfacts(reviewed=THREE, marker=marker(any_=True, unresolved=True), p1_open=1, **kw)
            got = types(f)
            self.assertEqual(got[:2], ["round_cap_p1", kind], kw)
            e = planned(f)
            self.assertEqual((e["type"], e["audience"]), ("round_cap_p1", sweep.ESCALATE), kw)
            # once round_cap_p1 was sent, the stuck reminder takes the slot
            f["ledger"] = {"round_cap_p1": [NOW - H]}
            self.assertEqual(planned(f)["type"], kind, kw)
            # over the round cap: over_round_cap also stays ahead
            f = dfacts(reviewed=["4" * 40] + THREE, marker=marker(any_=True, unresolved=True), p1_open=1, **kw)
            got = types(f)
            self.assertLess(got.index("over_round_cap"), got.index(kind), kw)
            self.assertTrue(all(sweep.TYPES[t][0] == sweep.ESCALATE for t in got[: got.index(kind)]), got)

    def test_generic_suppressed_during_grace_period(self):
        # head pushed 2h ago (inside the Dependabot grace) but the Codex marker is 7h old, so the generic
        # ci_red_stale / merge_conflict would be due: it must not start a second reminder chain
        for kw, generic in ((dict(ci=model.CI_RED), "ci_red_stale"), (dict(mergeable=False), "merge_conflict")):
            f = dfacts(head_pushed_at=NOW - 2 * H, marker_updated_at=NOW - 7 * H, **kw)
            self.assertEqual(stuck_types(f), [], generic)
            self.assertNotIn(generic, types(f))
            self.assertEqual(types(f), [], generic)
            self.assertIsNone(planned(f), generic)
            # non-Dependabot PR with the same facts: unchanged, the generic candidate fires
            self.assertEqual(types(dict(f, author=HUMAN)), [generic], generic)

    def test_generic_suppressed_with_unknown_head_push(self):
        for kw, generic in ((dict(ci=model.CI_RED), "ci_red_stale"), (dict(mergeable=False), "merge_conflict")):
            f = dfacts(head_pushed_at=None, marker_updated_at=NOW - 7 * H, **kw)
            self.assertEqual(types(f), [], generic)
            self.assertIsNone(planned(f), generic)
            self.assertEqual(types(dict(f, author=HUMAN)), [generic], generic)

    def test_generic_suppressed_even_with_generic_ledger(self):
        # an earlier generic chain on the ledger never resumes on a Dependabot PR
        f = dfacts(head_pushed_at=NOW - 2 * H, marker_updated_at=NOW - 7 * H, ci=model.CI_RED,
                   ledger={"ci_red_stale": [NOW - 30 * H, NOW - 13 * H]})
        self.assertIsNone(planned(f))

    def test_after_escalation_generic_condition_is_not_repeated(self):
        f = dfacts(
            ci=model.CI_RED,
            ledger={"dependabot_ci_failed": [NOW - 30 * H, NOW - 13 * H], "owner_unresponsive.dependabot_ci_failed": [NOW - H]},
        )
        self.assertIsNone(planned(f))
        f = dfacts(**dict(UNREVIEWED, ci=model.CI_RED, ledger=dict(f["ledger"])))
        self.assertEqual(planned(f)["type"], "codex_request")

    def test_reviewed_but_conclusion_unknown_is_conservative(self):
        # Codex finished the head (review or receipt) but no usable marker is on it: the review path says
        # nothing about CI or landing, and the Dependabot stuck events follow the same rule
        unknown_states = (
            dict(reviewed=[HEAD], marker=None),
            dict(reviewed=[HEAD], marker={"commit_sha": "1" * 40, "status": "completed"}),
            dict(reviewed=[HEAD], marker={"commit_sha": HEAD, "status": "completed"}),
            dict(reviewed=[HEAD], marker={"commit_sha": HEAD, "status": "completed", "has_unresolved_findings": "no"}),
        )
        for state in unknown_states:
            for kw in (dict(ci=model.CI_RED), dict(mergeable=False), dict(ci=model.CI_RED, mergeable=False)):
                f = dfacts(**dict(state, **kw))
                self.assertTrue(sweep._review_conclusion_unknown(f), state)
                self.assertEqual(stuck_types(f), [], (state, kw))
                self.assertEqual(types(f), [], (state, kw))
                self.assertIsNone(planned(f), (state, kw))
                # the flags themselves still report the state
                self.assertEqual(flags(f)["ci_failed"], "ci" in kw)
                # non-Dependabot PR: unchanged, also nothing
                self.assertEqual(types(dict(f, author=HUMAN)), [], (state, kw))
        # an open P1 makes the conclusion known: the stuck event fires ahead of the P1 candidate
        f = dfacts(reviewed=[HEAD], marker=None, ci=model.CI_RED, p1_open=1)
        self.assertFalse(sweep._review_conclusion_unknown(f))
        self.assertEqual(types(f), ["dependabot_ci_failed", "findings_unaddressed"])
        # not yet reviewed (the main stuck case) still fires, and so does a known conclusion
        self.assertEqual(stuck_types(dfacts(ci=model.CI_RED, **UNREVIEWED)), ["dependabot_ci_failed"])
        self.assertEqual(stuck_types(dfacts(ci=model.CI_RED, reviewed=[], marker=marker(status="running"))), ["dependabot_ci_failed"])
        self.assertEqual(stuck_types(dfacts(ci=model.CI_RED, marker=marker(unresolved=True))), ["dependabot_ci_failed"])
        self.assertEqual(stuck_types(dfacts(mergeable=False)), ["dependabot_conflicted"])

    def test_conflicted_suppresses_behind(self):
        # a conflicted Dependabot PR goes to a coding agent; never also say "ask Dependabot to rebase it"
        f = dfacts(mergeable=False, behind_by=4)
        self.assertTrue(flags(f)["behind"] and flags(f)["conflicted"])
        self.assertEqual(types(f), ["dependabot_conflicted"])
        f["ledger"] = {"dependabot_conflicted": [NOW - H]}
        self.assertIsNone(planned(f))
        # also inside the conflict grace period and with an unknown head push time
        self.assertNotIn("dependabot_behind", types(dfacts(mergeable=False, behind_by=4, head_pushed_at=NOW - H)))
        self.assertNotIn("dependabot_behind", types(dfacts(mergeable=False, behind_by=4, head_pushed_at=None)))
        # unknown mergeable or clean: behind still fires
        for mergeable in (True, None):
            self.assertIn("dependabot_behind", types(dfacts(mergeable=mergeable, behind_by=4)), mergeable)

    def test_ci_failed_suppresses_behind(self):
        # red CI and behind, no conflict: the coding agent fixes the branch; never also ask Dependabot to rebase
        f = dfacts(ci=model.CI_RED, mergeable=True, behind_by=4)
        self.assertTrue(flags(f)["behind"] and flags(f)["ci_failed"])
        self.assertFalse(flags(f)["conflicted"])
        self.assertEqual(types(f), ["dependabot_ci_failed"])
        # within the dependabot_ci_failed reminder interval: nothing falls through to dependabot_behind
        f["ledger"] = {"dependabot_ci_failed": [NOW - H]}
        self.assertIsNone(planned(f))
        # also inside the CI grace period and with an unknown head push time
        self.assertNotIn("dependabot_behind", types(dfacts(ci=model.CI_RED, behind_by=4, head_pushed_at=NOW - H)))
        self.assertNotIn("dependabot_behind", types(dfacts(ci=model.CI_RED, behind_by=4, head_pushed_at=None)))
        # CI not red: behind still fires
        for ci in (model.CI_GREEN, model.CI_PENDING, model.CI_UNKNOWN, model.CI_NONE):
            self.assertIn("dependabot_behind", types(dfacts(ci=ci, behind_by=4)), ci)

    def test_behind_kept_where_stuck_events_do_not_apply(self):
        # draft or reviewed-but-conclusion-unknown: no stuck event replaces the behind reminder
        for kw in (dict(mergeable=False), dict(ci=model.CI_RED), dict(ci=model.CI_RED, mergeable=False)):
            f = dfacts(draft=True, behind_by=4, **kw)
            self.assertEqual(types(f), ["dependabot_behind"], kw)
            self.assertEqual(planned(f)["type"], "dependabot_behind", kw)
            f = dfacts(reviewed=[HEAD], marker=None, behind_by=4, **kw)
            self.assertTrue(sweep._review_conclusion_unknown(f))
            self.assertEqual(types(f), ["dependabot_behind"], kw)
            self.assertEqual(planned(f)["type"], "dependabot_behind", kw)

    def test_summaries(self):
        for kind in STUCK:
            self.assertEqual(sweep.TYPES[kind], (sweep.OWNER, sweep.REMIND))
            text = sweep.SUMMARY[kind]
            text.encode("ascii")
            self.assertIn("coding agent", text)
            self.assertIn("do not wait for Dependabot", text)
            self.assertNotIn("approv", text)
            self.assertNotIn("@", text)
            self.assertFalse(text.endswith("."))
            # a coding agent push makes the PR non-Dependabot: never claim it will be auto-merged
            self.assertNotIn("push the fix to the PR", text)
            self.assertNotIn("push the result to the PR", text)
            self.assertIn("auto-merge no longer lands the PR", text)
            # landing must not bypass the review rules (an open P1 at the round cap needs a human)
            self.assertNotIn("merge it yourself", text)
            self.assertNotIn("once CI is green", text)
            self.assertIn("landing follows the normal review and merge rules for the PR", text)
            self.assertIn("unresolved P1 findings on the latest head", text)
            self.assertIn("a human decides where the rules require it", text)
        self.assertIn("fix the failing checks", sweep.SUMMARY["dependabot_ci_failed"])
        self.assertIn("rebase", sweep.SUMMARY["dependabot_conflicted"])
        self.assertIn("resolve the conflict", sweep.SUMMARY["dependabot_conflicted"])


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
    """B3: more than MAX_OPEN_PRS open PRs rotate through windows instead of starving the newest."""

    @staticmethod
    def lister(count):
        items = [{"number": n} for n in range(1, count + 1)]

        def get(path):
            page = int(re.search(r"[?&]page=([0-9]+)", path).group(1))
            return items[(page - 1) * 100 : page * 100]

        return get

    def covered(self, count, rotations):
        """Union of the windows that open_prs picks for each rotation value, checked per run."""
        get = self.lister(count)
        seen = set()
        for rotation in rotations:
            nums, dropped = sweep_facts.open_prs(get, REPO, rotation=rotation)
            self.assertLessEqual(len(nums), sweep_facts.MAX_OPEN_PRS)
            self.assertEqual(dropped, count - len(nums))
            seen.update(nums)
        return seen

    def test_120_prs_covered_once_per_cycle(self):
        get = self.lister(120)
        seen = []
        for rotation in range(41, 44):  # any three consecutive counter values make one cycle
            nums, dropped = sweep_facts.open_prs(get, REPO, rotation=rotation)
            self.assertLessEqual(len(nums), sweep_facts.MAX_OPEN_PRS)
            self.assertEqual(dropped, 120 - len(nums))
            seen.extend(nums)
        self.assertEqual(sorted(seen), list(range(1, 121)))
        # the next value starts the cycle again
        again, _ = sweep_facts.open_prs(get, REPO, rotation=44)
        first, _ = sweep_facts.open_prs(get, REPO, rotation=41)
        self.assertEqual(again, first)

    def sweep_rotations(self, hours, first_run=1, run_number=True):
        """Rotation counters that cmd_sweep_plan derives for runs at the given Unix hours."""
        out = []
        for i, hour in enumerate(hours):
            env = {"GITHUB_RUN_NUMBER": str(first_run + i)} if run_number else {}
            out.append(run_gate._run_rotation(env, hour * H + 23 * 60))
        return out

    def test_every_two_hours_reaches_both_windows(self):
        """The B3 defect: a cron of every 2 hours always hit window 0 of 2 under the Unix-hour rule."""
        even_hours = [NOW // H - (NOW // H) % 2 + 2 * k for k in range(4)]
        hour_rule = self.covered(100, [h for h in even_hours])
        self.assertEqual(hour_rule, set(range(1, 51)))  # the old rule starves PRs 51-100
        self.assertEqual(self.covered(100, self.sweep_rotations(even_hours[:2])), set(range(1, 101)))
        # every 6 hours with 3 windows had the same defect
        six = [NOW // H - (NOW // H) % 6 + 6 * k for k in range(3)]
        self.assertEqual(self.covered(150, self.sweep_rotations(six, first_run=7)), set(range(1, 151)))

    def test_hourly_still_covers_every_window(self):
        hours = [NOW // H + k for k in range(3)]
        self.assertEqual(self.covered(120, self.sweep_rotations(hours)), set(range(1, 121)))
        # outside GitHub Actions (no run number) the Unix hour still rotates an hourly schedule
        self.assertEqual(self.covered(120, self.sweep_rotations(hours, run_number=False)), set(range(1, 121)))

    def test_irregular_manual_runs_take_the_next_window(self):
        hours = [NOW // H, NOW // H, NOW // H + 5, NOW // H + 6]  # two runs in one hour, then a gap
        rotations = self.sweep_rotations(hours, first_run=200)
        self.assertEqual([r % 2 for r in rotations], [0, 1, 0, 1])
        self.assertEqual(self.covered(100, rotations[:2]), set(range(1, 101)))

    def test_rerun_keeps_its_window(self):
        env = {"GITHUB_RUN_NUMBER": "9", "GITHUB_RUN_ATTEMPT": "2"}
        self.assertEqual(run_gate._run_rotation(env, NOW), 9)

    def test_bad_run_number_falls_back_to_the_hour(self):
        for raw in ("", " ", "x1", "-3", "1.5", "\u0663", "9" * 19):
            self.assertEqual(run_gate._run_rotation({"GITHUB_RUN_NUMBER": raw}, NOW), NOW // H, raw)
        self.assertEqual(run_gate._run_rotation({"GITHUB_RUN_NUMBER": " 12 "}, NOW), 12)

    def test_small_repo_unchanged(self):
        nums, dropped = sweep_facts.open_prs(self.lister(50), REPO, rotation=7)
        self.assertEqual((nums, dropped), (list(range(1, 51)), 0))
        nums, dropped = sweep_facts.open_prs(self.lister(3), REPO)
        self.assertEqual((nums, dropped), ([1, 2, 3], 0))

    def test_without_rotation_the_first_window(self):
        for rotation in (None, -1, True, 1.0, "1"):
            nums, dropped = sweep_facts.open_prs(self.lister(120), REPO, rotation=rotation)
            self.assertEqual((nums, dropped), (list(range(1, 51)), 70), rotation)

    def test_sweep_plan_uses_the_run_number(self):
        calls = []
        real = run_gate.open_prs

        def spy(api_get, repo, rotation=None):
            calls.append(rotation)
            return [], 0

        run_gate.open_prs = spy
        tmp = tempfile.TemporaryDirectory()
        try:
            out = os.path.join(tmp.name, "plan.json")
            with contextlib.redirect_stdout(io.StringIO()):
                for number in ("31", "32"):
                    run_gate.main(["sweep-plan", "--out", out], env=env(GITHUB_RUN_NUMBER=number), http=FakeGitHub())
                run_gate.main(["sweep-plan", "--out", out], env=env(), http=FakeGitHub())
        finally:
            run_gate.open_prs = real
            tmp.cleanup()
        self.assertEqual(calls, [31, 32, NOW // H])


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
        # Dependabot PRs read base...head (dependabot_behind); the human PR reads head...base (base overlap)
        compares = sorted(u.split("/compare/", 1)[1].split("?")[0] for u in self.urls if "/compare/" in u)
        self.assertEqual(compares, ["9" * 40 + "...main", "main..." + "d" * 40, "main..." + "e" * 40, "main..." + "f" * 40])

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
