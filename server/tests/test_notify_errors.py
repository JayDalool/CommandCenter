"""CC-106: Slack and Socket Mode failures are written as a fixed class, never as the error's own text.

Every value below is made up. Each leak test first checks that the expected clean line IS recorded (so a test that
captured nothing cannot pass) and then that none of the markers is in any sink: the status, GET /api/notify, every
stored event and every log record formatted with its traceback."""
import ast
import asyncio
import contextlib
import email.message
import gc
import http.client
import io
import json
import logging
import os
import pathlib
import socket
import tempfile
import threading
import time
import traceback
import types
import unittest
import urllib.error
import warnings
from unittest import mock

from ccd import notify, security
from ccd.daemon import Daemon
from ccd.store import Store

from .helpers import cfg
from .test_notify import JAY, FakeSlack, make, run

MARK = "zq7431"
URL = f"wss://wss-primary.invalid/link/?ticket={MARK}-ticket&app_id=A0{MARK}"
# Real-shaped values, built at run time so no scanner meets a literal one.
BOT = "xoxb-" + "1234567890" + "-" + "abcdefghijklmnop" + MARK
APP = "xapp-1-A0" + MARK.upper() + "-1234567890-" + "ab" * 8
MARKS = (MARK, MARK.upper(), "ticket=", "wss://", "xoxb-", "xapp-", "example.invalid", "742 Evergreen")
WORDS = f"{MARK} ask 742 Evergreen Terrace and mail jay.{MARK}@example.invalid with {BOT} {APP}"


class Resp:
    def __init__(self, body, headers=None):
        self.body, self.headers = body, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()


class Wire:
    """A fake urllib opener for the REAL SlackWeb (FakeSlack would bypass the code under test). `answers` maps the
    last part of the URL (the method) to a body, a list of them (one per call), a callable or an exception."""

    def __init__(self, **answers):
        self.answers, self.sent = answers, []

    def __call__(self, req, timeout=None):
        self.sent.append(req)
        v = self.answers.get(req.full_url.rsplit("/", 1)[-1], {"ok": True, "ts": "1.0"})
        if isinstance(v, list):
            v = v.pop(0)
        if callable(v) and not isinstance(v, BaseException):
            v = v(req)
        if isinstance(v, BaseException):
            raise v
        return v if isinstance(v, Resp) else Resp(v)


CHANNELS = {"ok": True, "channels": [{"name": k, "id": "C" + k} for k in ("cto", "commandcenter", "samvision", "gyst", "mfe")]}


def web(**answers):
    answers.setdefault("conversations.list", CHANNELS)
    wire = Wire(**answers)
    return notify.SlackWeb("xoxb-test", "xapp-test", opener=wire), wire


class Logs:
    """Every log record, formatted with its traceback, from the loggers a Slack failure could reach. The 'ccd'
    logger does not propagate (tests/__init__.py), so the handler is on it, not on the root."""
    NAMES = ("ccd", "uvicorn.error", "websockets.client", "asyncio")

    def __init__(self):
        self.lines, self.records = [], []
        self.err = io.StringIO()
        self._stderr = contextlib.redirect_stderr(self.err)
        fmt = logging.Formatter()
        outer = self

        class H(logging.Handler):
            def emit(self, record):
                outer.records.append(record)
                outer.lines.append(fmt.format(record))
        self.handler = H(level=logging.DEBUG)

    def __enter__(self):
        self._stderr.__enter__()
        # A fake HTTPError of an earlier test is closed by the garbage collector and Python then WARNS about it on
        # stderr with its text; that is the test's own artefact, not something ccd wrote.
        self._warn = warnings.catch_warnings()
        self._warn.__enter__()
        warnings.simplefilter("ignore", ResourceWarning)
        self.saved = {}
        for name in self.NAMES:
            lg = logging.getLogger(name)
            self.saved[name] = lg.level
            lg.addHandler(self.handler)
            lg.setLevel(logging.INFO)
        return self

    def __exit__(self, *a):
        for name in self.NAMES:
            lg = logging.getLogger(name)
            lg.removeHandler(self.handler)
            lg.setLevel(self.saved[name])
        self._warn.__exit__(*a)
        self._stderr.__exit__(*a)

    def text(self):
        """Every record with its traceback, and whatever reached stderr (the standard library's last-resort handler)."""
        return "\n".join(self.lines + [self.err.getvalue()])


def real_store(n, d):
    """Events through a real Store, as the daemon writes them, instead of FakeDaemon's list."""
    d.events = []

    def _event(source, kind, text="", **kw):
        d.events.append((kind, text, kw))
        return d.store.append(source, kind, text, **kw)
    d._event = _event


def sinks(n, d, logs, extra=""):
    return "\n".join([json.dumps(n.status, default=str), json.dumps(n.public(), default=str),
                      json.dumps(d.store.recent(500), default=str), logs.text(), extra])


class Base(unittest.TestCase):
    def setUp(self):
        self.n, self.d, self.slack, _ = make(settings={"slack": True})
        real_store(self.n, self.d)

    def assertClean(self, logs, extra=""):
        blob = sinks(self.n, self.d, logs, extra)
        for m in MARKS:
            self.assertNotIn(m, blob)

    def assertRecorded(self, logs, line, what=None):
        """The clean line IS in each sink: a vacuous capture cannot pass."""
        self.assertEqual(self.n.status["lastError"], line)
        failed = [e for e in self.d.store.recent(500) if e["kind"] == "notify.failed"]
        self.assertTrue(failed, "no notify.failed event was stored")
        self.assertEqual(failed[0]["data"]["error"], line.split(": ", 1)[1])
        self.assertTrue(any(line.split(": ", 1)[1] in x and "notify failed" in x for x in logs.lines), logs.text())


def ws_errors():
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidProxy, InvalidStatus, InvalidURI, SecurityError
    from websockets.http11 import Response
    return [
        (InvalidURI(URL, f"{WORDS} is not a valid WebSocket URI"), "InvalidURI"),
        (SecurityError(f"cannot follow a redirect to {URL}"), "SecurityError"),
        (InvalidStatus(Response(403, f"Forbidden {WORDS}", Headers(), body=URL.encode())), "InvalidStatus 403"),
        (InvalidProxy(URL, WORDS), "InvalidProxy"),
        (UnicodeEncodeError("ascii", WORDS + "é", 0, 1, WORDS), "UnicodeEncodeError"),
    ]


class Sites1to4(Base):
    """repr(e) went straight into the status, API, events and log: tick, events, the socket and the reply guard."""

    def test_the_tick_records_only_the_class(self):
        for err, line in ws_errors():
            with self.subTest(line), Logs() as logs:
                async def boom():
                    raise err
                self.n.check_needs = boom
                run(self.n.tick())
                self.assertRecorded(logs, f"notify tick: {line}")
                self.assertClean(logs)

    def test_the_event_loop_records_only_the_class_and_goes_on(self):
        for err, line in ws_errors():
            with self.subTest(line), Logs() as logs:
                q = asyncio.Queue()
                q.put_nowait({"kind": "x"})
                self.d.subscribe, self.d.unsubscribe = (lambda: q), (lambda q: None)

                async def boom(ev):
                    self.d._stopping = True
                    raise err
                self.n.on_event = boom
                run(self.n.event_loop())
                self.d._stopping = False
                self.assertRecorded(logs, f"notify event: {line}")
                self.assertClean(logs)

    def _socket(self, err, where):
        async def fake_sleep(s):
            return None

        class WS:
            async def __aenter__(s):
                return s

            async def __aexit__(s, *a):
                return False

            def __aiter__(s):
                async def gen():
                    if where == "recv":
                        raise err
                    yield json.dumps({"type": "events_api", "payload": {"event": {}}})
                return gen()

            async def send(s, raw):
                return None

        calls = []

        def connect(url, **kw):
            calls.append(kw)
            self.d._stopping = True
            if where == "connect":
                raise err
            return WS()
        if where == "guard":
            async def bad(payload):
                raise err
            self.n.on_slack = bad
        with mock.patch.object(notify.asyncio, "sleep", fake_sleep):
            run(self.n.socket_loop(connect=connect))
        self.d._stopping = False
        return calls

    def test_the_socket_records_only_the_class_at_connect_recv_and_the_reply_guard(self):
        for where, what in (("connect", "slack socket"), ("recv", "slack socket"), ("guard", "slack reply")):
            for err, line in ws_errors():
                with self.subTest(where=where, line=line), Logs() as logs:
                    self._socket(err, where)
                    self.assertRecorded(logs, f"{what}: {line}")
                    self.assertClean(logs)
        # The reply guard leaves the loop up, but this fake socket has now closed.
        self.assertEqual(self.n.public()["status"]["socket"], "reconnecting")


class Site5Files(Base):
    """upload_files called _fail(…, e) for ANY exception and used str(e): a signed upload path, a server file path."""

    def _upload(self, w, lead=None):
        self.n._slack = w
        self.n._lead_file = lead or (lambda fid, conv: b"# report\n")
        run(self.n.upload_files("CCC", "9.0", [{"id": 1, "name": "report.md", "size": 9}], "commandcenter"))

    def test_an_error_while_reading_or_uploading_a_file_records_only_the_class(self):
        from http.client import InvalidURL
        cases = [
            ("InvalidURL", lambda fid, conv: (_ for _ in ()).throw(InvalidURL(f"nonnumeric port: {URL}")), {}),
            ("FileNotFoundError 2",
             lambda fid, conv: (_ for _ in ()).throw(FileNotFoundError(2, "No such file", f"/srv/data/{MARK}/f.md")), {}),
            ("slack file: files.getUploadURLExternal: no Slack upload URL", None,
             {"files.getUploadURLExternal": {"ok": True, "upload_url": f"https://files.example.com/{MARK}?ticket={MARK}",
                                             "file_id": "F1"}}),
        ]
        for line, lead, answers in cases:
            with self.subTest(line), Logs() as logs:
                w, wire = web(**answers)
                self._upload(w, lead)
                want = line if line.startswith("slack file") else f"slack file: {line}"
                self.assertRecorded(logs, want)
                # What left for Slack is in the real Wire: self.slack is not used here, so its posts proved nothing.
                said = [json.loads(r.data)["text"] for r in wire.sent if r.full_url.endswith("/chat.postMessage")]
                self.assertEqual(len(said), 1, wire.sent)
                self.assertIn("the upload to Slack failed", said[0])
                self.assertIn("report.md", said[0])
                self.assertClean(logs, "\n".join(r.data.decode() for r in wire.sent if r.data))

    def test_a_secret_file_and_a_missing_scope_still_give_their_own_reason_in_the_thread(self):
        w, wire = web()
        self._upload(w, lambda fid, conv: (_ for _ in ()).throw(notify.SlackError(notify.SECRET_FILE)))
        self.assertIn("holds a password", wire.sent[-1].data.decode())
        # the reason comes from ccd's own line, never from the exception's words
        w, wire = web()
        self._upload(w, lambda fid, conv: (_ for _ in ()).throw(RuntimeError(f"missing_scope {notify.SECRET_FILE}")))
        self.assertIn("the upload to Slack failed", json.loads(wire.sent[-1].data)["text"])
        for code in ("missing_scope", "not_allowed_token_type"):
            w, wire = web(**{"files.getUploadURLExternal": {"ok": False, "error": code}})
            self._upload(w)
            self.assertIn("has not granted the bot files:write", json.loads(wire.sent[-1].data)["text"])


