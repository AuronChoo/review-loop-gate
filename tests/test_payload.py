import json
import unittest

from helpers import HEAD, OLD, OWNER, facts

from review_loop_gate.decide import decide
from review_loop_gate.payload import EVENT_ID_RE, build_payload, encode, event_id

FIELDS = {"schema", "event_id", "source", "kind", "decision", "repo", "pr", "head_sha", "owner",
          "cc", "ci", "findings", "why", "summary"}


class EventIdTests(unittest.TestCase):
    def test_same_pr_head_decision_gives_the_same_id(self):
        a = event_id("acme/widgets", 41, HEAD, "notify_owner", "green")
        self.assertEqual(a, event_id("ACME/WIDGETS", 41, HEAD.upper(), "notify_owner", "green"))
        self.assertRegex(a, EVENT_ID_RE)
        self.assertTrue(a.startswith("rl1:notify_owner:41:" + HEAD[:12] + ":"))

    def test_any_component_change_gives_a_new_id(self):
        base = event_id("acme/widgets", 41, HEAD, "notify_owner", "green")
        others = {
            event_id("acme/gadgets", 41, HEAD, "notify_owner", "green"),
            event_id("acme/widgets", 42, HEAD, "notify_owner", "green"),
            event_id("acme/widgets", 41, OLD, "notify_owner", "green"),
            event_id("acme/widgets", 41, HEAD, "notify_failure", "red"),
            event_id("acme/widgets", 41, HEAD[:12] + "f" * 28, "notify_owner", "green"),
        }
        self.assertNotIn(base, others)
        self.assertEqual(len(others), 5)

    def test_ci_state_is_part_of_the_id(self):
        green = event_id("acme/widgets", 41, HEAD, "notify_owner", "green")
        none = event_id("acme/widgets", 41, HEAD, "notify_owner", "none")
        self.assertNotEqual(green, none)
        self.assertTrue(none.startswith("rl1:notify_owner:41:" + HEAD[:12] + ":"))
        self.assertRegex(none, EVENT_ID_RE)
        for bad in (None, ""):
            with self.assertRaises(ValueError):
                event_id("acme/widgets", 41, HEAD, "notify_owner", bad)

    def test_failing_set_splits_failure_cycles_but_not_reruns_of_the_same_set(self):
        one = event_id("acme/widgets", 41, HEAD, "notify_failure", "red", ["check:a:1:failure"])
        self.assertEqual(one, event_id("acme/widgets", 41, HEAD, "notify_failure", "red", ["check:a:1:failure"]))
        self.assertNotEqual(one, event_id("acme/widgets", 41, HEAD, "notify_failure", "red", ["check:a:2:failure"]))
        both = ["check:a:1:failure", "status:b:3:error"]
        self.assertEqual(event_id("acme/widgets", 41, HEAD, "notify_failure", "red", both),
                         event_id("acme/widgets", 41, HEAD, "notify_failure", "red", list(reversed(both))))
        self.assertNotEqual(one, event_id("acme/widgets", 41, HEAD, "notify_failure", "red", both))

    def test_fits_the_owner_event_shape_for_long_inputs(self):
        eid = event_id("ExampleOrgInc/" + "m" * 100, 999999, "ab" * 32, "notify_failure", "red")
        self.assertRegex(eid, EVENT_ID_RE)

    def test_skip_has_no_event_id(self):
        with self.assertRaises(ValueError):
            event_id("acme/widgets", 41, HEAD, "skip", "green")


class PayloadTests(unittest.TestCase):
    def test_notify_owner_payload(self):
        p = build_payload(decide(facts(), OWNER))
        self.assertEqual(set(p), FIELDS)
        self.assertEqual(p["schema"], "review-loop-webhook.v1")
        self.assertEqual(p["source"], "github-action-review-loop")
        self.assertEqual((p["kind"], p["decision"], p["owner"], p["ci"]),
                         ("codex_done", "notify_owner", "alpha", "green"))
        self.assertEqual((p["repo"], p["pr"], p["head_sha"]), ("acme/widgets", 41, HEAD))
        self.assertEqual(p["why"], {"codes": ["codex_completed_ci_green"], "detail": None})
        self.assertEqual(p["findings"], {"has_any_findings": False, "has_unresolved_findings": False})
        self.assertIn("#41", p["summary"])

    def test_failure_payload_is_a_notice(self):
        p = build_payload(decide(facts(ci="red", repo="acme/gadgets"), "beta", ["gamma"]))
        self.assertEqual((p["kind"], p["decision"], p["owner"], p["cc"]),
                         ("notice", "notify_failure", "beta", ["gamma"]))
        self.assertEqual(p["why"]["codes"], ["ci_red_after_codex_completed"])

    def test_skips_are_never_posted(self):
        with self.assertRaises(ValueError):
            build_payload(decide(facts(ci="pending"), OWNER))

    def test_encoding_is_canonical(self):
        p = build_payload(decide(facts(), OWNER))
        self.assertEqual(encode(p), encode(json.loads(encode(p).decode("utf-8"))))


if __name__ == "__main__":
    unittest.main()
