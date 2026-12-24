#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_loop_gate import auto_merge, dependabot_merge, linked_issues, model, quiet, tier1
from review_loop_gate.decide import decide, decide_pr_event, triage_event
from review_loop_gate.deliver import DeliveryError, deliver
from review_loop_gate import github_facts
from review_loop_gate.github_facts import ApiError, gather_facts, paged, pr_facts
from review_loop_gate.marker import FULL_SHA_RE
from review_loop_gate.payload import build_payload
from review_loop_gate.signature import unwrap, verify
from review_loop_gate import sweep, sweep_facts
from review_loop_gate.sweep_facts import gather_pr, open_prs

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
            raise ApiError("%s -> HTTP %s" % (where, status), status=status)
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            raise ApiError("%s -> invalid JSON" % where) from None

    def get(self, path):
        return self._call("GET", path)

    def post(self, path, obj):
        return self._call("POST", path, obj)

    def put(self, path, obj):
        return self._call("PUT", path, obj)

    def patch(self, path, obj):
        return self._call("PATCH", path, obj)

    def delete(self, path):
        return self._call("DELETE", path)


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


QUIET_PREFIX = "review-loop-quiet"


def _quiet_info(gh, repo, pr, raw, head):
    """The facts quiet.check reads: author, live state and head, CI on the head, open Codex P1s."""
    info = dict(pr_facts(raw))
    info["live_head"] = (info.get("head_sha") or "").lower() or None
    info["author"] = github_facts.identity_facts(raw)["author"]
    runs, statuses = github_facts._ci_results(gh.get, repo, head)
    info["ci"] = github_facts.ci_state(runs, statuses)[0]
    owner, _sep, name = repo.partition("/")
    threads = sweep_facts.unresolved_p1_threads(gh.post, owner, name, pr)
    reviews = paged(gh.get, "/repos/%s/pulls/%d/reviews" % (repo, pr))
    review_comments = paged(gh.get, "/repos/%s/pulls/%d/comments" % (repo, pr))
    info["p1_open"] = sweep_facts.p1_open(review_comments, reviews, head, threads)
    return info


def _quiet_filter(rec, raw, gh, repo, pr, env):
    """Hold back a notification that needs no action (quiet.py), or return rec unchanged.

    Fail-open: a bad quiet_authors list, a failed read, a rule that does not hold or an audit
    status that cannot be written all send the notification as before. Every decision it takes on a
    notification is logged; a held one is also recorded as a commit status before it is held."""
    authors, bad = quiet.parse_authors(env.get("REVIEW_LOOP_QUIET_AUTHORS"))
    if bad:
        print("%s: warning: %s; filter off, notification sent as before" % (QUIET_PREFIX, bad))
        return rec
    if not quiet.applies(rec, authors):
        return rec
    event_id = build_payload(rec)["event_id"]
    try:
        info = _quiet_info(gh, repo, pr, raw, rec["head_sha"])
    except Exception as exc:  # fail-open; class name only, the message may echo request data
        print("%s: sent event_id=%s why=facts_unreadable:%s" % (QUIET_PREFIX, event_id, type(exc).__name__))
        return rec
    hold, checks = quiet.check(rec, info, authors)
    if not hold:
        print("%s: sent event_id=%s rule=%s checks=%s" % (QUIET_PREFIX, event_id, quiet.RULE_MERGED_QUIET_AUTHOR,
                                                           quiet.checks_text(checks)))
        return rec
    try:
        gh.post("/repos/%s/statuses/%s" % (repo, rec["head_sha"]), quiet.audit_status(event_id))
    except Exception as exc:
        print("%s: sent event_id=%s why=audit_not_written:%s" % (QUIET_PREFIX, event_id, getattr(exc, "status", None)
                                                                 or type(exc).__name__))
        return rec
    held = quiet.held_record(rec, event_id, checks)
    line = "%s: held event_id=%s reason=%s rule=%s audit=%s checks=%s" % (
        QUIET_PREFIX, event_id, quiet.REASON, quiet.RULE_MERGED_QUIET_AUTHOR, held["quiet"]["audit"],
        quiet.checks_text(checks))
    print(line)
    _append(env.get("GITHUB_STEP_SUMMARY"), "%s\n" % line)
    return held


def cmd_decide(args, env, http):
    repo = env.get("GITHUB_REPOSITORY")
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as fh:
        event = json.load(fh)
    own = _csv(env.get("REVIEW_LOOP_OWN_WORKFLOWS"))
    verdict, value = triage_event(env.get("GITHUB_EVENT_NAME"), event, own_workflow_names=own)
    if verdict == "skip":
        rec = value
        rec["repo"] = repo
    elif verdict == "pr_event":
        pr, decision, pr_event = value
        gh = GitHub(env, http)
        raw = gh.get("/repos/%s/pulls/%d" % (repo, pr))
        facts = pr_facts(raw)
        facts.update(repo=repo, pr=pr, webhook_configured=env.get("HAS_WEBHOOK") == "true")
        owner = (env.get("REVIEW_LOOP_OWNER") or "").strip()
        rec = decide_pr_event(facts, decision, pr_event, owner, _cc(env.get("REVIEW_LOOP_CC")))
        rec = _quiet_filter(rec, raw, gh, repo, pr, env)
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


