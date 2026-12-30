"""The delivery flow (ccd/flow.py over ccd/pipeline.py): sizes, acceptance criteria, intake, technical review, user
check, the closing note, WIP limits, children before parents, stale tickets, and the flow / handoffs read shapes."""
import datetime
import json
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from ccd import flow, pipeline, pipeline_cli, tasks
from ccd.pipeline import Pipeline
from ccd.tasks import TaskError, TaskStore
from tests.helpers import handoff_as, legacy_plan, legacy_start, make_proof, seen_marks, verify_as

PROJECTS = [{"key": "samvision", "name": "SamVision", "prefix": "SV"}, {"key": "gyst", "name": "GYST", "prefix": "GYST"},
            {"key": "commandcenter", "name": "Command Center", "prefix": "CC"}]
PLAN = {"summary": "Show the valuation comparison", "approach": "new view", "reproduced": "yes",
        "findings": ["the comps query ignores sold dates"]}
HEAD = "abcdef1234567890abcdef1234567890abcdef12"
HEAD2 = "1234567890abcdef1234567890abcdef12345678"
WT = "/srv/server/worktrees/sv/"


class Base(unittest.TestCase):
    def setUp(self):
        self.ts = TaskStore(":memory:", PROJECTS)
        self.pl = Pipeline(self.ts)
        self.pl.evidence_root = tempfile.mkdtemp(prefix="ev-")      # CC-104: a private root, synthetic files only

    def ticket(self, project="samvision", description="Comps table is empty for sold homes", **fields):
        return self.ts.create(project, "Valuation comparison", description=description, **fields)[0]["key"]

    def sized(self, size="standard", **fields):
        k = self.ticket(**fields)
        self.pl.intake(k, size, ["Five comps show", "Sold dates are used"], "agent:coordinator", priority="MEDIUM")
        return k

    def pr(self, head=HEAD):
        # CC-104 c7: the changed files at this head (a test file: no UI work), as the poll reads them.
        return {"ref": "JayDalool/SamVisionAI#1", "head": head, "ciGreen": True, "draft": False,
                "files": [{"path": "server/tests/test_x.py", "changeType": "MODIFIED"}], "filesComplete": True}

    def planned(self, size="standard", **fields):
        k = self.sized(size, **fields)
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        return k

    def approved(self, **fields):
        k = self.planned(**fields)
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "small, contained", blast="one view",
                            tests=["unit"], session="tr-1")
        return k

    def in_review(self, k):
        self.pl.start(k, f"{k}-valuation", WT + k, "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")

    seed = 0

    def proof(self, k, head=HEAD, ui=False):
        Base.seed += 1      # each call makes bytes no other proof has had (the same bytes are another ticket's)
        return make_proof(self.pl.evidence_root, self.ts.get(k)["project"], k, head, ui=ui, seed=Base.seed)

    def marks(self, k, tag=""):
        return seen_marks([c["id"] for c in self.pl.work(k)["criteria"]], tag)

    def passed(self, k, head=HEAD, ui=None):
        if ui is None:      # a label or flag that puts UI work on the route asks for the two views
            ui = bool(pipeline.policy(self.ts.get(k)).get("ui"))
        return self.pl.user_check(k, "pass", head, "agent:user-reviewer", "tried both", self.marks(k),
                                  pr=self.pr(head), session="ur-1", proof=self.proof(k, head, ui))

    def status(self, k):
        return self.ts.get(k)["status"]

    def refused(self, status, fn, *a, **kw):
        with self.assertRaises(TaskError) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.status, status, e.exception.message)
        return e.exception.message


