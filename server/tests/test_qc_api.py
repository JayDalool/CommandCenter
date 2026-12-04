"""HQ QC over HTTP (CC-122): a fail goes to the project's lead once, with the ticket link; Messages off; a lead that is
offline does not count as sent; no Developer Unlock or a non-Jay caller is refused. Synthetic tickets; the lead's
delivery is replaced by a stub, so no Messages or Slack is reached."""
import json
import os
import shutil
import tempfile
from unittest import mock

from ccd import chat as chat_mod
from ccd import security
from tests.test_api import ApiBase, JSON, PORT
from tests.test_qc_store import UI_LINE, live_release_fake, ship

DEV = "d" * 43


class QcApi(ApiBase):
    def equip(self, daemon):
        daemon.dev_gate = security.DeveloperGate(DEV)
        self.base = tempfile.mkdtemp(prefix="qcapi-")
        self.chat = chat_mod.Chat(os.path.join(self.base, "chat.db"), os.path.join(self.base, "files"), 1 << 20)
        daemon.chat = self.chat

    def tearDown(self):
        super().tearDown()
        self.chat.close()
        shutil.rmtree(self.base)

    def setUp(self):
        super().setUp()
        for p in live_release_fake():
            p.start()
            self.addCleanup(p.stop)
        t, _ = self.tickets.create("commandcenter", "Synthetic QC card")
        self.key = t["key"]
        ship(self.tickets, self.key)
        self.daemon._qc_ui_text = lambda: UI_LINE.format(key=self.key)
        self.deliver = mock.AsyncMock(return_value={"ok": True, "delivery": "nudged"})
        self.daemon.deliver_to_lead = self.deliver

    def dev(self):
        r = self.client.post("/api/developer/unlock", content=json.dumps({"token": DEV}), headers=JSON)
        return dict(JSON, **{"x-ccd-developer": r.json()["session"]})

    def decide(self, result, note="the button does nothing", headers=None):
        return self.client.post("/api/qc/decide", content=json.dumps({"key": self.key, "result": result, "note": note}),
                                headers=headers or self.dev())

    def test_a_fail_goes_to_the_lead_once_with_the_ticket_link(self):
        r = self.decide("fail")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["lead"], "nudged")
        self.assertTrue(r.json()["sent"])
        self.deliver.assert_awaited_once()
        project, text = self.deliver.await_args.args[0], self.deliver.await_args.args[1]
        self.assertEqual(project, "commandcenter")
        self.assertIn(self.key, text)
        self.assertIn("the button does nothing", text)
        self.assertEqual(self.deliver.await_args.kwargs["ref"], f"http://127.0.0.1:{PORT}/#/tasks/{self.key}")
        self.assertEqual(self.deliver.await_args.kwargs["author"], "jay")
        again = self.decide("fail")
        self.assertEqual(again.status_code, 409)
        self.deliver.assert_awaited_once()

    def test_an_offline_lead_is_not_sent_and_the_fail_can_go_again(self):
        self.deliver.return_value = {"ok": True, "delivery": "lead-offline"}
        r = self.decide("fail")
        self.assertEqual(r.json()["lead"], "lead-offline")
        self.assertFalse(r.json()["sent"])
        again = self.decide("fail")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(self.deliver.await_count, 2)

    def test_messages_off_records_the_fail_and_says_it_was_not_delivered(self):
        self.daemon.chat = None
        r = self.decide("fail")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["lead"], "not delivered: Messages is off")
        self.deliver.assert_not_awaited()

    def test_a_pass_closes_the_card_and_tells_no_one(self):
        r = self.decide("pass", note="")
        self.assertEqual(r.status_code, 200)
        self.deliver.assert_not_awaited()

    def test_no_developer_unlock_is_refused_and_records_nothing(self):
        r = self.decide("fail", headers=JSON)
        self.assertEqual(r.status_code, 403)
        self.assertIn("Developer Unlock", r.text)
        self.deliver.assert_not_awaited()

    def test_an_agent_caller_is_refused(self):
        r = self.decide("pass", headers=dict(self.dev(), **{"x-ccd-actor": "agent:lead-commandcenter"}))
        self.assertEqual(r.status_code, 403)
        self.deliver.assert_not_awaited()