class AnswerReplyPaths(Base):
    """#175 answers a question from anywhere in Slack: the DM's id is looked up after a restart, and the reply of
    answer_named / _record is posted back. Each runs through the real SlackWeb and Wire, and the assertion is on what
    went out on the wire (Codex round 2)."""

    def setUp(self):
        super().setUp()

        class Tasks:
            def get(self, key):
                return {"key": key, "title": "A ticket"}
        self.d.tasks = Tasks()
        self.d.questions["CC-104"] = [{"id": 305, "text": "Who starts the check?", "kind": "choice", "answer": None,
                                       "recommended": 0, "why": None, "options": ["You", "Hold", "Wait"]}]
        self.d.needs_list = [{"project": "commandcenter", "ref": "CC-104", "kind": "questions", "gate": None,
                              "text": "Questions"}]

    def _say(self, text, w):
        self.n._slack = w
        ev = {"type": "message", "user": JAY, "text": text, "channel": "DJAY",
              "ts": f"99.{len(self.n.seen_events)}"}          # a new ts each time: a repeated event is dropped
        return run(self.n.on_slack({"event": ev}))

    @staticmethod
    def _posts(wire):
        return [json.loads(r.data)["text"] for r in wire.sent if r.full_url.endswith("/chat.postMessage")]

    def test_a_failure_recording_an_answer_says_a_fixed_class_line_in_jays_reply(self):
        class Rich(Exception):
            message = f"{WORDS} {URL}"
        for exc in (RuntimeError(WORDS), Rich(WORDS), OSError(13, WORDS, f"/srv/{MARK}/x"), ValueError(URL)):
            with self.subTest(type(exc).__name__), Logs() as logs:
                async def boom(*a, **k):
                    raise exc
                self.d.task_answers = boom
                self.n._dm = None                    # after a restart: the DM id comes from Slack first
                w, wire = web(**{"conversations.open": {"ok": True, "channel": {"id": "DJAY"}}})
                r = self._say("305 1", w)
                self.assertEqual(r["did"], "answer_failed")
                posted = self._posts(wire)
                self.assertEqual(len(posted), 1, wire.sent)
                self.assertIn("Could not record that: " + notify.error_line(exc) + ".", posted[0])
                self.assertIn("305", posted[0])      # the rest of the reply stays
                self.assertClean(logs, "\n".join(r.data.decode() for r in wire.sent if r.data))

    def test_a_failed_dm_lookup_after_a_restart_records_only_the_fixed_line(self):
        for answer, line in (({"ok": False, "error": f"bad {WORDS}"}, "slack dm: conversations.open: unknown error"),
                             (urllib.error.URLError(f"{WORDS} {URL}"), "slack dm: conversations.open: URLError"),
                             ({"ok": True, "channel": {"id": f"{MARK} words"}},
                              "slack dm: conversations.open: unexpected answer")):
            with self.subTest(line), Logs() as logs:
                self.n._dm = None
                w, wire = web(**{"conversations.open": answer})
                self._say("305 1", w)
                self.assertRecorded(logs, line)
                self.assertClean(logs, "\n".join(r.data.decode() for r in wire.sent if r.data))

    def test_a_failed_reply_post_records_only_the_fixed_line(self):
        async def ok(*a, **k):
            return {"complete": True, "delivered": True}
        self.d.task_answers = ok
        self.n._dm = "DJAY"
        with Logs() as logs:
            w, wire = web(**{"chat.postMessage": {"ok": False, "error": f"bad {WORDS}"}})
            self._say("305 1", w)
            self.assertRecorded(logs, "slack reply: chat.postMessage: unknown error")
            self.assertClean(logs, "\n".join(r.data.decode() for r in wire.sent if r.data))


class Site6SlackCodes(Base):
    def test_a_slack_error_is_shown_only_when_it_is_a_known_code(self):
        bad = ["bad " + URL, "x" * 5000, 5, ["a"], "deadbeef" * 3, "wordsonly", "invalid_auth\n", "a" * 61, {"u": URL},
               "Invalid_Auth", "invalid_auth "]
        for value in bad:
            with self.subTest(str(value)[:20]):
                w, _ = web(**{"chat.postMessage": {"ok": False, "error": value}})
                with self.assertRaises(notify.SlackError) as c:
                    w.post("CCC", "hi")
                self.assertEqual(str(c.exception), "chat.postMessage: unknown error")
        for code in ("invalid_auth", "missing_scope", "not_in_channel", "not_allowed_token_type"):
            w, _ = web(**{"chat.postMessage": {"ok": False, "error": code}})
            with self.assertRaises(notify.SlackError) as c:
                w.post("CCC", "hi")
            self.assertEqual(str(c.exception), f"chat.postMessage: {code}")
        w, _ = web(**{"chat.postMessage": {"ok": False}})
        with self.assertRaises(notify.SlackError) as c:
            w.post("CCC", "hi")
        self.assertEqual(str(c.exception), "chat.postMessage: failed")

    def test_an_unreadable_answer_is_uncertain_because_the_post_may_have_happened(self):
        # A JSON list is readable JSON but not an answer; Slack may have acted, so the caller must not blindly retry.
        w, _ = web(**{"chat.postMessage": Resp(["not", "a", "dict"])})
        with self.assertRaises(notify.SlackError) as c:
            w.post("CCC", "hi")
        self.assertEqual(str(c.exception), "chat.postMessage: unreadable answer")
        self.assertTrue(c.exception.uncertain)

    def test_every_code_file_list_reads_is_in_the_set_and_a_post_records_the_unknown_line(self):
        self.assertTrue({"missing_scope", "not_allowed_token_type"} <= notify.SLACK_CODES)
        with Logs() as logs:
            self.n._slack, _ = web(**{"chat.postMessage": {"ok": False, "error": "bad " + URL}})
            self.assertIsNone(run(self.n.post("commandcenter", "hello")))
            self.assertRecorded(logs, "slack commandcenter: chat.postMessage: unknown error")
            self.assertClean(logs)


class Site7Call(unittest.TestCase):
    def _raisers(self):
        from http.client import BadStatusLine, IncompleteRead, InvalidURL
        return [BadStatusLine(WORDS), IncompleteRead(WORDS.encode()), InvalidURL(URL), RuntimeError(WORDS),
                UnicodeDecodeError("utf-8", WORDS.encode(), 0, 1, WORDS)]

    def assertClosed(self, c):
        self.assertIsNone(c.exception.__cause__)
        self.assertTrue(c.exception.__suppress_context__)
        self.assertNotIn(MARK, "".join(traceback.format_exception(c.exception)))

    def test_whatever_the_transport_raises_is_a_clean_slack_error(self):
        for err in self._raisers():
            with self.subTest(type(err).__name__):
                w, _ = web(**{"chat.postMessage": err})
                with self.assertRaises(notify.SlackError) as c:
                    w.post("CCC", "hi")
                shown = {"RuntimeError": "unexpected error"}.get(type(err).__name__, type(err).__name__)
                self.assertEqual(str(c.exception), f"chat.postMessage: {shown}")
                self.assertClosed(c)
                w, _ = web(**{"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u",
                                                             "file_id": "F1"}, "u": err})
                with self.assertRaises(notify.SlackError) as c:
                    w.upload("CCC", "9.0", "a.md", b"x")
                self.assertEqual(str(c.exception), f"file upload: {shown}")
                self.assertClosed(c)

    def test_an_answer_that_is_not_an_object_is_a_slack_error(self):
        for body in ([1, 2], 5, "text " + URL, None):
            with self.subTest(repr(body)[:12]):
                w, _ = web(**{"chat.postMessage": Resp(json.dumps(body).encode())})
                with self.assertRaises(notify.SlackError) as c:
                    w.post("CCC", "hi")
                self.assertEqual(str(c.exception), "chat.postMessage: unreadable answer")

    def test_retry_after_is_a_number_held_to_0_to_30_seconds(self):
        def http429(value):
            h = email.message.Message()
            if value is not None:
                h["Retry-After"] = value
            return urllib.error.HTTPError("https://slack.com/api/x", 429, f"Too Many {WORDS}", h, None)
        waits = []
        for value, want in (("7", 7), (MARK, 1), ("-5", 0), ("99999", 30), (None, 1), ("2.5", 1), ("", 1),
                            ("\u0663", 1), ("1_0", 1), (" 4 ", 4)):
            with self.subTest(str(value)), mock.patch.object(notify.time, "sleep", waits.append):
                waits.clear()
                w, _ = web(**{"chat.postMessage": [http429(value), {"ok": True, "ts": "1.0"}]})
                self.assertEqual(w.post("CCC", "hi")["ts"], "1.0")      # a good header still retries
                self.assertEqual(waits, [want])
        class Bad:
            def get(self, key):
                raise RuntimeError(WORDS)
        for headers in (Bad(), 5, object()):                  # a headers object that raises or is not one: 1 second
            err = urllib.error.HTTPError("https://slack.com/api/x", 429, "x", email.message.Message(), None)
            err.headers = headers
            self.assertEqual(notify.retry_wait(err), 1)
        with mock.patch.object(notify.time, "sleep", lambda s: None):
            w, _ = web(**{"chat.postMessage": [http429("1"), http429("1"), http429("1")]})
            with self.assertRaises(notify.SlackError) as c:
                w.post("CCC", "hi")
            self.assertEqual(str(c.exception), "chat.postMessage: HTTP 429")

    def test_a_value_that_cannot_be_encoded_is_a_clean_slack_error(self):
        w, wire = web()
        with self.assertRaises(notify.SlackError) as c:
            w.upload("CCC", "9.0", "\ud800" + MARK, b"x")        # a lone surrogate cannot be form-encoded
        self.assertEqual(str(c.exception), "files.getUploadURLExternal: UnicodeEncodeError")
        self.assertClosed(c)
        self.assertEqual(wire.sent, [])