def _sweep_config(env):
    return sweep.Config(
        (env.get("REVIEW_LOOP_OWNER") or "").strip(),
        _cc(env.get("REVIEW_LOOP_CC")),
        supervisor=(env.get("REVIEW_LOOP_SUPERVISOR") or "").strip(),
        approval_tiers=env.get("REVIEW_LOOP_APPROVAL_TIERS", "L2,L3"),
        default_tier=env.get("REVIEW_LOOP_DEFAULT_TIER") or "L2",
        thresholds=env.get("REVIEW_LOOP_THRESHOLDS") or "",
        l3_paths=env.get("REVIEW_LOOP_L3_PATHS") or "",
    )


def _now(env, clock):
    raw = env.get("REVIEW_LOOP_NOW")
    if raw:
        if not raw.isdigit():
            raise sweep.ConfigError("REVIEW_LOOP_NOW must be Unix seconds")
        return int(raw)
    return int(clock())


def _run_rotation(env, now):
    """Window rotation counter: the caller workflow's run number, else the Unix hour.

    GITHUB_RUN_NUMBER grows by one per run of the caller workflow (scheduled or manual) and stays
    the same on a re-run, so consecutive runs take consecutive windows at any schedule interval.
    The Unix hour is the fallback outside GitHub Actions; it rotates only with an hourly schedule.
    """
    raw = (env.get("GITHUB_RUN_NUMBER") or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 18:
        return int(raw)
    return int(now) // 3600


def cmd_sweep_plan(args, env, http, clock):
    """Read-only: list open PRs, replay the gate decision, plan at most one sweep event per PR."""
    repo = env.get("GITHUB_REPOSITORY")
    cfg = _sweep_config(env)
    now = _now(env, clock)
    own = _csv(env.get("REVIEW_LOOP_OWN_WORKFLOWS"))
    gh = GitHub(env, http)
    numbers, dropped = open_prs(gh.get, repo, rotation=_run_rotation(env, now))
    items, rows, errors = [], [], 0
    bots = {"open": 0, "behind": 0, "unresponsive": 0, "stale_30d": 0}
    fix_round = cfg.t["max_fix_round_lines"] > 0 or cfg.t["max_new_files_per_round"] > 0
    for pr in numbers:
        try:
            facts = gather_pr(gh.get, repo, pr, own_workflows=own, api_post=gh.post, read_fix_round=fix_round)
        except ApiError as exc:
            errors += 1
            rows.append((pr, "-", "read_failed", str(exc)))
            continue
        except Exception as exc:  # one malformed PR must not stop the sweep of the others
            errors += 1
            rows.append((pr, "-", "read_failed", type(exc).__name__))
            continue
        facts["tier"] = sweep.tier_of(facts, cfg.default_tier, cfg.rules)
        flags = sweep.dependabot_flags(facts, now, cfg)
        if flags is not None:
            bots["open"] += 1
            bots["behind"] += flags["behind"] is True
            bots["unresponsive"] += flags["rebase_unanswered"]
            bots["stale_30d"] += flags["stale_30d"]
        head = (facts.get("head_sha") or "")[:12]
        rec = decide(facts, cfg.owner, cfg.cc)
        if rec["decision"] in model.NOTIFY_DECISIONS:
            payload = build_payload(rec)
            if payload["event_id"] not in (facts.get("gate_sent") or []):
                items.append({"mode": "gate", "rec": rec, "payload": payload})
                rows.append((pr, head, "gate_replay", rec["reason"]))
                continue
        planned = sweep.plan_pr(facts, now, cfg, repo)
        if planned is None:
            rows.append((pr, head, "none", rec["reason"]))
            continue
        slot, event = planned
        items.append({"mode": "sweep", "context": sweep.context_for(slot), "payload": event})
        rows.append((pr, head, event["type"], event["audience"]))
    capped = items[: cfg.t["max_events"]]
    out = {
        "schema": "review-loop-sweep-plan.v1",
        "repo": repo,
        "now": now,
        "items": capped,
        "deferred": len(items) - len(capped),
        "dropped_prs": dropped,
        "read_errors": errors,
        "dependabot": bots,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, sort_keys=True)
    _append(env.get("GITHUB_OUTPUT"), "count=%d\n" % len(capped))
    counts = "dependabot: open=%(open)d behind=%(behind)d unresponsive=%(unresponsive)d stale_30d=%(stale_30d)d" % bots
    lines = ["| PR | head | sweep | why |", "|---|---|---|---|"]
    lines += ["| #%s | `%s` | `%s` | `%s` |" % row for row in rows]
    _append(env.get("GITHUB_STEP_SUMMARY"), "\n".join(lines) + "\n\n" + counts + "\n")
    for row in rows:
        print("review-loop-sweep: pr=%s head=%s plan=%s why=%s" % row)
    print(counts)
    print(
        "review-loop-sweep: planned=%d deferred=%d dropped_prs=%d read_errors=%d"
        % (len(capped), out["deferred"], dropped, errors)
    )
    return 1 if errors else 0


def cmd_sweep_deliver(args, env, http):
    with open(args.infile, encoding="utf-8") as fh:
        plan = json.load(fh)
    gh = GitHub(env, http)
    failed = 0
    for item in plan.get("items") or []:
        payload = item["payload"]
        if item.get("mode") == "gate":
            rec, context = item["rec"], None
        elif item.get("mode") == "sweep" and payload.get("schema") == sweep.SCHEMA:
            rec = {"repo": payload["repo"], "pr": payload["pr"], "head_sha": payload["head_sha"], "decision": "sweep"}
            context = item["context"]
            if not isinstance(context, str) or not context.startswith(sweep.CONTEXT_PREFIX):
                failed += 1
                print("review-loop-sweep: refused item with a foreign context")
                continue
        else:
            failed += 1
            print("review-loop-sweep: refused unknown plan item")
            continue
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
                context=context,
            )
        except DeliveryError as exc:
            failed += 1
            print("review-loop-sweep: delivery failed: %s (event_id=%s)" % (exc, payload["event_id"]))
            continue
        except Exception as exc:  # keep delivering the other items; class name only, never the message
            failed += 1
            print("review-loop-sweep: delivery failed: %s (event_id=%s)" % (type(exc).__name__, payload.get("event_id")))
            continue
        print("review-loop-sweep: %s event_id=%s" % (out["outcome"], out["event_id"]))
        _append(env.get("GITHUB_STEP_SUMMARY"), "- `%s` `%s`\n" % (out["event_id"], out["outcome"]))
    return 1 if failed else 0


