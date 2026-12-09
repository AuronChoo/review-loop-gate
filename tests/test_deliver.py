import json
import unittest

from helpers import (
    API, HEAD, NEW, OWNER, FakeHttp, facts, runtime_signing_key, runtime_webhook_key, runtime_webhook_url, sent_payload,
)

from review_loop_gate import deliver as deliver_mod
from review_loop_gate.decide import decide
from review_loop_gate.deliver import DeliveryError, deliver
from review_loop_gate.payload import build_payload, encode
from review_loop_gate.signature import ENVELOPE_SCHEMA, unwrap, verify, wrap


class Harness:

    def __init__(self, url=None, key=None, **fake):
        self.now = 1_800_000_000  # a fixed signing time: no test reads the wall clock
        self.url = runtime_webhook_url() if url is None else url
        self.key = runtime_signing_key() if key is None else key
        self.wkey = runtime_webhook_key()
        self.http = FakeHttp(webhook_url=self.url or None, **fake)

    def _api(self, method, path, obj=None):
        body = None if obj is None else json.dumps(obj).encode()
        status, raw = self.http(method, API + path, {}, body)
        if not 200 <= status < 300:
            raise RuntimeError("HTTP %d" % status)
        return json.loads(raw) if raw else {}

    def run(self, rec):
        return deliver(
            rec,
            build_payload(rec),
            self.url,
            lambda p: self._api("GET", p),
            lambda p, o: self._api("POST", p, o),
            lambda url, body, headers: self.http("POST", url, headers, body)[0],
            signing_key=self.key,
            webhook_key=self.wkey,
            now=self.now,
        )


def notify(**over):
    return decide(facts(**over), OWNER)