class Site8Routes(unittest.TestCase):
    """POST /api/notify/test and /summary: an error that left SlackWeb raw left the route, and uvicorn wrote its
    traceback and text to ccd.log. Through a real uvicorn on loopback (TestClient never writes uvicorn.error)."""
    TOKEN, DEV, PORT = "t" * 43, "d" * 43, 7799

    def serve(self, app):
        import uvicorn
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="off"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        self.assertTrue(server.started)
        self.addCleanup(lambda: (setattr(server, "should_exit", True), t.join(5)))
        return server.servers[0].sockets[0].getsockname()[1]

    def call(self, port, method, path, body="{}", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.PORT}", "x-ccd-token": self.TOKEN, "content-type": "application/json"}
        c.request(method, path, body=body, headers=dict(h, **(headers or {})))
        try:
            r = c.getresponse()
            return r.status, r.read().decode()
        finally:
            c.close()

    def start(self, w):
        from ccd.api import create_app
        store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
        self.addCleanup(store.close)
        d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
        d.dev_gate = security.DeveloperGate(self.DEV)
        d.notifier = notify.Notifier(d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=w)
        d.notifier.update_settings({"slack": True})
        guarded, _ = create_app(d, self.TOKEN, self.PORT)

        async def app(scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/__boom":     # the positive control
                raise RuntimeError(WORDS)
            await guarded(scope, receive, send)
        port = self.serve(app)
        _, body = self.call(port, "POST", "/api/developer/unlock", json.dumps({"token": self.DEV}))
        return d, port, {"x-ccd-developer": json.loads(body)["session"]}

    def test_a_malformed_slack_answer_is_not_a_500_and_leaves_no_text_in_any_log(self):
        from http.client import BadStatusLine
        with Logs() as logs:
            w, _ = web(**{"conversations.open": BadStatusLine(WORDS), "chat.postMessage": BadStatusLine(WORDS)})
            d, port, dev = self.start(w)
            self.assertEqual(self.call(port, "POST", "/__boom")[0], 500)     # control: uvicorn does log such a text
            self.assertIn(MARK, logs.text())
            logs.lines.clear()
            status, body = self.call(port, "POST", "/api/notify/test", headers=dev)
            self.assertEqual(status, 200, body)
            self.assertFalse(json.loads(body)["slack"])
            self.assertEqual(json.loads(body)["status"]["lastError"], "slack dm: conversations.open: BadStatusLine")
            status, body = self.call(port, "POST", "/api/notify/summary", headers=dev)
            self.assertEqual(status, 200, body)
            self.assertIn("BadStatusLine", json.loads(body)["status"]["lastError"])
            for blob in (body, logs.text(), json.dumps(d.store.recent(200), default=str)):
                for m in MARKS:
                    self.assertNotIn(m, blob)


class Site9AgentReply(unittest.IsolatedAsyncioTestCase):
    async def test_a_failing_agent_reply_logs_the_class_only_and_still_returns(self):
        from http.client import BadStatusLine
        store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
        self.addCleanup(store.close)
        d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
        d.task_work_op = lambda *a, **k: {"key": "CC-1"}
        d.tasks = types.SimpleNamespace(get=lambda k: {"project": "commandcenter"})

        async def boom(*a):
            raise BadStatusLine(WORDS)
        d.notifier = types.SimpleNamespace(agent_reply=boom)
        with Logs() as logs:
            out = await d.task_work_op_async("CC-1", "reply", {"text": "hi"})
        self.assertFalse(out["posted"])
        mine = [r for r in logs.records if "agent reply" in r.getMessage()]
        self.assertEqual([r.getMessage() for r in mine], ["notify: agent reply failed: BadStatusLine"])
        self.assertTrue(all(r.exc_info is None for r in logs.records))
        for m in MARKS:
            self.assertNotIn(m, logs.text())


def run_watched(coro):
    """Run `coro` as a task and return everything that escaped: the task's own exception and anything asyncio's
    exception handler was given (what would have been 'Task exception was never retrieved')."""
    escaped = []

    async def main():
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: escaped.append(ctx))
        t = asyncio.create_task(coro)
        await asyncio.wait([t])
        if not t.cancelled() and t.exception() is not None:
            escaped.append({"exception": t.exception()})
        del t
        gc.collect()
    asyncio.run(main())
    return escaped


def chain_text(escaped):
    out = []
    for ctx in escaped:
        exc = ctx.get("exception")
        out.append("".join(traceback.format_exception(exc)) if exc else str(ctx.get("message")))
    return "\n".join(out)


class Controls(unittest.TestCase):
    """Each capture is shown able to see a leak, on its own, so a clean result elsewhere means something."""

    def test_the_asyncio_capture_sees_a_task_error_nobody_retrieved(self):
        async def boom():
            raise RuntimeError(WORDS)
        with Logs() as logs:
            escaped = run_watched(boom())
            self.assertEqual(len(escaped), 1)
            self.assertIn(MARK, chain_text(escaped))
            # and the asyncio logger itself: a task nobody awaits, dropped
            async def main():
                t = asyncio.create_task(boom())
                await asyncio.sleep(0.01)
                del t
                gc.collect()
            asyncio.run(main())
        self.assertIn("never retrieved", logs.text())
        self.assertIn(MARK, logs.text())

    def test_the_stderr_capture_sees_what_the_last_resort_handler_prints(self):
        bare = logging.getLogger("cc106.control.bare")          # no handler anywhere on its way up
        bare.propagate = False
        with Logs() as logs:
            bare.error(WORDS)
        self.assertIn(MARK, logs.err.getvalue())
        self.assertIn(MARK, logs.text())

    def test_the_log_capture_sees_a_record_with_a_traceback(self):
        with Logs() as logs:
            try:
                raise RuntimeError(WORDS)
            except RuntimeError:
                logging.getLogger("ccd.notify").exception("x")
        self.assertIn(MARK, logs.text())


class Site10EventWrite(Base):
    """_fail runs inside an except block and writes SQLite: a failing write (disk full) chained the original error
    out of the loop, and the task died with its text in asyncio's log."""

    def setUp(self):
        super().setUp()

        def dead(*a, **k):
            raise OSError(28, f"No space left on device {URL}", f"/srv/data/{MARK}")
        self.d._event = dead

    def assertGoesOn(self, logs, line):
        self.assertEqual(self.n.status["lastError"], line)
        self.assertTrue(any("event not stored" in x and '"OSError"' in x for x in logs.lines), logs.text())
        self.assertClean(logs)

    def test_each_loop_goes_on_with_the_line_set_and_no_text_anywhere_or_in_any_escaped_chain(self):
        from websockets.exceptions import InvalidURI
        err = InvalidURI(URL, WORDS)
        with Logs() as logs:
            async def boom():
                raise err
            self.n.check_needs = boom
            escaped = run_watched(self.n.tick())
            self.assertEqual(escaped, [])
            self.assertGoesOn(logs, "notify tick: InvalidURI")

            async def bad_event(ev):
                self.d._stopping = True
                raise err
            q = asyncio.Queue()
            q.put_nowait({})
            self.d.subscribe, self.d.unsubscribe = (lambda: q), (lambda q: None)
            self.n.on_event = bad_event
            escaped = run_watched(self.n.event_loop())
            self.d._stopping = False
            self.assertEqual(escaped, [])
            self.assertGoesOn(logs, "notify event: InvalidURI")

            calls = []

            def connect(url, **kw):
                calls.append(1)
                if len(calls) == 2:
                    self.d._stopping = True
                raise err

            async def fake_sleep(s):
                return None
            with mock.patch.object(notify.asyncio, "sleep", fake_sleep):
                escaped = run_watched(self.n.socket_loop(connect=connect))
            self.d._stopping = False
            self.assertEqual(escaped, [])                                   # the task did not die with the chain
            self.assertNotIn(MARK, chain_text(escaped))
            self.assertEqual(len(calls), 2)                                 # the loop survived the failed write
            self.assertGoesOn(logs, "slack socket: InvalidURI")

    def test_the_failed_write_escapes_nothing_and_a_dead_task_would_have_shown_the_marker(self):
        orig = ValueError(WORDS)
        escaped = None
        try:
            raise orig
        except ValueError as e:
            try:
                self.n._fail("x", e)
            except BaseException as ex:  # noqa: BLE001
                escaped = ex
        self.assertIsNone(escaped)
        # control: the unguarded shape (what _fail did before) does chain the original into the new error
        try:
            try:
                raise orig
            except ValueError:
                self.d._event()
        except OSError as ex:
            self.assertIn(MARK, "".join(traceback.format_exception(ex)))


class Site11SocketLogger(unittest.TestCase):
    def test_the_socket_is_opened_with_the_quiet_logger(self):
        n, d, _, _ = make(settings={"slack": True})
        seen = {}

        class WS:
            async def __aenter__(s):
                return s

            async def __aexit__(s, *a):
                return False

            def __aiter__(s):
                async def gen():
                    yield json.dumps({"type": "disconnect"})
                return gen()

        def connect(url, **kw):
            seen.update(kw)
            return WS()
        run(n._socket_once(connect=connect))
        self.assertIs(seen["logger"], notify.QUIET_SOCKET_LOG)
        self.assertFalse(notify.QUIET_SOCKET_LOG.propagate)
        self.assertTrue(any(isinstance(h, logging.NullHandler) for h in notify.QUIET_SOCKET_LOG.handlers))

    def _parser_failure(self, **kw):
        """A loopback server sends one frame and the client's own frame handler is forced to fail: websockets logs
        'parser failed' with the traceback on its logger (a real failure inside it would read the same)."""
        from websockets.asyncio.client import connect
        from websockets.client import ClientProtocol
        from websockets.asyncio.server import serve

        async def go():
            async def handler(ws):
                await ws.send("hello")
                await asyncio.sleep(0.5)

            async with serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]

                def boom(self, frame):
                    raise RuntimeError(f"{WORDS} {URL}")
                with mock.patch.object(ClientProtocol, "recv_frame", boom):
                    try:
                        async with connect(f"ws://127.0.0.1:{port}", **kw) as ws:
                            await ws.recv()
                    except Exception:  # noqa: BLE001 — the connection fails; what matters is what it logged
                        pass
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            asyncio.run(go())
        return err.getvalue()

    def test_websockets_own_log_lines_would_carry_the_text_and_with_ours_nothing_is_emitted(self):
        with Logs() as control:
            stderr = self._parser_failure()                                 # the default logger: the control
        self.assertIn("parser failed", control.text() + stderr)
        self.assertIn(MARK, control.text() + stderr)
        with Logs() as logs:
            stderr = self._parser_failure(logger=notify.QUIET_SOCKET_LOG)
        self.assertEqual((logs.lines, stderr), ([], ""))


