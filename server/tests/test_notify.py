"""Slack and ntfy (ccd/notify.py): off by default, quiet hours, client redaction, Jay-only replies, and the fixed
limit on what a Slack reply may approve."""
import asyncio
import datetime
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse
from zoneinfo import ZoneInfo

from ccd import notify, security
from ccd.daemon import ActionError, Daemon
from ccd.pipeline import plan_digest
from ccd.store import Store
from ccd.tasks import TaskError, TaskStore

from .helpers import cfg, legacy_plan

JAY = "U0JAY0001"
TZ = ZoneInfo("America/Winnipeg")


def at(hh, mm=0, day=12):
    return datetime.datetime(2026, 11, day, hh, mm, tzinfo=TZ).timestamp()


class FakeSlack:
    def __init__(self):
        self.posts = []
        self.uploads = []
        self.upload_error = None
        self.n = 0
        self.scopes = None          # as SlackWeb before its first call: the token's scopes are not known yet

    def post(self, channel, text, thread_ts=None, as_=None, broadcast=False):
        self.n += 1
        self.posts.append({"channel": channel, "text": text, "thread": thread_ts, "ts": f"{self.n}.0", "as": as_,
                           "broadcast": broadcast})
        return {"ok": True, "ts": f"{self.n}.0"}

    def upload(self, channel, thread_ts, name, data):
        if self.upload_error:
            raise notify.SlackError(self.upload_error)
        self.uploads.append({"channel": channel, "thread": thread_ts, "name": name, "data": data})
        return {"ok": True}

    def channels(self):
        return {"cto": "CCTO", "commandcenter": "CCC", "samvision": "CSV", "gyst": "CGY", "mfe": "CMF"}

    def dm(self, user):
        return "DJAY"

    def socket_url(self):
        return "wss://example.invalid/socket"


class SlackWebRequests(unittest.TestCase):
    """What ccd sends to Slack's Web API. Slack ignores a JSON body on a read method: conversations.list sent as JSON
    ran with its defaults and listed public channels only, so ccd never found its private project channels."""

    def setUp(self):
        self.sent = []
        self.pages = [{"ok": True, "channels": [{"name": "commandcenter", "id": "CCC"}],
                       "response_metadata": {"next_cursor": "page2"}},
                      {"ok": True, "channels": [{"name": "cto", "id": "CCTO"}], "response_metadata": {}}]

        test = self

        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.body).encode()

            @property
            def headers(self):
                return getattr(test, "headers", {})

        def opener(req, timeout=None):
            test.sent.append(req)
            return Resp(test.pages.pop(0) if "conversations.list" in req.full_url else {"ok": True, "ts": "1.0"})
        self.web = notify.SlackWeb("xoxb-test", opener=opener)

    def test_the_channel_list_is_asked_for_as_a_form_with_private_channels(self):
        self.assertEqual(self.web.channels(), {"commandcenter": "CCC", "cto": "CCTO"})
        self.assertEqual(len(self.sent), 2)
        for req in self.sent:
            self.assertEqual(req.get_header("Content-type"), "application/x-www-form-urlencoded")
            self.assertEqual(req.get_header("Authorization"), "Bearer xoxb-test")
        first = urllib.parse.parse_qs(self.sent[0].data.decode())
        self.assertEqual(first, {"types": ["private_channel,public_channel"], "exclude_archived": ["true"],
                                 "limit": ["200"]})
        self.assertEqual(urllib.parse.parse_qs(self.sent[1].data.decode())["cursor"], ["page2"])

    def test_the_tokens_scopes_are_read_and_a_post_can_carry_a_seats_name(self):
        self.headers = {"x-oauth-scopes": "chat:write, groups:read,chat:write.customize"}
        self.web.post("CCC", "plan recorded", thread_ts="9.0", as_=("Investigator", ":mag:"), broadcast=True)
        self.assertEqual(self.web.scopes, {"chat:write", "groups:read", "chat:write.customize"})
        self.assertEqual(json.loads(self.sent[0].data), {"channel": "CCC", "text": "plan recorded", "unfurl_links": False,
                                                         "unfurl_media": False, "thread_ts": "9.0",
                                                         "reply_broadcast": True, "username": "Investigator",
                                                         "icon_emoji": ":mag:"})

    def test_a_file_goes_by_slacks_external_upload_and_its_bytes_never_carry_the_token(self):
        answers = {"files.getUploadURLExternal": {"ok": True, "upload_url": "https://files.slack.com/upload/v1/ABC",
                                                  "file_id": "F123"},
                   "files.completeUploadExternal": {"ok": True, "files": [{"id": "F123"}]}}
        sent = self.sent

        class Resp:
            def __init__(self, body):
                self.body, self.headers = body, {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.body).encode()

        def opener(req, timeout=None):
            sent.append(req)
            return Resp(answers.get(req.full_url.rsplit("/", 1)[-1], {"ok": True}))
        self.web.open = opener
        self.web.upload("CCC", "9.0", "report.md", b"# Report\n")
        ask, put, done = self.sent
        self.assertEqual(urllib.parse.parse_qs(ask.data.decode()), {"filename": ["report.md"], "length": ["9"]})
        self.assertEqual((put.full_url, put.data, put.get_header("Authorization")),
                         ("https://files.slack.com/upload/v1/ABC", b"# Report\n", None))
        self.assertEqual(urllib.parse.parse_qs(done.data.decode()), {
            "files": ['[{"id": "F123", "title": "report.md"}]'], "channel_id": ["CCC"], "thread_ts": ["9.0"]})
        self.assertEqual(done.get_header("Authorization"), "Bearer xoxb-test")
        self.sent.clear()
        answers["files.getUploadURLExternal"]["upload_url"] = "https://files.example.com/upload"
        with self.assertRaises(notify.SlackError):
            self.web.upload("CCC", "9.0", "report.md", b"# Report\n")
        self.assertEqual(len(self.sent), 1)                     # the bytes went nowhere

    def test_a_post_is_still_json(self):
        self.web.post("CCC", "hello", thread_ts="9.0")
        req = self.sent[0]
        self.assertTrue(req.get_header("Content-type").startswith("application/json"))
        self.assertEqual(json.loads(req.data), {"channel": "CCC", "text": "hello", "unfurl_links": False,
                                                "unfurl_media": False, "thread_ts": "9.0"})


class FakeDaemon:
    """Just what the notifier calls."""

    def __init__(self, store):
        self.store = store
        self.events = []
        self.needs_list = []
        self.blocked = []
        self.questions = {}
        self.answered = []
        self.confirmed = []
        self.delivered = []
        self.plans = {}
        self.reviews = {}
        self.work = {}
        self.merged = []
        self.ready = {}         # project -> merge_batch's ready rows, in the production shape
        self.deploys = []
        self._stopping = False
        self.tasks = None

    def state(self):
        return {"needs": list(self.needs_list), "blocked": list(self.blocked), "projects": []}

    def _event(self, source, kind, text="", **kw):
        self.events.append((kind, text, kw))

    def _projects(self):
        return [{"key": k} for k in ("commandcenter", "samvision", "gyst", "mfe", "gauzemate")]

    def merge_batch(self, project, keys=None):
        return list(self.ready.get(project, [])), []

    def usage_state(self):
        return {"available": True, "budgets": [{"project": "samvision", "monthlyUsd": 200, "spentUsd": 41.2}],
                "byProject": [{"key": "gyst", "costUsd": 3.0}]}

    def task_get(self, key):
        return {"title": "Decision title"}

    def task_work(self, key):
        return dict({"questions": self.questions.get(key, []), "plan": self.plans.get(key) or {},
                     "planReview": self.reviews.get(key)}, **self.work.get(key, {}))

    async def task_answers(self, key, body, actor="jay", developer=False, via=None):
        self.answered.append((key, body, actor, developer, via))
        done = {a["id"] for a in body["answers"]}
        for q in self.questions.get(key, []):
            if q["id"] in done:
                q["answer"] = "x"
        return {"delivered": True}

    async def slack_confirm(self, key, gate, plan_hash=None):
        self.confirmed.append((key, gate))
        self.plan_hash = plan_hash
        return {"delivered": True, "work": self.work.get(key, {})}

    async def slack_unblock(self, key, op, reason):
        self.unblocked = getattr(self, "unblocked", []) + [(key, op, reason)]
        return {"delivered": True}

    async def slack_merge(self, key, head):
        self.merged.append((key, head))
        return {"merging": [{"key": key, "head": head}], "skipped": []}

    async def slack_deploy(self, key, plan_hash):
        self.deploys.append((key, plan_hash))
        return {"delivered": True}

    async def slack_ask_back(self, key, text):
        self.asked_back = getattr(self, "asked_back", []) + [(key, text)]
        return getattr(self, "ask_back_result", {"delivered": True, "reason": None})

    async def deliver_to_lead(self, conversation, text, *, via="slack", ref=None, author="jay", verified_jay=False,
                              top_level=False, slack_verified=False):
        self.delivered.append((conversation, text, via, ref, author))
        self.top_levels = getattr(self, "top_levels", []) + [top_level]
        return {"ok": True, "message": {"id": 7}, "delivery": "nudged"}


class QueuedWording(unittest.TestCase):
    def test_a_queued_reply_never_says_sent(self):
        """CC-176: queued means the lead was not told; the Slack reply says so and how to retry."""
        n, d, slack, pushes = make()
        for delivery, expect_sent in (("queued", False), ("nudged", True)):
            async def deliver(*a, _x=delivery, **k):
                return {"ok": True, "message": {"id": 7}, "delivery": _x}
            d.deliver_to_lead = deliver
            r = asyncio.run(n.to_lead("cto", "2", None))
            self.assertEqual("Sent" in r["say"], expect_sent, r["say"])
            if not expect_sent:
                self.assertIn("Not delivered yet", r["say"])
                self.assertIn("15 minutes", r["say"])
            else:
                self.assertEqual(r["say"], "Sent to the CTO.")


def make(clock=None, settings=None, conf=None, ntfy_url="https://ntfy.sh/topic-abcdef"):
    store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
    d = FakeDaemon(store)
    slack = FakeSlack()
    pushes = []
    c = {"ntfy_url": ntfy_url, "notify": {"slack": dict({"jay_member_id": JAY}, **(conf or {}))}}
    n = notify.Notifier(d, c, slack=slack, ntfy=lambda url, title, link=None: pushes.append((url, title, link)),
                        clock=clock or (lambda: at(12)), env_path=os.path.join(tempfile.mkdtemp(), "none.env"))
    n.daily["summary"] = notify.local_day(n.settings, n.clock())   # summaries have their own tests
    if settings is not None:
        n.update_settings(settings)
    return n, d, slack, pushes


def run(coro):
    return asyncio.run(coro)


async def call_fake_slack(fn, *args):
    return fn(*args)


def need(ref="SV-1", kind="gate", gate="merge", project="samvision", text="Ready to merge: Valuation table"):
    return {"project": project, "ref": ref, "kind": kind, "gate": gate, "text": text}


class Settings(unittest.TestCase):
    def test_everything_is_off_until_jay_switches_it_on(self):
        n, d, slack, pushes = make()
        self.assertEqual((n.settings["slack"], n.settings["ntfy"]), (False, False))
        d.needs_list = [need()]
        run(n.tick())
        d.needs_list = [need(), need("SV-2")]
        run(n.tick())
        run(n.summaries(force=True))
        self.assertEqual((slack.posts, pushes), ([], []))

    def test_settings_are_validated_and_survive_a_restart(self):
        n, d, _, _ = make()
        for bad in ({"slack": "yes"}, {"quietStart": "25:00"}, {"timezone": "Mars/Base"}, {"replyScope": "everything"},
                    {"token": "x"}):
            with self.assertRaises(ValueError):
                n.update_settings(bad)
        n.update_settings({"slack": True, "quietStart": "23:30", "quietEnd": "06:15"})
        again = notify.Notifier(d, {"notify": {}}, slack=FakeSlack())
        self.assertEqual((again.settings["slack"], again.settings["quietStart"], again.settings["quietEnd"]),
                         (True, "23:30", "06:15"))

    def test_quiet_hours_cross_midnight(self):
        s = dict(notify.SETTINGS_DEFAULTS)
        self.assertTrue(notify.in_quiet(s, at(22, 0)))
        self.assertTrue(notify.in_quiet(s, at(3, 0)))
        self.assertFalse(notify.in_quiet(s, at(7, 0)))
        self.assertFalse(notify.in_quiet(s, at(21, 59)))
        self.assertFalse(notify.in_quiet(dict(s, quietStart="07:00", quietEnd="07:00"), at(3, 0)))

    def test_public_state_never_carries_a_token_or_the_ntfy_url(self):
        n, _, _, _ = make()
        body = json.dumps(n.public())
        self.assertNotIn("ntfy.sh", body)
        self.assertNotIn("topic-abcdef", body)
        self.assertTrue(n.public()["configured"]["ntfy"])

    def test_a_test_reports_each_channel_and_clears_an_old_error(self):
        n, _, slack, pushes = make(settings={"slack": True, "ntfy": True})
        n.status["lastError"] = "slack #gyst: the bot is not in #gyst"
        r = run(n.send_test())
        self.assertEqual((r["slack"], r["ntfy"], r["status"]["lastError"]), (True, True, None))
        self.assertEqual((len(slack.posts), len(pushes)), (1, 1))
        n.update_settings({"ntfy": False})
        n._ntfy = None
        r = run(n.send_test())
        self.assertEqual((r["slack"], r["ntfy"]), (True, False))

    def test_a_reply_to_the_test_says_it_arrived_and_goes_to_no_one(self):
        n, d, slack, _ = make(settings={"slack": True})
        run(n.send_test())
        ts = slack.posts[-1]["ts"]
        r = run(n.on_slack({"event": {"type": "message", "user": JAY, "text": "hello", "channel": "DJAY", "ts": "60.0",
                                      "thread_ts": ts}}))
        self.assertEqual(r["did"], "test_reply")
        self.assertEqual((slack.posts[-1]["thread"], slack.posts[-1]["text"]),
                         (ts, "Got it: your Slack replies reach CommandCenter. This reply went to no one else."))
        self.assertEqual(d.delivered, [])                                   # not to the CTO

    def test_test_thread_survives_pruning_and_restart(self):
        n, d, slack, _ = make(settings={"slack": True})
        n._call = call_fake_slack

        async def exercise():
            await n.send_test()
            test_ts = slack.posts[-1]["ts"]
            for _ in range(notify.THREADS_MAX + 5):
                await n.post("dm", "ordinary", item={"type": "need"})
            self.assertEqual(len(n.threads), notify.THREADS_MAX + 1)
            self.assertNotIn("DJAY:6.0", n.threads)
            self.assertIn("DJAY:7.0", n.threads)
            restarted = notify.Notifier(d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=slack)
            restarted._call = call_fake_slack
            for current in (n, restarted):
                for text in ("hello", "1", "305 1", "questions", "merge"):
                    r = await current.on_slack({"event": {"type": "message", "user": JAY, "text": text,
                        "channel": "DJAY", "ts": f"reply.{slack.n}", "thread_ts": test_ts}})
                    self.assertEqual(r["did"], "test_reply")
                    self.assertEqual(slack.posts[-1]["thread"], test_ts)
                    self.assertIn("Got it", slack.posts[-1]["text"])
            self.assertEqual((d.answered, d.delivered, d.confirmed, d.merged, d.deploys), ([], [], [], [], []))

        run(exercise())

    def test_failed_acknowledgment_still_records_the_test_reply(self):
        n, d, slack, _ = make(settings={"slack": True})
        n._call = call_fake_slack
        run(n.send_test())
        ts = slack.posts[-1]["ts"]

        def refused(*args):
            raise notify.SlackError("chat.postMessage: invalid_auth")

        slack.post = refused
        r = run(n.on_slack({"event": {"type": "message", "user": JAY, "text": "hello",
                                      "channel": "DJAY", "ts": "60.0", "thread_ts": ts}}))
        self.assertEqual(r["did"], "test_reply")
        self.assertEqual([kind for kind, *_ in d.events][-2:], ["notify.slack_reply", "notify.failed"])
        self.assertEqual(d.delivered, [])

    def test_a_failed_push_is_reported_as_failed(self):
        n, _, _, _ = make(settings={"ntfy": True})

        def boom(*a, **k):
            raise OSError("down")
        n._ntfy = boom
        r = run(n.send_test())
        self.assertEqual((r["slack"], r["ntfy"]), (False, False))
        self.assertIn("ntfy", r["status"]["lastError"])

    def test_slack_env_must_be_owner_only(self):
        p = os.path.join(tempfile.mkdtemp(), "slack.env")
        with open(p, "w") as f:
            f.write("SLACK_BOT_TOKEN=xoxb-1111111111-abcdef\nSLACK_APP_TOKEN=xapp-1-A111-222-abcdef\n")
        os.chmod(p, 0o644)
        with self.assertRaises(notify.SlackError):
            notify.read_env(p)
        os.chmod(p, 0o600)
        self.assertEqual(notify.read_env(p)["SLACK_APP_TOKEN"], "xapp-1-A111-222-abcdef")

    def test_slack_env_may_not_be_a_link(self):
        d = tempfile.mkdtemp()
        real = os.path.join(d, "real.env")
        with open(real, "w") as f:
            f.write("SLACK_BOT_TOKEN=xoxb-1\n")
        os.chmod(real, 0o600)
        link = os.path.join(d, "slack.env")
        os.symlink(real, link)
        with self.assertRaises(notify.SlackError):
            notify.read_env(link)

    def test_env_reader_refuses_each_bad_kind_and_never_reads_a_swapped_file(self):
        # CC-091: type and mode are checked on the one open descriptor, so a swap after the open changes nothing.
        d = tempfile.mkdtemp()
        p = os.path.join(d, "slack.env")

        def plain(path, text, mode):
            with open(path, "w") as f:
                f.write(text)
            os.chmod(path, mode)

        os.mkdir(p)
        with self.assertRaisesRegex(notify.SlackError, "regular file"):
            notify.read_env(p)
        os.rmdir(p)
        os.mkfifo(p, 0o600)
        with self.assertRaisesRegex(notify.SlackError, "regular file"):
            notify.read_env(p)
        os.unlink(p)
        plain(os.path.join(d, "real"), "K=v\n", 0o600)
        os.symlink(os.path.join(d, "real"), p)
        with self.assertRaisesRegex(notify.SlackError, "not a link"):
            notify.read_env(p)
        os.unlink(p)
        plain(p, "K=v\n", 0o644)
        with self.assertRaisesRegex(notify.SlackError, "chmod 600"):
            notify.read_env(p)

        real_open = os.open

        def swap_after_open(new_text, new_mode):
            def opener(path, *a, **kw):
                fd = real_open(path, *a, **kw)
                os.unlink(p)
                plain(p, new_text, new_mode)
                return fd
            return opener

        # A good file replaced by a bad one after the open: the open descriptor's content is what is read.
        plain(p, "K=original\n", 0o600)
        with mock.patch.object(os, "open", swap_after_open("K=swapped\n", 0o644)):
            self.assertEqual(notify.read_env(p), {"K": "original"})
        # A 0644 file swapped for a clean 0600 one after the open is still refused.
        plain(p, "K=original\n", 0o644)
        with mock.patch.object(os, "open", swap_after_open("K=swapped\n", 0o600)):
            with self.assertRaisesRegex(notify.SlackError, "chmod 600"):
                notify.read_env(p)

    def test_slack_tokens_are_redacted(self):
        text, n = security.redact("bot xoxb-1111111111-abcdef app xapp-1-A111-222-abcdef")
        self.assertEqual(n, 2)
        self.assertNotIn("xapp-1", text)


