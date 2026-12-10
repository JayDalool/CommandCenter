"""CC-086 weekly budget holds, using synthetic usage and local fixtures."""
import tempfile
import time
from unittest import mock

from ccd import budgets, config, nightshift, security
from ccd.daemon import ActionError

from .test_api import ApiBase, JSON
from .test_budget_week import DEV, settings, use


class BudgetGate(ApiBase):
    def equip(self, daemon):
        daemon.budget_holds_on = True
        daemon.dev_gate = security.DeveloperGate(DEV)

    def dev(self):
        r = self.post("/api/developer/unlock", {"token": DEV})
        return dict(JSON, **{"x-ccd-developer": r.json()["session"]})

    def budget(self, usd, **kwargs):
        self.tickets.add_budget_change("jay", "hq", "settings", settings(**kwargs))
        use(self.tickets.db, time.time(), usd)

    def test_switch_defaults_off_and_skips_read(self):
        self.assertIs(config.DEFAULTS["budget_holds"], False)
        self.daemon.budget_holds_on = False
        with mock.patch.object(self.daemon, "budget_week_state") as read:
            self.daemon.budget_gate("create", "samvision", {}, "agent:coordinator")
        read.assert_not_called()

    def test_agent_create_and_escape_are_refused_before_writing(self):
        self.budget(40)
        ticket, _ = self.tickets.create("samvision", "Existing")
        agent = dict(JSON, **{"x-ccd-actor": "agent:coordinator"})
        r = self.post("/api/tasks", {"project": "samvision", "title": "New", "type": "SECURITY"}, headers=agent)
        self.assertEqual(r.status_code, 409, r.text)
        for fields in ({"priority": "HIGH"}, {"type": "SECURITY"}, {"labels": ["live"]},
                       {"flags": {"needs_jay": True}}):
            r = self.client.patch(f"/api/tasks/{ticket['key']}", json=fields, headers=agent)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertIn("Estimate", r.json()["error"])
        r = self.post("/api/tasks", {"project": "gyst", "title": "Other app"}, headers=agent)
        self.assertEqual(r.status_code, 201, r.text)

    def test_stale_meter_and_release_are_line_specific(self):
        self.budget(85)
        state = self.daemon.budget_week_state()
        self.assertTrue(state["stale"])
        self.assertEqual(self.daemon.budget_level("gyst"), 80)
        account = {"scope": "account", "key": "*", "week": state["weekKey"], "usd": 100}
        app = dict(account, scope="app", key="samvision")
        for body in (account, app):
            self.daemon.budget_release(body, developer=True)
        self.assertEqual(self.daemon.budget_level("samvision"), 0)
        lines = self.daemon.budget_week_state()["lines"]
        self.assertEqual([line["reached"] for line in lines if line["key"] in ("*", "samvision")], [80, 100])

    def test_level_matrix_and_urgent_exemptions(self):
        ticket = {"priority": "HIGH", "status": "IN_PROGRESS"}
        for level in (80, 95, 100):
            lines = [{"holdLevel": level, "name": "All apps"}]
            with mock.patch.object(self.daemon, "budget_lines", return_value=lines):
                for op in ("intake", "start", "role", "rework", "replan", "dispatch"):
                    with self.subTest(level=level, op=op):
                        self.daemon.budget_gate(op, "samvision", dict(ticket, labels=["incident"]), "agent:x")
                        if level < 100 and (level == 80 or op not in ("intake", "start")):
                            self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
                        else:
                            with self.assertRaises(ActionError) as refused:
                                self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
                            self.assertEqual(refused.exception.status, 409)

    def test_budget_model_and_priority_exceptions(self):
        self.budget(40)
        for priority in ("LOW", "MEDIUM", "NO_PRIORITY", "HIGH", "URGENT"):
            ticket, _ = self.tickets.create("samvision", priority, priority=priority, description="Work")
            for op in ("start", "intake", "role", "rework", "replan"):
                with self.subTest(priority=priority, op=op):
                    if priority in ("HIGH", "URGENT"):
                        self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
                    else:
                        with self.assertRaisesRegex(ActionError, "Budget hold"):
                            self.daemon.budget_gate(op, "samvision", ticket, "agent:x")
        normal, _ = self.tickets.create("samvision", "Normal", priority="HIGH")
        needs_jay, _ = self.tickets.create("samvision", "Needs Jay", priority="HIGH", needs_jay=True)
        secure, _ = self.tickets.create("samvision", "Security", type="SECURITY")
        risky, _ = self.tickets.create("samvision", "Risky", priority="HIGH", description="Work")
        self.daemon.task_work_op(risky["key"], "intake", {"size": "risky", "criteria": ["Works"]})
        for ticket in (needs_jay, secure, risky):
            self.daemon.budget_gate("role", "samvision", ticket, "agent:x", model="opus-4")
        for model in ("fable-5", "opus-4"):
            with self.assertRaisesRegex(ActionError, "Budget hold"):
                self.daemon.budget_gate("role", "samvision", normal, "agent:x", model=model)

    def test_refused_start_and_priority_edits_have_no_side_effects(self):
        self.budget(100)
        ticket, _ = self.tickets.create("samvision", "Existing", description="Work", priority="LOW")
        actor = "agent:coordinator"
        with mock.patch.object(self.daemon, "_meter_report") as meter:
            with self.assertRaisesRegex(ActionError, "Budget hold"):
                self.daemon.task_work_op(ticket["key"], "start", {"usage": {}}, actor)
        meter.assert_not_called()
        for op in ("intake", "criteria"):
            with self.assertRaisesRegex(ActionError, "Budget hold"):
                self.daemon.task_work_op(ticket["key"], op, {"priority": "HIGH"}, actor)
        self.assertEqual(self.tickets.get(ticket["key"])["priority"], "LOW")
        self.daemon.task_work_op(ticket["key"], "criteria", {"priority": "HIGH"})

    def test_release_route_authorization_validation_replacement_and_expiry(self):
        self.budget(85)
        state = self.daemon.budget_week_state()
        dev = self.dev()
        route = "/api/budgets/release"
        body = {"scope": "app", "key": "samvision", "week": state["weekKey"], "usd": 1}
        self.assertEqual(self.post(route, body).status_code, 403)
        self.assertEqual(self.post(route, body, dict(dev, **{"x-ccd-actor": "agent:x"})).status_code, 403)
        for fields in ({"usd": "NaN"}, {"tokens": True}, {"week": "2020-01-01"}):
            self.assertEqual(self.post(route, dict(body, **fields), dev).status_code, 400)
        self.assertEqual(self.post(route, dict(body, key="gyst"), dev).status_code, 409)
        self.assertEqual(self.post(route, body, dev).status_code, 200)
        self.assertEqual(self.post(route, dict(body, usd=100), dev).status_code, 200)
        lines = {line["key"]: line for line in self.daemon.budget_week_state()["lines"]}
        self.assertEqual(lines["samvision"]["release"]["usd"], "100.00")
        self.assertEqual(self.daemon.budget_level("samvision"), 80)
        following = self.daemon.budget_week_state(state["weekEnd"] + 1)
        self.assertTrue(all(line["release"] is None for line in following["lines"]))

    def test_presses_ask_before_sending_and_copy_does_not(self):
        self.budget(40)
        dev = self.dev()
        for path in ("check", "night-shift", "ui-test"):
            route = f"/api/tasks/{path}"
            with self.subTest(path=route), mock.patch.object(self.daemon, "_to_coordinator", return_value="lead") as send:
                body = {"project": "samvision"}
                r = self.post(route, body, dev)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertTrue(r.json()["needsApproval"])
                self.assertIn("night-shift reminders stay off", r.json()["error"])
                self.assertEqual(self.post(route, dict(body, copy=True), dev).status_code, 200)
                send.assert_not_awaited()
                self.assertEqual(self.post(route, dict(body, overBudgetOk=True), dev).status_code, 200)
                send.assert_awaited_once()
        body = {"project": "samvision", "taskId": "SV-056", "verb": "plan"}
        route = "/api/action/dispatch"
        self.assertTrue(self.post(route, body).json()["needsApproval"])
        r = self.post(route, dict(body, overBudgetOk=True), dict(JSON, **{"x-ccd-actor": "agent:x"}))
        self.assertIn("Budget hold", r.json()["error"])
        self.assertEqual(self.post(route, dict(body, overBudgetOk=True)).status_code, 200)
        events = [e for e in self.store.since(0) if e["kind"] == "budget.over_budget_press"]
        self.assertEqual(len(events), 4)

    def test_result_steps_do_not_read_the_hold(self):
        ticket, _ = self.tickets.create("samvision", "Existing")
        with mock.patch.object(self.daemon, "budget_lines", side_effect=AssertionError("unexpected read")):
            self.daemon.task_work_op(ticket["key"], "finding", {"finding": {"summary": "Recorded"}}, "agent:reviewer")
            self.daemon.task_work_op(ticket["key"], "criteria", {"due": "2026-12-31"}, "agent:coordinator")

    def test_confirmed_night_shift_starts_and_skips_reminders_until_the_hold_lifts(self):
        self.budget(40)
        with tempfile.TemporaryDirectory() as root:
            night = nightshift.NightShift(root)
            self.daemon.night = night
            r = self.post("/api/tasks/night-shift", {"project": "samvision", "overBudgetOk": True}, self.dev())
            self.assertEqual(r.status_code, 200, r.text)
            prompts = [params for method, params in self.fake.calls if method == "agent.prompt"]
            self.assertEqual(len(prompts), 1)
            self.fake.tails["wE:p2"] = "╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + "─" * 20 + "╯"
            for error in (OSError("budget unavailable"), None):
                night.state["samvision"]["idleSince"] = time.time() - 3600
                with mock.patch("ccd.budgets.week_report", side_effect=error,
                                wraps=budgets.week_report):
                    self.client.portal.call(self.daemon.night_tick)
                self.assertEqual(night.get("samvision")["nudges"], 0)
                self.assertEqual([params for method, params in self.fake.calls if method == "agent.prompt"], prompts)
            self.assertTrue(night.active("samvision"))
            self.daemon.night = None