class DedupTests(unittest.TestCase):
    def test_first_run_posts_and_records_then_reruns_are_duplicates(self):
        h = Harness()
        rec = notify()
        first = h.run(rec)
        self.assertEqual(first["outcome"], "posted")
        self.assertEqual(len(h.http.posts), 1)
        headers, body = h.http.posts[0]
        sent = sent_payload(body)
        self.assertEqual(sent["event_id"], first["event_id"])
        self.assertEqual(headers["X-Review-Loop-Event-Id"], first["event_id"])
        self.assertEqual(h.http.written()[0], {"state": "success", "context": "review-loop/notify_owner",
                                           "description": first["event_id"]})
        for _ in range(3):
            self.assertEqual(h.run(notify())["outcome"], "duplicate")
        self.assertEqual(len(h.http.posts), 1)

    def test_a_different_decision_on_the_same_head_is_posted_once_more(self):
        h = Harness()
        self.assertEqual(h.run(notify(ci="red"))["outcome"], "posted")
        self.assertEqual(h.run(notify())["outcome"], "posted")
        self.assertEqual(h.run(notify(ci="red"))["outcome"], "duplicate")
        self.assertEqual([sent_payload(b)["decision"] for _h, b in h.http.posts],
                         ["notify_failure", "notify_owner"])

    def test_ci_none_then_green_on_the_same_head_posts_twice(self):
        h = Harness()
        self.assertEqual(h.run(notify(ci="none"))["outcome"], "posted")
        self.assertEqual(h.run(notify(ci="none"))["outcome"], "duplicate")
        self.assertEqual(h.run(notify())["outcome"], "posted")
        self.assertEqual(h.run(notify())["outcome"], "duplicate")
        self.assertEqual([sent_payload(b)["ci"] for _h, b in h.http.posts], ["none", "green"])

    def test_a_record_for_another_event_id_does_not_suppress(self):
        h = Harness()
        h.http.store[HEAD] = [{"state": "success", "context": "review-loop/notify_owner",
                             "description": "rl1:notify_owner:41:000000000000:00"}]
        self.assertEqual(h.run(notify())["outcome"], "posted")

    def test_crash_after_post_before_record_reposts_the_identical_body(self):
        h = Harness()
        h.http.fail.add("status_write")
        with self.assertRaises(DeliveryError) as ctx:
            h.run(notify())
        self.assertEqual(ctx.exception.code, "record_failed")
        self.assertEqual(len(h.http.posts), 1)
        h.http.fail.clear()
        self.assertEqual(h.run(notify())["outcome"], "posted")
        self.assertEqual(len(h.http.posts), 2)
        self.assertEqual(h.http.posts[0][1], h.http.posts[1][1])
        self.assertEqual(h.run(notify())["outcome"], "duplicate")
        self.assertEqual(len(h.http.posts), 2)

    def test_a_retry_at_a_later_time_keeps_the_payload_and_the_event_id(self):
        h = Harness()
        h.http.fail.add("status_write")
        with self.assertRaises(DeliveryError):
            h.run(notify())
        h.http.fail.clear()
        h.now += 90
        self.assertEqual(h.run(notify())["outcome"], "posted")
        first, second = (b for _h, b in h.http.posts)
        self.assertNotEqual(first, second)  # the signed time differs
        self.assertEqual(sent_payload(first), sent_payload(second))
        self.assertEqual(sent_payload(first)["event_id"], sent_payload(second)["event_id"])

    def test_post_failure_records_nothing_so_the_retry_still_posts(self):
        for mode in ("webhook", "webhook_500"):
            h = Harness()
            h.http.fail.add(mode)
            with self.assertRaises(DeliveryError) as ctx:
                h.run(notify())
            self.assertEqual(ctx.exception.code, "post_failed")
            self.assertEqual(h.http.written(), [])
            h.http.fail.clear()
            self.assertEqual(h.run(notify())["outcome"], "posted")

    def test_failure_on_the_same_head_posts_again_only_for_a_new_failing_set(self):
        h = Harness()
        first = notify(ci="red", failing=["check:ci-stage-a:10:failure"])
        rerun_failed = notify(ci="red", failing=["check:ci-stage-a:11:failure"])
        self.assertEqual(h.run(first)["outcome"], "posted")
        self.assertEqual(h.run(first)["outcome"], "duplicate")
        self.assertEqual(h.run(notify())["outcome"], "posted")
        self.assertEqual(h.run(rerun_failed)["outcome"], "posted")
        self.assertEqual(h.run(rerun_failed)["outcome"], "duplicate")
        self.assertEqual([sent_payload(b)["decision"] for _h, b in h.http.posts],
                         ["notify_failure", "notify_owner", "notify_failure"])

    def test_stale_decision_posts_nothing_and_records_nothing(self):
        for change in ({"head": NEW}, {"state": "closed"}, {"state": "closed", "merged": True}):
            h = Harness()
            rec = notify()
            for key, value in change.items():
                setattr(h.http, key, value)
            self.assertEqual(h.run(rec)["outcome"], "stale", change)
            self.assertEqual(h.http.posts, [])
            self.assertEqual(h.http.store, {})

    def test_unreadable_live_pr_never_posts(self):
        h = Harness()
        h.http.pr_reads = 1
        h.http.fail.add("pr_reread")
        with self.assertRaises(DeliveryError) as ctx:
            h.run(notify())
        self.assertEqual(ctx.exception.code, "pr_read_failed")
        self.assertEqual(h.http.posts, [])

    def test_live_pr_is_reread_after_signing_and_a_head_change_then_blocks_the_post(self):
        for change in ({"head": NEW}, {"state": "closed"}):
            h = Harness()
            order = []
            real_sign = deliver_mod.sign

            def spy_sign(body, key, now=None, change=change):
                order.append(("sign", h.http.pr_reads))
                out = real_sign(body, key, now)
                for k, v in change.items():
                    setattr(h.http, k, v)
                return out

            deliver_mod.sign = spy_sign
            try:
                out = h.run(notify())
            finally:
                deliver_mod.sign = real_sign
            self.assertEqual(order, [("sign", 0)])
            self.assertEqual(h.http.pr_reads, 1)
            self.assertEqual(out["outcome"], "stale", change)
            self.assertEqual(h.http.posts, [])
            self.assertEqual(h.http.store, {})
            pr_path = "/repos/%s/pulls/%d" % (h.http.repo, h.http.pr)
            gets = [u for m, u in h.http.calls if m == "GET"]
            self.assertTrue(gets[-1].endswith(pr_path))

    def test_pr_read_is_the_last_github_read_before_the_post(self):
        h = Harness()
        h.run(notify())
        webhook_at = [i for i, (_m, u) in enumerate(h.http.calls) if u == h.url]
        self.assertEqual(len(webhook_at), 1)
        before = h.http.calls[webhook_at[0] - 1]
        self.assertEqual(before[0], "GET")
        self.assertTrue(before[1].endswith("/pulls/%d" % h.http.pr))

    def test_unreadable_dedup_store_never_posts(self):
        h = Harness()
        h.http.fail.add("status_read")
        with self.assertRaises(DeliveryError) as ctx:
            h.run(notify())
        self.assertEqual(ctx.exception.code, "dedup_read_failed")
        self.assertEqual(h.http.posts, [])