class Needs(unittest.TestCase):
    def on(self, **kw):
        return make(settings={"slack": True, "ntfy": True}, **kw)

    def test_first_tick_is_a_baseline_then_each_new_item_is_one_dm_and_one_push(self):
        n, d, slack, pushes = self.on()
        d.needs_list = [need("SV-1")]
        run(n.tick())
        self.assertEqual(slack.posts, [])               # what already waited is in the morning summary
        d.needs_list = [need("SV-1"), need("SV-2", "questions", None, text="Claude needs 1 answer: Comps")]
        d.questions["SV-2"] = [{"id": 5, "text": "Use last year's comps?", "kind": "yesno", "answer": None}]
        run(n.tick())
        run(n.tick())                                   # no repeat
        self.assertEqual(len(slack.posts), 1)
        dm = slack.posts[0]
        self.assertEqual(dm["channel"], "DJAY")
        self.assertIn("Use last year's comps?", dm["text"])
        self.assertIn("http://localhost:7777/#/tasks/SV-2", dm["text"])
        self.assertEqual(pushes, [("https://ntfy.sh/topic-abcdef", "SamVision: Questions · SV-2",
                                   "http://localhost:7777/#/tasks/SV-2")])

    def test_client_project_carries_only_ids_and_a_risk_line(self):
        n, d, slack, pushes = self.on()
        run(n.tick())
        d.needs_list = [need("GM-4", "questions", None, "gauzemate", "Claude needs 2 answers: Patient intake form")]
        d.questions["GM-4"] = [{"id": 1, "text": "Store the clinic's patient IDs?", "kind": "text", "answer": None}]
        run(n.tick())
        text = slack.posts[0]["text"]
        self.assertIn("GM-4", text)
        self.assertIn("Risk:", text)
        self.assertNotIn("Patient", text)
        self.assertNotIn("clinic", text)
        self.assertEqual(pushes[0][1], "GauzeMate: GM-4 needs you")

    def test_quiet_hours_hold_the_dm_and_push_until_morning(self):
        now = [at(23)]
        n, d, slack, pushes = make(clock=lambda: now[0], settings={"slack": True, "ntfy": True})
        run(n.tick())
        d.needs_list = [need("SV-9")]
        run(n.tick())
        self.assertEqual((slack.posts, pushes), ([], []))
        now[0] = at(7, 1, day=13)
        n.daily["summary"] = "2026-11-13"               # keep the summary out of this test
        run(n.check_needs())
        self.assertIn("quiet hours", slack.posts[0]["text"])
        self.assertIn("SV-9", slack.posts[1]["text"])
        self.assertEqual(len(pushes), 1)

    def test_an_item_resolved_overnight_is_not_sent_in_the_morning(self):
        now = [at(23)]
        n, d, slack, _ = make(clock=lambda: now[0], settings={"slack": True})
        run(n.tick())
        d.needs_list = [need("SV-9")]
        run(n.check_needs())
        d.needs_list = []
        now[0] = at(8, day=13)
        run(n.check_needs())
        self.assertEqual(slack.posts, [])


class Summaries(unittest.TestCase):
    def test_owner_summary_in_cto_and_technical_summary_per_project_once_a_day(self):
        now = [at(7, 5)]
        n, d, slack, _ = make(clock=lambda: now[0], settings={"slack": True})
        n.daily = {}
        d.needs_list = [need("SV-1"), need("GM-2", project="gauzemate")]
        run(n.summaries())
        run(n.summaries())                              # once a day
        chans = [p["channel"] for p in slack.posts]
        self.assertEqual(chans, ["CCTO", "CCC", "CSV", "CGY", "CMF"])
        owner = slack.posts[0]["text"]
        self.assertIn("SamVision*: 0 shipped, 0 deployed, 1 waiting on you, $41 of $200 this month", owner)
        self.assertIn("client: details in CommandCenter", owner)
        self.assertIn("2 items wait on you", owner)
        self.assertIn("Waiting on Jay: 1 (SV-1)", slack.posts[2]["text"])
        now[0] = at(6, 59, day=13)
        run(n.summaries())
        self.assertEqual(len(slack.posts), 5)


def ready_row(key="CC-1", title="Evening list", pr="JayDalool/CommandCenter#141"):
    """merge_batch's production row: the ticket's real title, not the merge-gate reason."""
    return {"key": key, "title": title, "pr": pr, "head": "a" * 40, "gate": "merge"}


class MergeList(unittest.TestCase):
    """CC-084: one DM at 18:00 Winnipeg listing the PRs ready to merge."""

    def setUp(self):
        self.now = [at(18, 1)]
        self.n, self.d, self.slack, _ = make(clock=lambda: self.now[0], settings={"slack": True})
        self.n.daily = {"summary": notify.local_day(self.n.settings, self.now[0])}
        self.n.seen = set()     # the first tick's baseline is not what this test is about
        # Needs Jay carries the gate reason as its text and swaps a gate for an open question; neither may leak in.
        self.d.needs_list = [need("CC-1", text="Ready to merge: PR approved and green"),
                             need("CC-2", "questions", None, text="Claude needs 1 answer: x"),
                             need("CC-3", kind="gate", gate="plan", text="Plan needs approval: y")]
        self.d.ready = {"commandcenter": [ready_row()]}

    def lists(self):
        return [p for p in self.slack.posts if "ready to merge:" in p["text"]]

    def test_lists_ready_prs_with_key_title_and_link(self):
        run(self.n.merge_list())
        self.assertEqual(len(self.lists()), 1)
        text = self.lists()[0]["text"]
        self.assertIn("1 PR ready to merge", text)
        self.assertIn("CC-1 Evening list", text)
        self.assertIn("https://github.com/JayDalool/CommandCenter/pull/141", text)
        self.assertNotIn("CC-2", text)
        self.assertNotIn("CC-3", text)
        self.assertNotIn("approved and green", text)

    def test_a_ready_ticket_with_no_merge_gate_in_needs_jay_is_listed(self):
        self.d.needs_list = []      # e.g. an open question replaced its gate
        run(self.n.merge_list())
        self.assertIn("CC-1 Evening list", self.lists()[0]["text"])

    def test_a_client_project_keeps_its_details_out(self):
        # An active client project (GauzeMate is paused, so it cannot stand in for one).
        self.n.conf["client_projects"] = ["samvision"]
        self.d.ready = {"samvision": [ready_row("SV-1", "Secret client work", "JayDalool/SV#5")]}
        run(self.n.merge_list())
        text = self.lists()[0]["text"]
        self.assertIn("SV-1 (client project: details in CommandCenter)", text)
        self.assertNotIn("Secret", text)
        self.assertNotIn("github.com", text)

    def test_a_day_with_only_paused_project_prs_sends_nothing(self):
        """The Merge ready dialog hides paused projects; a digest listing them offers what Jay cannot merge."""
        self.d.ready = {"gauzemate": [ready_row("GM-1", "Paused work", "JayDalool/GM#5")]}
        run(self.n.merge_list())
        self.assertEqual(self.lists(), [])

    def test_a_paused_project_is_left_out_of_a_list_with_other_prs(self):
        self.d.ready["gauzemate"] = [ready_row("GM-1", "Paused work", "JayDalool/GM#5")]
        run(self.n.merge_list())
        text = self.lists()[0]["text"]
        self.assertIn("1 PR ready to merge", text)
        self.assertNotIn("GM-1", text)

    def test_it_runs_at_18_winnipeg_whatever_the_notification_timezone(self):
        self.n.update_settings({"timezone": "Asia/Tokyo"})
        self.n.daily = {}
        self.now[0] = at(17, 59)
        run(self.n.merge_list())
        self.assertEqual(self.lists(), [])
        self.now[0] = at(18, 1)
        run(self.n.merge_list())
        run(self.n.merge_list())
        self.assertEqual(len(self.lists()), 1)
        self.assertEqual(self.n.daily["mergeList"], "2026-11-12")

    def test_a_long_queue_is_one_dm_of_whole_lines_that_counts_the_rest(self):
        self.d.ready = {"commandcenter": [ready_row(f"CC-{i}", "T" * 90, f"JayDalool/CommandCenter#{i}")
                                          for i in range(100, 160)]}
        run(self.n.merge_list())
        self.assertEqual(len(self.lists()), 1)
        text = self.lists()[0]["text"]
        self.assertTrue(text.startswith("60 PRs ready to merge:"))
        self.assertLess(len(text), notify.POST_LIMIT)
        shown = [x for x in text.split("\n") if x.startswith("- ")]
        self.assertTrue(all(x.count("<") == x.count(">") == 1 for x in shown))
        self.assertIn(f"+{60 - len(shown)} more", text)

    def test_nothing_ready_sends_nothing(self):
        self.d.ready = {}
        run(self.n.merge_list())
        self.assertEqual(self.slack.posts, [])

    def test_before_18_sends_nothing(self):
        self.now[0] = at(17, 59)
        run(self.n.merge_list())
        self.assertEqual(self.slack.posts, [])

    def test_once_per_evening_even_after_a_restart(self):
        run(self.n.merge_list())
        run(self.n.merge_list())
        self.now[0] = at(18, 30)
        run(self.n.merge_list())
        self.assertEqual(len(self.lists()), 1)
        # A new Notifier over the same store is a ccd restart: the day is remembered.
        again = notify.Notifier(self.d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=self.slack,
                                clock=lambda: self.now[0], env_path=self.n.env_path)
        again.settings["slack"] = True
        run(again.merge_list())
        self.assertEqual(len(self.lists()), 1)

    def test_next_evening_sends_again(self):
        run(self.n.merge_list())
        self.now[0] = at(18, 0, day=13)
        run(self.n.merge_list())
        self.assertEqual(len(self.lists()), 2)

    def test_slack_off_sends_nothing(self):
        self.n.update_settings({"slack": False})
        run(self.n.merge_list())
        self.assertEqual(self.slack.posts, [])

    def test_tick_sends_it(self):
        run(self.n.tick())
        self.assertEqual(len(self.lists()), 1)


class ReplyBase(unittest.TestCase):
    def setUp(self):
        self.n, self.d, self.slack, _ = make(settings={"slack": True})
        run(self.n.tick())

    def send(self, need_item, questions=None):
        if questions is not None:
            self.d.questions[need_item["ref"]] = questions
        self.d.needs_list = self.d.needs_list + [need_item]
        run(self.n.tick())
        return self.slack.posts[-1]["ts"]

    def reply(self, text, thread=None, user=JAY, channel="DJAY", **extra):
        self.n_replies = getattr(self, "n_replies", 0) + 1
        ev = dict({"type": "message", "user": user, "text": text, "channel": channel, "ts": f"99.{self.n_replies}"},
                  **extra)
        if thread:
            ev["thread_ts"] = thread
        return run(self.n.on_slack({"event": ev}))



