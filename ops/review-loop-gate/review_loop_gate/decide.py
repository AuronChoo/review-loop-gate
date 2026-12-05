from . import model
from .marker import CODEX_LOGIN, FINDING_FLAGS, FULL_SHA_RE, MARKER, parse_review_state, sha_eq

PR_EVENT_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review", "closed"})
COMMENT_ACTIONS = frozenset({"created", "edited"})


def _repo_of(payload):
    repo = payload.get("repository") if isinstance(payload, dict) else None
    name = repo.get("full_name") if isinstance(repo, dict) else None
    return name if isinstance(name, str) else None


def _pr_number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def triage_event(event_name, payload, codex_login=CODEX_LOGIN, own_workflow_names=()):
    repo = _repo_of(payload)
    if not isinstance(payload, dict):
        return "skip", model.skip("unsupported_event", repo=repo)
    action = payload.get("action")
    if event_name == "issue_comment":
        issue = payload.get("issue") or {}
        if action not in COMMENT_ACTIONS:
            return "skip", model.skip("unsupported_event", repo=repo)
        if not isinstance(issue, dict) or not isinstance(issue.get("pull_request"), dict):
            return "skip", model.skip("not_pull_request", repo=repo)
        pr = _pr_number(issue.get("number"))
        actor = ((payload.get("comment") or {}).get("user") or {}).get("login")
        if actor != codex_login:
            return "skip", model.skip("untrusted_comment_author", repo=repo, pr=pr)
        if pr is None:
            return "skip", model.skip("not_pull_request", repo=repo)
        return "target", pr
    if event_name == "pull_request":
        if action not in PR_EVENT_ACTIONS:
            return "skip", model.skip("unsupported_event", repo=repo)
        pr = _pr_number((payload.get("pull_request") or {}).get("number"))
        if pr is None:
            return "skip", model.skip("not_pull_request", repo=repo)
        return "target", pr
    if event_name == "workflow_run":
        run = payload.get("workflow_run") or {}
        if action != "completed" or not isinstance(run, dict):
            return "skip", model.skip("unsupported_event", repo=repo)
        if run.get("name") in set(own_workflow_names):
            return "skip", model.skip("own_workflow_run", repo=repo)
        prs = run.get("pull_requests")
        # GitHub sends an empty list for fork PRs.
        if not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], dict):
            return "skip", model.skip("no_single_pull_request", repo=repo)
        pr = _pr_number(prs[0].get("number"))
        if pr is None:
            return "skip", model.skip("no_single_pull_request", repo=repo)
        return "target", pr
    return "skip", model.skip("unsupported_event", repo=repo)


def _is_slug(value):
    return isinstance(value, str) and model.SLUG_RE.match(value) is not None


def _owner(owner, cc):
    cc = list(cc or ())
    if not _is_slug(owner) or not all(_is_slug(c) for c in cc):
        return None, []
    return owner, cc


def decide(facts, owner, cc=(), codex_login=CODEX_LOGIN):
    repo, pr = facts.get("repo"), facts.get("pr")
    raw_head = facts.get("head_sha")
    head = raw_head.lower() if isinstance(raw_head, str) else None
    base = {"repo": repo, "pr": pr, "head_sha": head}

    if head is None or not FULL_SHA_RE.match(head):
        return model.skip("head_sha_not_full", **base)
    if facts.get("pr_state") != "open":
        return model.skip("pr_closed", **base)
    if facts.get("from_fork") is not False:
        return model.skip("pr_from_fork", **base)
    if facts.get("draft") is not False:
        return model.skip("pr_draft", **base)

    marked = [
        c.get("body")
        for c in facts.get("comments") or []
        if isinstance(c, dict)
        and c.get("actor") == codex_login
        and isinstance(c.get("body"), str)
        and MARKER in c.get("body")
    ]
    if not marked:
        return model.skip("no_review_marker", **base)
    if len(marked) > 1:
        return model.skip("ambiguous_review_marker", **base)
    marker = parse_review_state(marked[0])
    if marker is None:
        return model.skip("invalid_review_marker", **base)
    findings = {k: marker[k] for k in FINDING_FLAGS if k in marker}
    base.update(marker_status=marker["status"], findings=findings)
    if marker["status"] != "completed":
        return model.skip("codex_review_in_progress", **base)
    if not sha_eq(marker["commit_sha"], head):
        return model.skip("summary_for_older_sha", **base)

    owner, cc = _owner(owner, cc)
    if owner is None:
        return model.skip("owner_unknown", **base)
    ci = facts.get("ci")
    ci = ci if ci in model.CI_STATES else model.CI_UNKNOWN
    base.update(owner=owner, cc=cc, ci=ci)

    if ci == model.CI_RED:
        failing = sorted(facts.get("failing") or [])
        out = model.record(model.NOTIFY_FAILURE, "ci_red_after_codex_completed", failing=failing, **base)
    elif ci == model.CI_GREEN:
        out = model.record(model.NOTIFY_OWNER, "codex_completed_ci_green", **base)
    elif ci == model.CI_NONE:
        out = model.record(model.NOTIFY_OWNER, "codex_completed_no_ci", **base)
    else:
        return model.skip("ci_pending" if ci == model.CI_PENDING else "ci_unknown", **base)

    if facts.get("webhook_configured") is not True:
        return model.skip("webhook_unconfigured", would_decide=out["decision"], **base)
    return out
