import hashlib
import hmac
import json
import unittest

from helpers import runtime_signing_key

from review_loop_gate import signature
from review_loop_gate.signature import ENVELOPE_SCHEMA, REASONS, SignatureError, sign, unwrap, verify, wrap

NOW = 1_800_000_000
BODY = b'{"event_id":"rl1:notify_owner:41:abc","pr":41}'


class SignTests(unittest.TestCase):
    def setUp(self):
        self.key = runtime_signing_key()

    def test_sign_matches_the_published_scheme(self):
        ts, sig = sign(BODY, self.key, now=NOW)
        self.assertEqual(ts, str(NOW))
        want = hmac.new(self.key.encode(), str(NOW).encode() + b"." + BODY, hashlib.sha256).hexdigest()
        self.assertEqual(sig, "sha256=" + want)
        self.assertNotIn(self.key, sig)

    def test_sign_then_verify_is_ok(self):
        ts, sig = sign(BODY, self.key, now=NOW)
        self.assertEqual(verify(BODY, self.key, ts, sig, now=NOW), "ok")
        self.assertEqual(verify(bytearray(BODY), self.key.encode(), ts, sig, now=NOW), "ok")

    def test_sign_fails_closed(self):
        for body, key, now, reason in (
            (BODY, "", NOW, "missing_key"),
            (BODY, None, NOW, "missing_key"),
            (BODY, 123, NOW, "missing_key"),
            (BODY.decode(), self.key, NOW, "bad_body"),
            (None, self.key, NOW, "bad_body"),
            (BODY, self.key, "1800000000", "bad_timestamp"),
            (BODY, self.key, True, "bad_timestamp"),
            (BODY, self.key, -5, "bad_timestamp"),
        ):
            with self.assertRaises(SignatureError) as ctx:
                sign(body, key, now=now)
            self.assertEqual(ctx.exception.reason, reason)
            self.assertNotIn(self.key, str(ctx.exception))

    def test_default_now_is_current_time(self):
        ts, sig = sign(BODY, self.key)
        self.assertEqual(verify(BODY, self.key, ts, sig), "ok")


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.key = runtime_signing_key()
        self.ts, self.sig = sign(BODY, self.key, now=NOW)

    def check(self, want, body=BODY, key=None, ts=None, sig=None, now=NOW):
        got = verify(body, self.key if key is None else key, self.ts if ts is None else ts,
                     self.sig if sig is None else sig, now=now)
        self.assertIn(got, REASONS)
        self.assertEqual(got, want)

    def test_tampered_body(self):
        self.check("bad_signature", body=BODY.replace(b"41", b"42"))
        self.check("bad_signature", body=BODY + b" ")

    def test_wrong_key(self):
        self.check("bad_signature", key=runtime_signing_key())

    def test_skew_boundary(self):
        self.check("ok", now=NOW + 300)
        self.check("ok", now=NOW - 300)
        self.check("expired", now=NOW + 301)
        self.check("expired", now=NOW - 301)

    def test_missing_parts(self):
        self.check("missing_key", key="")
        self.check("missing_key", key=b"")
        self.assertEqual(verify(BODY, None, self.ts, self.sig, now=NOW), "missing_key")
        self.check("missing_timestamp", ts="")
        self.assertEqual(verify(BODY, self.key, None, self.sig, now=NOW), "missing_timestamp")
        self.check("missing_signature", sig="")
        self.assertEqual(verify(BODY, self.key, self.ts, None, now=NOW), "missing_signature")

    def test_malformed_parts(self):
        self.check("bad_body", body=BODY.decode())
        for ts in ("-1800000000", "1800000000.0", " 1800000000", "18e8", "abc", "1" * 13):
            self.check("bad_timestamp", ts=ts)
        self.assertEqual(verify(BODY, self.key, NOW, self.sig, now=NOW), "bad_timestamp")
        hexpart = self.sig[len("sha256="):]
        for sig in (hexpart, "sha1=" + hexpart, "SHA256=" + hexpart, "sha256=" + hexpart.upper(),
                    "sha256=" + hexpart[:-1], self.sig + "0", self.sig + "\n"):
            self.check("bad_signature", sig=sig)
        self.assertEqual(verify(BODY, self.key, self.ts, b"x", now=NOW), "bad_signature")
        self.check("bad_timestamp", now="later")

    def test_mismatch_uses_compare_digest(self):
        calls = []
        real = signature.hmac.compare_digest

        def spy(a, b):
            calls.append(1)
            return real(a, b)

        signature.hmac.compare_digest = spy
        try:
            self.check("ok")
            self.check("bad_signature", key=runtime_signing_key())
        finally:
            signature.hmac.compare_digest = real
        self.assertEqual(len(calls), 2)


def envelope_of(**fields):
    return json.dumps(fields, separators=(",", ":")).encode("utf-8")


class EnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.key = runtime_signing_key()
        self.env = wrap(BODY, self.key, now=NOW)
        self.obj = json.loads(self.env)

    def test_wrap_is_canonical_and_round_trips(self):
        ts, sig = sign(BODY, self.key, now=NOW)
        want = json.dumps(
            {"schema": ENVELOPE_SCHEMA, "timestamp": ts, "signature": sig, "payload": BODY.decode()},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode()
        self.assertEqual(self.env, want)
        self.assertEqual(ENVELOPE_SCHEMA, "review-loop-signed.v1")
        self.assertEqual(unwrap(self.env, self.key, now=NOW), ("ok", BODY))
        self.assertEqual(unwrap(bytearray(self.env), self.key.encode(), now=NOW), ("ok", BODY))
        self.assertNotIn(self.key.encode(), self.env)

    def test_non_ascii_payload_round_trips_byte_for_byte(self):
        body = '{"summary":"café ✓"}'.encode("utf-8")
        self.assertEqual(unwrap(wrap(body, self.key, now=NOW), self.key, now=NOW), ("ok", body))

    def test_tampered_payload(self):
        bad = envelope_of(**dict(self.obj, payload=BODY.decode().replace("41", "42")))
        self.assertEqual(unwrap(bad, self.key, now=NOW), ("bad_signature", None))

    def test_tampered_timestamp(self):
        bad = envelope_of(**dict(self.obj, timestamp=str(NOW + 1)))
        self.assertEqual(unwrap(bad, self.key, now=NOW), ("bad_signature", None))
        self.assertEqual(unwrap(envelope_of(**dict(self.obj, timestamp=NOW)), self.key, now=NOW),
                         ("bad_timestamp", None))

    def test_signature_from_another_key(self):
        other = wrap(BODY, runtime_signing_key(), now=NOW)
        self.assertEqual(unwrap(other, self.key, now=NOW), ("bad_signature", None))

    def test_expired(self):
        self.assertEqual(unwrap(self.env, self.key, now=NOW + 300)[0], "ok")
        self.assertEqual(unwrap(self.env, self.key, now=NOW + 301), ("expired", None))
        self.assertEqual(unwrap(self.env, self.key, now=NOW - 301), ("expired", None))
        self.assertEqual(unwrap(self.env, self.key, now=NOW + 1000, max_skew=1000)[0], "ok")

    def test_duplicate_keys_are_rejected(self):
        raw = self.env.decode()
        dup_payload = raw[:-1] + ',"payload":"{}"}'
        dup_schema = '{"schema":"x",' + raw[1:]
        for text in (dup_payload, dup_schema):
            self.assertEqual(unwrap(text.encode(), self.key, now=NOW), ("bad_envelope", None))

    def test_malformed_envelopes(self):
        for bad in (
            b"\xff\xfe" + self.env,
            self.env[:-1],
            b"[]",
            b'"x"',
            b"",
            envelope_of(**dict(self.obj, schema="review-loop-signed.v2")),
            envelope_of(**{k: v for k, v in self.obj.items() if k != "schema"}),
            envelope_of(**dict(self.obj, payload={"a": 1})),
            envelope_of(**{k: v for k, v in self.obj.items() if k != "payload"}),
            envelope_of(**dict(self.obj, extra=1)),
            self.env.replace(b'"payload":"', b'"payload":"\\ud800'),
        ):
            self.assertEqual(unwrap(bad, self.key, now=NOW), ("bad_envelope", None), bad)
        self.assertEqual(unwrap(self.env.decode(), self.key, now=NOW), ("bad_body", None))

    def test_missing_parts_keep_the_verify_reasons(self):
        self.assertEqual(unwrap(self.env, "", now=NOW), ("missing_key", None))
        no_ts = envelope_of(**{k: v for k, v in self.obj.items() if k != "timestamp"})
        self.assertEqual(unwrap(no_ts, self.key, now=NOW), ("missing_timestamp", None))
        no_sig = envelope_of(**{k: v for k, v in self.obj.items() if k != "signature"})
        self.assertEqual(unwrap(no_sig, self.key, now=NOW), ("missing_signature", None))

    def test_wrap_fails_closed(self):
        for body, key, reason in ((b"\xff", self.key, "bad_body"), (BODY, "", "missing_key"), ("x", self.key, "bad_body")):
            with self.assertRaises(SignatureError) as ctx:
                wrap(body, key, now=NOW)
            self.assertEqual(ctx.exception.reason, reason)

    def test_every_unwrap_reason_is_in_the_closed_set(self):
        self.assertIn("bad_envelope", REASONS)
        self.assertEqual(
            REASONS,
            {"ok", "missing_key", "bad_body", "missing_timestamp", "missing_signature", "bad_timestamp",
             "expired", "bad_signature", "bad_envelope"},
        )


if __name__ == "__main__":
    unittest.main()