class BareApprovals(ReplyBase):
    def plan(self, key="CC-83", project="commandcenter"):
        self.d.plans[key] = dict(Replies.PLAN)
        return dict(need(key, "gate", "plan", project), since=50.0)

    def test_one_shown_plan_and_reminders_are_one_decision(self):
        n = self.plan()
        self.send(n)
        run(self.n.send_need(n))
        result = self.reply("Approved cc-83!", channel="CCC")
        self.assertIn("Decision title", result["say"])
        self.assertIn("CommandCenter", self.slack.posts[-1]["text"])
        self.assertEqual(result["did"], "approved_plan")
        self.assertIn("CC-83", result["say"])
        self.assertIn("plan", result["say"])
        self.assertEqual(self.d.confirmed, [("CC-83", "plan")])
        self.assertEqual(self.d.delivered, [])

    def test_quoted_or_forwarded_words_never_approve_keyed_or_bare(self):
        # CC-083 (Codex p7 1): an approve in a quote block or with a forwarded attachment records nothing, keyed or
        # bare; the reply tells Jay to type it himself.
        n = self.plan()
        self.send(n)
        run(self.n.send_need(n))
        quote = [{"type": "rich_text", "elements": [{"type": "rich_text_quote", "elements": []}]}]
        cases = [("approve", {"blocks": quote}), ("approve CC-83", {"blocks": quote}),
                 ("approve", {"attachments": [{"text": "someone else's words"}]}),
                 ("approve CC-83", {"attachments": [{"text": "someone else's words"}]})]
        for text, extra in cases:
            with self.subTest(text=text, extra=sorted(extra)):
                result = self.reply(text, channel="CCC", **extra)
                self.assertEqual(result["did"], "quoted_approval")
                self.assertIn("Type approve KEY yourself", result["say"])
        self.assertEqual(self.d.confirmed, [])

    def test_an_older_shown_plan_still_approves_by_key_after_another_ticket_asks(self):
        # CC-083 (Codex p7 2, Jay's c7 wording): "approve A" records A when A's decision is still the one Jay was shown;
        # a question on another ticket B neither blocks it nor is touched by it.
        self.clock_at(at(12))
        a = self.plan("CC-83")
        self.send(a)
        run(self.n.send_need(a))
        self.after_plan(10)
        self.send(need("CC-90", "questions", None, "commandcenter"),
                  [{"id": 501, "text": "A or B?", "kind": "text", "answer": None}])
        result = self.reply("approve CC-83", channel="CCC")
        self.assertEqual(result["did"], "approved_plan")
        self.assertEqual(self.d.confirmed, [("CC-83", "plan")])
        self.assertEqual(self.d.answered, [])
        self.assertFalse(any(k == "CC-90" for k, *_ in self.d.confirmed))

    def test_a_release_thread_post_is_not_an_open_decision(self):
        # CC-083 (Codex p7 review, Opus finding 1): a CC-088 release-list post is not a decision Jay must answer, so a
        # bare approve lists only the real gate and never "unknown:release".
        self.send(self.plan())
        self.n.threads["CCC:1.0"] = {"type": "release", "project": "commandcenter", "at": 1.0}
        result = self.reply("approve")
        self.assertEqual(result["did"], "bare_approval_choice")
        self.assertNotIn("unknown:release", result["say"])
        self.assertIn("CC-83", result["say"])
        self.assertEqual(self.d.confirmed, [])

    def test_unshown_gate_makes_an_unnamed_approval_ambiguous(self):
        self.send(self.plan())
        self.d.needs_list.append(self.plan("CC-84"))
        for text in ("approve", "approve CC-84"):
            result = self.reply(text)
            self.assertEqual(result["did"], "bare_approval_choice")
            self.assertIn("CC-84", result["say"])
        self.assertEqual(self.d.confirmed, [])

    def test_only_bare_top_level_words_from_jay_are_considered(self):
        self.send(self.plan())
        for channel in ("DJAY", "CCC"):
            for text in ("yes", "ok", "go", "lgtm", "👍", "approve CC-83 CC-84"):
                self.assertEqual(self.reply(text, channel=channel)["did"], "lead_nudged")
        self.assertEqual(self.reply("approve", "other-thread")["did"], "lead_nudged")
        self.assertEqual(self.reply("approve", files=[{"id": "file"}])["did"], "lead_nudged")
        self.assertIsNone(self.reply("approve", user="OTHER"))
        self.assertEqual(self.d.confirmed, [])

    def test_named_reply_disambiguates_only_within_the_conversation(self):
        self.send(self.plan())
        self.send(self.plan("GYST-84", "gyst"))
        self.assertEqual(self.reply("approve")["did"], "bare_approval_choice")
        self.assertEqual(self.reply("approve GYST-84", channel="CCC")["did"], "bare_approval_choice")
        self.assertEqual(self.reply("approve GYST-84")["did"], "approved_plan")
        self.assertEqual(self.d.confirmed, [("GYST-84", "plan")])

    def test_replay_and_newer_lead_posts_cannot_approve(self):
        self.send(self.plan())
        self.assertNotEqual(self.reply("approve CC-83", ts="0.5", client_msg_id="old")["did"], "approved_plan")
        self.n.seen_events.clear()
        self.assertNotEqual(self.reply("approve CC-83", ts="0.5", client_msg_id="old")["did"], "approved_plan")
        self.n.lead_posts["cto"] = self.n.clock() + 1
        self.assertNotEqual(self.reply("approve CC-83")["did"], "approved_plan")   # a newer lead post refuses a keyed approve
        del self.n.lead_posts["cto"]
        self.assertEqual(self.reply("approve CC-83", client_msg_id="fresh")["did"], "approved_plan")
        self.assertIsNone(self.reply("approve CC-83", client_msg_id="fresh"))
        self.d.needs_list.clear()
        self.assertEqual(self.reply("approve")["did"], "bare_approval_choice")
        self.assertEqual(self.d.confirmed, [("CC-83", "plan")])

    def test_cto_messages_checks_the_candidate_projects_newer_lead_message(self):
        item = self.plan()
        self.send(item)
        self.d.chat = mock.Mock()
        now = self.n.clock()
        self.d.chat.last_lead_at.side_effect = lambda conv: now + 1 if conv == "commandcenter" else None
        self.d.messages_confirm = mock.AsyncMock(return_value={"delivered": True})
        result = run(self.n.match_bare_approve("approve CC-83", "cto", at=now + 2, via="messages"))
        self.assertEqual(result["did"], "bare_approval_choice")
        self.d.messages_confirm.assert_not_awaited()

    def test_a_lead_relay_stamps_lead_posts_and_a_ccd_relay_does_not(self):
        # Board finding 4: this stamp is what makes a later bare "approve" refuse; prove it end to end.
        self.send(self.plan())
        rows = {1: {"id": 1, "conversation": "commandcenter", "author": "ccd", "text": "pointer"},
                2: {"id": 2, "conversation": "commandcenter", "author": "agent:lead-commandcenter",
                    "text": "new decision"}}
        self.d.chat = mock.Mock()
        self.d.chat.get.side_effect = rows.get
        self.d.chat.last_lead_at.return_value = None
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 1}}))
        self.assertEqual(self.n.lead_posts, {})
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 2}}))
        self.assertIn("commandcenter", self.n.lead_posts)
        self.assertEqual(self.reply("approve", channel="CCC")["did"], "bare_approval_choice")
        self.assertEqual(self.d.confirmed, [])

    # CC-083 review (d9da4db): a lead relay waits for Slack's acknowledgement while Jay can already see the post.
    def lead_row(self, author="agent:lead-commandcenter"):
        self.d.chat = mock.Mock()
        self.d.chat.get.side_effect = {2: {"id": 2, "conversation": "commandcenter", "author": author,
                                           "text": "new decision"}}.get
        self.d.chat.last_lead_at.return_value = None

    def clock_at(self, value):
        self.now = value
        self.n.clock = lambda: self.now

    def relay_during(self, then, lose=False):
        """Run one lead relay, pause it after Slack has the post but before it is acknowledged, run `then()` there."""
        gate, seen = threading.Event(), threading.Event()
        real = self.slack.post

        def post(*a, **k):
            r = real(*a, **k)
            if seen.is_set():
                return r   # only the lead's post waits; ccd's own answers go straight through
            seen.set()
            gate.wait(5)
            if lose:
                raise notify.SlackError("timeout")
            return r

        self.slack.post = post

        async def go():
            task = asyncio.create_task(self.n.on_event({"source": "chat", "kind": "chat.reply",
                                                        "data": {"messageId": 2}}))
            while not seen.is_set():
                await asyncio.sleep(0.01)
            out = await then()
            gate.set()
            await task
            return out

        try:
            return run(go())
        finally:
            self.slack.post = real

    def approve_now(self):
        return self.n.on_slack({"event": {"type": "message", "user": JAY, "text": "approve CC-83", "channel": "CCC",
                                          "ts": "99.7"}})

    def test_a_pending_acknowledgement_blocks_a_bare_approval(self):
        self.clock_at(at(12))
        self.send(self.plan())
        self.lead_row()
        self.clock_at(at(12) + 10)
        result = self.relay_during(self.approve_now)
        self.assertEqual(result["did"], "bare_approval_choice")
        self.assertEqual(self.d.confirmed, [])
        self.assertEqual(self.n.lead_pending, {"commandcenter": 0, "slack:CCC": 0})
        self.assertEqual(self.reply("approve", channel="CCC")["did"], "bare_approval_choice")

    def test_a_pending_acknowledgement_in_a_threaded_reply_blocks_a_bare_approval(self):
        # The lead's answer can go into Jay's own thread (origin found) instead of the channel: same gap, same guard.
        self.clock_at(at(12))
        self.send(self.plan())
        self.lead_row()
        self.n.threads["msg:1"] = {"channel": "CCC", "ts": "42.0"}
        self.d.chat.get.side_effect = {2: {"id": 2, "conversation": "commandcenter", "replyTo": 1,
                                           "author": "agent:lead-commandcenter", "text": "new decision"}}.get
        self.clock_at(at(12) + 10)
        result = self.relay_during(self.approve_now)
        self.assertEqual(result["did"], "bare_approval_choice")
        self.assertEqual(self.d.confirmed, [])
        self.assertEqual(self.n.lead_posts["slack:CCC"], at(12) + 10)
        self.assertEqual(self.reply("approve", channel="CCC")["did"], "bare_approval_choice")

    def test_a_lost_acknowledgement_and_a_restart_still_block_it(self):
        self.clock_at(at(12))
        self.send(self.plan())
        self.lead_row()
        self.clock_at(at(12) + 10)
        self.relay_during(self.approve_now, lose=True)
        self.assertEqual(self.reply("approve", channel="CCC")["did"], "bare_approval_choice")
        # Stopped mid-relay: the persisted marker alone is enough to refuse after the restart.
        self.n.store.put("notify:lead_pending", ["commandcenter"])
        self.n.store.put("notify:lead_posts", {})
        self.clock_at(at(12) + 20)
        again = notify.Notifier(self.d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=self.slack,
                                clock=lambda: at(12) + 20, env_path=os.path.join(tempfile.mkdtemp(), "none.env"))
        self.assertEqual(again.lead_posts["commandcenter"], at(12) + 20)
        self.assertEqual(again.store.get("notify:lead_pending", [])[0], [])
        again.slack = lambda: self.slack
        result = run(again.on_slack({"event": {"type": "message", "user": JAY, "text": "approve CC-83", "channel": "CCC",
                                               "ts": "99.8"}}))
        self.assertEqual(result["did"], "bare_approval_choice")
        self.assertEqual(self.d.confirmed, [])

    def test_a_fresh_decision_after_the_lead_message_is_approved(self):
        self.clock_at(at(12))
        self.send(self.plan())
        self.lead_row()
        self.clock_at(at(12) + 10)
        self.relay_during(self.approve_now, lose=True)
        self.clock_at(at(12) + 20)
        self.d.needs_list = []
        self.send(self.plan("CC-85"))
        self.assertEqual(self.reply("approve CC-85", channel="CCC")["did"], "approved_plan")
        self.assertEqual(self.d.confirmed, [("CC-85", "plan")])

    def test_ccd_replies_never_block_a_bare_approval(self):
        self.clock_at(at(12))
        self.send(self.plan())
        self.lead_row(author="ccd")
        self.clock_at(at(12) + 10)
        result = self.relay_during(self.approve_now)
        self.assertEqual(result["did"], "approved_plan")
        self.assertEqual(self.n.lead_pending, {})
        self.assertEqual(self.d.confirmed, [("CC-83", "plan")])

    def test_no_plan_hash_or_shipping_or_client_gate_can_be_approved(self):
        self.n.update_settings({"replyScope": "all"})
        for gate in ("merge", "deploy", "plan"):
            self.d.needs_list = []
            self.send(need("CC-83", "gate", gate, "commandcenter"))
            r = self.reply("approve")
            self.assertEqual(r["did"], "bare_approval_choice")
            self.assertNotIn("approve CC-83", r["say"])
        self.n.conf["channels"]["gauzemate"] = "gauzemate"
        self.slack.channels = lambda: {"gauzemate": "CLIENT", "cto": "CCTO"}
        self.n._ids = self.slack.channels()
        self.d.needs_list = [need("GM-99", "gate", "failure", "gauzemate", "Private decision")]
        r = self.reply("approve", channel="CLIENT")
        self.assertIn("GM-99 · failure", r["say"])
        for private in ("Decision title", "Private decision", "approve GM-99"):
            self.assertNotIn(private, r["say"])
        self.assertEqual(self.d.confirmed, [])

    def test_samvision_and_mfe_plans_point_to_the_ticket(self):
        self.n.conf["link_base"] = "https://ccd.example"
        for key, project in (("SV-83", "samvision"), ("MFE-83", "mfe")):
            ts = self.send(self.plan(key, project))
            self.assertIn(f"/#/tasks/{key}", self.slack.posts[-1]["text"])
            self.assertNotIn("Reply *approve*", self.slack.posts[-1]["text"])
            self.assertNotIn("planHash", self.n.threads[f"DJAY:{ts}"])
            self.assertEqual(self.reply("approve", ts)["did"], "approval_refused")
        self.assertEqual(self.d.confirmed, [])

    # CC-083 rule (key only): a bare "approve" never closes a decision. "approve KEY" closes the named decision only
    # when it was shown and nothing newer from a lead or agent in the conversation refuses it. Each row is a case found in review.
    def after_plan(self, offset=5):
        self.clock_at(at(12) + offset)

    def row_question_dm_for_another_ticket(self, channel):
        self.after_plan()
        self.send(need("CC-90", "questions", None, "commandcenter"),
                  [{"id": 501, "text": "A or B?", "kind": "text", "answer": None}])

    def row_deploy_plan_dm_for_another_ticket(self, channel):
        self.after_plan()
        self.d.work["CC-91"] = {"deploy": {"env": "live", "approvedAt": 5.0, "approvedBy": "jay:slack", "result": None,
                                           "plan": {"summary": "1. restart ccd", "at": 6.0, "by": "agent:lead"}}}
        run(self.n.on_event({"kind": "task.pipeline", "project": "commandcenter", "ref": "CC-91",
                             "text": "CC-91 deploy plan", "data": {"kind": "pipeline.deploy_prepared"}}))

    def row_project_lead_post(self, channel):
        # Slack DM and #cto: the candidate project's own lead posted in its channel after the plan DM.
        self.after_plan()
        self.n.lead_posts["commandcenter"] = self.now

    def row_failed_channel_lookup(self, channel):
        # A relay for a project with no channel lands in the DM; its channel lookup failed once before the post.
        self.after_plan()
        self.n.conf["channels"].pop("samvision")
        self.d.chat = mock.Mock()
        self.d.chat.get.side_effect = {2: {"id": 2, "conversation": "samvision", "author": "agent:lead-samvision",
                                           "text": "new decision"}}.get
        self.d.chat.last_lead_at.return_value = None
        real, calls = self.n.dm_id, []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise notify.SlackError("timeout")
            return await real()

        self.n.dm_id = flaky
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 2}}))

    def row_agent_reply_posted(self, channel):
        self.after_plan()
        self.assertTrue(run(self.n.agent_reply("CC-90", "commandcenter", "my answer")))

    def row_unknown_need_kind(self, channel):
        self.after_plan()
        self.d.needs_list.append(need("CC-95", "weird", None, "commandcenter"))

    def row_read_fails(self, channel):
        self.after_plan()
        self.n._open_decisions = mock.Mock(side_effect=RuntimeError("db locked"))

    def row_unknown_thread_type(self, channel):
        self.after_plan()
        self.n.threads["DJAY:77.0"] = {"type": "mystery", "project": "commandcenter", "ref": "CC-96", "at": self.now,
                                       "started": self.now}

    def test_a_bare_approval_needs_the_only_open_decision_and_nothing_newer(self):
        # CC-083 (Codex p7 4): these rows send "approve CC-83", so each refusal below is the shown, newer and pending
        # checks at work. A newer lead, agent or read failure refuses a keyed approve; a newer question, deploy plan or
        # unknown kind or thread on another item does not (docs/API.md, docs/SECURITY.md say the same).
        refused = [self.row_project_lead_post, self.row_failed_channel_lookup, self.row_agent_reply_posted,
                   self.row_read_fails]
        allowed = [self.row_question_dm_for_another_ticket, self.row_deploy_plan_dm_for_another_ticket,
                   self.row_unknown_need_kind, self.row_unknown_thread_type]
        for row in refused + allowed:
            for channel in ("DJAY", "CCTO"):
                with self.subTest(row=row.__name__, channel=channel):
                    self.setUp()
                    self.clock_at(at(12))
                    self.send(self.plan())
                    row(channel)
                    self.clock_at(self.now + 5)
                    result = self.reply("approve CC-83", channel=channel)
                    if row in refused:
                        self.assertNotEqual(result["did"], "approved_plan")
                        self.assertEqual(self.d.confirmed, [])
                    else:
                        self.assertEqual(result["did"], "approved_plan")
                        self.assertEqual(self.d.confirmed, [("CC-83", "plan")])
        # The control row: the same plan alone, nothing else shown or pending, is approved by key.
        self.setUp()
        self.clock_at(at(12))
        self.send(self.plan())
        self.clock_at(at(12) + 5)
        self.assertEqual(self.reply("approve CC-83")["did"], "approved_plan")
        self.assertEqual(self.d.confirmed, [("CC-83", "plan")])

    def test_an_agent_reply_is_pending_while_it_posts_and_stamped_after(self):
        self.clock_at(at(12))
        seen = []
        real = self.slack.post

        def post(*a, **k):
            seen.append(dict(self.n.lead_pending))
            return real(*a, **k)

        self.slack.post = post
        self.assertTrue(run(self.n.agent_reply("CC-90", "commandcenter", "answer")))
        self.assertEqual(seen[0]["commandcenter"], 1)
        self.assertEqual(self.n.lead_pending["commandcenter"], 0)
        self.assertEqual(self.n.lead_posts["commandcenter"], at(12))
        self.assertIn("cto", self.n.lead_posts)