class MessageRequests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from ccd.chat import Chat
        from ccd.daemon import Daemon
        from ccd.store import Store

        from .helpers import cfg

        root = Path(self.enterContext(TemporaryDirectory()))
        projects = [{"key": "gyst", "name": "GYST", "prefix": "GYST"},
                    {"key": "commandcenter", "name": "Command Center", "prefix": "CC"}]
        self.tasks = TaskStore(":memory:", projects)
        self.addCleanup(self.tasks.close)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.daemon = Daemon(cfg(), self.store, None, tasks=self.tasks, policy={})
        self.daemon.chat = Chat(root / "messages.db", root / "blobs", max_bytes=1024)
        self.addCleanup(self.daemon.chat.close)
        self.source = "Please implement the synthetic request with private scratch details."
        self.lead = self.daemon.lead_actor("gyst")
        self.tokens = {project: self.daemon.actor_tokens.issue(self.daemon.lead_actor(project), "jay",
                                                              project=project)["token"]
                       for project in ("gyst", "commandcenter")}
        self.daemon._chat_deliver = mock.AsyncMock(return_value="queued")

    def source_message(self, project="gyst", via="app"):
        import asyncio

        if via == "slack":
            result = asyncio.run(self.daemon.deliver_to_lead(project, self.source, verified_jay=True,
                                                                  top_level=True))
        else:
            result = asyncio.run(self.daemon.chat_send(project, {"text": self.source}, "jay", verified_jay=True))
        return result["message"]

    def request(self, mid, project="gyst"):
        return {"project": project, "title": "Add synthetic backlog item",
                "description": "Track the requested example.", "fromMessage": mid}

    def refused(self, status, fn, *args):
        from ccd.daemon import ActionError

        with self.assertRaises(ActionError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.status, status)
        self.assertNotIn(self.source, str(caught.exception.message))
        return caught.exception.message

    def test_one_inbox_ticket_and_provenance_for_each_jay_source(self):
        for project, via in (("gyst", "slack"), ("commandcenter", "app")):
            with self.subTest(via=via):
                message = self.source_message(project, via)
                body = self.request(message["id"], project)
                actor = self.daemon.lead_actor(project)
                ticket = self.daemon.task_create(body, actor, self.tokens[project])
                self.assertEqual((ticket["project"], ticket["status"]), (project, "INBOX"))
                self.assertEqual([(link["provider"], link["kind"], link["ref"]) for link in ticket["links"]],
                                 [("messages", "request", f"{project}:{message['id']}")])
                before = list(self.tasks.db.iterdump())
                msg = self.refused(409, self.daemon.task_create, body, actor, self.tokens[project])
                self.assertIn(ticket["key"], msg)
                self.assertEqual(list(self.tasks.db.iterdump()), before)
                events = [event for event in self.store.since(0) if event["ref"] == ticket["key"]]
                self.assertEqual([event["kind"] for event in events], ["task.created"])
                self.assertEqual(events[0]["data"], {"fromMessage": message["id"], "conversation": project})
                self.assertNotIn(self.source, json.dumps([ticket, events]))

    def test_request_link_failure_rolls_back_ticket_and_counter(self):
        before = list(self.tasks.db.iterdump())
        audit = self.tasks._audit

        def fail_link_audit(tid, actor, kind, *args, **kwargs):
            if kind == "linked":
                raise TaskError(400, "link audit failed")
            return audit(tid, actor, kind, *args, **kwargs)

        with mock.patch.object(self.tasks, "_audit", side_effect=fail_link_audit):
            with self.assertRaises(TaskError):
                self.tasks.create_requested("gyst", "Synthetic request", "", self.lead, "gyst", 1)
        self.assertEqual(list(self.tasks.db.iterdump()), before)
        ticket = self.tasks.create_requested("gyst", "Synthetic request", "", self.lead, "gyst", 1)
        with self.assertRaises(TaskError) as caught:
            self.tasks.create_requested("gyst", "Synthetic request", "", self.lead, "gyst", 1)
        self.assertEqual(caught.exception.status, 409)
        self.assertIn(ticket["key"], caught.exception.message)

    def test_wrong_lead_paused_project_and_invalid_source_never_create(self):
        good = self.source_message(via="slack")
        wrong = self.source_message("commandcenter")
        reply = self.daemon.chat.add("gyst", "lead", self.lead, self.source, via="cli")
        non_app = self.daemon.chat.add("gyst", "jay", "jay", self.source, via="cli")
        before = list(self.tasks.db.iterdump())
        self.refused(403, self.daemon.task_create, self.request(good["id"]), "agent:lead-commandcenter",
                     self.tokens["commandcenter"])
        for mid in (wrong["id"], reply["id"], non_app["id"], 999, True, 1.5):
            self.refused(403, self.daemon.task_create, self.request(mid), self.lead, self.tokens["gyst"])
        self.refused(400, self.daemon.task_create, dict(self.request(good["id"]), priority="LOW"), self.lead, self.tokens["gyst"])
        self.refused(400, self.daemon.task_create, dict(self.request(good["id"]), description=self.source), self.lead,
                     self.tokens["gyst"])
        with mock.patch("ccd.daemon.registry.paused", return_value="paused for the test"):
            self.refused(403, self.daemon.task_create, self.request(good["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(list(self.tasks.db.iterdump()), before)
        self.assertFalse(any(e["kind"] == "task.created" for e in self.store.since(0)))

    def test_thread_replies_reply_to_rows_and_bare_approves_never_file(self):
        import asyncio

        lead_row = self.daemon.chat.add("gyst", "lead", self.lead, "Question for Jay", via="cli")
        thread = asyncio.run(self.daemon.deliver_to_lead("gyst", self.source, ref="GYST-9", verified_jay=True))["message"]
        reply = asyncio.run(self.daemon.chat_send("gyst", {"text": self.source, "replyTo": lead_row["id"]}, "jay",
                                                  verified_jay=True))["message"]
        approve = asyncio.run(self.daemon.chat_send("gyst", {"text": "approve"}, "jay", verified_jay=True))["message"]
        before = list(self.tasks.db.iterdump())
        for message in (thread, reply, approve):
            self.refused(403, self.daemon.task_create, self.request(message["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(list(self.tasks.db.iterdump()), before)
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_supplied_token_must_prove_the_matching_scoped_lead(self):
        message = self.source_message()
        body = self.request(message["id"])
        valid = {"kind": "agent", "actor": self.lead, "project": "gyst"}
        for hit in (None, dict(valid, project="commandcenter"), dict(valid, actor="agent:lead-commandcenter"),
                    dict(valid, project=None), dict(valid, kind="svc")):
            with self.subTest(hit=hit), mock.patch.object(self.daemon.actor_tokens, "lookup", return_value=hit):
                self.refused(403, self.daemon.task_create, body, self.lead, "synthetic-token")
        self.assertEqual(self.tasks.list(project="gyst"), [])
        with mock.patch.object(self.daemon.actor_tokens, "lookup", return_value=valid) as lookup:
            ticket = self.daemon.task_create(body, self.lead, "synthetic-token")
        lookup.assert_called_once_with("synthetic-token")
        self.assertEqual(ticket["status"], "INBOX")

    def test_generic_link_cannot_add_or_remove_message_provenance(self):
        message = self.source_message()
        ticket = self.daemon.task_create(self.request(message["id"]), self.lead, self.tokens["gyst"])
        before = list(self.tasks.db.iterdump())
        for remove in (False, True):
            self.refused(400, self.daemon.task_link, ticket["key"],
                         {"provider": "messages", "kind": "request", "ref": f"gyst:{message['id']}", "remove": remove},
                         "jay")
        self.assertEqual(list(self.tasks.db.iterdump()), before)

    def test_missing_lead_actor_token_returns_403(self):
        msg = self.source_message()
        self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead)
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_ccd_answer_relays_are_not_direct_jay_requests(self):
        import asyncio

        for via in ("slack", "app"):
            with self.subTest(via=via):
                asyncio.run(self.daemon._answers_to_lead({"key": "GYST-1"}, "gyst",
                    [{"batch": 1, "answer": self.source}], 1, False, via))
                message = self.daemon.chat.history("gyst", limit=1)[0]
                self.assertEqual((message["side"], message["author"], message["via"]), ("jay", "jay", via))
                self.refused(403, self.daemon.task_create, self.request(message["id"]), self.lead,
                             self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_tokenless_app_message_cannot_supply_its_own_provenance(self):
        import asyncio

        from ccd.chat import REQUEST_SOURCE_REF

        out = asyncio.run(self.daemon.chat_send("gyst", {"text": self.source, "ref": REQUEST_SOURCE_REF}, "jay"))
        self.assertEqual(out["message"]["via"], "app")
        self.assertIsNone(out["message"]["ref"])
        self.refused(403, self.daemon.task_create, self.request(out["message"]["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_repeat_names_the_original_ticket_even_after_archive(self):
        message = self.source_message()
        body = self.request(message["id"])
        actor_token = self.tokens["gyst"]
        ticket = self.daemon.task_create(body, self.lead, actor_token)
        self.tasks.update(ticket["key"], {"archived": True})
        before = list(self.tasks.db.iterdump())
        self.assertIn(ticket["key"], self.refused(409, self.daemon.task_create, body, self.lead, actor_token))
        self.assertEqual(list(self.tasks.db.iterdump()), before)

    def test_task_store_link_reserves_message_provenance(self):
        ticket, _ = self.tasks.create("gyst", "Synthetic existing ticket")
        before = list(self.tasks.db.iterdump())
        for remove in (False, True):
            with self.assertRaises(TaskError) as caught:
                self.tasks.link(ticket["key"], "messages", "request", "gyst:7", remove=remove)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(list(self.tasks.db.iterdump()), before)

    def test_filed_request_enters_workmode_as_intake_and_yields_to_started_work(self):
        message = self.source_message()
        ticket = self.daemon.task_create(self.request(message["id"]), self.lead, self.tokens["gyst"])
        ready = self.daemon.work_next("gyst")
        self.assertEqual([(row["key"], row["stage"]) for row in ready], [(ticket["key"], "intake")])
        started, _ = self.tasks.create("gyst", "Started ticket", status="IN_PROGRESS")
        self.assertEqual([row["key"] for row in self.daemon.work_next("gyst")], [started["key"]])
        self.assertEqual(self.tasks.get(ticket["key"])["status"], "INBOX")

    def ask_for_clarification(self):
        import asyncio

        self.daemon.herdr_state["ok"] = True
        self.daemon.panes = [{"pane_id": "wE:p2", "session_id": "lead-session", "agent": "claude", "live": True}]
        questions = [{"question": "Which view should change?", "header": "View", "multiSelect": False,
                      "options": [{"label": "Overview", "description": ""}, {"label": "Details", "description": ""}]}]
        with mock.patch.object(self.daemon, "_lead_conversation", return_value="gyst"):
            return asyncio.run(self.daemon.ask_from_session_async({"sessionId": "lead-session", "questions": questions}))

    def test_ask_hook_sends_one_multiple_choice_question_instead_of_a_ticket(self):
        result = self.ask_for_clarification()
        self.assertEqual((result["routed"], result["conversation"]), ("lead", "gyst"))
        messages = self.daemon.chat.history("gyst")
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["side"], "lead")
        for text in ("Which view should change?", "Overview", "Details"):
            self.assertIn(text, messages[0]["text"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_notify_relays_the_clarification_once_without_filing_a_ticket(self):
        import asyncio

        from ccd.notify import Notifier

        self.ask_for_clarification()
        notifier = Notifier(self.daemon, {})
        notifier.post = mock.AsyncMock(return_value="slack-ts")
        notifier.channel_id = mock.AsyncMock(return_value="C_GYST")
        notifier.dm_id = mock.AsyncMock(return_value="D_JAY")
        event, = [item for item in self.store.since(0) if item["kind"] == "chat.reply"]
        asyncio.run(notifier.on_event(event))
        notifier.post.assert_awaited_once()
        body = notifier.post.await_args.args[1]
        for text in ("Which view should change?", "Overview", "Details"):
            self.assertIn(text, body)
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_only_jays_verified_slack_event_marks_direct_request_provenance(self):
        import asyncio

        from ccd.notify import Notifier

        cfg = {"notify": {"slack": {"jay_member_id": "U_JAY", "channels": {"gyst": "gyst"}}}}
        notifier = Notifier(self.daemon, cfg)
        notifier.settings["slack"] = True
        notifier._ids = {"gyst": "C_GYST"}
        notifier._dm = "D_JAY"
        notifier._reply = mock.AsyncMock()
        notifier.clock = lambda: 10.0   # CC-093: the fixtures' small ts values must be fresh
        event = {"type": "message", "channel": "C_GYST", "text": self.source, "ts": "1.0"}
        self.assertIsNone(asyncio.run(notifier.on_slack({"event": dict(event, user="U_OTHER")})))
        self.assertEqual(self.daemon.chat.history("gyst"), [])
        routed = asyncio.run(notifier.on_slack({"event": dict(event, user="U_JAY")}))
        msg = self.daemon.chat.get(routed["message_id"])
        self.assertEqual(msg["via"], "slack")
        ticket = self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(ticket["status"], "INBOX")

    def slack_notifier(self):
        from ccd.notify import Notifier

        cfg = {"notify": {"slack": {"jay_member_id": "U_JAY", "channels": {"gyst": "gyst"}}}}
        notifier = Notifier(self.daemon, cfg)
        notifier.settings["slack"] = True
        notifier._ids = {"gyst": "C_GYST"}
        notifier._dm = "D_JAY"
        notifier._reply = mock.AsyncMock()
        notifier.clock = lambda: 10.0   # CC-093: the fixtures' small ts values must be fresh
        return notifier

    def slack_message(self, notifier, text=None, channel="C_GYST", **extra):
        import asyncio

        event = {"type": "message", "channel": channel, "user": "U_JAY", "text": text or self.source, **extra}
        return asyncio.run(notifier.on_slack({"event": event}))

    def file_from(self, routed):
        return self.daemon.task_create(self.request(routed["message_id"]), self.lead, self.tokens["gyst"])

    def test_slack_reply_inside_a_thread_never_files_even_when_the_thread_is_unmatched(self):
        # CC-093 review: the thread was not matched, so the reply was stored as a top-level direct request.
        notifier = self.slack_notifier()
        top = self.slack_message(notifier, ts="1.0")
        reply = self.slack_message(notifier, ts="2.0", thread_ts="1.0")
        self.assertEqual(self.daemon.chat.get(reply["message_id"])["via"], "slack")
        self.refused(403, self.daemon.task_create, self.request(reply["message_id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])
        self.assertEqual(self.file_from(top)["status"], "INBOX")
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)

    def test_slack_thread_parent_is_top_level_but_a_broadcast_reply_is_dropped_or_refused(self):
        notifier = self.slack_notifier()
        parent = self.slack_message(notifier, ts="5.0", thread_ts="5.0")
        self.assertEqual(self.file_from(parent)["status"], "INBOX")
        # A thread reply also shown in the channel carries thread_ts of its parent, and Slack's thread_broadcast subtype.
        self.assertIsNone(self.slack_message(notifier, ts="6.0", thread_ts="5.0", subtype="thread_broadcast"))
        broadcast = self.slack_message(notifier, ts="7.0", thread_ts="5.0", client_msg_id="x")
        self.refused(403, self.daemon.task_create, self.request(broadcast["message_id"]), self.lead,
                     self.tokens["gyst"])
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)

    def test_slack_dm_never_files_a_project_ticket(self):
        notifier = self.slack_notifier()
        routed = self.slack_message(notifier, channel="D_JAY", ts="1.0")
        self.refused(403, self.daemon.task_create, self.request(routed["message_id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_messages_top_level_files_one_ticket_and_a_reply_or_an_unstored_value_does_not(self):
        import asyncio

        top = self.source_message()
        lead_row = self.daemon.chat.add("gyst", "lead", self.lead, "Question for Jay", via="cli")
        reply = asyncio.run(self.daemon.chat_send("gyst", {"text": self.source, "replyTo": lead_row["id"]}, "jay",
                                                  verified_jay=True))["message"]
        # An older row, stored before this value existed, has no ref at all.
        old = self.daemon.chat.add("gyst", "jay", "jay", self.source, via="slack")
        self.refused(403, self.daemon.task_create, self.request(reply["id"]), self.lead, self.tokens["gyst"])
        self.refused(403, self.daemon.task_create, self.request(old["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.daemon.task_create(self.request(top["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)

    def test_a_short_answer_never_files_with_or_without_an_open_question(self):
        import asyncio

        for text in ("1", "approve it", "do it", "sounds good", "go ahead", "yes please"):
            with self.subTest(text=text):
                msg = asyncio.run(self.daemon.chat_send("gyst", {"text": text}, "jay", verified_jay=True))["message"]
                self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def send_with(self, needs, text, project="gyst"):
        import asyncio

        with mock.patch.object(self.daemon, "state", return_value={"needs": needs}):
            return asyncio.run(self.daemon.chat_send(project, {"text": text}, "jay", verified_jay=True))["message"]

    def test_a_clear_request_files_once_while_a_gate_a_task_and_an_action_are_open(self):
        needs = [{"project": "gyst", "kind": "gate", "ref": "GYST-7", "gate": "plan"},
                 {"project": "gyst", "kind": "ticket", "ref": "GYST-8"},
                 {"project": "gyst", "kind": "action", "ref": "pane-1"}]
        msg = self.send_with(needs, self.source)
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)

    def test_a_request_is_refused_while_a_question_is_open_in_its_project_only(self):
        needs = [{"project": "gyst", "kind": "questions", "ref": "GYST-1"}]
        held = self.send_with(needs, self.source)
        other = self.send_with(needs, self.source, "commandcenter")
        self.refused(403, self.daemon.task_create, self.request(held["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.daemon.task_create(self.request(other["id"], "commandcenter"),
                                                 self.daemon.lead_actor("commandcenter"),
                                                 self.tokens["commandcenter"])["status"], "INBOX")
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def board(self, project):
        """Needs built by the functions that build the live board: tasks.needs() for a flagged ticket with a linked
        PR, and model.derive() for the project's My actions need. No hand-written fields."""
        import tempfile
        from pathlib import Path

        from ccd import model

        from .helpers import PROJECTS, cfg

        ticket, _ = self.tasks.create(project, "Needs Jay with a pull request")
        self.tasks.update(ticket["key"], {"flags": {"needs_jay": True}})
        self.tasks.link(ticket["key"], "github", "pr", "JayDalool/CommandCenter#210")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "docs" / "jay").mkdir(parents=True)
        (root / "docs" / "jay" / "MY_ACTIONS.md").write_text("- [ ] a step only Jay can do\n")
        c = cfg()
        for p in c["projects"]:
            p["path"] = str(root) if p["key"] == "gyst" else "/nonexistent"
        empty = {"issues": [], "prs": [], "merged": [], "closed": [], "ci": []}
        snap = model.derive(c, {p["key"]: empty for p in PROJECTS}, [], {}, {}, {p["key"]: [] for p in PROJECTS}, {})
        needs = snap["needs"] + self.tasks.needs()
        self.assertIn("actions", [n["ref"] for n in needs])
        self.assertIn(ticket["key"], [n["ref"] for n in needs])
        return ticket["key"], needs

    def test_a_request_naming_an_open_items_key_in_any_letter_case_is_refused(self):
        key, needs = self.board("gyst")
        for text in (f"approve the plan for {key}", f"please approve the plan for {key.lower()} now"):
            with self.subTest(text=text):
                msg = self.send_with(needs, text)
                self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)    # only the board's own ticket

    def test_a_key_without_its_leading_zeros_names_the_same_open_item(self):
        # A padded key (GYST-001) is written GYST-1 in speech; the review found that form filing a new ticket.
        key, needs = self.board("gyst")
        prefix, number = key.rsplit("-", 1)
        for text in (f"please approve the plan for {prefix.lower()}-{int(number)} now",
                     f"please approve the plan for {prefix}-000{int(number)} now"):
            with self.subTest(text=text):
                msg = self.send_with([dict(n, ref=f"{prefix}-{int(number):03d}") if n["ref"] == key else n
                                      for n in needs], text)
                self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])
        near = self.send_with(needs, f"please approve the plan for {prefix}-{int(number) + 10} now")
        self.assertEqual(self.daemon.task_create(self.request(near["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_the_actions_board_label_is_not_a_name_so_an_actions_page_request_files(self):
        _, needs = self.board("gyst")
        msg = self.send_with(needs, "add a filter to the actions page")
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_a_request_naming_the_pr_linked_to_an_open_ticket_is_refused_whole_number_only(self):
        _, needs = self.board("gyst")
        for text in ("please merge PR 210 for me now", "please merge #210 for me now", "check the PR 210 link please",
                     "see https://github.com/JayDalool/CommandCenter/pull/210 and merge"):
            with self.subTest(text=text):
                msg = self.send_with(needs, text)
                self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])
        near = self.send_with(needs, "please fix the bug in #21 for me")
        self.assertEqual(self.daemon.task_create(self.request(near["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_a_request_naming_a_ticket_with_nothing_open_still_files(self):
        needs = [{"project": "gyst", "kind": "gate", "ref": "GYST-210"}]
        msg = self.send_with(needs, "add a hint like the one in GYST-21")
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_an_unreadable_state_refuses(self):
        import asyncio

        with mock.patch.object(self.daemon, "state", side_effect=RuntimeError("down")):
            msg = asyncio.run(self.daemon.chat_send("gyst", {"text": self.source}, "jay", verified_jay=True))["message"]
        self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])

    def test_picks_and_approves_are_answers_however_many_words_they_have(self):
        for text in ("1, 2 and 3", "1 2 3 4", "approve   ", "Answer: 2 3 1 2"):
            with self.subTest(text=text):
                msg = self.send_with([], text)
                self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_a_question_mark_in_the_leads_last_message_holds_the_next_message_on_slack_and_messages(self):
        import asyncio

        self.daemon.chat.add("gyst", "lead", self.lead, "Which view should change?", via="cli")
        notifier = self.slack_notifier()
        slack = self.slack_message(notifier, "2, and include the archived ones too", ts="1.0")
        # Slack's message is now the last row and Jay's own, so the lead asks again before the Messages one.
        self.daemon.chat.add("gyst", "lead", self.lead, "Which view should change?", via="cli")
        app = asyncio.run(self.daemon.chat_send("gyst", {"text": "the overview, and include the archived ones"},
                                                "jay", verified_jay=True))["message"]
        self.refused(403, self.daemon.task_create, self.request(slack["message_id"]), self.lead, self.tokens["gyst"])
        self.refused(403, self.daemon.task_create, self.request(app["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_a_clear_request_after_a_lead_statement_without_a_question_files_once(self):
        self.daemon.chat.add("gyst", "lead", self.lead, "The export job finished and nothing else is queued.", via="cli")
        msg = self.send_with([], "Please add a weekly export of the reading list")
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)

    def test_one_open_need_of_any_other_kind_still_lets_a_clear_request_file(self):
        needs = [{"project": "gyst", "kind": "merge", "ref": "#7", "text": "merge", "url": None}]
        msg = self.send_with(needs, "Please add a weekly export of the reading list")
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_a_budget_hold_stops_an_agent_from_filing_a_request_and_writes_nothing(self):
        message = self.source_message()
        before = list(self.tasks.db.iterdump())
        self.daemon.budget_holds_on = True
        with mock.patch.object(self.daemon, "budget_lines", return_value=[{"holdLevel": 80, "name": "All apps"}]):
            self.refused(409, self.daemon.task_create, self.request(message["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(list(self.tasks.db.iterdump()), before)
        self.assertEqual(self.tasks.list(project="gyst"), [])
        # With the hold switched off the same request files.
        self.daemon.budget_holds_on = False
        self.assertEqual(self.daemon.task_create(self.request(message["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_the_copy_check_ignores_punctuation_and_looks_across_both_fields(self):
        message = self.source_message()
        source = self.source                      # "Please implement the synthetic request with private scratch details."
        words = source.rstrip(".").split()
        cases = {"final period removed": {"title": source.rstrip(".")},
                 "quoted": {"description": f'Jay said "{source}"'},
                 "split over both fields": {"title": " ".join(words[:3]), "description": " ".join(words[3:])},
                 "punctuation swapped": {"description": source.replace(" ", ", ")}}
        for name, fields in cases.items():
            with self.subTest(name):
                body = dict(self.request(message["id"]), **fields)
                self.refused(400, self.daemon.task_create, body, self.lead, self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])
        # A real summary files.
        fresh = self.source_message()
        self.assertEqual(self.daemon.task_create(self.request(fresh["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_a_non_latin_message_is_compared_by_its_letters(self):
        text = "Пожалуйста, добавьте еженедельный экспорт списка чтения"
        msg = self.daemon.chat.add("gyst", "jay", "jay", text, via="app", ref="direct-jay")
        body = dict(self.request(msg["id"]), description=text.rstrip(".").upper().replace(",", ""))
        self.refused(400, self.daemon.task_create, body, self.lead, self.tokens["gyst"])
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")

    def test_two_creates_on_separate_connections_give_one_ticket_one_link_and_one_409(self):
        import os
        import threading
        from pathlib import Path

        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "tasks.db")
        projects = [{"key": "gyst", "name": "GYST", "prefix": "GYST"}]
        stores = [TaskStore(path, projects), TaskStore(path, projects)]
        for st in stores:
            self.addCleanup(st.close)
        gate, outcomes = threading.Barrier(2), []

        def file_one(store):
            gate.wait()
            try:
                outcomes.append(("ok", store.create_requested("gyst", "A summary", "More", self.lead, "gyst", 5)["key"]))
            except TaskError as e:
                outcomes.append((e.status, str(e.message)))

        threads = [threading.Thread(target=file_one, args=(st,)) for st in stores]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(str(o[0]) for o in outcomes), ["409", "ok"])
        self.assertEqual(stores[0].db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 1)
        self.assertEqual(stores[0].db.execute("SELECT COUNT(*) FROM ticket_links WHERE provider='messages'").fetchone()[0], 1)

    def test_only_the_known_callers_deliver_to_the_lead_and_only_slack_marks_a_verified_request(self):
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "ccd"
        callers, verified = {}, set()
        for f in sorted(root.glob("*.py")):
            for line in f.read_text().splitlines():
                code = line.split("#", 1)[0]
                if "deliver_to_lead" in code and not re.search(r"\bdef deliver_to_lead\b", code) and \
                        ("deliver_to_lead(" in code or '"deliver_to_lead"' in code):
                    callers[f.name] = callers.get(f.name, 0) + 1
                if "verified_jay=True" in code:
                    verified.add(f.name)
        # A new caller must be read for the request rule (CC-093) before this list grows.
        self.assertEqual(callers, {"api.py": 1, "daemon.py": 1, "notify.py": 1})
        self.assertEqual(verified, {"notify.py"})

    def test_pull_request_wording_names_the_pr_of_an_open_ticket(self):
        _, needs = self.board("gyst")
        msg = self.send_with(needs, "please look at pull request 210 for me")
        self.refused(403, self.daemon.task_create, self.request(msg["id"]), self.lead, self.tokens["gyst"])

    def test_no_error_body_event_or_ticket_field_carries_the_message_text(self):
        import asyncio

        private = "zebra-quartz-meridian"
        text = f"Please add the {private} export for the reading list"
        msg = self.daemon.chat.add("gyst", "jay", "jay", text, via="app", ref="direct-jay")
        reply = self.daemon.chat.add("gyst", "jay", "jay", text, via="app", ref=None)
        bodies = []
        for fn, body, status in ((self.daemon.task_create, dict(self.request(msg["id"]), description=text), 400),
                                 (self.daemon.task_create, self.request(reply["id"]), 403)):
            with self.assertRaises(Exception) as caught:
                fn(body, self.lead, self.tokens["gyst"])
            self.assertEqual(caught.exception.status, status)
            bodies.append(str(caught.exception.message))
        ticket = self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])
        with self.assertRaises(Exception) as dup:
            self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])
        self.assertEqual(dup.exception.status, 409)
        bodies.append(str(dup.exception.message))
        events = json.dumps([e for e in self.store.since(0) if str(e.get("kind", "")).startswith("task.")], default=str)
        everything = " ".join(bodies) + events + json.dumps(ticket, default=str)
        self.assertNotIn(private, everything)

    def test_a_request_ticket_has_the_same_policy_flow_and_gates_as_a_plain_create(self):
        from ccd import pipeline

        message = self.source_message()
        filed = self.daemon.task_create(self.request(message["id"]), self.lead, self.tokens["gyst"])
        plain, _ = self.tasks.create("gyst", "Add synthetic backlog item", "agent:lead-gyst",
                                     description="Track the requested example.")

        def shape(key):
            ticket = self.tasks.get(key)
            work = self.daemon.pipeline.work(key)
            return ({f: ticket[f] for f in ("status", "type", "priority", "assignee", "labels", "flags", "archived")},
                    pipeline.policy(ticket), work["stage"], work["size"], work["gate"])

        self.assertEqual(shape(filed["key"]), shape(plain["key"]))

    def test_a_refused_pipeline_cli_add_prints_ccds_reason_and_exits_1(self):
        import contextlib
        import io

        from ccd.daemon import ActionError

        def through_ccd(method, path, body=None, actor=None, **kw):
            try:
                return 0, self.daemon.task_create(body, actor, self.tokens["gyst"])
            except ActionError as e:
                return 1, {"error": e.message}

        err = io.StringIO()
        with mock.patch.object(pipeline_cli, "call", through_ccd), contextlib.redirect_stderr(err):
            code = pipeline_cli.main(["add", "gyst", "--from-message", "999", "--title", "A request",
                                      "--note", "Summary"])
        self.assertEqual(code, 1)
        # CC-175: assert the refused line, not the whole stderr. Unrelated ResourceWarnings (unclosed sqlite3
        # connections or event loops from earlier tests) surface when garbage collection runs inside this
        # capture and broke an exact match (seen on #205 and #231).
        self.assertIn("refused: The source message could not be found.", err.getvalue().splitlines())
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_samvision_mfe_gauzemate_and_an_empty_text_request_are_refused(self):
        message = self.source_message()
        for project in ("samvision", "mfe", "gauzemate"):
            with self.subTest(project=project):
                # The allow-list's own text: a wrong token or source would also be a 403.
                why = self.refused(403, self.daemon.task_create, self.request(message["id"], project),
                                   self.daemon.lead_actor(project), self.tokens["gyst"])
                self.assertIn("Backlog requests are limited", why)
        # An empty message cannot be stored, so it has no id to file from; the store refuses it first.
        from ccd.chat import ChatError

        with self.assertRaises(ChatError):
            self.daemon.chat.add("gyst", "jay", "jay", "   ", via="app", ref="direct-jay")
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_the_message_link_carries_no_title(self):
        message = self.source_message()
        ticket = self.daemon.task_create(self.request(message["id"]), self.lead, self.tokens["gyst"])
        rows = self.tasks.db.execute("SELECT provider, kind, title FROM ticket_links").fetchall()
        self.assertEqual([(p, k, bool(t)) for p, k, t in rows], [("messages", "request", False)])
        self.assertFalse(self.tasks.get(ticket["key"])["links"][0]["title"])

    def test_a_request_tickets_first_plan_is_not_held_by_another_tickets_unseated_review(self):
        # CC-093 c1, changed by CC-160: another ticket's review nobody has taken stalls only that ticket. The request
        # ticket's first plan is accepted at +3 h and at +5 h, and the stalled ticket still shows its wait.
        pl = self.daemon.pipeline
        other, _ = self.tasks.create("gyst", "Already in review", description="Comps table is empty for sold homes")
        pl.intake(other["key"], "standard", ["It works", "It is tested"], "agent:coordinator", priority="MEDIUM")
        pl.role(other["key"], "planner", "agent:planner", session="inv-1")
        pl.plan(other["key"], PLAN, "agent:planner", session="inv-1")      # now waiting for technical review
        def filed():
            message = self.source_message()
            return self.daemon.task_create(self.request(message["id"]), self.lead, self.tokens["gyst"])["key"]

        def stalled_row():
            rows = [r for p in self.daemon.flow_state()["projects"] for r in p["inFlight"] if r["key"] == other["key"]]
            self.assertEqual(len(rows), 1)
            return rows[0]

        young, old = filed(), filed()
        with mock.patch.object(pipeline, "_now", return_value=pipeline._now() + 3 * 3600):
            pl.plan(young, PLAN, "agent:planner")
        with mock.patch.object(pipeline, "_now", return_value=pipeline._now() + 5 * 3600):
            pl.plan(old, PLAN, "agent:planner")
        row = stalled_row()
        self.assertEqual(row["stage"], "techReview")
        self.assertEqual(row["waitingOn"], "reviewer")
        self.assertIsNone(row["holder"])

    def test_a_four_word_request_with_nothing_open_still_files_once(self):
        import asyncio

        msg = asyncio.run(self.daemon.chat_send("gyst", {"text": "add a dark mode"}, "jay", verified_jay=True))["message"]
        self.assertEqual(self.daemon.task_create(self.request(msg["id"]), self.lead, self.tokens["gyst"])["status"],
                         "INBOX")
        self.assertEqual(len(self.tasks.list(project="gyst")), 1)

    def test_copy_check_ignores_case_and_extra_spaces(self):
        message = self.source_message()
        for body in ({"description": self.source.upper()},
                     {"title": "  ".join(self.source.split()).replace(" ", "   ")},
                     {"description": "See: " + self.source.lower()}):
            with self.subTest(body=body):
                self.refused(400, self.daemon.task_create, dict(self.request(message["id"]), **body), self.lead,
                             self.tokens["gyst"])
        self.assertEqual(self.tasks.list(project="gyst"), [])

    def test_cli_builds_a_project_lead_request_without_accessing_ccd(self):
        self.assertEqual(pipeline_cli.build(["add", "gyst", "--from-message", "42", "--title", "A request",
                                             "--note", "Short summary"]),
                         ("POST", "/api/tasks", {"project": "gyst", "title": "A request",
                                                 "description": "Short summary", "fromMessage": 42},
                          "agent:lead-gyst"))


class Intake(Base):
    def test_intake_needs_a_description_a_size_and_a_criterion(self):
        k = self.ticket(description="")
        self.assertIn("no description", self.refused(409, self.pl.intake, k, "small", ["works"], "agent:coordinator"))
        k = self.ticket()
        self.refused(400, self.pl.intake, k, "huge", ["works"], "agent:coordinator")
        self.refused(400, self.pl.intake, k, "small", [], "agent:coordinator")
        self.refused(403, self.pl.intake, k, "small", ["works"], "agent:planner")
        self.assertEqual(self.status(k), "INBOX")

    def test_small_goes_to_build_and_standard_to_investigation(self):
        s = self.sized("small")
        self.assertEqual(self.status(s), "READY_TO_IMPLEMENT")
        w = self.pl.work(s)
        self.assertEqual((w["size"], w["flow"]["stage"]), ("small", "build"))
        self.assertEqual([c["id"] for c in w["criteria"]], ["c1", "c2"])
        self.assertEqual({c["state"] for c in w["criteria"]}, {"open"})
        st = {x["stage"]: x["state"] for x in w["flow"]["stages"]}
        # CC-112: until ccd has read the PR's files and found only docs and tests, a small ticket owes the check.
        self.assertEqual((st["investigate"], st["techReview"], st["userCheck"], st["intake"]),
                         ("skipped", "skipped", "todo", "done"))
        # small starts with no plan at all
        self.assertEqual(self.pl.start(s, f"{s}-x", WT + s, "agent:coordinator")[0]["status"], "IN_PROGRESS")
        k = self.sized("standard")
        self.assertEqual(self.status(k), "RESEARCHING")
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "investigate")

    def test_a_ui_ticket_keeps_its_user_check_when_small(self):
        k = self.sized("small", labels=["ui"])
        self.assertIn("userCheck", self.pl.work(k)["flow"]["route"])

    def test_the_policy_makes_a_ticket_risky_whatever_was_typed(self):
        k = self.sized("small", labels=["migration"])
        w = self.pl.work(k)
        self.assertEqual((w["size"], self.status(k)), ("risky", "RESEARCHING"))

    def test_a_ticket_nobody_sized_keeps_todays_steps(self):
        k = self.ticket()
        w = self.pl.work(k)
        self.assertIsNone(w["size"])
        self.assertEqual(w["flow"]["route"], list(flow.LEGACY_ROUTE))
        # CC-191: no longer accepted by being recorded; it stays proposed and asks the lead for a size.
        t, w, _ = self.pl.plan(k, PLAN, "agent:planner")
        self.assertEqual(t["status"], "INBOX")
        self.assertEqual(self.pl.work(k)["planState"], "proposed")


class StartGate(Base):
    """CC-138: start opens build only for a sized ticket, and for a standard or risky one only after an approved
    technical review (GYST-117 started unsized with none; GYST-111 was sized risky after a legacy accept)."""

    def unsized_ready(self, project="samvision", **fields):
        k = self.ticket(project, **fields)
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        with legacy_plan():     # CC-191: a ticket that reached Ready to Implement unsized before the rule changed
            self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        return k

    def kinds_of(self, k, kind):
        return self.pl.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(k), kind)).fetchone()[0]

    def refused_start(self, k, text):
        """Refused 409 with nothing written: same status, no started event, no implementer seat."""
        msg = self.refused(409, self.pl.start, k, f"{k}-x", WT + k, "agent:coordinator")
        self.assertIn(text, msg)
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertNotIn("implementer", self.pl.work(k)["roles"])
        self.assertEqual(self.kinds_of(k, "pipeline.started"), 0)
        return msg

    def test_an_unsized_ticket_cannot_start_in_any_project(self):
        for project in ("commandcenter", "gyst", "samvision"):
            k = self.unsized_ready(project)
            self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
            self.refused_start(k, "has no size")

    def test_an_unsized_policy_risky_ticket_cannot_start_after_jay_confirms_the_plan(self):
        k = self.ticket(labels=["security"])
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        with legacy_plan():     # CC-191: the legacy path (plan gate on an unsized ticket); real rule in test_unsized_plan
            self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.pl.confirm(k, "plan", "jay")
        self.refused_start(k, "has no size")

    def test_a_ticket_sized_after_a_legacy_accept_needs_an_approved_review(self):
        for size in ("risky", "standard"):
            k = self.unsized_ready("gyst")
            self.pl.define(k, "jay", size=size, developer=True)
            self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
            self.assertIsNone(self.pl.work(k)["planReview"])
            self.refused_start(k, "no approved technical review")

    def test_the_way_out_is_a_new_plan_through_technical_review(self):
        k = self.unsized_ready()
        self.pl.replan(k, "size it and review the plan", "agent:coordinator")
        self.pl.define(k, "agent:coordinator", size="standard")
        self.pl.role(k, "planner", "agent:planner", session="inv-2")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-2")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-2")
        self.assertEqual(self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def test_risky_starts_after_approval_and_jays_plan_confirm(self):
        k = self.approved_for("risky")
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def approved_for(self, size):
        k = self.planned(size=size)
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        return k

    def test_small_starts_with_no_plan_and_no_review(self):
        k = self.sized("small")
        self.assertEqual(self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def test_a_standard_ticket_starts_after_approval(self):
        k = self.approved_for("standard")
        self.assertEqual(self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def test_legacy_start_lifts_only_the_no_size_refusal(self):
        for size in ("standard", "risky"):
            k = self.unsized_ready("gyst")
            self.pl.define(k, "jay", size=size, developer=True)
            with legacy_start():
                self.assertIn("no approved technical review",
                              self.refused(409, self.pl.start, k, f"{k}-x", WT + k, "agent:coordinator"))

    def test_legacy_start_patches_a_real_attribute_and_only_inside(self):
        self.assertTrue(callable(Pipeline._start_refusal))
        k = self.unsized_ready()
        with legacy_start():
            self.assertEqual(self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")[0]["status"], "IN_PROGRESS")
        k2 = self.unsized_ready()
        self.refused(409, self.pl.start, k2, f"{k2}-x", WT + k2, "agent:coordinator")

    def test_technical_review_is_todo_never_skipped_unless_small(self):
        k = self.ticket()
        for _ in range(2):
            st = {x["stage"]: x["state"] for x in self.pl.work(k)["flow"]["stages"]}
            self.assertEqual(st["techReview"], "todo")
            self.pl.role(k, "planner", "agent:planner", session="inv-1")
            with legacy_plan():     # CC-191: it must reach start unsized, as a pre-rule ticket did
                self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.assertEqual(self.pl.work(k)["flow"]["route"], list(flow.LEGACY_ROUTE))
        with legacy_start():
            self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        st = {x["stage"]: x["state"] for x in self.pl.work(k)["flow"]["stages"]}
        self.assertEqual(st["techReview"], "todo")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        st = {x["stage"]: x["state"] for x in self.pl.work(k)["flow"]["stages"]}
        self.assertEqual(st["techReview"], "todo")
        s = self.sized("small")
        st = {x["stage"]: x["state"] for x in self.pl.work(s)["flow"]["stages"]}
        self.assertEqual(st["techReview"], "skipped")
        for size in ("standard", "risky"):
            st = {x["stage"]: x["state"] for x in self.pl.work(self.sized(size))["flow"]["stages"]}
            self.assertNotEqual(st["techReview"], "skipped")

    def test_a_done_unsized_ticket_still_owes_the_review_and_skips_the_user_check(self):
        k = self.unsized_ready()
        t = dict(self.ts.get(k), status="DONE")
        v = flow.view(t, self.pl.work(k), {"size": None}, [], pipeline.policy(t))[0]
        st = {x["stage"]: x["state"] for x in v["stages"]}
        self.assertEqual((st["techReview"], st["userCheck"]), ("todo", "skipped"))


class PriorityAndDue(Base):
    """Jay, 2026-11-15: every ticket has a priority and a due date once it is through intake."""
    NOW = datetime.datetime(2026, 11, 16, 10, 0, tzinfo=pipeline.DUE_TZ).timestamp()    # a Monday morning

    def setUp(self):
        super().setUp()
        p = mock.patch.object(pipeline, "_now", return_value=self.NOW)
        p.start()
        self.addCleanup(p.stop)

    def end_of(self, y, m, d):
        return datetime.datetime(y, m, d, 23, 59, tzinfo=pipeline.DUE_TZ).timestamp()

    def test_intake_needs_a_priority_unless_the_ticket_has_one(self):
        k = self.ticket()
        self.assertIn("needs a priority", self.refused(400, self.pl.intake, k, "small", ["works"], "agent:coordinator"))
        self.refused(400, self.pl.intake, k, "small", ["works"], "agent:coordinator", priority="NO_PRIORITY")
        self.refused(400, self.pl.intake, k, "small", ["works"], "agent:coordinator", priority="soon")
        self.assertEqual(self.status(k), "INBOX")
        k = self.ticket(priority="URGENT")                                        # Jay set it when he filed it
        self.pl.intake(k, "small", ["works"], "agent:coordinator")
        self.assertEqual(self.ts.get(k)["priority"], "URGENT")
        k = self.ticket(priority="LOW")
        self.pl.intake(k, "small", ["works"], "agent:coordinator", priority="HIGH")
        self.assertEqual(self.ts.get(k)["priority"], "HIGH")

    def test_work_shows_the_priority_and_due_date_intake_stored(self):
        # CC-180: intake stored the priority, but work() (what pipeline_cli work prints) left priority and dueAt out,
        # so GYST-310..312 read None for a LOW ticket. work() must carry both.
        k = self.ticket()
        self.pl.intake(k, "small", ["works"], "agent:coordinator", priority="LOW", due="2026-11-19")
        w = self.pl.work(k)
        self.assertEqual(w["priority"], "LOW")
        self.assertEqual(w["dueAt"], self.end_of(2026, 11, 19))

    def test_the_due_date_is_given_or_kept_or_comes_from_the_size(self):
        days = {"small": 18, "standard": 21, "risky": 26}                       # 2, 5 and 10 days from Monday the 16th
        for size, day in days.items():
            k = self.sized(size)
            self.assertEqual(self.ts.get(k)["dueAt"], self.end_of(2026, 11, day), size)
        k = self.ticket()
        self.pl.intake(k, "standard", ["works"], "agent:coordinator", priority="HIGH", due="2026-11-19")
        self.assertEqual(self.ts.get(k)["dueAt"], self.end_of(2026, 11, 19))
        k = self.ticket(dueAt=self.end_of(2026, 12, 1))                          # already on the ticket: kept
        self.pl.intake(k, "standard", ["works"], "agent:coordinator", priority="HIGH")
        self.assertEqual(self.ts.get(k)["dueAt"], self.end_of(2026, 12, 1))
        k = self.ticket(dueAt=self.end_of(2026, 11, 10))                         # …even past: it shows overdue
        self.pl.intake(k, "standard", ["works"], "agent:coordinator", priority="HIGH")
        self.assertEqual(self.ts.get(k)["dueAt"], self.end_of(2026, 11, 10))
        k = self.ticket()
        self.pl.intake(k, "small", ["works"], "agent:coordinator", priority="LOW", due="2026-11-16")   # today is fine
        k = self.ticket()
        self.assertIn("already past", self.refused(400, self.pl.intake, k, "small", ["works"], "agent:coordinator",
                                                   priority="LOW", due="2026-11-15"))
        for bad in ("next week", "2026-13-01", "2026-11-20T10:00", 1795000000):
            self.refused(400, self.pl.intake, k, "small", ["works"], "agent:coordinator", priority="LOW", due=bad)
        self.assertEqual(self.status(k), "INBOX")

    def test_leap_day_saves_at_2359_in_winnipeg(self):
        key = self.ticket()
        self.pl.define(key, "agent:coordinator", due="2028-02-29")
        timezone = ZoneInfo("America/Winnipeg")
        saved = datetime.datetime.fromtimestamp(self.ts.get(key)["dueAt"], timezone)
        self.assertEqual(saved, datetime.datetime(2028, 2, 29, 23, 59, tzinfo=timezone))

    def test_the_lead_sets_priority_and_due_at_any_open_stage_but_not_the_criteria(self):
        k = self.sized("small")
        self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
        _, _, events = self.pl.define(k, "agent:coordinator", priority="URGENT", due="2026-11-17")
        self.assertEqual(events[0][1], "updated: priority urgent, due 2026-11-17")       # not "criteria updated"
        t = self.ts.get(k)
        self.assertEqual((t["priority"], t["dueAt"]), ("URGENT", self.end_of(2026, 11, 17)))
        self.assertIn("past investigation", self.refused(409, self.pl.define, k, "agent:coordinator",
                                                         criteria=["changed"], priority="LOW"))
        self.assertEqual(self.ts.get(k)["priority"], "URGENT")                   # all or nothing
        self.refused(400, self.pl.define, k, "agent:coordinator")
        self.refused(400, self.pl.define, k, "agent:coordinator", priority="NO_PRIORITY")
        self.refused(403, self.pl.define, k, "agent:planner", priority="HIGH")
        self.ts.update(k, {"status": "DONE"}, "jay")
        self.refused(409, self.pl.define, k, "agent:coordinator", priority="HIGH")


class Criteria(Base):
    def test_the_lead_edits_criteria_until_investigation_ends_then_only_jay(self):
        k = self.sized()
        self.pl.define(k, "agent:coordinator", criteria=[{"id": "c1", "text": "Five comps show"}, "New: CSV export"],
                       requirements=["keep the old URL"])
        w = self.pl.work(k)
        self.assertEqual([(c["id"], c["text"]) for c in w["criteria"]], [("c1", "Five comps show"),
                                                                        ("c3", "New: CSV export")])
        self.assertEqual(w["requirements"], ["keep the old URL"])
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])
        self.refused(403, self.pl.define, k, "jay", criteria=["x"])            # Jay, but without Developer Unlock
        self.pl.define(k, "jay", criteria=[{"id": "c1", "text": "Five comps show"}, {"id": "c3", "text": "XLSX export"}],
                       developer=True)
        self.assertEqual(self.pl.work(k)["criteria"][1]["text"], "XLSX export")

    # CC-190: intake sends a small ticket straight to READY_TO_IMPLEMENT, so "early" never held for it. The lead keeps
    # its criteria until something is planned, reviewed or started; every other edit past investigation stays refused.
    def test_the_lead_edits_criteria_of_a_fresh_small_ticket_at_ready_to_implement(self):
        k = self.sized("small")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        _, _, events = self.pl.define(k, "agent:coordinator",
                                      criteria=[{"id": "c1", "text": "Five comps show"}, "New one"], priority="LOW")
        w = self.pl.work(k)
        self.assertEqual([(c["id"], c["text"]) for c in w["criteria"]], [("c1", "Five comps show"), ("c3", "New one")])
        self.assertEqual(events[0][0], "pipeline.criteria")
        self.assertEqual(events[0][1], "criteria updated: priority low, c3 added, c2 removed")
        self.assertEqual((self.status(k), self.ts.get(k)["priority"]), ("READY_TO_IMPLEMENT", "LOW"))
        self.assertEqual(w["flow"]["stage"], "build")                        # the edit moves nothing: it stays in build
        self.refused(403, self.pl.define, k, "jay", criteria=["x"])            # Jay still needs Developer Unlock
        self.pl.define(k, "jay", criteria=["Jay's edit"], developer=True)
        self.assertEqual(self.pl.work(k)["criteria"][0]["text"], "Jay's edit")

    def test_a_small_ticket_with_a_plan_recorded_still_refuses_the_lead(self):
        k = self.ticket()                                    # unsized: the legacy plan path accepts a plan
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.ts.update(k, {"status": "INBOX"}, "jay")
        self.pl.intake(k, "small", ["Five comps show"], "agent:coordinator", priority="MEDIUM")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertTrue(self.pl.work(k)["plan"])
        self.assertIn("past investigation", self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"]))

    def test_standard_and_risky_tickets_still_refuse_the_lead_at_ready_to_implement(self):
        k = self.approved()
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])
        r = self.planned("risky")
        self.pl.plan_review(r, "APPROVE", "agent:tech-reviewer", "risky", blast="all", tests=["unit"], session="tr-1")
        self.refused(409, self.pl.define, r, "agent:coordinator", criteria=["x"])

    def test_the_lead_still_cannot_change_requirements_or_size_of_a_fresh_small_ticket(self):
        k = self.sized("small")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"], requirements=["y"])
        self.refused(409, self.pl.define, k, "agent:coordinator", requirements=["y"])
        self.refused(409, self.pl.define, k, "agent:coordinator", size="standard")
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["Five comps show", "Sold dates are used"])

    def test_a_pinned_or_pr_linked_small_ticket_still_refuses_the_lead(self):
        # CC-190 review: a lead could pin a small ticket to a PR at Ready to Implement and still edit its criteria.
        k = self.sized("small")
        self.pl.link(k, "JayDalool/SamVisionAI#1", "agent:coordinator")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertIn("past investigation", self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"]))
        j = self.sized("small")                              # a plain PR link (never a pin) counts too
        self.pl.db.execute("INSERT INTO ticket_links(ticket_id, provider, kind, ref, url, title, created_at, "
                           "created_by) VALUES (?,?,?,?,?,?,?,?)",
                           (self.ts._id_of(j), "github", "pr", "JayDalool/SamVisionAI#2", "", "", 1.0, "x"))
        self.refused(409, self.pl.define, j, "agent:coordinator", criteria=["x"])

    def test_a_recorded_review_or_user_check_still_refuses_the_lead(self):
        k = self.sized("small")
        tid = self.ts._id_of(k)
        self.pl.db.execute("UPDATE ticket_work SET review_verdict='REQUEST_CHANGES' WHERE ticket_id=?", (tid,))
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])
        self.pl.db.execute("UPDATE ticket_work SET review_verdict=NULL, review_head=? WHERE ticket_id=?", (HEAD, tid))
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])
        self.pl.db.execute("UPDATE ticket_work SET review_head=NULL WHERE ticket_id=?", (tid,))
        self.pl.define(k, "agent:coordinator", criteria=["x"])        # the control: nothing recorded, so it is allowed
        self.pl.db.execute("UPDATE ticket_flow SET user_check=? WHERE ticket_id=?",
                           (json.dumps({"result": "pass", "head": HEAD}), tid))
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["y"])

    def test_a_blocked_small_ticket_refuses_the_lead_criteria_edit(self):
        # CC-190 tech review: the lead's criteria edit is only for READY_TO_IMPLEMENT; a BLOCKED ticket must be
        # unblocked first, and the refusal says the ticket is past investigation.
        k = self.sized("small")
        self.pl.block(k, "stuck", "agent:coordinator")
        self.assertEqual(self.status(k), "BLOCKED")
        self.assertIn("past investigation", self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"]))
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["Five comps show", "Sold dates are used"])

    def test_an_open_gate_on_a_small_ticket_still_refuses_the_lead(self):
        k = self.sized("small")
        self.pl.db.execute("UPDATE ticket_work SET gate='plan' WHERE ticket_id=?", (self.ts._id_of(k),))
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])

    def test_the_lead_cannot_pair_criteria_with_a_size_change_or_empty_them(self):
        k = self.sized("small")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"], size="standard")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"], size="small")
        self.refused(400, self.pl.define, k, "agent:coordinator", criteria=[])
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["Five comps show", "Sold dates are used"])

    def test_a_small_ticket_dragged_back_after_start_still_refuses_the_lead(self):
        k = self.sized("small")
        self.pl.start(k, f"{k}-valuation", WT + k, "agent:coordinator")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])
        self.ts.update(k, {"status": "READY_TO_IMPLEMENT"}, "jay")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])

    def test_an_edited_criterion_is_open_again(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.assertEqual({c["state"] for c in self.pl.work(k)["criteria"]}, {"pass"})
        self.pl.define(k, "jay", criteria=["Five comps show", {"id": "c2", "text": "Sold dates, newest first"}],
                       developer=True)
        crit = self.pl.work(k)["criteria"]
        self.assertEqual([(c["id"], c["state"]) for c in crit], [("c1", "pass"), ("c2", "open")])

    def test_the_history_names_changed_criteria_by_id_and_ids_are_never_reused(self):      # CC-100
        k = self.sized()                                                    # c1, c2
        self.pl.define(k, "agent:coordinator", criteria=["Five comps show", "Sold dates are used", "Third"])   # c3
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        # Jay edits c1, removes c2 and c3 (the highest), adds one, and changes requirements and size.
        _, _, events = self.pl.define(k, "jay", criteria=[{"id": "c1", "text": "Five recent comps show"}, "Fresh one"],
                                      requirements=["keep the URL"], size="risky", developer=True)
        kind, text, data = events[0]
        self.assertEqual(kind, "pipeline.criteria")
        self.assertEqual(text, "criteria updated: c1 edited, c4 added, c2 removed, c3 removed, 1 requirements, size risky")
        self.assertEqual((data["criteria"], data["added"], data["edited"], data["removed"], data["requirements"]),
                         (2, ["c4"], ["c1"], ["c2", "c3"], 1))                  # data.criteria stays the count
        # Remove the highest id again; a later add must not become c4 once more.
        crit = self.pl.work(k)["criteria"]
        self.assertEqual([c["id"] for c in crit], ["c1", "c4"])
        self.pl.define(k, "jay", criteria=[{"id": "c1", "text": crit[0]["text"]}], developer=True)
        self.pl.define(k, "jay", criteria=[{"id": "c1", "text": crit[0]["text"]}, "Another"], developer=True)
        self.assertEqual([c["id"] for c in self.pl.work(k)["criteria"]], ["c1", "c5"])

    def test_a_new_row_with_the_words_of_a_removed_passed_criterion_is_a_new_criterion(self):      # CC-100
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        _, _, events = self.pl.define(k, "jay", criteria=["Five comps show", {"new": True, "text": "Sold dates are used"}],
                                      developer=True)
        crit = self.pl.work(k)["criteria"]
        self.assertEqual([(c["id"], c["state"]) for c in crit], [("c1", "pass"), ("c3", "open")])
        self.assertEqual(events[0][2]["removed"], ["c2"])
        # a bare text keeps matching, for older callers
        self.pl.define(k, "jay", criteria=["Five comps show", "Sold dates are used"], developer=True)
        self.assertEqual([c["id"] for c in self.pl.work(k)["criteria"]], ["c1", "c3"])

    def test_intake_after_an_early_edit_never_reuses_a_retired_id(self):                         # CC-100
        k = self.ticket()
        self.pl.define(k, "agent:coordinator", criteria=["A", "B", "C"])             # c1 c2 c3, still in the inbox
        self.pl.define(k, "agent:coordinator", criteria=[{"id": "c2", "text": "B"}])          # c1 and c3 retired
        _, _, events = self.pl.intake(k, "standard", ["B", "Z"], "agent:coordinator", priority="MEDIUM")
        self.assertEqual([(c["id"], c["text"]) for c in self.pl.work(k)["criteria"]], [("c2", "B"), ("c4", "Z")])
        self.assertEqual(events[0][2].get("removed"), None)                                 # nothing dropped by intake itself
        k = self.ticket()
        self.pl.define(k, "agent:coordinator", criteria=["A", "B"])
        _, _, events = self.pl.intake(k, "standard", ["X"], "agent:coordinator", priority="MEDIUM")   # drops c1 and c2
        self.assertEqual(events[0][2]["removed"], ["c1", "c2"])
        self.assertEqual([c["id"] for c in self.pl.work(k)["criteria"]], ["c3"])

    def test_a_save_that_changes_no_criterion_keeps_the_count_text(self):
        k = self.sized()
        _, _, events = self.pl.define(k, "agent:coordinator", criteria=["Five comps show", "Sold dates are used"])
        self.assertEqual(events[0][1], "criteria updated: 2 criteria")
        self.assertNotIn("added", events[0][2])

    # CC-100: a save carries the values its draft started from; ccd refuses it, writing nothing, when a field the save
    # changes has moved since.
    def events(self, k):
        return self.ts.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=?", (self.ts._id_of(k),)).fetchone()[0]

    def snapshot(self, k):
        return json.dumps([self.pl.work(k), self.ts.get(k)["dueAt"], self.events(k)], sort_keys=True, default=str)

    def base_of(self, k):
        w, t = self.pl.work(k), self.ts.get(k)
        due = datetime.datetime.fromtimestamp(t["dueAt"], pipeline.DUE_TZ).date().isoformat() if t["dueAt"] else ""
        return {"criteria": [{"id": c["id"], "text": c["text"]} for c in w["criteria"]],
                "requirements": list(w["requirements"]), "size": w["size"] or "", "due": due}

    # Each field, edited by the lead (an agent), by "someone else", and by Jay in another tab, between draft and save.
    CHANGES = {"criteria": {"criteria": ["Moved underneath"]}, "requirements": {"requirements": ["moved"]},
               "size": {"size": "risky"}, "due": {"due": "2999-01-01"}}
    MINE = {"criteria": {"criteria": [{"id": "c1", "text": "My wording"}, {"id": "c2", "text": "Sold dates are used"}]},
            "requirements": {"requirements": ["mine"]}, "size": {"size": "risky"}, "due": {"due": "2999-02-02"}}
    EDITORS = (("agent:coordinator", False), ("jay", True))

    def test_a_save_is_refused_when_a_field_it_changes_moved_since_the_draft(self):
        for field in self.CHANGES:
            for actor, dev in self.EDITORS:
                with self.subTest(field=field, by=actor):
                    k = self.sized("standard")
                    base = self.base_of(k)
                    mine = dict(self.MINE[field])
                    self.pl.define(k, actor, developer=dev, **self.CHANGES[field])
                    before = self.snapshot(k)
                    msg = self.refused(409, self.pl.define, k, "jay", developer=True, base=base, **mine)
                    self.assertIn(field, msg)
                    self.assertIn("nothing was saved", msg)
                    self.assertEqual(self.snapshot(k), before)               # no partial save, no event

    def test_a_refused_save_writes_none_of_its_other_fields(self):
        k = self.sized("standard")
        base = self.base_of(k)
        self.pl.define(k, "agent:coordinator", requirements=["moved"])
        before = self.snapshot(k)
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["Brand new"], requirements=["mine"],
                     size="risky", due="2999-01-01", priority="URGENT", base=base)
        self.assertEqual(self.snapshot(k), before)
        self.assertNotEqual(self.ts.get(k)["priority"], "URGENT")

    def test_an_unchanged_base_saves_and_a_resumed_draft_with_its_old_base_is_refused(self):
        k = self.sized("standard")
        base = self.base_of(k)
        self.pl.define(k, "jay", criteria=["First", "Second"], developer=True, base=base)
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["First", "Second"])
        # Resume after Unlock sends the same draft and the same base, never a re-read one: an edit between is refused.
        stale = self.base_of(k)
        self.pl.define(k, "agent:coordinator", criteria=[{"id": c["id"], "text": c["text"]} for c in self.pl.work(k)["criteria"]]
                       + ["Added meanwhile"])
        before = self.snapshot(k)
        self.refused(409, self.pl.define, k, "jay", criteria=["Overwrite"], developer=True, base=stale)
        self.assertEqual(self.snapshot(k), before)

    def test_only_the_fields_a_save_changes_are_compared(self):
        k = self.sized("standard")
        base = self.base_of(k)
        self.pl.define(k, "agent:coordinator", due="2999-01-01")           # someone moves the due date
        self.pl.define(k, "agent:coordinator", criteria=["Five comps show", "Sold dates, newest first"], base=base)
        self.assertEqual(self.pl.work(k)["criteria"][1]["text"], "Sold dates, newest first")
        self.assertEqual(self.ts.get(k)["dueAt"], datetime.datetime(2999, 1, 1, 23, 59, tzinfo=pipeline.DUE_TZ).timestamp())     # untouched by the criteria save

    def test_a_changed_field_the_base_leaves_out_is_written_uncompared(self):       # as docs/API.md says
        k = self.sized("standard")
        base = {"size": "standard"}                                       # names size only
        self.pl.define(k, "agent:coordinator", criteria=["Moved underneath"])
        self.pl.define(k, "agent:coordinator", criteria=["Mine"], requirements=["mine"], base=base)
        w = self.pl.work(k)
        self.assertEqual(([c["text"] for c in w["criteria"]], w["requirements"]), (["Mine"], ["mine"]))

    def test_two_saves_from_the_same_draft_the_second_is_refused(self):
        k = self.sized("standard")
        base = self.base_of(k)
        self.pl.define(k, "agent:coordinator", criteria=["Winner"], base=base)
        before = self.snapshot(k)
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["Loser"], base=base)
        self.assertEqual(self.snapshot(k), before)
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["Winner"])

    def test_a_write_landing_after_the_check_but_before_the_lock_is_still_caught(self):
        k = self.sized("standard")
        base = self.base_of(k)
        real = self.pl._clean_base

        def clean_then_race(b):                                           # the other writer commits just before our BEGIN
            out = real(b)
            self.pl._clean_base = real
            self.pl.define(k, "agent:coordinator", criteria=["Raced in"])
            return out
        self.pl._clean_base = clean_then_race
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["Mine"], base=base)
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["Raced in"])

    def test_no_base_behaves_as_before(self):
        k = self.sized("standard")
        self.pl.define(k, "agent:coordinator", criteria=["One"])
        self.pl.define(k, "agent:coordinator", criteria=["Two"], base=None)
        self.assertEqual([c["text"] for c in self.pl.work(k)["criteria"]], ["Two"])

    def test_a_malformed_base_is_refused_and_writes_nothing(self):
        k = self.sized("standard")
        before = self.snapshot(k)
        good = self.base_of(k)
        for bad in ("c1", [], {}, {"criteria": "x"}, {"criteria": [{"id": "c1"}]}, {"criteria": [{"id": "x", "text": "t"}]},
                    {"criteria": [{"id": "c1", "text": 5}]}, {"requirements": [1]}, {"size": "huge"},
                    {"due": "tomorrow"}, {"due": "2026-13-45"}, {"due": 5}, dict(good, extra=1)):
            with self.subTest(base=bad):
                self.refused(400, self.pl.define, k, "agent:coordinator", criteria=["Mine"], base=bad)
                self.assertEqual(self.snapshot(k), before)

    def test_only_jay_lowers_a_risky_ticket(self):
        k = self.sized("risky")
        self.refused(403, self.pl.define, k, "agent:coordinator", size="standard")
        self.refused(403, self.pl.define, k, "jay", size="standard")           # a bare "jay" header is not enough
        self.pl.define(k, "jay", size="standard", developer=True)
        self.assertEqual(self.pl.work(k)["size"], "standard")
        self.pl.define(k, "agent:coordinator", size="risky")             # raising is anyone's
        self.assertEqual(self.pl.work(k)["size"], "risky")

    def test_only_a_ticket_in_intake_becomes_small(self):
        k = self.ticket()
        self.ts.update(k, {"status": "RESEARCHING"}, "jay")
        self.refused(409, self.pl.define, k, "agent:coordinator", size="small")
        self.pl.define(k, "agent:coordinator", size="standard", criteria=["works"])
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "investigate")

    def test_twenty_criteria_at_most(self):
        k = self.ticket()
        self.refused(400, self.pl.intake, k, "small", [f"c{i}" for i in range(21)], "agent:coordinator")