DEPENDABOT_PREFIX = "review-loop-dependabot"


def _dependabot_candidates(get, repo):
    """(PR numbers to evaluate, dropped count). Pre-filters on the API user in the open-PR list payload.

    A PR whose author the list did not show is kept; cmd_dependabot_merge checks it after gather_pr.
    """
    listed = []
    prefix = "/repos/%s/pulls?state=open" % repo

    def capture(path):
        data = get(path)
        if path.startswith(prefix) and isinstance(data, list):
            listed.extend(data)
        return data

    numbers, _dropped = open_prs(capture, repo)
    authors = {}
    order = []
    for item in listed:
        num = item.get("number") if isinstance(item, dict) else None
        user = item.get("user") if isinstance(item, dict) else None
        valid = isinstance(num, int) and not isinstance(num, bool) and num > 0
        if valid and isinstance(user, dict) and num not in authors:
            authors[num] = user
            order.append(num)
    out = [n for n in order if dependabot_merge.is_dependabot(authors[n])]
    out += [n for n in numbers if n not in authors and n not in out]
    limit = sweep_facts.MAX_OPEN_PRS
    return out[:limit], max(0, len(out) - limit)


def _merge(gh, repo, pr, head, method):
    try:
        reply = gh.put("/repos/%s/pulls/%d/merge" % (repo, pr), {"sha": head, "merge_method": method})
    except ApiError as exc:
        return "merge_failed:%s" % (exc.status if isinstance(exc.status, int) else "none")
    except Exception:  # never let one merge stop the others; no message, it may echo request data
        return "merge_failed:none"
    if isinstance(reply, dict) and reply.get("merged") is True:
        return "merged"
    return "merge_failed:200"


def cmd_dependabot_merge(args, env, http):
    """Merge Dependabot PRs whose CI is green and that have no unresolved Codex P1.

    Each merge pins the evaluated head SHA, so GitHub refuses it if the head moved since. Merge
    refusals are outcomes (exit 0); a failed read is exit 1, after the other PRs were handled.
    """
    repo = env.get("GITHUB_REPOSITORY")
    block_on = dependabot_merge.parse_block_on(env.get("REVIEW_LOOP_BLOCK_ON") or dependabot_merge.BLOCK_ON_P1)
    method = dependabot_merge.parse_merge_method(env.get("REVIEW_LOOP_MERGE_METHOD") or "squash")
    codex_review = dependabot_merge.parse_codex_review(
        env.get("REVIEW_LOOP_CODEX_REVIEW") or dependabot_merge.CODEX_REVIEW_REQUIRED
    )
    dry_run = env.get("REVIEW_LOOP_DRY_RUN") == "true"
    policy = tier1.Policy(
        env.get("REVIEW_LOOP_TIER1") or "",
        env.get("REVIEW_LOOP_TIER1_ENFORCE") == "true",
        env.get("REVIEW_LOOP_COOLDOWN_HOURS"),
    )
    if policy and policy.classes - {tier1.DEPENDABOT}:
        raise dependabot_merge.ConfigError("tier1 classes docs and tests belong to the auto-merge job")
    tier1_dry = bool(policy) and not policy.enforce
    now = int(time.time())
    own = _csv(env.get("REVIEW_LOOP_OWN_WORKFLOWS"))
    gh = GitHub(env, http)
    if args.pr is not None:
        numbers, dropped, single = [args.pr], 0, True
    else:
        numbers, dropped = _dependabot_candidates(gh.get, repo)
        single = False
    rows, errors, merged = [], 0, 0
    for pr in numbers:
        try:
            facts = gather_pr(gh.get, repo, pr, own_workflows=own, api_post=gh.post)
        except Exception:  # one PR must not stop the others; class names and messages stay out of the log
            errors += 1
            rows.append((pr, "-", "read_failed"))
            continue
        if not single and not dependabot_merge.is_dependabot(facts.get("author")):
            continue
        verdict = dependabot_merge.evaluate(facts, block_on, codex_review, policy=policy or None, now=now)
        raw_head = facts.get("head_sha")
        head = raw_head.lower() if isinstance(raw_head, str) else ""
        if policy:
            print(tier1.log_line(DEPENDABOT_PREFIX, pr, head[:12], verdict["decision"] == dependabot_merge.MERGE,
                                 verdict["reasons"], policy))
        if verdict["decision"] != dependabot_merge.MERGE:
            result = "skip:%s" % verdict["reason"]
        elif tier1_dry:
            result = "tier1_dry_run_would_merge"
        elif dry_run:
            result = "dry_run_would_merge"
        else:
            result = _merge(gh, repo, pr, head, method)
            merged += result == "merged"
        rows.append((pr, head[:12] or "-", result))
    lines = ["| PR | head | result |", "|---|---|---|"]
    lines += ["| #%s | `%s` | `%s` |" % row for row in rows]
    _append(env.get("GITHUB_STEP_SUMMARY"), "\n".join(lines) + "\n")
    for row in rows:
        print("%s: pr=%s head=%s result=%s" % ((DEPENDABOT_PREFIX,) + row))
    print(
        "%s: evaluated=%d merged=%d dropped_prs=%d read_errors=%d dry_run=%s codex_review=%s%s"
        % (DEPENDABOT_PREFIX, len(rows), merged, dropped, errors, "true" if dry_run else "false", codex_review,
           (" tier1=%s tier1_mode=%s cooldown_hours=%d" % (",".join(sorted(policy.classes)),
            "enforce" if policy.enforce else "dry_run", policy.cooldown_hours)) if policy else "")
    )
    return 1 if errors else 0


