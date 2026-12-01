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

Anything the check itself hits while running (an exception in a check, a token file that is not UTF-8, a failing
post) ends as failed, named "checker error: <class>" with no error text, and is posted and logged like any failure
(Q415). What cannot alert: the process never starting (no python3, a broken file) and go-live stopping before it runs.

Exit: 0 healthy, 3 failed, 2 cannot run, 5 healthy but the release-log line could not be written (no log line =
no pass). Healthy prints one line; otherwise the alert (it links the runbook index; it prints no rollback commands,
Jay decides) goes to stdout and, once, to Jay's Messages as the project lead.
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
NOTIFY_ATTEMPTS, NOTIFY_WINDOW_S = 3, 30
MAX_BODY = 16_000_000
EXIT = {"healthy": 0, "failed": 3}
EXIT_LOG_LOST = 5
NOT_SENT = 0   # loopback_http status: the connection was refused, so the request never left (safe to retry)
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
    return holder.get("r", (None, b""))


def _tracked_http(port, method, path, headers, body, timeout, holder):
    deadline = time.monotonic() + timeout
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    holder["conn"] = conn
    try:
        try:
            conn.connect()
        except OSError:
            return NOT_SENT, b""   # nothing was sent: a POST may be retried without risking a duplicate (CC-063)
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
        status, body = self.http("GET", path, {}, None, b)
        return (None, b"") if status == NOT_SENT else (status, body)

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
        # An exception inside any one check is that check failing, named by class (Q415): never a crash of the run.
        self.health = None
        try:
            api = self.check_api()
        except Exception as e:
            api = error_reason(e)
        if api:
            bad["api"] = api
        if self.left() <= 0:
            return None, ""
        try:
            state = self.unit(self.budget())
            unit_error = ""
        except Exception as e:
            state, unit_error = None, error_reason(e)
        crash = ""
        # An explicit restart resets NRestarts to 0, so any rise is systemd restarting a crashed ccd. The baseline is
        # 0, never the first read: a crash before the first read must not be absorbed (tech review).
        if state and state["restarts"] and state["restarts"] > 0:
            crash = f"ccd crashed and was restarted by systemd (NRestarts {state['restarts']})"
        try:
            daemon = crash or unit_error or self.check_daemon(state)
        except Exception as e:
            daemon = error_reason(e)
        if daemon:
            bad["daemon"] = daemon
        try:
            ui = self.check_ui()
        except Exception as e:
            ui = error_reason(e)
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
    what = "; ".join(f"{c}: {r}" for c, r in bad.items())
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


def notify(post, text, clock=time.monotonic, sleep=time.sleep):
    """Up to 3 attempts within 30 s; True when Messages took it. When ccd is down this is False and the pane is
    the only place Jay sees it (Jay chose that, Q208). `post` returns True (stored), False (never sent: safe to
    retry) or None (maybe stored, e.g. a timeout after the request left): None is never retried, because each POST
    makes a new message and a retry could show Jay the alert twice (Codex r3)."""
    end = clock() + NOTIFY_WINDOW_S
    for i in range(NOTIFY_ATTEMPTS):
        r = post(text)
        if r is True:
            return True
        if r is None:
            return False
        if i < NOTIFY_ATTEMPTS - 1:
            if clock() + 5 >= end:
                break
            sleep(5)
    return False


def make_post(port, token_file, conv, http):
    def post(text):
        try:
            with open(token_file) as f:
                token = f.read().strip()
        except (OSError, ValueError):   # ValueError: a token file that is not UTF-8; nothing was sent
            return False
        headers = {"Host": f"127.0.0.1:{port}", "X-CCD-Token": token, "X-CCD-Actor": f"agent:lead-{conv}",
                   "Content-Type": "application/json"}
        status, _ = http("POST", f"/api/chat/{conv}/messages", headers, json.dumps({"text": text}).encode(),
                         REQ_BUDGET_S)
        if status == NOT_SENT:
            return False
        if status is not None and 200 <= status < 300:
            return True
        return None   # timed out or got an error after the request left: it may be stored
    return post


def main(argv=None):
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
    a = p.parse_args(argv)
    try:
        with open(a.steps_file, encoding="utf-8", errors="replace") as f:
            steps = f.read()
    except OSError as e:
        print(f"release check cannot run: {e.strerror}", file=sys.stderr)
        return 2
    try:
        return run_release_check(a, steps)
    except Exception as e:
        # Last resort (Q415): nothing the check hits may end as a stray exit code. Healthy is never claimed here.
        print(f"Release check FAILED: {error_reason(e)}. The result may not have been logged or posted. "
              "No rollback was done.", file=sys.stderr)
        return EXIT["failed"]


def run_release_check(a, steps):
    http = lambda m, path, h, b, t: loopback_http(a.port, m, path, h, b, t)  # noqa: E731
    chk = Check(http=http, unit=lambda t: systemctl_show(t), old_pid=a.old_pid or None,
                grace=a.grace, window=a.window, interval=a.interval, slack=a.slack)
    try:
        result, bad = chk.run()
    except Exception as e:
        result, bad = "failed", {"checker": error_reason(e)}
    if a.restart_failed:
        # A restart that failed is a failed release however the samples came out, and it joins whatever they found
        # (CC-063, Codex r4).
        result, bad = "failed", {**bad, "daemon": "systemctl restart ccd failed during go-live"
                                 + (f"; {bad['daemon']}" if "daemon" in bad else "")}
    notified = False
    text = ""
    if result != "healthy":
        try:
            text = alert_text(bad, a.web or a.to_sha[:7], a.to_sha, a.from_sha, steps)
            notified = notify(make_post(a.port, a.token_file, a.conversation, http), text)
        except Exception as e:
            # An exception in the post itself: one attempt only, no retry loop, the pane text and the log still follow.
            notified = False
            text = text or (f"Release check FAILED: {a.web or a.to_sha[:7]} {error_reason(e)}.\n" + steps.strip())
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "from": a.from_sha, "to": a.to_sha, "web": a.web,
             "prevWeb": a.prev_web, "result": result, "check": ",".join(bad),
             "reason": cut("; ".join(bad.values())), "samples": chk.samples, "notified": notified}
    logged = True
    try:
        append_log(a.log_file, entry)
    except Exception as e:
        logged = False
        print(f"release check: could not write the release log: {getattr(e, 'strerror', None) or type(e).__name__}",
              file=sys.stderr)
    if result == "healthy":
        print("release check: healthy" + ("" if logged else " but NOT logged: do not record deployed as pass"))
        return EXIT["healthy"] if logged else EXIT_LOG_LOST
    print(text)
    if not notified:
        print("(not confirmed in Messages: it was not sent, or may have been sent once without a reply; it is not "
              "retried, to avoid a duplicate)")
    return EXIT[result]


if __name__ == "__main__":
    sys.exit(main())