class SecretSafetyTests(unittest.TestCase):
    def test_missing_secret_posts_nothing_and_is_not_an_error(self):
        h = Harness(url="")
        self.assertEqual(h.run(notify())["outcome"], "unconfigured")
        self.assertEqual(h.http.calls, [])

    def test_non_https_secret_is_rejected_without_echoing_it(self):
        bad = "http://hooks.example.invalid/" + runtime_webhook_url()[-20:]
        h = Harness(url=bad)
        with self.assertRaises(DeliveryError) as ctx:
            h.run(notify())
        self.assertEqual(ctx.exception.code, "webhook_url_invalid")
        self.assertNotIn(bad, str(ctx.exception))
        self.assertEqual(h.http.calls, [])

    def test_errors_never_contain_the_webhook_url(self):
        for mode in ("webhook", "webhook_500"):
            h = Harness()
            h.http.fail.add(mode)
            with self.assertRaises(DeliveryError) as ctx:
                h.run(notify())
            self.assertNotIn(h.url, str(ctx.exception))
            self.assertNotIn(h.url.rsplit("/", 1)[1], repr(ctx.exception))

    def test_payload_body_never_contains_the_webhook_url(self):
        h = Harness()
        h.run(notify())
        self.assertNotIn(h.url.encode(), h.http.posts[0][1])
        self.assertIn(HEAD.encode(), h.http.posts[0][1])

    def test_every_post_is_a_signed_envelope_that_unwraps(self):
        h = Harness()
        rec = notify()
        out = h.run(rec)
        headers, body = h.http.posts[0]
        ts = headers["X-Review-Loop-Timestamp"]
        sig = headers["X-Review-Loop-Signature"]
        self.assertRegex(ts, r"\A[0-9]+\Z")
        self.assertRegex(sig, r"\Asha256=[0-9a-f]{64}\Z")
        env = json.loads(body)
        self.assertEqual(sorted(env), ["payload", "schema", "signature", "timestamp"])
        self.assertEqual((env["schema"], env["timestamp"], env["signature"]), (ENVELOPE_SCHEMA, ts, sig))
        reason, payload = unwrap(body, h.key, now=h.now)
        self.assertEqual(reason, "ok")
        self.assertEqual(payload, encode(build_payload(rec)))
        self.assertEqual(verify(payload, h.key, ts, sig, now=h.now), "ok")
        self.assertEqual(unwrap(body, runtime_signing_key(), now=h.now), ("bad_signature", None))
        self.assertEqual(unwrap(body, h.wkey, now=h.now), ("bad_signature", None))
        self.assertEqual(headers["X-Review-Loop-Event-Id"], out["event_id"])
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn(h.key, json.dumps(out))

    def test_bearer_carries_the_webhook_key_and_no_header_carries_the_signing_key(self):
        h = Harness()
        h.run(notify())
        headers, body = h.http.posts[0]
        self.assertEqual(headers["Authorization"], "Bearer " + h.wkey)
        self.assertNotIn("X-Automation-Key", headers)
        self.assertEqual({name for name, value in headers.items() if h.wkey in value}, {"Authorization"})
        for name, value in headers.items():
            self.assertNotIn(h.key, value, name)
            self.assertNotIn(h.url, value, name)
        self.assertNotIn(h.key.encode(), body)
        self.assertNotIn(h.wkey.encode(), body)

    def test_fixed_clock_is_used_for_the_timestamp(self):
        h = Harness()
        rec = notify()
        deliver(rec, build_payload(rec), h.url, lambda p: h._api("GET", p), lambda p, o: h._api("POST", p, o),
                lambda url, body, headers: h.http("POST", url, headers, body)[0], signing_key=h.key,
                webhook_key=h.wkey, now=1_800_000_000)
        headers, body = h.http.posts[0]
        self.assertEqual(headers["X-Review-Loop-Timestamp"], "1800000000")
        self.assertEqual(body, wrap(encode(build_payload(rec)), h.key, now=1_800_000_000))
        self.assertEqual(unwrap(body, h.key, now=1_800_000_300)[0], "ok")
        self.assertEqual(unwrap(body, h.key, now=1_800_000_301), ("expired", None))

    def test_webhook_without_signing_key_is_refused_before_any_call(self):
        for key in ("", None):
            h = Harness()
            h.key = key
            with self.assertRaises(DeliveryError) as ctx:
                h.run(notify())
            self.assertEqual(ctx.exception.code, "unsigned_refused")
            self.assertNotIn(h.url, str(ctx.exception))
            self.assertEqual(h.http.calls, [])
            self.assertEqual(h.http.posts, [])

    def test_webhook_without_webhook_key_is_refused_before_any_call(self):
        for wkey in ("", None, b"bytes"):
            h = Harness()
            h.wkey = wkey
            with self.assertRaises(DeliveryError) as ctx:
                h.run(notify())
            self.assertEqual(ctx.exception.code, "unauthenticated_refused")
            for text in (str(ctx.exception), repr(ctx.exception)):
                self.assertNotIn(h.url, text)
                self.assertNotIn(h.key, text)
            self.assertEqual(h.http.calls, [])
            self.assertEqual(h.http.posts, [])

    def test_identical_keys_are_refused_before_any_call(self):
        h = Harness()
        h.wkey = h.key
        with self.assertRaises(DeliveryError) as ctx:
            h.run(notify())
        self.assertEqual(ctx.exception.code, "keys_not_distinct")
        self.assertIn("keys_not_distinct", deliver_mod.ERROR_CODES)
        for text in (str(ctx.exception), repr(ctx.exception), str(ctx.exception.args)):
            self.assertNotIn(h.key, text)
            self.assertNotIn(h.url, text)
        self.assertEqual(h.http.calls, [])
        self.assertEqual(h.http.posts, [])
        self.assertEqual(h.http.store, {})

    def test_no_webhook_key_and_no_webhook_is_still_unconfigured(self):
        h = Harness(url="")
        h.wkey = ""
        self.assertEqual(h.run(notify())["outcome"], "unconfigured")
        self.assertEqual(h.http.calls, [])

    def test_no_signing_key_and_no_webhook_is_still_unconfigured(self):
        h = Harness(url="")
        h.key = ""
        self.assertEqual(h.run(notify())["outcome"], "unconfigured")
        self.assertEqual(h.http.calls, [])

    def test_errors_never_contain_the_signing_key(self):
        for mode in ("webhook", "webhook_500", "status_write", "status_read", "pr_reread"):
            h = Harness()
            h.http.fail.add(mode)
            if mode == "pr_reread":
                h.http.pr_reads = 1
            with self.assertRaises(DeliveryError) as ctx:
                h.run(notify())
            for text in (str(ctx.exception), repr(ctx.exception), str(ctx.exception.args)):
                self.assertNotIn(h.key, text, mode)
                self.assertNotIn(h.wkey, text, mode)
                self.assertNotIn("Bearer", text, mode)
                self.assertNotIn(h.url, text, mode)

    def test_a_raising_transport_that_echoes_headers_leaks_nothing(self):
        h = Harness()

        def leaky(url, body, headers):
            raise ValueError("bad header %r for %s" % (headers, url))

        rec = notify()
        with self.assertRaises(DeliveryError) as ctx:
            deliver(rec, build_payload(rec), h.url, lambda p: h._api("GET", p), lambda p, o: h._api("POST", p, o),
                    leaky, signing_key=h.key, webhook_key=h.wkey)
        self.assertEqual(ctx.exception.code, "post_failed")
        for text in (str(ctx.exception), repr(ctx.exception)):
            self.assertNotIn(h.key, text)
            self.assertNotIn(h.wkey, text)
            self.assertNotIn("Bearer", text)
            self.assertNotIn(h.url, text)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_non_string_signing_key_is_refused(self):
        h = Harness()
        h.key = h.key.encode()
        with self.assertRaises(DeliveryError) as ctx:
            h.run(notify())
        self.assertEqual(ctx.exception.code, "unsigned_refused")
        self.assertEqual(h.http.calls, [])


if __name__ == "__main__":
    unittest.main()
