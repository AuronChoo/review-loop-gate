import json
import unittest

from helpers import API, HEAD, MERGE, PR, REPO, FakeHttp, check_run

from review_loop_gate.github_facts import ApiError, ci_state, gather_facts, paged, pr_facts


def run(name, status="completed", conclusion="success", rid=1):
    return check_run(name, conclusion, rid, status)


def state(runs, statuses=()):
    return ci_state(runs, list(statuses))[0]


def gather(http):
    def api_get(path):
        status, raw = http("GET", API + path, {})
        if status != 200:
            raise ApiError("HTTP %d" % status)
        return json.loads(raw)

    return gather_facts(api_get, REPO, PR, True)


class PrFactsTests(unittest.TestCase):
    def pr(self, **over):
        out = {"state": "open", "merged": False, "draft": False,
               "head": {"sha": HEAD, "repo": {"full_name": REPO}},
               "base": {"repo": {"full_name": REPO}}}
        out.update(over)
        return out

    def test_same_repo_open_pr(self):
        self.assertEqual(pr_facts(self.pr()),
                         {"head_sha": HEAD, "pr_state": "open", "draft": False, "from_fork": False})

    def test_fork_and_deleted_fork_are_forks(self):
        fork = self.pr(head={"sha": HEAD, "repo": {"full_name": "someone/agents"}})
        self.assertTrue(pr_facts(fork)["from_fork"])
        gone = self.pr(head={"sha": HEAD, "repo": None})
        self.assertTrue(pr_facts(gone)["from_fork"])

    def test_merged_and_closed(self):
        self.assertEqual(pr_facts(self.pr(state="closed", merged=True))["pr_state"], "merged")
        self.assertEqual(pr_facts(self.pr(state="closed"))["pr_state"], "closed")

    def test_not_an_object(self):
        with self.assertRaises(ApiError):
            pr_facts([])


class CiStateTests(unittest.TestCase):
    def test_all_green(self):
        self.assertEqual(state([run("a"), run("b", conclusion="skipped")], [{"context": "c", "state": "success"}]), "green")

    def test_no_result_yet_is_pending_never_a_go(self):
        self.assertEqual(ci_state([], []), ("pending", []))
        only_own = [run("review-loop-gate")], [{"context": "review-loop/notify_owner", "state": "success"}]
        self.assertEqual(ci_state(*only_own), ("pending", []))

    def test_any_failure_is_red_even_while_others_run(self):
        self.assertEqual(state([run("a", conclusion="failure"), run("b", status="in_progress", conclusion=None)]), "red")
        self.assertEqual(state([], [{"context": "legacy", "state": "error"}]), "red")

    def test_failing_set_names_every_red_result_by_id(self):
        runs = [run("b", conclusion="timed_out", rid=7), run("a", conclusion="failure", rid=9), run("c")]
        statuses = [{"id": 5, "context": "legacy", "state": "error"}, {"id": 6, "context": "ok", "state": "success"}]
        self.assertEqual(
            ci_state(runs, statuses),
            ("red", ["check:a:9:failure", "check:b:7:timed_out", "status:legacy:5:error"]),
        )
        self.assertEqual(ci_state([run("c")], []), ("green", []))

    def test_running_is_pending(self):
        self.assertEqual(state([run("a"), run("b", status="queued", conclusion=None)]), "pending")
        self.assertEqual(state([], [{"context": "legacy", "state": "pending"}]), "pending")

    def test_cancelled_or_new_conclusions_are_unknown_not_red(self):
        self.assertEqual(state([run("a", conclusion="cancelled")]), "unknown")
        self.assertEqual(state([run("a", conclusion="stale")]), "unknown")

    def test_latest_attempt_per_check_wins(self):
        runs = [run("a", conclusion="failure", rid=1), run("a", conclusion="success", rid=2)]
        self.assertEqual(state(runs), "green")
        self.assertEqual(state(list(reversed(runs))), "green")

    def test_the_gate_never_waits_on_itself(self):
        mine = [run("review-loop-gate", status="in_progress", conclusion=None),
                run("review-loop / review-loop-gate", status="in_progress", conclusion=None)]
        self.assertEqual(state(mine + [run("ci-stage-a")]), "green")
        own_status = [{"context": "review-loop/notify_owner", "state": "success"},
                      {"context": "review-loop/notify_failure", "state": "failure"}]
        self.assertEqual(state([run("x")], own_status), "green")
        self.assertEqual(state([run("not-review-loop-gate", conclusion="failure")]), "red")


class GatherMergeShaTests(unittest.TestCase):
    def test_checks_on_the_merge_revision_count(self):
        for conclusion, want in (("success", "green"), ("failure", "red")):
            http = FakeHttp(check_runs=[], merge_sha=MERGE)
            http.check_runs[MERGE] = [check_run(conclusion=conclusion)]
            self.assertEqual(gather(http)["ci"], want)

    def test_merge_revision_red_joins_a_green_head(self):
        http = FakeHttp(merge_sha=MERGE)
        http.ci_statuses[MERGE] = [{"id": 3, "context": "legacy", "state": "failure"}]
        got = gather(http)
        self.assertEqual((got["ci"], got["failing"]), ("red", ["status:legacy:3:failure"]))

    def test_merge_built_on_an_older_head_is_ignored(self):
        http = FakeHttp(check_runs=[], merge_sha=MERGE)
        http.merge_parents[MERGE] = ["b" * 40, "c" * 40]
        http.check_runs[MERGE] = [check_run()]
        self.assertEqual(gather(http)["ci"], "pending")

    def test_no_checks_anywhere_is_pending(self):
        self.assertEqual(gather(FakeHttp(check_runs=[]))["ci"], "pending")
        self.assertEqual(gather(FakeHttp(check_runs=[], merge_sha=MERGE))["ci"], "pending")


class PagedTests(unittest.TestCase):
    def test_reads_until_a_short_page(self):
        pages = {1: list(range(100)), 2: list(range(3))}
        seen = []

        def api_get(path):
            seen.append(path)
            return pages[int(path.rsplit("page=", 1)[1])]

        self.assertEqual(len(paged(api_get, "/x")), 103)
        self.assertEqual(seen, ["/x?per_page=100&page=1", "/x?per_page=100&page=2"])

    def test_unbounded_listing_fails_closed(self):
        with self.assertRaises(ApiError):
            paged(lambda path: list(range(100)), "/x")
        with self.assertRaises(ApiError):
            paged(lambda path: {"oops": 1}, "/x")


if __name__ == "__main__":
    unittest.main()
