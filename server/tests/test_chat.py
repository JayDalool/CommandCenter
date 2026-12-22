"""Messages: Jay's conversations with the CTO and each project lead (ccd/chat.py, ccd/leadchat.py, ccd/chat_cli.py)."""
import asyncio
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from ccd import chat as chat_mod
from ccd import chat_cli
from ccd import leadchat, notify, registry, security

from .helpers import legacy_plan
from .test_notify import FakeSlack

from .test_api import ApiBase, JSON, AUTH
from .test_budget_week import settings, use

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
PDF = b"%PDF-1.7\n" + b"x" * 40
EMPTY_PROMPT = "assistant text\n╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + \
    "─" * 20 + "╯"


async def _chunks(data, size=7):
    for i in range(0, len(data), size):
        yield data[i:i + size]


class Store(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="chat-")
        self.now = [1000.0]
        self.chat = chat_mod.Chat(os.path.join(self.base, "chat.db"), os.path.join(self.base, "files"), 4096,
                                  clock=lambda: self.now[0])

    def tearDown(self):
        self.chat.close()
        shutil.rmtree(self.base)

    def up(self, data, name, side="jay", conv="samvision"):
        return asyncio.run(self.chat.upload(conv, side, "jay" if side == "jay" else "agent:lead", name, _chunks(data)))

    def test_proof_migration_on_a_backup_and_old_queries(self):
        old = sqlite3.connect(os.path.join(self.base, "v0.db"))
        with old:
            old.executescript(chat_mod.SCHEMA)
            old.execute("INSERT INTO messages(conversation,side,author,text,at) VALUES ('cto','jay','jay','hi',1)")
        for has_column in (False, True):
            with self.subTest(has_column=has_column):
                path = os.path.join(self.base, f"copy-{has_column}.db")
                with sqlite3.connect(path) as copy:
                    old.backup(copy)
                    if has_column:
                        copy.execute("ALTER TABLE messages ADD COLUMN proven INTEGER NOT NULL DEFAULT 0")
                for _ in range(2):
                    migrated = chat_mod.Chat(path, self.chat.blob_dir, 4096)
                    try:
                        self.assertEqual(migrated.db.execute("PRAGMA user_version").fetchone(), (1,))
                        row = migrated.get(1)
                        self.assertEqual(row["proven"], 0)
                        self.assertFalse(migrated.is_proven(row))
                        self.assertEqual(migrated.db.execute("SELECT text,seen_at FROM messages").fetchone(),
                                         ("hi", None))
                    finally:
                        migrated.close()
        self.assertEqual(old.execute("PRAGMA user_version").fetchone(), (0,))
        old.close()

    def test_last_at_finds_only_the_lead_side_row_of_that_author_and_ref(self):
        """CC-085: the weekly quiet list is its own stamp, so a lookalike must never count."""
        self.assertIsNone(self.chat.last_at("quiet-list", "ccd"))
        self.chat.add("cto", "lead", "agent:cto", "x", via="cli", ref="quiet-list")        # another author
        self.chat.add("cto", "lead", "ccd", "x", via="cli", ref="other")                   # another ref
        self.chat.add("cto", "jay", "ccd", "x", via="cli", ref="quiet-list")               # another side
        self.chat.add("cto", "lead", "ccd", "x", via="cli")                                # no ref
        self.assertIsNone(self.chat.last_at("quiet-list", "ccd"))
        self.now[0] = 2000.0
        self.chat.add("cto", "lead", "ccd", "list", via="cli", ref="quiet-list")
        self.now[0] = 3000.0
        self.chat.add("cto", "lead", "agent:cto", "later", via="cli", ref="quiet-list")
        self.assertEqual(self.chat.last_at("quiet-list", "ccd"), 2000.0)

    def test_files_are_private_and_typed_from_their_bytes(self):
        self.assertEqual(os.stat(os.path.join(self.base, "chat.db")).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.join(self.base, "files")).st_mode & 0o777, 0o700)
        self.assertEqual(self.up(PNG, "shot.png")["mime"], "image/png")
        self.assertEqual(self.up(PNG, "renamed.pdf")["mime"], "image/png")          # bytes decide, not the name
        self.assertEqual(self.up(PDF, "plan.pdf")["kind"], "pdf")
        self.assertEqual(self.up("# Plan\nété\n".encode(), "notes.md")["mime"], "text/markdown")
        self.assertEqual(self.up(b"hi", "a.txt")["mime"], "text/plain")
        for data, name in ((b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", "x.svg"),
                           (b"<html><script>alert(1)</script></html>", "x.html"),
                           (b"<svg onload=alert(1)>", "x.md.svg"), (b"MZ\x90\x00" + b"\x00" * 30, "x.exe"),
                           (b"# ok\n\xff\xfe broken", "bad.md"), (b"# has\x00nul" + b"x" * 20, "nul.md"), (b"", "e.md")):
            with self.assertRaises(chat_mod.ChatError, msg=name) as e:
                self.up(data, name)
            self.assertEqual(e.exception.status, 415, name)
        with self.assertRaises(chat_mod.ChatError) as e:
            self.up(PNG + b"\x00" * 5000, "big.png")
        self.assertEqual(e.exception.status, 413)
        self.assertEqual(len(os.listdir(os.path.join(self.base, "files"))), 5)   # refused uploads leave nothing

    def test_names_never_become_paths(self):
        f = self.up(PNG, "../../etc/‮passwd.png")
        self.assertEqual(f["name"], "passwd.png")
        self.assertEqual(os.listdir(os.path.join(self.base, "files")), [f["id"]])

    def test_a_message_takes_only_the_senders_own_unsent_files_of_that_conversation(self):
        mine = self.up(PNG, "a.png")
        theirs = self.up(PNG, "b.png", side="lead")
        other = self.up(PNG, "c.png", conv="gyst")
        for fid in (theirs["id"], other["id"], "0" * 32, "../x"):
            with self.assertRaises(chat_mod.ChatError):
                self.chat.add("samvision", "jay", "jay", "look", file_ids=[fid])
        m = self.chat.add("samvision", "jay", "jay", "", file_ids=[mine["id"]])     # a file alone is a message
        self.assertEqual([f["id"] for f in m["files"]], [mine["id"]])
        with self.assertRaises(chat_mod.ChatError):                                  # never sent twice
            self.chat.add("samvision", "jay", "jay", "again", file_ids=[mine["id"]])

    def test_text_rules(self):
        for bad, status in (("", 400), ("   ", 400), ("x" * (chat_mod.TEXT_MAX + 1), 413), ("bell\x07", 400),
                            ("my key is ghp_abcdefghijklmnop1234", 400), ("password: hunter22", 400),
                            ("https://user:pw@host/x", 400)):
            with self.assertRaises(chat_mod.ChatError, msg=bad[:20]) as e:
                self.chat.add("samvision", "jay", "jay", bad)
            self.assertEqual(e.exception.status, status)
        m = self.chat.add("samvision", "jay", "jay", "  line one\r\nline two\t ok  ")
        self.assertEqual(m["text"], "line one\nline two\t ok")

    def test_unseen_seen_summary_and_history_are_kept(self):
        a = self.chat.add("samvision", "jay", "jay", "first")
        self.chat.add("samvision", "jay", "jay", "second")
        self.chat.add("samvision", "lead", "agent:lead-samvision", "answer", reply_to=a["id"])
        with self.assertRaises(chat_mod.ChatError):
            self.chat.add("gyst", "lead", "agent:x", "wrong thread", reply_to=a["id"])
        self.assertEqual([m["text"] for m in self.chat.unseen("samvision", "jay")], ["first", "second"])
        s = self.chat.summary()["samvision"]
        self.assertEqual((s["unread"], s["waiting"], s["last"]["text"]), (1, 2, "answer"))
        self.assertEqual(self.chat.unread_for_jay(), {"samvision": 1})
        self.chat.nudged("samvision")
        self.assertEqual(self.chat.mark_seen("samvision", "jay", a["id"]), 1)
        self.assertEqual(self.chat.nudge_state("samvision")["count"], 0)              # reading resets the reminders
        self.assertEqual(self.chat.waiting_conversations(), ["samvision"])
        self.assertEqual(self.chat.mark_seen("samvision", "jay"), 1)
        self.assertEqual(self.chat.waiting_conversations(), [])
        self.assertEqual([m["text"] for m in self.chat.history("samvision", limit=2)], ["second", "answer"])
        self.assertEqual([m["text"] for m in self.chat.history("samvision", before=a["id"] + 1)], ["first"])

    def test_unsent_files_are_pruned_after_a_day_and_sent_ones_kept(self):
        sent = self.up(PNG, "a.png")
        self.chat.add("samvision", "jay", "jay", "x", file_ids=[sent["id"]])
        left = self.up(PNG, "b.png")
        self.now[0] += chat_mod.PENDING_TTL + 1
        self.assertEqual(self.chat.prune_pending(), 1)
        self.assertEqual(os.listdir(os.path.join(self.base, "files")), [sent["id"]])
        with self.assertRaises(chat_mod.ChatError):
            self.chat.file(left["id"])


    def test_review_fixes_in_the_store(self):
        # the saved name always ends in its type's extension
        self.assertEqual(self.up(PNG, "renamed.pdf")["name"], "renamed.pdf.png")
        self.assertEqual(self.up(PNG, "run.bat")["name"], "run.bat.png")
        self.assertEqual(self.up(PNG, "Shot.JPG.png")["name"], "Shot.JPG.png")
        self.assertEqual(self.up(b"# hi\n", "notes.markdown")["name"], "notes.markdown")
        # secrets in a text file or a name, escape codes and bidi controls in text
        for data, name, status in ((b"# conf\ntoken: abcdefgh\n", "c.md", 400), (PNG, "ghp_abcdefghijklmnop.png", 400),
                                   (b"# red \x1b[31m text", "e.md", 415), ("a \u202e b".encode(), "b.txt", 415)):
            with self.assertRaises(chat_mod.ChatError, msg=name) as e:
                self.up(data, name)
            self.assertEqual(e.exception.status, status, name)
        self.assertEqual(self.up(b"line\r\nnext\r\n", "crlf.txt")["kind"], "markdown")
        for text in ("evil \u202egnp.exe", "zero\u200bwidth", "esc \x1b[2J", "c1 \x9b"):
            with self.assertRaises(chat_mod.ChatError, msg=repr(text)):
                self.chat.add("samvision", "jay", "jay", text)
        self.assertEqual(self.chat.add("samvision", "jay", "jay", "tabs\tand\nlines, émoji 👍")["text"],
                         "tabs\tand\nlines, émoji 👍")
        # ids are bounded
        for bad in (-1, 0, 2 ** 63, True, "3"):
            with self.assertRaises(chat_mod.ChatError, msg=repr(bad)):
                self.chat.add("samvision", "jay", "jay", "x", reply_to=bad)
            with self.assertRaises(chat_mod.ChatError, msg=repr(bad)):
                self.chat.mark_seen("samvision", "jay", bad)

    def test_pending_files_are_capped_and_orphan_blobs_swept(self):
        for i in range(chat_mod.PENDING_MAX):
            self.up(PNG, f"{i}.png", conv="gyst")
        with self.assertRaises(chat_mod.ChatError) as e:
            self.up(PNG, "one-more.png", conv="gyst")
        self.assertEqual(e.exception.status, 429)
        self.up(PNG, "other.png", side="lead", conv="gyst")                          # per side
        orphan = os.path.join(self.base, "files", "f" * 32)
        open(orphan, "wb").close()
        keep = os.path.join(self.base, "files", "notes.txt")                          # not a blob name: left alone
        open(keep, "wb").close()
        self.chat.close()
        self.chat = chat_mod.Chat(os.path.join(self.base, "chat.db"), os.path.join(self.base, "files"), 4096)
        self.assertFalse(os.path.exists(orphan))
        self.assertTrue(os.path.exists(keep))
        self.assertEqual(len(os.listdir(os.path.join(self.base, "files"))), chat_mod.PENDING_MAX + 2)


class ChatApi(ApiBase):
    DEV = "d" * 43
    LEAD = dict(JSON, **{"x-ccd-actor": "agent:lead-samvision"})

    def setUp(self):
        self.enterContext(legacy_plan())    # CC-191: these tests need the plan gate an unsized plan opened before
        super().setUp()

    def equip(self, daemon):
        daemon.dev_gate = security.DeveloperGate(self.DEV)
        self.base = tempfile.mkdtemp(prefix="chatapi-")
        daemon.chat = chat_mod.Chat(os.path.join(self.base, "chat.db"), os.path.join(self.base, "files"), 1 << 20)
        self.started = []

        def starter(argv):
            self.started.append(argv)
            if argv[:2] == ["workspace", "create"]:
                return 0, json.dumps({"result": {"root_pane": {"pane_id": "wL:p1"}}}), ""
            self.fake.add_agent("wL:p1", self.cto_root, name="cto")
            return 0, "{}", ""
        daemon.chat_starter = starter
        self.cto_root = os.path.join(self.base, "home")
        os.makedirs(self.cto_root)
        daemon.cfg["chat_cto_root"] = self.cto_root

    def tearDown(self):
        super().tearDown()
        self.daemon.chat.close()
        shutil.rmtree(self.base)

    def prompts(self):
        return [p for m, p in self.fake.calls if m == "agent.prompt"]

    def send(self, conv, text, headers=JSON, **kw):
        return self.client.post(f"/api/chat/{conv}/messages", content=json.dumps(dict(text=text, **kw)),
                                headers=headers)

    def upload(self, conv, name, data, headers=AUTH):
        return self.client.post(f"/api/chat/files?conversation={conv}&name={name}", content=data,
                                headers=dict(headers, **{"content-type": "application/octet-stream"}))

    def bare_fixture(self):
        daemon = self.daemon
        clock = [1000.]
        daemon.chat.clock = lambda: clock[0]
        daemon.notifier = notify.Notifier(daemon, {"notify": {"slack": {"jay_member_id": "U1"}}},
                                          slack=FakeSlack(), clock=lambda: clock[0])
        daemon.notifier.update_settings({"slack": True, "replyScope": "all"})
        sid = self.post("/api/developer/unlock", {"token": self.DEV}).json()["session"]
        return clock, dict(JSON, **{"x-ccd-developer": sid})

    def shown_plan(self, *, show=True):
        t, _ = self.tickets.create("commandcenter", "Test decision", needs_jay=True)
        key = t["key"]
        self.daemon.pipeline.plan(key, {"summary": "Decision", "risk": "high"}, "agent:planner")
        if show:
            notifier = self.daemon.notifier
            item = next(n for n in notifier.needs() if n["ref"] == key)
            asyncio.run(notifier.send_need(item))
        return key

    def test_only_unlocked_jay_proves_a_bare_approval(self):
        clock, headers = self.bare_fixture()
        key = self.shown_plan()
        conv = "commandcenter"
        lead = dict(headers, **{"x-ccd-actor": "agent:lead-commandcenter"})
        daemon = self.daemon

        def boundaries():
            work = daemon.task_work(key)
            return (dict(daemon.notifier.settings), daemon.actor_tokens.list(), dict(daemon.work.get(conv)),
                    work["size"], work["policy"])

        before = boundaries()
        clock[0] += 1
        raw = self.send(conv, "approve", proven=1).json()["message"]
        self.assertEqual(raw["proven"], 0)
        self.assertIsNone(raw["seenAt"])
        self.assertEqual(self.daemon.task_work(key)["gate"], "plan")
        history = self.get(f"/api/chat/{conv}").json()["messages"]
        self.assertIn("unlock CommandCenter", history[-1]["text"])
        self.get(f"/api/chat/{conv}/inbox", headers=lead)
        # CC-083 key only (Jay, 2026-12-13): a bare "approve" from Messages only asks which ticket; nothing closes.
        bare = self.send(conv, "approve", headers=headers).json()
        self.assertEqual((bare["delivery"], self.daemon.task_work(key)["gate"]), ("handled", "plan"))
        result = self.send(conv, f"approve {key}", headers=headers).json()
        msg = result["message"]
        self.assertEqual((msg["proven"], msg["seenAt"], result["delivery"]), (1, msg["at"], "handled"))
        self.assertIsNone(self.daemon.task_work(key)["gate"])
        self.assertEqual(self.get(f"/api/chat/{conv}/inbox", headers=lead).json()["messages"], [])
        history = self.get(f"/api/chat/{conv}").json()["messages"]
        self.assertEqual(history[-1]["author"], "ccd")
        self.assertIn(f"{key} · plan · Test decision", history[-1]["text"])
        relay_event = {"data": {"messageId": history[-1]["id"]}}
        asyncio.run(self.daemon.notifier.relay_reply(relay_event))
        self.assertIn("CommandCenter", self.daemon.notifier.slack().posts[-1]["text"])
        record = self.tickets.db.execute("SELECT data FROM ticket_events WHERE kind='pipeline.gate_confirmed'").fetchone()
        self.assertEqual(json.loads(record[0])["approvedBy"], "jay:messages")
        forged = self.send(conv, "approve", headers=lead, author="ccd", proven=1).json()["message"]
        self.assertEqual((forged["side"], forged["author"], forged["proven"]),
                         ("lead", "agent:lead-commandcenter", 0))
        self.assertEqual(boundaries(), before)

    # ---- CC-092: answer a ticket's questions by replying to ccd's question message ----

    def ask_fixture(self, project="commandcenter", questions=None):
        t, _ = self.tickets.create(project, "Answer me", needs_jay=True)
        key = t["key"]
        qs = questions or [{"text": "Which layout?", "options": ["wide", "narrow"]}, "Why now?"]
        self.daemon._pipeline_result(*self.daemon.pipeline.ask(key, qs, "agent:coordinator"), actor="agent:coordinator")
        return key

    def question_msg(self, conv="commandcenter"):
        rows = [m for m in self.get(f"/api/chat/{conv}").json()["messages"] if (m.get("ref") or "").startswith("questions:")]
        return rows[-1] if rows else None

    def test_questions_are_posted_once_by_ccd_and_a_proven_reply_answers_them(self):
        clock, headers = self.bare_fixture()
        lead = dict(JSON, **{"x-ccd-actor": "agent:lead-commandcenter"})
        events = []
        self.daemon.store.append = (lambda orig: (lambda source, kind, *a, **kw: (events.append(kind),
                                   orig(source, kind, *a, **kw))[1]))(self.daemon.store.append)
        key = self.ask_fixture()
        msg = self.question_msg()
        self.assertEqual((msg["side"], msg["author"], msg["ref"]), ("lead", "ccd", f"questions:{key}"))
        self.assertIn("a) wide", msg["text"])
        self.assertIn("never approves", msg["text"])
        self.assertNotIn("chat.reply", events)
        record = self.daemon.store.get("chat:questions")[0][str(msg["id"])]
        self.assertEqual(record["key"], key)
        clock[0] += 1
        r = self.send("commandcenter", "1. b\n2. own words", headers=headers, replyTo=msg["id"]).json()
        self.assertEqual(r["message"]["proven"], 1)
        # Jay's reply row is seen; only ccd's usual hand-over of his answers waits for the lead
        inbox = self.get("/api/chat/commandcenter/inbox", headers=lead).json()["messages"]
        self.assertNotIn(r["message"]["id"], [m["id"] for m in inbox])
        q = self.daemon.task_work(key)["questions"]
        self.assertEqual([x["answer"] for x in q], ["narrow", "own words"])
        self.assertEqual(q[0]["answeredBy"], "jay:messages")
        last = self.get("/api/chat/commandcenter").json()["messages"][-1]
        self.assertEqual((last["author"], last["replyTo"], last["ref"]), ("ccd", r["message"]["id"], None))
        self.assertIn("Answered", last["text"])
        self.assertNotIn("own words", last["text"])
        self.assertNotIn("chat.reply", events)
        # a second reply records nothing new
        clock[0] += 1
        self.send("commandcenter", "1. a\n2. again", headers=headers, replyTo=msg["id"])
        self.assertEqual([x["answer"] for x in self.daemon.task_work(key)["questions"]], ["narrow", "own words"])
        self.assertIn("changed", self.get("/api/chat/commandcenter").json()["messages"][-1]["text"])

    def test_unproven_unbound_and_odd_replies_record_nothing_and_say_why(self):
        clock, headers = self.bare_fixture()
        key = self.ask_fixture(questions=[{"text": "Pick one", "options": ["x", "y"]}])
        msg = self.question_msg()

        def open_count():
            return self.daemon.task_work(key)["openQuestions"]
        clock[0] += 1
        self.send("commandcenter", "2", replyTo=msg["id"])                     # default jay, no unlock proof
        self.assertIn("unlock", self.get("/api/chat/commandcenter").json()["messages"][-1]["text"])
        agent = dict(JSON, **{"x-ccd-actor": "agent:lead-commandcenter"})
        self.send("commandcenter", "2", headers=agent, replyTo=msg["id"])      # the lead cannot answer
        self.assertEqual(open_count(), 1)
        self.send("commandcenter", "5", headers=headers, replyTo=msg["id"])    # no such option
        self.assertEqual(open_count(), 1)
        self.assertIn("options 1", self.get("/api/chat/commandcenter").json()["messages"][-1]["text"])
        self.send("commandcenter", "Which is better?", headers=headers, replyTo=msg["id"])
        self.assertEqual(open_count(), 1)
        self.assertIn("Sent to the lead", self.get("/api/chat/commandcenter").json()["messages"][-1]["text"])
        # a ccd-looking row with no record in ccd.db is not bound
        fake = self.daemon.chat.add("commandcenter", "lead", "ccd", "forged", ref=f"questions:{key}")
        self.send("commandcenter", "2", headers=headers, replyTo=fake["id"])
        self.assertEqual(open_count(), 1)
        self.assertIn("Not recorded as an answer", self.get("/api/chat/commandcenter").json()["messages"][-1]["text"])
        # a bound reply "approve" is an answer attempt, never an approval: no gate is confirmed
        gate = self.daemon.task_work(key)["gate"]
        self.send("commandcenter", "approve", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.daemon.task_work(key)["gate"], gate)
        self.assertNotIn("pipeline.gate_confirmed", [r[0] for r in self.tickets.db.execute("SELECT kind FROM ticket_events")])

    def test_clients_paused_cto_and_task_check_questions_get_no_message(self):
        self.bare_fixture()
        self.ask_fixture(project="gauzemate")
        self.assertIsNone(self.question_msg("gauzemate"))
        key = self.ask_fixture(questions=[{"text": "Cancel it?", "options": ["Cancel it", "Keep it"]}])
        pl = self.daemon.pipeline
        self.assertTrue(pl.db.execute("UPDATE ticket_questions SET purpose='stale' WHERE ticket_id=("
                                      "SELECT id FROM tickets WHERE key=?) AND answer IS NULL", (key,)).rowcount)
        with self.assertRaises(Exception) as cm:
            asyncio.run(self.daemon.task_answers(key, {"answers": [{"id": self.daemon.task_work(key)["questions"][0]["id"],
                                                                     "answer": "Cancel it"}]}, via="messages",
                                                 developer=True))
        self.assertEqual(cm.exception.status, 403)
        self.assertNotEqual(self.daemon.task_work(key)["status"], "CANCELLED")

    def last_text(self, conv="commandcenter"):
        return self.get(f"/api/chat/{conv}").json()["messages"][-1]["text"]

    def answers(self, key):
        return [q["answer"] for q in self.daemon.task_work(key)["questions"]]

    def test_two_batches_open_only_the_newest_message_answers(self):
        clock, headers = self.bare_fixture()
        key = self.ask_fixture(questions=[{"text": "A?", "options": ["a1", "a2"]}, "B?"])
        first = self.question_msg()
        self.daemon._pipeline_result(*self.daemon.pipeline.ask(key, ["C?"], "agent:coordinator"), actor="agent:coordinator")
        second = self.question_msg()
        self.assertNotEqual(first["id"], second["id"])
        clock[0] += 1
        self.send("commandcenter", "1. a1\n2. b", headers=headers, replyTo=first["id"])
        self.assertEqual(self.answers(key), [None, None, None])
        self.assertIn("newer question message", self.last_text())
        self.send("commandcenter", "1. a2\n2. b\n3. c", headers=headers, replyTo=second["id"])
        self.assertEqual(self.answers(key), ["a2", "b", "c"])

    def test_a_replaced_answered_or_unreadable_question_record_nothing_and_say_so(self):
        clock, headers = self.bare_fixture()
        # replaced: the message names a question that is no longer the ticket's open one
        key = self.ask_fixture(questions=[{"text": "Old?", "options": ["x", "y"]}])
        msg = self.question_msg()
        rows, _ = self.daemon.store.get("chat:questions")
        rows[str(msg["id"])]["qids"] = [999999]
        self.daemon.store.put("chat:questions", rows)
        self.send("commandcenter", "1", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.answers(key), [None])
        self.assertIn("changed since this message", self.last_text())
        # answered elsewhere first (Decisions or Slack)
        key2 = self.ask_fixture(questions=[{"text": "Which?", "options": ["x", "y"]}])
        msg2 = self.question_msg()
        asyncio.run(self.daemon.task_answers(key2, {"answers": [{"id": self.daemon.task_work(key2)["questions"][0]["id"],
                                                                 "answer": "x"}]}, developer=True, via="app"))
        clock[0] += 1
        self.send("commandcenter", "2", headers=headers, replyTo=msg2["id"])
        self.assertEqual(self.answers(key2), ["x"])
        self.assertIn("changed since this message", self.last_text())
        # its read failed
        key3 = self.ask_fixture(questions=[{"text": "Third?", "options": ["x", "y"]}])
        msg3 = self.question_msg()
        with mock.patch.object(self.daemon, "task_work", side_effect=RuntimeError("db down")):
            clock[0] += 1
            self.send("commandcenter", "2", headers=headers, replyTo=msg3["id"])
        self.assertEqual(self.answers(key3), [None])
        self.assertIn("Could not read", self.last_text())

    def test_a_digest_mismatch_or_a_paused_project_after_posting_records_nothing(self):
        clock, headers = self.bare_fixture()
        key = self.ask_fixture(questions=[{"text": "Pick", "options": ["x", "y"]}])
        msg = self.question_msg()
        rows, _ = self.daemon.store.get("chat:questions")
        rows[str(msg["id"])]["digest"] = "0" * 16
        self.daemon.store.put("chat:questions", rows)
        self.send("commandcenter", "2", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.answers(key), [None])
        rows[str(msg["id"])]["digest"] = self.daemon._qdigest(self.daemon._open_plain_questions(key))
        self.daemon.store.put("chat:questions", rows)
        with mock.patch.object(registry, "paused", return_value="paused for a test"):
            clock[0] += 1
            self.send("commandcenter", "2", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.answers(key), [None])
        self.assertIn("does not take answers", self.last_text())
        clock[0] += 1
        self.send("commandcenter", "2", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.answers(key), ["y"])

    def test_another_projects_ticket_in_a_ccd_row_is_not_answerable(self):
        clock, headers = self.bare_fixture()
        key = self.ask_fixture(questions=[{"text": "Pick", "options": ["x", "y"]}])
        forged = self.daemon.chat.add("samvision", "lead", "ccd", "questions", ref=f"questions:{key}")
        rows, _ = self.daemon.store.get("chat:questions")
        mine = next(r for r in rows.values() if r["key"] == key)
        rows[str(forged["id"])] = dict(mine, conversation="samvision")
        self.daemon.store.put("chat:questions", rows)
        self.send("samvision", "2", headers=headers, replyTo=forged["id"])
        self.assertEqual(self.answers(key), [None])
        self.assertIn("not for a ticket of this project", self.last_text("samvision"))

    def test_yes_no_and_a_one_choice_pick(self):
        clock, headers = self.bare_fixture()
        key = self.ask_fixture(questions=[{"text": "Ship it?", "kind": "yesno"}])
        msg = self.question_msg()
        self.send("commandcenter", "maybe", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.answers(key), [None])
        self.assertIn("yes or no", self.last_text())
        clock[0] += 1
        self.send("commandcenter", "yes", headers=headers, replyTo=msg["id"])
        self.assertEqual(self.answers(key), ["yes"])
        key = self.ask_fixture(questions=[{"text": "Pick", "options": ["first", "second"]}])
        clock[0] += 1
        self.send("commandcenter", "2", headers=headers, replyTo=self.question_msg()["id"])
        self.assertEqual(self.answers(key), ["second"])

    def test_own_projects_get_the_message_and_cto_gets_none(self):
        self.bare_fixture()
        for project in ("gyst", "samvision", "mfe"):
            key = self.ask_fixture(project=project)
            self.assertEqual(self.question_msg(project)["ref"], f"questions:{key}")
        before = len(self.get("/api/chat/cto").json()["messages"])
        self.daemon._questions_to_messages({"key": "CC-001", "project": "cto"})
        self.assertEqual(len(self.get("/api/chat/cto").json()["messages"]), before)

    def test_ambiguous_approvals_are_seen_but_chat_and_replies_reach_the_lead(self):
        clock, headers = self.bare_fixture()
        conv = "commandcenter"
        lead = dict(JSON, **{"x-ccd-actor": "agent:lead-commandcenter"})
        self.assertEqual(self.send(conv, "approve", headers=headers).json()["delivery"], "handled")
        self.assertEqual(self.get(f"/api/chat/{conv}/inbox", headers=lead).json()["messages"], [])
        first = self.shown_plan()
        second = self.shown_plan(show=False)
        clock[0] += 1
        self.assertEqual(self.send(conv, "approve", headers=headers).json()["delivery"], "handled")
        self.assertEqual(self.get(f"/api/chat/{conv}/inbox", headers=lead).json()["messages"], [])
        for key in (first, second):
            self.assertIn(key, self.get(f"/api/chat/{conv}").json()["messages"][-1]["text"])
            self.assertEqual(self.daemon.task_work(key)["gate"], "plan")
        self.daemon.pipeline.confirm(second, "plan", "jay")
        ccd_reply = self.get(f"/api/chat/{conv}").json()["messages"][-1]
        attachment = self.upload(conv, "proof.pdf", PDF).json()["file"]["id"]
        for text, extra in [("approve", {"replyTo": ccd_reply["id"]}), ("approve", {"files": [attachment]}),
                            *((word, {}) for word in ("yes", "ok", "go", "lgtm", "👍"))]:
            msg = self.send(conv, text, headers=headers, **extra).json()["message"]
            self.assertIsNone(msg["seenAt"])
        self.assertEqual(self.daemon.task_work(first)["gate"], "plan")

    def test_messages_refuses_a_shown_plan_without_a_digest(self):
        clock, headers = self.bare_fixture()
        key = self.shown_plan()
        conv = "commandcenter"
        notifier = self.daemon.notifier
        item = next(n for n in notifier.threads.values() if n.get("ref") == key)
        item["planHash"] = None
        clock[0] += 1
        self.assertEqual(self.send(conv, "approve", headers=headers).json()["delivery"], "handled")
        self.assertEqual(self.daemon.task_work(key)["gate"], "plan")
        reply = self.get(f"/api/chat/{conv}").json()["messages"][-1]["text"]
        self.assertIn(f"{key} · plan", reply)
        self.assertNotIn(f"approve {key}", reply)

    def test_timestamps_and_newer_lead_messages_block_both_channels(self):
        clock, headers = self.bare_fixture()
        key = self.shown_plan()
        conv = "commandcenter"
        notifier = self.daemon.notifier
        clock[0] -= 1
        self.send(conv, f"approve {key}", headers=headers)
        self.assertEqual(self.daemon.task_work(key)["gate"], "plan")
        clock[0] += 2
        self.daemon.chat.add(conv, "lead", "agent:lead-commandcenter", "Please approve this other idea")
        clock[0] += 1
        self.send(conv, f"approve {key}", headers=headers)
        event = {"type": "message", "user": "U1", "text": f"approve {key}", "ts": "99.0", "channel": "CCC"}
        self.assertEqual(asyncio.run(notifier.on_slack({"event": event}))["did"], "bare_approval_choice")
        self.assertEqual(self.daemon.task_work(key)["gate"], "plan")
        item = next(n for n in notifier.needs() if n["ref"] == key)
        asyncio.run(notifier.send_need(item))
        clock[0] += 1
        # CC-083 key only: the closing approval names the ticket; a bare approve only asks which one.
        self.send(conv, f"approve {key}", headers=headers)
        self.assertIsNone(self.daemon.task_work(key)["gate"])

    def test_a_forged_post_never_becomes_the_quiet_lists_stamp(self):
        """CC-085: author and ref come from ccd's own call, never from a request body or a header."""
        ccd = dict(JSON, **{"x-ccd-actor": "ccd"})
        self.assertEqual(self.send("cto", "x", headers=ccd, author="ccd", ref="quiet-list").status_code, 400)
        r = self.send("cto", "x", headers=dict(JSON, **{"x-ccd-actor": "agent:cto"}), author="ccd", ref="quiet-list")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["message"]["author"], "agent:cto")
        self.assertIsNone(self.daemon.chat.last_at("quiet-list", "ccd"))

    def test_conversations_are_the_cto_and_each_project(self):
        body = self.get("/api/chat").json()
        ids = [c["id"] for c in body["conversations"]]
        self.assertEqual(ids, ["cto", "samvision", "gyst", "mfe", "gauzemate", "commandcenter"])
        by = {c["id"]: c for c in body["conversations"]}
        self.assertEqual((by["samvision"]["lead"]["running"], by["samvision"]["lead"]["idle"]), (True, True))
        self.assertFalse(by["cto"]["lead"]["running"])
        self.assertTrue(by["gauzemate"]["lead"]["paused"])
        self.assertNotIn("root", json.dumps(body))                                   # no server paths leave
        self.assertEqual(self.get("/api/chat/nope").status_code, 404)
        self.assertEqual(self.client.get("/api/chat").status_code, 401)

    def test_jays_message_is_stored_and_the_idle_lead_gets_only_the_fixed_nudge(self):
        self.fake.tails["wE:p2"] = EMPTY_PROMPT
        words = "Please draw the auth flow as a diagram"
        r = self.send("samvision", words)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["delivery"], "nudged")
        sent = self.prompts()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["target"], "wE:p2")
        self.assertEqual(sent[0]["text"], leadchat.NUDGE_TEXT.format(conv="samvision", bin=leadchat.SCRIPTS))
        self.assertNotIn("auth flow", sent[0]["text"])                              # C2 b: never Jay's words
        kinds = [e["kind"] for e in self.store.since(0)]
        self.assertIn("chat.sent", kinds)
        self.assertNotIn(words, json.dumps(self.store.since(0)))                    # events carry no text

    def test_a_draft_in_the_leads_input_line_or_a_busy_lead_queues_and_the_tick_nudges_later(self):
        self.fake.tails["wE:p2"] = EMPTY_PROMPT.replace("> " + " " * 16, "> half a sentence Jay is typing")
        self.assertEqual(self.send("samvision", "one").json()["delivery"], "queued")
        self.fake.set_status("wE:p2", "working")
        self.assertEqual(self.send("samvision", "two").json()["delivery"], "queued")
        self.assertEqual(self.prompts(), [])
        self.fake.set_status("wE:p2", "idle")
        self.fake.tails["wE:p2"] = EMPTY_PROMPT
        self.client.portal.call(self.daemon.chat_tick)
        self.assertEqual(len(self.prompts()), 1)                                     # one nudge for both
        self.client.portal.call(self.daemon.chat_tick)
        self.assertEqual(len(self.prompts()), 1)                                     # not again within NUDGE_EVERY
        later = time.time() + leadchat.NUDGE_EVERY + 1
        for _ in range(5):
            self.client.portal.call(lambda: self.daemon.chat_tick(now=later))
            later += leadchat.NUDGE_EVERY + 1
        self.assertEqual(len(self.prompts()), leadchat.NUDGE_MAX)                    # then it stops reminding

    NAMED_EMPTY = "assistant text\n" + "─" * 20 + " cto ─\n❯ \n" + "─" * 30

    def test_a_named_cto_box_is_nudged_from_the_app_and_from_slack(self):
        """CC-176: the CTO's box has its session name in the border; that must not read as a draft."""
        self.fake.add_agent("wL:p1", self.cto_root, name="cto")
        self.settle()
        self.fake.tails["wL:p1"] = self.NAMED_EMPTY
        self.assertEqual(self.send("cto", "from the app").json()["delivery"], "nudged")
        self.assertEqual(len(self.prompts()), 1)
        self.daemon.chat.db.execute("DELETE FROM nudges")      # a second nudge inside NUDGE_EVERY is suppressed
        r = self.client.portal.call(lambda: self.daemon.deliver_to_lead("cto", "from slack", via="slack"))
        self.assertEqual(r["delivery"], "nudged")
        self.assertEqual(len(self.prompts()), 2)
        self.assertEqual({p["target"] for p in self.prompts()}, {"wL:p1"})
        self.assertEqual(self.prompts()[0]["text"], leadchat.NUDGE_TEXT.format(conv="cto", bin=leadchat.SCRIPTS))

    def test_the_unread_backlog_from_before_the_start_is_never_nudged_in_a_burst(self):
        old = self.daemon.started - 14 * 86400
        for conv in ("samvision", "commandcenter"):
            m = self.daemon.chat.add(conv, "jay", "jay", "old question")
            self.daemon.chat.db.execute("UPDATE messages SET at=? WHERE id=?", (old, m["id"]))
        self.fake.tails["wE:p2"] = EMPTY_PROMPT
        for _ in range(3):
            self.client.portal.call(self.daemon.chat_tick)
        self.assertEqual(self.prompts(), [])
        self.assertEqual(set(self.daemon.chat.waiting_conversations()) & {"samvision", "commandcenter"},
                         {"samvision", "commandcenter"})       # still unread, still listed

    def test_a_message_sent_after_the_start_is_nudged_even_when_the_lead_was_busy_for_hours(self):
        self.fake.set_status("wE:p2", "working")
        self.assertEqual(self.send("samvision", "later").json()["delivery"], "queued")
        self.fake.set_status("wE:p2", "idle")
        self.fake.tails["wE:p2"] = EMPTY_PROMPT
        self.client.portal.call(lambda: self.daemon.chat_tick(now=time.time() + 2 * 3600))
        self.assertEqual(len(self.prompts()), 1)

    def test_offline_and_paused_leads(self):
        self.assertEqual(self.send("gyst", "hello").json()["delivery"], "lead-offline")
        self.assertEqual(self.send("gauzemate", "hello").json()["delivery"], "lead-paused")
        self.assertEqual(self.prompts(), [])

    def test_the_lead_reads_its_inbox_and_replies_with_files(self):
        self.send("samvision", "first")
        self.send("samvision", "second")
        self.assertEqual(self.get("/api/chat/samvision/inbox").status_code, 403)    # Jay reads the conversation
        peek = self.get("/api/chat/samvision/inbox?peek=1", headers=self.LEAD).json()
        self.assertEqual(len(peek["messages"]), 2)
        box = self.get("/api/chat/samvision/inbox", headers=self.LEAD).json()
        self.assertEqual([m["text"] for m in box["messages"]], ["first", "second"])
        self.assertEqual(self.get("/api/chat/samvision/inbox", headers=self.LEAD).json()["messages"], [])
        f = self.upload("samvision", "flow.png", PNG, headers=dict(AUTH, **{"x-ccd-actor": "agent:lead-samvision"}))
        self.assertEqual(f.status_code, 200, f.text)
        fid = f.json()["file"]["id"]
        r = self.send("samvision", "Here it is", headers=self.LEAD, files=[fid], replyTo=box["messages"][0]["id"])
        self.assertEqual(r.status_code, 200, r.text)
        ev = [e for e in self.store.since(0) if e["kind"] == "chat.reply"][-1]
        self.assertEqual(ev["data"]["messageId"], r.json()["message"]["id"])
        self.assertEqual(self.get("/api/state").json()["chat"], {"unread": 1})
        hist = self.get("/api/chat/samvision").json()["messages"]
        self.assertEqual([(m["side"], m["text"]) for m in hist],
                         [("jay", "first"), ("jay", "second"), ("lead", "Here it is")])
        d = self.get(f"/api/chat/files/{fid}")
        self.assertEqual(d.content, PNG)
        self.assertEqual(d.headers["content-type"], "application/octet-stream")
        self.assertTrue(d.headers["content-disposition"].startswith("attachment;"))
        self.assertIn("sandbox", d.headers["content-security-policy"])
        self.assertEqual(self.post("/api/chat/samvision/seen", {}, headers=self.LEAD).status_code, 403)
        self.assertEqual(self.post("/api/chat/samvision/seen", {}).json()["seen"], 1)
        self.assertEqual(self.get("/api/state").json()["chat"], {"unread": 0})

    def test_uploads_are_checked(self):
        self.assertEqual(self.upload("samvision", "x.svg", b"<svg onload=alert(1)>" + b" " * 20).status_code, 415)
        self.assertEqual(self.upload("nope", "x.png", PNG).status_code, 404)
        r = self.client.post("/api/chat/files?conversation=samvision&name=x.png", content=PNG,
                             headers=dict(AUTH, **{"content-type": "image/png"}))
        self.assertEqual(r.status_code, 415)                                         # octet-stream only
        self.assertEqual(self.get("/api/chat/files/" + "0" * 32).status_code, 404)
        self.assertEqual(self.get("/api/chat/files/..%2F..%2Fetc").status_code, 404)
        bad = self.upload("samvision", "x.png", PNG, headers=dict(AUTH, **{"x-ccd-actor": "nobody"}))
        self.assertEqual(bad.status_code, 400)

    def test_jay_starts_a_stopped_lead_after_the_budget_check(self):
        self.send("cto", "Which repos are active?")
        self.assertEqual(self.post("/api/chat/cto/start", {}).status_code, 409)       # switched off by default
        self.daemon.cfg["chat_start_leads"] = True
        self.assertEqual(self.post("/api/chat/cto/start", {}, headers=dict(JSON, **{"x-ccd-actor": "agent:x"}))
                         .status_code, 403)
        self.daemon.cfg["budgets"] = {"company": {"monthly_usd": 0}}
        self.assertEqual(self.daemon.chat_budget_check("cto"), [])
        self.daemon.budget_holds_on = True
        self.tickets.add_budget_change("jay", "hq", "settings", settings())
        use(self.tickets.db, time.time(), 85)
        r = self.post("/api/chat/cto/start", {})
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.json()["needsApproval"])
        self.assertEqual([(line["scope"], line["period"]) for line in r.json()["overBudget"]],
                         [("account", "week")])
        self.assertEqual(self.started, [])                                            # nothing ran
        self.fake.tails["wL:p1"] = EMPTY_PROMPT
        r = self.post("/api/chat/cto/start", {"overBudgetOk": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["started"])
        self.assertEqual(self.started[0], ["workspace", "create", "--cwd", os.path.realpath(self.cto_root),
                                           "--label", "lead cto", "--no-focus"])
        self.assertEqual(self.started[1][:6], ["agent", "start", "cto", "--kind", "claude", "--pane"])
        self.assertIn("budget.over_budget_press", [e["kind"] for e in self.store.since(0)])
        self.assertEqual(r.json()["delivery"], "nudged")
        r = self.post("/api/chat/cto/start", {})                                     # running now: no second one
        self.assertFalse(r.json()["started"])
        self.assertEqual(len(self.started), 2)

    def test_switch_off_starts_a_stopped_lead_with_weekly_and_legacy_holds(self):
        self.assertFalse(self.daemon.budget_holds_on)
        self.daemon.cfg["chat_start_leads"] = True
        self.daemon.cfg["budgets"] = {"company": {"monthly_usd": 0}}
        self.tickets.add_budget_change("jay", "hq", "settings", settings())
        use(self.tickets.db, time.time(), 100)
        r = self.post("/api/chat/cto/start", {})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["started"])
        self.assertNotIn("needsApproval", r.json())

    def test_a_paused_project_or_a_lead_waiting_for_adoption_is_never_started(self):
        self.daemon.cfg["chat_start_leads"] = True
        self.assertEqual(self.post("/api/chat/gauzemate/start", {}).status_code, 409)
        self.assertEqual(self.started, [])

    def test_slack_delivery_uses_the_same_store(self):
        self.fake.tails["wE:p2"] = EMPTY_PROMPT
        out = self.client.portal.call(lambda: self.daemon.deliver_to_lead("samvision", "From my phone", via="slack",
                                                                 ref="SV-071"))
        self.assertEqual((out["delivery"], out["message"]["via"], out["message"]["ref"]), ("nudged", "slack", "SV-071"))
        with self.assertRaises(Exception):
            self.client.portal.call(lambda: self.daemon.deliver_to_lead("samvision", "x", author="agent:x"))


    def test_a_lead_is_bound_to_its_own_conversation(self):
        self.send("samvision", "for samvision only")
        other = dict(JSON, **{"x-ccd-actor": "agent:lead-gyst"})
        merge = dict(JSON, **{"x-ccd-actor": "agent:merge-bot"})
        for h in (other, merge):
            self.assertEqual(self.get("/api/chat/samvision/inbox", headers=h).status_code, 403)
            self.assertEqual(self.send("samvision", "spoof", headers=h).status_code, 403)
            self.assertEqual(self.upload("samvision", "x.png", PNG, headers=dict(AUTH, **{"x-ccd-actor": h["x-ccd-actor"]}))
                             .status_code, 403)
        for h in (self.LEAD, other):                                                  # Jay's views are Jay's
            self.assertEqual(self.get("/api/chat", headers=h).status_code, 403)
            self.assertEqual(self.get("/api/chat/samvision", headers=h).status_code, 403)
        f = self.upload("samvision", "a.png", PNG).json()["file"]["id"]
        self.send("samvision", "with a file", files=[f])
        self.assertEqual(self.get(f"/api/chat/files/{f}", headers=self.LEAD).status_code, 200)
        self.assertEqual(self.get(f"/api/chat/files/{f}", headers=other).status_code, 404)
        cto = dict(JSON, **{"x-ccd-actor": "agent:cto"})
        self.assertEqual(self.get("/api/chat/cto/inbox", headers=cto).status_code, 200)
        self.assertEqual(self.get("/api/chat/samvision/inbox", headers=cto).status_code, 403)

    def test_jay_is_rate_limited_per_conversation_and_ids_are_bounded(self):
        for i in range(leadchat.JAY_PER_MINUTE):
            self.assertEqual(self.send("gyst", f"m{i}").status_code, 200)
        self.assertEqual(self.send("gyst", "one too many").status_code, 429)
        self.assertEqual(self.send("mfe", "another conversation").status_code, 200)
        for q in ("before=9" * 1 + "9" * 30, "before=-1", "before=%C2%B2", "limit=1e3"):
            self.assertEqual(self.get(f"/api/chat/mfe?{q}").status_code, 400, q)
        self.assertEqual(self.post("/api/chat/mfe/seen", {"upTo": 2 ** 70}).status_code, 400)