class CriteriaSaveLimits(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.ts.close)

    def seed_criteria(self, key, *criteria):
        self.pl._flow_set(self.ts._id_of(key), 1, criteria=[
            {"id": cid, "text": text, "state": "open", "by": None, "at": None, "head": None}
            for cid, text in criteria
        ])

    def assert_refuses_before_writing(self, status, key, fn, *args, **kwargs):
        before = list(self.ts.db.iterdump())
        statements = []
        self.ts.db.set_trace_callback(statements.append)
        try:
            message = self.refused(status, fn, key, *args, **kwargs)
        finally:
            self.ts.db.set_trace_callback(None)
        writes = [sql.split(None, 2)[:2] for sql in statements
                  if sql.lstrip().upper().startswith(("INSERT ", "UPDATE ", "DELETE ", "REPLACE "))]
        self.assertEqual(writes, [], f"Refusal executed DML: {writes}")
        self.assertEqual(list(self.ts.db.iterdump()), before)
        return message

    def test_c999_is_usable_but_additions_cannot_cross_it(self):
        lead = "agent:coordinator"
        key = self.ticket()
        self.seed_criteria(key, ("c998", "Existing"))
        keep = {"id": "c998", "text": "Existing"}
        message = self.assert_refuses_before_writing(400, key, self.pl.define, lead,
                                                     criteria=[keep, "Fits", "Overflows"])
        self.assertIn("c999", message)
        self.pl.define(key, lead, criteria=[keep, "Fits"])
        self.assertEqual([c["id"] for c in self.pl.work(key)["criteria"]], ["c998", "c999"])
        self.pl.define(key, lead, criteria=[dict(keep, text="Edited")])
        self.assertEqual([c["text"] for c in self.pl.work(key)["criteria"]], ["Edited"])
        self.assert_refuses_before_writing(400, key, self.pl.define, lead, criteria=["Edited", "Another"])
        self.assert_refuses_before_writing(400, key, self.pl.intake, "standard", ["Edited", "Another"], lead,
                                           priority="HIGH")

    def test_retaining_c999_and_adding_one_refuses_before_writing(self):
        key = self.ticket()
        self.seed_criteria(key, ("c999", "Existing"))
        message = self.assert_refuses_before_writing(
            400, key, self.pl.define, "agent:coordinator", criteria=[{"id": "c999", "text": "Existing"}, "Extra"])
        self.assertEqual(message, "This ticket cannot add criteria with IDs above c999.")

    def test_a_legacy_id_can_be_removed_with_its_base_and_is_never_reused(self):
        lead = "agent:coordinator"
        key = self.ticket()
        self.seed_criteria(key, ("c1", "Keep"), ("c1000", "Legacy"))
        base = {"criteria": [{"id": "c1", "text": "Keep"}, {"id": "c1000", "text": "Legacy"}]}
        self.assertIn("c999", self.assert_refuses_before_writing(
            400, key, self.pl.define, lead, criteria=["Keep", "Legacy"], base=base))
        self.pl.define(key, lead, criteria=["Keep"], base=base)
        self.assertEqual([c["id"] for c in self.pl.work(key)["criteria"]], ["c1"])
        self.assert_refuses_before_writing(400, key, self.pl.define, lead, criteria=["Keep", "New"])
        key = self.ticket()
        self.seed_criteria(key, ("c1000", "Legacy"))
        self.assert_refuses_before_writing(400, key, self.pl.define, lead, criteria=["Replacement"])

    def test_nonexistent_dates_refuse_the_whole_save_before_dml(self):
        lead = "agent:coordinator"
        now = datetime.datetime(2026, 12, 4, 10, tzinfo=pipeline.DUE_TZ)
        with mock.patch.object(pipeline, "_now", return_value=now.timestamp()):
            for bad in ("2027-02-29", "2028-04-31"):
                for op in ("define-due", "define-mixed", "intake"):
                    with self.subTest(due=bad, op=op):
                        key = self.ticket()
                        if op == "intake":
                            msg = self.assert_refuses_before_writing(400, key, self.pl.intake, "standard",
                                                                    ["New"], lead, due=bad, priority="HIGH")
                        else:
                            fields = {"criteria": ["New"], "priority": "HIGH"} if op == "define-mixed" else {}
                            msg = self.assert_refuses_before_writing(400, key, self.pl.define, lead, due=bad, **fields)
                        self.assertIn("calendar date", msg)
            key = self.ticket()
            past = self.assert_refuses_before_writing(400, key, self.pl.define, lead, due="2026-12-03")
            self.assertIn("already past", past)
            for date in (datetime.date(2028, 2, 29), datetime.date(2028, 3, 1)):
                self.pl.define(key, lead, due=date.isoformat(), criteria=["New"], priority="HIGH")
                due = datetime.datetime.combine(date, datetime.time(23, 59), tzinfo=pipeline.DUE_TZ)
                self.assertEqual(self.ts.get(key)["dueAt"], due.timestamp())

    def test_stale_base_without_a_work_row_is_refused_before_dml(self):
        lead = "agent:coordinator"
        key = self.ticket()
        self.seed_criteria(key, ("c1", "Newer"))
        msg = self.assert_refuses_before_writing(
            409, key, self.pl.define, lead, criteria=["Mine"], requirements=["Mine"], priority="URGENT",
            due="2999-02-28", base={"criteria": [{"id": "c1", "text": "Original"}]})
        self.assertIn("criteria changed since your draft", msg)
        self.pl.define(key, lead, criteria=["Newer"], base={"criteria": [{"id": "c1", "text": "Newer"}]})
        self.pl.define(key, lead, due="2999-01-01")
        self.pl.define(key, lead, criteria=[{"id": "c1", "text": "Mine"}],
                       base={"criteria": [{"id": "c1", "text": "Newer"}], "due": ""})
        self.assertEqual(self.pl.work(key)["criteria"][0]["text"], "Mine")
        self.assertIsNotNone(self.ts.get(key)["dueAt"])


    def test_success_creates_one_work_row_before_settlement(self):
        lead = "agent:coordinator"
        settle = self.pl._settle
        for op in ("define", "intake", "role"):
            with self.subTest(op=op):
                key = self.ticket()
                tid = self.ts._id_of(key)
                self.assertIsNone(self.pl._row(tid))

                def settle_with_work(row_id, *args):
                    self.assertEqual(row_id, tid)
                    self.assertIsNotNone(self.pl._row(tid))
                    return settle(row_id, *args)

                with mock.patch.object(self.pl, "_settle", side_effect=settle_with_work) as called:
                    if op == "define":
                        self.pl.define(key, lead, criteria=["New"])
                    elif op == "intake":
                        self.pl.intake(key, "standard", ["New"], lead, priority="HIGH")
                    else:
                        self.pl.role(key, "planner", "agent:planner", session="investigator")
                    called.assert_called_once()
                count = self.ts.db.execute("SELECT count(*) FROM ticket_work WHERE ticket_id=?", (tid,)).fetchone()[0]
                self.assertEqual(count, 1)


