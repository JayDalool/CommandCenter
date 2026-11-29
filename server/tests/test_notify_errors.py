"""CC-106: Slack and Socket Mode failures are written as a fixed class, never as the error's own text.

Every value below is made up. Each leak test first checks that the expected clean line IS recorded (so a test that
captured nothing cannot pass) and then that none of the markers is in any sink: the status, GET /api/notify, every
stored event and every log record formatted with its traceback."""
import ast
import asyncio
import contextlib
import email.message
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
        fmt = logging.Formatter()
        outer = self

        class H(logging.Handler):
            def emit(self, record):
                outer.records.append(record)
                outer.lines.append(fmt.format(record))
        self.handler = H(level=logging.DEBUG)

    def __enter__(self):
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

    def text(self):
        return "\n".join(self.lines)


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
        # the guard sits inside the connection, so the loop itself stays up
        self.assertEqual(self.n.status["socket"], "connected")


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
                w, _ = web(**answers)
                self._upload(w, lead)
                want = line if line.startswith("slack file") else f"slack file: {line}"
                self.assertRecorded(logs, want)
                self.assertClean(logs, json.dumps(self.slack.posts))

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
                self.assertEqual(str(c.exception), f"chat.postMessage: {type(err).__name__}")
                self.assertClosed(c)
                w, _ = web(**{"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/u",
                                                             "file_id": "F1"}, "u": err})
                with self.assertRaises(notify.SlackError) as c:
                    w.upload("CCC", "9.0", "a.md", b"x")
                self.assertEqual(str(c.exception), f"file upload: {type(err).__name__}")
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
        for value, want in (("7", 7), (MARK, 1), ("-5", 0), ("99999", 30), (None, 1), ("2.5", 1), ("", 1)):
            with self.subTest(str(value)), mock.patch.object(notify.time, "sleep", waits.append):
                waits.clear()
                w, _ = web(**{"chat.postMessage": [http429(value), {"ok": True, "ts": "1.0"}]})
                self.assertEqual(w.post("CCC", "hi")["ts"], "1.0")      # a good header still retries
                self.assertEqual(waits, [want])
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

    def test_each_loop_goes_on_with_the_line_set_and_no_text_anywhere(self):
        from websockets.exceptions import InvalidURI
        err = InvalidURI(URL, WORDS)
        with Logs() as logs:
            async def boom():
                raise err
            self.n.check_needs = boom
            run(self.n.tick())                                              # nothing raised
            self.assertGoesOn(logs, "notify tick: InvalidURI")

            async def bad_event(ev):
                self.d._stopping = True
                raise err
            q = asyncio.Queue()
            q.put_nowait({})
            self.d.subscribe, self.d.unsubscribe = (lambda: q), (lambda q: None)
            self.n.on_event = bad_event
            run(self.n.event_loop())
            self.d._stopping = False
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
                run(self.n.socket_loop(connect=connect))
            self.d._stopping = False
            self.assertEqual(len(calls), 2)                                 # the loop survived the failed write
            self.assertGoesOn(logs, "slack socket: InvalidURI")

    def test_the_failed_write_does_not_chain_the_error(self):
        try:
            try:
                raise ValueError(WORDS)
            except ValueError as e:
                self.n._fail("x", e)
                raise
        except ValueError as e:
            self.assertIsNone(e.__context__)
            self.assertNotIn("No space", "".join(traceback.format_exception(e)))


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
            ("channels", lambda w: w.channels(), {"conversations.list": {"ok": True, "channels": [{"id": "C1"}]}},
             "conversations.list: unexpected answer"),
            ("channels2", lambda w: w.channels(), {"conversations.list": {"ok": True, "channels": 5}},
             "conversations.list: unexpected answer"),
            ("socket", lambda w: w.socket_url(), {"apps.connections.open": {"ok": True}},
             "apps.connections.open: unexpected answer"),
            ("socket2", lambda w: w.socket_url(), {"apps.connections.open": {"ok": True, "url": 5}},
             "apps.connections.open: unexpected answer"),
            ("post", lambda w: w.post("CCC", "x"), {"chat.postMessage": Resp(b"[1]")},
             "chat.postMessage: unreadable answer"),
        ]
        for name, fn, answers, line in cases:
            with self.subTest(name):
                w, _ = web(**answers)
                with self.assertRaises(notify.SlackError) as c:
                    fn(w)
                self.assertEqual(str(c.exception), line)
                self.assertIsNone(c.exception.__cause__)
                self.assertTrue(c.exception.__context__ is None or c.exception.__suppress_context__)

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
        self.assertEqual(notify.error_line(Raises()), "Raises")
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
        self.assertEqual(notify.error_line(Hostile(WORDS)), "Hostile")
        n, d, _, _ = make(settings={"slack": True})
        n._fail("notify tick", Hostile(WORDS))
        self.assertEqual(n.status["lastError"], "notify tick: Hostile")

    def test_a_slack_error_keeps_its_own_words_and_each_class_its_line(self):
        n, d, _, _ = make(settings={"slack": True})
        for what, e, want in (
                ("slack socket", OSError(111, "x"), "slack socket: ConnectionRefusedError 111"),
                ("slack dm", notify.SlackError("chat.postMessage: invalid_auth"), "slack dm: chat.postMessage: invalid_auth"),
                ("slack dm", notify.SlackError("chat.postMessage: TimeoutError"), "slack dm: chat.postMessage: TimeoutError"),
                ("slack file", notify.SlackError("file upload: HTTP 500"), "slack file: file upload: HTTP 500")):
            n._fail(what, e)
            self.assertEqual(n.status["lastError"], want)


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