class Wire2Shapes(Base):
    """Answers of the wrong shape to the calls that indexed into them raised a bare KeyError or TypeError."""

    def test_each_call_turns_a_wrong_shape_into_a_slack_error(self):
        cases = [
            ("dm", lambda w: w.dm(JAY), {"conversations.open": {"ok": True}}, "conversations.open: unexpected answer"),
            ("dm2", lambda w: w.dm(JAY), {"conversations.open": {"ok": True, "channel": [1]}},
             "conversations.open: unexpected answer"),
            ("channels2", lambda w: w.channels(), {"conversations.list": {"ok": True, "channels": 5}},
             "conversations.list: unexpected answer"),
            ("channels3", lambda w: w.channels(), {"conversations.list": {"ok": True, "channels": {"name": "x", "id": "C1"}}},
             "conversations.list: unexpected answer"),
            ("channels4", lambda w: w.channels(), {"conversations.list": {"ok": True, "channels": "gyst"}},
             "conversations.list: unexpected answer"),
            ("channels5", lambda w: w.channels(), {"conversations.list": {"ok": True, "channels": [], "response_metadata": [1]}},
             "conversations.list: unexpected answer"),
            ("socket", lambda w: w.socket_url(), {"apps.connections.open": {"ok": True}},
             "apps.connections.open: unexpected answer"),
            ("socket2", lambda w: w.socket_url(), {"apps.connections.open": {"ok": True, "url": 5}},
             "apps.connections.open: unexpected answer"),
            ("post", lambda w: w.post("CCC", "x"), {"chat.postMessage": Resp(b"[1]")},
             "chat.postMessage: unreadable answer"),
        ]
        for i, ts in enumerate((5, "abc", "1.0\n" + MARK, "", None, ["1.0"], "1" * 30 + ".0", "\u0661\u0662.\u0663",
                                "\uff11.\uff10")):         # digits of other scripts are not digits here
            cases.append((f"ts{i}", lambda w: w.post("CCC", "x"), {"chat.postMessage": {"ok": True, "ts": ts}},
                          "chat.postMessage: unexpected answer"))
        for i, cid in enumerate((5, "bad id", "", None, "C" * 70, ["C1"], "C\x00", f"https://host.invalid/?x={MARK}", BOT, APP, "C1/" + MARK)):
            cases.append((f"dmid{i}", lambda w: w.dm(JAY), {"conversations.open": {"ok": True, "channel": {"id": cid}}},
                          "conversations.open: unexpected answer"))
        for i, fid in enumerate((5, "", "bad id", None, ["F1"], f"https://host.invalid/?x={MARK}", BOT, APP)):
            cases.append((f"fid{i}", lambda w: w.upload("CCC", "9.0", "a.md", b"x"),
                          {"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u",
                                                          "file_id": fid}},
                          "files.getUploadURLExternal: unexpected answer"))
        for name, fn, answers, line in cases:
            with self.subTest(name):
                w, _ = web(**answers)
                with self.assertRaises(notify.SlackError) as c:
                    fn(w)
                self.assertEqual(str(c.exception), line)
                self.assertIsNone(c.exception.__cause__)
                self.assertTrue(c.exception.__context__ is None or c.exception.__suppress_context__)

    def test_a_malformed_timestamp_in_a_valid_answer_is_not_a_success_on_the_test_route(self):
        from starlette.testclient import TestClient
        from ccd.api import create_app
        store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
        self.addCleanup(store.close)
        d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
        d.dev_gate = security.DeveloperGate("d" * 43)
        w, _ = web(**{"conversations.open": {"ok": True, "channel": {"id": "DJAY"}},
                      "chat.postMessage": {"ok": True, "ts": 1.5}})
        d.notifier = notify.Notifier(d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=w)
        d.notifier.update_settings({"slack": True})
        guarded, _ = create_app(d, "t" * 43, 7799)
        c = TestClient(guarded, base_url="http://127.0.0.1:7799")
        h = {"x-ccd-token": "t" * 43, "content-type": "application/json"}
        sid = c.post("/api/developer/unlock", content=json.dumps({"token": "d" * 43}), headers=h).json()["session"]
        r = c.post("/api/notify/test", content="{}", headers=dict(h, **{"x-ccd-developer": sid}))
        self.assertEqual((r.status_code, r.json()["slack"]), (200, False))
        self.assertEqual(r.json()["status"]["lastError"], "slack dm: chat.postMessage: unexpected answer")

    def test_a_channel_list_of_more_than_fifty_pages_is_read_in_full(self):
        calls = []

        def pages(req):
            calls.append(1)
            n = len(calls)
            more = {"response_metadata": {"next_cursor": f"p{n}"}} if n < 120 else {}
            return dict({"ok": True, "channels": [{"name": f"c{n}", "id": f"C{n}"}]}, **more)
        w, _ = web(**{"conversations.list": pages})
        got = w.channels()
        self.assertEqual(len(calls), 120)
        self.assertEqual(len(got), 120)
        self.assertFalse(got.stopped)
        self.assertEqual(got["c120"], "C120")

    def test_a_page_seen_before_under_the_same_cursor_stops_reading_and_is_marked(self):
        calls = []

        def same(req):
            calls.append(1)
            if len(calls) > 500:
                return {"ok": True, "channels": []}
            return {"ok": True, "channels": [{"name": "c1", "id": "C1"}],
                    "response_metadata": {"next_cursor": "again"}}
        w, _ = web(**{"conversations.list": same})
        got = w.channels()
        self.assertEqual((dict(got), got.stopped, len(calls)), ({"c1": "C1"}, True, 2))

    def test_pages_that_only_overlap_under_distinct_cursors_are_read_on(self):
        """Codex round 2: [A, B], [A], [C] stopped before C, hiding a channel main finds. Only the same page under the
        same cursor is a loop; a page that repeats under a new cursor, or a cursor that repeats with new entries, goes on."""
        A, B, C = ({"name": k, "id": "C" + k.upper()} for k in "abc")
        pages = [[A, B], [A], [C]]
        calls = []

        def overlap(req):
            calls.append(1)
            i = len(calls) - 1
            more = {"response_metadata": {"next_cursor": f"p{i}"}} if i < 2 else {}
            return dict({"ok": True, "channels": pages[i]}, **more)
        w, _ = web(**{"conversations.list": overlap})
        got = w.channels()
        self.assertEqual((dict(got), got.stopped, len(calls)), ({"a": "CA", "b": "CB", "c": "CC"}, False, 3))
        # the same page under new cursors every time is the one case the stop cannot see: the list is endless by design
        # (answer 272), so it ends when Slack ends it
        calls.clear()

        def new_cursor_same_page(req):
            calls.append(1)
            if len(calls) > 30:
                return {"ok": True, "channels": []}
            return {"ok": True, "channels": [A], "response_metadata": {"next_cursor": f"q{len(calls)}"}}
        w, _ = web(**{"conversations.list": new_cursor_same_page})
        got = w.channels()
        self.assertEqual((dict(got), got.stopped, len(calls)), ({"a": "CA"}, False, 31))

    def test_different_pages_under_the_same_cursor_are_read_on_to_a_later_page(self):
        """Codex round 3: the stop needs the page AND the cursor read before. Here the cursor repeats but every page is
        new, so all three are read and nothing is marked stopped. A cursor-only signature would stop at call 2 and
        lose channel c (CC-106)."""
        pages = [{"name": k, "id": "C" + k.upper()} for k in "abc"]
        calls = []

        def same_cursor(req):
            calls.append(1)
            i = len(calls) - 1
            more = {"response_metadata": {"next_cursor": "same"}} if i < 2 else {}
            return dict({"ok": True, "channels": [pages[i]]}, **more)
        w, _ = web(**{"conversations.list": same_cursor})
        got = w.channels()
        self.assertEqual((dict(got), got.stopped, len(calls)), ({"a": "CA", "b": "CB", "c": "CC"}, False, 3))

    def test_a_channel_not_found_after_a_repeated_cursor_gets_its_own_line_never_not_in_the_channel(self):
        def pages(req):
            return {"ok": True, "channels": [{"name": "c1", "id": "C1"}], "response_metadata": {"next_cursor": "same"}}
        n, d, _, _ = make(settings={"slack": True})
        n._slack, _ = web(**{"conversations.list": pages})
        with self.assertRaises(notify.SlackError) as c:
            run(n.channel_id("gyst"))
        self.assertEqual(str(c.exception), notify.CHANNEL_LIST_STOPPED)
        self.assertNotIn("not in", str(c.exception))
        self.assertNotIn("gyst", str(c.exception))
        self.assertEqual(run(n.channel_id("c1")), "C1")                 # one that was read is found
        # a list that ended normally still says the bot is not in the channel
        n2, d2, _, _ = make(settings={"slack": True})
        n2._slack, _ = web(**{"conversations.list": {"ok": True, "channels": [{"name": "c1", "id": "C1"}]}})
        with self.assertRaises(notify.SlackError) as c2:
            run(n2.channel_id("gyst"))
        self.assertEqual(str(c2.exception), "the bot is not in #gyst (type /invite @CommandCenter there)")

    def test_a_channel_entry_ccd_does_not_need_never_costs_the_list(self):
        needed = [{"name": k, "id": "C" + k.upper()} for k in ("cto", "commandcenter", "samvision", "gyst", "mfe")]
        bad = [None, 5, "x", ["name"], {"id": "C1"}, {"name": "ok"}, {"name": 5, "id": "C1"}, {"name": [MARK], "id": "C1"},
               {"name": "ok1", "id": None}, {"name": "ok2", "id": 5}, {"name": "ok3", "id": ""}, {"name": "ok4", "id": "C 1"},
               {"name": "ok5", "id": "C" * 70}, {"name": "ok6", "id": MARK + " words"}, {"name": "ok7", "id": "C\x00"},
               {"name": MARK, "id": ["C1"]}, {"name": {"a": MARK}, "id": "C1"},
               {"name": "ok8", "id": f"https://host.invalid/path?x={MARK}"}, {"name": "ok9", "id": BOT},
               {"name": "ok10", "id": APP}, {"name": "ok11", "id": "C1/../" + MARK}, {"name": "ok12", "id": "C1:" + MARK}]
        w, _ = web(**{"conversations.list": {"ok": True, "channels": bad[:8] + needed + bad[8:]}})
        got = w.channels()
        self.assertEqual(got, {c["name"]: c["id"] for c in needed})
        self.assertNotIn(MARK, json.dumps(got))
        with Logs() as logs:
            n, d, _, _ = make(settings={"slack": True})
            real_store(n, d)
            n._slack = w
            self.assertEqual(run(n.channel_id("gyst")), "CGYST")
            run(n.post("commandcenter", "hello"))
            self.assertClean(logs)
        # if the configured channel's own entry is the bad one, the lookup ends as for a channel that is not there
        w, _ = web(**{"conversations.list": {"ok": True, "channels": [{"name": "gyst", "id": None}] + needed[:1]}})
        n, d, _, _ = make(settings={"slack": True})
        n._slack = w
        with self.assertRaises(notify.SlackError) as c:
            run(n.channel_id("gyst"))
        self.assertEqual(str(c.exception), "the bot is not in #gyst (type /invite @CommandCenter there)")

    def test_a_missing_or_null_channel_list_is_empty_as_on_main_and_another_shape_is_the_fixed_error(self):
        for answer in ({"ok": True}, {"ok": True, "channels": None}, {"ok": True, "channels": []}):
            w, _ = web(**{"conversations.list": answer})
            self.assertEqual(w.channels(), {})
        for channels in ({"name": "x", "id": "C1"}, "gyst", 5, True, 1.5, False, 0, "", {}):
            w, _ = web(**{"conversations.list": {"ok": True, "channels": channels}})
            with self.subTest(repr(channels)), self.assertRaises(notify.SlackError) as c:
                w.channels()
            self.assertEqual(str(c.exception), "conversations.list: unexpected answer")
        for meta in ([1], "x", {"next_cursor": 5}, {"next_cursor": ["a"]}, {"next_cursor": {}}, [], False, 0, ""):
            w, _ = web(**{"conversations.list": {"ok": True, "channels": [{"name": "a", "id": "C1"}],
                                                 "response_metadata": meta}})
            with self.subTest(repr(meta)), self.assertRaises(notify.SlackError) as c:
                w.channels()
            self.assertEqual(str(c.exception), "conversations.list: unexpected answer")

    def test_a_long_cursor_and_a_long_socket_url_are_accepted_as_on_main(self):
        w, _ = web(**{"conversations.list": [{"ok": True, "channels": [{"name": "a", "id": "C1"}],
                                              "response_metadata": {"next_cursor": "x" * 3000}},
                                             {"ok": True, "channels": [{"name": "b", "id": "C2"}]}]})
        self.assertEqual(w.channels(), {"a": "C1", "b": "C2"})
        w, _ = web(**{"apps.connections.open": {"ok": True, "url": "wss://x.invalid/?t=" + "a" * 3000}})
        self.assertTrue(w.socket_url().startswith("wss://x.invalid/"))

    def test_a_very_long_socket_url_is_used_and_written_nowhere_even_when_connect_refuses_it(self):
        from websockets.exceptions import InvalidURI
        long_url = f"wss://wss-primary.invalid/link/?ticket={MARK}-" + "t" * 5000 + f"&app_id=A0{MARK}"

        class Slack(FakeSlack):
            def socket_url(self):
                return long_url
        n, d, _, _ = make(settings={"slack": True})
        real_store(n, d)
        n._slack = Slack()
        seen = []

        def connect(url, **kw):
            seen.append(url)
            self.d_stop = True
            n.d._stopping = True
            raise InvalidURI(url, f"refused {url}")

        async def fake_sleep(s):
            return None
        with Logs() as logs, mock.patch.object(notify.asyncio, "sleep", fake_sleep):
            run(n.socket_loop(connect=connect))
            self.assertEqual(seen, [long_url])                          # the whole URL reached connect
            self.assertEqual(n.status["lastError"], "slack socket: InvalidURI")
            blob = sinks(n, d, logs, json.dumps(n.threads, default=str))
            for m in MARKS + ("wss-primary", "app_id"):
                self.assertNotIn(m, blob, m)

    def test_a_channel_name_of_any_form_is_kept_as_on_main_and_reaches_no_output(self):
        names = ["_hidden", "-dash", "日本語", "a" * 500, "Upper", "has space", f"x{MARK}\n", "dot.name", ""]
        odd = [{"name": n, "id": f"C{i}"} for i, n in enumerate(names)]
        needed = [{"name": k, "id": "C" + k.upper()} for k in ("cto", "commandcenter", "samvision", "gyst", "mfe")]
        w, _ = web(**{"conversations.list": {"ok": True, "channels": odd[:4] + needed + odd[4:]}})
        self.assertEqual(w.channels(), {c["name"]: c["id"] for c in odd + needed})
        with Logs() as logs:
            n, d, _, _ = make(settings={"slack": True}, conf={"channels": {"gyst": "_hidden"}})
            real_store(n, d)
            n._slack = w
            self.assertEqual(run(n.channel_id("_hidden")), "C0")
            with self.assertRaises(notify.SlackError) as c:
                run(n.channel_id("nothing-here"))
            self.assertEqual(str(c.exception), "the bot is not in #nothing-here (type /invite @CommandCenter there)")
            run(n.post("commandcenter", "hello"))
            blob = sinks(n, d, logs, json.dumps(n.threads, default=str) + json.dumps(n.store.get("notify:threads"), default=str))
            for m in MARKS + ("dot.name", "Upper", "has space", "-dash"):     # (the configured "_hidden" is config)
                self.assertNotIn(m, blob, m)

    def test_ok_must_be_exactly_true(self):
        for ok in (False, "true", "false", 1, 0, [], {}, None, "True", [True]):
            for what, fn, answers in (
                    ("post", lambda w: w.post("CCC", "x"), {"chat.postMessage": {"ok": ok, "ts": "1.0"}}),
                    ("dm", lambda w: w.dm(JAY), {"conversations.open": {"ok": ok, "channel": {"id": "D1"}}}),
                    ("channels", lambda w: w.channels(),
                     {"conversations.list": {"ok": ok, "channels": [{"name": "cto", "id": "C1"}]}}),
                    ("socket_url", lambda w: w.socket_url(), {"apps.connections.open": {"ok": ok, "url": "wss://x.invalid/"}})):
                with self.subTest(what=what, ok=repr(ok)):
                    w, _ = web(**answers)
                    with self.assertRaises(notify.SlackError):
                        fn(w)
        missing = {"ts": "1.0"}                                      # no ok at all
        w, _ = web(**{"chat.postMessage": missing})
        with self.assertRaises(notify.SlackError):
            w.post("CCC", "x")

    def test_an_upload_with_ok_not_true_does_not_complete(self):
        for ok in (False, "true", 1, [], {}, None):
            with self.subTest("first call", ok=repr(ok)):
                w, wire = web(**{"files.getUploadURLExternal": {"ok": ok, "upload_url": "https://files.slack.com/u",
                                                                "file_id": "F1"}})
                with self.assertRaises(notify.SlackError):
                    w.upload("CCC", "9.0", "a.md", b"x")
                self.assertEqual(len(wire.sent), 1)                  # the bytes went nowhere
            with self.subTest("last call", ok=repr(ok)):
                w, wire = web(**{"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u",
                                                                "file_id": "F1"},
                                 "files.completeUploadExternal": {"ok": ok, "files": [{"id": "F1"}]}})
                with self.assertRaises(notify.SlackError):           # not shared into the thread: no success
                    w.upload("CCC", "9.0", "a.md", b"x")
        absent = {"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u", "file_id": "F1"},
                  "files.completeUploadExternal": {"files": []}}
        w, _ = web(**absent)
        with self.assertRaises(notify.SlackError):
            w.upload("CCC", "9.0", "a.md", b"x")

    def test_the_test_route_is_not_a_success_when_ok_is_not_true(self):
        from starlette.testclient import TestClient
        from ccd.api import create_app
        for ok in (False, "true", 1, [], {}, None):
            store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
            self.addCleanup(store.close)
            d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
            d.dev_gate = security.DeveloperGate("d" * 43)
            answer = {"channel": {"id": "DJAY"}, "ts": "1.0"}
            if ok is not None:
                answer["ok"] = ok
            w, _ = web(**{"conversations.open": dict(answer), "chat.postMessage": dict(answer)})
            d.notifier = notify.Notifier(d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=w)
            d.notifier.update_settings({"slack": True})
            guarded, _ = create_app(d, "t" * 43, 7799)
            c = TestClient(guarded, base_url="http://127.0.0.1:7799")
            h = {"x-ccd-token": "t" * 43, "content-type": "application/json"}
            sid = c.post("/api/developer/unlock", content=json.dumps({"token": "d" * 43}), headers=h).json()["session"]
            r = c.post("/api/notify/test", content="{}", headers=dict(h, **{"x-ccd-developer": sid}))
            with self.subTest(ok=repr(ok)):
                self.assertEqual((r.status_code, r.json()["slack"]), (200, False))

    def test_a_bad_upload_url_is_a_clean_slack_error_and_sends_nothing_to_it(self):
        for url in (5, None, ["x"], "https://[" + MARK, "https://files.example.com/" + MARK, "http://files.slack.com/u",
                    "https://files.slack.com.evil.invalid/u", "https://files.slack.com\x00" + MARK):
            with self.subTest(str(url)[:20]):
                w, wire = web(**{"files.getUploadURLExternal": {"ok": True, "upload_url": url, "file_id": "F1"}})
                with self.assertRaises(notify.SlackError) as c:
                    w.upload("CCC", "9.0", "report.md", b"x")
                self.assertEqual(str(c.exception), "files.getUploadURLExternal: no Slack upload URL")
                self.assertEqual(len(wire.sent), 1)
        w, wire = web(**{"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u",
                                                        "file_id": 5}})
        with self.assertRaises(notify.SlackError):
            w.upload("CCC", "9.0", "report.md", b"x")

    def test_the_test_route_answers_200_with_slack_false(self):
        from starlette.testclient import TestClient
        from ccd.api import create_app
        store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
        self.addCleanup(store.close)
        d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
        d.dev_gate = security.DeveloperGate("d" * 43)
        w, _ = web(**{"conversations.open": {"ok": True, "channel": 5}})
        d.notifier = notify.Notifier(d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=w)
        d.notifier.update_settings({"slack": True})
        guarded, _ = create_app(d, "t" * 43, 7799)
        c = TestClient(guarded, base_url="http://127.0.0.1:7799")
        h = {"x-ccd-token": "t" * 43, "content-type": "application/json"}
        sid = c.post("/api/developer/unlock", content=json.dumps({"token": "d" * 43}), headers=h).json()["session"]
        r = c.post("/api/notify/test", content="{}", headers=dict(h, **{"x-ccd-developer": sid}))
        self.assertEqual((r.status_code, r.json()["slack"]), (200, False))
        self.assertEqual(r.json()["status"]["lastError"], "slack dm: conversations.open: unexpected answer")