class TechReview(Base):
    def test_a_plan_waits_for_the_technical_reviewer(self):
        k = self.planned()
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["planState"], w["gate"], w["flow"]["stage"]),
                         ("RESEARCHING", "proposed", None, "techReview"))
        self.assertEqual(w["plan"]["reproduced"], "yes")
        self.assertEqual(w["flow"]["waitingOn"], "reviewer")
        self.refused(409, self.pl.start, k, f"{k}-x", WT + k, "agent:coordinator")     # no accepted plan

    def test_the_investigator_cannot_review_its_own_plan(self):
        k = self.planned()
        self.assertIn("own plan", self.refused(409, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", "ok",
                                               session="inv-1"))
        self.refused(403, self.pl.plan_review, k, "APPROVE", "agent:reviewer", "ok", session="tr-1")
        self.refused(400, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", "ok")      # no session

    def test_approve_sends_it_to_build(self):
        k = self.approved()
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["planState"], w["flow"]["stage"]), ("READY_TO_IMPLEMENT", "accepted", "build"))
        self.assertEqual(w["planReview"]["verdict"], "APPROVE")
        self.assertEqual(w["planReview"]["blast"], "one view")

    def test_two_send_backs_block_it(self):
        k = self.planned()
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "no repro", session="tr-1")
        w = self.pl.work(k)
        self.assertEqual((w["flow"]["stage"], w["flow"]["rounds"], self.status(k)), ("investigate", 0, "RESEARCHING"))
        self.refused(409, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", "x", session="tr-1")  # nothing to review
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.assertEqual(self.pl.work(k)["flow"]["rounds"], 1)
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "still no repro", session="tr-1")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"], w["flow"]["stage"]), ("BLOCKED", "failure", "techReview"))
        self.pl.confirm(k, "failure", "jay")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["flow"]["stage"]), ("RESEARCHING", "investigate"))

    def _blocked_in_plan(self, size):
        k = self.sized(size)
        self.pl.block(k, "stuck", "agent:coordinator")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("BLOCKED", "failure"))
        self.pl.confirm(k, "failure", "jay")
        return k

    def test_small_unblocked_in_plan_returns_to_ready_and_can_start(self):
        # CC-099: it used to come back RESEARCHING, which a small ticket can neither plan nor start from.
        k = self._blocked_in_plan("small")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertEqual(self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def test_a_blocked_small_ticket_is_triaged_until_it_names_a_next_step_and_unblocks_to_ready(self):
        # CC-076 meets CC-099: the triage mark (c20) and the small-ticket unblock route work on the same ticket.
        triage = lambda k: self.pl.needs_triage(self.ts.get(k), self.pl.work(k))  # noqa: E731
        k = self.sized("small")
        self.pl.block(k, "stuck", "agent:coordinator")
        self.assertTrue(triage(k))                                               # no next step, no owner
        handoff_as(self.pl, k, {"next": "Fix the fixture", "owner": "developer"}, "agent:coordinator")
        self.assertFalse(triage(k))
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertFalse(triage(k))
        k2 = self.sized("small")
        self.pl.block(k2, "stuck", "agent:coordinator", explain={"action": "Fix the fixture"}, owner="developer")
        self.assertFalse(triage(k2))                                             # named on the block itself
        self.pl.confirm(k2, "failure", "jay")
        self.assertEqual(self.pl.start(k2, f"{k2}-x", WT + k2, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def test_small_blocked_before_intake_is_not_sent_to_build(self):
        # CC-099 review: a small-sized ticket still in INBOX/PROPOSED must not skip intake on unblock. It goes back
        # to where RESUME_STATUS puts a PLAN block, and can go on from there (plan, not start).
        for status in ("INBOX", "PROPOSED"):
            k = self.ticket()
            self.pl.define(k, "agent:coordinator", size="small")
            self.ts.update(k, {"status": status}, "system:automation", trigger="test")
            self.pl.block(k, "stuck", "agent:coordinator")
            self.pl.confirm(k, "failure", "jay")
            self.assertEqual(self.status(k), "RESEARCHING", status)
            self.refused(409, self.pl.start, k, f"{k}-x", WT + k, "agent:coordinator")

    def test_small_with_a_pending_plan_is_not_sent_to_build(self):
        # CC-099 review: a proposed plan awaiting review must stay on the plan route after unblock. The plan is
        # still there, so the review can go on from RESEARCHING.
        k = self.planned("standard")
        self.pl.block(k, "stuck", "agent:coordinator")
        with mock.patch.object(flow, "effective_size", return_value="small"):
            self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.status(k), "RESEARCHING")
        self.assertEqual(self.pl.work(k)["planState"], "proposed")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")

    def test_block_without_a_recorded_status_returns_to_researching(self):
        # CC-099: blocks written before fromStatus existed carry no status. We do not guess from size (that is
        # what skipped intake and pending plan review); they keep today's RESEARCHING. This is the boundary:
        # tickets already stranded that way need a recovery step Jay decides on, not this guard.
        k = self.sized("small")
        self.pl.block(k, "stuck", "agent:coordinator")
        tid = self.ts._id_of(k)
        rec = json.loads(self.ts.db.execute("SELECT blocked FROM ticket_work WHERE ticket_id=?", (tid,)).fetchone()[0])
        self.assertEqual(rec["fromStatus"], "READY_TO_IMPLEMENT")
        del rec["fromStatus"]
        self.ts.db.execute("UPDATE ticket_work SET blocked=? WHERE ticket_id=?", (json.dumps(rec), tid))
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.status(k), "RESEARCHING")

    def test_small_promoted_to_risky_by_policy_is_not_sent_to_build(self):
        # CC-099: ready and small when blocked, then a label makes policy risky. The risky route needs its plan
        # review, so it must not come back ready to implement.
        k = self.sized("small")
        self.pl.block(k, "stuck", "agent:coordinator")
        self.ts.update(k, {"labels": ["security"]}, "agent:coordinator", trigger="test")
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.status(k), "RESEARCHING")

    def test_standard_unblocked_in_plan_returns_to_researching(self):
        self.assertEqual(self.status(self._blocked_in_plan("standard")), "RESEARCHING")

    def test_risky_unblocked_in_plan_returns_to_researching(self):
        self.assertEqual(self.status(self._blocked_in_plan("risky")), "RESEARCHING")

    def test_a_risky_plan_goes_to_jay_after_the_review(self):
        k = self.planned(size="risky")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"], w["flow"]["stage"], w["flow"]["waitingOn"]),
                         ("RESEARCHING", "plan", "techReview", "jay"))
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "build")

    def test_every_plan_review_stays_readable_after_a_new_plan(self):
        # CC-066: a new plan cleared planReview, so the first review's note, blast and tests were lost for good.
        k = self.planned()
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "A note", blast="A blast", tests=["A test"],
                            session="s1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        w = self.pl.work(k)
        self.assertIsNone(w["planReview"])
        self.assertEqual([(r["verdict"], r["note"], r["blast"], r["tests"], r["session"]) for r in w["planReviews"]],
                         [("SEND_BACK", "A note", "A blast", ["A test"], "s1")])
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "B note", blast="B blast", tests=["B test"],
                            session="s2")
        w = self.pl.work(k)
        self.assertEqual([(r["verdict"], r["note"], r["blast"], r["tests"], r["session"], r["by"])
                          for r in w["planReviews"]],
                         [("SEND_BACK", "A note", "A blast", ["A test"], "s1", "agent:tech-reviewer"),
                          ("APPROVE", "B note", "B blast", ["B test"], "s2", "agent:tech-reviewer")])
        self.assertEqual(w["planReview"]["note"], "B note")
        data = [json.loads(d) for (d,) in self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE kind='pipeline.plan_reviewed' ORDER BY id")]
        self.assertEqual((data[0]["rounds"], data[1]["gate"]), (1, False))     # the old keys are still there

    def test_a_risky_approve_and_the_blocking_send_back_keep_their_note(self):
        k = self.planned(size="risky")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "risky ok", session="tr-1")
        self.assertEqual([r["note"] for r in self.pl.work(k)["planReviews"]], ["risky ok"])
        k = self.planned()
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "first", session="tr-1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "second", session="tr-1")
        self.assertEqual([r["note"] for r in self.pl.work(k)["planReviews"]], ["first", "second"])

    def test_a_review_event_from_before_the_fix_has_null_text(self):
        k = self.approved()
        tid = self.ts._id_of(k)
        # The table is append-only; drop the trigger in this throwaway test db to stage an event written before CC-066.
        self.pl.db.execute("DROP TRIGGER ticket_events_append_only_u")
        self.pl.db.execute("UPDATE ticket_events SET data=? WHERE ticket_id=? AND kind='pipeline.plan_reviewed'",
                           ('{"verdict": "SEND_BACK", "rounds": 1}', tid))
        r = self.pl.work(k)["planReviews"]
        self.assertEqual((len(r), r[0]["verdict"], r[0]["note"], r[0]["blast"], r[0]["tests"], r[0]["session"]),
                         (1, "SEND_BACK", None, None, None, None))

    def test_a_secret_in_a_plan_review_is_refused_and_nothing_is_written(self):
        k = self.planned()
        secret = "password=hunter2hunter2"
        for kw in ({"note": secret}, {"note": "ok", "blast": secret}, {"note": "ok", "tests": ["fine", secret]},
                   {"note": "ok", "session": "ghp_" + "a" * 24}):      # a reviewer session is stored in the event too
            kw.setdefault("session", "tr-1")
            self.refused(400, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", kw.pop("note"), **kw)
        self.assertEqual(self.pl.work(k)["planReviews"], [])
        self.assertIsNone(self.pl.work(k)["planReview"])
        self.assertEqual(self.status(k), "RESEARCHING")

    def test_the_reviewer_raises_a_size_but_never_lowers_it(self):
        k = self.planned()
        self.refused(403, self.pl.plan_review, k, "APPROVE", "agent:tech-reviewer", "ok", size="small", session="tr-1")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "touches auth", size="risky", session="tr-1")
        w = self.pl.work(k)
        self.assertEqual((w["size"], w["gate"]), ("risky", "plan"))

    def test_a_small_ticket_has_no_investigation(self):
        k = self.sized("small")
        self.refused(409, self.pl.plan, k, PLAN, "agent:planner")


