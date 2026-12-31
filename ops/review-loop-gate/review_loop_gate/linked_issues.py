"""Close the issues that a merged pull request links as "closes", when GitHub left them open.

GitHub closes a linked issue by itself only when the account that merges may close it and the
closing keyword is where GitHub reads it at merge time. A merge made with github.token whose
keyword is only in the PR body leaves the issue open. This module closes those issues after the
merge, for every merge source:

* the PRs that this run merged (read one by one, right after the merge), and
* the most recently updated merged PRs of the repository (one read per run), which picks up a PR
  that a person or another tool merged, and anything an earlier run could not finish.

Which issues a PR closes is GitHub's own answer, GraphQL PullRequest.closingIssuesReferences: the
closing keywords of the PR body and commits plus the issues linked by hand in the PR sidebar. The
gate does not parse the body, so "Refs #N" and other plain mentions are never closed.

Rules: only a PR merged into the default branch (GitHub's own rule for closing keywords); only an
issue of the same repository; only an issue that is open; never an issue that somebody reopened
after the merge. An issue is closed first and commented second, so a re-run never comments twice.
Nothing here raises: the merge is already done and its result never depends on this module.
"""

from .github_facts import ApiError, error_name, error_status
from .marker import FULL_SHA_RE

SWEEP_WINDOW = 50      # merged PRs read by the sweep, most recently updated first
ISSUES_PER_PR = 100    # linked issues read per PR: one full GraphQL page, so the close cap below never hides a link
MAX_CLOSES = 20        # issues closed per run; the rest wait for the next run

COMMENT_MARKER = "<!-- review-loop-issue-closed -->"

_PR_FIELDS = (
    "number merged mergedAt baseRefName mergeCommit { oid } "
    "closingIssuesReferences(first: %d) { totalCount nodes { number state repository { nameWithOwner } "
    "timelineItems(itemTypes: [REOPENED_EVENT], last: 1) { nodes { ... on ReopenedEvent { createdAt } } } } }"
) % ISSUES_PER_PR
ONE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { "
    "defaultBranchRef { name } pullRequest(number: $number) { %s } } }" % _PR_FIELDS
)
RECENT_QUERY = (
    "query($owner: String!, $name: String!, $first: Int!) { repository(owner: $owner, name: $name) { "
    "defaultBranchRef { name } pullRequests(states: [MERGED], first: $first, "
    "orderBy: {field: UPDATED_AT, direction: DESC}) { nodes { %s } } } }" % _PR_FIELDS
)

CLOSE, CLOSED, CROSS_REPO, REOPENED = "close", "already_closed", "cross_repo", "reopened_after_merge"


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def close_comment(pr, sha):
    """The comment left on an issue that the review loop closed."""
    commit = "merge commit `%s`" % sha if isinstance(sha, str) and FULL_SHA_RE.match(sha) else "merge commit unknown"
    return (
        "%s\nClosed by the review loop: pull request #%d links this issue as one it closes and was merged (%s)."
        % (COMMENT_MARKER, pr, commit)
    )


def targets(node, repo, default_branch, just_merged=False):
    """[(issue number, CLOSE | CLOSED | CROSS_REPO | REOPENED)] for one PullRequest node.

    Empty for a PR that is not merged or was not merged into the default branch. just_merged is for
    a PR that this run merged: its merged flag and merge time may lag. A reopen after the merge time
    still keeps the issue open (the run may handle many other PRs between the merge and this step).
    """
    if not isinstance(node, dict) or _number(node.get("number")) is None:
        return []
    if not just_merged and node.get("merged") is not True:
        return []
    if not isinstance(default_branch, str) or not default_branch or node.get("baseRefName") != default_branch:
        return []
    refs = node.get("closingIssuesReferences")
    items = refs.get("nodes") if isinstance(refs, dict) else None
    merged_at = node.get("mergedAt")
    out, seen = [], set()
    for item in items if isinstance(items, list) else []:
        number = _number(item.get("number")) if isinstance(item, dict) else None
        if number is None:
            continue
        owner = item.get("repository")
        full = owner.get("nameWithOwner") if isinstance(owner, dict) else None
        local = isinstance(full, str) and full.lower() == repo.lower()
        # The same number in another repository is another issue: it must not hide the local one.
        key = (None if local else full, number)
        if key in seen:
            continue
        seen.add(key)
        if not local:
            out.append((number, CROSS_REPO))
        elif item.get("state") != "OPEN":
            out.append((number, CLOSED))
        elif _reopened_after(item, merged_at, just_merged):
            out.append((number, REOPENED))
        else:
            out.append((number, CLOSE))
    return out


def unread(node):
    """How many linked issues of the PR lie beyond the ISSUES_PER_PR that were read (0 normally)."""
    refs = node.get("closingIssuesReferences") if isinstance(node, dict) else None
    total = refs.get("totalCount") if isinstance(refs, dict) else None
    items = refs.get("nodes") if isinstance(refs, dict) else None
    if _number(total) is None or not isinstance(items, list):
        return 0
    return max(0, total - len(items))


def _reopened_after(item, merged_at, just_merged=False):
    """True when the issue was reopened after the merge: a person's decision.

    With no merge time, a reopened issue is kept open too, except for a PR this run merged: there
    the time may only lag, and an old reopen from before the merge must not keep the issue open."""
    timeline = item.get("timelineItems")
    events = timeline.get("nodes") if isinstance(timeline, dict) else None
    stamps = [e.get("createdAt") for e in events if isinstance(e, dict)] if isinstance(events, list) else []
    stamps = [s for s in stamps if isinstance(s, str) and s]
    if not stamps:
        return False
    if not isinstance(merged_at, str) or not merged_at:
        return not just_merged
    return max(stamps) > merged_at  # both are UTC ISO 8601 with a Z suffix