class ErrorLine(unittest.TestCase):
    def test_a_number_is_added_only_from_a_real_int_in_range(self):
        from websockets.datastructures import Headers
        from websockets.exceptions import InvalidStatus
        from websockets.http11 import Response

        class Raises(OSError):
            @property
            def errno(self):
                raise RuntimeError(WORDS)
        for value in ("403", True, None, 2.0, -3, 10 ** 9):
            e = OSError()
            e.errno = value
            self.assertEqual(notify.error_line(e), "OSError", value)
        self.assertEqual(notify.error_line(Raises()), "OSError")
        self.assertEqual(notify.error_line(OSError(111, "refused")), "ConnectionRefusedError 111")
        for value in ("403", True, None, 99, 600):
            e = InvalidStatus(Response(403, "x", Headers()))
            e.response.status_code = value
            self.assertEqual(notify.error_line(e), "InvalidStatus", value)
        self.assertEqual(notify.error_line(InvalidStatus(Response(502, "x", Headers()))), "InvalidStatus 502")

    def test_an_exception_that_cannot_be_printed_is_recorded_by_its_class(self):
        class Hostile(Exception):
            def __str__(self):
                raise RuntimeError(WORDS)

            __repr__ = __str__
        self.assertEqual(notify.error_line(Hostile(WORDS)), "unexpected error")
        n, d, _, _ = make(settings={"slack": True})
        n._fail("notify tick", Hostile(WORDS))
        self.assertEqual(n.status["lastError"], "notify tick: unexpected error")

    def test_a_slack_error_keeps_its_own_words_and_each_class_its_line(self):
        n, d, _, _ = make(settings={"slack": True})
        for what, e, want in (
                ("slack socket", OSError(111, "x"), "slack socket: ConnectionRefusedError 111"),
                ("slack dm", notify.SlackError("chat.postMessage: invalid_auth"), "slack dm: chat.postMessage: invalid_auth"),
                ("slack dm", notify.SlackError("chat.postMessage: TimeoutError"), "slack dm: chat.postMessage: TimeoutError"),
                ("slack file", notify.SlackError("file upload: HTTP 500"), "slack file: file upload: HTTP 500")):
            n._fail(what, e)
            self.assertEqual(n.status["lastError"], want)


class ClaimedClass(unittest.TestCase):
    """What an object CLAIMS to be (`__class__`) decides nothing: only its real type does."""

    def test_an_object_that_claims_to_be_a_slack_error_has_no_text_written(self):
        class Liar(Exception):
            __class__ = property(lambda self: notify.SlackError)

            def __str__(self):
                return WORDS
        e = Liar(WORDS)
        self.assertTrue(isinstance(e, notify.SlackError))             # the claim works for isinstance...
        self.assertEqual(notify.error_line(e), "unexpected error")    # ...and is ignored here
        self.assertEqual(notify.class_name(e), "unexpected error")

        class LiesOS(RuntimeError):
            __class__ = property(lambda self: OSError)
        self.assertEqual(notify.class_name(LiesOS()), "unexpected error")

        class NotAnException:
            __class__ = property(lambda self: BaseException)

            def __str__(self):
                return WORDS
        n, d, _, _ = make(settings={"slack": True})
        n._fail("slack socket", NotAnException())
        self.assertEqual(n.status["lastError"], "slack socket: unexpected error")
        n._fail("slack socket", e)
        self.assertEqual(n.status["lastError"], "slack socket: unexpected error")

        class Str(str):                                         # a str subclass is not a line ccd chose either
            pass
        n._fail("slack socket", Str(WORDS))
        self.assertEqual(n.status["lastError"], "slack socket: unexpected error")
        for m in MARKS:
            self.assertNotIn(m, json.dumps(d.events, default=str))

    def test_a_real_subclass_of_slack_error_keeps_its_own_line(self):
        class Mine(notify.SlackError):
            pass
        self.assertEqual(notify.error_line(Mine("chat.postMessage: invalid_auth")), "chat.postMessage: invalid_auth")

        class Wordy(notify.SlackError):                         # its own __str__ is not trusted: args[0] is what ccd wrote
            def __str__(self):
                return WORDS
        self.assertEqual(notify.error_line(Wordy("chat.postMessage: invalid_auth")), "chat.postMessage: invalid_auth")
        self.assertEqual(notify.error_line(Wordy(WORDS.encode())), "unexpected error")
        self.assertEqual(notify.error_line(notify.SlackError()), "")
        self.assertEqual(notify.error_line(notify.SlackError(5)), "unexpected error")


