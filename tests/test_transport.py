import email.message
import http.server
import io
import json
import socket
import threading
import unittest
import urllib.request
import urllib.response
from unittest import mock

from helpers import HEAD, OWNER, FakeHttp, facts, runtime_signing_key, runtime_token, runtime_webhook_key

from review_loop_gate.decide import decide
from review_loop_gate.deliver import DeliveryError, deliver
from review_loop_gate.github_facts import ApiError
from review_loop_gate.payload import build_payload

import run_gate

REDIRECTS = (301, 302, 303, 307, 308)


class Server:
    def __init__(self, test, handler):
        self.hits = []
        server = self
        cls = type("H", (handler,), {"log_message": lambda *a: None, "server_ref": server})
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), cls)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        test.addCleanup(self.close)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Sink(http.server.BaseHTTPRequestHandler):
    def _record(self):
        self.server_ref.hits.append((self.command, self.path, dict(self.headers)))
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = _record


class Redirector(http.server.BaseHTTPRequestHandler):
    target = ""

    def _redirect(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        self.server_ref.hits.append((self.command, self.path, dict(self.headers)))
        code = int(self.path.strip("/").split("/")[0].split("?")[0])
        self.send_response(code)
        self.send_header("Location", self.target + "/landed")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = _redirect


class InProcessRedirectTests(unittest.TestCase):
    """Drives the real module opener with its HTTP handler's socket step replaced."""

    def setUp(self):
        self.seen = []
        handler = next(h for h in run_gate.OPENER.handlers if isinstance(h, urllib.request.HTTPHandler))

        def fake_open(req):
            self.seen.append((req.get_method(), req.full_url, dict(req.header_items())))
            code = int(req.full_url.rsplit("/", 1)[1])
            hdrs = email.message.Message()
            hdrs["Location"] = "http://elsewhere.example.invalid/landed"
            resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, code)
            resp.msg = "Redirect"
            return resp

        patcher = mock.patch.object(handler, "http_open", fake_open)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_module_opener_has_no_following_redirect_handler(self):
        kinds = [type(h) for h in run_gate.OPENER.handlers]
        self.assertIn(run_gate.RefuseRedirects, kinds)
        self.assertNotIn(urllib.request.HTTPRedirectHandler, kinds)

    def test_every_redirect_comes_back_as_its_code_and_is_not_followed(self):
        secret = runtime_webhook_key()
        for code in REDIRECTS:
            for method, body in (("GET", None), ("POST", b"{}")):
                status, raw = run_gate.urllib_request(
                    method, "http://origin.example.invalid/%d" % code, {"Authorization": "Bearer " + secret}, body
                )
                self.assertEqual((status, raw), (code, b""), (code, method))
        self.assertEqual(len(self.seen), 2 * len(REDIRECTS))
        self.assertTrue(all("elsewhere" not in url for _m, url, _h in self.seen))


def _bind_refused():
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", 0))
        finally:
            probe.close()
    except OSError:  # PermissionError in a sandbox; other errors when the host has no IPv4 loopback
        return True
    return False


@unittest.skipIf(_bind_refused(), "this host cannot bind 127.0.0.1")
class RedirectTests(unittest.TestCase):
    def setUp(self):
        self.sink = Server(self, Sink)
        handler = type("R", (Redirector,), {"target": self.sink.url})
        self.redirector = Server(self, handler)

    def test_transport_refuses_every_redirect_and_keeps_its_code(self):
        secret = runtime_webhook_key()
        for code in REDIRECTS:
            for method, body in (("GET", None), ("POST", b"{}")):
                headers = {"Authorization": "Bearer " + secret, "Content-Type": "application/json"}
                status, raw = run_gate.urllib_request(method, "%s/%d" % (self.redirector.url, code), headers, body)
                self.assertEqual((status, raw), (code, b""), (code, method))
        self.assertEqual(len(self.redirector.hits), 2 * len(REDIRECTS))
        self.assertEqual(self.redirector.hits[0][2].get("Authorization"), "Bearer " + secret)
        self.assertEqual(self.sink.hits, [])

    def test_sink_is_reachable_directly(self):
        status, _raw = run_gate.urllib_request("GET", self.sink.url + "/x", {})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.sink.hits), 1)

    def test_github_api_redirect_is_an_api_error_and_the_token_stays_put(self):
        token = runtime_token()
        gh = run_gate.GitHub({"GH_TOKEN": token}, run_gate.urllib_request)
        gh.base = self.redirector.url
        for code in REDIRECTS:
            with self.assertRaises(ApiError) as ctx:
                gh.get("/%d/repos/x/y" % code)
            self.assertIn("HTTP %d" % code, str(ctx.exception))
            self.assertNotIn(token, str(ctx.exception))
        self.assertEqual(self.sink.hits, [])

    def test_webhook_redirect_is_post_failed_and_nothing_is_recorded(self):
        fake = FakeHttp()
        api = "https://api.github.com"

        def api_call(method, path, obj=None):
            status, raw = fake(method, api + path, {}, None if obj is None else json.dumps(obj).encode())
            if not 200 <= status < 300:
                raise RuntimeError("HTTP %d" % status)
            return json.loads(raw) if raw else {}

        rec = decide(facts(), OWNER)
        wkey = runtime_webhook_key()
        for code in REDIRECTS:
            local = "%s/%d/hook" % (self.redirector.url, code)
            with self.assertRaises(DeliveryError) as ctx:
                deliver(
                    rec,
                    build_payload(rec),
                    "https://hooks.example.invalid/review-loop",
                    lambda p: api_call("GET", p),
                    lambda p, o: api_call("POST", p, o),
                    lambda url, body, headers: run_gate.urllib_request("POST", local, headers, body)[0],
                    signing_key=runtime_signing_key(),
                    webhook_key=wkey,
                )
            self.assertEqual(ctx.exception.code, "post_failed")
            self.assertIn("HTTP %d" % code, str(ctx.exception))
            self.assertNotIn(wkey, str(ctx.exception))
        self.assertEqual(fake.written(HEAD), [])
        self.assertEqual(self.sink.hits, [])
        self.assertEqual(len(self.redirector.hits), len(REDIRECTS))
        self.assertTrue(all(h[2].get("Authorization") == "Bearer " + wkey for h in self.redirector.hits))


if __name__ == "__main__":
    unittest.main()
