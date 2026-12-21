"""CC-087: proven CTO instructions, one-use settlement, and budget history."""
import asyncio
import contextlib
import io
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ccd import chat, chat_cli, notify, security
from ccd.tasks import TaskError

from .test_api import JSON, ApiBase
from .test_notify import FakeSlack, JAY


class BudgetSharesCli(unittest.TestCase):
    def test_sends_the_cite_under_the_cto_actor_and_prints_refusal(self):
        output = io.StringIO()
        with (
            patch.object(chat_cli, "call", return_value=(1, {"error": "that message already moved shares"})) as call,
            contextlib.redirect_stderr(output),
        ):
            result = chat_cli.main(["--message", "48", "samvision=40%", "gyst=40"], prog="cc-shares")
        self.assertEqual(result, 1)
        self.assertIn("that message already moved shares", output.getvalue())
        call.assert_called_once_with("POST", "/api/budgets/shares",
                                     {"jayMessageId": 48, "shares": {"samvision": 40, "gyst": 40}}, actor="agent:cto")


class BudgetSharesApi(ApiBase):
    DEV = "budget-test-developer"
    ASK = "Please change shares for SamVision and GYST. Synthetic instruction."
    CTO = dict(JSON, **{"x-ccd-actor": "agent:cto"})

    def equip(self, daemon):
        daemon.dev_gate = security.DeveloperGate(self.DEV)
        folder = self.enterContext(TemporaryDirectory())
        daemon.chat = chat.Chat(Path(folder) / "chat.db", Path(folder) / "files", 1 << 20)
        self.addCleanup(daemon.chat.close)

    def unlocked(self):
        r = self.client.post("/api/developer/unlock", json={"token": self.DEV}, headers=JSON)
        return dict(JSON, **{"x-ccd-developer": r.json()["session"]})

    def settings(self, **shares):
        saved = {app: 0 for app in self.daemon._budget_apps()}
        saved.update(samvision=50, gyst=30, mfe=20)
        saved.update(shares)
        return {"weekUsd": "100.00", "weekTokens": 5000, "shares": saved}

    def save(self, **shares):
        r = self.client.post("/api/budgets/week", json=self.settings(**shares), headers=self.unlocked())
        self.assertEqual(r.status_code, 200, r.text)

    def message(self, text=ASK, *, conv="cto", headers=None):
        r = self.client.post(f"/api/chat/{conv}/messages", json={"text": text},
                             headers=self.unlocked() if headers is None else headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["message"]["id"]

    def shares(self, mid, *, changes=None, extra=None, headers=CTO):
        body = {"jayMessageId": mid, "shares": self.settings(samvision=40, gyst=40)["shares"]
                if changes is None else changes}
        return self.client.post("/api/budgets/shares", json=body | (extra or {}), headers=headers)

    def count(self):
        return self.tickets.db.execute("SELECT COUNT(*) FROM budget_changes").fetchone()[0]

    def test_c1_cto_change_records_jays_proven_message_id_once(self):
        self.save()
        mid = self.message()
        r = self.shares(mid)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.daemon.chat.proof(mid), "developer")
        row = self.tickets.latest_budget_change()
        self.assertEqual((row["via"], row["actor"], row["jayMessageId"]), ("cto", "agent:cto", mid))
        self.assertEqual(row["body"]["weekUsd"], "100.00")
        self.assertEqual(row["body"]["weekTokens"], 5000)
        self.assertEqual(row["body"]["week"], r.json()["settings"]["week"])
        changes = self.get("/api/usage").json()["budgetWeek"]["changes"]
        self.assertEqual(changes[0]["jayMessageId"], mid)
        self.assertEqual(changes[0]["moved"], [{"app": "gyst", "from": 30, "to": 40},
                                               {"app": "samvision", "from": 50, "to": 40}])
        note = self.daemon.chat.history("cto")[-1]
        self.assertEqual(note["author"], "ccd")
        self.assertIn(f"#{mid}", note["text"])
        self.assertNotIn(self.ASK, json.dumps(self.store.since(0)) + json.dumps(row) + note["text"])
        self.assertEqual(self.shares(mid).status_code, 409)
        with self.assertRaises(TaskError):
            self.tickets.add_budget_change("agent:cto", "cto", "settings", row["body"], jay_message_id=mid)
        self.assertEqual(self.count(), 2)

    def test_c1_unlocked_hq_reply_can_authorize_a_cto_share_change(self):
        self.save()
        parent = self.message("Which budget shares should change?", headers=self.CTO)
        reply = self.client.post("/api/chat/cto/messages", json={"text": self.ASK, "replyTo": parent},
                                 headers=self.unlocked())
        self.assertEqual(reply.status_code, 200, reply.text)
        message = reply.json()["message"]
        mid = message["id"]
        self.assertEqual(message["replyTo"], parent)
        self.assertEqual(self.daemon.chat.proof(mid), "developer")

        change = self.shares(mid)
        self.assertEqual(change.status_code, 200, change.text)
        row = self.tickets.latest_budget_change()
        self.assertEqual((row["via"], row["jayMessageId"]), ("cto", mid))

    def test_c2_refuses_missing_unproven_or_agent_messages_with_a_reason(self):
        self.save()
        missing = self.shares(None)
        self.assertEqual(missing.status_code, 400, missing.text)
        self.assertIn("cite Jay's CTO instruction", missing.text)
        for text, kw, reason in (
            (self.ASK, {"headers": JSON}, "not proven"),
            ("Thanks", {}, "must ask for a share change"),
            ("Please change GYST shares", {}, "samvision"),
            (self.ASK, {"conv": "samvision"}, "CTO conversation"),
            (self.ASK, {"headers": dict(self.unlocked(), **{"x-ccd-actor": "agent:cto"})}, "not proven"),
            (self.ASK, {"conv": "samvision", "headers": dict(JSON, **{"x-ccd-actor": "agent:lead-samvision"})},
             "CTO conversation"),
        ):
            with self.subTest(reason=reason):
                response = self.shares(self.message(text, **kw))
                self.assertEqual(response.status_code, 403, response.text)
                self.assertIn(reason.lower(), response.text.lower())
        mid = self.message("Change SamVision and GYST shares")
        self.assertEqual(self.shares(mid, changes=self.settings(samvision=0, gyst=80)["shares"]).status_code, 400)
        self.assertEqual(self.count(), 1)

    def test_cannot_change_other_settings_or_use_an_older_message(self):
        self.save()
        mid = self.message()
        for extra in ({"weekUsd": 500}, {"weekTokens": 500}, {"week": {}}, {"budget_holds": True}, {"releases": {}}):
            self.assertEqual(self.shares(mid, extra=extra).status_code, 400)
        self.assertEqual(self.shares(mid, headers=JSON).status_code, 403)
        self.assertEqual(self.shares(mid, headers=dict(JSON, **{"x-ccd-actor": "agent:lead-gyst"})).status_code, 403)
        self.save()
        self.assertEqual(self.shares(mid).status_code, 409)
        self.assertEqual(self.count(), 2)

    def test_c4_shares_must_sum_to_100_before_they_can_be_saved(self):
        self.save()
        mid = self.message()
        original = self.tickets.latest_budget_change()
        good = self.settings(samvision=25, gyst=55)["shares"]
        for bad in ({"gyst": 100}, dict(good, extra=0), dict(good, gyst=55.0),
                    dict(good, gyst=54), dict(good, samvision=24, gyst=56)):
            self.assertEqual(self.shares(mid, changes=bad).status_code, 400, bad)
            self.assertEqual(self.tickets.latest_budget_change(), original)
        self.assertEqual(self.shares(mid, changes=good).status_code, 200)
        saved = self.tickets.latest_budget_change()["body"]["shares"]
        self.assertEqual(saved, good)
        self.assertEqual(sum(saved.values()), 100)
        self.assertEqual(self.count(), 2)

    def test_two_requests_for_one_message_commit_only_one_change(self):
        self.save()
        mid = self.message("Change SV and GYST shares")
        async def race():
            from httpx import ASGITransport, AsyncClient

            body = {"jayMessageId": mid, "shares": self.settings(samvision=40, gyst=40)["shares"]}
            async with AsyncClient(transport=ASGITransport(app=self.client.app), base_url=str(self.client.base_url)) as c:
                return await asyncio.gather(*(c.post("/api/budgets/shares", headers=self.CTO, json=body) for _ in range(2)))
        responses = self.client.portal.call(race)
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        self.assertEqual(self.count(), 2)

    def test_cannot_spend_a_message_before_a_save_or_chain_old_messages(self):
        self.assertEqual(self.shares(self.message()).status_code, 409)
        self.save()
        old, latest = self.message(), self.message()
        self.assertEqual(self.shares(latest).status_code, 200)
        self.assertEqual(self.shares(old).status_code, 409)
        mid = self.message()
        self.assertEqual(self.shares(mid, changes=self.settings(samvision=30, gyst=50)["shares"]).status_code, 200)
        self.assertEqual(self.count(), 3)

    def test_expired_wrong_transport_and_raised_zero_are_refused(self):
        self.save()
        store = self.daemon.chat
        now = time.time()
        clock = store.clock
        store.clock = lambda: now - 25 * 3600
        try:
            old = store.add("cto", "jay", "jay", self.ASK, proof="developer")
        finally:
            store.clock = clock
        self.assertEqual(self.shares(old["id"]).status_code, 409)
        mid = self.message()
        store.db.execute("UPDATE jay_proofs SET proof='slack' WHERE message_id=?", (mid,))
        self.assertEqual(self.shares(mid).status_code, 403)
        mid = self.message()
        changes = self.settings(gyst=29, commandcenter=1)["shares"]
        response = self.shares(mid, changes=changes)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("raise it from zero", response.text)
        self.assertEqual(self.shares(None).status_code, 400)
        self.assertEqual(self.count(), 1)

    def test_only_verified_top_level_slack_words_are_proof_and_notice_goes_to_cto(self):
        self.save()
        slack = FakeSlack()
        n = notify.Notifier(self.daemon, {"notify": {"slack": {"jay_member_id": JAY, "team_id": "TEAM"}}}, slack=slack)
        n.settings["slack"] = True
        n._ids = slack.channels()

        def receive(i, **over):
            ev = {"type": "message", "user": JAY, "text": self.ASK, "channel": "CCTO", "ts": f"88.{i}"} | over
            return self.client.portal.call(n.on_slack, {"event": ev, "team_id": "TEAM"})

        for i, over in enumerate(({"user": "UOTHER"}, {"subtype": "message_changed"}, {"bot_id": "BOT"}), 1):
            self.assertIsNone(receive(i, **over))
        self.assertEqual(receive(4, text="", attachments=[{"text": self.ASK}])["did"], "empty")
        forwarded = receive(5, message_snapshots=[{"message": {"text": self.ASK}}])["message_id"]
        threaded = receive(6, thread_ts="87.1")["message_id"]
        relayed = self.client.portal.call(lambda: self.daemon.deliver_to_lead("cto", self.ASK, ref="CC-087"))
        app = self.client.portal.call(lambda: self.daemon.deliver_to_lead("cto", self.ASK, via="app"))
        for mid in (forwarded, threaded, relayed["message"]["id"], app["message"]["id"]):
            self.assertIsNone(self.daemon.chat.proof(mid))
            self.assertEqual(self.shares(mid).status_code, 403)
        mid = receive(7)["message_id"]
        self.assertEqual(self.daemon.chat.proof(mid), "slack")
        self.assertEqual(self.shares(mid).status_code, 200)
        event = next(e for e in self.store.since(0) if e["kind"] == "budget.shares")
        self.client.portal.call(n.on_event, event)
        self.assertEqual(slack.posts[-1]["channel"], "CCTO")
        self.assertIn(f"#{mid}", slack.posts[-1]["text"])
        self.assertNotIn(self.ASK, slack.posts[-1]["text"])
