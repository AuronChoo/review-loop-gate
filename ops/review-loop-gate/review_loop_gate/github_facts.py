from . import model
from .marker import FULL_SHA_RE

RED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
STATUS_STATES = {
    "success": model.CI_GREEN,
    "pending": model.CI_PENDING,
    "failure": model.CI_RED,
    "error": model.CI_RED,
}
MAX_PAGES = 10
PER_PAGE = 100


class ApiError(RuntimeError):
    """`status` is the HTTP status when the failure was a non-2xx reply, else None.

    `cause` is the class name of the exception that this one replaces (error_name), else None."""

    def __init__(self, message, status=None, cause=None):
        RuntimeError.__init__(self, message)
        self.status = status
        self.cause = cause


def error_name(exc):
    """Class names only, for the log: str(exc) may echo a URL, a header or request data.

    An ApiError gives the class it replaced. An error that wraps another exception as its `reason`
    (urllib.error.URLError) gives both, for example URLError/TimeoutError."""
    if isinstance(exc, ApiError):
        return exc.cause or type(exc).__name__
    reason = getattr(exc, "reason", None)
    name = type(exc).__name__
    return "%s/%s" % (name, type(reason).__name__) if isinstance(reason, BaseException) else name


def error_status(exc):
    """The HTTP status of an ApiError as text, "none" when there was no HTTP reply to blame."""
    return str(exc.status) if isinstance(exc, ApiError) and isinstance(exc.status, int) else "none"


def _full_sha(value):
    return value.lower() if isinstance(value, str) and FULL_SHA_RE.match(value.lower()) else None


def pr_facts(pr):
    if not isinstance(pr, dict):
        raise ApiError("pull request payload is not an object")
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    head_repo = (head.get("repo") or {}).get("full_name") if isinstance(head, dict) else None
    base_repo = (base.get("repo") or {}).get("full_name") if isinstance(base, dict) else None
    if pr.get("merged") is True or pr.get("merged_at"):
        state = "merged"
    elif pr.get("state") == "open":
        state = "open"
    else:
        state = "closed"
    # GitHub reports a deleted fork as head.repo == null.
    from_fork = not (
        isinstance(head_repo, str)
        and isinstance(base_repo, str)
        and head_repo.casefold() == base_repo.casefold()
    )
    return {
        "head_sha": head.get("sha") if isinstance(head, dict) else None,
        "pr_state": state,
        "draft": pr.get("draft") is True,
        "from_fork": from_fork,
    }