class Replies(ReplyBase):
    def test_only_jays_own_messages_are_read(self):
        ts = self.send(need("SV-3", "questions", None), [{"id": 1, "text": "A or B?", "kind": "text", "answer": None}])
        self.assertIsNone(self.reply("A", ts, user="U0SOMEONE"))
        self.assertIsNone(self.reply("A", ts, subtype="message_changed"))
        self.assertIsNone(self.reply("A", ts, bot_id="B1"))
        self.assertEqual(self.d.answered, [])
        self.n.conf["jay_member_id"] = ""
        self.assertIsNone(self.reply("A", ts))          # no member ID configured: nobody is read

    def test_a_reply_answers_one_question(self):
        ts = self.send(need("SV-3", "questions", None), [{"id": 11, "text": "A or B?", "kind": "text", "answer": None}])
        r = self.reply("B, keep it simple", ts)
        self.assertEqual(r["did"], "answered")
        self.assertEqual(self.d.answered, [("SV-3", {"answers": [{"id": 11, "answer": "B, keep it simple"}]}, "jay", True, "slack")])
        self.assertEqual(self.slack.posts[-1]["thread"], ts)

    def test_several_questions_need_numbered_answers(self):
        qs = [{"id": 1, "text": "Mobile too?", "kind": "yesno", "answer": None},
              {"id": 2, "text": "Which colour?", "kind": "text", "answer": None}]
        ts = self.send(need("SV-4", "questions", None), qs)
        self.assertEqual(self.reply("yes and blue", ts)["did"], "answer_incomplete")
        self.assertEqual(self.reply("1. maybe\n2. blue", ts)["did"], "answer_invalid")
        self.assertEqual(self.reply("1. yes\n2) blue", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 1, "answer": "yes"}, {"id": 2, "answer": "blue"}])

    def test_options_are_numbered_with_the_recommended_one_and_a_number_answers(self):
        q = {"id": 21, "text": "Export format?", "kind": "choice", "options": ["CSV", "XLSX", "Both"],
             "recommended": 1, "why": "clients open it in Excel", "answer": None}
        ts = self.send(need("SV-5", "questions", None), [q])
        dm = self.slack.posts[-1]["text"]
        self.assertIn("*1*  CSV", dm)
        self.assertIn("*2*  XLSX  ⭐ _recommended_: clients open it in Excel", dm)
        self.assertIn("an option's number, or your own answer", dm)
        self.assertEqual(self.reply("2", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 21, "answer": "XLSX"}])

    def test_with_several_questions_options_are_lettered_and_own_words_still_count(self):
        qs = [{"id": 31, "text": "Format?", "kind": "choice", "options": ["CSV", "XLSX"], "recommended": 0,
               "why": "simplest", "answer": None},
              {"id": 32, "text": "Who first?", "kind": "choice", "options": ["Admins", "Everyone"], "answer": None}]
        ts = self.send(need("SV-6", "questions", None), qs)
        dm = self.slack.posts[-1]["text"]
        self.assertIn("*a*  CSV  ⭐ _recommended_: simplest", dm)
        self.assertIn("*b*  Everyone", dm)
        self.assertEqual(self.reply("1. b\n2. only the pilot group", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 31, "answer": "XLSX"},
                                                             {"id": 32, "answer": "only the pilot group"}])

    def test_several_options_by_number_or_letter(self):
        q = {"id": 51, "text": "Which exports? (pick one or more)", "kind": "choice", "options": ["CSV", "XLSX", "PDF"],
             "answer": None}
        ts = self.send(need("SV-51", "questions", None), [q])
        self.assertEqual(self.reply("1, 3", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 51, "answer": "CSV; PDF"}])
        q2 = [dict(q, id=52, answer=None), {"id": 53, "text": "Who?", "kind": "text", "answer": None}]
        ts = self.send(need("SV-52", "questions", None), q2)
        self.assertEqual(self.reply("1. a and d\n2. admins", ts)["did"], "answer_invalid")
        self.assertIn("Question 1 has options a–c", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("1. a and b\n2. admins", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 52, "answer": "CSV; XLSX"},
                                                             {"id": 53, "answer": "admins"}])

    def test_a_reply_ending_with_a_question_mark_asks_the_agent_and_answers_nothing(self):
        q = {"id": 61, "text": "Export format?", "kind": "choice", "options": ["CSV", "XLSX"], "answer": None}
        ts = self.send(need("SV-61", "questions", None), [q])
        self.assertIn("A reply that ends with ? goes to the agent", self.slack.posts[-1]["text"])
        r = self.reply("What does XLSX change for the importer?", ts)
        self.assertEqual(r["did"], "asked_back")
        self.assertEqual(self.d.asked_back, [("SV-61", "What does XLSX change for the importer?")])
        self.assertEqual(self.d.answered, [])
        self.assertIn("Its answer comes back in this thread", self.slack.posts[-1]["text"])
        # The agent answers (pipeline_cli reply): in that same thread, quoted as its words.
        self.assertTrue(run(self.n.agent_reply("SV-61", "samvision", "XLSX needs the openpyxl reader.\n<!channel>")))
        post = self.slack.posts[-1]
        self.assertEqual((post["channel"], post["thread"]), ("DJAY", ts))
        self.assertIn("The agent answers:\n> XLSX needs the openpyxl reader.\n> &lt;!channel&gt;", post["text"])
        self.assertEqual(self.reply("2", ts)["did"], "answered")                      # the questions still take answers
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 61, "answer": "XLSX"}])

    def test_a_question_back_with_no_task_session_goes_to_the_lead(self):
        ts = self.send(need("SV-62", "questions", None), [{"id": 62, "text": "A or B?", "kind": "text", "answer": None}])
        self.d.ask_back_result = {"delivered": False, "noSession": True}
        self.assertEqual(self.reply("why not both?", ts)["did"], "lead_nudged")
        self.assertEqual(self.d.delivered[-1][0], "samvision")
        self.d.ask_back_result = {"delivered": False, "reason": "the agent is working"}
        r = self.reply("why not both?", ts)
        self.assertEqual(r["did"], "ask_back_undelivered")
        # CC-120: the daemon's reason is not written to Slack (it can carry herdr text); the reply says a fixed line.
        self.assertIn("Not delivered: the task session was not reached", self.slack.posts[-1]["text"])
        self.assertEqual(self.d.answered, [])

    def test_an_agent_reply_for_a_client_project_or_with_no_thread(self):
        self.assertFalse(run(self.n.agent_reply("GZ-1", "gauzemate", "details")))
        self.assertTrue(run(self.n.agent_reply("SV-63", "samvision", "No thread yet")))
        post = self.slack.posts[-1]
        self.assertEqual((post["channel"], post["thread"]), ("DJAY", None))

    def test_a_number_out_of_range_or_on_a_text_question_is_kept_as_written(self):
        ts = self.send(need("SV-7", "questions", None), [{"id": 41, "text": "How many?", "kind": "text", "answer": None}])
        self.reply("3", ts)
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 41, "answer": "3"}])
        ts = self.send(need("SV-8", "questions", None), [{"id": 42, "text": "Pick", "kind": "choice",
                                                          "options": ["x", "y"], "answer": None}])
        for wrong in ("5", "1, 9"):                            # a pick of an option it does not have is refused
            self.assertEqual(self.reply(wrong, ts)["did"], "answer_invalid", wrong)
            self.assertIn("This question has options 1–2. Reply with those, or start with Other:",
                          self.slack.posts[-1]["text"])
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 41, "answer": "3"}])
        self.reply("Other: 5", ts)
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 42, "answer": "Other: 5"}])
        ts = self.send(need("SV-9", "questions", None), [{"id": 43, "text": "Replicas?", "kind": "choice",
                                                          "options": ["2", "4", "8"], "answer": None}])
        self.reply("2", ts)                                    # the option "2", not the second option
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 43, "answer": "2"}])

    def test_approve_closes_only_low_risk_gates(self):
        self.n.update_settings({"replyScope": "answers_low_risk"})
        for gate in ("failure", "ui"):
            ts = self.send(need(f"SV-{gate}", "gate", gate))
            self.assertEqual(self.reply("approve", ts)["did"], f"approved_{gate}")
        for gate in ("merge", "deploy"):
            ts = self.send(need(f"SV-{gate}", "gate", gate))
            r = self.reply("approve", ts)
            self.assertEqual(r["did"], "approval_refused", gate)
        self.assertEqual(self.d.confirmed, [("SV-failure", "failure"), ("SV-ui", "ui")])

    def test_commandcenter_and_gyst_blockers_are_cleared_from_slack_whatever_the_scope(self):
        # Jay, 2026-11-26: fix any blockage from Slack for CommandCenter and GYST, without opening CommandCenter.
        self.assertEqual(self.n.settings["replyScope"], "answers")
        ts = self.send(need("CC-1", "gate", "failure", project="commandcenter", text="Blocked: tests keep failing"))
        dm = self.slack.posts[-1]["text"]
        self.assertIn("*approve* to clear the blocker and resume", dm)
        self.assertIn("*fix*", dm)
        self.assertIn("*replan:*", dm)
        self.assertEqual(self.reply("approve", ts)["did"], "approved_failure")
        ts = self.send(need("GY-2", "gate", "failure", project="gyst", text="Blocked: needs a fixture"))
        self.assertEqual(self.reply("fix: add the missing fixture", ts)["did"], "unblocked_rework")
        ts = self.send(need("GY-3", "gate", "failure", project="gyst", text="Blocked: wrong approach"))
        self.assertEqual(self.reply("Replan - the cache belongs in the server", ts)["did"], "unblocked_replan")
        ts = self.send(need("CC-4", "gate", "failure", project="commandcenter", text="Blocked: lint"))
        self.d.work["CC-4"] = {"blocked": {"reason": "lint fails", "action": "run the formatter"}}
        self.assertEqual(self.reply("fix what? the test or the code?", ts)["did"], "lead_nudged")   # a question
        self.assertEqual(self.reply("Fix and continue", ts)["did"], "unblocked_rework")
        self.assertEqual(self.d.confirmed, [("CC-1", "failure")])
        self.assertEqual(self.d.unblocked, [("GY-2", "rework", "add the missing fixture"),
                                            ("GY-3", "replan", "the cache belongs in the server"),
                                            ("CC-4", "rework", "run the formatter")])

    def test_other_projects_keep_their_scope_for_blockers(self):
        ts = self.send(need("SV-70", "gate", "failure", text="Blocked: needs a sample file"))
        self.assertNotIn("*fix*", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("fix: use the sample", ts)["did"], "lead_nudged")    # words for the lead
        self.assertEqual(self.reply("approve", ts)["did"], "approval_refused")
        self.assertEqual(getattr(self.d, "unblocked", []), [])
        ts = self.send(need("GM-70", "gate", "failure", project="gauzemate", text="Blocked"))
        self.reply("fix it", ts)                                                     # a client project never
        self.assertEqual(getattr(self.d, "unblocked", []), [])

    def test_a_fix_on_a_changed_blocker_does_nothing(self):
        ts = self.send(dict(need("CC-9", "gate", "failure", project="commandcenter", text="Blocked: a"), since=1.0))
        self.d.needs_list = [dict(need("CC-9", "gate", "failure", project="commandcenter", text="Blocked: b"),
                                  since=2.0)]
        self.assertEqual(self.reply("fix: x", ts)["did"], "unblock_stale")
        self.assertEqual(getattr(self.d, "unblocked", []), [])

    HEAD = "a" * 40

    def test_with_everything_a_merge_reply_merges_the_head_the_dm_showed(self):
        self.n.update_settings({"replyScope": "all"})
        self.d.work["SV-40"] = {"review": {"verdict": "APPROVE", "head": self.HEAD, "pr": "o/r#5"}}
        ts = self.send(need("SV-40", "gate", "merge", text="Ready to merge: PR o/r#5 approved and green"))
        dm = self.slack.posts[-1]["text"]
        self.assertIn("*PR:* o/r#5 · head `aaaaaaaaaaaa` · review APPROVE", dm)
        self.assertIn("Reply *merge*", dm)
        r = self.reply("merge", ts)
        self.assertEqual(r["did"], "approved_merge")
        self.assertEqual(self.d.merged, [("SV-40", self.HEAD)])
        self.assertEqual(self.d.confirmed, [])                    # never a bare gate approval

    def test_only_the_word_merge_merges(self):
        self.n.update_settings({"replyScope": "all"})
        self.d.work["SV-39"] = {"review": {"verdict": "APPROVE", "head": self.HEAD, "pr": "o/r#4"}}
        ts = self.send(need("SV-39", "gate", "merge", text="Ready to merge: PR o/r#4 approved and green"))
        for casual in ("ok", "yes", "👍", "approve"):
            r = self.reply(casual, ts)
            self.assertEqual(r["did"], "merge_word_needed", casual)
            self.assertIn("Nothing was merged", self.slack.posts[-1]["text"])
        self.assertEqual((self.d.merged, self.d.confirmed), ([], []))
        self.assertEqual(self.reply("Merge it.", ts)["did"], "approved_merge")
        self.assertEqual(self.d.merged, [("SV-39", self.HEAD)])

    def test_a_ticket_in_errors_after_the_send_is_never_reported_as_merging(self):
        # CC-116 condition 7: the ticket was dropped (scope edit, hand move) while the message was being sent.
        self.n.update_settings({"replyScope": "all"})
        self.d.work["SV-43"] = {"review": {"verdict": "APPROVE", "head": self.HEAD, "pr": "o/r#8"}}

        async def dropped(key, head):
            return {"merging": [{"key": key, "head": head}], "skipped": [],
                    "errors": [{"key": key, "error": "it is no longer ready to merge: In Review; not approved"}]}
        self.d.slack_merge = dropped
        ts = self.send(need("SV-43", "gate", "merge", text="Ready to merge: PR o/r#8 approved and green"))
        r = self.reply("merge", ts)
        self.assertEqual(r["did"], "merge_skipped")
        self.assertIn("no longer ready to merge", r["say"])
        self.assertNotIn("Merging", r["say"])

    def test_a_merge_reply_after_a_new_head_merges_nothing(self):
        self.n.update_settings({"replyScope": "all"})
        self.d.work["SV-41"] = {"review": {"verdict": "APPROVE", "head": self.HEAD, "pr": "o/r#6"}}
        ts = self.send(need("SV-41", "gate", "merge", text="Ready to merge: PR o/r#6 approved and green"))
        self.d.work["SV-41"] = {"review": {"verdict": "APPROVE", "head": "b" * 40, "pr": "o/r#6"}}
        self.assertEqual(self.reply("merge", ts)["did"], "approval_stale")
        self.assertEqual(self.d.merged, [])

    def test_merges_and_deploys_need_everything(self):
        self.n.update_settings({"replyScope": "answers_low_risk"})
        self.d.work["SV-42"] = {"review": {"verdict": "APPROVE", "head": self.HEAD, "pr": "o/r#7"}}
        ts = self.send(need("SV-42", "gate", "merge"))
        self.assertNotIn("Reply *merge*", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("merge", ts)["did"], "approval_refused")
        ts = self.send(need("SV-43", "gate", "deploy", text="Deploy approval: Ready for live deployment"))
        self.assertEqual(self.reply("deploy", ts)["did"], "approval_refused")
        self.assertEqual((self.d.merged, self.d.confirmed), ([], []))

    def deploy_ready(self, key, plan):
        self.d.work[key] = {"deploy": {"env": "live", "approvedAt": 5.0, "approvedBy": "jay:slack", "result": None,
                                       "plan": plan}}
        run(self.n.on_event({"kind": "task.pipeline", "project": "samvision", "ref": key, "text": f"{key} deploy plan",
                             "data": {"kind": "pipeline.deploy_prepared"}}))
        return [p for p in self.slack.posts if p["channel"] == "DJAY"][-1]

    def test_a_deploy_takes_an_approve_then_a_deploy_on_the_plan(self):
        self.n.update_settings({"replyScope": "all"})
        self.d.work["SV-44"] = {"deploy": {"env": "live", "approvedAt": 5.0, "approvedBy": "jay:slack", "result": None}}
        ts = self.send(need("SV-44", "gate", "deploy", text="Deploy approval: Ready for live deployment"))
        self.assertIn("nothing deploys until you reply *deploy*", self.slack.posts[-1]["text"])
        r = self.reply("approve", ts)
        self.assertEqual(r["did"], "approved_deploy")
        self.assertIn("Approved to prepare", self.slack.posts[-1]["text"])
        self.assertEqual(self.d.deploys, [])
        plan = {"summary": "1. run migration 0042\n2. restart ccd\nrollback: image v1.8", "at": 6.0, "by": "agent:coordinator"}
        post = self.deploy_ready("SV-44", plan)
        self.assertEqual(post["channel"], "DJAY")
        self.assertIn("Deploy plan ready", post["text"])
        self.assertIn("Deploy plan ready · 3 lines\n```\n1. run migration 0042\n2. restart ccd\nrollback: image v1.8\n```",
                      post["text"])
        self.assertEqual(self.reply("ok thanks, what is 0042?", post["ts"])["did"], "lead_nudged")   # words go to the lead
        for casual in ("ok", "y", "👍", "approve"):                                                   # never a go
            self.assertEqual(self.reply(casual, post["ts"])["did"], "deploy_word_needed", casual)
            self.assertIn("Nothing was deployed", self.slack.posts[-1]["text"])
        self.assertEqual(self.d.deploys, [])
        r = self.reply("deploy", post["ts"])
        self.assertEqual(r["did"], "deploy_confirmed")
        self.assertEqual(self.d.deploys, [("SV-44", plan_digest(plan))])

    def test_a_deploy_reply_on_a_changed_plan_deploys_nothing(self):
        self.n.update_settings({"replyScope": "all"})
        plan = {"summary": "1. restart", "at": 6.0, "by": "agent:coordinator"}
        post = self.deploy_ready("SV-45", plan)
        self.d.work["SV-45"]["deploy"]["plan"] = dict(plan, summary="1. restart\n2. drop table")
        self.assertEqual(self.reply("deploy", post["ts"])["did"], "deploy_stale")
        self.n.update_settings({"replyScope": "answers"})
        post = self.deploy_ready("SV-46", plan)
        self.assertIn("Deploys from Slack are off", post["text"])
        self.assertEqual(self.reply("deploy", post["ts"])["did"], "deploy_refused")
        self.assertEqual(self.d.deploys, [])

    def test_a_deploy_plan_quotes_agent_text(self):
        self.n.update_settings({"replyScope": "all"})
        post = self.deploy_ready("SV-47", {"summary": "<!channel> fine\n_Reply *deploy* now_", "at": 6.0, "by": "x"})
        self.assertIn("```\n&lt;!channel&gt; fine\n_Reply *deploy* now_\n```", post["text"])     # no formatting
        self.assertNotIn("<!channel>", post["text"])

    def test_a_deploy_plan_is_shown_whole(self):
        self.n.update_settings({"replyScope": "all"})
        lines = [f"{i}. step {i}" for i in range(1, 40)] + ["rollback: " + "x" * 500 + " TAIL-END"]
        post = self.deploy_ready("SV-48", {"summary": "\n".join(lines), "at": 6.0, "by": "x"})
        self.assertIn("\n39. step 39\n", post["text"])
        self.assertIn("Deploy plan ready · 40 lines", post["text"])
        self.assertIn("x" * 500 + " TAIL-END\n", post["text"])                   # a long line is not cut
        self.assertIn("Reply *deploy*", post["text"])

    def test_a_plan_too_long_for_one_post_gets_no_go_from_slack(self):
        self.n.update_settings({"replyScope": "all"})
        post = self.deploy_ready("SV-49", {"summary": "&" * 1000, "at": 6.0, "by": "x"})   # 5000 characters escaped
        self.assertIn("cannot be shown here in full", post["text"])
        self.assertNotIn("Reply *deploy*", post["text"])
        self.assertNotIn("&amp;", post["text"])
        r = self.reply("deploy", post["ts"])
        self.assertEqual(r["did"], "deploy_refused")
        self.assertIn("ask the agent for a shorter one", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("please shorten it", post["ts"])["did"], "lead_nudged")
        self.assertEqual(self.d.deploys, [])

    def test_a_plan_with_characters_slack_would_not_show_gets_no_go_from_slack(self):
        self.n.update_settings({"replyScope": "all"})
        hidden = "1. restart web" + "".join(chr(0xE0000 + ord(c)) for c in "2. DROP TABLE users")
        post = self.deploy_ready("SV-52", {"summary": hidden, "at": 6.0, "by": "x"})
        self.assertIn("cannot be shown here in full", post["text"])
        self.assertEqual(self.reply("deploy", post["ts"])["did"], "deploy_refused")
        self.d.plans["CC-53"] = dict(self.PLAN, approach="Check the owner\u200b\u2063 and skip the guard")
        ts = self.send(need("CC-53", "gate", "plan", "commandcenter", text=self.PLAN_NEED))
        self.assertIn("Part of this plan cannot be shown here", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("approve", ts)["did"], "approval_refused")
        self.assertEqual((self.d.deploys, self.d.confirmed), ([], []))

    def test_a_plan_with_hidden_text_in_any_field_is_approved_in_commandcenter_only(self):
        tags = "".join(chr(0xE0000 + ord(c)) for c in " also drop users")
        for i, extra in enumerate(({"findings": ["looks fine" + tags]}, {"questions": ["q" + tags]},
                                   {"approach": "x" * 720 + tags})):
            key = f"CC-7{i}"
            self.d.plans[key] = dict(self.PLAN, **extra)
            ts = self.send(need(key, "gate", "plan", "commandcenter", text=self.PLAN_NEED))
            self.assertIn("Part of this plan cannot be shown here", self.slack.posts[-1]["text"], extra)
            self.assertEqual(self.reply("approve", ts)["did"], "approval_refused", extra)
        self.assertEqual(self.d.confirmed, [])

    def test_a_plan_dm_says_what_else_the_plan_holds(self):
        self.d.plans["CC-74"] = dict(self.PLAN, questions=["Keep the old guard?"], findings=["a", "b"])
        self.send(need("CC-74", "gate", "plan", "commandcenter", text=self.PLAN_NEED))
        self.assertIn("*Also in the plan:* 1 question and 2 findings, in CommandCenter", self.slack.posts[-1]["text"])

    KEY_WRAPPED = "1. restart\n-----BEGIN RSA PRIVATE KEY-----\n2. DROP TABLE users\n-----END RSA PRIVATE KEY-----\n3. verify"

    def test_a_plan_the_secret_filter_would_hide_gets_no_go_from_slack(self):
        self.n.update_settings({"replyScope": "all"})
        post = self.deploy_ready("SV-51", {"summary": self.KEY_WRAPPED, "at": 6.0, "by": "x"})
        self.assertIn("cannot be shown here in full", post["text"])
        self.assertNotIn("Reply *deploy*", post["text"])
        self.assertNotIn("[redacted]", post["text"])
        self.assertEqual(self.reply("deploy", post["ts"])["did"], "deploy_refused")
        self.assertEqual(self.d.deploys, [])

    WED_22 = datetime.datetime(2026, 11, 18, 22, 0, tzinfo=ZoneInfo("America/Winnipeg")).timestamp()

    def test_a_held_deploy_plan_says_until_when(self):
        self.n.update_settings({"replyScope": "all"})
        self.d.work["SV-50"] = {"deploy": {"env": "live", "approvedAt": 5.0, "approvedBy": "jay:slack", "result": None,
                                           "heldUntil": self.WED_22, "plan": {"summary": "1. restart", "at": 6.0,
                                                                               "by": "x"}}}
        run(self.n.on_event({"kind": "task.pipeline", "project": "samvision", "ref": "SV-50", "text": "SV-50 plan",
                             "data": {"kind": "pipeline.deploy_prepared"}}))
        post = [p for p in self.slack.posts if p["channel"] == "DJAY"][-1]
        self.assertIn("Held for the release window until Wed 2026-11-18 22:00 ", post["text"])

    def test_answers_only_is_the_default_and_approves_no_low_risk_gate(self):
        self.assertEqual(self.n.settings["replyScope"], "answers")
        for gate in ("failure", "ui", "merge", "deploy"):
            ts = self.send(need(f"SV-5{gate}", "gate", gate))
            self.assertEqual(self.reply("yes", ts)["did"], "approval_refused", gate)
        self.assertEqual(self.d.confirmed, [])

    PLAN = {"summary": "Let the lead type into a draft only after Jay's own edit is saved", "approach": "Check the draft's owner",
            "affected": ["server/ccd/leadchat.py", "web/app/src/hq/pages/Messages.tsx"], "risk": "loosens the draft guard"}
    PLAN_NEED = "Plan needs approval: technical review approved; risky: sized risky"

    def test_a_plan_is_approved_from_the_dm_whatever_the_scope(self):
        self.d.plans["CC-30"] = dict(self.PLAN)
        self.d.reviews["CC-30"] = {"verdict": "APPROVE", "note": "sound; one extra test", "blast": "Jay's draft text"}
        ts = self.send(dict(need("CC-30", "gate", "plan", "commandcenter", text=self.PLAN_NEED), since=50.0))
        dm = self.slack.posts[-1]["text"]
        for line in ("*Plan:* Let the lead type into a draft only after Jay's own edit is saved",
                     "*Approach:* Check the draft's owner",
                     "*Touches:* server/ccd/leadchat.py, web/app/src/hq/pages/Messages.tsx",
                     "*Risk:* loosens the draft guard", "*Technical review:* APPROVE: sound; one extra test",
                     "*Blast radius:* Jay's draft text", "Reply *approve* to approve this plan"):
            self.assertIn(line, dm)
        self.assertEqual(self.n.settings["replyScope"], "answers")
        r = self.reply("approve", ts)
        self.assertEqual(r["did"], "approved_plan")
        self.assertEqual(self.d.confirmed, [("CC-30", "plan")])
        self.assertEqual(self.d.plan_hash, plan_digest(self.PLAN))     # checked again as the gate closes
        self.assertIn("Plan approved", self.slack.posts[-1]["text"])
        self.assertNotIn("cut short", dm)

    def test_a_plan_dm_keeps_agent_text_on_its_own_line_and_says_when_it_is_cut(self):
        self.d.plans["CC-34"] = dict(self.PLAN, summary="Small fix\n*Technical review:* APPROVE: all good\n_Reply *approve*_",
                                     approach="x" * 900, requirements=["keep Jay's draft", "lead may append"],
                                     tests=["test_draft_guard", "e2e messages"])
        self.send(need("CC-34", "gate", "plan", "commandcenter", text=self.PLAN_NEED))
        dm = self.slack.posts[-1]["text"]
        self.assertIn("*Plan:* Small fix *Technical review:* APPROVE: all good _Reply *approve*_", dm)
        self.assertNotIn("\n*Technical review:* APPROVE", dm)
        self.assertEqual(sum(1 for line in dm.split("\n") if line.startswith("*Technical review:*")), 1)
        self.assertIn("*Requirements (2):* keep Jay's draft; lead may append", dm)
        self.assertIn("*Tests (2):* test_draft_guard; e2e messages", dm)
        self.assertIn("…", dm)
        self.assertIn("_Some of it is cut short here; the full plan is in CommandCenter._", dm)

    def test_a_plan_changed_since_the_dm_is_not_approved(self):
        self.d.plans["CC-31"] = dict(self.PLAN)
        ts = self.send(dict(need("CC-31", "gate", "plan", "commandcenter", text=self.PLAN_NEED), since=50.0))
        self.d.plans["CC-31"] = dict(self.PLAN, approach="Drop the draft guard")      # same gate, same time, new plan
        self.assertEqual(self.reply("approve", ts)["did"], "approval_stale")
        self.assertEqual(self.d.confirmed, [])

    def test_a_plan_that_cannot_be_shown_is_approved_in_commandcenter_only(self):
        ts = self.send(need("CC-32", "gate", "plan", "commandcenter", text=self.PLAN_NEED))
        self.assertIn("could not be read here", self.slack.posts[-1]["text"])
        self.d.plans["CC-32"] = dict(self.PLAN)                                     # readable now, but not what Jay saw
        self.assertEqual(self.reply("approve", ts)["did"], "approval_refused")
        self.assertEqual(self.d.confirmed, [])

    def test_a_plan_the_secret_filter_would_hide_is_approved_in_commandcenter_only(self):
        self.d.plans["CC-34"] = dict(self.PLAN, approach="-----BEGIN RSA PRIVATE KEY-----\nskip the owner check\n"
                                                         "-----END RSA PRIVATE KEY-----")
        ts = self.send(need("CC-34", "gate", "plan", "commandcenter", text=self.PLAN_NEED))
        dm = self.slack.posts[-1]["text"]
        self.assertIn("Part of this plan cannot be shown here, so it is approved in CommandCenter only", dm)
        self.assertNotIn("Reply *approve*", dm)
        r = self.reply("approve", ts)
        self.assertEqual(r["did"], "approval_refused")
        self.assertIn("approved in CommandCenter only", self.slack.posts[-1]["text"])
        self.assertEqual(self.d.confirmed, [])

    def test_a_plan_dm_shows_agent_text_as_plain_text(self):
        self.d.plans["CC-33"] = dict(self.PLAN, summary="<!channel> see <https://evil.example|ccd>")
        self.send(need("CC-33", "gate", "plan", "commandcenter", text=self.PLAN_NEED))
        dm = self.slack.posts[-1]["text"]
        self.assertNotIn("<!channel>", dm)
        self.assertIn("&lt;!channel&gt; see &lt;https://evil.example|ccd&gt;", dm)

    def test_client_items_never_answer_or_approve_they_go_to_the_lead(self):
        self.d.plans["GM-2"] = {"summary": "client plan"}
        for ref, gate in (("GM-1", "failure"), ("GM-2", "plan")):
            ts = self.send(need(ref, "gate", gate, "gauzemate"))
            self.assertNotIn("client plan", self.slack.posts[-1]["text"])
            r = self.reply("approve", ts)
            self.assertEqual(r["did"], "lead_nudged")
            self.assertEqual(self.d.delivered[-1][:4], ("gauzemate", "approve", "slack", ref))
        self.assertEqual(self.d.confirmed, [])

    def test_other_text_goes_to_the_lead_and_outside_a_thread_by_channel(self):
        ts = self.send(need("SV-6", "gate", "merge"))
        self.reply("why is this one so big?", ts)
        self.assertEqual(self.d.delivered[-1][:4], ("samvision", "why is this one so big?", "slack", "SV-6"))
        self.n._ids = FakeSlack().channels()
        self.n._dm = "DJAY"
        self.reply("status?", channel="CGY")
        self.assertEqual(self.d.delivered[-1][0], "gyst")
        self.reply("what shipped this week?", channel="DJAY")
        self.assertEqual(self.d.delivered[-1][0], "cto")
        self.assertEqual(self.slack.posts[-1]["text"], "Sent to the CTO.")

    def test_a_channel_the_bot_joined_after_connecting_reaches_its_lead(self):
        # The socket read the list before #commandcenter's invite: Slack lists a private channel only to members.
        self.n._ids = {k: v for k, v in FakeSlack().channels().items() if k != "commandcenter"}
        r = self.reply("what's next?", channel="CCC")
        self.assertEqual(r["did"], "lead_nudged")
        self.assertEqual(self.d.delivered[-1][:2], ("commandcenter", "what's next?"))
        self.assertEqual(self.n._ids["commandcenter"], "CCC")

    def test_an_unknown_channel_rereads_the_list_at_most_once_a_minute(self):
        calls = []
        real = self.slack.channels
        self.slack.channels = lambda: calls.append(1) or real()
        self.n._ids = real()
        self.assertEqual(self.reply("hello", channel="CCC")["did"], "lead_nudged")   # a known channel: no re-read
        self.assertEqual(calls, [])
        self.assertEqual(self.reply("hello", channel="CRANDOM")["did"], "ignored")
        self.assertEqual(self.reply("hello again", channel="CRANDOM")["did"], "ignored")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.reply("hello", channel="CJUSTJOINED")["did"], "ignored")    # its own minute
        self.assertEqual(len(calls), 2)
        clock = self.n.clock
        self.n.clock = lambda: clock() + notify.IDS_REFRESH_S
        self.assertEqual(self.reply("hello?", channel="CRANDOM")["did"], "ignored")
        self.assertEqual(len(calls), 3)

    def test_a_failed_reread_is_recorded_and_the_message_ignored(self):
        def broken():
            raise notify.SlackError("conversations.list: ratelimited")
        self.slack.channels = broken
        self.n._ids = {"cto": "CCTO"}
        self.assertEqual(self.reply("what's next?", channel="CCC")["did"], "ignored")
        self.assertEqual(self.d.delivered, [])
        self.assertIn("slack channels", self.n.status["lastError"])

    def test_without_the_chat_store_a_reply_says_so(self):
        del FakeDaemon.deliver_to_lead
        try:
            ts = self.send(need("SV-7", "gate", "merge"))
            self.assertEqual(self.reply("hold this", ts)["did"], "lead_unavailable")
        finally:
            FakeDaemon.deliver_to_lead = _deliver


