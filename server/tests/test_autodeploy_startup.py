"""CC-128 review: the daemon's startup wiring of the auto-deploy policy. Fixture paths and a fake git only; the real
journal, launch context and git are never read (the flag stays off outside the real ccd)."""
import asyncio
import os
import tempfile

from ccd import security

from .test_api import ApiBase, NoLiveData

HEAD = "c" * 40
DEV = "d" * 43


class StartupWiring(NoLiveData, ApiBase):
    def equip(self, daemon):
        daemon.dev_gate = security.DeveloperGate(DEV)

    def setUp(self):
        super().setUp()
        self.d = self.enterContext(tempfile.TemporaryDirectory())
        self.daemon.autodeploy_paths = {
            "git": lambda args: HEAD, "journal": os.path.join(self.d, "releases.jsonl"),
            "context": os.path.join(self.d, "launch-context.json"), "web": os.path.join(self.d, "web-current"),
            "ci": lambda sha: (True, "green", 1, 1)}
        self.daemon._autodeploy_obj = None
        # stop() awaits these on the server's loop; ours live on a throw-away loop, so they are kept apart.
        self.real_loops = self.daemon._loops

    def run_start(self):
        async def go():
            self.daemon._loops = []
            commit = self.daemon._autodeploy_commit()
            self.daemon._autodeploy_start(commit, (None, None))
            names = [t.get_name() for t in self.daemon._loops]
            for t in self.daemon._loops:
                t.cancel()
            return commit, names
        try:
            return asyncio.run(go())
        finally:
            self.daemon._loops = self.real_loops

    def test_a_test_daemon_never_starts_the_policy(self):
        # autodeploy_at_start is False unless __main__ sets it: tests and previews never touch deploy data.
        self.daemon.autodeploy_paths = {}
        commit, names = self.run_start()
        self.assertIsNone(commit)
        self.assertEqual(names, [])
        self.assertIsNone(self.daemon._autodeploy_obj)

    def test_the_real_ccd_wires_the_signer_the_authority_and_the_one_decision_task(self):
        self.daemon.autodeploy_at_start = True
        ad = self.daemon._autodeploy()
        self.assertEqual(ad.switch.signer, self.daemon.dev_gate.sign)
        self.assertEqual(self.daemon.pipeline.auto_authority, ad.switch.read)
        ad.switch.turn(True)
        commit, names = self.run_start()
        self.assertEqual(commit, HEAD)
        self.assertEqual(names, ["autodeploy_task"])
        self.assertTrue(ad.auth["on"])
        self.assertEqual(ad.commit, HEAD)

    def test_off_schedules_nothing_and_an_invalid_record_schedules_the_alert_task(self):
        self.daemon.autodeploy_at_start = True
        self.assertEqual(self.run_start()[1], [])
        self.daemon.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path="/x", status=200,
                                 summary="stray")
        self.daemon._autodeploy_obj = None
        _commit, names = self.run_start()
        self.assertEqual(names, ["autodeploy_task"])
        self.assertIsNotNone(self.daemon._autodeploy_obj.auth["invalid"])

    def test_no_developer_gate_means_no_signer_and_the_switch_reads_off(self):
        self.daemon.dev_gate = None
        self.daemon._autodeploy_obj = None
        ad = self.daemon._autodeploy()
        self.assertIsNone(ad.switch.signer)
        self.assertFalse(ad.switch.read()["on"])