class UserCheck(Base):
    def cc198_view(self, k, surface):
        """flow.view over the stored records with a chosen last-poll read of the PR (CC-198)."""
        tid = self.ts._id_of(k)
        f = self.pl._flow(tid)
        f["rounds"] = dict(f["rounds"] or {}, surface=surface)
        t = self.ts.get(k)
        return flow.view(t, self.pl.work(k), f, self.pl._events(tid), pipeline.policy(t))[0]

    def test_cc198_a_pass_at_an_older_polled_head_is_not_done_and_nobody_holds_it(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        ref = self.pr()["ref"]
        same = self.cc198_view(k, {"head": HEAD, "ref": ref})
        self.assertEqual(same["stage"], "codeReview")
        moved = self.cc198_view(k, {"head": HEAD2, "ref": ref.lower()})
        self.assertEqual((moved["stage"], moved["waitingOn"], moved["holder"]), ("userCheck", "reviewer", None))
        # A user-reviewer seat taken after the check holds the new head's check.
        later = self.pl.work(k)["userCheck"]["at"] + 5
        with mock.patch.object(pipeline, "_now", return_value=later):
            self.pl.role(k, "user-reviewer", "agent:user-reviewer", session="ur-2")
        again = self.cc198_view(k, {"head": HEAD2, "ref": ref})
        self.assertEqual(again["holder"]["session"], "ur-2")

    def test_cc198_no_read_or_a_read_of_another_pr_judges_the_pass_as_before(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        for surface in (None, {}, {"head": HEAD2, "ref": "JayDalool/SamVisionAI#9"}, {"ref": self.pr()["ref"]}):
            self.assertEqual(self.cc198_view(k, surface)["stage"], "codeReview", surface)

    def test_cc198_the_code_reviewer_stays_holder_after_a_fresh_pass(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.role(k, "reviewer", "agent:reviewer", session="cr-1")
        v = self.cc198_view(k, {"head": HEAD, "ref": self.pr()["ref"]})
        self.assertEqual((v["stage"], v["holder"]["seat"], v["holder"]["session"]), ("codeReview", "codeReviewer", "cr-1"))

    def test_code_review_approves_only_after_the_user_check_on_that_head(self):
        k = self.approved()
        self.in_review(k)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        self.assertIn("user check", self.refused(409, self.pl.review, k, "APPROVE", HEAD, "agent:reviewer",
                                                 session="cr-1", pr=self.pr()))
        self.passed(k)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "codeReview")
        t, _, _ = self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.assertEqual(t["status"], "READY_TO_MERGE")

    def test_the_head_must_be_the_prs_current_head(self):
        k = self.approved()
        self.in_review(k)
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", pr=self.pr(HEAD2),
                     session="ur-1")
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", pr=None, session="ur-1")
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", pr=self.pr(),
                     session=k.lower())                              # the developer's own session

    def test_pass_needs_every_criterion(self):
        k = self.approved()
        self.in_review(k)
        msg = self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", {"c1": "pass"},
                           pr=self.pr(), session="ur-1")
        self.assertIn("c2", msg)
        self.refused(400, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", {"c9": "pass"},
                     pr=self.pr(), session="ur-1")

    def test_a_new_head_after_a_pass_clears_it(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.sync_pr(k, self.pr(HEAD2))
        w = self.pl.work(k)
        self.assertIsNone(w["userCheck"])
        self.assertEqual(w["flow"]["stage"], "userCheck")
        self.assertEqual(w["handoffs"][-1]["note"], flow.NOTES["user_stale"])

    def test_a_late_poll_for_an_older_pr_keeps_the_pass_and_the_stored_read(self):
        # CC-112 round 4: a delayed result for another PR of the ticket must not drop the user check or replace the
        # stored read of the PR the ticket names.
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        old = dict(self.pr(HEAD2), ref="JayDalool/SamVisionAI#0")
        self.pl.sync_pr(k, old)
        w = self.pl.work(k)
        self.assertEqual(w["userCheck"]["result"], "pass")
        self.assertNotEqual(((self.pl._flow(self.ts.get(k)["id"])["rounds"] or {}).get("surface") or {}).get("ref"),
                            old["ref"])

    def test_a_failed_check_goes_back_to_build_and_two_block_it(self):
        k = self.approved()
        self.in_review(k)
        t, _, _ = self.pl.user_check(k, "fail", HEAD, "agent:user-reviewer", "button overlaps", ["c1=fail"],
                                     pr=self.pr(), open_prs=[self.pr()], session="ur-1")
        self.assertEqual(t["status"], "IN_PROGRESS")
        self.assertEqual(self.pl.work(k)["criteria"][0]["state"], "fail")
        self.assertFalse(self.pl.new_head(k, self.pr()))              # the same head does not return it to review
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        t, _, _ = self.pl.user_check(k, "fail", HEAD2, "agent:user-reviewer", "still overlaps", pr=self.pr(HEAD2),
                                     session="ur-1")
        self.assertEqual((t["status"], self.pl.work(k)["gate"]), ("BLOCKED", "failure"))
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")

    def test_a_handoff_naming_a_failed_check_head_does_not_return_it_to_review(self):
        # CC-164: a failed check writes a rework too; a handoff may name a newer head but not the one that failed.
        k = self.approved()
        self.in_review(k)
        self.pl.user_check(k, "fail", HEAD, "agent:user-reviewer", "overlaps", ["c1=fail"], pr=self.pr(),
                           open_prs=[self.pr()], session="ur-1")
        handoff_as(self.pl, k, {"done": "fixed", "head": HEAD}, "agent:implementer")
        self.assertFalse(self.pl.new_head(k, self.pr()))
        # the same handoff naming a head that did not fail is honoured when that head is a recorded one
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        self.pl.rework(k, "again", "agent:coordinator", open_prs=[self.pr(HEAD2)])
        handoff_as(self.pl, k, {"done": "fixed", "head": HEAD2}, "agent:implementer")
        self.assertTrue(self.pl.new_head(k, self.pr(HEAD2)))

    def test_after_two_failed_checks_a_rework_and_a_handoff_at_the_last_failed_head_stays_in_build(self):
        k = self.approved()
        self.in_review(k)
        self.pl.user_check(k, "fail", HEAD, "agent:user-reviewer", "overlaps", ["c1=fail"], pr=self.pr(),
                           open_prs=[self.pr()], session="ur-1")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        t, _, _ = self.pl.user_check(k, "fail", HEAD2, "agent:user-reviewer", "still", pr=self.pr(HEAD2), session="ur-1")
        self.assertEqual(t["status"], "BLOCKED")
        self.pl.rework(k, "try again", "agent:coordinator", open_prs=[self.pr(HEAD2)])
        handoff_as(self.pl, k, {"done": "fixed", "head": HEAD2}, "agent:implementer")
        self.assertFalse(self.pl.new_head(k, self.pr(HEAD2)))

    def test_a_route_without_a_user_check_refuses_one(self):
        k = self.sized("small")
        self.in_review(k)
        self.refused(409, self.pl.user_check, k, "pass", HEAD, "agent:user-reviewer", "ok", pr=self.pr(), session="u")


class ReviewedMerge(Base):
    """CC-075: after a ticket's reviewed PR merged, a review or user check on another PR is refused (409) and
    the message names the anchor and the intake route. A stray unreviewed merge does not anchor anything, and a
    failed verification of the anchor is the one exception (the fix stays on the ticket)."""
    B = "JayDalool/SamVisionAI#2"

    def pr_b(self, head=HEAD2):
        return dict(self.pr(head), ref=self.B)

    def refused_by_guard(self, fn, *a, **kw):
        msg = self.refused(409, fn, *a, **kw)
        self.assertIn(self.pr()["ref"], msg)
        self.assertIn("intake --parent", msg)
        return msg

    def merged_reviewed(self, k):
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")

    def merge_row(self, k):
        return self.pl._row(self.ts._id_of(k))["merge"]

    def test_a_second_pr_after_the_reviewed_merge_is_refused_and_names_the_anchor(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.refused_by_guard(self.pl.user_check, k, "pass", HEAD2, "agent:user-reviewer", "ok", pr=self.pr_b(),
                              session="ur-1")
        self.refused_by_guard(self.pl.review, k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr_b())

    def test_request_changes_on_the_second_pr_is_refused_and_changes_nothing(self):
        k = self.approved()
        self.merged_reviewed(k)
        before = self.pl.work(k)
        self.refused_by_guard(self.pl.review, k, "REQUEST_CHANGES", HEAD2, "agent:reviewer",
                              [{"summary": "fix the row", "category": "code"}], session="cr-2", pr=self.pr_b())
        after = self.pl.work(k)
        for key in ("review", "criteria", "userCheck", "roles", "findings"):
            self.assertEqual(after.get(key), before.get(key), key)
        self.assertEqual(self.merge_row(k)["reviewedPr"], self.pr()["ref"])

    def test_no_visible_pr_is_refused_after_the_reviewed_merge(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.refused_by_guard(self.pl.review, k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=None)

    def test_the_anchor_survives_a_stray_unreviewed_merge(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="stray merged")
        self.pl.merged(k, self.B, "e" * 40)
        m = self.merge_row(k)
        self.assertEqual((m["pr"], m["reviewed"], m["reviewedPr"]), (self.B, False, self.pr()["ref"]))
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        self.refused_by_guard(self.pl.review, k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr_b())

    def test_an_unreviewed_merge_anchors_nothing_and_the_next_pr_is_accepted(self):
        k = self.approved()
        self.in_review(k)
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        m = self.merge_row(k)
        self.assertFalse(m["reviewed"])
        self.assertIsNone(m["reviewedPr"])
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        t, _, _ = self.pl.review(k, "REQUEST_CHANGES", HEAD2, "agent:reviewer",
                                 [{"summary": "fix the row", "category": "code"}], session="cr-2", pr=self.pr_b())
        self.assertEqual(t["status"], "IN_REVIEW")     # accepted (not 409): the unreviewed merge anchored nothing

    def test_a_legacy_merge_record_with_the_reviewed_pr_still_anchors(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.pl.db.execute("UPDATE ticket_work SET merge=? WHERE ticket_id=?",
                           (json.dumps({"pr": self.pr()["ref"], "sha": "f" * 40, "at": "2026-12-04T10:00:00Z"}),
                            self.ts._id_of(k)))
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        self.refused_by_guard(self.pl.review, k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr_b())

    def test_a_legacy_merge_record_with_a_stray_merge_carries_the_legacy_anchor(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.pl.db.execute("UPDATE ticket_work SET merge=? WHERE ticket_id=?",
                           (json.dumps({"pr": self.pr()["ref"], "sha": "f" * 40, "at": "2026-12-04T10:00:00Z"}),
                            self.ts._id_of(k)))
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="stray merged")
        self.pl.merged(k, self.B, "e" * 40)
        self.assertEqual(self.merge_row(k)["reviewedPr"], self.pr()["ref"])
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        self.refused_by_guard(self.pl.review, k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr_b())

    def test_a_legacy_merge_record_for_another_pr_anchors_nothing(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.pl.db.execute("UPDATE ticket_work SET merge=? WHERE ticket_id=?",
                           (json.dumps({"pr": self.B, "sha": "e" * 40, "at": "2026-12-04T10:00:00Z"}),
                            self.ts._id_of(k)))
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        t, _, _ = self.pl.review(k, "REQUEST_CHANGES", HEAD2, "agent:reviewer",
                                 [{"summary": "fix the row", "category": "code"}], session="cr-2", pr=self.pr_b())
        self.assertEqual(t["status"], "IN_REVIEW")

    def test_a_failed_verification_of_the_anchor_lets_the_fix_stay_on_the_ticket(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="verify")
        t, _, _ = verify_as(self.pl, k, "fail", "health 500", "agent:verifier")
        self.assertEqual(t["status"], "BLOCKED")
        self.pl.rework(k, "fix the 500", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="fix PR open")
        t, _, _ = self.pl.review(k, "REQUEST_CHANGES", HEAD2, "agent:reviewer",
                                 [{"summary": "fix the row", "category": "code"}], session="cr-2", pr=self.pr_b())
        self.assertEqual(t["status"], "IN_REVIEW")     # accepted: the failed verification lifts the guard

    def test_a_later_reviewed_fix_pr_becomes_the_anchor_so_the_exception_expires(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="verify")
        t, _, _ = verify_as(self.pl, k, "fail", "health 500", "agent:verifier")
        self.assertEqual(t["status"], "BLOCKED")
        self.pl.rework(k, "fix the 500", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="fix PR open")
        self.pl.user_check(k, "pass", HEAD2, "agent:user-reviewer", "tried both", self.marks(k),
                           pr=self.pr_b(), session="ur-2", proof=self.proof(k, HEAD2))
        self.pl.review(k, "APPROVE", HEAD2, "agent:reviewer", session="cr-3", pr=self.pr_b())
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="fix PR merged")
        self.pl.merged(k, self.B, "d" * 40)
        self.assertEqual(self.merge_row(k)["reviewedPr"], self.B)
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        self.refused_by_guard_for(self.pl.review, k, "APPROVE", "JayDalool/SamVisionAI#3", HEAD2,
                                  "agent:reviewer", session="cr-4", pr={"ref": "JayDalool/SamVisionAI#3",
                                  "head": HEAD2, "ciGreen": True, "draft": False}, anchor=self.B)

    def refused_by_guard_for(self, fn, k, verdict, ref, head, actor, session, pr, anchor):
        msg = self.refused(409, fn, k, verdict, head, actor, session=session, pr=pr)
        self.assertIn(anchor, msg)
        self.assertIn("intake --parent", msg)
        return msg

    def test_a_later_passing_verification_ends_the_exception(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="verify")
        t, _, _ = verify_as(self.pl, k, "fail", "health 500", "agent:verifier")
        self.assertEqual(t["status"], "BLOCKED")
        self.pl.rework(k, "fix the 500", "agent:coordinator")
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="fix PR merged")
        t, _, _ = verify_as(self.pl, k, "pass", "looks fine", "agent:verifier")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        self.refused_by_guard_for(self.pl.review, k, "REQUEST_CHANGES", "JayDalool/SamVisionAI#2", HEAD2,
                                  "agent:reviewer", session="cr-5", pr=self.pr_b(), anchor=self.pr()["ref"])

    def test_a_pinned_reviewed_merge_moves_the_anchor(self):
        k = self.approved()
        self.merged_reviewed(k)                                    # anchor: PR A
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="verify")
        verify_as(self.pl, k, "fail", "health 500", "agent:verifier")  # the exception applies to the fix PR
        self.pl.rework(k, "fix the 500", "agent:coordinator")
        with mock.patch.object(self.pl, "_pin_of", return_value=self.B), \
                mock.patch.object(self.pl, "pins", return_value={self.B.lower(): k}):
            self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="fix PR open")
            self.pl.user_check(k, "pass", HEAD2, "agent:user-reviewer", "tried both", self.marks(k),
                               pr=self.pr_b(), session="ur-2", proof=self.proof(k, HEAD2))
            self.pl.review(k, "APPROVE", HEAD2, "agent:reviewer", session="cr-3", pr=self.pr_b())
            self.pl.pin_merged(k, self.B, HEAD2, "d" * 40)
        self.assertEqual(self.merge_row(k)["reviewedPr"], self.B)

    def test_a_plain_block_in_verifying_keeps_the_refusal(self):
        k = self.approved()
        self.merged_reviewed(k)
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="verify")
        self.pl.block(k, "waiting on Jay", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="unblocked")
        self.refused_by_guard(self.pl.review, k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr_b())

    def test_a_child_names_its_parent_in_the_refusal(self):
        parent = self.ticket()
        child = self.approved()
        self.ts.update(child, {"parent": parent}, "jay")
        self.in_review(child)
        self.passed(child)
        self.pl.review(child, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.ts.update(child, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(child, self.pr()["ref"], "f" * 40)
        self.ts.update(child, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        msg = self.refused(409, self.pl.review, child, "APPROVE", HEAD2, "agent:reviewer", session="cr-2",
                           pr=self.pr_b())
        self.assertIn(f"intake --parent {parent}", msg)
        self.assertNotIn(f"intake --parent {child}", msg)


class AllowedBy(Base):
    """CC-117: every recorded merge says who allowed it (`allowedBy`) and the head that merged. A merge nobody
    allowed, or one whose head GitHub did not give, is flagged once per (ticket, PR, head). Record only: no gate,
    status or merge decision changes."""
    A = "JayDalool/SamVisionAI#1"
    B = "JayDalool/SamVisionAI#2"
    SHA = "f" * 40

    def prb(self, head):
        return dict(self.pr(head), ref=self.B)

    def ready(self, confirm=True, head=HEAD, pr=None):
        k = self.approved()
        self.in_review(k)
        self.passed(k, head)
        self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=pr or self.pr(head))
        if confirm:
            self.pl.confirm(k, "merge", "jay")
        return k

    def kinds(self, k, kind):
        return [json.loads(d or "{}") for (d,) in self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE ticket_id=? AND kind=? ORDER BY id", (self.ts._id_of(k), kind))]

    def flags(self, k):
        return self.kinds(k, "pipeline.unreviewed_merge")

    def flag_text(self, k):
        return [e["trigger"] for e in self.ts.get(k)["timeline"] if e["kind"] == "pipeline.unreviewed_merge"]

    def move(self, k):
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")

    def merge(self, k, ref=None, head=HEAD):
        self.move(k)
        return self.pl.merged(k, ref or self.A, self.SHA, head=head)

    def row(self, k):
        return self.pl._row(self.ts._id_of(k))["merge"]

    def pinned(self, k, ref, head, sha=None):
        with mock.patch.object(self.pl, "_pin_of", return_value=ref), \
                mock.patch.object(self.pl, "pins", return_value={ref.lower(): k}):
            return self.pl.pin_merged(k, ref, head, sha or self.SHA)

    def assertRecorded(self, k, allowed, head=HEAD):
        row, ev = self.row(k), self.kinds(k, "pipeline.merged")[-1]
        self.assertEqual((row["head"], row["allowedBy"]), (head, allowed))
        self.assertEqual((ev["head"], ev["allowedBy"]), (head, allowed))

    # T1
    def test_t1_jay_ok_for_this_pr_and_head_is_jay_ui_and_not_flagged(self):
        k = self.ready()
        (c,) = [e for e in self.kinds(k, "pipeline.gate_confirmed") if e["gate"] == "merge"]
        self.assertEqual((c["pr"], c["head"]), (self.A, HEAD))
        self.merge(k)
        self.assertRecorded(k, "jay:ui")
        self.assertEqual(self.flags(k), [])

    def test_t1_a_slack_confirm_is_jay_slack(self):
        k = self.ready(confirm=False)
        self.pl.confirm(k, "merge", "jay", via="slack")
        self.merge(k)
        self.assertRecorded(k, "jay:slack")
        self.assertEqual(self.flags(k), [])

    # T-J1: only Jay's live OK is missing; the review (J2) and the stamped confirm (J3) both still match
    def test_a_dropped_jay_ok_with_the_same_pr_re_approved_at_the_same_head_records_nobody(self):
        k = self.ready()
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", [{"summary": "fix", "category": "code"}],
                       session="cr-2", pr=self.pr(HEAD))
        self.assertNotIn(f"merge:{HEAD}", self.pl.work(k)["confirmed"])
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="rework")
        self.passed(k, HEAD)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-3", pr=self.pr(HEAD))
        self.merge(k)
        self.assertRecorded(k, "nobody")
        self.assertEqual(len(self.flags(k)), 1)

    # T2
    def test_t2_ccd_low_risk_merge_is_not_flagged_and_another_pr_or_head_is_nobody(self):
        k = self.ready(confirm=False)
        self.pl.auto_merged(k, HEAD, self.A, "green")
        self.merge(k)
        self.assertRecorded(k, "ccd:low-risk")
        self.assertEqual(self.flags(k), [])
        for pr_ref, auto_head in ((self.B, HEAD), (self.A, HEAD2)):
            with self.subTest(pr=pr_ref, head=auto_head):
                k2 = self.ready(confirm=False)
                self.pl.auto_merged(k2, auto_head, pr_ref, "green")
                self.merge(k2)
                self.assertRecorded(k2, "nobody")
                self.assertEqual(len(self.flags(k2)), 1)

    # T4
    def test_t4_a_review_switched_to_another_pr_at_one_head_is_nobody(self):
        k = self.ready()
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.prb(HEAD))
        self.merge(k, self.B)
        self.assertRecorded(k, "nobody")
        self.assertEqual(len(self.flags(k)), 1)

    # T5
    def test_t5_a_confirm_without_a_pr_head_stamp_is_nobody_never_jay(self):
        # A confirm written before CC-117: merge:<head> is live and the event carries only gate and via. (The audit
        # trail is append-only, so the old shape is built, not edited.)
        k = self.ready(confirm=False)
        tid = self.ts._id_of(k)
        self.pl.db.execute("UPDATE ticket_work SET confirmed=? WHERE ticket_id=?", (json.dumps([f"merge:{HEAD}"]), tid))
        self.pl.db.execute("INSERT INTO ticket_events (ticket_id, at, actor, kind, data) VALUES (?, 1.0, 'jay', "
                           "'pipeline.gate_confirmed', ?)", (tid, json.dumps({"gate": "merge", "via": "ui"})))
        self.merge(k)
        self.assertRecorded(k, "nobody")
        self.assertEqual(len(self.flags(k)), 1)
        self.assertIn("with no recorded Jay OK for that PR at that head", json.dumps(self.ts.get(k)["timeline"]))

    def test_t5_an_unstamped_confirm_plus_a_stamped_one_for_the_head_is_jay(self):
        k = self.ready()
        tid = self.ts._id_of(k)
        self.pl.db.execute("INSERT INTO ticket_events (ticket_id, at, actor, kind, data) VALUES (?, 1.0, 'jay', "
                           "'pipeline.gate_confirmed', ?)", (tid, json.dumps({"gate": "merge", "via": "ui"})))
        self.merge(k)
        self.assertRecorded(k, "jay:ui")
        self.assertEqual(self.flags(k), [])

    # T6
    def test_t6_approved_without_jays_ok_is_nobody_flagged_once(self):
        k = self.ready(confirm=False)
        self.merge(k)
        self.assertRecorded(k, "nobody")
        (f,) = self.flags(k)
        self.assertTrue(f["reviewed"])
        self.pl.merged(k, self.A, self.SHA, head=HEAD)
        self.assertEqual(len(self.flags(k)), 1)

    # T7
    def test_t7_jays_ok_for_another_head_is_nobody(self):
        k = self.ready()
        self.merge(k, head=HEAD2)
        self.assertRecorded(k, "nobody", HEAD2)
        self.assertEqual(len(self.flags(k)), 1)

    # T8
    def test_t8_no_usable_head_is_unknown_and_flagged(self):
        for head in (None, "xyz"):
            with self.subTest(head=head):
                k = self.ready()
                self.move(k)
                self.pl.merged(k, self.A, self.SHA, head=head)
                row = self.row(k)
                self.assertEqual((row["head"], row["allowedBy"]), (None, "unknown"))
                self.assertEqual(len(self.flags(k)), 1)
                self.assertIn("no head from GitHub", json.dumps(self.ts.get(k)["timeline"]))
        k = self.approved()
        self.in_review(k)
        self.move(k)
        self.pl.merged(k, self.A, self.SHA)
        (f,) = self.flag_text(k)
        self.assertIn("without a recorded approval", f)
        self.assertIn("no head from GitHub", f)
        self.assertEqual(len(self.flags(k)), 1)

    # T9
    def test_t9_a_non_moving_pin_replay_flags_once(self):
        k = self.approved()
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.pinned(k, self.A, HEAD)
        self.pinned(k, self.A, HEAD)
        self.assertEqual(len(self.flags(k)), 1)
        self.assertEqual(self.status(k), "IN_PROGRESS")

    # T10
    def test_t10_a_different_case_merged_call_writes_no_second_merge(self):
        k = self.ready(confirm=False)
        self.move(k)
        self.pl.merged(k, "Owner/Repo#5", self.SHA, head=HEAD)
        n_flags = len(self.flags(k))
        t, work, events = self.pl.merged(k, "owner/repo#5", self.SHA, head=HEAD.upper())
        self.assertEqual((work, events), ([], []))
        self.assertEqual(len(self.kinds(k, "pipeline.merged")), 1)
        self.assertEqual(self.row(k)["pr"], "Owner/Repo#5")
        self.assertEqual(len(self.flags(k)), n_flags)

    def test_t10_a_pinned_ref_in_another_case_flags_once(self):
        k = self.approved()
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.pinned(k, self.A, HEAD)
        # The PR reference differs in case, the head does not (an upper-case head would fail SHA_RE before the dedup).
        self.pinned(k, self.A.upper(), HEAD)
        self.assertEqual(len(self.flags(k)), 1)

    # T11
    def test_t11_another_head_gets_its_own_flag(self):
        k = self.approved()
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.pinned(k, self.A, HEAD2)
        self.pinned(k, self.A, HEAD)
        self.assertEqual([f["head"] for f in self.flags(k)], [HEAD2, HEAD])

    # T12
    def test_t12_non_moving_then_moving_at_one_pair_keeps_the_first_flag(self):
        k = self.approved()
        self.in_review(k)
        self.pinned(k, self.A, HEAD)                    # no review yet: not moving
        self.assertEqual(len(self.flags(k)), 1)
        first = self.flag_text(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.pinned(k, self.A, HEAD)                    # now moving, and nobody OK'd it
        self.assertEqual(self.status(k), "VERIFYING")
        self.assertEqual(self.flag_text(k), first)
        self.assertRecorded(k, "nobody")

    # T13
    def test_t13_a_pinned_flag_then_an_ordinary_merge_of_the_same_pair_flags_once(self):
        k = self.approved()
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.pinned(k, self.A, HEAD)
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR open")
        self.move(k)
        self.pl.merged(k, self.A.lower(), self.SHA, head=HEAD)
        self.assertEqual(self.row(k)["pr"], self.A.lower())
        self.assertEqual(len(self.flags(k)), 1)

    # T14
    def test_t14_a_pinned_moving_merge_with_jays_ok_is_jay_without_a_flag(self):
        k = self.ready()
        self.pinned(k, self.A, HEAD)
        self.assertEqual(self.status(k), "VERIFYING")
        self.assertRecorded(k, "jay:ui")
        self.assertEqual(self.flags(k), [])

    def test_t14_a_pinned_moving_merge_without_it_is_nobody_flagged_once_and_a_replay_adds_nothing(self):
        k = self.ready(confirm=False)
        self.pinned(k, self.A, HEAD)
        self.assertEqual(self.status(k), "VERIFYING")
        self.assertRecorded(k, "nobody")
        (f,) = self.flags(k)
        self.assertEqual((f["pr"], f["head"], f["allowedBy"], f["reviewed"]), (self.A, HEAD, "nobody", True))
        self.assertIn(f"{self.A} merged at {HEAD[:7]} with no recorded Jay OK for that PR at that head",
                      json.dumps(self.ts.get(k)["timeline"]))
        self.pinned(k, self.A, HEAD)
        self.assertEqual((len(self.flags(k)), len(self.kinds(k, "pipeline.merged"))), (1, 1))

    # T16
    def test_t16_an_evidence_note_cannot_stand_in_for_jays_ok(self):
        k = self.ready(confirm=False)
        self.pl.evidence(k, "note", "recovery-merge", "recovery merge by lead", "agent:coordinator")
        self.merge(k)
        self.assertRecorded(k, "nobody")
        self.assertEqual(len(self.flags(k)), 1)

    # T17
    def test_t17_order_parity_and_no_other_change(self):
        k = self.ready(confirm=False)
        tid = self.ts._id_of(k)
        last = self.pl.db.execute("SELECT MAX(id) FROM ticket_events WHERE ticket_id=?", (tid,)).fetchone()[0]
        self.move(k)
        self.pl.merged(k, self.A, self.SHA, head=HEAD)
        after = [r[0] for r in self.pl.db.execute(
            "SELECT kind FROM ticket_events WHERE ticket_id=? AND id>? AND kind LIKE 'pipeline.%'", (tid, last))]
        self.assertEqual(after, ["pipeline.merged", "pipeline.unreviewed_merge"])
        self.assertEqual(self.status(k), "VERIFYING")
        self.assertIsNone(self.pl.work(k)["gate"])
        self.assertFalse([e for e in self.ts.get(k)["timeline"] if e["kind"] == "security"])
        self.assertRecorded(k, "nobody")

    # T18
    def test_t18_an_invalid_pinned_head_writes_nothing(self):
        k = self.ready(confirm=False)
        before = self.pl.db.execute("SELECT COUNT(*) FROM ticket_events").fetchone()[0]
        for head in ("main", HEAD[:39], None, HEAD + "\n"):    # CC-223: $ matched before a final newline
            self.pinned(k, self.A, head)
        self.assertEqual(self.pl.db.execute("SELECT COUNT(*) FROM ticket_events").fetchone()[0], before)
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    # T19
    def test_t19_confirm_still_refuses_and_only_the_merge_gate_gets_the_stamp(self):
        k = self.ready(confirm=False)
        self.refused(403, self.pl.confirm, k, "merge", "agent:coordinator")
        self.assertEqual(self.kinds(k, "pipeline.gate_confirmed"), [])
        # A failure gate confirmed by Jay (a gate that really writes gate_confirmed) carries no pr or head.
        k2 = self.approved()
        self.pl.block(k2, "stuck", "agent:coordinator")
        self.pl.confirm(k2, "failure", "jay")
        stamped = self.kinds(k2, "pipeline.gate_confirmed")
        self.assertEqual([e["gate"] for e in stamped], ["failure"])
        for e in stamped:
            self.assertNotIn("pr", e)
            self.assertNotIn("head", e)
        k3 = self.approved()
        self.refused(409, self.pl.confirm, k3, "merge", "jay")      # no open merge gate: nothing is stamped
        self.assertEqual(self.kinds(k3, "pipeline.gate_confirmed"), [])
        # The owed case: the merge gate is open but the user check no longer counts; refused, nothing written.
        k4 = self.ready(confirm=False)
        self.pl._flow_set(self.ts._id_of(k4), 1.0, criteria=[])
        self.assertEqual(self.pl.work(k4)["gate"], "merge")
        self.assertIn("cannot be approved for merge", self.refused(409, self.pl.confirm, k4, "merge", "jay"))
        self.assertEqual(self.kinds(k4, "pipeline.gate_confirmed"), [])
        self.assertNotIn(f"merge:{HEAD}", self.pl.work(k4)["confirmed"])


class Closing(Base):
    def verified(self, k):
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(k, "JayDalool/SamVisionAI#1", "f" * 40)
        return verify_as(self.pl, k, "pass", "health ok", "agent:verifier")

    def through_review(self, **kw):
        k = self.approved(**kw)
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        return k

    def test_a_standard_ticket_waits_for_the_leads_closing_note(self):
        k = self.through_review()
        t, _, _ = self.verified(k)
        w = self.pl.work(k)
        self.assertEqual((t["status"], w["flow"]["waitingOn"]), ("VERIFYING", "lead"))
        self.refused(403, self.pl.close, k, "done", "agent:verifier")
        t, _, _ = self.pl.close(k, "Comps fixed; sold dates now drive the query.", "agent:coordinator")
        self.assertEqual(t["status"], "DONE")
        w = self.pl.work(k)
        self.assertEqual(w["closing"]["by"], "agent:coordinator")
        self.assertEqual({s["state"] for s in w["flow"]["stages"]}, {"done"})
        kinds = [h["kind"] for h in w["handoffs"]]
        self.assertEqual(kinds[0], "advanced")
        self.assertEqual([h["stage"] for h in w["handoffs"] if h["kind"] == "advanced"],
                         ["intake", "investigate", "techReview", "build", "build", "userCheck", "codeReview",
                          "merge", "release"])

    def test_a_small_ticket_closes_on_verification(self):
        k = self.sized("small")
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        t, _, _ = self.verified(k)
        self.assertEqual(t["status"], "DONE")

    def test_a_risky_release_waits_for_jays_deploy_approval(self):
        k = self.sized("risky")
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        self.pl.plan(k, PLAN, "agent:planner", session="inv-1")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.pl.confirm(k, "plan", "jay")
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.verified(k)
        self.assertEqual(self.pl.work(k)["gate"], "deploy")
        t, _, _ = self.pl.confirm(k, "deploy", "jay")       # a release approval: no live deploy is requested
        w = self.pl.work(k)
        self.assertEqual((t["status"], w["deploy"], w["flow"]["waitingOn"]), ("VERIFYING", None, "lead"))
        self.assertEqual(self.pl.close(k, "shipped", "agent:coordinator")[0]["status"], "DONE")

    def test_a_small_ticket_is_in_the_pipeline_and_can_be_reworked(self):
        k = self.sized("small")
        self.assertTrue(self.pl.participating(k))           # the GitHub poll leaves its review state alone
        self.pl.start(k, f"{k}-x", WT + k, "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR")
        self.assertEqual(self.pl.rework(k, "fix the copy", "agent:coordinator")[0]["status"], "IN_PROGRESS")


class Children(Base):
    def test_two_levels_at_most(self):
        a, b, c = self.ticket(), self.ticket(), self.ticket()
        self.ts.update(b, {"parent": a}, "jay")
        self.assertIn("two levels", self.refused(400, self.ts.update, c, {"parent": b}, "jay"))
        self.assertIn("two levels", self.refused(400, self.ts.update, a, {"parent": c}, "jay"))

    def test_a_parent_finishes_after_its_children(self):
        parent = self.ticket()
        child = self.ticket()
        self.pl.intake(child, "small", ["works"], "agent:coordinator", parent=parent, priority="LOW")
        self.assertEqual(self.ts.get(child)["parent"], parent)
        self.assertIn(child, self.refused(409, self.ts.update, parent, {"status": "DONE"}, "jay"))
        # A parent that is verified waits in VERIFYING for its children, then for the lead's close.
        self.ts.update(parent, {"status": "VERIFYING"}, "jay")
        t, _, _ = verify_as(self.pl, parent, "pass", "ok", "agent:verifier")
        self.assertEqual(t["status"], "VERIFYING")
        self.assertIn(child, self.refused(409, self.pl.close, parent, "all done", "agent:coordinator"))
        self.ts.update(child, {"status": "CANCELLED"}, "jay")
        self.assertEqual(self.pl.work(parent)["flow"]["waitingOn"], "lead")
        t, _, _ = self.pl.close(parent, "all done", "agent:coordinator")
        self.assertEqual(t["status"], "DONE")

    # CC-166: set a parent after intake without a re-intake, which would replace the criteria.
    def _events(self, k, kind="pipeline.parent"):
        return self.ts.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(k), kind)).fetchone()[0]

    def test_parent_op_sets_parent_after_intake_and_keeps_criteria(self):
        parent, child = self.ticket(), self.sized()
        before, status0 = self.pl.work(child), self.status(child)
        self.pl.parent(child, parent, "agent:coordinator")
        self.assertEqual(self.ts.get(child)["parent"], parent)
        after = self.pl.work(child)
        self.assertEqual(after["criteria"], before["criteria"])
        self.assertEqual((after["requirements"], after["size"]), (before["requirements"], before["size"]))
        self.assertEqual(self.status(child), status0)

    def test_parent_op_refuses_a_bad_parent(self):
        child, other = self.sized(), self.ticket("gyst")
        cancelled, archived = self.ticket(), self.ticket()
        self.ts.update(cancelled, {"status": "CANCELLED"}, "jay")
        self.ts.update(archived, {"archived": True}, "jay")
        nested, kid = self.ticket(), self.ticket()
        self.ts.update(kid, {"parent": nested}, "jay")
        closed_child = self.sized()
        self.ts.update(closed_child, {"status": "CANCELLED"}, "jay")
        open_parent = self.ticket()
        busy, busy_kid = self.ticket(), self.ticket()
        self.ts.update(busy_kid, {"parent": busy}, "jay")
        def snap():
            return json.dumps([self.pl.work(child), self._events(child, "parent"), self._events(child)],
                              sort_keys=True, default=str)
        before = snap()
        for status, who, target, parent in ((400, "agent:coordinator", child, other),
                                            (409, "agent:coordinator", child, cancelled),
                                            (409, "agent:coordinator", child, archived),
                                            (404, "agent:coordinator", child, "SV-9999"),
                                            (400, "agent:coordinator", child, kid),
                                            (400, "agent:coordinator", busy, open_parent),
                                            (400, "agent:coordinator", child, ""),
                                            (403, "agent:planner", child, open_parent),
                                            (409, "agent:coordinator", closed_child, open_parent)):
            self.refused(status, self.pl.parent, target, parent, who)
        self.assertEqual(snap(), before)
        self.assertIsNone(self.ts.get(child)["parent"])
        self.assertIsNone(self.ts.get(closed_child)["parent"])

    def test_parent_op_writes_an_audit_event(self):
        parent, child = self.ticket(), self.sized()
        self.pl.parent(child, parent, "agent:coordinator")
        ev = self.ts.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.parent'",
                                (self.ts._id_of(child),)).fetchone()[0]
        self.assertEqual(json.loads(ev), {"parent": parent, "previous": None})
        row = self.ts.db.execute("SELECT actor, field, from_value, to_value FROM ticket_events WHERE ticket_id=? "
                                 "AND kind='parent'", (self.ts._id_of(child),)).fetchone()
        self.assertEqual(tuple(row), ("agent:coordinator", "parent", None, parent))
        self.pl.parent(child, parent, "agent:coordinator")
        self.assertEqual(self._events(child), 1)

    def test_work_in_two_prs_is_split_into_a_child_per_earlier_pr(self):
        # CC-168: a ticket that ships in several PRs never passes a user check on part of its criteria (CC-116). The
        # early PR belongs to a child with the criteria that PR delivers; the parent keeps the last PR and checks all.
        parent = self.ticket()
        self.pl.intake(parent, "standard", ["first slice works", "whole feature works"], "agent:coordinator",
                       priority="MEDIUM")
        child = self.ticket()
        self.pl.intake(child, "standard", ["first slice works"], "agent:coordinator", parent=parent, priority="MEDIUM")
        for k in (parent, child):
            self.pl.role(k, "planner", "agent:planner", session=f"inv-{k}")
            self.pl.plan(k, PLAN, "agent:planner", session=f"inv-{k}")
            self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "small", blast="one view", tests=["unit"],
                                session=f"tr-{k}")
        # c1: the child's check passes at PR 1's head, with only the criterion that PR delivers.
        self.in_review(child)
        self.passed(child, HEAD)
        self.pl.review(child, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.ts.update(child, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(child, self.pr()["ref"], "f" * 40)
        # c3: at PR 2's head the parent's check needs both criteria; one of two is refused, both pass.
        pr2 = dict(self.pr(HEAD2), ref="JayDalool/SamVisionAI#2")
        self.in_review(parent)
        ids = [c["id"] for c in self.pl.work(parent)["criteria"]]
        self.assertEqual(len(ids), 2)
        self.assertIn("pass needs every criterion", self.refused(
            409, self.pl.user_check, parent, "pass", HEAD2, "agent:user-reviewer", "tried it", self.marks(parent)[:1],
            pr=pr2, session="ur-2", proof=self.proof(parent, HEAD2)))
        self.pl.user_check(parent, "pass", HEAD2, "agent:user-reviewer", "tried it", self.marks(parent), pr=pr2,
                           session="ur-3", proof=self.proof(parent, HEAD2))
        self.pl.review(parent, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=pr2)
        # c2: the child's merged PR does not block the parent's PR; the parent waits for the child, then closes.
        self.ts.update(parent, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.pl.merged(parent, pr2["ref"], "e" * 40)
        t, _, _ = verify_as(self.pl, parent, "pass", "ok", "agent:verifier")
        self.assertEqual(t["status"], "VERIFYING")
        self.assertIn(child, self.refused(409, self.pl.close, parent, "all done", "agent:coordinator"))
        verify_as(self.pl, child, "pass", "ok", "agent:verifier")
        self.pl.close(child, "first slice done", "agent:coordinator")
        t, _, _ = self.pl.close(parent, "all done", "agent:coordinator")
        self.assertEqual(t["status"], "DONE")

    def test_a_late_split_cannot_pin_a_pr_to_a_child_before_its_plan_is_accepted(self):
        parent = self.ticket()
        self.pl.intake(parent, "standard", ["whole feature works"], "agent:coordinator", priority="MEDIUM")
        child = self.ticket()
        self.pl.intake(child, "standard", ["first slice works"], "agent:coordinator", parent=parent, priority="MEDIUM")
        self.assertIn("link needs READY_TO_IMPLEMENT", self.refused(409, self.pl.link, child, "JayDalool/SamVisionAI#1",
                                                    "agent:coordinator"))
        # Once the child's plan is accepted the PR pins to it, and the parent can no longer take the same PR.
        for k in (parent, child):
            self.pl.role(k, "planner", "agent:planner", session=f"inv-{k}")
            self.pl.plan(k, PLAN, "agent:planner", session=f"inv-{k}")
            self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "small", blast="one view", tests=["unit"],
                                session=f"tr-{k}")
        self.pl.link(child, "JayDalool/SamVisionAI#1", "agent:coordinator")
        self.assertEqual(self.pl.pins()["jaydalool/samvisionai#1"], child)
        self.assertIn(f"pinned to {child}", self.refused(409, self.pl.link, parent, "JayDalool/SamVisionAI#1",
                                                         "agent:coordinator"))


class Limits(Base):
    def test_investigations_have_no_limit(self):
        # Jay, 2026-11-26: every task can run at once; a third (or fifth) investigation is never refused.
        keys = [self.sized() for _ in range(5)]
        for i, k in enumerate(keys):
            self.pl.role(k, "planner", "agent:planner", session=f"i-{i}")
        for i, k in enumerate(keys):
            self.pl.plan(k, PLAN, "agent:planner", session=f"i-{i}")
        self.assertEqual(self.pl.investigating("samvision"), [])                # all moved on to technical review

    def test_an_unseated_review_holds_only_its_own_ticket(self):
        # CC-160: a review nobody has taken for over 4 hours stalls its own ticket, not start or first plan on the
        # project's other tickets; the stall stays visible on its own row.
        def a_in(stage):
            if stage == "techReview":
                return self.planned()
            k = self.approved()
            self.in_review(k)
            if stage == "codeReview":
                self.passed(k)
            return k

        def seen(k):
            fl = self.pl.work(k)["flow"]
            at = next(s["at"] for s in fl["stages"] if s["stage"] == fl["stage"])
            return fl["stage"], fl["holder"], fl["waitingOn"], at

        for stage in flow.REVIEW_STAGES:
            with self.subTest(stage=stage):
                a = a_in(stage)
                b = self.sized()
                c = self.approved()
                before = seen(a)
                self.assertEqual(before[0], stage)
                self.assertEqual(before[1:3], (None, "reviewer"))
                with mock.patch.object(pipeline, "_now", return_value=pipeline._now() + 5 * 3600):
                    self.pl.role(b, "planner", "agent:planner", session=f"inv-{stage}")
                    self.pl.plan(b, PLAN, "agent:planner", session=f"inv-{stage}")        # a first plan
                    self.assertEqual(self.pl.start(c, f"{c}-x", WT + c, "agent:coordinator")[0]["status"],
                                     "IN_PROGRESS")
                    self.assertEqual(seen(a), before)


class Stale(Base):
    def test_one_mark_per_quiet_spell(self):
        k = self.sized()
        self.assertEqual(self.pl.sweep_stale(), [])
        later = pipeline._now() + 49 * 3600
        out = self.pl.sweep_stale(now=later)
        self.assertEqual([(r[0]["key"], r[2]) for r in out], [(k, [])])     # the very first sweep is silent
        self.assertEqual(self.pl.sweep_stale(now=later + 60), [])
        k2 = self.sized()
        out = self.pl.sweep_stale(now=later + 49 * 3600)
        self.assertEqual([(r[0]["key"], [e[0] for e in r[2]]) for r in out],
                         [(k2, ["pipeline.flow_stale"])])                  # k is still in the same spell
        with mock.patch.object(flow, "_now", return_value=later):
            self.assertTrue(self.pl.work(k)["flow"]["stale"])
        marks = self.pl.compact([self.ts.get(k)["id"]])
        self.assertTrue(Pipeline.list_marks(self.ts.get(k), marks[self.ts.get(k)["id"]], now=later)["stale"])
        with mock.patch.object(pipeline, "_now", return_value=later):
            self.pl.role(k, "planner", "agent:planner", session="i")             # any step ends the quiet spell
        with mock.patch.object(flow, "_now", return_value=later + 60):
            self.assertFalse(self.pl.work(k)["flow"]["stale"])

    def test_a_ticket_waiting_on_jay_is_not_stale(self):
        k = self.planned(size="risky")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.assertEqual(self.pl.sweep_stale(now=pipeline._now() + 49 * 3600), [])


class StillNeeded(Base):
    """CC-085: the weekly quiet-ticket list. The pipeline side only reads; the daemon sends it (test_control_room)."""
    DAY = 86400

    def quiet(self, at):
        return [t["key"] for t in self.pl.quiet_tickets(now=at)]

    def test_the_five_day_cutoff(self):
        """c17: exactly 5 days is quiet, one second less is not; days says 5."""
        k = self.sized()
        t0 = self.ts.db.execute("SELECT MAX(at) FROM ticket_events WHERE kind LIKE 'pipeline.%'").fetchone()[0]
        self.ts.db.execute("UPDATE tickets SET created_at=0 WHERE key=?", (k,))
        self.assertEqual(self.quiet(t0 + 5 * self.DAY - 1), [])
        self.assertEqual(self.quiet(t0 + 5 * self.DAY), [k])
        self.assertEqual(self.pl.quiet_tickets(now=t0 + 5 * self.DAY)[0]["days"], 5)

    def at_day(self, day, fn):
        """Record something on the ticket as if it were `day` days from now (both stores keep their own clock)."""
        t = pipeline._now() + day * self.DAY
        with mock.patch.object(pipeline, "_now", return_value=t), mock.patch("ccd.tasks._now", return_value=t):
            fn()

    def test_each_ccd_record_is_progress_and_nothing_else_is(self):
        """c17 (answer 457: progress = ccd's records): a step, a handoff, Jay's answer or a status change at day 4 keeps a
        ticket off the list at day 8 and it is listed at day 9; a comment, a link, a title edit and a stale mark are not."""
        t0 = pipeline._now()

        def mk():
            k = self.sized()
            self.ts.db.execute("UPDATE tickets SET status='IN_PROGRESS' WHERE key=?", (k,))
            return k
        kinds = {}
        k = kinds["step"] = mk()
        self.at_day(4, lambda: self.pl.role(k, "planner", "agent:planner", session="i"))
        k = kinds["handoff"] = mk()
        self.at_day(4, lambda: handoff_as(self.pl, k, {"next": "x"}, "agent:coordinator"))
        k = kinds["answer"] = mk()
        self.pl.ask(k, ["Which format?"], "agent:coordinator")
        qid = self.pl.work(k)["questions"][-1]["id"]
        self.at_day(4, lambda: self.pl.answer(k, [{"id": qid, "answer": "CSV"}], "jay"))
        k = kinds["status"] = mk()
        self.at_day(4, lambda: self.ts.update(k, {"status": "IN_REVIEW"}, "jay"))
        for name, k in kinds.items():
            self.assertNotIn(k, self.quiet(t0 + 8 * self.DAY), name)
            self.assertIn(k, self.quiet(t0 + 9 * self.DAY + 60), name)
        nothing = {}
        k = nothing["comment"] = mk()
        self.at_day(4, lambda: self.ts.comment(k, "a note", "jay"))
        k = nothing["url"] = mk()
        self.at_day(4, lambda: self.ts.link(k, "url", "url", "https://example.com/x", "https://example.com/x", None, "jay"))
        k = nothing["legacy"] = mk()
        self.at_day(4, lambda: self.ts.link(k, "legacy", "legacy_id", "OLD-1", None, None, "jay"))
        k = nothing["github pr link"] = mk()
        self.at_day(4, lambda: self.ts.link(k, "github", "pr", "o/r#9", None, None, "jay"))
        k = nothing["title"] = mk()
        self.at_day(4, lambda: self.ts.update(k, {"title": "A new title"}, "jay"))
        k = nothing["stale mark"] = mk()
        self.pl.sweep_stale(now=t0 + 3 * self.DAY)                                # the first sweep marks without events
        nothing["stale mark 2"] = mk()
        self.at_day(4, lambda: self.pl.sweep_stale(now=t0 + 4 * self.DAY))
        self.assertTrue(self.ts.db.execute("SELECT 1 FROM ticket_events WHERE kind=?", (flow.STALE_KIND,)).fetchone())
        for name, k in nothing.items():
            self.assertIn(k, self.quiet(t0 + 5.5 * self.DAY), name)

    def test_an_open_question_skips_a_ticket_and_an_answered_one_does_not(self):
        k = self.sized()
        far = pipeline._now() + 30 * self.DAY
        self.assertEqual(self.quiet(far), [k])
        self.pl.ask(k, ["Which format?"], "agent:coordinator")                    # waiting on Jay: skipped
        self.assertEqual(self.quiet(far), [])
        qid = self.pl.work(k)["questions"][-1]["id"]
        self.pl.answer(k, [{"id": qid, "answer": "CSV"}], "jay")
        self.assertEqual(self.quiet(pipeline._now() + 30 * self.DAY), [k])

    def test_every_open_status_is_listed_oldest_first_without_a_title(self):
        keys = {}
        for st in tasks.ALL_STATUSES:
            keys[st] = self.ticket(description="d")
            self.ts.db.execute("UPDATE tickets SET status=? WHERE key=?", (st, keys[st]))
        arch = self.ticket(description="d")
        self.ts.db.execute("UPDATE tickets SET archived=1 WHERE key=?", (arch,))
        got = self.pl.quiet_tickets(now=pipeline._now() + 30 * self.DAY)
        self.assertEqual({t["key"] for t in got}, {k for st, k in keys.items() if st not in ("DONE", "DENIED", "CANCELLED")})
        self.assertEqual(len(got), 9)
        self.assertTrue(all(set(t) == {"key", "status", "days"} for t in got))     # no title
        a, b = self.ticket(), self.ticket()
        now = pipeline._now()
        self.ts.db.execute("UPDATE tickets SET created_at=? WHERE key=?", (now - 5 * 86400 - 20 * 3600, b))
        self.ts.db.execute("UPDATE tickets SET created_at=? WHERE key=?", (now - 5 * 86400 - 3600, a))
        got = [t for t in self.pl.quiet_tickets(now=now) if t["key"] in (a, b)]
        self.assertEqual([t["key"] for t in got], [b, a])                          # 5 d 20 h before 5 d 1 h, both "5"
        self.assertEqual({t["days"] for t in got}, {5})

    def test_a_gate_and_a_paused_project_are_skipped_and_a_ticket_without_work_is_listed(self):
        k = self.sized()
        tid = self.ts.db.execute("SELECT id FROM tickets WHERE key=?", (k,)).fetchone()[0]
        far = pipeline._now() + 30 * self.DAY
        self.assertEqual(self.quiet(far), [k])                                    # even with no ticket_work row
        for gate in ("plan", "merge", "ui", "deploy", "failure"):
            self.ts.db.execute("INSERT INTO ticket_work(ticket_id, gate, updated_at) VALUES (?, ?, 0) ON CONFLICT(ticket_id) "
                               "DO UPDATE SET gate=excluded.gate", (tid, gate))
            self.assertEqual(self.quiet(far), [], gate)
        self.ts.db.execute("UPDATE ticket_work SET gate=NULL WHERE ticket_id=?", (tid,))
        self.assertEqual(self.quiet(far), [k])
        with mock.patch.object(pipeline.registry, "paused", lambda project: "paused"):
            self.assertEqual(self.quiet(far), [])

    def test_backlog_tickets_are_listed_and_reading_changes_nothing(self):
        """C1 says every open ticket, so INBOX counts. Listing must write no question, hold, gate or event."""
        k = self.ticket()                                                        # INBOX
        k2 = self.sized("small")
        before = [self.ts.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("ticket_questions", "ticket_events")]
        self.assertEqual(set(self.quiet(pipeline._now() + 30 * self.DAY)), {k, k2})
        after = [self.ts.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("ticket_questions", "ticket_events")]
        self.assertEqual(before, after)
        self.assertEqual(self.pl.held(k2), [])
        self.assertEqual(self.pl.start(k2, f"{k2}-x", WT + k2, "agent:coordinator")[0]["status"], "IN_PROGRESS")

    def test_a_cancelled_ticket_is_not_listed(self):
        k = self.sized()
        self.ts.update(k, {"status": "CANCELLED"}, "jay")
        self.assertEqual(self.quiet(pipeline._now() + 30 * self.DAY), [])


class Shapes(Base):
    def test_the_flow_object_has_nine_stages_and_a_holder(self):
        k = self.planned()
        self.pl.role(k, "tech-reviewer", "agent:tech-reviewer", session="tr-1")
        fl = self.pl.work(k)["flow"]
        self.assertEqual([s["stage"] for s in fl["stages"]], list(flow.STAGES))
        self.assertEqual(set(fl), {"size", "stage", "stages", "holder", "next", "waitingOn", "rounds", "idleSince",
                                   "stale", "route", "openChildren"})
        self.assertEqual((fl["holder"]["seat"], fl["holder"]["session"]), ("techReviewer", "tr-1"))
        self.assertEqual(fl["next"], {"stage": "build", "seat": "developer"})
        self.assertIsNone(fl["waitingOn"])
        inv = next(s for s in fl["stages"] if s["stage"] == "investigate")
        self.assertEqual((inv["state"], inv["by"], inv["session"]), ("done", "agent:planner", "inv-1"))

    def test_handoff_notes_are_ccds_words_never_agent_text(self):
        k = self.planned()
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "SECRET agent words", session="tr-1")
        notes = {h["note"] for h in self.pl.work(k)["handoffs"]}
        self.assertTrue(notes <= set(flow.NOTES.values()))
        self.assertEqual(self.pl.work(k)["handoffs"][-1]["kind"], "sentBack")

    def test_list_rows_carry_size_stage_and_stale(self):
        k = self.planned()
        t = self.ts.get(k)
        m = self.pl.compact([t["id"]])[t["id"]]
        self.assertEqual(Pipeline.list_marks(t, m), {"size": "standard", "stage": "techReview", "stale": False,
                                                     "route": list(flow.STAGES), "needsTriage": False})
        r = self.ticket(labels=["security"])                     # risky by policy, not sized: today's route
        t = self.ts.get(r)
        m = self.pl.compact([t["id"]]).get(t["id"]) or {"gate": None, "openQuestions": 0}
        self.assertEqual((Pipeline.list_marks(t, m)["size"], Pipeline.list_marks(t, m)["route"]),
                         ("risky", list(flow.LEGACY_ROUTE)))


class Cli(unittest.TestCase):
    def test_the_flow_steps_build_with_their_seat(self):
        self.assertEqual(pipeline_cli.build(["intake", "SV-1", "--size", "small", "--criterion", "works",
                                             "--requirement", "keep CSV", "--parent", "SV-0"]),
                         ("POST", "/api/tasks/SV-1/work/intake", {"size": "small", "criteria": ["works"],
                                                                  "requirements": ["keep CSV"], "parent": "SV-0"},
                          "agent:coordinator"))
        self.assertEqual(pipeline_cli.build(["intake", "SV-1", "--size", "small", "--criterion", "works",
                                             "--priority", "high", "--due", "2026-11-20"])[2],
                         {"size": "small", "criteria": ["works"], "requirements": [], "priority": "HIGH",
                          "due": "2026-11-20"})
        self.assertEqual(pipeline_cli.build(["criteria", "SV-1", "--priority", "URGENT"])[2], {"priority": "URGENT"})
        m, path, body, actor = pipeline_cli.build(["plan-review", "SV-1", "SEND_BACK", "--session", "tr", "--note",
                                                   "no repro", "--test", "unit"])
        self.assertEqual((path, actor, body["verdict"], body["tests"]),
                         ("/api/tasks/SV-1/work/plan-review", "agent:tech-reviewer", "SEND_BACK", ["unit"]))
        base = ["plan-review", "SV-1", "APPROVE", "--session", "tr", "--note", "ok"]
        self.assertIsNone(pipeline_cli.build(base)[2]["blast"])                       # CC-055: none, one, several
        self.assertEqual(pipeline_cli.build(base + ["--blast", "one view"])[2]["blast"], "one view")
        self.assertEqual(pipeline_cli.build(base + ["--blast", "api", "--blast", "cli"])[2]["blast"], "api; cli")
        m, path, body, actor = pipeline_cli.build(["user-check", "SV-1", "pass", "--head", HEAD, "--session", "u",
                                                   "--note", "ok", "--criterion", "c1=pass"])
        self.assertEqual((actor, body["result"], body["criteria"]), ("agent:user-reviewer", "pass", ["c1=pass"]))
        self.assertEqual(pipeline_cli.build(["close", "SV-1", "--note", "done"])[2:],
                         ({"note": "done"}, "agent:coordinator"))
        self.assertEqual(pipeline_cli.build(["user-check", "SV-1", "pass", "--role", "design-reviewer", "--head", HEAD,
                                             "--note", "ok"])[3], "agent:design-reviewer")


if __name__ == "__main__":
    unittest.main()


class BaseChangedAlert(Base):
    """CC-110: a delivery PR (approved at its head, or pinned) whose base is not the project branch raises one
    pipeline.base_changed per (PR, base, stage). Only the GitHub poll writes it; the merge decision is untouched."""
    B = "JayDalool/SamVisionAI#5"

    def test_approved_at_head_needs_the_latest_review_to_be_an_approve_at_that_head(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.assertFalse(self.pl.approved_at_head(k, HEAD, self.B))
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr={"ref": self.B, "head": HEAD, "ciGreen": True, "draft": False})
        self.assertTrue(self.pl.approved_at_head(k, HEAD, self.B))
        self.assertFalse(self.pl.approved_at_head(k, "1" * 40, self.B), "a new head is not approved")
        self.assertFalse(self.pl.approved_at_head(k, "", self.B), "no head, no approval")

    def test_one_event_per_pr_base_and_stage(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        _, _, ev = self.pl.base_changed(k, self.B, "feature/x", "main", "before_merge")
        self.assertEqual([e[0] for e in ev], ["pipeline.base_changed"])
        self.assertEqual(ev[0][2], {"pr": self.B, "base": "feature/x", "target": "main", "stage": "before_merge"})
        _, _, again = self.pl.base_changed(k, self.B, "feature/x", "main", "before_merge")
        self.assertEqual(again, [], "a second poll writes nothing")
        _, _, after = self.pl.base_changed(k, self.B, "feature/x", "main", "after_merge")
        self.assertEqual([e[2]["stage"] for e in after], ["after_merge"], "the merge stage is a separate event")

    def test_a_repeat_poll_writes_nothing_and_leaves_the_ticket_untouched(self):
        # CC-110 review: a repeat base-change poll must not open the write transaction (it used to touch updated_at
        # and insert a work row on every poll).
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.base_changed(k, self.B, "feature/x", "main", "before_merge")
        before = self.ts.get(k)["updatedAt"] if "updatedAt" in self.ts.get(k) else None
        before_row = self.ts.db.execute("SELECT COUNT(*) FROM ticket_work").fetchone()[0]
        self.pl.base_changed(k, self.B, "feature/x", "main", "before_merge")
        self.assertEqual(self.ts.db.execute("SELECT COUNT(*) FROM ticket_work").fetchone()[0], before_row)
        if before is not None:
            self.assertEqual(self.ts.get(k)["updatedAt"], before, "a repeat poll does not touch the ticket")

    def test_the_merge_decision_is_unchanged_by_the_alert(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr={"ref": self.B, "head": HEAD, "ciGreen": True, "draft": False})
        self.pl.base_changed(k, self.B, "feature/x", "main", "before_merge")
        self.assertEqual(self.pl.merged_pr(k), None, "an alert records no merge")
        self.assertTrue(self.pl.approved_at_head(k, HEAD, self.B), "the approval itself is unchanged")


class SurfaceRoute(Base):
    """CC-112: a small ticket owes a user check by the files of its PR at the exact head; a docs, tests or chore label
    never exempts it, and a file list ccd could not read never exempts it either."""
    APP = [{"path": "web/app/src/App.tsx", "changeType": "MODIFIED"}]
    DOCS = [{"path": "docs/API.md", "changeType": "MODIFIED"}, {"path": "server/tests/test_x.py", "changeType": "ADDED"}]

    def prf(self, files, head=HEAD, complete=True, seq=None):
        out = {"ref": "JayDalool/SamVisionAI#1", "head": head, "ciGreen": True, "draft": False, "files": files,
               "filesComplete": complete}
        if seq is not None:     # the poll's order key; a late response carries a smaller one
            out["seq"] = seq
        return out

    def small_in_review(self, **fields):
        k = self.sized("small", **fields)
        self.in_review(k)
        return k

    def approve(self, k, pr, head=HEAD):
        return self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=pr)

    def route(self, k):
        return self.pl.work(k)["flow"]["route"]

    def test_app_files_owe_a_check_whatever_the_label(self):
        for labels in (["docs"], ["tests"], ["chore"], []):
            with self.subTest(labels=labels):
                k = self.small_in_review(labels=labels)
                self.pl.sync_pr(k, self.prf(self.APP))
                self.assertIn("userCheck", self.route(k))
                self.assertIn("has not passed its user check", self.refused(409, self.approve, k, self.prf(self.APP)))

    def test_a_mixed_pr_a_renamed_ui_file_and_a_deleted_ui_asset_owe_a_check(self):
        for files in (self.DOCS + self.APP,
                      [{"path": "docs/moved.md", "changeType": "RENAMED"}],
                      [{"path": "web/app/public/logo.svg", "changeType": "DELETED"}],
                      [{"path": "server/ccd/notify.py", "changeType": "MODIFIED"}]):
            with self.subTest(files=files):
                k = self.small_in_review(labels=["docs"])
                self.refused(409, self.approve, k, self.prf(files))
                self.assertIn("userCheck", self.route(k))

    def test_a_complete_docs_and_tests_pr_follows_the_small_route(self):
        k = self.small_in_review()
        t, _, _ = self.approve(k, self.prf(self.DOCS))
        self.assertEqual(t["status"], "READY_TO_MERGE")
        self.assertNotIn("userCheck", self.route(k))

    def test_an_explicit_ui_flag_still_owes_the_check_on_a_docs_only_pr(self):
        k = self.small_in_review(labels=["ui"])
        self.refused(409, self.approve, k, self.prf(self.DOCS))

    def test_a_missing_or_partial_list_never_exempts(self):
        for pr in (self.prf(self.DOCS, complete=False), self.prf([]), {k: v for k, v in self.prf(self.DOCS).items()
                                                                       if k not in ("files", "filesComplete")}):
            with self.subTest(pr=pr):
                k = self.small_in_review()
                self.refused(409, self.approve, k, pr)
                self.pl.sync_pr(k, pr)      # a refused review writes nothing; the poll stores the read and its reason
                self.assertIn("userCheck", self.route(k))
                self.assertIn("complete list", self.pl.work(k)["flow"]["userCheckWhy"])

    def test_a_later_poll_without_files_keeps_the_read_of_the_same_head(self):
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.DOCS))
        self.pl.sync_pr(k, self.prf(self.DOCS, complete=False))
        self.assertNotIn("userCheck", self.route(k))

    def test_a_new_head_that_adds_app_files_reroutes_and_drops_the_approval(self):
        k = self.small_in_review()
        self.approve(k, self.prf(self.DOCS))
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.sync_pr(k, self.prf(self.APP, head=HEAD2))
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["review"]["verdict"]), ("IN_REVIEW", None))
        self.assertIn("userCheck", w["flow"]["route"])
        self.assertEqual(w["flow"]["stage"], "userCheck")

    def test_a_stale_response_for_the_old_head_does_not_exempt_the_new_one(self):
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.DOCS))
        self.pl.sync_pr(k, self.prf(self.APP, head=HEAD2))
        # the review of HEAD2 names the old docs-only read of HEAD: the route is decided for HEAD2
        self.refused(409, self.approve, k, self.prf(self.APP, head=HEAD2), HEAD2)

    def test_the_user_reviewer_records_the_check_and_then_the_review_approves(self):
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.APP))
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "userCheck")
        self.pl.user_check(k, "pass", HEAD, "agent:user-reviewer", "tried it", self.marks(k), pr=self.prf(self.APP),
                           session="ur-1", proof=self.proof(k, HEAD, True))
        t, _, _ = self.approve(k, self.prf(self.APP))
        self.assertEqual(t["status"], "READY_TO_MERGE")

    def test_a_ready_ticket_whose_head_owes_a_check_is_held_by_the_merge_rule(self):
        k = self.small_in_review()
        self.approve(k, self.prf(self.DOCS))
        # the same head read again as app code (a corrected list): the ticket now owes, and the guards say so
        tid = self.ts._id_of(k)
        self.pl._flow_set(tid, 1.0, rounds={"surface": flow.surface_read(self.prf(self.APP))})
        self.assertEqual(self.pl._owed(tid, self.ts.get(k), head=HEAD), "none")

    def test_the_shown_route_agrees_with_what_the_user_check_accepts_after_changes_are_requested(self):
        # Review finding 1: view() used the old review head, so a new docs-only head still showed a user check that
        # user_check then refused.
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.APP))
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.APP))
        self.pl.sync_pr(k, self.prf(self.DOCS, head=HEAD2))
        w = self.pl.work(k)
        self.assertEqual(w["review"]["head"], HEAD)
        self.assertNotIn("userCheck", w["flow"]["route"])
        self.assertNotEqual(w["flow"]["stage"], "userCheck")
        self.assertIn("route has no user check", self.refused(
            409, self.pl.user_check, k, "pass", HEAD2, "agent:user-reviewer", "tried it", self.marks(k),
            pr=self.prf(self.DOCS, head=HEAD2), session="ur-1", proof=self.proof(k, HEAD2)))
        t, _, _ = self.approve(k, self.prf(self.DOCS, head=HEAD2), HEAD2)
        self.assertEqual(t["status"], "READY_TO_MERGE")

    def test_prose_served_to_people_is_not_a_doc(self):
        for path in ("web/app/public/guide.md", "web/README.md", "static/help.rst", "web/app/src/notes.md",
                     "docs/web/page.html", "docs/app.js"):
            rec = flow.surface_read(self.prf([{"path": path, "changeType": "MODIFIED"}]))
            self.assertTrue(rec["owed"], path)
        for path in ("docs/API.md", "README.md", "server/ccd/notes.md", "docs/adr/0001-x.md"):
            self.assertFalse(flow.surface_read(self.prf([{"path": path, "changeType": "MODIFIED"}]))["owed"], path)

    def test_served_files_server_modules_and_docs_scripts_owe_a_check(self):
        for path in ("web/app/public/tests/banner.png", "web/app/public/live.test.js", "docs/cli.py", "docs/serve.sh",
                     "server/ccd/budgets.py", "server/ccd/release_check.py", "server/ccd/pipeline.py",
                     "server/ccd/notify.py", "server/ccd/leadchat.py", "server/ccd/releasemail.py", "server/ccd/chat.py",
                     "server/ccd/hq.py", "server/ccd/daemon.py", "server/ccd/autodeploy.py",
                     "server/ccd/skills/x.py", "server/requirements.txt"):
            rec = flow.surface_read(self.prf([{"path": path, "changeType": "MODIFIED"}]))
            self.assertTrue(rec["owed"], path)
        # Owner decision, "correct before merging": server code that shows nothing to a person owes no screen check.
        for path in ("web/app/src/x.test.tsx", "web/app/e2e/flow.spec.ts", "server/tests/test_x.py", "tests/a_test.py",
                     "server/ccd/test_mode.py", "server/ccd/flow.py", "server/ccd/api.py",
                     "server/scripts/x.py", "server/x.py"):
            rec = flow.surface_read(self.prf([{"path": path, "changeType": "MODIFIED"}]))
            self.assertFalse(rec["owed"], path)

    def test_cc186_a_dockerfile_only_pr_owes_no_check_unless_ui_is_set(self):
        files = [{"path": "Dockerfile", "changeType": "MODIFIED"},
                 {"path": "server/Dockerfile.prod", "changeType": "ADDED"},
                 {"path": ".dockerignore", "changeType": "MODIFIED"}]
        self.assertFalse(flow.surface_read(self.prf(files))["owed"])
        # a Dockerfile next to app code still owes it, and a look-alike name is not a build file
        self.assertTrue(flow.surface_read(self.prf(files + self.APP))["owed"])
        self.assertTrue(flow.surface_read(self.prf([{"path": "Dockerfile/page.tsx", "changeType": "MODIFIED"}]))["owed"])
        k = self.small_in_review()
        t, _, _ = self.approve(k, self.prf(files))
        self.assertEqual(t["status"], "READY_TO_MERGE")
        self.assertNotIn("userCheck", self.route(k))

    def test_cc186_a_ui_file_named_like_a_dockerfile_still_owes_the_check(self):
        for path in ("web/app/src/Dockerfile.tsx", "frontend/Dockerfile.js", "web/Dockerfile", "static/x.Dockerfile"):
            rec = flow.surface_read(self.prf([{"path": path, "changeType": "MODIFIED"}]))
            self.assertTrue(rec["owed"], path)

    def test_cc186_ui_true_still_owes_the_check_on_a_dockerfile_only_pr(self):
        k = self.small_in_review(labels=["ui"])
        files = [{"path": "Dockerfile", "changeType": "MODIFIED"}]
        self.refused(409, self.approve, k, self.prf(files))
        self.assertIn("userCheck", self.route(k))

    def stored_head(self, k):
        return self.ts.get(k)["userSurface"]["head"]

    def test_a_late_read_of_an_older_head_changes_nothing(self):
        # CC-112 c2: a stale response for an older head has no effect: not stored, no delay, no stage change.
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.APP, seq=1))
        self.pl.sync_pr(k, self.prf(self.DOCS, head=HEAD2, seq=6))
        before = (self.pl.work(k)["flow"]["stage"], self.stored_head(k), self.route(k))
        self.pl.sync_pr(k, self.prf(self.APP, seq=1))   # the late response for the first head
        self.assertEqual((self.pl.work(k)["flow"]["stage"], self.stored_head(k), self.route(k)), before)
        self.assertEqual(self.stored_head(k), HEAD2)
        self.assertNotIn("userCheck", self.route(k))
        t, _, _ = self.approve(k, self.prf(self.DOCS, head=HEAD2), HEAD2)
        self.assertEqual(t["status"], "READY_TO_MERGE")

    def test_a_late_older_head_response_does_not_demote_an_approval_or_clear_a_pass(self):
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.APP, head=HEAD2, seq=6))
        self.pl.user_check(k, "pass", HEAD2, "agent:user-reviewer", "tried both", self.marks(k),
                           pr=self.prf(self.APP, head=HEAD2), session="ur-1", proof=self.proof(k, HEAD2, True))
        self.approve(k, self.prf(self.APP, head=HEAD2), HEAD2)
        self.assertEqual(self.ts.get(k)["status"], "READY_TO_MERGE")
        check = self.pl.work(k)["userCheck"]
        self.assertEqual((check["result"], check["head"]), ("pass", HEAD2))
        self.pl.sync_pr(k, self.prf(self.DOCS, head=HEAD, seq=1))
        self.assertEqual(self.ts.get(k)["status"], "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["userCheck"], check)
        self.assertEqual(self.stored_head(k), HEAD2)

    def test_a_newer_and_a_missing_seq_apply_and_an_equal_one_does_not(self):
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.DOCS, seq=1))
        self.pl.sync_pr(k, self.prf(self.APP, head=HEAD2, seq=6))      # newer
        self.assertEqual(self.stored_head(k), HEAD2)
        self.pl.sync_pr(k, self.prf(self.DOCS, head=HEAD, seq=6))      # equal: strict order, not applied
        self.assertEqual(self.stored_head(k), HEAD2)
        self.pl.sync_pr(k, self.prf(self.DOCS, head=HEAD))             # no seq: not ordered, applied
        self.assertEqual(self.stored_head(k), HEAD)

    def test_an_equal_seq_older_head_does_not_overwrite_the_newer_route_also_after_a_restart(self):
        # CC-112 c2: a tie must not let an older head win (it voided approvals); the key lives in the ticket's own
        # JSON, so a new Pipeline over the same store (a restart) still refuses it.
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.DOCS, head=HEAD2, seq=5))
        self.approve(k, self.prf(self.DOCS, head=HEAD2, seq=5), HEAD2)
        for pl in (self.pl, Pipeline(self.ts)):
            pl.sync_pr(k, self.prf(self.APP, head=HEAD, seq=5))
            self.assertEqual(self.ts.get(k)["status"], "READY_TO_MERGE")
            self.assertEqual(self.stored_head(k), HEAD2)
            self.assertNotIn("userCheck", pl.work(k)["flow"]["route"])

    def test_each_pr_keeps_its_own_seq_and_one_never_touches_the_other(self):
        # CC-112 c2: two linked PRs. A newer poll of B, then a stale poll of A: each stored seq is its own, a rejected
        # poll of A leaves B's value alone, and a poll of B never rejects or resets A's.
        k = self.small_in_review()
        a_ref, b_ref = "JayDalool/SamVisionAI#1", "JayDalool/SamVisionAI#2"

        def node(ref, seq):
            return dict(self.prf(self.APP, seq=seq), ref=ref)
        stored = lambda: self.pl._flow(self.ts.get(k)["id"])["rounds"]["poll"]
        self.assertTrue(self.pl.poll_fresh(k, node(a_ref, 5)))
        self.assertTrue(self.pl.poll_fresh(k, node(b_ref, 9)))
        self.assertEqual(stored(), {a_ref.lower(): 5, b_ref.lower(): 9})
        self.assertFalse(self.pl.poll_fresh(k, node(a_ref, 4)))             # stale for A, though 4 < B's 9 too
        self.assertEqual(stored(), {a_ref.lower(): 5, b_ref.lower(): 9})
        self.assertTrue(self.pl.poll_fresh(k, node(a_ref, 6)))              # 6 < 9 would fail on one shared seq
        self.assertEqual(stored(), {a_ref.lower(): 6, b_ref.lower(): 9})
        self.assertFalse(Pipeline(self.ts).poll_fresh(k, node(b_ref, 9)))   # after a restart, B's own value holds

    def test_a_restart_over_the_old_single_record_poll_format_still_refuses_a_stale_poll(self):
        # CC-112 c2: rounds.poll written as {ref, seq} by the first version is read as that PR's entry.
        k = self.small_in_review()
        ref = self.prf(self.APP)["ref"]
        tid = self.ts.get(k)["id"]
        self.pl._flow_set(tid, 1.0, rounds=dict(self.pl._flow(tid)["rounds"] or {}, poll={"ref": ref, "seq": 7}))
        pl = Pipeline(self.ts)                                              # the restart
        self.assertFalse(pl.poll_fresh(k, self.prf(self.APP, seq=6)))
        self.assertFalse(pl.poll_fresh(k, self.prf(self.APP, seq=7)))
        self.assertTrue(pl.poll_fresh(k, self.prf(self.APP, seq=8)))
        self.assertEqual(pl._flow(tid)["rounds"]["poll"], {ref.lower(): 8})  # rewritten to the per-PR map
        other = dict(self.prf(self.APP, seq=1), ref="JayDalool/SamVisionAI#2")
        self.assertTrue(pl.poll_fresh(k, other))

    def test_poll_fresh_is_strict_and_records_the_key(self):
        k = self.small_in_review()
        self.assertTrue(self.pl.poll_fresh(k, self.prf(self.APP, seq=3)))
        self.assertFalse(self.pl.poll_fresh(k, self.prf(self.APP, seq=3)))
        self.assertFalse(self.pl.poll_fresh(k, self.prf(self.APP, seq=2)))
        self.assertTrue(self.pl.poll_fresh(k, self.prf(self.APP, seq=4)))
        self.assertTrue(self.pl.poll_fresh(k, self.prf(self.APP)))      # a node with no seq is not ordered

    def test_the_daemon_poll_node_carries_seq_so_a_late_response_is_dropped(self):
        # CC-112 c2: through the real _pr_of; without its seq lines the guard never sees an order key.
        from ccd.daemon import Daemon
        ref = self.prf(self.APP)["ref"]

        def node(head, seq, files):
            raw = {"headRefOid": head, "statusCheckRollup": [], "isDraft": False, "files": files, "filesComplete": True}
            return Daemon._pr_of(ref, raw, seq)
        new = node(HEAD2, 6.5, self.APP)
        self.assertEqual(new["seq"], 6.5)
        self.assertNotIn("seq", node(HEAD2, None, self.APP))
        k = self.small_in_review()
        self.pl.sync_pr(k, new)
        self.pl.sync_pr(k, node(HEAD, 1.5, self.DOCS))
        self.assertEqual(self.stored_head(k), HEAD2)
        self.assertIn("userCheck", self.route(k))

    def test_a_head_eight_commits_back_arriving_late_changes_nothing(self):
        k = self.small_in_review()
        heads = [f"{i:x}" * 40 for i in range(1, 9)]
        for n, h in enumerate(heads):
            self.pl.sync_pr(k, self.prf(self.APP, head=h, seq=n + 1))
        self.pl.sync_pr(k, self.prf(self.APP, head=heads[0], seq=1))
        self.assertEqual(self.stored_head(k), heads[-1])
        self.pl.sync_pr(k, self.prf(self.DOCS, head=heads[-1], seq=10))
        self.assertNotIn("userCheck", self.route(k))
        t, _, _ = self.approve(k, self.prf(self.DOCS, head=heads[-1]), heads[-1])
        self.assertEqual(t["status"], "READY_TO_MERGE")

    def test_docs_then_app_then_a_late_docs_poll_changes_nothing(self):
        # CC-112 c2, the review's case: with the app head named, a late poll of the docs head clears nothing.
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.DOCS, seq=1))
        self.pl.sync_pr(k, self.prf(self.APP, head=HEAD2, seq=6))
        self.assertIn("userCheck", self.route(k))
        self.pl.sync_pr(k, self.prf(self.DOCS, seq=1))
        self.assertEqual(self.stored_head(k), HEAD2)
        self.assertIn("userCheck", self.route(k))

    def test_a_poll_for_another_pr_than_the_reviewed_one_changes_nothing(self):
        # CC-112: the review.pr branch of the guard. The approval and the stored read belong to the reviewed PR.
        k = self.small_in_review()
        self.approve(k, self.prf(self.DOCS), HEAD)
        other = dict(self.prf(self.APP, head=HEAD2), ref="JayDalool/SamVisionAI#0")
        self.pl.sync_pr(k, other)
        self.assertEqual(self.ts.get(k)["status"], "READY_TO_MERGE")
        self.assertEqual(self.stored_head(k), HEAD)

    def test_a_poll_for_another_pr_than_the_passed_one_leaves_the_read_and_the_pass_alone(self):
        # CC-112: the cur_pr guard with no review yet: the user check names PR #1, so a poll of #0 changes nothing.
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.APP))
        self.pl.user_check(k, "pass", HEAD, "agent:user-reviewer", "tried both", self.marks(k),
                           pr=self.prf(self.APP), session="ur-1", proof=self.proof(k, HEAD, True))
        read, check = self.ts.get(k)["userSurface"], self.pl.work(k)["userCheck"]
        self.pl.sync_pr(k, dict(self.prf(self.DOCS, head=HEAD2), ref="JayDalool/SamVisionAI#0"))
        self.assertEqual(self.ts.get(k)["userSurface"], read)
        self.assertEqual(self.pl.work(k)["userCheck"], check)

    def test_a_served_file_under_a_tests_path_blocks_the_approval_until_a_check(self):
        # CC-112 round 4: web/app/public/tests/banner.png is served, so a small docs-labelled PR owes the check.
        banner = [{"path": "web/app/public/tests/banner.png", "changeType": "ADDED"}]
        k = self.small_in_review(labels=["docs"])
        self.pl.sync_pr(k, self.prf(banner))
        self.assertIn("userCheck", self.route(k))
        msg = self.refused(409, self.approve, k, self.prf(banner))
        self.assertIn("user check", msg)

    def test_a_force_push_back_to_an_earlier_head_takes_that_heads_read(self):
        k = self.small_in_review()
        self.pl.sync_pr(k, self.prf(self.DOCS))
        self.pl.sync_pr(k, self.prf(self.APP, head=HEAD2))
        self.assertIn("userCheck", self.route(k))
        self.pl.sync_pr(k, self.prf(self.DOCS))             # the branch is force-pushed back to the first head
        self.assertEqual(self.stored_head(k), HEAD)
        self.assertNotIn("userCheck", self.route(k))
        t, _, _ = self.approve(k, self.prf(self.DOCS))
        self.assertEqual(t["status"], "READY_TO_MERGE")

    def test_the_merge_gate_confirm_refuses_a_ready_ticket_whose_files_owe_a_check(self):
        k = self.small_in_review()
        self.approve(k, self.prf(self.DOCS))
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))
        self.pl.sync_pr(k, self.prf(self.APP))              # the same head read again as app code
        msg = self.refused(409, self.pl.confirm, k, "merge", "jay")
        self.assertIn("cannot be approved for merge", msg)
        self.assertIn("a user check", msg)
        self.assertNotIn("label", msg, "a files-owed ticket has no label to drop")
        self.assertNotIn(f"merge:{HEAD}", self.pl.work(k)["confirmed"])

    def test_a_label_owed_ticket_still_names_the_label_way_out(self):
        k = self.small_in_review(labels=["ui"])
        self.assertIn("drops the label", pipeline.Pipeline.way_out(pipeline.policy(self.ts.get(k))))

    def test_a_recorded_merge_is_not_reopened_by_a_later_read_of_its_head(self):
        k = self.small_in_review()
        t, _, _ = self.approve(k, self.prf(self.DOCS))
        ref = self.prf(self.DOCS)["ref"]
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
        self.pl.merged(k, ref, "f" * 40)
        self.assertEqual((self.status(k), self.pl.merged_pr(k)), ("VERIFYING", ref))
        self.pl.sync_pr(k, self.prf(self.APP))
        w = self.pl.work(k)
        self.assertEqual((self.status(k), self.pl.merged_pr(k), w["review"]["verdict"]), ("VERIFYING", ref, "APPROVE"))