class Runbook(unittest.TestCase):
    def test_the_runbook_names_each_line_this_file_expects(self):
        text = (pathlib.Path(__file__).resolve().parents[2] / "docs" / "runbooks" / "slack-and-ntfy.md").read_text()
        for line in ("slack socket: InvalidStatus 403", "ConnectionRefusedError 111", "slack dm: chat.postMessage: invalid_auth",
                     "missing_scope", "not_allowed_token_type", "not_in_channel", "unknown error", "unreadable answer",
                     "no Slack upload URL", "slack file:", "notify tick:", "notify event:", "InvalidURI"):
            self.assertIn(line, text)


# ---- the guards: _fail and SlackError may only be given words ccd chose ---------------------------------------

# Second arguments of _fail that are not the caught exception: ccd's own fixed lines (release mail, ntfy's class).
FAIL_LINES = {
    ("notify.py", "type(e).__name__"),
    ("releasemail.py", "f'{p}: may not have been sent (ccd stopped during the send)'"),
    ("releasemail.py", "f'{p}: {type(e).__name__}'"),
    ("releasemail.py", "f'{p}: {error}'"),
    ("releasemail.py", "f'{p}: {e.what}'"),
    ("releasemail.py", "error"),
    ("releasemail.py", "e.what"),
}
# What a SlackError message may interpolate: a method name, an HTTP code made an int, a class name, a file or a channel.
SLACK_ERROR_PARTS = {"method", "_small_int(e.code, 100, 599) or 0", "type(e).__name__", "p.name", "name",
                     "slack_code(out.get('error'))"}
SLACK_ERROR_NAMES = {"SECRET_FILE"}


def _handlers(tree):
    """Each node with the name bound by the nearest except clause around it (None when there is none)."""
    out = {}

    def walk(node, bound):
        out[node] = bound
        for child in ast.iter_child_nodes(node):
            walk(child, node.name if isinstance(node, ast.ExceptHandler) else bound)
    walk(tree, None)
    return out


def fail_violations(src, filename="notify.py"):
    tree = ast.parse(src)
    bound = _handlers(tree)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_fail":
            arg = node.args[1] if len(node.args) > 1 else None
            ok = arg is not None and ((isinstance(arg, ast.Name) and arg.id == bound.get(node))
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


class Guards(unittest.TestCase):
    CCD = pathlib.Path(__file__).resolve().parent.parent / "ccd"

    def test_no_fail_call_in_ccd_gets_anything_but_the_caught_exception_or_a_listed_line(self):
        for path in sorted(self.CCD.glob("*.py")):
            self.assertEqual(fail_violations(path.read_text(), path.name), [], path.name)
        # The list is not stale: every entry is still used.
        used = {(p.name, ast.unparse(n.args[1])) for p in self.CCD.glob("*.py")
                for n in ast.walk(ast.parse(p.read_text()))
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "_fail"}
        self.assertTrue(FAIL_LINES <= used, FAIL_LINES - used)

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
        # a name that an OUTER handler bound is not the caught exception of an inner one
        nested = wrap.format('self._fail("x", err)').replace("Exception as e", "Exception as err")
        self.assertEqual(fail_violations(nested), [])
        self.assertTrue(fail_violations("def f(self, e):\n    self._fail('x', e)\n"))

    def test_slack_error_messages_interpolate_only_what_ccd_chose(self):
        for path in sorted(self.CCD.glob("*.py")):
            self.assertEqual(slack_error_violations(path.read_text()), [], path.name)
        for src in ('raise SlackError(str(e))', 'raise SlackError(f"x {e}")', 'raise SlackError(f"x {out}")',
                    'raise SlackError("x %s" % y)', 'raise SlackError(out.get("error"))', 'raise SlackError(f"{e!r}")',
                    'raise SlackError(f"{method:>{e}}")', 'raise SlackError("x".format(e))', 'raise SlackError(e.args[0])'):
            with self.subTest(src):
                self.assertTrue(slack_error_violations(src), src)
        self.assertEqual(slack_error_violations('raise SlackError(f"{method}: {type(e).__name__}")'), [])


if __name__ == "__main__":
    unittest.main()
