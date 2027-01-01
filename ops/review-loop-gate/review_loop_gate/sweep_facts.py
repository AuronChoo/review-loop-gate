"""Read-only GitHub facts for the sweep: open PRs, Codex review history, and the sweep ledger."""

import datetime
import re
from urllib.parse import quote

from .dependabot_merge import DEPENDABOT_LOGIN, is_dependabot
from .github_facts import ApiError, gather_facts, paged
from .marker import CODEX_LOGIN, MARKER, parse_review_state, sha_eq
from . import model
from .sweep import CONTEXT_PREFIX, counted_file, rounds_of

GATE_CONTEXTS = frozenset(model.STATUS_CONTEXT_PREFIX + d for d in model.NOTIFY_DECISIONS)

MAX_OPEN_PRS = 50
_RECEIPT_RE = re.compile(r"\*\*Reviewed commit:\*\*\s*`([0-9a-fA-F]{7,64})`")
_REQUEST_RE = re.compile(r"(?i)(?:^|\s)@codex\s+(?:security\s+)?review\b")
_P1_RE = re.compile(r"!\[P1 Badge\]")
_REBASE_RE = re.compile(r"(?i)(?:^|\s)@dependabot\s+(?:rebase|recreate)\b")


def epoch(value):
    """ISO-8601 'YYYY-MM-DDTHH:MM:SSZ' (fraction and offset allowed) -> Unix seconds, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        stamp = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return int(stamp.timestamp())


def open_prs(api_get, repo, rotation=None):
    """(PR numbers in this run's window, count outside it), oldest first.

    More than MAX_OPEN_PRS open PRs split into windows of MAX_OPEN_PRS. The window index is
    `rotation` modulo the window count, so a rotation counter that grows by one per run covers every
    open PR once in "window count" consecutive runs, whatever the interval between runs. Without
    `rotation` the first window is used.
    """
    items = paged(api_get, "/repos/%s/pulls?state=open&sort=created&direction=asc" % repo)
    nums = [p.get("number") for p in items if isinstance(p, dict)]
    nums = [n for n in nums if isinstance(n, int) and not isinstance(n, bool) and n > 0]
    windows = max(1, -(-len(nums) // MAX_OPEN_PRS))
    valid = isinstance(rotation, int) and not isinstance(rotation, bool) and rotation >= 0
    index = rotation % windows if valid else 0
    window = nums[index * MAX_OPEN_PRS : (index + 1) * MAX_OPEN_PRS]
    return window, len(nums) - len(window)


def rebase_requests(comments):
    """When a non-bot user asked Dependabot to rebase or recreate: '@dependabot rebase|recreate' as a command."""
    times = [
        epoch(c.get("created_at"))
        for c in comments
        if c.get("actor_type") != "Bot"
        and isinstance(c.get("actor"), str)
        and not c["actor"].endswith("[bot]")
        and isinstance(c.get("body"), str)
        and _REBASE_RE.search(c["body"])
    ]
    return sorted(t for t in times if t is not None)


def dependabot_comment_at(comments):
    """Latest comment by the Dependabot bot, or None."""
    times = [epoch(c.get("created_at")) for c in comments if c.get("actor") == DEPENDABOT_LOGIN]
    times = [t for t in times if t is not None]
    return max(times) if times else None


def behind_by(api_get, repo, base_ref, head):
    """Commits the head lacks from its base branch; None when unknown (no base, API failure, odd payload)."""
    if not isinstance(base_ref, str) or not base_ref:
        return None
    try:
        data = api_get("/repos/%s/compare/%s...%s" % (repo, quote(base_ref, safe="/"), head))
    except ApiError:
        return None
    value = data.get("behind_by") if isinstance(data, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


COMPARE_FILE_CAP = 300


def changed_names(files):
    """Every path a list of compare or PR file entries touches: new names and the old names of renames."""
    out = set()
    for f in files:
        if isinstance(f, dict):
            for key in ("filename", "previous_filename"):
                if isinstance(f.get(key), str) and f[key]:
                    out.add(f[key])
    return out


def base_overlap(api_get, repo, base_ref, head, pr_files):
    """(behind_by, overlap) for a PR head against its base branch.

    One read of GET compare/{head}...{base_ref}: its ahead_by is the number of base commits the head lacks
    (0 once the base is merged or rebased into the head) and its files are what the base changed since the
    two split. overlap is the sorted list of paths both the base and the PR changed (old names of renames
    included); [] when the head is up to date. Unknown is None: behind_by None when the compare cannot be
    read; overlap None when the head is behind but the base files cannot be judged (an unusable payload, or
    COMPARE_FILE_CAP files or more, where GitHub truncates the list).
    """
    if not isinstance(base_ref, str) or not base_ref or not isinstance(head, str):
        return None, None
    try:
        data = api_get("/repos/%s/compare/%s...%s" % (repo, head, quote(base_ref, safe="/")))
    except ApiError:
        return None, None
    behind = data.get("ahead_by") if isinstance(data, dict) else None
    if not isinstance(behind, int) or isinstance(behind, bool) or behind < 0:
        return None, None
    if behind == 0:
        return 0, []
    files = data.get("files")
    if not isinstance(files, list) or len(files) >= COMPARE_FILE_CAP:
        return behind, None
    if not all(isinstance(f, dict) and isinstance(f.get("filename"), str) for f in files):
        return behind, None
    return behind, sorted(changed_names(files) & changed_names(pr_files))


def _codex_marker(comments):
    marked = [
        c
        for c in comments
        if c.get("actor") == CODEX_LOGIN and isinstance(c.get("body"), str) and MARKER in c["body"]
    ]
    if len(marked) != 1:
        return None, None
    return parse_review_state(marked[0]["body"]), epoch(marked[0].get("updated_at"))


def _resolve(short, full_shas):
    for sha in full_shas:
        if sha_eq(short, sha):
            return sha
    return short.lower()


def reviewed_commits(comments, reviews, marker, full_shas):
    """Commits Codex finished reviewing: its PR reviews, its 'Reviewed commit' receipts, a completed marker.

    The marker here is the summary comment as it is now; gather_pr adds the rounds that earlier versions
    of that comment marked completed (marker_history)."""
    out = []
    for r in reviews:
        if isinstance(r, dict) and (r.get("user") or {}).get("login") == CODEX_LOGIN:
            sha = r.get("commit_id")
            if isinstance(sha, str):
                out.append(sha.lower())
            m = _RECEIPT_RE.search(r.get("body") or "") if isinstance(r.get("body"), str) else None
            if m:
                out.append(_resolve(m.group(1), full_shas))
    for c in comments:
        if c.get("actor") == CODEX_LOGIN and isinstance(c.get("body"), str):
            for m in _RECEIPT_RE.finditer(c["body"]):
                out.append(_resolve(m.group(1), full_shas))
    if isinstance(marker, dict) and marker.get("status") == "completed":
        out.append(_resolve(marker["commit_sha"], full_shas))
    return out


EDITS_QUERY = (
    "query($id:ID!,$after:String){node(id:$id){... on IssueComment{userContentEdits(first:100,after:$after)"
    "{totalCount pageInfo{hasNextPage endCursor} nodes{diff}}}}}"
)
MAX_EDIT_PAGES = 10


def edits_page(data):
    """(bodies on this page, next cursor or None, totalCount), or None when the reply is unusable.

    Each userContentEdits node carries in `diff` the whole comment body as that edit left it. Unusable:
    GraphQL errors, a node that is not an IssueComment, a missing or odd totalCount or pageInfo, a page
    that says hasNextPage without a cursor, or an edit without a body (GitHub drops the body of an edit
    whose history entry was deleted), because any of them could hide a completed round.
    """
    if not isinstance(data, dict) or data.get("errors"):
        return None
    try:
        conn = data["data"]["node"]["userContentEdits"]
        nodes, info, total = conn["nodes"], conn["pageInfo"], conn["totalCount"]
    except (KeyError, TypeError):
        return None
    if not isinstance(nodes, list) or not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
        return None
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        return None
    cursor = None
    if info["hasNextPage"]:
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            return None
    bodies = [n.get("diff") if isinstance(n, dict) else None for n in nodes]
    if not all(isinstance(b, str) for b in bodies):
        return None
    return bodies, cursor, total


def comment_edit_bodies(api_post, node_id, max_pages=MAX_EDIT_PAGES):
    """Every body the comment has had, from its whole edit history; None unless all of it was read.

    None when a page is unusable, the pages run out before the last one, or the number of edits read
    differs from totalCount. A comment that was never edited has no edits: [].
    """
    bodies, cursor = [], None
    for _ in range(max_pages):
        try:
            page = edits_page(api_post("/graphql", {"query": EDITS_QUERY, "variables": {"id": node_id, "after": cursor}}))
        except ApiError:
            return None
        if page is None:
            return None
        found, cursor, total = page
        bodies += found
        if cursor is None:
            return bodies if len(bodies) == total else None
    return None


def _history_matches(comment, bodies):
    """Whether `bodies` can be the whole edit history of `comment` as the REST API showed it.

    With edits, one of them must be the comment's body exactly: the latest edit is the body, and a newer
    edit made since the REST read still leaves the read body in the list. Without edits the comment must
    never have been edited (created_at == updated_at, both present). An empty list for an edited comment,
    bodies that are only fragments, or a history without the body would otherwise pass as complete.
    """
    if bodies:
        return comment["body"] in bodies
    created, updated = comment.get("created_at"), comment.get("updated_at")
    return isinstance(created, str) and bool(created) and created == updated


def marker_history(api_post, comments, full_shas):
    """(commits, complete): commits that any earlier version of the Codex summary comment marked completed.

    Codex reports a round without findings by editing its summary comment in place, so the next edit
    erases that round from the comment; only the edit history still has it. complete is False when the
    history of a Codex comment that carries the marker cannot be read in full (no GraphQL access, no
    node id, an unusable or partial reply), does not match the comment (_history_matches), or one of its
    versions has a marker that does not parse: the
    round count is then a lower bound, and nothing may be decided from it (auto_merge:
    review_rounds_unknown). With no such comment there is nothing to read: ([], True).
    """
    out, complete = [], True
    for c in comments:
        if not (c.get("actor") == CODEX_LOGIN and isinstance(c.get("body"), str) and MARKER in c["body"]):
            continue
        node_id = c.get("node_id")
        bodies = None
        if api_post is not None and isinstance(node_id, str) and node_id:
            bodies = comment_edit_bodies(api_post, node_id)
        if bodies is None:
            complete = False
            continue
        if not _history_matches(c, bodies):
            # The reply was well formed but is not this comment's history, so it proves nothing.
            complete = False
        for body in bodies:
            if MARKER not in body:
                continue
            state = parse_review_state(body)
            if state is None:
                complete = False
            elif state["status"] == "completed":
                out.append(_resolve(state["commit_sha"], full_shas))
    return out, complete


def requested_at(comments):
    """Latest '@codex review' comment by anyone but Codex itself."""
    times = [
        epoch(c.get("created_at"))
        for c in comments
        if c.get("actor") != CODEX_LOGIN and isinstance(c.get("body"), str) and _REQUEST_RE.search(c["body"])
    ]
    times = [t for t in times if t is not None]
    return max(times) if times else None


CODEX_GRAPHQL_LOGIN = CODEX_LOGIN[: -len("[bot]")] if CODEX_LOGIN.endswith("[bot]") else CODEX_LOGIN
THREADS_QUERY = (
    "query($owner:String!,$name:String!,$pr:Int!,$after:String){repository(owner:$owner,name:$name)"
    "{pullRequest(number:$pr){reviewThreads(first:100,after:$after){pageInfo{hasNextPage endCursor}"
    "nodes{isResolved comments(first:1){nodes{author{login} body}}}}}}}"
)
MAX_THREAD_PAGES = 10


def _is_codex(login):
    return login in (CODEX_LOGIN, CODEX_GRAPHQL_LOGIN)


def _p1(body):
    return isinstance(body, str) and _P1_RE.search(body) is not None


def threads_page(data):
    """(unresolved Codex P1 threads on this page, unresolved Codex threads of any level, next cursor or None),
    or None when the reply is unusable.

    A page that says hasNextPage without a usable endCursor is unusable: the count would be partial.
    The any-level count is None when a thread does not say whether it is resolved, or who opened it.
    """
    try:
        conn = data["data"]["repository"]["pullRequest"]["reviewThreads"]
        nodes = conn["nodes"]
    except (KeyError, TypeError):
        return None
    if not isinstance(nodes, list) or (isinstance(data, dict) and data.get("errors")):
        return None
    info = conn.get("pageInfo") if isinstance(conn, dict) else None
    if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
        return None
    cursor = None
    if info["hasNextPage"]:
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            return None
    p1, total, unclear = 0, 0, False
    for node in nodes:
        if not isinstance(node, dict) or node.get("isResolved") is not False:
            unclear = unclear or not isinstance(node, dict) or node.get("isResolved") is not True
            continue
        first = ((node.get("comments") or {}).get("nodes") or [None])[0]
        login = (first.get("author") or {}).get("login") if isinstance(first, dict) else None
        unclear = unclear or not isinstance(login, str)
        if _is_codex(login):
            total += 1
            p1 += _p1(first.get("body"))
    return p1, None if unclear else total, cursor


def unresolved_threads(api_post, owner, name, pr, max_pages=MAX_THREAD_PAGES):
    """(P1, any level): unresolved Codex review threads across every page; (None, None) if any page is
    unusable or pages run out. The any-level count alone is None when a thread is unclear (threads_page).

    None sends p1_open() to its conservative fallback instead of trusting a partial count.
    """
    p1, total, cursor = 0, 0, None
    for _ in range(max_pages):
        variables = {"owner": owner, "name": name, "pr": pr, "after": cursor}
        try:
            page = threads_page(api_post("/graphql", {"query": THREADS_QUERY, "variables": variables}))
        except ApiError:
            return None, None
        if page is None:
            return None, None
        page_p1, page_total, cursor = page
        p1 += page_p1
        total = None if total is None or page_total is None else total + page_total
        if cursor is None:
            return p1, total
    return None, None


def p1_open(review_comments, reviews, head, threads_count):
    """Open Codex P1s: unresolved P1 threads from any round, plus P1 badges in Codex review bodies on the head.

    Without thread data (GraphQL unreadable) every Codex inline P1 from any round counts, so the cap
    escalates rather than lands (fail closed).
    """
    if threads_count is None:
        threads_count = sum(
            1
            for c in review_comments
            if isinstance(c, dict) and _is_codex((c.get("user") or {}).get("login")) and _p1(c.get("body"))
        )
    bodies = sum(
        1
        for r in reviews
        if isinstance(r, dict)
        and _is_codex((r.get("user") or {}).get("login"))
        and sha_eq(r.get("commit_id"), head)
        and _p1(r.get("body"))
    )
    return threads_count + bodies


def counted_lines(files, fields=("additions", "deletions")):
    """Sum of `fields` over the files that sweep.counted_file() counts; None if any entry is unusable."""
    if not isinstance(files, list):
        return None
    total = 0
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("filename"), str):
            return None
        if counted_file(f["filename"]):
            values = [f.get(k) for k in fields]
            if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in values):
                return None
            total += sum(values)
    return total


def fix_round(api_get, repo, commits, reviewed, head):
    """{"lines", "new_files"} added in counted files since the last Codex-reviewed PR commit, else None.

    None when the head is reviewed, no earlier PR commit is, a later commit is not single-parent (a merge
    would count the base branch's changes), or the compare read fails or is unusable.
    """
    shas = [c.get("sha") if isinstance(c, dict) else None for c in commits]
    if any(sha_eq(r, head) for r in reviewed):
        return None
    marks = [i for i, sha in enumerate(shas) if not sha_eq(sha, head) and any(sha_eq(sha, r) for r in reviewed)]
    if not marks:
        return None
    later = commits[marks[-1] + 1 :]
    if not all(isinstance(c, dict) and isinstance(c.get("parents"), list) and len(c["parents"]) == 1 for c in later):
        return None
    try:
        data = api_get("/repos/%s/compare/%s...%s" % (repo, shas[marks[-1]].lower(), head))
    except ApiError:
        return None
    files = data.get("files") if isinstance(data, dict) else None
    lines = counted_lines(files, ("additions",))
    if lines is None:
        return None
    added = sum(1 for f in files if counted_file(f["filename"]) and f.get("status") == "added")
    return {"lines": lines, "new_files": added}


def round_findings(review_comments, reviewed, full_shas):
    """Codex top-level inline comments per reviewed PR commit, oldest round first; None when not judgeable.

    None when a reviewed commit is no longer in the PR, or a Codex comment names no reviewed PR commit.
    """
    rounds = [sha for sha in full_shas if any(sha_eq(sha, r) for r in reviewed)]
    if len(rounds) != rounds_of(reviewed):
        return None
    counts = [0] * len(rounds)
    for c in review_comments:
        if not isinstance(c, dict):
            return None
        user = c.get("user") if isinstance(c.get("user"), dict) else {}
        if not _is_codex(user.get("login")) or c.get("in_reply_to_id") is not None:
            continue
        hits = [i for i, sha in enumerate(rounds) if sha_eq(c.get("original_commit_id"), sha)]
        if not hits:
            return None
        counts[hits[0]] += 1
    return counts


def commits_meta(commits):
    """Per-commit provenance: API author and committer logins and the signature verdict. None-safe."""
    out = []
    for c in commits:
        c = c if isinstance(c, dict) else {}
        inner = c.get("commit") if isinstance(c.get("commit"), dict) else {}
        ver = inner.get("verification") if isinstance(inner.get("verification"), dict) else {}
        author = c.get("author") if isinstance(c.get("author"), dict) else {}
        committer = c.get("committer") if isinstance(c.get("committer"), dict) else {}
        out.append(
            {
                "author": author.get("login") if isinstance(author.get("login"), str) else None,
                "committer": committer.get("login") if isinstance(committer.get("login"), str) else None,
                "verified": ver.get("verified") is True,
                "reason": ver.get("reason") if isinstance(ver.get("reason"), str) else None,
            }
        )
    return out


def pushed_at(head_commit, head_check_runs):
    """When the head reached GitHub: the later of its committer date and its first check run's start.

    A rebased or cherry-picked commit keeps an old committer date; the check runs start on push.
    """
    times = [epoch(((head_commit.get("commit") or {}).get("committer") or {}).get("date"))]
    starts = [epoch(r.get("started_at")) for r in head_check_runs if isinstance(r, dict)]
    starts = [t for t in starts if t is not None]
    if starts:
        times.append(min(starts))
    times = [t for t in times if t is not None]
    return max(times) if times else None


def ledger(statuses):
    """{slot: [sent_at, ...]} from successful 'review-loop/sweep-<slot>' statuses on the head."""
    out = {}
    for s in statuses:
        if not isinstance(s, dict) or s.get("state") != "success":
            continue
        context = s.get("context")
        if isinstance(context, str) and context.startswith(CONTEXT_PREFIX):
            when = epoch(s.get("created_at"))
            if when is not None:
                out.setdefault(context[len(CONTEXT_PREFIX):], []).append(when)
    return out


def gate_sent(statuses):
    """event_ids the event-driven gate already delivered for this head (its own dedup records)."""
    return sorted(
        s["description"]
        for s in statuses
        if isinstance(s, dict)
        and s.get("state") == "success"
        and isinstance(s.get("description"), str)
        and isinstance(s.get("context"), str)
        and s["context"] in GATE_CONTEXTS
    )


def gather_pr(api_get, repo, pr, own_workflows=(), api_post=None, read_fix_round=False, review=None):
    raw = api_get("/repos/%s/pulls/%d" % (repo, pr))
    if not isinstance(raw, dict):
        raise ApiError("pull request payload is not an object")
    facts = gather_facts(api_get, repo, pr, True, own_workflows=own_workflows, raw_pr=raw, review=review)
    facts["updated_at"] = epoch(raw.get("updated_at"))
    facts["mergeable"] = raw.get("mergeable") if isinstance(raw.get("mergeable"), bool) else None
    facts["labels"] = [l.get("name") for l in raw.get("labels") or [] if isinstance(l, dict)]
    facts["body"] = raw.get("body") if isinstance(raw.get("body"), str) else ""
    facts["created_at"] = epoch(raw.get("created_at"))
    facts["behind_by"] = None
    facts["base_overlap"] = None
    head = facts.get("head_sha")
    if facts["pr_state"] != "open" or facts["from_fork"] or not isinstance(head, str):
        return facts
    head = head.lower()
    statuses = paged(api_get, "/repos/%s/commits/%s/statuses" % (repo, head))
    facts["ledger"] = ledger(statuses)
    facts["gate_sent"] = gate_sent(statuses)
    comments = facts.get("comments") or []
    facts["rebase_requests"] = rebase_requests(comments)
    facts["dependabot_comment_at"] = dependabot_comment_at(comments)
    dependabot = is_dependabot(facts.get("author"))
    if dependabot:
        facts["behind_by"] = behind_by(api_get, repo, facts.get("base_ref"), head)
    if facts["draft"] and not dependabot:
        return facts
    commits = paged(api_get, "/repos/%s/pulls/%d/commits" % (repo, pr))
    full = [c.get("sha").lower() for c in commits if isinstance(c, dict) and isinstance(c.get("sha"), str)]
    head_commit = next((c for c in commits if isinstance(c, dict) and sha_eq(c.get("sha"), head)), {})
    facts["commits_meta"] = commits_meta(commits)
    runs = paged(api_get, "/repos/%s/commits/%s/check-runs" % (repo, head), key="check_runs")
    facts["head_pushed_at"] = pushed_at(head_commit, runs)
    if facts["draft"]:
        # Draft Dependabot PR: only the head timing is needed, so a newer push answers a rebase request.
        return facts
    marker, marker_at = _codex_marker(comments)
    facts["marker"], facts["marker_updated_at"] = marker, marker_at
    reviews = paged(api_get, "/repos/%s/pulls/%d/reviews" % (repo, pr))
    history, history_complete = marker_history(api_post, comments, full)
    # reviewed_now: what is on the PR now (reviews, receipts, the marker as it stands). It answers "is the
    # live head reviewed" (sweep._head_review). reviewed adds the rounds only the edit history still has
    # and is what the round count uses.
    facts["reviewed_now"] = reviewed_commits(comments, reviews, marker, full)
    facts["reviewed"] = facts["reviewed_now"] + history
    facts["reviewed_complete"] = history_complete
    facts["requested_at"] = requested_at(comments)
    threads = facts["codex_open"] = None
    if api_post is not None:
        owner, _sep, name = repo.partition("/")
        threads, facts["codex_open"] = unresolved_threads(api_post, owner, name, pr)
    review_comments = paged(api_get, "/repos/%s/pulls/%d/comments" % (repo, pr))
    facts["p1_open"] = p1_open(review_comments, reviews, head, threads)
    files = paged(api_get, "/repos/%s/pulls/%d/files" % (repo, pr))
    facts["files"] = [f.get("filename") for f in files if isinstance(f, dict)]
    facts["counted_lines"] = counted_lines(files)
    facts["round_findings"] = round_findings(review_comments, facts["reviewed"], full)
    reads = read_fix_round and not dependabot
    facts["fix_round"] = fix_round(api_get, repo, commits, facts["reviewed"], head) if reads else None
    facts["previous_files"] = [
        f.get("previous_filename") for f in files if isinstance(f, dict) and isinstance(f.get("previous_filename"), str)
    ]
    if not dependabot:
        # Dependabot keeps its own behind_by (dependabot_behind); every other open non-draft PR gets the
        # base overlap check (sweep rebase_required, auto-merge base_overlap).
        facts["behind_by"], facts["base_overlap"] = base_overlap(api_get, repo, facts.get("base_ref"), head, files)
    return facts
