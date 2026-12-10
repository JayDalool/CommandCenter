"""Release check (CC-063): after scripts/go-live.sh restarts ccd, watch the new release for about 3 minutes and ALERT.

    python3 -I server/ccd/release_check.py --port 7777 --steps-file F --log-file releases.jsonl --token-file F
        --from SHA --to SHA --web NAME --prev-web NAME [--old-pid N] [--restart-failed]

Three checks only (Jay's shrink, Q296): the API answers healthy, ccd is the new process and running, and the page
loads (GET / is a complete HTML page). Anything that is not clearly healthy is failed and alerts: there is no
"unclear" result.

It changes nothing. Its only subprocess is `systemctl --user show ccd`; it never deploys, restarts, stops, rolls
back, switches git or web/current, runs pip or npm, or writes tasks.db. A wrong verdict costs one false or missed
alert, never a broken release (Jay's choice after #144 failed two Codex rounds on automatic rollback, Q197).

Run as a file, not as a module: it imports no ccd code, so a half-switched checkout cannot break the check itself.

One wrapper around the whole run (Jay's answer 426): the first exception anywhere (setup, any check, the log write,
the token read, the post) ends the check as failed at once, named "checker error: <class>" (the class only, never the
text, which can carry a path or a token) in the pane, the log and the alert. Nothing is retried, so one post at most:
an ambiguous POST is never repeated. What cannot alert: the process never starting (no python3, a broken file),
go-live stopping before it runs, a kill signal or the Bash timeout, and an unusable pane, log or post (the pane line
then says which, by class).

Exit: 0 healthy, 3 failed (an unreadable steps file included), 2 bad command-line arguments. Healthy prints one line; otherwise the alert (it links the
runbook index; it prints no rollback commands, Jay decides) goes to stdout and, once, to Jay's Messages as the
project lead. A healthy run whose log line cannot be written is failed too: no log line = no pass.
"""
import argparse
import http.client
import json
import os
import subprocess
import sys
import threading
import time

GRACE_S, WINDOW_S, INTERVAL_S, SLACK_S = 30, 120, 10, 30   # hard deadline = grace + window + slack
REQ_BUDGET_S = 5
STREAK_TO_FAIL = 2      # one bad sample never fails a release alone
REASON_MAX = 200
MAX_BODY = 16_000_000
EXIT_HEALTHY, EXIT_FAILED, EXIT_CANNOT_RUN = 0, 3, 2
CHECKS = ("api", "daemon", "ui")
PREV_NONE = "No previous release is recorded for this deploy, so there is nothing recorded to go back to."


def loopback_http(port, method, path, headers=None, body=None, timeout=REQ_BUDGET_S):
    """(status, bytes), or (None, b"") when nothing complete arrived within `timeout` seconds in total.

    Plain http.client to 127.0.0.1: no proxy from the environment and no redirects, so the ccd token can only ever
    reach loopback. The budget covers connect, headers AND body: http.client's own timeout is per recv, so a server
    trickling header bytes would stretch it (Codex r2 on #144). getresponse() cannot be interrupted from inside, so
    a timer closes the socket at the deadline, which makes the blocked recv return at once."""
    holder = {}
    done = threading.Event()

    def work():
        try:
            holder["r"] = _tracked_http(port, method, path, headers, body, timeout, holder)
        except Exception as e:
            holder["exc"] = e   # re-raised by the caller so the wrapper names its class (Q426), never printed here
        finally:
            done.set()
    t = threading.Thread(target=work, daemon=True)
    t.start()
    if not done.wait(timeout):
        conn = holder.get("conn")
        try:
            if conn is not None and conn.sock is not None:
                conn.sock.close()
        except OSError:
            pass
        return None, b""   # no extra wait: the closed socket frees the thread on its own, and the caller's deadline is hard
    if "exc" in holder:
        raise holder["exc"]   # an expected OSError/HTTPException never gets here: _tracked_http turns those into no answer
    return holder["r"]


def _tracked_http(port, method, path, headers, body, timeout, holder):
    deadline = time.monotonic() + timeout
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    holder["conn"] = conn
    try:
        conn.connect()
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = b""
        while True:
            if time.monotonic() > deadline:
                return None, b""
            chunk = resp.read1(65536)
            if not chunk:
                # EOF with bytes still owed under Content-Length is a half-sent page, not a short page (Codex r4).
                if resp.length:
                    return None, b""
                return resp.status, data
            data += chunk
            if len(data) > MAX_BODY:
                return None, b""
    except (OSError, http.client.HTTPException, ValueError):
        return None, b""
    finally:
        conn.close()


