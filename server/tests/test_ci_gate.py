"""CC-129: the go-live CI gate (ccd/ci_gate.py). Pure decisions over GitHub's run and job JSON; no network.

Fail closed: anything that is not a green backend+web pair on the exact sha, from a push to main, refuses.
"""
import unittest

from ccd import ci_gate

SHA = "b" * 40


def run(rid, sha=SHA, event="push", branch="main", status="completed", conclusion="success", number=1, attempt=1):
    return {"id": rid, "head_sha": sha, "event": event, "head_branch": branch, "status": status,
            "conclusion": conclusion, "run_number": number, "run_attempt": attempt}


def job(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion}


class Gate(unittest.TestCase):
    def decide(self, runs, jobs):
        """jobs maps run id -> list of job dicts."""
        return ci_gate.decide(SHA, runs, lambda rid, att: jobs.get(rid, []))

    def green(self, rid=1, **kw):
        return [run(rid, **kw)], {rid: [job("backend"), job("web")]}

    def assertRefused(self, result, text=None):
        ok, reason = result
        self.assertFalse(ok, reason)
        if text:
            self.assertIn(text, reason)

    # c1: the decision rule
    def test_c1_green_pair_on_the_exact_sha_passes(self):
        runs, jobs = self.green()
        self.assertEqual(self.decide(runs, jobs)[0], True)

    def test_c1_backend_failure_with_web_success_refuses(self):      # the b153d3f shape
        runs = [run(1, conclusion="failure")]
        self.assertRefused(self.decide(runs, {1: [job("backend", conclusion="failure"), job("web")]}))

    def test_c1_web_failure_refuses(self):
        runs = [run(1, conclusion="failure")]
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("web", conclusion="failure")]}))

    def test_c1_cancelled_skipped_timed_out_neutral_and_action_required_refuse(self):
        for conclusion in ("cancelled", "skipped", "timed_out", "neutral", "action_required"):
            with self.subTest(conclusion=conclusion):
                runs = [run(1, conclusion=conclusion)]
                self.assertRefused(self.decide(runs, {1: [job("backend"), job("web")]}))

    def test_c1_only_a_pull_request_run_on_the_sha_refuses(self):    # the 0490cc8 shape
        runs = [run(1, event="pull_request")]
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("web")]}), "no")

    def test_c1_a_run_on_another_branch_refuses(self):
        runs = [run(1, branch="CC-1-x")]
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("web")]}))

    def test_c1_a_run_whose_head_sha_differs_refuses(self):
        runs = [run(1, sha="c" * 40)]
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("web")]}))

    def test_c1_a_newer_red_attempt_refuses_even_with_an_older_green(self):
        runs = [run(1, number=7, attempt=1), run(2, number=7, attempt=2, conclusion="failure")]
        jobs = {1: [job("backend"), job("web")], 2: [job("backend", conclusion="failure"), job("web")]}
        self.assertRefused(self.decide(runs, jobs))

    def test_c1_the_reverse_a_newer_green_attempt_allows(self):
        runs = [run(1, number=7, attempt=1, conclusion="failure"), run(2, number=7, attempt=2)]
        jobs = {1: [job("backend", conclusion="failure"), job("web")], 2: [job("backend"), job("web")]}
        self.assertEqual(self.decide(runs, jobs)[0], True)

    def test_c1_a_job_missing_refuses(self):
        runs = [run(1)]
        self.assertRefused(self.decide(runs, {1: [job("backend")]}), "web")

    def test_c1_duplicate_or_renamed_jobs_refuse(self):
        runs = [run(1)]
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("backend"), job("web")]}))
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("Web")]}))

    def test_c1_web_e2e_present_does_not_count_for_web(self):
        runs = [run(1)]
        self.assertRefused(self.decide(runs, {1: [job("backend"), job("web-e2e")]}), "web")

    # c3: pending, missing, unreadable
    def test_c3_pending_run_or_job_refuses(self):
        for kw, jobs in (({"status": "in_progress", "conclusion": None}, [job("backend"), job("web")]),
                         ({"status": "queued", "conclusion": None}, [job("backend"), job("web")]),
                         ({"status": "waiting", "conclusion": None}, [job("backend"), job("web")])):
            with self.subTest(kw=kw):
                self.assertRefused(self.decide([run(1, **kw)], {1: jobs}))
        runs = [run(1)]
        self.assertRefused(self.decide(runs, {1: [job("backend", status="in_progress", conclusion=None), job("web")]}))

    def test_c3_no_runs_at_all_refuses(self):
        self.assertRefused(self.decide([], {}), "no")

    def test_c3_the_gh_answer_that_is_not_a_list_refuses(self):
        with self.assertRaises(ci_gate.GateError):
            ci_gate.parse_runs("not json")
        with self.assertRaises(ci_gate.GateError):
            ci_gate.parse_runs('{"message": "Not Found"}')

    def test_c1_an_attempt_that_changes_between_the_reads_refuses(self):   # CC-129 review: a rerun mid-read
        runs = [run(1, number=7, attempt=1)]
        jobs = {1: [job("backend"), job("web")]}
        newer = [run(1, number=7, attempt=1), run(2, number=7, attempt=2, status="in_progress", conclusion=None)]
        ok, reason = ci_gate.decide(SHA, runs, lambda rid, att: jobs.get(rid, []), recheck=lambda: newer)
        self.assertFalse(ok, reason)
        self.assertIn("changed", reason)

    def test_c1_the_jobs_are_read_for_the_selected_attempt(self):
        seen = []
        runs = [run(1, number=7, attempt=3)]
        ci_gate.decide(SHA, runs, lambda rid, att: seen.append((rid, att)) or [job("backend"), job("web")],
                       recheck=lambda: runs)
        self.assertEqual(seen, [(1, 3)])

    def test_c3_a_gh_failure_refuses_with_a_reason(self):
        def broken(rid, att):
            raise ci_gate.GateError("gh timed out")
        ok, reason = ci_gate.decide(SHA, [run(1)], broken)
        self.assertFalse(ok)
        self.assertIn("timed out", reason)

    # main(): the exit codes go-live relies on
    def test_main_exits_zero_only_on_green_and_one_on_refusal(self):
        def fake_runs(sha):
            return [run(1, conclusion="failure")]
        code = ci_gate.main(["--sha", SHA], runs_of=fake_runs, jobs_of=lambda rid, att: [job("backend"), job("web")],
                            out=lambda s: None)
        self.assertEqual(code, 1)
        code = ci_gate.main(["--sha", SHA], runs_of=lambda s: [run(1)], jobs_of=lambda rid, att: [job("backend"), job("web")],
                            out=lambda s: None)
        self.assertEqual(code, 0)

    def test_main_refuses_a_malformed_sha(self):
        code = ci_gate.main(["--sha", "not-a-sha"], runs_of=lambda s: [], jobs_of=lambda r, att: [], out=lambda s: None)
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