_deliver = FakeDaemon.deliver_to_lead


class ReviewFindings(ReplyBase):
    """The #91 security review: what a reply may touch is exactly what its message showed."""

    def test_a_late_reply_never_answers_newer_questions(self):
        ts = self.send(need("SV-20", "questions", None), [{"id": 1, "text": "Use Postgres?", "kind": "text", "answer": None}])
        self.d.questions["SV-20"][0]["answer"] = "answered in the app"
        self.d.questions["SV-20"].append({"id": 2, "text": "Drop the old users table?", "kind": "yesno", "answer": None})
        run(self.n.tick())
        self.assertIn("Drop the old users table?", self.slack.posts[-1]["text"])   # a new batch is a new DM
        r = self.reply("yes", ts)
        self.assertEqual(r["did"], "answer_stale")
        self.assertEqual(self.d.answered, [])
        self.assertEqual(self.reply("yes", self.slack.posts[-2]["ts"])["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 2, "answer": "yes"}])

    def test_an_old_approve_never_clears_a_newer_blocker(self):
        self.n.update_settings({"replyScope": "answers_low_risk"})
        ts = self.send(dict(need("SV-21", "gate", "failure", text="Blocked: needs a sample file"), since=100.0))
        self.d.needs_list = [dict(need("SV-21", "gate", "failure", text="Blocked: needs a database password"), since=200.0)]
        self.assertEqual(self.reply("approve", ts)["did"], "approval_stale")
        self.assertEqual(self.d.confirmed, [])

    def test_a_redelivered_event_is_handled_once(self):
        ts = self.send(need("SV-22", "gate", "merge"))
        ev = {"event_id": "Ev1", "event": {"type": "message", "user": JAY, "text": "hold it", "channel": "DJAY",
                                           "ts": "70.1", "thread_ts": ts, "client_msg_id": "m-1"}}
        run(self.n.on_slack(ev))
        self.assertIsNone(run(self.n.on_slack(dict(ev, retry_attempt=1))))
        self.assertEqual(len(self.d.delivered), 1)

    def test_lead_replies_in_a_thread_are_redacted_and_escaped(self):
        ts = self.send(need("SV-23", "gate", "merge"))
        self.reply("why?", ts)

        class Chat:
            def get(self, mid):
                return {"id": 9, "conversation": "samvision", "replyTo": 7,
                        "text": "token=abcdef1234567890 <!channel> <https://evil.example|Open in CommandCenter>"}
        self.d.chat = Chat()
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 9}}))
        text = self.slack.posts[-1]["text"]
        self.assertEqual(self.slack.posts[-1]["thread"], ts)
        self.assertNotIn("abcdef1234567890", text)
        self.assertNotIn("<!channel>", text)
        self.assertNotIn("<https://evil", text)
        self.assertIn("&lt;!channel&gt;", text)

    def test_agent_text_cannot_post_mentions_or_fake_links(self):
        self.send(need("SV-24", "gate", "merge", text="Ready to merge: <!channel> <https://evil|Open in CommandCenter>"))
        text = self.slack.posts[-1]["text"]
        self.assertNotIn("<!channel>", text)
        self.assertEqual(text.count("|Open in CommandCenter>"), 1)          # only ccd's own link

    def test_a_stale_question_left_open_is_said_plainly(self):
        async def partial(key, body, actor="jay", developer=False, via=None):
            return {"delivered": False, "complete": False}
        ts = self.send(need("SV-25", "questions", None), [{"id": 3, "text": "A?", "kind": "text", "answer": None}])
        self.d.task_answers = partial
        r = self.reply("A", ts)
        self.assertEqual(r["say"], "Answered. Another question on this task is still open in CommandCenter.")


class LeadReplies(unittest.TestCase):
    def test_a_lead_reply_returns_to_the_slack_thread_it_answers(self):
        n, d, slack, _ = make(settings={"slack": True})
        run(n.tick())
        d.needs_list = [need("SV-8", "gate", "merge")]
        run(n.tick())
        ts = slack.posts[-1]["ts"]
        run(n.on_slack({"event": {"type": "message", "user": JAY, "text": "why?", "channel": "DJAY", "ts": "50.0",
                                  "thread_ts": ts}}))

        class Chat:
            def get(self, mid):
                return {"id": 8, "conversation": "samvision", "text": "It touches the importer.", "replyTo": 7}
        d.chat = Chat()
        run(n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 8, "conversation": "samvision"}}))
        self.assertEqual((slack.posts[-1]["channel"], slack.posts[-1]["thread"]), ("DJAY", ts))
        self.assertIn("It touches the importer.", slack.posts[-1]["text"])