class PrReplaced(Base):
    """CC-174: the ticket names a PR that is closed and a newer one is open on its branch. The daemon passes `replaces`;
    sync_pr stores the new PR's read and drops what was for the closed one. It never promotes, carries or opens a gate."""
    A = "JayDalool/SamVisionAI#1"
    B = "JayDalool/SamVisionAI#2"
    DOCS = [{"path": "docs/API.md", "changeType": "MODIFIED"}, {"path": "server/tests/test_x.py", "changeType": "ADDED"}]
    APP = [{"path": "web/app/src/App.tsx", "changeType": "MODIFIED"}]

    def prf(self, ref, head=HEAD, files=None, seq=None, **kw):
        out = dict({"ref": ref, "head": head, "ciGreen": True, "draft": False, "files": files or self.DOCS,
                    "filesComplete": True}, **kw)
        if seq is not None:
            out["seq"] = seq
        return out

    def small_in_review(self):
        k = self.sized("small")
        self.in_review(k)
        return k

    def surface(self, k):
        return (self.pl._flow(self.ts.get(k)["id"])["rounds"] or {}).get("surface") or {}

    def events(self, k, kind):
        return self.ts.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(k), kind)).fetchone()[0]

    def test_cc174_c1_a_newer_pr_on_the_branch_replaces_a_closed_reviewed_pr(self):
        k = self.small_in_review()
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.A))
        before = self.surface(k)
        self.pl.sync_pr(k, self.prf(self.B, HEAD2, self.APP, seq=1))
        self.assertEqual(self.surface(k), before, "without replaces a poll of #2 is ignored, as before")
        self.pl.sync_pr(k, self.prf(self.B, HEAD2, self.APP, seq=2), replaces=self.A)
        s = self.surface(k)
        self.assertEqual((s.get("ref"), s.get("head")), (self.B, HEAD2))
        self.assertIn("userCheck", self.pl.work(k)["flow"]["route"], "the route follows #2's files")
        w = self.pl.work(k)
        self.assertEqual((w["review"]["verdict"], w["review"]["cycles"], w["review"]["pr"]),
                         ("REQUEST_CHANGES", 1, self.A))

    def test_cc174_c1_an_approval_for_the_closed_pr_is_dropped_once(self):
        k = self.small_in_review()
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.A))
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))
        self.pl.confirm(k, "merge", "jay")
        self.pl.sync_pr(k, self.prf(self.B, seq=1), replaces=self.A)
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["review"]["verdict"], w["gate"]), ("IN_REVIEW", None, None))
        self.assertFalse([c for c in w["confirmed"] if str(c).startswith("merge:")])
        self.assertEqual(self.events(k, "pipeline.review_stale"), 1)
        before = (self.events(k, "pipeline.review_stale"), self.pl.work(k)["review"], self.status(k))
        self.pl.sync_pr(k, self.prf(self.B, seq=2), replaces=self.A)
        self.assertEqual((self.events(k, "pipeline.review_stale"), self.pl.work(k)["review"], self.status(k)), before,
                         "a second poll writes no event and changes no record")

    def test_cc174_c1_a_user_check_on_the_closed_pr_is_cleared_for_the_new_pr_at_any_head(self):
        # Requirement 2: user_check_owed reads the head only, so a pass on #1 at the same head would count for #2.
        for head in (HEAD, HEAD2):
            with self.subTest(head=head):
                k = self.approved()
                self.in_review(k)
                self.passed(k)
                self.assertEqual(self.pl.work(k)["userCheck"]["result"], "pass")
                self.pl.sync_pr(k, self.prf(self.B, head, seq=1), replaces=self.A)
                self.assertIsNone(self.pl.work(k)["userCheck"])
                self.assertEqual(self.events(k, "pipeline.user_check_stale"), 1)
                self.pl.sync_pr(k, self.prf(self.B, head, seq=2), replaces=self.A)
                self.assertEqual(self.events(k, "pipeline.user_check_stale"), 1, "a second poll writes nothing")

    def test_cc174_an_in_review_approve_on_the_closed_pr_is_not_promoted_on_the_new_one(self):
        k = self.small_in_review()
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.A))
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="back")
        self.pl.sync_pr(k, self.prf(self.B, seq=1), replaces=self.A)
        self.assertEqual((self.status(k), self.pl.work(k)["review"]["verdict"]), ("IN_REVIEW", None))
        self.pl.sync_pr(k, self.prf(self.B, seq=2), replaces=self.A)
        self.assertEqual(self.status(k), "IN_REVIEW")
        opened = self.events(k, "pipeline.gate_opened")
        self.pl.sync_pr(k, self.prf(self.B, seq=3), replaces=self.A)
        self.assertEqual(self.events(k, "pipeline.gate_opened"), opened, "no gate opens for #2")
        self.assertIsNone(self.pl.work(k)["gate"])

    def test_cc174_a_gate_other_than_merge_is_kept(self):
        k = self.small_in_review()
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.A))
        tid = self.ts._id_of(k)
        self.ts.db.execute("UPDATE ticket_work SET gate='ui', gate_reason='Jay to look' WHERE ticket_id=?", (tid,))
        self.ts.db.commit()
        self.pl.sync_pr(k, self.prf(self.B, seq=1), replaces=self.A)
        w = self.pl.work(k)
        self.assertEqual((w["review"]["verdict"], w["gate"], w["gateReason"]), (None, "ui", "Jay to look"))

    def test_cc174_c2_an_older_closed_pr_changes_nothing(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k, head=HEAD)
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.B))
        before = (self.surface(k), self.pl.work(k)["userCheck"], self.status(k))
        late = self.prf(self.A, HEAD2, self.APP, seq=9)
        for repl in (None, self.B):         # a forged `replaces` cannot make #1 newer than #2
            self.pl.sync_pr(k, late, replaces=repl)
            self.assertEqual((self.surface(k), self.pl.work(k)["userCheck"], self.status(k)), before)

    def test_cc174_c2_replaces_is_refused_unless_it_is_the_named_pr_newer_same_repo_and_unmerged(self):
        for why, ref, repl in (("not the named PR", self.B, "JayDalool/SamVisionAI#7"),
                               ("another repo", "Other/Repo#2", self.A),
                               ("lower number", "JayDalool/SamVisionAI#0", self.A)):
            with self.subTest(why):
                k = self.small_in_review()
                self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.A))
                before = (self.surface(k), self.pl.work(k)["review"], self.status(k))
                self.pl.sync_pr(k, self.prf(ref, HEAD2, self.APP, seq=5), replaces=repl)
                self.assertEqual((self.surface(k), self.pl.work(k)["review"], self.status(k)), before)
        with self.subTest("A already merged"):
            k = self.small_in_review()
            self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.prf(self.A))
            self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
            self.pl.merged(k, self.A, "f" * 40)
            before = (self.surface(k), self.pl.work(k)["review"], self.status(k))
            self.pl.sync_pr(k, self.prf(self.B, HEAD2, self.APP, seq=5), replaces=self.A)
            self.assertEqual((self.surface(k), self.pl.work(k)["review"], self.status(k)), before)