AUTO_MERGE_PREFIX = "review-loop-auto-merge"


def _quote(name):
    return urllib.parse.quote(name, safe="")


def _ensure_label(gh, repo, name, key, create, cache):
    """True when the label exists in the repository (created here when missing and create is on).

    A missing label is never left to POST /issues/{n}/labels, which would create it silently or fail
    depending on the token. When it cannot be created this logs a warning and returns False: the
    caller skips that one label and goes on. Labels are for people; the merge decision never reads them.
    """
    if name in cache:
        return cache[name]
    try:
        gh.get("/repos/%s/labels/%s" % (repo, _quote(name)))
        cache[name] = True
        return True
    except ApiError as exc:
        if exc.status != 404:
            print("%s: warning: label %r could not be read (%s); not applied" % (AUTO_MERGE_PREFIX, name, exc.status))
            cache[name] = False
            return False
    if not create:
        print("%s: warning: label %r does not exist in %s and create_labels is off; not applied" % (AUTO_MERGE_PREFIX, name, repo))
        cache[name] = False
        return False
    color, description = auto_merge.LABEL_SPECS[key]
    try:
        gh.post("/repos/%s/labels" % repo, {"name": name, "color": color, "description": description})
        print("%s: created label %r" % (AUTO_MERGE_PREFIX, name))
        cache[name] = True
    except ApiError as exc:
        # 422: another run created it a moment ago.
        cache[name] = exc.status == 422
        if not cache[name]:
            print("%s: warning: label %r is missing and could not be created (%s); not applied" % (AUTO_MERGE_PREFIX, name, exc.status))
    return cache[name]


def _apply_labels(gh, repo, pr, add, remove, cfg, create, cache):
    """(added, removed, warnings). Never raises for a label problem."""
    keys = {v: k for k, v in cfg.labels.items()}
    added, removed, warnings = [], [], 0
    for name in add:
        if not _ensure_label(gh, repo, name, keys[name], create, cache):
            warnings += 1
            continue
        try:
            gh.post("/repos/%s/issues/%d/labels" % (repo, pr), {"labels": [name]})
            added.append(name)
        except ApiError as exc:
            warnings += 1
            print("%s: warning: pr=%s label %r not added (%s)" % (AUTO_MERGE_PREFIX, pr, name, exc.status))
    for name in remove:
        try:
            gh.delete("/repos/%s/issues/%d/labels/%s" % (repo, pr, _quote(name)))
            removed.append(name)
        except ApiError as exc:
            if exc.status != 404:
                warnings += 1
                print("%s: warning: pr=%s label %r not removed (%s)" % (AUTO_MERGE_PREFIX, pr, name, exc.status))
    return added, removed, warnings


def _merge_commit(gh, repo, pr, head, method):
    """(result, merge sha or None)."""
    try:
        reply = gh.put("/repos/%s/pulls/%d/merge" % (repo, pr), {"sha": head, "merge_method": method})
    except ApiError as exc:
        return "merge_failed:%s" % (exc.status if isinstance(exc.status, int) else "none"), None
    except Exception:  # never let one merge stop the others; no message, it may echo request data
        return "merge_failed:none", None
    if isinstance(reply, dict) and reply.get("merged") is True:
        sha = reply.get("sha")
        return "merged", sha if isinstance(sha, str) else None
    return "merge_failed:200", None


HEAD_REF_MAX = 255
ZERO_OID = "0" * 40
UPDATE_REFS = (
    "mutation($repo: ID!, $updates: [RefUpdate!]!) "
    "{ updateRefs(input: {repositoryId: $repo, refUpdates: $updates}) { clientMutationId } }"
)


def _ref_state(gh, repo, quoted, merged_head):
    """gone, kept:moved, still_at_head or failed:<status>: the branch as it is now."""
    try:
        current = gh.get("/repos/%s/git/ref/heads/%s" % (repo, quoted))
    except ApiError as exc:
        return "gone" if exc.status == 404 else "failed:%s" % (exc.status if isinstance(exc.status, int) else "none")
    except Exception:  # no message, it may echo request data
        return "failed:none"
    obj = current.get("object") if isinstance(current, dict) else None
    sha = obj.get("sha") if isinstance(obj, dict) else None
    if isinstance(sha, str) and sha.lower() == merged_head:
        return "still_at_head"
    return "kept:moved"


def _ref_name_ok(ref):
    return (isinstance(ref, str) and bool(ref) and len(ref) <= HEAD_REF_MAX and ".." not in ref
            and not ref.startswith("/") and not ref.endswith("/") and not any(c in ref for c in "\x00\n\r ~^:?*[\\"))