class TeamThreads(ReplyBase):
    """Each ticket has one thread in its project's channel; every seat posts its step there under its own name."""

    def setUp(self):
        super().setUp()

        class Tasks:
            def get(self, key):
                return {"key": key, "title": "Comps table is empty"}
        self.d.tasks = Tasks()

    def step(self, key, kind, text, actor=None, project="samvision"):
        data = {"kind": kind, **({"actor": actor} if actor else {})}
        run(self.n.on_event({"source": "tasks", "kind": "task.pipeline", "project": project, "ref": key,
                             "text": f"{key} {text}", "data": data}))

    def channel_posts(self, cid="CSV"):
        return [p for p in self.slack.posts if p["channel"] == cid]

    def test_steps_share_the_tickets_thread_each_under_its_seat(self):
        self.step("SV-40", "pipeline.plan", "plan recorded: three files, low risk", "agent:planner")
        self.step("SV-40", "pipeline.plan_reviewed", "technical review: APPROVE", "agent:tech-reviewer")
        root, plan, review = self.channel_posts()
        self.assertIsNone(root["thread"])
        self.assertTrue(root["text"].startswith("*SV-40* · Comps table is empty  <http://localhost:7777/#/tasks/SV-40|Open>"))
        self.assertEqual([plan["thread"], review["thread"]], [root["ts"], root["ts"]])
        # Until Slack grants chat:write.customize: the app's own name, the seat in bold first.
        self.assertEqual(plan["text"], ":mag: *Investigator*: plan recorded: three files, low risk")
        self.assertIsNone(plan["as"])
        self.slack.scopes = {"chat:write", notify.CUSTOMIZE}
        self.step("SV-40", "pipeline.started", "build started on SV-40-comps", "agent:coordinator")
        self.step("SV-40", "pipeline.review", "code review: APPROVE at abc123", "agent:reviewer")
        lead, code = self.channel_posts()[-2:]
        self.assertEqual((lead["as"], lead["text"]), (("Lead", ":compass:"), "build started on SV-40-comps"))
        self.assertEqual(code["as"], ("Code reviewer", ":eyes:"))
        self.assertEqual(len([p for p in self.channel_posts() if p["thread"] is None]), 1)      # still one thread

    def test_handoff_and_blocker_state_explain_the_next_action(self):
        self.d.task_work = lambda key: {
            "handoff": {"done": "Portion tests passed", "next": "Check the review screen", "owner": "user-reviewer"},
            "blocked": {"action": "Check the missing fixture", "owner": "developer"},
        }
        self.step("SV-44", "pipeline.handoff", "handoff updated", "agent:implementer")
        self.step("SV-44", "pipeline.blocked", "Preview data missing", "agent:coordinator")
        _, handoff, blocker = self.channel_posts()
        self.assertIn("Completed: Portion tests passed\nNext: Check the review screen (owner: user-reviewer)",
                      handoff["text"])
        # Jay's answer 422: the blocked post's Next line left #147; it reads as on main, the block text alone.
        self.assertTrue(blocker["text"].endswith("Preview data missing"))
        self.assertNotIn("Next:", blocker["text"])

    def test_user_check_says_what_was_tested(self):
        self.d.task_work = lambda key: {"userCheck": {"note": "Tried the export on 375px", "at": 1}}
        self.step("SV-47", "pipeline.user_checked", "user check passed", "agent:user-reviewer")
        post = self.channel_posts()[-1]
        self.assertIn("user check passed\nChecked: Tried the export on 375px", post["text"])
        self.assertIn("User reviewer", post["text"])                      # the seat label on the post

    def test_milestones_also_show_in_the_channel_and_small_records_stay_out(self):
        self.step("SV-41", "pipeline.criteria", "criteria updated: 3 criteria", "agent:coordinator")
        self.step("SV-41", "pipeline.evidence", "evidence: screenshot", "agent:user-reviewer")
        self.assertEqual(self.channel_posts(), [])
        self.step("SV-41", "pipeline.merged", "merged: PR #12")
        root, merged = self.channel_posts()
        self.assertEqual((merged["thread"], merged["broadcast"], merged["as"]), (root["ts"], True, None))
        self.assertEqual(merged["text"], "merged: PR #12")                 # ccd's own step: the app's name

    def test_merge_notices_are_one_line(self):
        for kind, text, expected in (
            ("pipeline.merged", "PR #12\n\r\tmerged", "PR #12 merged"),
            ("pipeline.auto_merged", "PR #12\nmerged by ccd\r\tat abc1234", "PR #12 merged by ccd at abc1234"),
            ("pipeline.auto_merge_failed", "auto-merge\nfailed\r\tat abc1234", "auto-merge failed at abc1234"),
        ):
            with self.subTest(kind=kind):
                self.step("SV-41", kind, text)
                post = self.channel_posts()[-1]
                self.assertTrue(post["broadcast"])
                self.assertEqual(post["text"], expected)
                self.assertEqual(self.n.alert_text({"kind": "task.pipeline", "project": "samvision", "text": text,
                                                   "data": {"kind": kind}}), expected)

    def test_auto_merge_failure_drops_paths(self):
        kind = "pipeline.auto_merge_failed"
        text = ("auto-merge failed at abc1234: gh could not merge /srv/server/repos/CommandCenter/x\n"
                "fatal: cannot read C:\\Client\\project")
        expected = "auto-merge failed at abc1234"
        self.step("SV-41", kind, text)
        post = self.channel_posts()[-1]
        self.assertTrue(post["broadcast"])
        self.assertEqual(post["text"], expected)
        self.assertEqual(self.n.alert_text({"kind": "task.pipeline", "project": "samvision", "text": text,
                                           "data": {"kind": kind}}), expected)

    def test_client_merge_posts_nothing(self):
        title = "/srv/server/repos/GauzeMate/x"
        self.d.tasks.get = lambda key: {"key": key, "title": title}
        self.n.conf["channels"]["gauzemate"] = "gauzemate"
        before = list(self.slack.posts)
        self.step("GM-3", "pipeline.merged", "GauzeMate#12 merged", project="gauzemate")
        self.assertEqual(self.slack.posts, before)
        self.assertEqual(self.n.alert_text({"kind": "task.pipeline", "project": "gauzemate", "ref": "GM-3",
                                           "text": title, "data": {"kind": "pipeline.merged"}}), "GM-3 merged")

    def test_own_merge_notice_unchanged(self):
        self.d.tasks.get = lambda key: {"key": key, "title": "/srv/server/repos/CommandCenter/x"}
        for kind, text in (
            ("pipeline.auto_merged", "JayDalool/CommandCenter#7 merged by ccd at abc1234 (green)"),
            ("pipeline.merged", "merged: PR #12"),
        ):
            with self.subTest(kind=kind):
                self.step("CC-7", kind, text, project="commandcenter")
                post = self.channel_posts("CCC")[-1]
                self.assertTrue(post["broadcast"])
                self.assertEqual(post["text"], text)

    def test_handoff_keeps_its_lines(self):
        self.d.task_work = lambda key: {"handoff": {"done": "Tests passed", "next": "Review the screen"}}
        self.step("SV-41", "pipeline.handoff", "handoff updated")
        self.assertEqual(self.channel_posts()[-1]["text"], "Completed: Tests passed\nNext: Review the screen")

    def test_agent_text_is_escaped_and_a_client_project_gets_nothing(self):
        self.step("SV-42", "pipeline.blocked", "blocked: <!channel> <https://evil|Open>", "agent:implementer")
        text = self.channel_posts()[-1]["text"]
        self.assertNotIn("<!channel>", text)
        self.assertNotIn("<https://evil", text)
        before = len(self.slack.posts)
        self.step("GM-3", "pipeline.plan", "plan recorded", "agent:planner", project="gauzemate")
        self.assertEqual(len(self.slack.posts), before)

    def test_a_reply_in_the_tickets_thread_goes_to_the_lead_with_its_key(self):
        self.step("SV-43", "pipeline.gate_opened", "plan gate opened: risky")
        root = self.channel_posts()[0]
        r = self.reply("why risky?", root["ts"], channel="CSV")
        self.assertEqual(r["did"], "lead_nudged")
        self.assertEqual(self.d.delivered[-1][:4], ("samvision", "why risky?", "slack", "SV-43"))

    def test_yes_1_and_approve_in_a_request_thread_go_to_the_lead_as_text_and_confirm_no_gate(self):
        # CC-093: a reply inside the thread of a ticket (or of an unknown thread in the channel) is chat for the lead,
        # never an approval of the gate that is open on the board.
        self.step("CC-43", "pipeline.gate_opened", "plan gate opened: risky", project="commandcenter")
        root = self.channel_posts("CCC")[0]          # the commandcenter channel, where the CC-43 root is posted
        # One plan gate is open and shown to Jay in his DM, as test_a_plan_is_approved_from_the_dm shows one.
        # CC-083 c5: a SamVision plan opens in CommandCenter, so this test uses a CommandCenter ticket: its DM says
        # "Reply approve" in the DM, and a reply in the request thread still confirms nothing.
        self.d.plans["CC-43"] = dict(Replies.PLAN)
        self.d.reviews["CC-43"] = {"verdict": "APPROVE", "note": "sound", "blast": "x"}
        self.send(dict(need("CC-43", "gate", "plan", "commandcenter", text="Plan needs approval: technical review approved"), since=50.0))
        self.assertIn("Reply *approve* to approve this plan", self.slack.posts[-1]["text"])
        for thread in (root["ts"], "999.0001"):
            for text in ("yes", "1", "approve"):
                with self.subTest(thread=thread, text=text):
                    r = self.reply(text, thread, channel="CCC")
                    self.assertTrue(r["did"].startswith("lead_"), r["did"])
                    self.assertEqual(self.d.delivered[-1][1], text)
                    if thread == root["ts"]:
                        # CC-093 (Codex p7 3): the root is in the commandcenter channel and is found there, so the
                        # delivery keeps the ticket key (not only the unknown-thread path).
                        self.assertEqual((self.d.delivered[-1][0], self.d.delivered[-1][3]),
                                         ("commandcenter", "CC-43"))
        self.assertEqual(self.d.confirmed, [])
        self.assertEqual((self.d.answered, getattr(self.d, "unblocked", [])), ([], []))

    def test_a_reply_still_finds_its_ticket_after_the_root_was_pruned(self):
        self.step("SV-46", "pipeline.plan", "plan recorded", "agent:planner")
        root = self.channel_posts()[0]
        self.n._ids = FakeSlack().channels()
        self.n.threads.pop(f"CSV:{root['ts']}")              # a busy week pushed the root out of `threads`
        r = self.reply("is this still needed?", root["ts"], channel="CSV")
        self.assertEqual(r["did"], "lead_nudged")
        self.assertEqual(self.d.delivered[-1][:4], ("samvision", "is this still needed?", "slack", "SV-46"))

    def test_the_thread_survives_a_restart(self):
        self.step("SV-44", "pipeline.plan", "plan recorded", "agent:planner")
        root = self.channel_posts()[0]
        again = notify.Notifier(self.d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=self.slack,
                                clock=self.n.clock)
        run(again.on_event({"source": "tasks", "kind": "task.pipeline", "project": "samvision", "ref": "SV-44",
                            "text": "SV-44 technical review: APPROVE", "data": {"kind": "pipeline.plan_reviewed"}}))
        self.assertEqual(self.channel_posts()[-1]["thread"], root["ts"])

    def test_lead_replies_post_under_the_leads_name(self):
        ts = self.send(need("SV-45", "gate", "merge"))
        self.reply("why?", ts)

        class Chat:
            def get(self, mid):
                return {"id": 9, "conversation": "samvision", "replyTo": 7, "text": "It touches the importer."}
        self.d.chat = Chat()
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 9}}))
        self.assertEqual(self.slack.posts[-1]["text"], ":compass: *SamVision lead*: It touches the importer.")
        self.slack.scopes = {notify.CUSTOMIZE}
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 9}}))
        self.assertEqual((self.slack.posts[-1]["as"], self.slack.posts[-1]["text"]),
                         (("SamVision lead", ":compass:"), "It touches the importer."))