class Cli(unittest.TestCase):
    def test_conversation_from_the_folder_and_actor(self):
        from ccd import registry
        root = registry.PROJECTS["samvision"]["root"]
        self.assertEqual(chat_cli.conversation_here(root + "/web"), "samvision")
        self.assertIsNone(chat_cli.conversation_here("/"))
        self.assertEqual(chat_cli.actor_for("samvision"), "agent:lead-samvision")
        self.assertEqual(chat_cli.actor_for("cto"), "agent:cto")

    def test_a_symlinked_cache_folder_is_refused(self):
        base = tempfile.mkdtemp(prefix="chatcli-")
        elsewhere = tempfile.mkdtemp(prefix="chatcli-x-")
        os.symlink(elsewhere, os.path.join(base, "samvision"))
        msg = {"id": 1, "files": [{"id": "b" * 32, "name": "x.png"}]}
        with mock.patch.object(chat_cli, "CACHE", base), mock.patch.object(chat_cli, "_raw", return_value=(0, PNG)):
            [(f, path, err)] = chat_cli.save_files("samvision", msg, "agent:lead-samvision")
        self.assertIsNone(path)
        self.assertIn("symlink", err)
        self.assertEqual(os.listdir(elsewhere), [])
        shutil.rmtree(base)
        shutil.rmtree(elsewhere)

    def test_inbox_prints_messages_and_saves_files_under_the_cache(self):
        base = tempfile.mkdtemp(prefix="chatcli-")
        msg = {"id": 7, "at": 0, "via": "app", "text": "see attached",
               "files": [{"id": "a" * 32, "name": "../../x.png", "mime": "image/png", "size": 10}]}
        out = io.StringIO()
        with mock.patch.object(chat_cli, "CACHE", base), \
                mock.patch.object(chat_cli, "call", return_value=(0, {"messages": [msg], "recent": []})), \
                mock.patch.object(chat_cli, "_raw", return_value=(0, PNG)):
            self.assertEqual(chat_cli.inbox("samvision", out=out), 0)
        text = out.getvalue()
        self.assertIn("see attached", text)
        saved = os.path.join(base, "samvision", f"7-{'a' * 8}-x.png")
        self.assertIn(saved, text)
        with open(saved, "rb") as fh:
            self.assertEqual(fh.read(), PNG)
        shutil.rmtree(base)

    def test_inbox_text_shows_the_ticket_a_slack_message_came_from(self):
        # Slack, 2026-11-30: the lead found CC-104 only in --json and asked Jay which task he meant.
        msgs = [{"id": 8, "at": 0, "via": "slack", "ref": "CC-104", "text": "Answer: recommended", "files": []},
                {"id": 9, "at": 0, "via": "slack", "ref": None, "text": "hello", "files": []}]
        out = io.StringIO()
        with mock.patch.object(chat_cli, "call", return_value=(0, {"messages": msgs, "recent": []})):
            self.assertEqual(chat_cli.inbox("commandcenter", out=out), 0)
        lines = out.getvalue().splitlines()
        self.assertTrue(any(line.startswith("#8 · ") and line.endswith(" · from Slack · CC-104") for line in lines))
        self.assertTrue(any(line.startswith("#9 · ") and line.endswith(" · from Slack") for line in lines))


if __name__ == "__main__":
    unittest.main()