def _failed(exc):
    if isinstance(exc, ApiError):
        return "failed:%s" % (exc.status if isinstance(exc.status, int) else "none")
    return "failed:none"  # no message, it may echo request data


def _open_prs_using(gh, repo, query):
    """True when an open PR matches the query (base=... or head=...). Raises on a failed read."""
    found = gh.get("/repos/%s/pulls?%s&state=open&per_page=1" % (repo, query))
    if not isinstance(found, list):
        raise ApiError("unexpected list payload")
    return bool(found)


def _keep_reason(gh, repo, facts, head):
    """None when the merged head branch may be deleted, else kept:<why> or failed:<status>.

    Never a fork branch, a bad ref name, the base or default branch, or a bad head. Never a branch
    that another open PR still uses: as its base (a stacked PR) or as its head. A failed read keeps it."""
    ref = facts.get("head_ref")
    if facts.get("from_fork") is not False:
        return "kept:fork"
    if not _ref_name_ok(ref):
        return "kept:bad_ref"
    if ref in (facts.get("base_ref"), facts.get("default_branch")):
        return "kept:base_branch"
    if not FULL_SHA_RE.match(head) or head == ZERO_OID:
        return "kept:bad_head"
    owner = repo.split("/", 1)[0]
    try:
        if _open_prs_using(gh, repo, "base=%s" % urllib.parse.quote(ref, safe="")):
            return "kept:in_use"
        if _open_prs_using(gh, repo, "head=%s" % urllib.parse.quote("%s:%s" % (owner, ref), safe="")):
            return "kept:in_use"
    except Exception as exc:
        return _failed(exc)
    return None


def _delete_head_branch(gh, repo, facts, merged_head, dry_run=False):
    """After a merge, delete the PR's head branch (opt-in, delete_head_branch). Returns the outcome:
    deleted, gone (already deleted), kept:<why> or failed:<status> (would_delete on a dry run).
    GitHub's own "delete head branches" setting does not act on a merge made with github.token, so
    the gate deletes the branch itself. _keep_reason lists the branches that are never deleted. The
    delete is one atomic GraphQL updateRefs call with beforeOid = the merged head: if a push moved the
    branch, even a moment before the call, GitHub refuses it and the branch is kept. A refused call is
    classified by reading the branch again; it is reported as gone only when the branch is really absent."""
    head = merged_head.lower() if isinstance(merged_head, str) else ""
    reason = _keep_reason(gh, repo, facts, head)
    if reason:
        return reason
    if dry_run:
        return "would_delete"
    ref = facts["head_ref"]
    try:
        repo_id = gh.get("/repos/%s" % repo).get("node_id")
    except Exception as exc:
        return _failed(exc)
    if not isinstance(repo_id, str) or not repo_id:
        return "failed:repo_id"
    update = {"name": "refs/heads/" + ref, "beforeOid": head, "afterOid": ZERO_OID}
    try:
        reply = gh.post("/graphql", {"query": UPDATE_REFS, "variables": {"repo": repo_id, "updates": [update]}})
    except Exception as exc:
        return _failed(exc)
    data = reply.get("data") if isinstance(reply, dict) else None
    if isinstance(reply, dict) and not reply.get("errors") and isinstance(data, dict) and data.get("updateRefs") is not None:
        return "deleted"
    state = _ref_state(gh, repo, urllib.parse.quote(ref, safe="/"), head)
    return "failed:refused" if state == "still_at_head" else state


BRANCH_CLEANUP_PREFIX = "review-loop-branch-cleanup"
CLEANUP_WINDOW = 100  # the most recently updated closed PRs, one page
CLEANUP_MAX_DELETES = 20


def _cleanup_candidate(pr, repo):
    """(facts, merged head) for a merged PR, else None. Facts match what _keep_reason reads."""
    if not isinstance(pr, dict) or not isinstance(pr.get("merged_at"), str) or not pr["merged_at"]:
        return None
    head, base = pr.get("head"), pr.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        return None
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
    full = head_repo.get("full_name")
    facts = {
        "head_ref": head.get("ref"),
        "from_fork": not (isinstance(full, str) and full.lower() == repo.lower()),
        "base_ref": base.get("ref"),
        "default_branch": base_repo.get("default_branch"),
    }
    sha = head.get("sha")
    return facts, (sha.lower() if isinstance(sha, str) else "")