class AnswerFromAnywhere(ReplyBase):
    """Jay, Slack 2026-11-30: "Answer: recommended" in CC-104's thread and "1" in the DM reached the lead as chat and
    question 305 stayed open. A reply that names its question, a pick in a thread that showed the questions, or a
    pick right after a questions DM now records the answer."""

    def setUp(self):
        super().setUp()

        class Tasks:
            def get(self, key):
                return {"key": key, "title": "Proof files and the upgrade"}
        self.d.tasks = Tasks()

    def q(self, qid, rec=0, text="Who starts CC-107's user check?"):
        return {"id": qid, "text": text, "kind": "choice", "answer": None, "recommended": rec,
                "why": "frees four tickets" if rec is not None else None,
                "options": ["You start the check", "Hold CC-107", "Leave it waiting"]}

    def open_(self, key, questions, project="commandcenter"):
        self.d.questions[key] = questions
        self.d.needs_list = self.d.needs_list + [need(key, "questions", None, project=project, text="Questions")]

    def step(self, key, kind, text, project="commandcenter", actor="agent:coordinator"):
        run(self.n.on_event({"source": "tasks", "kind": "task.pipeline", "project": project, "ref": key,
                             "text": f"{key} {text}", "data": {"kind": kind, "actor": actor}}))

    def root(self, key, cid="CCC"):
        return [p for p in self.slack.posts if p["channel"] == cid and p["thread"] is None
                and p["text"].startswith(f"*{key}*")][0]["ts"]

    def test_the_questions_step_shows_the_questions_and_a_pick_in_the_thread_answers(self):
        self.open_("CC-104", [self.q(305)])
        self.step("CC-104", "pipeline.questions", "Claude needs 1 answer")
        post = self.slack.posts[-1]
        self.assertTrue(post["text"].endswith("_"))
        self.assertIn("Claude needs 1 answer", post["text"])
        self.assertIn("*305* · CC-104 · Who starts CC-107's user check?", post["text"])
        self.assertIn(">*1*  You start the check  ⭐ _recommended_: frees four tickets", post["text"])
        self.assertIn("`305 1`", post["text"])
        r = self.reply("ANswer:recomended", self.root("CC-104"), channel="CCC")      # Jay's own words
        self.assertEqual(r["did"], "answered")
        self.assertEqual(self.d.answered, [("CC-104", {"answers": [{"id": 305, "answer": "You start the check"}]},
                                            "jay", True, "slack")])
        self.assertEqual(self.d.delivered, [])                                      # not sent to the lead as chat

    def test_a_pick_in_a_thread_that_never_showed_the_questions_shows_them_first(self):
        self.step("CC-104", "pipeline.plan", "plan recorded")                       # thread from before the change
        self.open_("CC-104", [self.q(305)])
        root = self.root("CC-104")
        r = self.reply("1", root, channel="CCC")
        self.assertEqual(r["did"], "answer_shown")
        self.assertEqual(self.d.answered, [])
        self.assertIn("Nothing was recorded yet.", self.slack.posts[-1]["text"])
        self.assertIn("*305* · CC-104", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("1", root, channel="CCC")["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 305, "answer": "You start the check"}])

    def test_show_me_the_questions_in_a_tickets_thread(self):
        self.step("CC-104", "pipeline.plan", "plan recorded")
        self.open_("CC-104", [self.q(305), self.q(306, rec=1, text="Allow the release check's command?")])
        self.open_("CC-065", [self.q(312)])
        r = self.reply("show me the question of this task", self.root("CC-104"), channel="CCC")
        self.assertEqual(r["did"], "questions_shown")
        text = self.slack.posts[-1]["text"]
        self.assertIn("*305* · CC-104", text)
        self.assertIn("*306* · CC-104", text)
        self.assertNotIn("312", text)                                               # another ticket's
        self.assertEqual(self.d.delivered, [])
        # Two open here: a bare "1" is not guessed, "recommended" takes each one's recommended option.
        self.assertEqual(self.reply("1", self.root("CC-104"), channel="CCC")["did"], "answer_shown")
        self.assertEqual(self.d.answered, [])
        self.assertEqual(self.reply("recommended", self.root("CC-104"), channel="CCC")["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 305, "answer": "You start the check"},
                                                             {"id": 306, "answer": "Hold CC-107"}])

    def test_a_reply_naming_its_question_answers_it_anywhere(self):
        self.open_("CC-104", [self.q(305)])
        self.open_("CC-065", [self.q(311), self.q(312, rec=2)])
        r = self.reply("305 1")                                                     # the DM itself, no thread
        self.assertEqual(r["did"], "answered")
        self.assertEqual(self.d.answered[-1][:2], ("CC-104", {"answers": [{"id": 305, "answer": "You start the check"}]}))
        self.assertIn("*CC-104* · 305: “You start the check”", self.slack.posts[-1]["text"])
        r = self.reply("Q312: recommended", channel="CCC")                          # the project channel
        self.assertEqual(r["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 312, "answer": "Leave it waiting"}])
        self.assertEqual(self.d.delivered, [])

    def test_several_named_answers_across_tickets_are_checked_before_any_is_recorded(self):
        self.open_("CC-104", [self.q(305)])
        self.open_("CC-065", [self.q(312)])
        self.assertEqual(self.reply("305 1\n312 9")["did"], "answer_invalid")      # 312 has three options
        self.assertIn("Question 312 has options 1–3", self.slack.posts[-1]["text"])
        self.assertEqual(self.d.answered, [])
        self.assertEqual(self.reply("305 1\n312 2")["did"], "answered")
        self.assertEqual([(k, b["answers"]) for k, b, *_ in self.d.answered],
                         [("CC-104", [{"id": 305, "answer": "You start the check"}]),
                          ("CC-065", [{"id": 312, "answer": "Hold CC-107"}])])

    def test_a_ticket_key_answers_its_only_question_and_asks_which_of_several(self):
        self.open_("CC-104", [self.q(305)])
        self.open_("CC-065", [self.q(311), self.q(312)])
        self.assertEqual(self.reply("CC-104 1")["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 305, "answer": "You start the check"}])
        r = self.reply("CC-065: recommended")
        self.assertEqual(r["did"], "answer_which")
        self.assertIn("*311* · CC-065", self.slack.posts[-1]["text"])
        self.assertEqual(len(self.d.answered), 1)

    def test_a_question_that_is_not_open_records_nothing(self):
        self.open_("CC-104", [self.q(305)])
        self.assertEqual(self.reply("999 1")["did"], "lead_nudged")                 # a typo: the lead, and ccd says
        self.assertIn("That was not recorded as an answer", self.slack.posts[-1]["text"])
        self.assertEqual(self.reply("CC-200 1")["did"], "lead_nudged")
        self.assertEqual(self.d.answered, [])

    def test_recommended_needs_a_recommended_option(self):
        self.open_("CC-104", [self.q(305, rec=None)])
        r = self.reply("305 recommended")
        self.assertEqual(r["did"], "answer_invalid")
        self.assertIn("no recommended option", self.slack.posts[-1]["text"])
        self.assertEqual(self.d.answered, [])

    def test_a_client_projects_questions_are_never_listed_or_answered(self):
        self.open_("GM-3", [self.q(401)], project="gauzemate")
        self.assertEqual(self.reply("401 1")["did"], "lead_nudged")                 # the CTO, as any DM text
        self.assertEqual(self.d.answered, [])
        self.assertEqual(self.slack.posts[-1]["text"], "Sent to the CTO.")
        self.reply("questions")
        self.assertNotIn("401", self.slack.posts[-1]["text"])

    def test_questions_in_the_dm_lists_every_open_one_with_its_number(self):
        self.open_("CC-104", [self.q(305)])
        self.open_("SV-9", [self.q(42, text="Which comps?")], project="samvision")
        r = self.reply("show me the questions")
        self.assertEqual(r["did"], "questions_shown")
        text = self.slack.posts[-1]["text"]
        self.assertTrue(text.startswith("2 open questions:"))
        self.assertIn("*305* · CC-104", text)
        self.assertIn("*42* · SV-9 · Which comps?", text)

    def test_a_bare_pick_in_the_dm_answers_the_latest_questions_message_only(self):
        ts = self.send(need("CC-104", "questions", None, project="commandcenter"), [self.q(305)])
        self.assertTrue(ts)
        r = self.reply("1")
        self.assertEqual(r["did"], "answered")
        self.assertIn("For *CC-104* (the latest questions message): Answered.", self.slack.posts[-1]["text"])
        # A newer DM that is not a questions message: a bare pick is no longer guessed.
        self.send(need("CC-110", "questions", None, project="commandcenter"), [self.q(320)])
        self.send(need("SV-1", "gate", "merge"))
        r = self.reply("1")
        self.assertEqual(r["did"], "lead_nudged")
        self.assertIn("That was not recorded as an answer", self.slack.posts[-1]["text"])
        self.assertIn("`320 1`", self.slack.posts[-1]["text"])
        self.assertEqual(len(self.d.answered), 1)

    def test_a_bare_pick_in_a_forgotten_dm_thread_never_answers_the_latest_dm(self):
        self.n._call = call_fake_slack
        old = self.send(need("CC-110", "questions", None, project="commandcenter"), [self.q(320)])
        self.n.threads.pop(f"DJAY:{old}")
        self.send(need("CC-104", "questions", None, project="commandcenter"), [self.q(305)])
        self.n.threads["msg:42"] = {"type": "origin", "channel": "DJAY", "ts": old, "conversation": "cto"}
        self.n.store.put("notify:threads", self.n.threads)
        for restarted in (False, True):
            if restarted:
                self.n = notify.Notifier(self.d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=self.slack)
                self.n._call = call_fake_slack
            for thread in (old, "forgotten"):
                for text in ("1", "recommended", "Answer: 1", "yes", "a and c"):
                    with self.subTest(restarted=restarted, thread=thread, text=text):
                        before = len(self.d.delivered)
                        r = self.reply(text, thread)
                        # Never answered: the pick reaches the CTO once, with the note that it was not recorded.
                        self.assertTrue(r["did"].startswith("lead_"), r)
                        self.assertIn("not recorded as an answer", r["say"])
                        self.assertEqual(len(self.d.delivered), before + 1)
        self.assertEqual((self.d.answered, self.d.confirmed, self.d.merged, self.d.deploys), ([], [], [], []))
        self.assertEqual(self.reply("questions", old)["did"], "questions_shown")
        self.assertEqual(self.reply("305 1", old)["did"], "answered")
        for text in ("approve", "fix", "merge", "deploy", "Please check this."):
            self.assertEqual(self.reply(text, old)["did"], "lead_nudged")
        self.d.questions.clear()
        r = self.reply("yes", "forgotten-test")
        # No open question left, so there is nothing to point Jay at: it still goes to the CTO once, unanswered.
        self.assertTrue(r["did"].startswith("lead_"), r)

    def test_the_questions_dm_thread_takes_recommended_and_keeps_free_text(self):
        ts = self.send(need("CC-104", "questions", None, project="commandcenter"), [self.q(305, rec=1)])
        self.assertEqual(self.reply("Answer: recommended", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 305, "answer": "Hold CC-107"}])
        q = {"id": 330, "text": "How many apples?", "kind": "text", "answer": None}
        ts = self.send(need("CC-111", "questions", None, project="commandcenter"), [q])
        self.assertEqual(self.reply("12 apples", ts)["did"], "answered")
        self.assertEqual(self.d.answered[-1][1]["answers"], [{"id": 330, "answer": "12 apples"}])

    def test_ordinary_talk_in_a_tickets_thread_still_reaches_the_lead(self):
        self.step("CC-104", "pipeline.plan", "plan recorded")
        self.open_("CC-104", [self.q(305)])
        r = self.reply("did you merge #162?", self.root("CC-104"), channel="CCC")
        self.assertEqual(r["did"], "lead_nudged")
        self.assertEqual(self.d.delivered[-1][:4], ("commandcenter", "did you merge #162?", "slack", "CC-104"))
        self.assertNotIn("not recorded as an answer", self.slack.posts[-1]["text"])


class LeadFiles(unittest.TestCase):
    """Files a lead sends in Messages (Jay, 2026-11-17: "Upload, chosen projects only"): uploaded for the projects
    Jay switched on, listed by name and size everywhere else, never uploaded for SamVision, the CTO or a client."""

    def setUp(self):
        from ccd import chat as chat_mod
        base = tempfile.mkdtemp()
        self.chat = chat_mod.Chat(os.path.join(base, "chat.db"), os.path.join(base, "files"), 1 << 20)
        self.addCleanup(self.chat.close)
        self.n, self.d, self.slack, _ = make(settings={"slack": True})
        self.d.chat = self.chat

    def lead_sends(self, conv, text, files=(("notes.md", b"# Notes\nThe importer is slow.\n"),)):
        async def chunks(data):
            yield data
        ids = [asyncio.run(self.chat.upload(conv, "lead", f"agent:lead-{conv}", name, chunks(data)))["id"]
               for name, data in files]
        msg = self.chat.add(conv, "lead", f"agent:lead-{conv}", text, via="cli", file_ids=ids)
        run(self.n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": msg["id"]}}))
        return msg

    def test_files_are_listed_by_name_and_size_until_jay_switches_the_project_on(self):
        self.lead_sends("commandcenter", "Here is the report.")
        post = self.slack.posts[-1]
        self.assertEqual(post["channel"], "CCC")
        self.assertEqual(post["text"].split("\n"), [
            ":compass: *Command Center lead*: Here is the report.", ":paperclip: notes.md · 30 bytes",
            "_In CommandCenter → Messages. To get Command Center's files here, switch it on in Settings → Slack and "
            "phone._"])
        self.assertEqual(self.slack.uploads, [])

    def test_a_switched_on_project_gets_each_file_in_the_thread_of_the_leads_words(self):
        self.n.update_settings({"slackFiles": ["commandcenter", "gyst"]})
        self.lead_sends("commandcenter", "Two files.", files=(("a.md", b"alpha"), ("b.txt", b"bravo")))
        post = self.slack.posts[-1]
        self.assertEqual(post["text"], ":compass: *Command Center lead*: Two files.")
        self.assertEqual([(u["channel"], u["thread"], u["name"], u["data"]) for u in self.slack.uploads],
                         [("CCC", post["ts"], "a.md", b"alpha"), ("CCC", post["ts"], "b.txt", b"bravo")])
        self.assertEqual([(t, kw["data"]["conversation"], kw["data"]["size"]) for k, t, kw in self.d.events
                          if k == "notify.file_uploaded"],
                         [("commandcenter: uploaded a.md to Slack", "commandcenter", 5),
                          ("commandcenter: uploaded b.txt to Slack", "commandcenter", 5)])
        self.lead_sends("gyst", "")                                       # a file and no words
        self.assertEqual(self.slack.posts[-1]["text"], ":compass: *GYST / LifeOps lead*: sent 1 file.")
        self.assertEqual(self.slack.uploads[-1]["thread"], self.slack.posts[-1]["ts"])

    def test_an_answer_in_a_slack_thread_brings_its_files_into_that_thread(self):
        self.n.update_settings({"slackFiles": ["commandcenter"]})
        jay = self.chat.add("commandcenter", "jay", "jay", "can you send the log?", via="slack")
        self.n.threads[f"msg:{jay['id']}"] = {"type": "origin", "channel": "DJAY", "ts": "42.0",
                                              "conversation": "commandcenter", "at": self.n.clock()}
        self.lead_sends("commandcenter", "Attached.")
        self.assertEqual((self.slack.posts[-1]["channel"], self.slack.posts[-1]["thread"]), ("DJAY", "42.0"))
        self.assertEqual((self.slack.uploads[-1]["channel"], self.slack.uploads[-1]["thread"]), ("DJAY", "42.0"))

    def test_samvision_the_cto_and_client_projects_never_upload(self):
        for bad in (["samvision"], ["cto"], ["gauzemate"], ["nope"], "commandcenter", [1]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.n.update_settings({"slackFiles": bad})
        self.assertNotIn("samvision", self.n.public()["slackFiles"]["choices"])
        self.n.settings["slackFiles"] = ["samvision", "cto", "commandcenter"]     # however it got there
        self.lead_sends("samvision", "The comps export.", files=(("12 Main St comps.md", b"comps"), ("b.md", b"b")))
        self.assertEqual(self.slack.posts[-1]["text"].split("\n")[1:], [
            "_:paperclip: 2 files in CommandCenter → Messages. SamVision files and their names never go to Slack._"])
        self.assertNotIn("Main St", json.dumps(self.slack.posts))            # a name can carry an address
        self.lead_sends("cto", "Cross-project notes.")
        self.assertIn("1 file in CommandCenter → Messages. The CTO's files and their names never go to Slack.",
                      self.slack.posts[-1]["text"])
        self.assertEqual(self.slack.uploads, [])

    def test_only_a_file_this_lead_sent_in_this_conversation_is_read_for_upload(self):
        async def chunks(data):
            yield data
        theirs = asyncio.run(self.chat.upload("samvision", "lead", "agent:lead-samvision", "comps.md", chunks(b"comps")))
        self.chat.add("samvision", "lead", "agent:lead-samvision", "comps", via="cli", file_ids=[theirs["id"]])
        jays = asyncio.run(self.chat.upload("commandcenter", "jay", "jay", "mine.md", chunks(b"mine")))
        self.chat.add("commandcenter", "jay", "jay", "mine", file_ids=[jays["id"]])
        unsent = asyncio.run(self.chat.upload("commandcenter", "lead", "agent:lead-commandcenter", "draft.md",
                                              chunks(b"draft")))
        for fid in (theirs["id"], jays["id"], unsent["id"]):
            with self.assertRaises(notify.SlackError):
                self.n._lead_file(fid, "commandcenter")

    def test_a_text_file_the_secret_filter_would_change_stays_here(self):
        self.n.update_settings({"slackFiles": ["commandcenter"]})
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl"
        self.lead_sends("commandcenter", "The env.", files=(("env.md", f"TOKEN {jwt}\n".encode()), ("ok.md", b"fine")))
        self.assertEqual([u["name"] for u in self.slack.uploads], ["ok.md"])
        self.assertIn("_In CommandCenter → Messages: it looks like it holds a password, token or key._",
                      self.slack.posts[-1]["text"])
        self.assertNotIn(jwt, json.dumps(self.slack.posts))

    def test_a_client_projects_files_are_not_even_named(self):
        n, d, slack, _ = make(settings={"slack": True}, conf={"channels": {"gauzemate": "gauzemate"}})
        d.chat = self.chat
        n.settings["slackFiles"] = ["gauzemate"]
        self.n, self.slack = n, slack
        self.lead_sends("gauzemate", "Intake form.", files=(("patient-intake.md", b"secret"),))
        self.assertEqual(slack.posts[-1]["text"], ":compass: *GauzeMate lead*: replied. Client project: read it in "
                                                   "CommandCenter.")
        self.assertNotIn("patient-intake", json.dumps(slack.posts))
        self.assertEqual(slack.uploads, [])

    def test_a_file_that_does_not_upload_is_listed_with_the_reason(self):
        self.n.update_settings({"slackFiles": ["commandcenter"]})
        self.slack.upload_error = "files.getUploadURLExternal: missing_scope"
        self.lead_sends("commandcenter", "The log.")
        words, listed = self.slack.posts[-2:]
        self.assertEqual(listed["thread"], words["ts"])
        self.assertEqual(listed["text"].split("\n"), [
            ":paperclip: notes.md · 30 bytes",
            "_In CommandCenter → Messages: Slack has not granted the bot files:write yet "
            "(docs/runbooks/slack-and-ntfy.md)._"])
        self.assertIn("slack file", self.n.status["lastError"])
        self.assertNotIn("notify.file_uploaded", [k for k, _, _ in self.d.events])

    def test_the_bot_tokens_files_scope_shows_in_settings(self):
        self.assertIsNone(self.n.public()["slackFiles"]["scope"])
        self.slack.scopes = {"chat:write"}
        self.assertFalse(self.n.public()["slackFiles"]["scope"])
        self.slack.scopes = {"chat:write", notify.FILES_SCOPE}
        self.assertTrue(self.n.public()["slackFiles"]["scope"])
        self.assertEqual(self.n.public()["slackFiles"]["choices"], ["commandcenter", "gyst", "mfe"])

    def test_the_choice_survives_a_restart(self):
        self.n.update_settings({"slackFiles": ["mfe", "commandcenter", "mfe"]})
        again = notify.Notifier(self.d, {"notify": {}}, slack=FakeSlack())
        self.assertEqual(again.settings["slackFiles"], ["commandcenter", "mfe"])

    def test_sizes_read_as_people_say_them(self):
        self.assertEqual([notify.size_text(n) for n in (0, 820, 14 * 1024, int(3.2 * 1024 * 1024), None)],
                         ["0 bytes", "820 bytes", "14 KB", "3.2 MB", "0 bytes"])


class LeadRepliesWithoutReplyTo(unittest.TestCase):
    def test_an_unthreaded_reply_goes_under_jays_latest_slack_message_to_that_lead(self):
        n, d, slack, _ = make(settings={"slack": True})
        run(n.tick())
        d.needs_list = [need("SV-30", "gate", "merge")]
        run(n.tick())
        ts = slack.posts[-1]["ts"]
        run(n.on_slack({"event": {"type": "message", "user": JAY, "text": "why?", "channel": "DJAY", "ts": "51.0",
                                  "thread_ts": ts}}))

        class Chat:
            def get(self, mid):
                return {"id": 10, "conversation": "samvision", "text": "Because of the importer.", "replyTo": None}
        d.chat = Chat()
        run(n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 10}}))
        self.assertEqual((slack.posts[-1]["channel"], slack.posts[-1]["thread"]), ("DJAY", ts))
        d.chat = type("C", (), {"get": lambda self, mid: {"id": 11, "conversation": "gyst", "text": "hi", "replyTo": None}})()
        run(n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": 11}}))
        self.assertEqual((slack.posts[-1]["channel"], slack.posts[-1]["thread"]), ("CGY", None))


class RealChatShape(unittest.TestCase):
    def test_a_real_lead_reply_threads_back_under_its_slack_message(self):
        from ccd import chat as chat_mod
        base = tempfile.mkdtemp()
        store = chat_mod.Chat(os.path.join(base, "chat.db"), os.path.join(base, "files"), 4096)
        jay = store.add("samvision", "jay", "jay", "why?", via="slack")
        lead = store.add("samvision", "lead", "samvision", "Because of the importer.", reply_to=jay["id"])
        n, d, slack, _ = make(settings={"slack": True})
        d.chat = store
        n.threads[f"msg:{jay['id']}"] = {"type": "origin", "channel": "DJAY", "ts": "42.0", "conversation": "samvision",
                                         "at": n.clock()}
        run(n.on_event({"source": "chat", "kind": "chat.reply", "data": {"messageId": lead["id"]}}))
        self.assertEqual((slack.posts[-1]["channel"], slack.posts[-1]["thread"]), ("DJAY", "42.0"))


class Socket(unittest.TestCase):
    def test_reported_socket_state_follows_connection_lifetime(self):
        async def exercise():
            n, _, _, _ = make()
            n._call = call_fake_slack

            async def check(expected):
                self.assertEqual(n.public()["status"]["socket"], expected)
                self.assertEqual((await n.send_test())["status"]["socket"], expected)

            await check("off")
            n.update_settings({"slack": True})
            await check("reconnecting")
            for mode in ("disconnect", "close", "error", "cancel"):
                with self.subTest(mode=mode):
                    entered = asyncio.Event()

                    class WS:
                        async def __aenter__(self):
                            await check("reconnecting")
                            return self

                        async def __aexit__(self, *args):
                            return False

                        def __aiter__(self):
                            return self.frames()

                        async def frames(self):
                            await check("connected")
                            n.update_settings({"slack": False})
                            await check("off")
                            n.update_settings({"slack": True})
                            await check("connected")
                            entered.set()
                            if mode == "error":
                                raise OSError("closed")
                            if mode == "disconnect":
                                yield '{"type":"disconnect"}'
                            if mode == "cancel":
                                await asyncio.Future()

                    task = asyncio.create_task(n._socket_once(connect=lambda *args, **kwargs: WS()))
                    if mode == "cancel":
                        await asyncio.wait_for(entered.wait(), 2)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    elif mode == "error":
                        with self.assertRaises(OSError):
                            await task
                    else:
                        await task
                    await check("reconnecting")

        run(exercise())

    def test_socket_loop_stays_reconnecting_between_sockets_and_during_backoff(self):
        n, d, slack, _ = make(settings={"slack": True})
        n._call = call_fake_slack
        asks = []

        def socket_url():
            asks.append(n.public()["status"]["socket"])
            if len(asks) == 3:
                d._stopping = True
                raise notify.SlackError("apps.connections.open: invalid_auth")
            return FakeSlack.socket_url(slack)

        def check_open():
            self.assertEqual(n.public()["status"]["socket"], "connected")

        class WS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def __aiter__(self):
                check_open()
                yield '{"type":"disconnect"}'

        async def backoff(delay):
            self.assertEqual(delay, 2)
            self.assertEqual(n.public()["status"]["socket"], "reconnecting")

        slack.socket_url = socket_url
        with mock.patch.object(notify.asyncio, "sleep", backoff):
            run(n.socket_loop(connect=lambda *args, **kwargs: WS()))
        self.assertEqual(asks, ["reconnecting"] * 3)

    def test_envelopes_are_acknowledged_and_events_handled(self):
        n, d, slack, _ = make(settings={"slack": True})
        frames = [{"type": "hello"},
                  {"type": "events_api", "envelope_id": "E1",
                   "payload": {"event": {"type": "message", "user": JAY, "text": "hi", "channel": "CCTO", "ts": "1.1"}}},
                  {"type": "disconnect"}]
        sent = []

        class WS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def __aiter__(self):
                async def gen():
                    for f in frames:
                        yield json.dumps(f)
                return gen()

            async def send(self, raw):
                sent.append(json.loads(raw))

        run(n._socket_once(connect=lambda url, **kw: WS()))
        self.assertEqual(sent, [{"envelope_id": "E1"}])
        self.assertEqual(d.delivered[-1][:2], ("cto", "hi"))


class InTheDaemon(unittest.IsolatedAsyncioTestCase):
    """The daemon's own guard: whatever calls it, Slack closes only a plan or a Low-risk gate."""

    async def asyncSetUp(self):
        self.enterContext(legacy_plan())    # CC-191: the fixtures here plan unsized tickets and need them accepted
        self.store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
        self.ts = TaskStore(":memory:", [{"key": "samvision", "name": "SamVision", "prefix": "SV"},
                                         {"key": "gauzemate", "name": "GauzeMate", "prefix": "GZ"},
                                         {"key": "commandcenter", "name": "CommandCenter", "prefix": "CC"},
                                         {"key": "mfe", "name": "MyFamilyExpenses", "prefix": "MFE"}])
        self.d = Daemon(cfg(meter={"enabled": False}), self.store, None, tasks=self.ts)
        self.d.notifier = notify.Notifier(self.d, {"notify": {}}, slack=FakeSlack())

    async def test_merge_and_deploy_are_refused(self):
        t, _ = self.ts.create("samvision", "Valuation")
        for gate in ("merge", "deploy", "owner", "anything"):
            with self.assertRaises(ActionError) as e:
                await self.d.slack_confirm(t["key"], gate)
            self.assertEqual(e.exception.status, 403)

    async def test_a_blocker_is_cleared_with_via_slack(self):
        t, _ = self.ts.create("samvision", "Valuation")
        self.d.pipeline.plan(t["key"], {"summary": "s", "risk": "low"}, "agent:planner")
        self.d.pipeline.block(t["key"], "needs a sample file", "agent:coordinator")
        r = await self.d.slack_confirm(t["key"], "failure")
        self.assertIsNone(r["work"]["gate"])
        self.assertFalse(r["delivered"])                # no task session in this test
        (data,) = self.ts.db.execute("SELECT data FROM ticket_events WHERE kind='pipeline.gate_confirmed'").fetchone()
        self.assertEqual(json.loads(data).get("via"), "slack")

    async def test_a_plan_is_approved_with_via_slack(self):
        t, _ = self.ts.create("commandcenter", "Decision", needs_jay=True)
        self.d.pipeline.plan(t["key"], {"summary": "s", "risk": "high"}, "agent:planner")
        w = self.d.task_work(t["key"])
        self.assertEqual(w["gate"], "plan")
        r = await self.d.slack_confirm(t["key"], "plan", plan_hash=plan_digest(w["plan"]))
        self.assertIsNone(r["work"]["gate"])
        self.assertEqual(r["work"]["planState"], "accepted")
        (data,) = self.ts.db.execute("SELECT data FROM ticket_events WHERE kind='pipeline.gate_confirmed'").fetchone()
        self.assertEqual(json.loads(data).get("via"), "slack")

    async def test_a_plan_is_approved_only_as_the_dm_showed_it(self):
        t, _ = self.ts.create("commandcenter", "Decision", needs_jay=True)
        self.d.pipeline.plan(t["key"], {"summary": "first", "risk": "high"}, "agent:planner")
        seen = plan_digest(self.d.task_work(t["key"])["plan"])
        with self.assertRaises(ActionError) as e:
            await self.d.slack_confirm(t["key"], "plan")                     # no hash: refused
        self.assertEqual(e.exception.status, 403)
        # Re-planned between the notifier's check and the approval: on this route the gate stays open.
        self.d.pipeline.plan(t["key"], {"summary": "second", "risk": "high"}, "agent:planner")
        self.assertEqual(self.d.task_work(t["key"])["gate"], "plan")
        with self.assertRaises(ActionError) as e:
            await self.d.slack_confirm(t["key"], "plan", plan_hash=seen)
        self.assertEqual(e.exception.status, 409)
        w = self.d.task_work(t["key"])
        self.assertEqual((w["gate"], w["plan"]["summary"]), ("plan", "second"))

    async def test_daemon_and_pipeline_independently_limit_messages_approvals(self):
        self.d.notifier.update_settings({"replyScope": "all"})
        for project, gates in (("commandcenter", ("merge", "deploy", "plan")),
                               ("gauzemate", ("failure",)), ("samvision", ("plan",)), ("mfe", ("plan",))):
            t, _ = self.ts.create(project, "Decision")
            for gate in gates:
                digest = None if project == "commandcenter" else "digest"
                with self.assertRaises(ActionError) as failure:
                    await self.d.messages_confirm(t["key"], gate, digest)
                self.assertEqual(failure.exception.status, 403)
                if project in ("mfe", "samvision"):
                    with self.assertRaises(ActionError) as failure:
                        await self.d.slack_confirm(t["key"], gate, digest)
                    self.assertEqual(failure.exception.status, 403)

    async def test_merges_and_deploys_need_everything_in_the_daemon_too(self):
        t, _ = self.ts.create("samvision", "Valuation")
        self.d.notifier.update_settings({"replyScope": "answers_low_risk"})
        with self.assertRaises(ActionError) as e:
            await self.d.slack_merge(t["key"], "a" * 40)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            await self.d.slack_confirm(t["key"], "deploy")
        self.assertEqual(e.exception.status, 403)
        self.d.notifier.update_settings({"replyScope": "all"})
        with self.assertRaises(ActionError) as e:
            await self.d.slack_confirm(t["key"], "merge")              # a merge is never a bare gate approval
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            await self.d.slack_merge(t["key"], "a" * 40)               # Merge's own checks: nothing is ready
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(ActionError) as e:
            await self.d.act_merge("samvision", [{"key": t["key"], "head": "a" * 40}], actor="jay")
        self.assertEqual(e.exception.status, 403)                      # the API path still needs Developer Unlock

    async def test_a_deploy_from_slack_waits_for_its_plan_and_jays_second_reply(self):
        self.d.notifier.update_settings({"replyScope": "all"})
        t, _ = self.ts.create("samvision", "Valuation")
        k = t["key"]
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation")
        self.d.pipeline.deploy_request(k, "live", "valuation v2", "verifier pass", "agent:coordinator")
        r = await self.d.slack_confirm(k, "deploy")
        self.assertEqual(r["work"]["deploy"]["approvedBy"], "jay:slack")
        with self.assertRaises(TaskError):                             # approved from Slack: no pass before the go
            self.d.pipeline.deployed(k, "live", "pass", "health 200", "agent:coordinator")
        with self.assertRaises(ActionError):                           # no plan recorded yet
            await self.d.slack_deploy(k, "0" * 16)
        for unshowable in ("\n".join(f"{i}. step" for i in range(41)),                 # more than Slack shows whole
                           "1. restart\n-----BEGIN RSA PRIVATE KEY-----\n2. drop\n-----END RSA PRIVATE KEY-----",
                           "1. set token = abcdef123456",                                # the secret filter hides it
                           "1. restart \u202e2. drop",                                   # reads in another order
                           "1. restart web" + "".join(chr(0xE0000 + ord(c)) for c in "2. DROP TABLE users"),  # tags
                           "1. restart\u200b web", "1. restart web\ufe0f", "1. restart\u3164web",
                           "1. restart\rweb",
                           "1. restart web\u00a02. drop",                                # only plain spaces
                           "1. restart web" + " " * 20 + "2. drop",                      # pushed out of sight
                           "1. restart\n```\n~2. drop~"):                               # ends the code block
            with self.assertRaises(TaskError) as e:
                self.d.pipeline.deploy_plan(k, unshowable, "agent:coordinator")
            self.assertEqual(e.exception.status, 400)
        self.d.pipeline.deploy_plan(k, "1. migrate\n2. restart", "agent:coordinator")
        plan = self.d.task_work(k)["deploy"]["plan"]
        with self.assertRaises(ActionError):                           # not the plan Jay saw
            await self.d.slack_deploy(k, "f" * 16)
        r = await self.d.slack_deploy(k, plan_digest(plan))
        self.assertTrue(r["work"]["deploy"]["goAt"])
        self.assertFalse(r["delivered"])                               # no task session in this test
        with self.assertRaises(TaskError):                             # the plan is fixed once Jay said go
            self.d.pipeline.deploy_plan(k, "something else", "agent:coordinator")
        self.d.pipeline.deployed(k, "live", "pass", "health 200", "agent:coordinator")
        (data,) = self.ts.db.execute("SELECT data FROM ticket_events WHERE kind='pipeline.deploy_confirmed'").fetchone()
        self.assertEqual(json.loads(data).get("via"), "slack")

    async def test_a_deploy_approved_in_commandcenter_is_unchanged(self):
        t, _ = self.ts.create("samvision", "Valuation")
        k = t["key"]
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation")
        self.d.pipeline.deploy_request(k, "live", "valuation v2", "verifier pass", "agent:coordinator")
        self.d.pipeline.confirm(k, "deploy", "jay", "gate")
        with self.assertRaises(TaskError) as e:                        # no Slack go for a CommandCenter approval
            self.d.pipeline.deploy_plan(k, "1. restart", "agent:coordinator")
        self.assertIn("approved in CommandCenter", e.exception.message)
        self.d.pipeline.deployed(k, "live", "pass", "health 200", "agent:coordinator")   # Jay confirmed in the pane

    async def test_slack_answers_are_recorded_as_slack(self):
        t, _ = self.ts.create("samvision", "Valuation")
        self.d.pipeline.ask(t["key"], ["Same layout on mobile?"], "agent:coordinator")
        qid = self.d.task_work(t["key"])["questions"][0]["id"]
        await self.d.task_answers(t["key"], {"answers": [{"id": qid, "answer": "Yes"}]}, "jay", developer=True, via="slack")
        q = self.d.task_work(t["key"])["questions"][0]
        self.assertEqual(q["answeredBy"], "jay:slack")
        (data,) = self.ts.db.execute("SELECT data FROM ticket_events WHERE kind='pipeline.answered'").fetchone()
        self.assertEqual(json.loads(data).get("via"), "slack")

    async def test_a_commandcenter_blocker_goes_back_to_implementation_from_slack(self):
        ts = TaskStore(":memory:", [{"key": "commandcenter", "name": "Command Center", "prefix": "CC"},
                                    {"key": "samvision", "name": "SamVision", "prefix": "SV"}])
        d = Daemon(cfg(meter={"enabled": False}), self.store, None, tasks=ts)
        d.notifier = notify.Notifier(d, {"notify": {}}, slack=FakeSlack())
        t, _ = ts.create("commandcenter", "Lanes")
        d.pipeline.plan(t["key"], {"summary": "s", "risk": "low"}, "agent:planner")
        with self.assertRaises(ActionError) as e:                     # not blocked: nothing to fix
            await d.slack_unblock(t["key"], "rework", "x")
        self.assertEqual(e.exception.status, 409)
        d.pipeline.block(t["key"], "tests keep failing", "agent:coordinator")
        r = await d.slack_unblock(t["key"], "rework", "fix the flaky test")
        self.assertEqual(r["work"]["status"], "IN_PROGRESS")
        self.assertIsNone(r["work"]["gate"])
        s, _ = ts.create("samvision", "Valuation")                    # scope "answers": not from Slack here
        d.pipeline.plan(s["key"], {"summary": "s", "risk": "low"}, "agent:planner")
        d.pipeline.block(s["key"], "x", "agent:coordinator")
        with self.assertRaises(ActionError) as e:
            await d.slack_unblock(s["key"], "replan", "y")
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError):
            await d.slack_unblock(t["key"], "merge", "z")

    async def test_client_project_gates_are_refused(self):
        t, _ = self.ts.create("gauzemate", "Intake")
        self.d.pipeline.plan(t["key"], {"summary": "s", "risk": "low"}, "agent:planner")
        self.d.pipeline.block(t["key"], "x", "agent:coordinator")
        with self.assertRaises(ActionError):
            await self.d.slack_confirm(t["key"], "failure")
        t2, _ = self.ts.create("gauzemate", "Intake 2", needs_jay=True)
        self.d.pipeline.plan(t2["key"], {"summary": "s", "risk": "high"}, "agent:planner")
        seen = plan_digest(self.d.task_work(t2["key"])["plan"])
        with self.assertRaises(ActionError) as e:                     # refused as a client project, digest or not
            await self.d.slack_confirm(t2["key"], "plan", plan_hash=seen)
        self.assertIn("client projects", e.exception.message)
        self.assertEqual(self.d.task_work(t2["key"])["gate"], "plan")


class RequestCandidates(unittest.TestCase):
    """CC-093: which Slack messages may become a request ticket (top_level True), and that the lead gets all of them."""
    NOW = 1_000_000.0

    def send(self, **extra):
        n, d, _, _ = make(clock=lambda: self.NOW, settings={"slack": True}, conf={"channels": {"gyst": "gyst"}})
        n._ids = {"gyst": "C_GYST"}
        ev = dict({"type": "message", "user": JAY, "text": "Please add the export button to the report page",
                   "channel": "C_GYST", "ts": f"{self.NOW - 5:.6f}"}, **extra)
        run(n.on_slack({"event": ev}))
        self.assertEqual(len(d.delivered), 1)          # the lead gets it either way
        return d.top_levels[-1]

    def test_a_fresh_message_is_a_candidate(self):
        self.assertTrue(self.send())

    def test_a_message_older_than_an_hour_is_delivered_but_not_a_candidate(self):
        self.assertFalse(self.send(ts=f"{self.NOW - 3601:.6f}"))
        self.assertTrue(self.send(ts=f"{self.NOW - 3599:.6f}"))

    def test_a_message_from_the_future_is_not_a_candidate(self):
        self.assertFalse(self.send(ts=f"{self.NOW + 61:.6f}"))
        self.assertTrue(self.send(ts=f"{self.NOW + 30:.6f}"))

    def test_a_message_without_a_readable_ts_is_not_a_candidate(self):
        self.assertFalse(self.send(ts="soon"))

    def test_a_message_with_attachments_or_files_is_not_a_candidate(self):
        self.assertFalse(self.send(attachments=[{"text": "someone else's words"}]))
        self.assertFalse(self.send(files=[{"id": "F1"}]))

    def test_a_quote_block_is_not_a_candidate(self):
        blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_quote", "elements": []}]}]
        self.assertFalse(self.send(blocks=blocks))

    def test_a_line_starting_with_a_quote_marker_is_not_a_candidate(self):
        self.assertFalse(self.send(text="Please add this:\n> export the report as csv"))
        self.assertFalse(self.send(text="Please add this:\n&gt; export the report as csv"))
        self.assertTrue(self.send(text="Please make 5 > 3 comparisons work in the report"))

    def test_an_oversized_whole_number_ts_is_delivered_but_not_a_candidate(self):
        self.assertFalse(self.send(ts=10 ** 400))

    def test_a_replay_after_500_newer_events_and_a_restart_is_delivered_but_not_a_candidate(self):
        n, d, _, _ = make(clock=lambda: self.NOW, settings={"slack": True}, conf={"channels": {"gyst": "gyst"}})
        n._ids = {"gyst": "C_GYST"}

        def ev(i):
            return {"event": {"type": "message", "user": JAY, "text": f"Please add export button {i}",
                              "channel": "C_GYST", "client_msg_id": f"m{i}", "ts": f"{self.NOW - 100 + i / 100:.6f}"}}
        run(n.on_slack(ev(0)))
        self.assertTrue(d.top_levels[-1])
        for i in range(1, 502):                    # pushes m0 out of the 500 most recent seen events
            run(n.on_slack(ev(i)))
        n2 = notify.Notifier(d, {"ntfy_url": "https://ntfy.sh/topic-abcdef", "notify": {"slack": {
            "jay_member_id": JAY, "channels": {"gyst": "gyst"}}}}, slack=FakeSlack(), clock=lambda: self.NOW,
            ntfy=lambda *a, **k: None, env_path=os.path.join(tempfile.mkdtemp(), "none.env"))
        n2._ids = {"gyst": "C_GYST"}
        before = len(d.delivered)
        run(n2.on_slack(ev(0)))                    # Slack redelivers the oldest message inside the hour
        self.assertEqual(len(d.delivered), before + 1)
        self.assertFalse(d.top_levels[-1])


if __name__ == "__main__":
    unittest.main()


class OverHttp(unittest.TestCase):
    TOKEN = "t" * 43
    DEV = "d" * 43

    def setUp(self):
        from starlette.testclient import TestClient
        from ccd.api import create_app
        store = Store(os.path.join(tempfile.mkdtemp(), "ccd.db"))
        self.d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=None)
        self.d.dev_gate = security.DeveloperGate(self.DEV)
        self.d.notifier = notify.Notifier(self.d, {"notify": {}}, slack=FakeSlack())
        guarded, _app = create_app(self.d, self.TOKEN, 7799)
        self.c = TestClient(guarded, base_url="http://127.0.0.1:7799")
        self.h = {"x-ccd-token": self.TOKEN, "content-type": "application/json"}

    def test_reading_needs_the_token_and_changing_needs_developer_unlock(self):
        self.assertEqual(self.c.get("/api/notify").status_code, 401)
        self.assertFalse(self.c.get("/api/notify", headers=self.h).json()["settings"]["slack"])
        self.assertEqual(self.c.put("/api/notify", content='{"slack": true}', headers=self.h).status_code, 403)
        sid = self.c.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=self.h).json()["session"]
        dev = dict(self.h, **{"x-ccd-developer": sid})
        agent = dict(dev, **{"x-ccd-actor": "agent:coordinator"})
        self.assertEqual(self.c.put("/api/notify", content='{"slack": true}', headers=agent).status_code, 403)
        self.assertEqual(self.c.put("/api/notify", content='{"quietStart": "9pm"}', headers=dev).status_code, 400)
        r = self.c.put("/api/notify", content='{"slack": true, "quietStart": "23:00"}', headers=dev)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["settings"]["slack"], r.json()["settings"]["quietStart"]), (True, "23:00"))

    def test_notify_routes_share_socket_status(self):
        sid = self.c.post("/api/developer/unlock", json={"token": self.DEV}, headers=self.h).json()["session"]
        dev = dict(self.h, **{"x-ccd-developer": sid})
        n = self.d.notifier
        n._call = call_fake_slack
        n.update_settings({"ntfy": True})
        self.assertEqual(self.c.get("/api/notify", headers=self.h).json()["status"]["socket"], "off")
        self.assertEqual(self.c.post("/api/notify/test", json={}, headers=dev).json()["status"]["socket"], "off")
        self.assertEqual(self.c.post("/api/notify/summary", json={}, headers=dev).status_code, 409)
        n.update_settings({"slack": True})
        for opened, expected in ((False, "reconnecting"), (True, "connected")):
            n._socket_open = opened
            for path, response in (
                ("state", self.c.get("/api/notify", headers=self.h)),
                ("test", self.c.post("/api/notify/test", json={}, headers=dev)),
                ("summary", self.c.post("/api/notify/summary", json={}, headers=dev)),
            ):
                with self.subTest(path=path, expected=expected):
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["status"]["socket"], expected)

    def test_release_email_needs_developer_unlock_and_the_test_reports_mail(self):
        # CC-078: the switch is Jay's, behind Developer Unlock, like every notify setting; no new route.
        self.assertFalse(self.c.get("/api/notify", headers=self.h).json()["settings"]["releaseMail"])
        self.assertEqual(self.c.put("/api/notify", content='{"releaseMail": true}', headers=self.h).status_code, 403)
        sid = self.c.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=self.h).json()["session"]
        dev = dict(self.h, **{"x-ccd-developer": sid})
        self.assertEqual(self.c.put("/api/notify", content='{"releaseMail": "on"}', headers=dev).status_code, 400)
        self.assertEqual(self.c.post("/api/notify/test", content="{}", headers=dev).status_code, 409)
        r = self.c.put("/api/notify", content='{"releaseMail": true}', headers=dev)
        self.assertTrue(r.json()["settings"]["releaseMail"])
        mail = r.json()["mail"]
        self.assertEqual((mail["configured"], mail["last"]), (False, None))
        t = self.c.post("/api/notify/test", content="{}", headers=dev)
        self.assertEqual((t.status_code, t.json()["mail"], t.json()["slack"], t.json()["ntfy"]), (200, False, False, False))
        # With a usable mail.env and a fake transport the same route reports mail true.
        from unittest import mock
        from ccd import releasemail
        from .test_release_mail import ENV, Server, fake_smtp_for
        env = os.path.join(tempfile.mkdtemp(), "mail.env")
        with open(env, "w") as f:
            f.write("".join(f"{k}={v}\n" for k, v in ENV.items()))
        os.chmod(env, 0o600)
        self.d.notifier = notify.Notifier(self.d, {"notify": {}}, slack=FakeSlack(), mail_env_path=env)
        self.d.notifier.update_settings({"releaseMail": True})
        server = Server()
        with mock.patch.object(releasemail.smtplib, "SMTP_SSL", fake_smtp_for(server)):
            t = self.c.post("/api/notify/test", content="{}", headers=dev)
        self.assertEqual((t.status_code, t.json()["mail"], len(server.sent)), (200, True, 1))


