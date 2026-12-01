"""ccd/release_check.py (CC-063): the alert-only release check. Fake clock, fake HTTP, fake systemctl: no sleeping."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from ccd import release_check as rc

MODULE = Path(rc.__file__)
PAGE = b'<!doctype html><html><head><script src="/assets/app.js"></script></head><body><div id="root"></div></body></html>\n'


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class World:
    """What ccd looks like to the check; tests flip fields over time."""

    def __init__(self, clock):
        self.clock = clock
        self.api = (200, json.dumps({"pid": 500}).encode())
        self.index = (200, PAGE)
        self.state = {"active": "active", "pid": 500, "restarts": 0}
        self.calls = []
        self.hang = False
        self.probe_cost = 0

    def http(self, method, path, headers, body, timeout):
        self.calls.append((method, path, timeout))
        if self.hang:
            self.clock.t += timeout
            return None, b""
        self.clock.t += self.probe_cost
        return self.api if path == "/api/health" else self.index

    def unit(self, timeout=rc.REQ_BUDGET_S):
        self.calls.append(("systemctl", "show", timeout))
        if self.hang:
            self.clock.t += timeout
            return None
        self.clock.t += self.probe_cost
        return dict(self.state) if self.state else None

    def check(self, **kw):
        return rc.Check(http=self.http, unit=self.unit, clock=self.clock, sleep=self.clock.sleep, **kw)


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.w = World(self.clock)

    def test_c1_healthy_after_grace_and_window_sampling_every_10s(self):
        chk = self.w.check(old_pid=400)
        result, bad = chk.run()
        self.assertEqual((result, bad), ("healthy", {}))
        self.assertEqual(chk.samples, 16)              # t=0,10,...,150
        self.assertEqual(self.clock.t - 1000.0, 150)   # grace 30 + window 120, no longer
        self.assertEqual({c[1] for c in self.w.calls}, {"/api/health", "/", "show"})   # three checks, no asset probes
        self.assertTrue(all(s == 10 for s in self.clock.slept))

    def failing(self, mutate):
        mutate(self.w)
        return self.w.check(old_pid=400).run()

    def test_c6_each_failing_check_is_named(self):
        cases = {
            "api": lambda w: setattr(w, "api", (500, b"")),
            "ui": lambda w: setattr(w, "index", (404, b"")),
            "daemon": lambda w: w.state.update(active="inactive"),
            "daemon2": lambda w: w.state.update(pid=501),                      # health.pid != MainPID
            "daemon3": lambda w: w.state.update(pid=400),                      # still the old process
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.setUp()
                result, bad = self.failing(mutate)
                self.assertEqual(result, "failed")
                self.assertEqual(set(bad), {name.rstrip("23")})
        self.setUp()
        result, bad = self.failing(lambda w: w.state.update(pid=400))
        self.assertIn("pre-restart process", bad["daemon"])

    def test_c1_the_page_must_be_a_complete_html_page(self):
        # Jay's shrink: the page loads. An empty, half-sent or non-HTML 200 is a failure; a BOM or a leading comment
        # is still a page (Codex r4: HTML starting with a comment was missed).
        for label, body, ok in (
            ("whole page", PAGE, True),
            ("BOM and comment first", b"\xef\xbb\xbf<!-- built -->\n" + PAGE, True),
            ("empty", b"", False),
            ("cut off", PAGE[:-20], False),
            ("json", b'{"a":1}', False),
            ("plain text", b"Bad gateway", False),
        ):
            with self.subTest(label):
                self.setUp()
                self.w.index = (200, body)
                result, bad = self.w.check().run()
                self.assertEqual(result, "healthy" if ok else "failed")
                if not ok:
                    self.assertEqual(set(bad), {"ui"})

    def test_pid_a_missing_pid_never_passes_as_none_equals_none(self):
        # Codex r3: a unit with no MainPID and a health document with no pid used to pass
        for name, mutate in {
            "no MainPID, no health pid": lambda w: (w.state.update(pid=None), setattr(w, "api", (200, b"{}"))),
            "MainPID 0": lambda w: w.state.update(pid=0),
            "health without pid": lambda w: setattr(w, "api", (200, b"{}")),
            "health pid not a number": lambda w: setattr(w, "api", (200, json.dumps({"pid": "500"}).encode())),
        }.items():
            with self.subTest(name):
                self.setUp()
                result, bad = self.failing(mutate)
                self.assertEqual(result, "failed")
                self.assertIn("daemon", bad)

    def test_pid_changing_between_samples_is_failed_not_unclear(self):
        # Codex r3: each sample matched its own MainPID, so two processes added up to one healthy run. Q296: no
        # "inconclusive" any more, a process change is a failure.
        n = {"i": 0}
        orig_unit = self.w.unit

        def hop(timeout=5):
            n["i"] += 1
            s = orig_unit(timeout)
            if s and n["i"] > 5:
                s["pid"] = 600
                self.w.api = (200, json.dumps({"pid": 600}).encode())
            return s
        chk = rc.Check(http=self.w.http, unit=hop, clock=self.clock, sleep=self.clock.sleep)
        result, bad = chk.run()
        self.assertEqual(result, "failed")
        self.assertIn("changed during the check", bad["daemon"])

    def test_c1_missing_or_invalid_nrestarts_is_not_healthy(self):
        # An unreadable counter must not pass as "no crash"; healthy needs it proven to be 0.
        for bad_value in (None, -1):
            with self.subTest(bad_value):
                self.setUp()
                result, bad = self.failing(lambda w: w.state.update(restarts=bad_value))
                self.assertEqual(result, "failed")
                self.assertIn("NRestarts", bad["daemon"])

    def test_c6_crash_names_every_failure_of_that_sample(self):
        # Codex r3: the crash branch dropped the api and ui failures found in the same sample
        self.w.state.update(restarts=1)
        self.w.api = (500, b"")
        self.w.index = (200, b"old")
        result, bad = self.w.check().run()
        self.assertEqual(result, "failed")
        self.assertEqual(set(bad), {"api", "daemon", "ui"})
        self.assertIn("crashed", bad["daemon"])

    def test_c6_crash_together_with_a_process_change_is_failed_and_says_crash(self):
        # Codex r4: a changed PID with NRestarts=1 was judged before the crash and came out unclear
        n = {"i": 0}
        orig_unit = self.w.unit

        def crash_after_hop(timeout=5):
            n["i"] += 1
            s = orig_unit(timeout)
            if n["i"] >= 2:
                s.update(pid=600, restarts=1)
            return s
        chk = rc.Check(http=self.w.http, unit=crash_after_hop, clock=self.clock, sleep=self.clock.sleep)
        result, bad = chk.run()
        self.assertEqual(result, "failed")
        self.assertIn("crashed", bad["daemon"])

    def test_c6_crash_fails_at_once_even_in_grace(self):
        result, bad = self.failing(lambda w: w.state.update(restarts=1))
        self.assertEqual(result, "failed")
        self.assertIn("crashed", bad["daemon"])
        self.assertLess(self.clock.t - 1000.0, 1)        # first sample: the baseline is 0, not the first read

    def test_c6_bad_samples_in_grace_do_not_count(self):
        bads = {"n": 0}
        orig = self.w.http

        def flaky(method, path, headers, body, timeout):
            if path == "/api/health" and self.clock.t - 1000 < 29:   # ccd still starting
                bads["n"] += 1
                return 503, b""
            return orig(method, path, headers, body, timeout)
        chk = rc.Check(http=flaky, unit=self.w.unit, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(chk.run()[0], "healthy")
        self.assertGreaterEqual(bads["n"], 3)

    def test_c6_one_bad_sample_after_grace_never_fails(self):
        orig = self.w.http
        n = {"i": 0}

        def blip(method, path, headers, body, timeout):
            if path == "/api/health":
                n["i"] += 1
                if n["i"] == 8:
                    return 500, b""
            return orig(method, path, headers, body, timeout)
        chk = rc.Check(http=blip, unit=self.w.unit, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(chk.run()[0], "healthy")

    def test_c6_alternating_samples_end_failed_at_the_hard_deadline(self):
        # Q296: not steadily healthy by the deadline is failed and alerts, never "unclear"
        orig = self.w.http
        n = {"i": 0}

        def alternate(method, path, headers, body, timeout):
            if path == "/api/health":
                n["i"] += 1
                if n["i"] > 5 and n["i"] % 2 == 0:
                    return 500, b""
            return orig(method, path, headers, body, timeout)
        chk = rc.Check(http=alternate, unit=self.w.unit, clock=self.clock, sleep=self.clock.sleep)
        result, bad = chk.run()
        self.assertEqual(result, "failed")
        self.assertTrue(bad)
        self.assertLessEqual(self.clock.t - 1000.0, rc.GRACE_S + rc.WINDOW_S + rc.SLACK_S)

    def test_api_and_ui_failing_are_both_named(self):
        self.w.api = (500, b"")
        self.w.index = (404, b"")
        result, bad = self.w.check().run()
        self.assertEqual(result, "failed")
        self.assertEqual(set(bad), {"api", "ui"})
        text = rc.alert_text(bad, "releases/x", "a" * 40, "c" * 40, "STEPS")
        self.assertIn("failed api, ui", text)

    def test_q426_an_exception_inside_a_check_is_not_absorbed_by_the_sampling_rules(self):
        # Was test_q415_..._is_that_check_failing_by_class: Check no longer turns an exception into one failing
        # check (a later good sample then read healthy); it propagates to run_release_check (see WrapperTest).
        def boom(*a, **k):
            raise ValueError("secret detail /home/x")
        orig = self.w.http
        cases = {
            "api": dict(http=lambda m, path, h, b, t: boom() if path == "/api/health" else orig(m, path, h, b, t)),
            "ui": dict(http=lambda m, path, h, b, t: boom() if path == "/" else orig(m, path, h, b, t)),
            "daemon": dict(unit=boom),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                args = dict(http=self.w.http, unit=self.w.unit)
                args.update(kw)
                with self.assertRaises(ValueError):
                    rc.Check(clock=self.clock, sleep=self.clock.sleep, **args).run()
        self.setUp()
        chk = self.w.check()
        chk.check_daemon = boom
        with self.assertRaises(ValueError):
            chk.run()
        self.assertEqual(self.clock.t, 1000.0)       # at once: no grace, no second sample

    def test_deadline_hanging_http_and_systemctl_end_by_the_hard_deadline(self):
        self.w.hang = True
        result, _ = self.w.check().run()
        self.assertEqual(result, "failed")
        self.assertLessEqual(self.clock.t - 1000.0, rc.GRACE_S + rc.WINDOW_S + rc.SLACK_S)   # no overrun at all
        self.assertTrue(all(0 < c[2] <= rc.REQ_BUDGET_S for c in self.w.calls))

    def test_deadline_a_probe_never_gets_more_than_the_time_left_not_even_systemctl(self):
        # Codex r4: systemctl had a 100 ms floor, so with 40 ms left it was still given 100 ms
        self.w.probe_cost = 0.5
        chk = self.w.check(grace=0, window=0, interval=0, slack=0.54)
        chk.run()
        systemctl = [c[2] for c in self.w.calls if c[0] == "systemctl"]
        self.assertEqual(len(systemctl), 1)
        self.assertAlmostEqual(systemctl[0], 0.04, places=6)   # what was left, not a 0.1 s floor

    def test_deadline_a_sample_running_into_it_is_never_healthy(self):
        # Codex r3/r4: a sample whose last probe ends past the deadline must not count, even if every probe was fine
        self.w.probe_cost = 1                 # 3 probes = 3 s a sample; slack 5.5 s: the 2nd sample's last probe ends past it
        chk = self.w.check(grace=0, window=0, interval=0, slack=5.5)
        result, _ = chk.run()
        self.assertEqual(result, "failed")
        self.assertEqual(chk.ok_streak, 1)    # only the first, complete sample counted

    def test_deadline_no_probe_starts_once_time_is_up(self):
        self.w.probe_cost = 1
        chk = self.w.check(grace=0, window=0, interval=0, slack=4)
        chk.run()
        self.assertLessEqual(len(self.w.calls), 6)
        self.assertTrue(all(c[2] > 0 for c in self.w.calls))

    def test_deadline_request_budget_shrinks_to_time_left(self):
        chk = self.w.check()
        chk.deadline = chk.start + 2
        self.assertAlmostEqual(chk.budget(), 2)


class AlertTest(unittest.TestCase):
    # Q426 replaced the three notify() tests (retry up to 3 times, never retry an ambiguous post, stop at the first
    # success) and the make_post status test: there is no retry loop any more, one attempt whatever the answer.
    def test_post_alert_is_one_attempt_and_true_only_for_a_2xx_answer(self):
        tmp = Path(tempfile.mkdtemp(prefix="rc-post-", dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "t").write_text("x\n")
        seen = {}
        for label, status in (("ok", 200), ("refused", 0), ("timeout", None), ("500", 500)):
            calls = []
            http = lambda m, path, h, b, t: calls.append(1) or (status, b"")      # noqa: E731
            seen[label] = (rc.post_alert(1, str(tmp / "t"), "c", http, "hi"), len(calls))
        self.assertEqual(seen, {"ok": (True, 1), "refused": (False, 1), "timeout": (False, 1), "500": (False, 1)})

    def test_append_log_writes_the_whole_line_after_short_writes(self):
        tmp = Path(tempfile.mkdtemp(prefix="rc-log-", dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        real = os.write
        os.write = lambda fd, data: real(fd, bytes(data)[:3])
        try:
            rc.append_log(str(tmp / "l.jsonl"), {"result": "healthy", "x": "y" * 40})
        finally:
            os.write = real
        self.assertEqual(json.loads((tmp / "l.jsonl").read_text())["x"], "y" * 40)

    def test_append_log_raises_when_nothing_can_be_written(self):
        tmp = Path(tempfile.mkdtemp(prefix="rc-log-", dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        real = os.write
        os.write = lambda fd, data: 0
        try:
            with self.assertRaises(OSError):
                rc.append_log(str(tmp / "l.jsonl"), {"a": 1})
        finally:
            os.write = real


class Loopback(threading.Thread):
    """A tiny HTTP server on 127.0.0.1 with a scripted behaviour per request."""

    def __init__(self, behave):
        super().__init__(daemon=True)
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(5)
        self.port = self.s.getsockname()[1]
        self.behave, self.requests = behave, []

    def run(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = c.recv(4096)
                if not chunk:
                    return
                data += chunk
            # Read the whole request, body included: answering and closing with a body still unread resets the
            # connection, and the test then raced the POST's arrival (flaky c7 test, Q415).
            head, _, body = data.partition(b"\r\n\r\n")
            m = re.search(rb"(?i)content-length:\s*(\d+)", head)
            want = int(m.group(1)) if m else 0
            while len(body) < want:
                chunk = c.recv(4096)
                if not chunk:
                    break
                body += chunk
            data = head + b"\r\n\r\n" + body
            self.requests.append(data)
            self.behave(c, data)
        except OSError:
            pass
        finally:
            c.close()


class HttpTest(unittest.TestCase):
    def serve(self, behave):
        srv = Loopback(behave)
        srv.start()
        self.addCleanup(srv.s.close)
        return srv

    def test_plain_answer(self):
        srv = self.serve(lambda c, req: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"))
        self.assertEqual(rc.loopback_http(srv.port, "GET", "/x", {}, None, 3), (200, b"hi"))

    def test_premature_eof_and_empty_body_are_not_a_complete_answer(self):
        # Codex r4: EOF with bytes still owed under Content-Length used to return what had arrived, with status 200
        srv = self.serve(lambda c, req: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nshort"))
        self.assertEqual(rc.loopback_http(srv.port, "GET", "/x", {}, None, 3), (None, b""))
        srv2 = self.serve(lambda c, req: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))
        self.assertEqual(rc.loopback_http(srv2.port, "GET", "/x", {}, None, 3), (200, b""))

    def test_header_trickle_ends_within_the_budget(self):
        def trickle(c, req):
            for b in b"HTTP/1.1 200 OK\r\nX-A: " + b"a" * 50:
                c.sendall(bytes([b]))
                time.sleep(0.2)
        srv = self.serve(trickle)
        t0 = time.monotonic()
        self.assertEqual(rc.loopback_http(srv.port, "GET", "/x", {}, None, 1), (None, b""))
        self.assertLess(time.monotonic() - t0, 1.5)   # the budget, with no extra second after it (Codex r3)

    def test_body_trickle_ends_within_the_budget(self):
        def trickle(c, req):
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n")
            for _ in range(500):
                c.sendall(b"a")
                time.sleep(0.2)
        srv = self.serve(trickle)
        t0 = time.monotonic()
        self.assertEqual(rc.loopback_http(srv.port, "GET", "/x", {}, None, 1), (None, b""))
        self.assertLess(time.monotonic() - t0, 3)

    def test_q426_an_unexpected_exception_in_the_worker_is_raised_but_expected_failures_stay_no_answer(self):
        from unittest import mock
        with mock.patch.object(rc, "_tracked_http", side_effect=KeyError("x")):
            with self.assertRaises(KeyError):
                rc.loopback_http(1, "GET", "/x", {}, None, 2)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                        # refused: an expected OSError stays "no answer"
        self.assertEqual(rc.loopback_http(port, "GET", "/x", {}, None, 2), (None, b""))

    def test_redirect_is_not_followed_and_proxy_env_is_ignored(self):
        srv = self.serve(lambda c, req: c.sendall(
            b"HTTP/1.1 302 Found\r\nLocation: http://203.0.113.1/\r\nContent-Length: 0\r\n\r\n"))
        old = os.environ.get("HTTP_PROXY")
        os.environ["HTTP_PROXY"] = "http://203.0.113.9:3128"
        self.addCleanup(lambda: os.environ.pop("HTTP_PROXY", None) if old is None else os.environ.update(HTTP_PROXY=old))
        status, _ = rc.loopback_http(srv.port, "GET", "/x", {}, None, 2)
        self.assertEqual(status, 302)
        self.assertEqual(len(srv.requests), 1)   # one request, to the loopback server only


class CliTest(unittest.TestCase):
    """The file as go-live runs it: python3 -I release_check.py, against a loopback fake ccd and a systemctl shim."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rc-cli-", dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.steps = self.tmp / "steps.txt"
        self.steps.write_text("Rollback: nothing was rolled back. Runbook index: docs/runbooks/\n")
        self.token = self.tmp / "token"
        self.token.write_text("s3cret-token-value\n")
        self.log = self.tmp / "deploys" / "releases.jsonl"
        self.markers = self.tmp / "markers"
        shim = self.tmp / "bin"
        shim.mkdir()
        (shim / "systemctl").write_text(
            f'#!/bin/sh\necho "$@" >> "{self.markers}"\n'
            'printf "ActiveState=active\\nMainPID=500\\nNRestarts=0\\n"\n')
        (shim / "systemctl").chmod(0o755)
        self.shim = shim
        self.posts = []

    def fake_ccd(self, health_ok=True, accept_post=True, ui_ok=True, silent_post=False, cut_page=False):
        def behave(c, req):
            line = req.split(b"\r\n", 1)[0]
            if line.startswith(b"POST"):
                self.posts.append(req)
                if silent_post:
                    return   # stored (or not) but never answered: the caller cannot know
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}" if accept_post
                          else b"HTTP/1.1 500 X\r\nContent-Length: 0\r\n\r\n")
                return
            if b"/api/health" in line:
                body = json.dumps({"pid": 500}).encode()
                code = b"200 OK" if health_ok else b"500 X"
            elif line.startswith(b"GET / "):
                body, code = (PAGE, b"200 OK") if ui_ok else (b"old", b"200 OK")
            else:
                body, code = b"x", b"200 OK"
            if cut_page and line.startswith(b"GET / "):
                # promises the whole page, sends half and closes: a half-sent page
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(PAGE)).encode() + b"\r\n\r\n" + PAGE[:40])
                return
            c.sendall(b"HTTP/1.1 " + code + b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        srv = Loopback(behave)
        srv.start()
        self.addCleanup(srv.s.close)
        return srv

    def run_cli(self, srv, extra=(), env=None):
        e = {"PATH": f"{self.shim}:{os.environ['PATH']}", "HOME": str(self.tmp)}
        e.update(env or {})
        return subprocess.run(
            [sys.executable, "-I", str(MODULE), "--port", str(srv.port),
             "--steps-file", str(self.steps), "--log-file", str(self.log), "--token-file", str(self.token),
             "--from", "a" * 40, "--to", "b" * 40, "--web", "releases/20261101-bbbbbbb",
             "--prev-web", "releases/20261001-aaaaaaa", "--grace", "0", "--window", "1", "--interval", "1",
             "--slack", "3", *extra],
            capture_output=True, text=True, env=e, timeout=60)

    def test_c1_healthy_cli_writes_one_log_line_and_posts_nothing(self):
        srv = self.fake_ccd()
        r = self.run_cli(srv, ["--old-pid", "400"])
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "release check: healthy"), r.stderr)
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual((entry["result"], entry["notified"], entry["to"]), ("healthy", False, "b" * 40))
        self.assertEqual(self.posts, [])

    def test_c6_failed_restart_is_logged_and_alerted_not_healthy(self):
        # go-live exits 1 for a failed restart, so the log and Messages must not say healthy for it.
        srv = self.fake_ccd()
        r = self.run_cli(srv, ["--old-pid", "400", "--restart-failed"])
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(len(self.posts), 1)
        entry = json.loads(self.log.read_text())
        self.assertEqual((entry["result"], entry["check"]), ("failed", "daemon"))

    def test_c7_failed_check_posts_one_message_as_the_lead_with_steps(self):
        srv = self.fake_ccd(health_ok=False)
        r = self.run_cli(srv)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(len(self.posts), 1)
        post = self.posts[0]
        self.assertIn(b"POST /api/chat/commandcenter/messages", post)
        self.assertIn(b"X-CCD-Actor: agent:lead-commandcenter", post)
        body = json.loads(post.split(b"\r\n\r\n", 1)[1])["text"]
        self.assertIn("Release check FAILED", body)
        self.assertIn("failed api", body)
        self.assertIn("bbbbbbb", body)
        self.assertIn("docs/runbooks/", body)
        self.assertNotIn("git switch", body)
        self.assertEqual(body.strip(), r.stdout.split("\n(not sent")[0].strip())   # pane and Messages say the same
        entry = json.loads(self.log.read_text())
        self.assertEqual((entry["result"], entry["check"], entry["notified"]), ("failed", "api", True))

    def test_c7_api_and_ui_both_failing_make_one_message_naming_both(self):
        # the tech review's test: one Messages post, through the checker, names every failed check
        r = self.run_cli(self.fake_ccd(health_ok=False, ui_ok=False))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(len(self.posts), 1)
        body = json.loads(self.posts[0].split(b"\r\n\r\n", 1)[1])["text"]
        self.assertIn("failed api, ui", body)
        entry = json.loads(self.log.read_text())
        self.assertEqual(entry["check"], "api,ui")

    def test_c9_a_missing_previous_release_is_said_in_the_alert(self):
        r = self.run_cli(self.fake_ccd(health_ok=False), ["--from", ""])
        body = json.loads(self.posts[0].split(b"\r\n\r\n", 1)[1])["text"]
        self.assertIn("No previous release is recorded", body)
        self.assertIn("No previous release is recorded", r.stdout)
        self.setUp()
        self.run_cli(self.fake_ccd(health_ok=False))
        self.assertNotIn("No previous release", self.posts[0].decode())

    def test_c1_a_half_sent_page_fails_the_ui_check(self):
        r = self.run_cli(self.fake_ccd(cut_page=True))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.log.read_text())["check"], "ui")

    def test_c6_restart_failure_is_kept_with_what_the_samples_found(self):
        # Codex r4: the restart failure was only applied to healthy samples
        r = self.run_cli(self.fake_ccd(health_ok=False), ["--restart-failed"])
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.log.read_text())["check"], "api,daemon")
        self.assertIn("restart ccd failed", r.stdout)

    def test_q415_a_token_file_that_is_not_utf8_still_alerts_and_logs(self):
        self.token.write_bytes(b"\xff\xfe\x00bad")
        r = self.run_cli(self.fake_ccd(health_ok=False))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("Release check FAILED", r.stdout)
        self.assertIn("docs/runbooks/", r.stdout)
        entry = json.loads(self.log.read_text())
        self.assertEqual((entry["result"], entry["notified"]), ("failed", False))
        self.assertEqual(self.posts, [])      # nothing was sent: the token could not be read

    def _inproc(self, **patches):
        """main() in this process with the loopback and systemctl faked: for faults a subprocess cannot inject."""
        from unittest import mock
        base = dict(loopback_http=lambda *a, **k: (500, b""),
                    systemctl_show=lambda t: {"active": "active", "pid": 500, "restarts": 0})
        base.update(patches)
        stack = [mock.patch.object(rc, k, v) for k, v in base.items()]
        for m in stack:
            m.start()
            self.addCleanup(m.stop)
        import io
        from contextlib import redirect_stdout, redirect_stderr
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = rc.main(["--port", "1", "--steps-file", str(self.steps), "--log-file", str(self.log),
                            "--token-file", str(self.token), "--to", "b" * 40, "--web", "rel",
                            "--grace", "0", "--window", "1", "--interval", "1", "--slack", "3"])
        return code, out.getvalue()

    def test_q415_an_exception_in_the_alert_post_is_logged_exit_3_and_not_retried(self):
        calls = []

        def post_boom(*a, **k):
            calls.append(1)
            raise RuntimeError("post exploded")
        code, out = self._inproc(post_alert=post_boom)
        self.assertEqual(code, 3)
        self.assertEqual(len(calls), 1)               # no retry loop
        self.assertIn("docs/runbooks/", out)
        entry = json.loads(self.log.read_text())
        self.assertEqual((entry["result"], entry["notified"]), ("failed", False))

    def test_q415_an_exception_that_escapes_the_run_is_failed_posted_and_logged(self):
        posted = []

        def broken_run(self):
            raise KeyError("x")
        from unittest import mock
        with mock.patch.object(rc.Check, "run", broken_run):
            code, out = self._inproc(post_alert=lambda port, tf, conv, http, text: posted.append(text) or True)
        self.assertEqual(code, 3)
        self.assertIn("checker error: KeyError", posted[-1])
        self.assertNotIn("'x'", posted[-1])           # no error text
        entry = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((entry["check"], entry["notified"]), ("checker", True))

    def test_q415_an_exception_in_the_log_write_is_not_a_stray_code(self):
        from unittest import mock
        with mock.patch.object(rc, "append_log", side_effect=ValueError("x")):
            code, out = self._inproc(post_alert=lambda *a, **k: True)
        self.assertEqual(code, 3)

    def test_c7_ccd_down_prints_in_the_pane_and_logs_notified_false(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                       # nothing listens
        t0 = time.monotonic()
        r = self.run_cli(type("S", (), {"port": port}), ["--grace", "0"])
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertLess(time.monotonic() - t0, 60)
        self.assertIn("Release check FAILED", r.stdout)
        self.assertIn("docs/runbooks/", r.stdout)
        self.assertFalse(json.loads(self.log.read_text())["notified"])

    def test_dup_an_unanswered_post_is_not_retried(self):
        srv = self.fake_ccd(health_ok=False, silent_post=True)
        r = self.run_cli(srv)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("not retried", r.stdout)
        self.assertFalse(json.loads(self.log.read_text())["notified"])

    def test_log_a_lost_log_line_is_not_a_pass(self):
        # Codex r3: a failed log append still printed healthy and exited 0, with no release record. Q426: it is an
        # error like any other, so the run is failed (exit 3, was 5) and alerts once, naming the class.
        self.log.parent.mkdir(parents=True)
        self.log.mkdir()                       # the log path is a directory: the append cannot work
        r = self.run_cli(self.fake_ccd(), ["--old-pid", "400"])
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertNotIn("healthy", r.stdout)
        self.assertIn("checker error: IsADirectoryError", r.stdout)
        self.assertEqual(len(self.posts), 1)

    def test_log_a_lost_log_line_keeps_the_alert_and_its_exit_code(self):
        self.log.parent.mkdir(parents=True)
        self.log.mkdir()
        r = self.run_cli(self.fake_ccd(health_ok=False))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("Release check FAILED", r.stdout)

    def test_c9_only_systemctl_show_runs_and_the_token_never_leaks(self):
        srv = self.fake_ccd(health_ok=False)
        r = self.run_cli(srv)
        for line in self.markers.read_text().splitlines():
            self.assertTrue(line.startswith("--user show ccd"), line)
        secret = "s3cret-token-value"
        self.assertNotIn(secret, r.stdout + r.stderr + self.log.read_text())

    def test_missing_steps_file_still_alerts(self):
        # Was "cannot run, exit 2" (no alert): Q426 follow-up, an unreadable steps file is a checker error, so the
        # run is failed (exit 3) with a fixed runbook pointer and the one alert
        self.steps.unlink()
        srv = self.fake_ccd()
        r = self.run_cli(srv)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("checker error: FileNotFoundError", r.stdout)
        self.assertIn("docs/runbooks/", r.stdout)
        self.assertEqual(len(self.posts), 1)

    def test_c9_source_imports_no_ccd_module_and_uses_subprocess_in_one_place(self):
        src = MODULE.read_text()
        self.assertFalse(re.search(r"^\s*(from|import)\s+(\.|ccd)", src, re.M))
        calls = re.findall(r"subprocess\.run\(\[(.*?)\]", src, re.S)
        self.assertEqual(len(calls), 1)
        self.assertIn('"systemctl", "--user", "show", "ccd"', calls[0])
        for banned in ("restart", "stop", "start", "pip", "npm", "git", "tasks.db", "ln"):
            self.assertNotIn(f'"{banned}"', calls[0])


class WrapperTest(unittest.TestCase):
    """Jay's answer 426: one wrapper around the whole run. The first exception anywhere (setup, any check on any
    sample, grace, log write, token read, post) ends the check as FAILED at once: exit 3, its class (never its text)
    in the pane, the log and the alert, at most one post, and no retry of anything. Fake clock: no time passes."""

    SECRET = "SECRET-TEXT /home/x/token"

    def setUp(self):
        self.clock = Clock()
        self.w = World(self.clock)
        self.tmp = Path(tempfile.mkdtemp(prefix="rc-wrap-", dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.steps = self.tmp / "steps.txt"
        self.steps.write_text("Runbook index: docs/runbooks/\n")
        self.token = self.tmp / "token"
        self.token.write_text("tok-value\n")
        self.log = self.tmp / "d" / "releases.jsonl"
        self.posts, self.post_status, self.post_exc, self.token_reads = [], 200, None, 0
        self.counts = {}

    def fake_http(self, port, method, path, headers=None, body=None, timeout=5):
        if method == "POST":
            self.posts.append(json.loads(body)["text"])
            if self.post_exc:
                raise self.post_exc
            return self.post_status, b""
        return self.w.http(method, path, headers, body, timeout)

    def boom_at(self, stage, nth):
        """Raise on the nth call of `stage`; every other call is the healthy world."""
        def hit():
            self.counts[stage] = self.counts.get(stage, 0) + 1
            if self.counts[stage] == nth:
                raise ValueError(self.SECRET)
        return hit

    def run_cli(self, patches=(), faults=()):
        from contextlib import ExitStack, redirect_stderr, redirect_stdout
        import builtins
        import io
        from unittest import mock
        orig_check, real_open = rc.Check, builtins.open
        hits = {s: self.boom_at(s, n) for s, n in faults}

        def http(port, method, path, headers=None, body=None, timeout=5):
            if method == "GET" and path == "/api/health" and "api" in hits:
                hits["api"]()
            if method == "GET" and path == "/" and "ui" in hits:
                hits["ui"]()
            return self.fake_http(port, method, path, headers, body, timeout)

        def unit(t):
            if "daemon" in hits:
                hits["daemon"]()
            return self.w.unit(t)

        def make_check(**kw):
            return orig_check(clock=self.clock, sleep=self.clock.sleep, **kw)

        def counting_open(path, *a, **k):
            if str(path) == str(self.token):
                self.token_reads += 1
            return real_open(path, *a, **k)
        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as st:
            st.enter_context(mock.patch.object(rc, "loopback_http", http))
            st.enter_context(mock.patch.object(rc, "systemctl_show", unit))
            st.enter_context(mock.patch.object(rc, "Check", make_check))
            st.enter_context(mock.patch("builtins.open", counting_open))
            for p in patches:
                st.enter_context(p)
            st.enter_context(redirect_stdout(out))
            st.enter_context(redirect_stderr(err))
            code = rc.main(["--port", "1", "--steps-file", str(self.steps), "--log-file", str(self.log),
                            "--token-file", str(self.token), "--from", "a" * 40, "--to", "b" * 40, "--web", "rel"])
        return code, out.getvalue(), err.getvalue()

    def entries(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def assert_failed(self, code, out, err, cls="ValueError", posts=1, logged=True):
        self.assertEqual(code, 3, out + err)
        self.assertEqual(len(self.posts), posts)
        self.assertIn(f"checker error: {cls}", out)
        everything = out + err + "".join(self.posts) + (self.log.read_text() if self.log.exists() else "")
        self.assertNotIn("SECRET-TEXT", everything)            # the class only, never the text
        self.assertNotIn("/home/x", everything)
        if posts:
            self.assertIn(f"checker error: {cls}", self.posts[0])
            self.assertIn("docs/runbooks/", self.posts[0])
        if logged:
            (entry,) = self.entries()
            self.assertEqual(entry["result"], "failed")
            self.assertIn(f"checker error: {cls}", entry["reason"])

    def test_q426_healthy_run_is_unchanged(self):
        code, out, err = self.run_cli()
        self.assertEqual((code, out.strip(), self.posts), (0, "release check: healthy", []))
        (entry,) = self.entries()
        self.assertEqual((entry["result"], entry["notified"], entry["samples"]), ("healthy", False, 16))

    def test_q426_an_exception_in_each_check_on_the_first_sample_fails_at_once(self):
        for stage in ("api", "ui", "daemon"):
            with self.subTest(stage):
                self.setUp()
                code, out, err = self.run_cli(faults=[(stage, 1)])     # every later sample would be healthy
                self.assert_failed(code, out, err)
                self.assertEqual((self.clock.t, self.clock.slept), (1000.0, []))   # no grace, no further sample

    def test_q426_an_exception_on_a_later_sample_after_good_ones_fails_at_once(self):
        for stage, nth in (("api", 8), ("ui", 12), ("daemon", 15)):   # in the window, and late, just before the last sample
            with self.subTest(stage):
                self.setUp()
                code, out, err = self.run_cli(faults=[(stage, nth)])
                self.assert_failed(code, out, err)
                self.assertLess(self.clock.t, 1000.0 + 150)           # it did not run on to a healthy end

    def test_q426_an_exception_inside_the_grace_period_is_not_forgiven(self):
        code, out, err = self.run_cli(faults=[("api", 2)])             # sample 2 is at 10 s, inside the 30 s grace
        self.assert_failed(code, out, err)
        self.assertEqual(self.clock.t, 1010.0)

    def test_q426_an_exception_in_the_daemon_judgement_fails_at_once(self):
        from unittest import mock
        n = {"i": 0}

        def check_daemon(self_, state):
            n["i"] += 1
            if n["i"] == 3:
                raise ValueError(WrapperTest.SECRET)
            return ""
        code, out, err = self.run_cli([mock.patch.object(rc.Check, "check_daemon", check_daemon)])
        self.assert_failed(code, out, err)

    def test_q426_setup_failure_constructing_the_check_alerts_and_logs(self):
        from unittest import mock
        code, out, err = self.run_cli([mock.patch.object(rc, "Check", side_effect=KeyError(self.SECRET))])
        self.assert_failed(code, out, err, cls="KeyError")

    def test_q426_a_log_write_failure_after_a_healthy_run_is_failed_with_one_alert(self):
        from unittest import mock
        code, out, err = self.run_cli([mock.patch.object(rc, "append_log", side_effect=OSError(self.SECRET))])
        self.assert_failed(code, out, err, cls="OSError", logged=False)
        self.assertNotIn("healthy", out)
        self.assertIn("release log", out + err)

    def test_q426_a_log_write_failure_after_a_failed_run_keeps_one_alert_and_says_so(self):
        from unittest import mock
        self.w.api = (500, b"")
        code, out, err = self.run_cli([mock.patch.object(rc, "append_log", side_effect=OSError(self.SECRET))])
        self.assertEqual((code, len(self.posts)), (3, 1))
        self.assertIn("release log could not be written: OSError", out)
        self.assertNotIn("SECRET-TEXT", out + err + "".join(self.posts))

    def test_q426_token_read_failures_are_one_attempt_named_by_class_and_never_posted(self):
        def missing():
            self.token.unlink()

        def unreadable():
            self.token.unlink()
            self.token.mkdir()

        def not_utf8():
            self.token.write_bytes(b"\xff\xfe\x00bad")
        for label, setup, cls in (("not found", missing, "FileNotFoundError"),
                                  ("unreadable", unreadable, "IsADirectoryError"),
                                  ("non-UTF-8", not_utf8, "UnicodeDecodeError")):
            with self.subTest(label):
                self.setUp()
                self.w.api = (500, b"")
                setup()
                code, out, err = self.run_cli()
                self.assertEqual((code, self.posts, self.token_reads), (3, [], 1))   # one read, no retry loop
                self.assertIn(f"the Messages post failed: {cls}", out)
                (entry,) = self.entries()
                self.assertEqual((entry["result"], entry["notified"], entry["postError"]), ("failed", False, cls))
                self.assertIn("docs/runbooks/", out)
                self.assertEqual(self.clock.slept.count(5), 0)       # no 5 s pause between attempts

    def test_q426_a_post_that_raises_is_one_attempt_named_in_pane_and_log(self):
        self.w.api = (500, b"")
        self.post_exc = RuntimeError(self.SECRET)
        code, out, err = self.run_cli()
        self.assertEqual((code, len(self.posts)), (3, 1))
        self.assertIn("the Messages post failed: RuntimeError", out)
        (entry,) = self.entries()
        self.assertEqual((entry["notified"], entry["postError"]), (False, "RuntimeError"))
        self.assertNotIn("SECRET-TEXT", out + err + self.log.read_text())

    def test_q426_an_ambiguous_post_is_never_repeated(self):
        self.w.api = (500, b"")
        self.post_status = None                                      # timed out after the request left
        code, out, err = self.run_cli()
        self.assertEqual((code, len(self.posts)), (3, 1))
        self.assertIn("not retried", out)
        self.assertFalse(self.entries()[0]["notified"])

    def test_q426_an_unexpected_exception_in_the_http_worker_fails_the_run_by_class(self):
        from unittest import mock
        real = rc.loopback_http
        boom = mock.patch.object(rc, "_tracked_http", side_effect=KeyError(self.SECRET))
        code, out, err = self.run_cli([mock.patch.object(rc, "loopback_http", real), boom])
        # the api probe raised, so the run failed at once; the post goes through the same worker and raised too:
        # one attempt, its class in the pane and the log
        self.assertEqual(code, 3, out + err)
        self.assertIn("checker error: KeyError", out)
        self.assertIn("the Messages post failed: KeyError", out)
        (entry,) = self.entries()
        self.assertEqual((entry["result"], entry["postError"]), ("failed", "KeyError"))
        self.assertIn("checker error: KeyError", entry["reason"])
        self.assertEqual(self.clock.t, 1000.0)
        self.assertNotIn("SECRET-TEXT", out + err + self.log.read_text())

    def test_q426_an_unreadable_steps_file_still_alerts_once_and_exits_3(self):
        for label, setup, cls in (("missing", lambda: self.steps.unlink(), "FileNotFoundError"),
                                  ("a directory", lambda: (self.steps.unlink(), self.steps.mkdir()),
                                   "IsADirectoryError")):
            with self.subTest(label):
                self.setUp()
                setup()
                code, out, err = self.run_cli()
                self.assert_failed(code, out, err, cls=cls)      # one post, the fixed runbook pointer, class only
                self.assertEqual(self.clock.t, 1000.0)           # the check did not run on

    def test_q426_bad_arguments_stay_exit_2(self):
        import io
        from contextlib import redirect_stderr
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            rc.main(["--port", "1"])
        self.assertEqual(cm.exception.code, 2)

    def test_q426_a_refused_post_is_not_retried_either(self):
        self.w.api = (500, b"")
        self.post_status = 0                                         # the old "never sent" status: still one attempt
        code, out, err = self.run_cli()
        self.assertEqual((code, len(self.posts), self.clock.slept.count(5)), (3, 1, 0))


class GoLiveTemplateTest(unittest.TestCase):
    def test_other_projects_still_roll_back_by_their_runbook_unless_it_waits_for_jay(self):
        from ccd import daemon
        text = daemon.GO_LIVE_TEMPLATE.format(project="sv", approved="SV-1")
        self.assertIn("roll back by the runbook right away if one fails", text.replace("\n", " "))
        # only a runbook that says its check alerts and rollback waits for Jay changes that
        self.assertIn("EXCEPT when the runbook says its release check only alerts and rollback waits for Jay", text)
        self.assertIn("never roll back yourself", text)
        self.assertIn("on exit 0 record each ticket pass, on exit 3 record it fail", text.replace("\n", " "))
        self.assertIn("deployed <KEY> --role coordinator", text)


if __name__ == "__main__":
    unittest.main()