class FixedLines(unittest.TestCase):
    """What other channels write is unchanged: a string is a line ccd chose, still redacted."""

    def test_ntfy_and_release_mail_lines_are_unchanged(self):
        n, d, _, _ = make(settings={"slack": True})
        for what, line in (("ntfy", "TimeoutError"), ("release mail", "gyst: SMTPAuthenticationError"),
                           ("release mail", "gyst: may not have been sent (ccd stopped during the send)"),
                           ("release mail test", "No mail settings on jay-server (mail.env)")):
            n._fail(what, line)
            self.assertEqual(n.status["lastError"], f"{what}: {line}")
            self.assertEqual(d.events[-1][2]["data"], {"kind": what, "error": line})
        n._fail("release mail", f"gyst: {BOT}")                              # still redacted, as before
        self.assertNotIn("xoxb-", n.status["lastError"])


def synthetic(base):
    """An exception class whose own name carries message words, as one built from remote text could."""
    return type(f"Leak_{MARK}_words", (base,), {})


class ClassNames(Base):
    """A class name is code, but only a name from the closed table is ever written (CC-106)."""

    def test_a_class_that_is_not_in_the_table_is_one_fixed_line_at_every_place(self):
        odd = synthetic(RuntimeError)
        self.assertEqual(notify.class_name(odd(WORDS)), "unexpected error")
        self.assertEqual(notify.class_name(synthetic(OSError)(WORDS)), "OSError")     # matched by isinstance
        self.assertEqual(notify.class_name(synthetic(ConnectionRefusedError)()), "ConnectionRefusedError")
        with Logs() as logs:
            # the transport catch (call and upload)
            w, _ = web(**{"chat.postMessage": odd(WORDS)})
            with self.assertRaises(notify.SlackError) as c:
                w.post("CCC", "hi")
            self.assertEqual(str(c.exception), "chat.postMessage: unexpected error")
            w, _ = web(**{"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u",
                                                         "file_id": "F1"}, "u": odd(WORDS)})
            with self.assertRaises(notify.SlackError) as c:
                w.upload("CCC", "9.0", "a.md", b"x")
            self.assertEqual(str(c.exception), "file upload: unexpected error")
            # the loops' formatter, and the guarded event-write log
            self.n._fail("slack socket", odd(WORDS))
            self.assertEqual(self.n.status["lastError"], "slack socket: unexpected error")
            self.d._event = lambda *a, **k: (_ for _ in ()).throw(odd(WORDS))
            self.n._fail("notify tick", odd(WORDS))
            self.assertTrue(any("event not stored" in x and "unexpected error" in x for x in logs.lines))
            self.assertClean(logs)

    def test_the_agent_reply_log_writes_the_fixed_line(self):
        async def go():
            store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
            self.addCleanup(store.close)
            d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
            d.task_work_op = lambda *a, **k: {"key": "CC-1"}
            d.tasks = types.SimpleNamespace(get=lambda k: {"project": "commandcenter"})

            async def boom(*a):
                raise synthetic(RuntimeError)(WORDS)
            d.notifier = types.SimpleNamespace(agent_reply=boom)
            return await d.task_work_op_async("CC-1", "reply", {"text": "hi"})
        with Logs() as logs:
            out = asyncio.run(go())
        self.assertFalse(out["posted"])
        self.assertIn("notify: agent reply failed: unexpected error", logs.lines)
        for m in MARKS + ("Leak_",):
            self.assertNotIn(m, logs.text())


class Loopback(Base):
    """A real socket on 127.0.0.1 (a free port, never 7777): Slack's redirect and close reason both carry the marker."""

    def _run(self, serve_fn, expected, **flags):
        from websockets.asyncio.client import connect as real_connect
        seen = {}

        async def main():
            server, port = await serve_fn()
            calls = []

            def connect(url, **kw):
                calls.append(kw)
                self.d._stopping = True
                return real_connect(f"ws://127.0.0.1:{port}/link", open_timeout=5, **kw)

            async def fake_sleep(s):
                return None
            try:
                with mock.patch.object(notify.asyncio, "sleep", fake_sleep):
                    await self.n.socket_loop(connect=connect)
            finally:
                server.close()
                await server.wait_closed()
            seen["kw"] = calls[0]
        with Logs() as logs:
            asyncio.run(main())
            gc.collect()
        self.d._stopping = False
        self.assertIs(seen["kw"]["logger"], notify.QUIET_SOCKET_LOG)
        # `expected` is every line a websockets version may give; the one that happened must be one of them
        got = self.n.status["lastError"]
        self.assertIn(got, expected)
        self.assertRecorded(logs, got)
        self.assertClean(logs)

    def test_a_redirect_to_another_address_records_only_the_class(self):
        async def serve():
            async def handle(reader, writer):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(f"HTTP/1.1 302 Found\r\nLocation: http://redirect.invalid/?ticket={MARK}-{MARK}\r\n"
                             f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
                await writer.drain()
                writer.close()
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            return server, server.sockets[0].getsockname()[1]
        # websockets 17.1 (asyncio/client.py process_redirect) runs parse_uri() on the Location first, and an http://
        # address is not a WebSocket one, so it is InvalidURI; another version may say SecurityError or the status.
        self._run(serve, ("slack socket: InvalidURI", "slack socket: SecurityError", "slack socket: InvalidStatus 302"))

    def test_a_close_reason_with_the_text_records_only_the_class_and_the_code(self):
        async def serve():
            from websockets.asyncio.server import serve as ws_serve

            async def handler(ws):
                await ws.close(1011, f"{MARK} {URL}"[:100])
            server = await ws_serve(handler, "127.0.0.1", 0)
            return server, server.sockets[0].getsockname()[1]
        self._run(serve, ("slack socket: ConnectionClosedError 1011",))


class Runbook(unittest.TestCase):
    """The table of what Last error means cannot drift from the code: every name in the closed class table, every
    Slack code and every fixed line ccd can write has a row."""
    TEXT = (pathlib.Path(__file__).resolve().parents[2] / "docs" / "runbooks" / "slack-and-ntfy.md").read_text()
    SECTION = TEXT[TEXT.index("## What Last error means"):TEXT.index("## Release email")]

    ROWS = [r for r in SECTION.splitlines() if r.startswith("| ")]
    # The first cell is the line itself: the prose above the table can list every code and still leave no row for it.
    FIRST = "\n".join(r.split("|")[1] for r in ROWS)

    def test_the_rows_that_say_different_things_are_separate_rows(self):
        firsts = [r.split("|")[1] for r in self.ROWS]
        for key in ("missing_scope`", "not_allowed_token_type`", "ratelimited`", "HTTP 429", "unexpected answer`",
                    "repeated a page"):
            self.assertEqual(sum(key in f and "slack socket" not in f and "apps.connections.open" not in f
                                 for f in firsts), 1, key)
        row = next(r for r in self.ROWS if "ratelimited`" in r.split("|")[1])
        self.assertIn("only an HTTP 429", row)
        # Codex round 3: the stop needs the same page AND the same cursor; "a page or cursor" said either was enough.
        row = next(r for r in self.ROWS if "repeated a page" in r.split("|")[1])
        self.assertIn("the same page under the same cursor", row)
        self.assertNotIn("page or cursor", row)
        row = next(r for r in self.ROWS if "not_allowed_token_type`" in r.split("|")[1]
                   and "apps.connections.open" not in r.split("|")[1])
        self.assertNotIn("add the scope", row)

    def test_every_class_name_in_the_table_has_a_row(self):
        names = [name for _, name in notify._known_classes()]
        self.assertGreater(len(names), 30)
        for name in names:
            self.assertRegex(self.FIRST, rf"(?<![A-Za-z_]){name}(?![A-Za-z_])", name)

    def test_every_slack_code_has_a_row(self):
        # Every code is in the one paragraph that lists them; the codes with a diagnosis of their own must also be in
        # the first cell of a table row, so deleting that row fails here instead of hiding behind the paragraph.
        para = next(p for p in self.SECTION.split("\n\n") if p.startswith("Slack's own codes are shown only when"))
        for code in sorted(notify.SLACK_CODES):
            self.assertRegex(para, rf"(?<![A-Za-z_]){code}(?![A-Za-z_])", code)
        for code in ("missing_scope", "not_allowed_token_type", "invalid_auth", "not_in_channel", "channel_not_found",
                     "ratelimited", "rate_limited"):
            self.assertRegex(self.FIRST, rf"(?<![A-Za-z_]){code}(?![A-Za-z_])", code)

    def test_every_fixed_line_the_slack_calls_can_write_has_a_row(self):
        """The lines are read from the code: each constant part of a SlackError message in SlackWeb, plus the codes and
        classes ccd words itself."""
        tree = ast.parse((pathlib.Path(notify.__file__)).read_text())
        web_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SlackWeb")
        phrases = set()
        for node in ast.walk(web_class):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "SlackError" and node.args:
                arg = node.args[0]
                parts = [arg] if isinstance(arg, ast.Constant) else arg.values if isinstance(arg, ast.JoinedStr) else []
                for part in parts:
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        text = part.value.strip(": ").strip()
                        if text:
                            phrases.add(text.split(": ")[-1])
        phrases |= {notify.UNKNOWN_CODE, notify.UNEXPECTED, "failed", "HTTP"}
        self.assertTrue({"unreadable answer", "unexpected answer", "rate limited", "no Slack upload URL", "HTTP"} <= phrases,
                        phrases)
        for phrase in sorted(phrases):
            self.assertIn(phrase, self.FIRST, phrase)

    def test_every_fixed_line_the_notifier_writes_has_a_row(self):
        """ccd's own SlackError lines outside SlackWeb (channel lookup, tokens, member ID, lead files) are read from the
        code: each constant, and each module constant it names, must have a row."""
        tree = ast.parse((pathlib.Path(notify.__file__)).read_text())
        consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                  and isinstance(n.value.value, str) for t in n.targets if isinstance(t, ast.Name)}
        web_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SlackWeb")
        inside = {id(n) for n in ast.walk(web_class)}
        lines = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "SlackError" and node.args \
                    and id(node) not in inside:
                arg = node.args[0]
                if isinstance(arg, ast.Name):
                    lines.add(consts[arg.id])
                elif isinstance(arg, ast.Constant):
                    lines.add(arg.value)
                elif isinstance(arg, ast.JoinedStr):
                    lines.add("".join(v.value if isinstance(v, ast.Constant) else "{}" for v in arg.values))
        self.assertTrue({notify.CHANNEL_LIST_STOPPED, notify.SECRET_FILE, "no Slack tokens yet (slack.env)",
                         "the bot is not in #{} (type /invite @CommandCenter there)", "file too large to upload",
                         "not a file this lead sent", "Jay's Slack member ID is not in config.json yet"} <= lines, lines)
        for line in sorted(lines):
            self.assertTrue(any(line.replace("{}", word) in self.SECTION for word in ("<channel>", "<file>")), line)

    def test_every_label_and_log_line_has_a_row(self):
        """The labels are read from every _fail call, the log messages from the code."""
        labels, logmsgs = set(), set()
        for path in ("notify.py", "releasemail.py"):
            tree = ast.parse((pathlib.Path(notify.__file__).parent / path).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_fail":
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant):
                        labels.add(arg.value)
                    elif isinstance(arg, ast.JoinedStr):
                        labels.add("".join(v.value if isinstance(v, ast.Constant) else "<where>" for v in arg.values))
                if isinstance(node, ast.Dict):
                    for k, v in zip(node.keys, node.values):
                        if isinstance(k, ast.Constant) and k.value == "msg" and isinstance(v, ast.Constant):
                            logmsgs.add(v.value)
        daemon = ast.parse((pathlib.Path(notify.__file__).parent / "daemon.py").read_text())
        fn = next(n for n in ast.walk(daemon) if isinstance(n, ast.AsyncFunctionDef) and n.name == "task_work_op_async")
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and getattr(node.func.value, "id", "") == "log" \
                    and node.args and isinstance(node.args[0], ast.Constant):
                logmsgs.add(node.args[0].value.split(":")[0] + ":" + node.args[0].value.split(":")[1])
        self.assertTrue({"slack reply", "slack channels", "slack agent reply", "slack file", "slack socket", "notify tick",
                         "notify event", "ntfy", "release mail", "release mail test", "slack <where>"} <= labels, labels)
        self.assertTrue({"notify failed", "notify failed: event not stored", "notify: agent reply failed"} <= logmsgs, logmsgs)
        for label in sorted(labels):
            self.assertIn(f"`{label}`", self.SECTION, label)
        for line in sorted(logmsgs):
            self.assertIn(line, self.SECTION)

    def test_each_token_is_named_for_the_calls_that_use_it(self):
        """apps.connections.open is the one call made with the app-level token; the rest use the bot token."""
        tree = ast.parse((pathlib.Path(notify.__file__)).read_text())
        web_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SlackWeb")
        app_methods = {n.args[0].value for n in ast.walk(web_class) if isinstance(n, ast.Call)
                       and getattr(n.func, "attr", "") == "call" and n.args and isinstance(n.args[0], ast.Constant)
                       and any(k.arg == "token" and ast.unparse(k.value) == "self.app" for k in n.keywords)}
        bot_methods = {n.args[0].value for n in ast.walk(web_class) if isinstance(n, ast.Call)
                       and getattr(n.func, "attr", "") == "call" and n.args and isinstance(n.args[0], ast.Constant)
                       and not any(k.arg == "token" for k in n.keywords)}
        self.assertEqual(app_methods, {"apps.connections.open"})
        self.assertTrue(bot_methods and not (bot_methods & app_methods))
        rows = [r for r in self.SECTION.splitlines() if r.startswith("|")]
        app_row = next(r for r in rows if "apps.connections.open: invalid_auth" in r)
        self.assertIn("xapp-", app_row)
        self.assertNotIn("xoxb-", app_row)
        bot_row = next(r for r in rows if "chat.postMessage: invalid_auth" in r)
        self.assertIn("xoxb-", bot_row)
        self.assertNotIn("xapp-", bot_row)
        self.assertIn("except `apps.connections.open`", bot_row)

    def test_the_runbook_names_each_line_this_file_expects(self):
        for line in ("slack socket: InvalidStatus 403", "ConnectionRefusedError", "slack dm: chat.postMessage: invalid_auth",
                     "missing_scope", "not_allowed_token_type", "not_in_channel", "unknown error", "unreadable answer",
                     "no Slack upload URL", "slack file:", "unexpected error", "InvalidURI", "ratelimited",
                     "ntfy: <class>", "release mail:"):
            self.assertIn(line, self.SECTION)