def cmd_branch_cleanup(args, env, http):
    """Delete head branches that merged PRs left behind (opt-in caller job, contents: write).

    Reads the CLEANUP_WINDOW most recently updated closed PRs. For each merged one whose head branch
    still exists in this repository, is not protected and still points at the merged head, it runs the
    same checks and atomic delete as delete_head_branch. This also picks up a branch that the merge
    kept (kept:in_use, failed:<status>) once nothing uses it. A branch moved after the merge is never
    deleted. At most CLEANUP_MAX_DELETES deletes per run. A failed list read is exit 1; every other
    failure is a warning (exit 0)."""
    repo = env.get("GITHUB_REPOSITORY")
    dry_run = env.get("REVIEW_LOOP_DRY_RUN") == "true"
    gh = GitHub(env, http)
    closed = gh.get("/repos/%s/pulls?state=closed&sort=updated&direction=desc&per_page=%d" % (repo, CLEANUP_WINDOW))
    if not isinstance(closed, list):
        raise ApiError("unexpected list payload")
    counts = {"checked": 0, "deleted": 0, "absent": 0, "moved": 0, "kept": 0, "failed": 0, "deferred": 0}
    # The most recently merged PR of a branch decides: an older one has an older head. The list is in
    # update order, and a comment on an old PR moves it up, so pick by merged_at, not by list order.
    newest = {}
    for pr in closed:
        found = _cleanup_candidate(pr, repo)
        if found is None:
            continue
        facts, _head = found
        ref = facts["head_ref"]
        if facts["from_fork"] or not _ref_name_ok(ref):
            continue
        if ref not in newest or pr["merged_at"] > newest[ref][0]["merged_at"]:
            newest[ref] = (pr, found)
    rows = []
    for ref, (pr, (facts, head)) in newest.items():
        counts["checked"] += 1
        try:
            branch = gh.get("/repos/%s/branches/%s" % (repo, urllib.parse.quote(ref, safe="")))
        except ApiError as exc:
            if exc.status == 404:
                counts["absent"] += 1
                continue
            outcome = _failed(exc)
        except Exception as exc:
            outcome = _failed(exc)
        else:
            commit = branch.get("commit") if isinstance(branch, dict) else None
            sha = commit.get("sha") if isinstance(commit, dict) else None
            if not isinstance(sha, str) or sha.lower() != head:
                counts["moved"] += 1
                continue
            if branch.get("protected") is not False:
                outcome = "kept:protected"
            elif counts["deleted"] >= CLEANUP_MAX_DELETES:
                counts["deferred"] += 1
                continue
            else:
                outcome = _delete_head_branch(gh, repo, facts, head, dry_run=dry_run)
        if outcome in ("deleted", "would_delete"):
            counts["deleted"] += 1
        elif outcome == "gone":
            counts["absent"] += 1
        elif outcome.startswith("failed:"):
            counts["failed"] += 1
        else:
            counts["kept"] += 1
        rows.append((pr.get("number"), ref, outcome))
    for row in rows:
        print("%s: pr=%s branch=%s %s" % ((BRANCH_CLEANUP_PREFIX,) + row))
    lines = ["| PR | branch | result |", "|---|---|---|"] + ["| #%s | `%s` | `%s` |" % row for row in rows]
    _append(env.get("GITHUB_STEP_SUMMARY"), "\n".join(lines) + "\n")
    print("%s: %s dry_run=%s" % (
        BRANCH_CLEANUP_PREFIX, " ".join("%s=%d" % kv for kv in counts.items()), "true" if dry_run else "false"))
    return 0


def _ensure_files(gh, facts, repo, pr):
    """gather_pr skips the file list of a draft; the labels need it anyway."""
    if isinstance(facts.get("files"), list) or facts.get("pr_state") != "open":
        return
    files = paged(gh.get, "/repos/%s/pulls/%d/files" % (repo, pr))
    facts["files"] = [f.get("filename") for f in files if isinstance(f, dict)]
    facts["previous_files"] = [
        f.get("previous_filename") for f in files if isinstance(f, dict) and isinstance(f.get("previous_filename"), str)
    ]
    facts["file_meta"] = sweep_facts.file_meta(files)


def _open_items_comment(gh, repo, pr, body):
    """Post the open-decision-items comment, or edit the review loop's earlier one in place.

    Returns "posted", "updated" or "failed:<status>". Never raises: the comment is a notice for
    people and never changes the verdict or the exit code."""
    try:
        target = None
        for c in paged(gh.get, "/repos/%s/issues/%d/comments" % (repo, pr)):
            user = c.get("user") if isinstance(c, dict) else None
            if (
                isinstance(user, dict)
                and user.get("type") == "Bot"
                and auto_merge.open_items_marker(c.get("body"))
                and isinstance(c.get("id"), int)
            ):
                target = c["id"]
        if target is None:
            gh.post("/repos/%s/issues/%d/comments" % (repo, pr), {"body": body})
            return "posted"
        gh.patch("/repos/%s/issues/comments/%d" % (repo, target), {"body": body})
        return "updated"
    except ApiError as exc:
        return "failed:%s" % (exc.status if isinstance(exc.status, int) else "none")
    except Exception:  # no message: it may echo request data
        return "failed:none"


ISSUE_CLOSE_PREFIX = "review-loop-issue-close"


def _close_linked_issues(gh, repo, merged_now, dry_run, summary_path):
    """After the merges: close the open issues that merged PRs link as "closes". Returns the warning count.

    Never raises and never changes the exit code: a merge that succeeded stays a success and is not
    tried again. Every failure is one log line, a ::warning:: annotation and a warning block in the
    step summary. A dry run only lists would_close."""
    try:
        out = linked_issues.close_linked_issues(gh, repo, merged_now, dry_run=dry_run)
    except Exception as exc:  # no message, it may echo request data
        out = {"rows": [("-", "-", "failed:%s" % type(exc).__name__)], "counts": {"failed": 1}}
    rows, counts = out["rows"], out["counts"]
    for pr, issue, result in rows:
        print("%s: pr=%s issue=%s %s" % (ISSUE_CLOSE_PREFIX, pr, issue, result))
    print("%s: %s dry_run=%s" % (
        ISSUE_CLOSE_PREFIX, " ".join("%s=%d" % kv for kv in counts.items()), "true" if dry_run else "false"))
    lines = []
    if rows:
        lines += ["", "#### Linked issues", "", "| merged PR | issue | result |", "|---|---|---|"]
        lines += ["| #%s | #%s | `%s` |" % row for row in rows]
    failed = counts.get("failed", 0)
    if failed:
        text = (
            "%d linked-issue step(s) failed after the merge; see the rows above. The merge itself succeeded and is"
            " not retried; the next run tries the issue again. A 403 means the job lacks issues: write." % failed
        )
        print("::warning title=%s::%s" % (ISSUE_CLOSE_PREFIX, text))
        lines += ["", "> [!WARNING]", "> " + text]
    if lines:
        _append(summary_path, "\n".join(lines) + "\n")
    return failed