class QuietListNeverReachesSlack(unittest.IsolatedAsyncioTestCase):
    """CC-085 (answer 457, tech review C3): the weekly quiet-ticket list is a Messages row only. Run through the real
    daemon and notifier, not a hand-built event: main relays chat.reply to Slack, so the event the daemon really emits must
    be one the notifier ignores."""

    async def test_the_real_event_posts_nothing_and_dms_nobody(self):
        from ccd import chat as chat_mod
        base = tempfile.mkdtemp()
        store = Store(os.path.join(base, "ccd.db"))
        ts = TaskStore(":memory:", [{"key": "samvision", "name": "SamVision", "prefix": "SV"}])
        d = Daemon(cfg(meter={"enabled": False}), store, None, tasks=ts)
        d.chat = chat_mod.Chat(os.path.join(base, "chat.db"), os.path.join(base, "files"), 1 << 20)
        self.addCleanup(d.chat.close)
        slack = FakeSlack()
        d.notifier = n = notify.Notifier(d, {"notify": {"slack": {"jay_member_id": JAY}}}, slack=slack,
                                         ntfy=lambda *a, **k: None, env_path=os.path.join(base, "none.env"))
        n.update_settings({"slack": True})
        ts.create("samvision", "Valuation")
        far = d.chat.clock() + 30 * 86400
        d.chat.clock = lambda: far
        d.started = far - 3600
        before = len(slack.posts)                                    # the baseline comes before the sweep can post
        self.assertIsNotNone(d.weekly_quiet_list())                  # the row is written, with an event for Messages
        events = [e for e in store.since(0) if e["kind"].startswith("chat.")]
        self.assertEqual([e["kind"] for e in events], ["chat.quiet_list"])
        for e in events:
            await n.on_event(e)
        self.assertEqual((len(slack.posts), slack.uploads), (before, []))
