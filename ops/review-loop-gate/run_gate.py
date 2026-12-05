#!/usr/bin/env python3
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_loop_gate import model
from review_loop_gate.decide import decide, triage_event
from review_loop_gate.deliver import DeliveryError, deliver
from review_loop_gate.github_facts import ApiError, gather_facts
from review_loop_gate.payload import build_payload
from review_loop_gate.signature import unwrap, verify

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
API_TIMEOUT_SECONDS = 20


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A 3xx comes back as HTTPError with its own code; Authorization never follows a Location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(RefuseRedirects)


def urllib_request(method, url, headers, body=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with OPENER.open(req, timeout=API_TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code, b""


class GitHub:
    def __init__(self, env, http):
        base = env.get("GITHUB_API_URL") or "https://api.github.com"
        if not base.startswith("https://"):
            raise ApiError("GITHUB_API_URL is not https")
        self.base = base.rstrip("/")
        self.http = http
        self.headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": model.SOURCE,
        }
        token = env.get("GH_TOKEN") or ""
        if token:
            self.headers["Authorization"] = "Bearer " + token

    def _call(self, method, path, obj=None):
        body = None if obj is None else json.dumps(obj).encode("utf-8")
        headers = dict(self.headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        where = "%s %s" % (method, path.split("?")[0])
        try:
            status, raw = self.http(method, self.base + path, headers, body)
        except Exception as exc:
            raise ApiError("%s -> %s" % (where, type(exc).__name__)) from None
        if not 200 <= status < 300:
            raise ApiError("%s -> HTTP %s" % (where, status))
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            raise ApiError("%s -> invalid JSON" % where) from None

    def get(self, path):
        return self._call("GET", path)

    def post(self, path, obj):
        return self._call("POST", path, obj)


def _append(path, text):
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def _csv(value):
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _cc(value):
    """Every segment must survive as a slug: an empty segment or a trailing comma stays in and fails."""
    text = (value or "").strip()
    return [part.strip() for part in text.split(",")] if text else []


def cmd_decide(args, env, http):
    repo = env.get("GITHUB_REPOSITORY")
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as fh:
        event = json.load(fh)
    own = _csv(env.get("REVIEW_LOOP_OWN_WORKFLOWS"))
    verdict, value = triage_event(env.get("GITHUB_EVENT_NAME"), event, own_workflow_names=own)
    if verdict == "skip":
        rec = value
        rec["repo"] = repo
    else:
        has_webhook = env.get("HAS_WEBHOOK") == "true"
        facts = gather_facts(GitHub(env, http).get, repo, value, has_webhook, own_workflows=own)
        rec = decide(facts, (env.get("REVIEW_LOOP_OWNER") or "").strip(), _cc(env.get("REVIEW_LOOP_CC")))
    post = rec["decision"] in model.NOTIFY_DECISIONS
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, sort_keys=True)
    head = (rec["head_sha"] or "")[:12]
    _append(env.get("GITHUB_OUTPUT"), "post=%s\n" % ("true" if post else "false"))
    _append(
        env.get("GITHUB_STEP_SUMMARY"),
        "review-loop: `%s` (`%s`) PR #%s head `%s`\n" % (rec["decision"], rec["reason"], rec["pr"], head),
    )
    print(
        "review-loop: decision=%s reason=%s repo=%s pr=%s head=%s would_decide=%s"
        % (rec["decision"], rec["reason"], rec["repo"], rec["pr"], head, rec["would_decide"])
    )
    return 0


def cmd_deliver(args, env, http):
    with open(args.infile, encoding="utf-8") as fh:
        rec = json.load(fh)
    payload = build_payload(rec)
    gh = GitHub(env, http)
    try:
        out = deliver(
            rec,
            payload,
            env.get("REVIEW_LOOP_WEBHOOK") or "",
            gh.get,
            gh.post,
            lambda url, body, headers: http("POST", url, headers, body)[0],
            signing_key=env.get("REVIEW_LOOP_SIGNING_KEY") or "",
            webhook_key=env.get("REVIEW_LOOP_WEBHOOK_KEY") or "",
        )
    except DeliveryError as exc:
        print("review-loop: delivery failed: %s (event_id=%s)" % (exc, payload["event_id"]))
        return 1
    print("review-loop: %s event_id=%s" % (out["outcome"], out["event_id"]))
    _append(env.get("GITHUB_STEP_SUMMARY"), "review-loop delivery: `%s`\n" % out["outcome"])
    return 0


def cmd_verify(args, env):
    with open(args.body, "rb") as fh:
        body = fh.read()
    if args.envelope:
        reason, _payload = unwrap(body, env.get("REVIEW_LOOP_SIGNING_KEY") or "")
        print(reason)
        return 0 if reason == "ok" else 1
    reason = verify(
        body,
        env.get("REVIEW_LOOP_SIGNING_KEY") or "",
        args.timestamp if args.timestamp is not None else env.get("REVIEW_LOOP_TIMESTAMP"),
        args.signature if args.signature is not None else env.get("REVIEW_LOOP_SIGNATURE"),
    )
    print(reason)
    return 0 if reason == "ok" else 1


def main(argv=None, env=None, http=None):
    parser = argparse.ArgumentParser(prog="run_gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("decide").add_argument("--out", required=True)
    sub.add_parser("deliver").add_argument("--in", dest="infile", required=True)
    ver = sub.add_parser("verify")
    ver.add_argument("--body", required=True)
    ver.add_argument("--timestamp")
    ver.add_argument("--signature")
    ver.add_argument("--envelope", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "verify" and args.envelope and (args.timestamp is not None or args.signature is not None):
        parser.error("--envelope carries its own timestamp and signature")
    env = os.environ if env is None else env
    if args.cmd == "verify":
        return cmd_verify(args, env)
    http = urllib_request if http is None else http
    try:
        if args.cmd == "decide":
            return cmd_decide(args, env, http)
        return cmd_deliver(args, env, http)
    except ApiError as exc:
        print("review-loop: GitHub API read failed: %s" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