def cmd_auto_merge(args, env, http):
    """Label every open PR by its path rules and merge the ordinary (not L3) ones that are ready.

    Each merge pins the evaluated head SHA. A merged PR gets a summary comment. Label problems and
    merge refusals are outcomes (exit 0); a failed read is exit 1, after the other PRs were handled.
    Last, unless close_linked_issues is off, it closes the open issues that merged PRs link as
    "closes" (linked_issues.py): the PRs merged here and the recently merged ones, whoever merged them.
    """
    repo = env.get("GITHUB_REPOSITORY")
    cfg = auto_merge.Config(
        default_tier=env.get("REVIEW_LOOP_DEFAULT_TIER") or "L2",
        l3_paths=env.get("REVIEW_LOOP_L3_PATHS") or "",
        infra_paths=env.get("REVIEW_LOOP_INFRA_PATHS") or "",
        auto_merge_label=env.get("REVIEW_LOOP_AUTO_MERGE_LABEL") or "",
        approval_label=env.get("REVIEW_LOOP_APPROVAL_LABEL") or "",
        infra_label=env.get("REVIEW_LOOP_INFRA_LABEL") or "",
        hold_labels=env.get("REVIEW_LOOP_HOLD_LABELS"),
        block_on=env.get("REVIEW_LOOP_BLOCK_ON") or dependabot_merge.BLOCK_ON_P1,
        l0_paths=env.get("REVIEW_LOOP_L0_PATHS") or "",
        l1_paths=env.get("REVIEW_LOOP_L1_PATHS") or "",
        l2_paths=env.get("REVIEW_LOOP_L2_PATHS") or "",
        tier1_classes=env.get("REVIEW_LOOP_TIER1") or "",
        tier1_enforce=env.get("REVIEW_LOOP_TIER1_ENFORCE") == "true",
        merge_l3=env.get("REVIEW_LOOP_MERGE_L3") == "true",
    )
    method = dependabot_merge.parse_merge_method(env.get("REVIEW_LOOP_MERGE_METHOD") or "squash")
    # Tier 1 not yet enforced: log only, exactly like dry_run (no label, no comment, no merge).
    tier1_dry = bool(cfg.tier1) and not cfg.tier1.enforce
    dry_run = env.get("REVIEW_LOOP_DRY_RUN") == "true" or tier1_dry
    do_merge = env.get("REVIEW_LOOP_MERGE", "true") != "false"
    delete_head = env.get("REVIEW_LOOP_DELETE_HEAD_BRANCH") == "true"
    create = env.get("REVIEW_LOOP_CREATE_LABELS", "true") != "false"
    close_issues = env.get("REVIEW_LOOP_CLOSE_LINKED_ISSUES", "true") != "false"
    own = _csv(env.get("REVIEW_LOOP_OWN_WORKFLOWS"))
    gh = GitHub(env, http)
    if args.pr is not None:
        numbers, dropped = [args.pr], 0
    else:
        numbers, dropped = open_prs(gh.get, repo, rotation=int(time.time()) // 3600)
    rows, errors, merged, warnings, notice_warnings, cache = [], 0, 0, 0, 0, {}
    merged_now = {}
    for pr in numbers:
        try:
            facts = gather_pr(gh.get, repo, pr, own_workflows=own, api_post=gh.post)
            _ensure_files(gh, facts, repo, pr)
        except Exception:  # one PR must not stop the others; class names and messages stay out of the log
            errors += 1
            rows.append((pr, "-", "-", "-", "read_failed"))
            continue
        if facts.get("pr_state") != "open":
            rows.append((pr, "-", "-", "-", "skip:pr_not_open"))
            continue
        verdict = auto_merge.evaluate(facts, cfg)
        raw_head = facts.get("head_sha")
        head = raw_head.lower() if isinstance(raw_head, str) else ""
        add, remove = verdict["labels"]
        if dry_run:
            label_note = "+%s -%s" % (",".join(add) or "none", ",".join(remove) or "none")
        else:
            added, removed, warn = _apply_labels(gh, repo, pr, add, remove, cfg, create, cache)
            warnings += warn
            label_note = "+%s -%s" % (",".join(added) or "none", ",".join(removed) or "none")
        for line in auto_merge.risk_paths.summarize(verdict["paths"]["hits"]):
            print("%s: pr=%s path %s" % (AUTO_MERGE_PREFIX, pr, line))
        if cfg.tier1:
            print(tier1.log_line(AUTO_MERGE_PREFIX, pr, head[:12], verdict["decision"] == auto_merge.MERGE,
                                 verdict["reasons"], cfg.tier1))
        if verdict["decision"] != auto_merge.MERGE:
            result = "skip:%s" % verdict["reason"]
            action, notice = auto_merge.plan_open_items_comment(facts, verdict)
            if action == "write" and not dry_run:
                outcome = _open_items_comment(gh, repo, pr, notice)
                if outcome.startswith("failed:"):
                    notice_warnings += 1
                    print("%s: warning: pr=%s open-items comment not written (%s); verdict unchanged"
                          % (AUTO_MERGE_PREFIX, pr, outcome.split(":", 1)[1]))
                else:
                    print("%s: pr=%s open-items comment %s (%d item(s))" % (AUTO_MERGE_PREFIX, pr, outcome, verdict["open_items"]))
            elif action != "none":
                print("%s: pr=%s open-items comment %s" % (AUTO_MERGE_PREFIX, pr, "would be written (dry run)" if action == "write" else "unchanged"))
        elif tier1_dry:
            result = "tier1_dry_run_would_merge"
        elif dry_run:
            result = "dry_run_would_merge"
        elif not do_merge:
            result = "label_only_would_merge"
        else:
            result, sha = _merge_commit(gh, repo, pr, head, method)
            if result == "merged":
                merged += 1
                merged_now[pr] = sha
                summary = auto_merge.merge_summary(facts, verdict, sha)
                try:
                    gh.post("/repos/%s/issues/%d/comments" % (repo, pr), {"body": summary})
                except ApiError as exc:
                    warnings += 1
                    print("%s: warning: pr=%s merge summary not posted (%s)" % (AUTO_MERGE_PREFIX, pr, exc.status))
                _append(env.get("GITHUB_STEP_SUMMARY"), "\n#### PR #%s\n\n%s\n" % (pr, summary))
                if delete_head:
                    outcome = _delete_head_branch(gh, repo, facts, head)
                    if outcome.startswith("failed:"):
                        warnings += 1
                    print("%s: pr=%s head branch %s" % (AUTO_MERGE_PREFIX, pr, outcome))
        rows.append((pr, head[:12] or "-", "L%d" % verdict["tier"], label_note, result))
    lines = ["| PR | head | tier | labels | result |", "|---|---|---|---|---|"]
    lines += ["| #%s | `%s` | %s | `%s` | `%s` |" % row for row in rows]
    _append(env.get("GITHUB_STEP_SUMMARY"), "\n".join(lines) + "\n")
    for row in rows:
        print("%s: pr=%s head=%s tier=%s labels=%s result=%s" % ((AUTO_MERGE_PREFIX,) + row))
    issue_warnings = 0
    if close_issues:
        issue_warnings = _close_linked_issues(gh, repo, merged_now, dry_run, env.get("GITHUB_STEP_SUMMARY"))
    print(
        "%s: evaluated=%d merged=%d dropped_prs=%d read_errors=%d label_warnings=%d dry_run=%s merge=%s"
        " notice_warnings=%d issue_close_warnings=%d%s"
        % (AUTO_MERGE_PREFIX, len(rows), merged, dropped, errors, warnings,
           "true" if dry_run else "false", "true" if do_merge else "false", notice_warnings, issue_warnings,
           (" tier1=%s tier1_mode=%s" % (",".join(sorted(cfg.tier1.classes)),
            "enforce" if cfg.tier1.enforce else "dry_run")) if cfg.tier1 else "")
    )
    return 1 if errors else 0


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


def main(argv=None, env=None, http=None, clock=None):
    parser = argparse.ArgumentParser(prog="run_gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("decide").add_argument("--out", required=True)
    sub.add_parser("deliver").add_argument("--in", dest="infile", required=True)
    ver = sub.add_parser("verify")
    ver.add_argument("--body", required=True)
    ver.add_argument("--timestamp")
    ver.add_argument("--signature")
    ver.add_argument("--envelope", action="store_true")
    sub.add_parser("sweep-plan").add_argument("--out", required=True)
    sub.add_parser("sweep-deliver").add_argument("--in", dest="infile", required=True)
    sub.add_parser("dependabot-merge").add_argument("--pr", type=int, default=None)
    sub.add_parser("auto-merge").add_argument("--pr", type=int, default=None)
    sub.add_parser("branch-cleanup")
    args = parser.parse_args(argv)
    if args.cmd == "verify" and args.envelope and (args.timestamp is not None or args.signature is not None):
        parser.error("--envelope carries its own timestamp and signature")
    if args.cmd in ("dependabot-merge", "auto-merge") and args.pr is not None and args.pr <= 0:
        parser.error("--pr must be a positive pull request number")
    env = os.environ if env is None else env
    if args.cmd == "verify":
        return cmd_verify(args, env)
    http = urllib_request if http is None else http
    try:
        if args.cmd == "decide":
            return cmd_decide(args, env, http)
        if args.cmd == "sweep-plan":
            return cmd_sweep_plan(args, env, http, clock or time.time)
        if args.cmd == "sweep-deliver":
            return cmd_sweep_deliver(args, env, http)
        if args.cmd == "dependabot-merge":
            return cmd_dependabot_merge(args, env, http)
        if args.cmd == "auto-merge":
            return cmd_auto_merge(args, env, http)
        if args.cmd == "branch-cleanup":
            return cmd_branch_cleanup(args, env, http)
        return cmd_deliver(args, env, http)
    except ApiError as exc:
        print("review-loop: GitHub API read failed: %s" % exc)
        return 1
    except sweep.ConfigError as exc:
        print("review-loop-sweep: bad configuration: %s" % exc)
        return 2
    except tier1.ConfigError as exc:
        prefix = AUTO_MERGE_PREFIX if args.cmd == "auto-merge" else DEPENDABOT_PREFIX
        print("%s: bad configuration: %s" % (prefix, exc))
        return 2
    except dependabot_merge.ConfigError as exc:
        prefix = AUTO_MERGE_PREFIX if args.cmd == "auto-merge" else DEPENDABOT_PREFIX
        print("%s: bad configuration: %s" % (prefix, exc))
        return 2
    except auto_merge.ConfigError as exc:
        print("%s: bad configuration: %s" % (AUTO_MERGE_PREFIX, exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())