def comments(items):
    return [
        {
            "actor": (item.get("user") or {}).get("login"),
            "actor_type": (item.get("user") or {}).get("type"),
            "node_id": item.get("node_id"),
            "body": item.get("body"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }
        for item in items
        if isinstance(item, dict)
    ]


def _is_own_check(name):
    return isinstance(name, str) and any(
        name == own or name.endswith(" / " + own) for own in model.OWN_JOB_NAMES
    )


def _foreign_runs(check_runs):
    return [r for r in check_runs if isinstance(r, dict) and not _is_own_check(r.get("name"))]


def _foreign_statuses(statuses):
    return [
        s
        for s in statuses
        if isinstance(s, dict)
        and isinstance(s.get("context"), str)
        and not s["context"].startswith(model.STATUS_CONTEXT_PREFIX)
    ]


def ci_state(check_runs, statuses):
    """No result at all is CI_PENDING: GitHub creates check runs some time after the push."""
    latest = {}
    for run in _foreign_runs(check_runs):
        rid = run.get("id") if isinstance(run.get("id"), int) else -1
        name = run.get("name")
        if name not in latest or rid > latest[name][0]:
            latest[name] = (rid, run)
    seen = set()
    failing = []
    for rid, run in latest.values():
        conclusion = run.get("conclusion")
        if run.get("status") != "completed":
            seen.add(model.CI_PENDING)
        elif conclusion in RED_CONCLUSIONS:
            seen.add(model.CI_RED)
            failing.append("check:%s:%s:%s" % (run.get("name"), rid, conclusion))
        elif conclusion in OK_CONCLUSIONS:
            seen.add(model.CI_GREEN)
        else:
            seen.add(model.CI_UNKNOWN)
    for st in _foreign_statuses(statuses):
        context = st["context"]
        state = STATUS_STATES.get(st.get("state"), model.CI_UNKNOWN)
        seen.add(state)
        if state == model.CI_RED:
            failing.append("status:%s:%s:%s" % (context, st.get("id"), st.get("state")))
    for state in (model.CI_RED, model.CI_PENDING, model.CI_UNKNOWN, model.CI_GREEN):
        if state in seen:
            return state, sorted(failing)
    return model.CI_PENDING, []


def paged(api_get, path, key=None):
    sep = "&" if "?" in path else "?"
    items = []
    for page in range(1, MAX_PAGES + 1):
        data = api_get("%s%sper_page=%d&page=%d" % (path, sep, PER_PAGE, page))
        chunk = data.get(key) if key is not None and isinstance(data, dict) else data
        if not isinstance(chunk, list):
            raise ApiError("unexpected list payload")
        items.extend(chunk)
        if len(chunk) < PER_PAGE:
            return items
    raise ApiError("too many pages")


def _ci_results(api_get, repo, sha):
    runs = paged(api_get, "/repos/%s/commits/%s/check-runs" % (repo, sha), key="check_runs")
    combined = api_get("/repos/%s/commits/%s/status" % (repo, sha))
    statuses = combined.get("statuses") if isinstance(combined, dict) else None
    if not isinstance(statuses, list):
        raise ApiError("unexpected combined status payload")
    return runs, statuses


def _merge_of(api_get, repo, raw_pr, head):
    """The PR's test-merge commit when it is built on `head`, else None.

    GitHub recomputes merge_commit_sha asynchronously after a push, so it can still point at the
    merge of an older head; its parents tell.
    """
    merge = _full_sha(raw_pr.get("merge_commit_sha"))
    if merge is None or merge == head:
        return None
    commit = api_get("/repos/%s/git/commits/%s" % (repo, merge))
    parents = commit.get("parents") if isinstance(commit, dict) else None
    if not isinstance(parents, list):
        raise ApiError("unexpected commit payload")
    return merge if any(isinstance(p, dict) and _full_sha(p.get("sha")) == head for p in parents) else None


def ci_without_results(api_get, repo, pr, own_workflows=(), own_path=None):
    """CI_NONE when neither the default branch nor the PR itself brings an Actions workflow.

    Dependabot's managed workflows (path under dynamic/dependabot/) never run as pull-request CI and
    are ignored; any other active workflow, managed ones such as CodeQL default setup included, may
    still start, so that is CI_PENDING. The workflow list reflects the default branch, so a PR that
    adds or touches a file under .github/workflows/ is CI_PENDING too. An unreadable list is CI_UNKNOWN.
    """
    own = set(own_workflows)  # by name; own_path is the path of 1 more workflow that is not CI
    try:
        workflows = paged(api_get, "/repos/%s/actions/workflows" % repo, key="workflows")
    except Exception:
        return model.CI_UNKNOWN
    if not all(isinstance(w, dict) for w in workflows):
        return model.CI_UNKNOWN
    others = [w for w in workflows if w.get("name") not in own and not _dependabot(w) and (own_path is None or w.get("path") != own_path)]
    if any(w.get("state") == "active" for w in others):
        return model.CI_PENDING
    try:
        files = paged(api_get, "/repos/%s/pulls/%d/files" % (repo, pr))
    except Exception:
        return model.CI_UNKNOWN
    if not all(isinstance(f, dict) and isinstance(f.get("filename"), str) for f in files):
        return model.CI_UNKNOWN
    if any(f["filename"].startswith(".github/workflows/") for f in files):
        return model.CI_PENDING
    return model.CI_NONE


def _dependabot(workflow):
    path = workflow.get("path")
    return isinstance(path, str) and path.startswith("dynamic/dependabot/")


def _str_or_none(value):
    return value if isinstance(value, str) else None


def identity_facts(pr):
    """Author (API user login and type), head and base branch names and the repository default branch. None-safe."""
    user = pr.get("user")
    user = user if isinstance(user, dict) else {}
    base = pr.get("base")
    base = base if isinstance(base, dict) else {}
    base_repo = base.get("repo")
    base_repo = base_repo if isinstance(base_repo, dict) else {}
    head = pr.get("head")
    head = head if isinstance(head, dict) else {}
    return {
        "head_ref": _str_or_none(head.get("ref")),
        "author": {"login": _str_or_none(user.get("login")), "type": _str_or_none(user.get("type"))},
        "base_ref": _str_or_none(base.get("ref")),
        "default_branch": _str_or_none(base_repo.get("default_branch")),
    }


def _has_ci_result(runs, statuses, review):
    """Whether a check or status of something else than the review loop is there. review: (job name, workflow
    path) of a review whose own green check is no CI result; while it runs or is red it still counts."""
    foreign = _foreign_runs(runs)
    if review is not None:
        mine = [r for r in foreign if r.get("name") == review[0]]
        if mine and ci_state(mine, [])[0] == model.CI_GREEN:
            foreign = [r for r in foreign if r.get("name") != review[0]]
    return bool(foreign or _foreign_statuses(statuses))


def gather_facts(api_get, repo, pr, webhook_configured, own_workflows=(), raw_pr=None, review=None):
    if raw_pr is None:
        raw_pr = api_get("/repos/%s/pulls/%d" % (repo, pr))
    facts = {"repo": repo, "pr": pr, "webhook_configured": bool(webhook_configured)}
    facts.update(pr_facts(raw_pr), comments=[], ci=model.CI_UNKNOWN, failing=[])
    facts.update(identity_facts(raw_pr))
    if facts["pr_state"] != "open" or facts["from_fork"]:
        return facts
    facts["comments"] = comments(paged(api_get, "/repos/%s/issues/%d/comments" % (repo, pr)))
    head = _full_sha(facts["head_sha"])
    if head is None:
        return facts
    runs, statuses = _ci_results(api_get, repo, head)
    merge = _merge_of(api_get, repo, raw_pr, head)
    if merge is not None:
        merge_runs, merge_statuses = _ci_results(api_get, repo, merge)
        runs, statuses = runs + merge_runs, statuses + merge_statuses
    if _has_ci_result(runs, statuses, review):
        facts["ci"], facts["failing"] = ci_state(runs, statuses)
    else:
        if review:  # what the gate, which has no review mode, sees
            seen = _has_ci_result(runs, statuses, None)
            facts["gate_ci"] = ci_state(runs, statuses)[0] if seen else ci_without_results(api_get, repo, pr, own_workflows)
        facts["ci"] = ci_without_results(api_get, repo, pr, own_workflows, review[1] if review else None)
    return facts