# ---- the guards: _fail, SlackError and the log may only be given words ccd chose ------------------------------
# They check BINDINGS, not spelling: an alias of _fail, SlackError or log, a rebinding of the caught name or of a
# name a SlackError message interpolates, and any exception (or value derived from it) given to a log call are all
# rejected, except at the listed call sites.

# Second arguments of _fail that are not the caught exception: ccd's own fixed lines (release mail) and the ntfy line,
# whose wording is out of scope for CC-106 and unchanged.
FAIL_LINES = {
    ("notify.py", "type(e).__name__"),
    ("releasemail.py", "f'{p}: may not have been sent (ccd stopped during the send)'"),
    ("releasemail.py", "f'{p}: {type(e).__name__}'"),
    ("releasemail.py", "f'{p}: {error}'"),
    ("releasemail.py", "f'{p}: {e.what}'"),
    ("releasemail.py", "f'{p}: correction: {e.what}'"),
    ("releasemail.py", "error"),
    ("releasemail.py", "e.what"),
}
# What a SlackError message may interpolate: a method, an int HTTP code, a table class name, a file or a channel name.
SLACK_ERROR_PARTS = {"method", "http_code(e)", "class_name(e)", "p.name", "name", "slack_code(out.get('error'))"}
SLACK_ERROR_NAMES = {"SECRET_FILE", "CHANNEL_LIST_STOPPED"}
INTERP_NAMES = {"method", "name", "p", "out"}
SAFE_SINKS = {"error_line", "class_name", "http_code", "retry_wait"}
LOG_METHODS = {"warning", "info", "debug", "error"}
FORBIDDEN_BUILTINS = {"globals", "locals", "vars", "eval", "exec", "__import__", "setattr", "delattr"}


def _parents(tree):
    out = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            out[child] = node
    return out


def _bound_name(node, parents):
    """The name bound by the nearest except clause around `node`, or None."""
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.ExceptHandler):
            return node.name
    return None


def fail_violations(src, filename="notify.py"):
    tree = ast.parse(src)
    parents = _parents(tree)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_fail":
            arg = node.args[1] if len(node.args) > 1 else None
            ok = arg is not None and ((isinstance(arg, ast.Name) and arg.id == _bound_name(node, parents))
                                      or (filename, ast.unparse(arg)) in FAIL_LINES)
            if not ok:
                bad.append((node.lineno, ast.unparse(node)))
    return bad


def slack_error_violations(src):
    bad = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "SlackError":
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                continue
            if isinstance(arg, ast.Name) and arg.id in SLACK_ERROR_NAMES:
                continue
            if isinstance(arg, ast.JoinedStr) and all(
                    isinstance(v, ast.Constant) or (ast.unparse(v.value) in SLACK_ERROR_PARTS and v.conversion == -1
                                                    and v.format_spec is None) for v in arg.values):
                continue
            bad.append((node.lineno, ast.unparse(node)))
    return bad


# The five replies in Jay's own Slack thread that still quote an exception: ask_back, unblock, approve, deploy and lead.
# A KNOWN GAP with its own ticket, not fixed by CC-106 (_record, the sixth, now says a fixed class line). Listed by exact
# text, and counted below so a sixth is noticed.
# CC-120: the five thread replies now write error_line(e) (a fixed line, ActionError as its HTTP status), not the
# exception; this text is kept only to count those five sites.
THREAD_REPLY = "esc(error_line(e))"


def _in_thread_reply(node, parents, filename):
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.Call) and filename == "notify.py" and ast.unparse(node) == THREAD_REPLY:
            return True
    return False


def _is_slack_error_type(t):
    return (isinstance(t, ast.Name) and t.id == "SlackError") or (isinstance(t, ast.Attribute) and t.attr == "SlackError")


def _listed_site(node, parents, filename):
    """True when `node` sits inside the second argument of a _fail call that FAIL_LINES lists."""
    while node in parents:
        child, node = node, parents[node]
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_fail"
                and len(node.args) > 1 and node.args[1] is child):
            return (filename, ast.unparse(child)) in FAIL_LINES
    return False


def binding_violations(src, filename="notify.py", funcs=None):
    """Aliases, rebindings and exception text in log calls, in the whole file or only in the named functions."""
    tree = ast.parse(src)
    parents = _parents(tree)
    roots = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in funcs] \
        if funcs else [tree]
    bad = []

    def flag(node, why):
        bad.append((getattr(node, "lineno", 0), why, ast.unparse(node)[:80]))

    for root in roots:
        for node in ast.walk(root):
            par = parents.get(node)
            # 1. aliases: _fail, SlackError and log only as a callee (or an except type), never as a value
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(getattr(node, "ctx", None), ast.Load):
                ident = node.id if isinstance(node, ast.Name) else node.attr
                if ident == "_fail" and not (isinstance(par, ast.Call) and par.func is node):
                    flag(node, "alias of _fail")
                if ident == "SlackError":
                    ok = ((isinstance(par, ast.Call) and par.func is node)
                          or (isinstance(par, ast.ExceptHandler) and par.type is node)
                          or (isinstance(par, ast.Tuple) and isinstance(parents.get(par), ast.ExceptHandler))
                          or (isinstance(par, ast.Call) and isinstance(par.func, ast.Name) and par.func.id in ("isinstance", "issubclass")))
                    if not ok:
                        flag(node, "alias of SlackError")
                if isinstance(node, ast.Name) and ident == "log" and not (
                        isinstance(par, ast.Attribute) and isinstance(parents.get(par), ast.Call)
                        and parents[par].func is par):
                    flag(node, "alias of log")
                if isinstance(node, ast.Name) and ident in FORBIDDEN_BUILTINS:
                    flag(node, "dynamic access")
            if isinstance(node, ast.Constant) and node.value in ("_fail", "SlackError", "log"):
                flag(node, "name given as a string")
            # 2. log calls: no traceback, no extras, a fixed method set
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Name) and getattr(node.func.value, "id", "") == "log":
                if node.func.attr not in LOG_METHODS:
                    flag(node, "log method that writes a traceback")
                if any(k.arg in (None, "exc_info", "stack_info", "extra") for k in node.keywords):
                    flag(node, "log keyword")
            # 3. the caught name: bound once, used only by safe sinks
            if isinstance(node, ast.ExceptHandler) and node.name and not _is_slack_error_type(node.type):
                n = node.name
                for sub in (x for stmt in node.body for x in ast.walk(stmt)):
                    if isinstance(sub, ast.ExceptHandler) and sub.name == n:
                        flag(sub, "caught name rebound")
                    if isinstance(sub, ast.Name) and sub.id == n:
                        if not isinstance(sub.ctx, ast.Load):
                            flag(sub, "caught name rebound")
                            continue
                        p = parents[sub]
                        ok = ((isinstance(p, ast.Call) and sub in p.args and isinstance(p.func, ast.Name)
                               and (p.func.id in SAFE_SINKS or (p.func.id == "isinstance" and p.args[0] is sub)))
                              or (isinstance(p, ast.Call) and isinstance(p.func, ast.Attribute)
                                  and p.func.attr == "_fail" and len(p.args) > 1 and p.args[1] is sub)
                              or (isinstance(p, ast.Attribute) and p.attr == "errno"
                                  and isinstance(parents.get(p), ast.Compare))      # `e.errno == errno.ELOOP`
                              or _in_thread_reply(sub, parents, filename)
                              or _listed_site(sub, parents, filename))
                        if not ok:
                            flag(sub, "exception given to something other than a safe sink")
            # 4. names a SlackError message interpolates
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id in INTERP_NAMES:
                fn = node
                while fn in parents and not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn = parents[fn]
                params = {a.arg for a in fn.args.args + fn.args.kwonlyargs} if isinstance(fn, ast.FunctionDef) else set()
                if node.id in params or _bound_name(node, parents):
                    flag(node, "interpolated name rebound")
    return bad