def systemctl_show(timeout=REQ_BUDGET_S):
    """{ActiveState, MainPID, NRestarts} from the one subprocess this check runs; None when it cannot answer.
    `timeout` is the time left to the hard deadline, with no floor: a floor let a probe overrun it (Codex r4)."""
    if timeout <= 0:
        return None
    try:
        r = subprocess.run(["systemctl", "--user", "show", "ccd", "-p", "ActiveState", "-p", "MainPID",
                            "-p", "NRestarts"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    kv = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)

    def num(k):
        try:
            return int(kv.get(k, ""))
        except ValueError:
            return None
    return {"active": kv.get("ActiveState", ""), "pid": num("MainPID"), "restarts": num("NRestarts")}


def error_reason(e):
    """The class only, never the text: an exception message can carry a path, a header or a token (CC-063)."""
    return f"checker error: {type(e).__name__}"


def cut(text, n=REASON_MAX):
    return " ".join(str(text).split())[:n]


class Check:
    """One watch. Every outside effect is a parameter, so tests run it on a fake clock with no sleeping."""

    def __init__(self, *, http, unit, old_pid=None, clock=time.monotonic, sleep=time.sleep,
                 grace=GRACE_S, window=WINDOW_S, interval=INTERVAL_S, slack=SLACK_S):
        self.http, self.unit = http, unit
        self.old_pid = old_pid
        self.clock, self.sleep = clock, sleep
        self.grace, self.window, self.interval = grace, window, interval
        self.start = clock()
        self.deadline = self.start + grace + window + slack   # monotonic: a wall-clock jump cannot stretch it
        self.samples = 0
        self.streak = dict.fromkeys(CHECKS, 0)
        self.ok_streak = 0
        self.last = {}
        self.watched_pid = None
        self.pid_changed = ""
        self.health = None

    def left(self):
        return self.deadline - self.clock()

    def budget(self):
        return min(REQ_BUDGET_S, self.left())

    def get(self, path):
        """(status, body); (None, b"") without asking when the hard deadline has passed: no probe may start late or
        run past it (Codex r3: a sample starting at 8 s with a 9 s deadline returned healthy at 13 s)."""
        b = self.budget()
        if b <= 0:
            return None, b""
        return self.http("GET", path, {}, None, b)

    # ---- the three checks; each returns a reason string, or "" when it is fine ----
    def check_api(self):
        status, body = self.get("/api/health")
        self.health = None
        if status != 200:
            return "GET /api/health gave " + ("no answer" if status is None else f"HTTP {status}")
        try:
            h = json.loads(body)
        except ValueError:
            return "/api/health did not return JSON"
        if not isinstance(h, dict):
            return "/api/health did not return a JSON object"
        self.health = h
        return ""

    def check_daemon(self, state):
        if state is None:
            return "systemctl could not report the ccd unit"
        if state["active"] != "active":
            return f"the ccd unit is {state['active'] or 'unknown'}, not active"
        # A missing or unparsable NRestarts must not read as "no crash": healthy needs the counter proven to be 0
        # (CC-063 c1, c6).
        if not isinstance(state["restarts"], int) or state["restarts"] < 0:
            return "systemctl reports no valid NRestarts for the ccd unit"
        pid = state["pid"]
        # None == None must never pass: a unit with no MainPID and a health document with no pid is not a verified
        # process (Codex r3).
        if not isinstance(pid, int) or pid <= 0:
            return "systemctl reports no MainPID for the ccd unit"
        if self.old_pid and pid == self.old_pid:
            return f"ccd is still the pre-restart process (pid {pid})"
        h = self.health
        if h is not None:
            hp = h.get("pid")
            if not isinstance(hp, int) or isinstance(hp, bool) or hp <= 0:
                return "/api/health reports no pid, so it cannot be tied to the unit's process"
            if hp != pid:
                return f"/api/health pid {hp} is not the unit's MainPID {pid}"
        return ""

    def check_ui(self):
        """GET / must be a complete HTML page. Not compared byte for byte with the build (Jay's shrink, Q296)."""
        status, body = self.get("/")
        if status is None:
            return "GET / gave no answer"
        if status != 200:
            return f"GET / gave HTTP {status}"
        text = body.decode("utf-8", "replace").lstrip("\ufeff \t\r\n")
        while text.startswith("<!--") and "-->" in text:      # a leading comment is still an HTML page
            text = text[text.index("-->") + 3:].lstrip()
        low = text.lower()
        if not low:
            return "GET / returned an empty page"
        if not (low.startswith("<!doctype html") or low.startswith("<html")) or not low.rstrip().endswith("</html>"):
            return "GET / did not return a complete HTML page"
        return ""

    def sample(self):
        """One pass over the three checks -> ({check: reason}, crashed_reason), or (None, "") when the hard deadline
        cut it short: a half-finished sample is never a verdict."""
        self.samples += 1
        bad = {}
        # No try here: an exception in any check ends the whole run as failed in run_release_check (Q426).
        self.health = None
        api = self.check_api()
        if api:
            bad["api"] = api
        if self.left() <= 0:
            return None, ""
        state = self.unit(self.budget())
        crash = ""
        # An explicit restart resets NRestarts to 0, so any rise is systemd restarting a crashed ccd. The baseline is
        # 0, never the first read: a crash before the first read must not be absorbed (tech review).
        if state and state["restarts"] and state["restarts"] > 0:
            crash = f"ccd crashed and was restarted by systemd (NRestarts {state['restarts']})"
        daemon = crash or self.check_daemon(state)
        if daemon:
            bad["daemon"] = daemon
        ui = self.check_ui()
        if ui:
            bad["ui"] = ui
        if self.left() <= 0:
            return None, ""
        if state and isinstance(state["pid"], int) and state["pid"] > 0:
            if self.watched_pid and state["pid"] != self.watched_pid:
                self.pid_changed = f"ccd's process changed during the check (pid {self.watched_pid} to {state['pid']})"
            self.watched_pid = state["pid"]
        return bad, crash

    def run(self):
        """-> ("healthy" | "failed", {check: reason}). Ends by the hard deadline on every path; not clearly healthy
        by then is failed."""
        while True:
            if self.left() <= 0:
                return "failed", self.last or {"release": "no steady healthy result before the deadline"}
            bad, crash = self.sample()
            if bad is None:
                continue   # loops to the deadline branch above
            elapsed = self.clock() - self.start
            counting = elapsed >= self.grace      # bad samples in the grace period do not count
            for c in CHECKS:
                self.streak[c] = self.streak[c] + 1 if (c in bad and counting) else 0
            self.last = bad
            self.ok_streak = 0 if bad else self.ok_streak + 1
            if crash:
                # A confirmed crash outranks a changed process, and keeps every failure of this sample (Codex r3, r4).
                return "failed", {**bad, "daemon": crash}
            if self.pid_changed:
                # Samples each matching "their" MainPID must not add up to a healthy run across two processes.
                return "failed", {**bad, "daemon": self.pid_changed}
            failed = {c: bad[c] for c in CHECKS if c in bad and self.streak[c] >= STREAK_TO_FAIL}
            if failed:
                return "failed", failed
            # Two clean samples in a row, like two bad ones to fail: alternating samples never settle (CC-063).
            if elapsed >= self.grace + self.window and self.ok_streak >= STREAK_TO_FAIL:
                return "healthy", {}
            if self.left() <= 0:
                continue
            self.sleep(max(0, min(self.interval, self.left())))


# ---- alert, log, notify ----
def alert_text(bad, to, to_sha, from_sha, steps):
    """`steps` is a pointer to the runbook index, never commands: the check cannot know a safe rollback (an old
    release against a newer database, a step that fails half-way), so Jay decides from the runbooks (CC-063)."""
    what = "; ".join(r if c == "checker" else f"{c}: {r}" for c, r in bad.items())   # the checker reason names itself
    text = (f"Release check FAILED: {to} ({to_sha[:7]}) failed {', '.join(bad)}: {cut(what, 600)}. "
            "This check changed nothing; whatever is running now is untouched.\n")
    if not from_sha:
        text += PREV_NONE + "\n"
    return text + steps.strip()


def append_log(path, entry):
    """One O_APPEND write: two writers cannot interleave inside a line."""
    data = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        # os.write may write less than asked; a short line is a lost record, so write until done or raise.
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError("short write to the release log")
            view = view[n:]
    finally:
        os.close(fd)


def post_alert(port, token_file, conv, http, text):
    """ONE attempt, no retry: each POST makes a new message, and a timeout after the request left may have stored it
    (Codex r3), so even a refused connection is not repeated (Q426). True only when Messages answered 2xx. A token
    that cannot be read or decoded raises, and the wrapper names its class."""
    with open(token_file, encoding="utf-8") as f:
        token = f.read().strip()
    headers = {"Host": f"127.0.0.1:{port}", "X-CCD-Token": token, "X-CCD-Actor": f"agent:lead-{conv}",
               "Content-Type": "application/json"}
    status, _ = http("POST", f"/api/chat/{conv}/messages", headers, json.dumps({"text": text}).encode(), REQ_BUDGET_S)
    return status is not None and 200 <= status < 300


def parse_args(argv):
    p = argparse.ArgumentParser(prog="release_check")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--steps-file", required=True, help="the runbook-index pointer go-live wrote; shown in the alert")
    p.add_argument("--log-file", required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--conversation", default="commandcenter")
    p.add_argument("--from", dest="from_sha", default="")
    p.add_argument("--to", dest="to_sha", required=True)
    p.add_argument("--web", default="")
    p.add_argument("--prev-web", default="")
    p.add_argument("--old-pid", type=int, default=0)
    p.add_argument("--restart-failed", action="store_true",
                   help="go-live's systemctl restart failed: the release is then failed, whatever the samples say")
    # Test-only timings; go-live never passes them.
    for name, default in (("grace", GRACE_S), ("window", WINDOW_S), ("interval", INTERVAL_S), ("slack", SLACK_S)):
        p.add_argument(f"--{name}", type=float, default=default, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    try:
        with open(a.steps_file, encoding="utf-8", errors="replace") as f:
            steps = f.read()
    except Exception as e:
        # No steps text, but the run is not lost: a fixed pointer, a failed verdict naming the class, and the same
        # one-alert path (Q426). Only bad arguments, before any output exists, stay exit 2.
        steps, setup_error = "Runbook index: docs/runbooks/", type(e).__name__
    else:
        setup_error = ""
    return run_release_check(a, steps, setup_error)


def run_release_check(a, steps, setup_error=""):
    """The wrapper (Q426): the first exception in setup, sampling, grace, verdict, log write, token read or post
    ends the check as failed. Order: verdict, then (healthy) the log line, or (failed) the one post, then the log
    line. Each step is tried once; a failure in a later step never repeats or undoes an earlier one."""
    http = lambda m, path, h, b, t: loopback_http(a.port, m, path, h, b, t)  # noqa: E731
    chk = None
    try:
        if setup_error:   # the steps file could not be read: failed at once, no sampling
            result, bad = "failed", {"checker": f"checker error: {setup_error}"}
        else:
            chk = Check(http=http, unit=lambda t: systemctl_show(t), old_pid=a.old_pid or None,
                        grace=a.grace, window=a.window, interval=a.interval, slack=a.slack)
            result, bad = chk.run()
    except Exception as e:
        result, bad = "failed", {"checker": error_reason(e)}
    if a.restart_failed:
        # A restart that failed is a failed release however the samples came out, and it joins whatever they found
        # (CC-063, Codex r4).
        result, bad = "failed", {**bad, "daemon": "systemctl restart ccd failed during go-live"
                                 + (f"; {bad['daemon']}" if "daemon" in bad else "")}
    notified, post_err, log_err = False, "", ""

    def write_log():
        entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "from": a.from_sha, "to": a.to_sha,
                 "web": a.web, "prevWeb": a.prev_web, "result": result, "check": ",".join(bad),
                 "reason": cut("; ".join(bad.values())), "samples": chk.samples if chk else 0, "notified": notified}
        if post_err:
            entry["postError"] = post_err
        append_log(a.log_file, entry)
    if result == "healthy":
        try:
            write_log()
        except Exception as e:
            result, bad, log_err = "failed", {"checker": error_reason(e)}, type(e).__name__
        else:
            print("release check: healthy")
            return EXIT_HEALTHY
    text = ""
    try:
        text = alert_text(bad, a.web or a.to_sha[:7], a.to_sha, a.from_sha, steps)
        notified = post_alert(a.port, a.token_file, a.conversation, http, text)
    except Exception as e:
        post_err = type(e).__name__
    if not log_err:
        try:
            write_log()
        except Exception as e:
            log_err = type(e).__name__
    print(text or f"Release check FAILED: {a.web or a.to_sha[:7]}: {'; '.join(bad.values())}\n{steps.strip()}")
    if post_err:
        print(f"release check: the Messages post failed: {post_err}; it is not retried")
    elif not notified:
        print("(not confirmed in Messages: it was not sent, or may have been sent once without a reply; it is not "
              "retried, to avoid a duplicate)")
    if log_err:
        print(f"release check: the release log could not be written: {log_err}")
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