def _why(exc):
    """<status> error=<class name>: no message, it may echo request data."""
    return "%s error=%s" % (error_status(exc), error_name(exc))


def _repository(gh, query, variables):
    """The repository node of a GraphQL reply. Raises ApiError when the reply is not usable."""
    reply = gh.post("/graphql", {"query": query, "variables": variables})
    data = reply.get("data") if isinstance(reply, dict) else None
    node = data.get("repository") if isinstance(data, dict) else None
    if reply.get("errors") if isinstance(reply, dict) else True:
        raise ApiError("GraphQL errors")
    if not isinstance(node, dict):
        raise ApiError("GraphQL reply without a repository")
    return node


def _default_branch(node):
    ref = node.get("defaultBranchRef")
    return ref.get("name") if isinstance(ref, dict) else None


def _merge_sha(node, known):
    if isinstance(known, str) and FULL_SHA_RE.match(known):
        return known
    commit = node.get("mergeCommit")
    return commit.get("oid") if isinstance(commit, dict) else None


def close_linked_issues(gh, repo, merged_now=None, dry_run=False, sweep=True):
    """Close the open same-repository issues linked by merged PRs. Never raises.

    merged_now: {PR number: merge commit SHA or None} for the PRs this run merged.
    Returns {"rows": [(pr, issue or "-", result)], "counts": {...}, "read_failures": n}. Results:
    closed, would_close (dry run), closed:comment_failed:<why>, failed:<why> (the issue stays
    open), read_failed:<why> (the links of that PR, or the sweep list, could not be read) and
    kept_open:reopened_after_merge, and unread:<n> for a PR that links n issues beyond the
    ISSUES_PER_PR that are read (a warning; those are never closed here). Issues that are already closed or belong to another repository
    are only counted. A dry run reads and writes nothing else. <why> is "<status or none> error=<class name>".
    counts["failed"] includes the failed reads; read_failures is how many of them there were.
    """
    counts = {"prs": 0, "closed": 0, "already_closed": 0, "cross_repo": 0, "kept_open": 0, "failed": 0, "deferred": 0}
    rows, handled, state, read_failures = [], set(), {"denied": False}, 0
    owner, _, name = repo.partition("/")

    def handle(node, default_branch, known_sha, just_merged):
        pr = _number(node.get("number")) if isinstance(node, dict) else None
        found = targets(node, repo, default_branch, just_merged)
        if not found:
            return
        counts["prs"] += 1
        beyond = unread(node)
        if beyond:  # never silent: these links are not looked at by any run
            counts["failed"] += 1
            rows.append((pr, "-", "unread:%d" % beyond))
        for issue, verdict in found:
            if verdict == CROSS_REPO:
                counts["cross_repo"] += 1
            elif verdict == CLOSED or issue in handled:
                counts["already_closed"] += 1
            elif verdict == REOPENED:
                counts["kept_open"] += 1
                rows.append((pr, issue, "kept_open:" + REOPENED))
            elif state["denied"] or counts["closed"] >= MAX_CLOSES:
                counts["deferred"] += 1
            elif dry_run:
                handled.add(issue)
                counts["closed"] += 1
                rows.append((pr, issue, "would_close"))
            else:
                handled.add(issue)
                rows.append((pr, issue, _close(pr, issue, _merge_sha(node, known_sha))))

    def _close(pr, issue, sha):
        try:
            gh.patch("/repos/%s/issues/%d" % (repo, issue), {"state": "closed", "state_reason": "completed"})
        except Exception as exc:
            counts["failed"] += 1
            # 403: the token may not write issues. Every other close of this run would fail the same way.
            state["denied"] = error_status(exc) == "403"
            return "failed:%s" % _why(exc)
        counts["closed"] += 1
        try:
            gh.post("/repos/%s/issues/%d/comments" % (repo, issue), {"body": close_comment(pr, sha)})
        except Exception as exc:
            counts["failed"] += 1
            return "closed:comment_failed:%s" % _why(exc)
        return "closed"

    read_now = set()
    for pr, sha in sorted((merged_now or {}).items()):
        try:
            node = _repository(gh, ONE_QUERY, {"owner": owner, "name": name, "number": pr})
            handle(node.get("pullRequest"), _default_branch(node), sha, True)
            read_now.add(pr)
        except Exception as exc:
            counts["failed"] += 1
            read_failures += 1
            rows.append((pr, "-", "read_failed:%s" % _why(exc)))
    if sweep:
        try:
            node = _repository(gh, RECENT_QUERY, {"owner": owner, "name": name, "first": SWEEP_WINDOW})
            listed = node.get("pullRequests")
            nodes = listed.get("nodes") if isinstance(listed, dict) else None
            for item in nodes if isinstance(nodes, list) else []:
                number = item.get("number") if isinstance(item, dict) else None
                if _number(number) is None or number in read_now:
                    continue
                handle(item, _default_branch(node), (merged_now or {}).get(number), False)
        except Exception as exc:
            counts["failed"] += 1
            read_failures += 1
            rows.append(("-", "-", "read_failed:%s" % _why(exc)))
    return {"rows": rows, "counts": counts, "read_failures": read_failures}