class Guards(unittest.TestCase):
    """What these guards CHECK, and nothing more. The `_fail` and `SlackError` checks read the files named in
    KNOWN_FILES (the only ccd modules that call `_fail` or build a `SlackError` today) as source. The binding and log
    check reads only notify.py and the one daemon.py method task_work_op_async (answer 421), not all of KNOWN_FILES.
    They look at the spelling and the plain bindings of `_fail`, `SlackError`, `log` and the caught name in what they
    read. They CANNOT catch: an alias or import of these names
    made in another module, a new module that is not listed here (add it to KNOWN_FILES), a nested function or lambda
    (the caught name is followed across them, and a parameter that shadows it is not noticed), a name that shadows
    another, or text sent anywhere but `_fail`, `SlackError` and `log`. The five Slack thread replies in THREAD_REPLY
    now write error_line(e) (CC-120). A pass here is not proof that no exception text can reach Slack, the status or the log."""
    CCD = pathlib.Path(__file__).resolve().parent.parent / "ccd"
    KNOWN_FILES = ("notify.py", "releasemail.py", "milestone_cli.py")

    def test_no_fail_call_in_ccd_gets_anything_but_the_caught_exception_or_a_listed_line(self):
        for name in self.KNOWN_FILES:
            self.assertEqual(fail_violations((self.CCD / name).read_text(), name), [], name)
        used = {(p.name, ast.unparse(n.args[1])) for p in (self.CCD / f for f in self.KNOWN_FILES)
                for n in ast.walk(ast.parse(p.read_text()))
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "_fail"}
        self.assertTrue(FAIL_LINES <= used, FAIL_LINES - used)          # the list is not stale

    def test_the_notifier_and_the_agent_reply_handler_have_no_alias_rebinding_or_text_in_a_log(self):
        self.assertEqual(binding_violations((self.CCD / "notify.py").read_text(), "notify.py"), [])
        # Six: the five CC-120 replies plus _record (CC-106), which already wrote the class line.
        self.assertEqual((self.CCD / "notify.py").read_text().count(THREAD_REPLY), 6)
        self.assertEqual(binding_violations((self.CCD / "daemon.py").read_text(), "daemon.py",
                                            funcs={"task_work_op_async"}), [])

    def test_the_guard_rejects_each_way_to_put_error_text_in(self):
        wrap = "def f(self):\n    try:\n        pass\n    except Exception as e:\n        {}\n"
        bad = ['self._fail("x", repr(e))', 'self._fail("x", str(e))', 'm = e\n        self._fail("x", m)',
               'self._fail("x", e.args)', 'self._fail("x", "%s" % e)', 'self._fail("x", "{}".format(e))',
               'self._fail("x", f"{e}")', 'self._fail("x", f"y {e!r}")', 'self._fail("merge list " + k, repr(e))',
               'self._fail("x", e.args[0])', 'self._fail("x")', 'self._fail("x", type(e).__name__)']
        for line in bad:
            with self.subTest(line):
                self.assertTrue(fail_violations(wrap.format(line), "other.py"), line)
        self.assertEqual(fail_violations(wrap.format('self._fail("x", e)')), [])
        self.assertTrue(fail_violations("def f(self, e):\n    self._fail('x', e)\n"))

    def test_the_binding_guard_rejects_each_probe(self):
        wrap = "def f(self, method):\n    try:\n        pass\n    except Exception as e:\n        {}\n"
        probes = [
            # aliases of the callee
            'f = self._fail\n        f("x", repr(e))', 'getattr(self, "_fail")("x", repr(e))', 'run(self._fail, "x", e)',
            'E = SlackError\n        raise E(str(e))', 'make = (SlackError)\n        raise make(f"{e}")',
            'w = log.warning\n        w("%s", e)', 'lg = log\n        lg.warning("x", e)', 'globals()["log"]("x")',
            # rebinding the caught name, then using it
            'e = other\n        self._fail("x", e)', 'for e in items:\n            self._fail("x", e)',
            '(e := other)\n        self._fail("x", e)', 'with a as e:\n            self._fail("x", e)',
            'try:\n            pass\n        except KeyError as e:\n            self._fail("x", e)',
            # rebinding a name a SlackError message interpolates
            'method = repr(e)\n        raise SlackError(f"{method}: x")', 'name = str(e)\n        raise SlackError(f"{name}")',
            # exception text straight into the log
            'log.warning("%s", e)', 'log.warning(e)', 'log.warning("x %s", e.args)', 'log.warning("x", exc_info=True)',
            'log.exception("x")', 'msg = str(e)\n        log.warning(msg)', 'log.warning("%s", type(e).__name__)',
            'log.warning("%s", f"{e}")', 'log.error("x", stack_info=True)']
        for line in probes:
            with self.subTest(line):
                self.assertTrue(binding_violations(wrap.format(line), "other.py"), line)
        # a parameter rebound outside any handler, and a SlackError handler's text, are judged separately
        self.assertTrue(binding_violations("def f(self, method):\n    method = 'x'\n    return SlackError(f'{method}')\n"))
        good = ['self._fail("x", e)', 'self._fail("x", error_line(e))', 'log.warning("x %s", class_name(e))',
                'raise SlackError(f"{method}: {class_name(e)}") from None', 'self.status["a"] = error_line(e)',
                'if isinstance(e, KeyError):\n            pass']
        for line in good:
            with self.subTest(line):
                self.assertEqual(binding_violations(wrap.format(line), "other.py"), [], line)
        slack_handler = "def f(self):\n    try:\n        pass\n    except SlackError as e:\n        x = str(e)\n"
        self.assertEqual(binding_violations(slack_handler, "other.py"), [])

    def test_slack_error_messages_interpolate_only_what_ccd_chose(self):
        for name in self.KNOWN_FILES:
            self.assertEqual(slack_error_violations((self.CCD / name).read_text()), [], name)
        for src in ('raise SlackError(str(e))', 'raise SlackError(f"x {e}")', 'raise SlackError(f"x {out}")',
                    'raise SlackError("x %s" % y)', 'raise SlackError(out.get("error"))', 'raise SlackError(f"{e!r}")',
                    'raise SlackError(f"{method:>{e}}")', 'raise SlackError("x".format(e))', 'raise SlackError(e.args[0])',
                    'raise SlackError(f"{type(e).__name__}")'):
            with self.subTest(src):
                self.assertTrue(slack_error_violations(src), src)
        self.assertEqual(slack_error_violations('raise SlackError(f"{method}: {class_name(e)}")'), [])


class ThreadReplyLines(Base):
    """CC-120: the five Slack thread replies (ask_back, unblock, approve, deploy, lead) say a fixed line, never an
    exception's own words. A daemon ActionError can carry herdr or OS text ("herdr refused: ..."), so it is written as
    its HTTP status only. Each reply is driven through the real method with the daemon call made to raise."""

    def setUp(self):
        super().setUp()
        self.n.allows = lambda *a, **k: True            # the Slack-reply setting is not what these tests cover
        self.n._same = lambda *a, **k: True             # the DM shown is the one being answered

    @staticmethod
    def _raisers():
        from ccd.daemon import ActionError

        class Rich(Exception):
            message = f"{WORDS} {URL}"
        return [RuntimeError(WORDS), Rich(WORDS), OSError(13, WORDS, f"/srv/{MARK}/x"), ValueError(URL),
                ActionError(502, f"herdr refused: {WORDS} {URL}"), ActionError(403, WORDS)]

    @staticmethod
    def _boom(exc):
        async def boom(*a, **k):
            raise exc
        return boom

    def _check(self, logs, r, did, prefix, exc):
        self.assertEqual(r["did"], did)
        self.assertTrue(r["say"].startswith(prefix), r["say"])
        self.assertIn(notify.error_line(exc), r["say"])
        self.assertNotIn(MARK, r["say"])
        self.assertNotIn("wss://", r["say"])
        self.assertNotIn("Evergreen", r["say"])
        self.assertClean(logs, r["say"])

    def test_ask_back_says_a_fixed_line(self):
        for exc in self._raisers():
            with self.subTest(type(exc).__name__), Logs() as logs:
                self.d.slack_ask_back = self._boom(exc)
                r = run(self.n.ask_back("CC-104", "is it ready?", "commandcenter"))
                self._check(logs, r, "ask_back_failed", "Could not send that: ", exc)

    def test_unblock_says_a_fixed_line(self):
        for exc in self._raisers():
            with self.subTest(type(exc).__name__), Logs() as logs:
                self.d.slack_unblock = self._boom(exc)
                r = run(self.n.unblock("CC-104", "rework", "fix the test", {"textHash": "x", "since": 1}))
                self._check(logs, r, "unblock_failed", "Could not do that: ", exc)

    def test_approve_says_a_fixed_line(self):
        for exc in self._raisers():
            with self.subTest(type(exc).__name__), Logs() as logs:
                self.d.slack_confirm = self._boom(exc)
                r = run(self.n.approve("CC-104", "failure", {"project": "commandcenter", "textHash": "x", "since": 1}))
                self._check(logs, r, "approve_failed", "Could not approve: ", exc)

    def test_deploy_says_a_fixed_line(self):
        for exc in self._raisers():
            with self.subTest(type(exc).__name__), Logs() as logs:
                self.d.slack_deploy = self._boom(exc)
                self.n._deploy = lambda key: {"plan": {"steps": []}}      # the plan Jay's "deploy" answers
                with mock.patch.object(notify, "plan_digest", lambda plan: "abc"):
                    r = run(self.n.deploy_go("CC-104", {"planHash": "abc", "project": "commandcenter"}))
                self._check(logs, r, "deploy_failed", "Could not confirm: ", exc)

    def test_lead_says_a_fixed_line(self):
        for exc in self._raisers():
            with self.subTest(type(exc).__name__), Logs() as logs:
                self.d.deliver_to_lead = self._boom(exc)
                r = run(self.n.to_lead("commandcenter", "hello", "CC-104"))
                self._check(logs, r, "lead_failed", "Could not pass that on: ", exc)

    def test_a_reason_the_daemon_returns_never_reaches_slack(self):
        """CC-120 review: _nudge_task's reason (from an ActionError the daemon built out of herdr text) comes back as a
        return value, not an exception, so the reply must not write it. Fed through both 'Not delivered' replies."""
        raw = {"delivered": False, "reason": f"herdr refused: {WORDS} {URL}"}
        with Logs() as logs:
            async def undelivered(*a, **k):
                return dict(raw)
            self.d.slack_ask_back = undelivered
            r = run(self.n.ask_back("CC-104", "is it ready?", "commandcenter"))
            self.assertEqual(r["did"], "ask_back_undelivered")
            self.assertTrue(r["say"].startswith("Not delivered: "), r["say"])
            self.assertClean(logs, r["say"])
        with Logs() as logs:
            async def saved(*a, **k):
                return dict(raw, complete=True)
            self.d.task_answers = saved
            r = run(self.n._record("CC-104", [{"id": 305, "answer": "1"}]))
            self.assertEqual(r["did"], "answered")
            self.assertIn("Not delivered yet: no session was reached.", r["say"])
            self.assertClean(logs, r["say"])

    def test_error_line_for_an_action_error_is_its_status_only(self):
        from ccd.daemon import ActionError
        self.assertEqual(notify.error_line(ActionError(409, f"herdr refused: {WORDS}")), "refused, HTTP 409")
        self.assertEqual(notify.error_line(ActionError(900, WORDS)), notify.UNEXPECTED)     # not a status: no number


if __name__ == "__main__":
    unittest.main()
