"""Browser Claude terminal: a PTY running the shared helper `scripts/cc-terminal claude <PREFIX>`,
which attaches (`herdr agent attach <pane>`) to the EXISTING coordinator. Never a Claude process.

A fake `herdr` on PATH stands in for the real one: `agent list` returns coordinators, `agent attach`
echoes what it was given and then mirrors input, and a separate long-running process plays the
coordinator so the tests can prove closing/killing the attach side never signals it.

What a fake cannot prove is herdr's own behaviour: that a killed or hung-up `herdr agent attach`
leaves the real pane running. That was verified against herdr 0.9.3 in an isolated lab session
(docs/adr/0005-native-windows-terminals.md, addendum) and on jay-server with the live gauzemate
coordinator (process count and session ids unchanged).
"""
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from ccd import pty as pty_mod
from ccd import registry

SERVER_DIR = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
# Filled per test by setUp: a temporary folder for every registered project (CC-131). GitHub's runner
# has none of the real checkouts, so the test used to be skipped there and CI never ran it.
ROOTS = {}

# Loaded in the helper child through PYTHONPATH: it swaps the registry roots for the temporary ones
# before scripts/cc-terminal imports ccd.registry, without touching any production file.
SITECUSTOMIZE = textwrap.dedent('''\
    import json, os, sys
    sys.path.insert(0, os.environ["CC_TEST_SERVER_DIR"])
    from ccd import registry
    for k, r in json.loads(os.environ["CC_TEST_ROOTS"]).items():
        registry.PROJECTS[k]["root"] = r
''')

FAKE_HERDR = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    agents = json.loads(os.environ["FAKE_AGENTS"])
    if sys.argv[1:3] == ["agent", "list"]:
        print(json.dumps({"result": {"agents": agents}}))
    elif sys.argv[1:3] == ["agent", "attach"]:
        print("ATTACHED " + sys.argv[3], flush=True)
        for line in sys.stdin:
            print("CLAUDE-GOT " + line.strip(), flush=True)
    else:
        print("unexpected " + " ".join(sys.argv[1:]), flush=True)
        sys.exit(9)
''')


def agent(pane, title, root, session):
    return {"agent": "claude", "pane_id": pane, "terminal_title_stripped": title, "cwd": root,
            "agent_session": {"value": session}}


class ClaudeAttachPty(unittest.TestCase):
    def setUp(self):
        from ccd import coordid
        coordid.BINDINGS.unlink(missing_ok=True)     # the test state dir, never the live one
        self.tmp = tempfile.mkdtemp(prefix="claudepty-")
        ROOTS.clear()
        self._orig_roots = {}
        for k, p in registry.PROJECTS.items():
            self._orig_roots[k] = p["root"]
            ROOTS[k] = os.path.join(os.path.realpath(self.tmp), "roots", k)
            os.makedirs(ROOTS[k])
            p["root"] = ROOTS[k]
        self.shim = os.path.join(self.tmp, "shim")
        os.makedirs(self.shim)
        with open(os.path.join(self.shim, "sitecustomize.py"), "w") as f:
            f.write(SITECUSTOMIZE)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "herdr"), "w") as f:
            f.write(FAKE_HERDR)
        os.chmod(os.path.join(self.bin, "herdr"), 0o755)
        # The "coordinator": a process the attach side must never touch.
        self.coordinator = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.agents = [agent("wE:p2", "samvision", ROOTS["samvision"], "sess-sv"),
                       agent("wE:p4", "gauzemate", ROOTS["gauzemate"], "sess-gz")]

    def tearDown(self):
        for k, r in self._orig_roots.items():
            registry.PROJECTS[k]["root"] = r
        self.coordinator.kill()
        self.coordinator.wait()
        shutil.rmtree(self.tmp)

    def manager(self, agents=None):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_AGENTS": json.dumps(self.agents if agents is None else agents),
               "CCD_STATE_DIR": os.environ["CCD_STATE_DIR"]}
        m = pty_mod.PtyManager(env=env, shell="/bin/sh")
        # FAKE_AGENTS must reach the helper: _child_env keeps only a fixed list, so extend it here.
        orig = m._child_env
        m._child_env = lambda cwd: {**orig(cwd), "FAKE_AGENTS": env["FAKE_AGENTS"],
                                    "PYTHONPATH": self.shim, "CC_TEST_SERVER_DIR": SERVER_DIR,
                                    "CC_TEST_ROOTS": json.dumps(ROOTS)}
        return m

    async def read_until(self, client, needle, seconds=6):
        out = b""
        deadline = time.monotonic() + seconds
        while needle not in out and time.monotonic() < deadline:
            try:
                chunk = await asyncio.wait_for(client.queue.get(), 0.5)
            except asyncio.TimeoutError:
                continue
            if chunk is None:
                break
            out += chunk
        return out

    def test_sv_and_gz_attach_to_their_existing_coordinators(self):
        async def run():
            m = self.manager()
            for name, pane in (("claude:SV", b"wE:p2"), ("claude:GZ", b"wE:p4")):
                s, created = await m.open(name)
                self.assertTrue(created)
                self.assertEqual(s.cwd, ROOTS["samvision" if name.endswith("SV") else "gauzemate"])
                c, _ = m.attach(s)
                out = await self.read_until(c, b"ATTACHED")
                self.assertIn(b"ATTACHED " + pane, out)
            await m.close_all()
        asyncio.run(run())

    def test_input_reaches_the_attached_terminal_and_resize_works(self):
        async def run():
            m = self.manager()
            s, _ = await m.open("claude:SV", 100, 30)
            c, _ = m.attach(s)
            await self.read_until(c, b"ATTACHED")
            m.resize(s, 132, 40)
            m.write(s, b"Reply exactly: CANARY\n")
            out = await self.read_until(c, b"CLAUDE-GOT")
            self.assertIn(b"CLAUDE-GOT Reply exactly: CANARY", out)
            await m.close_all()
        asyncio.run(run())

    def test_disconnect_reconnect_and_close_never_touch_the_coordinator(self):
        async def run():
            m = self.manager()
            s, _ = await m.open("claude:SV")
            c, _ = m.attach(s)
            await self.read_until(c, b"ATTACHED")
            m.detach(s, c)                                  # browser closed
            await asyncio.sleep(0.3)
            self.assertIn("claude:SV", m.sessions)          # the attach client is still there
            c2, replay = m.attach(s)                        # browser came back
            self.assertIn(b"ATTACHED wE:p2", replay)
            self.assertIs((await m.open("claude:SV"))[0], s)  # one attach client per project, shared
            await m.close("claude:SV")                      # CLOSE CLAUDE TERMINAL
            self.assertNotIn("claude:SV", m.sessions)
            self.assertIsNone(self.coordinator.poll())      # Claude itself untouched
            os.kill(self.coordinator.pid, 0)
        asyncio.run(run())

    def test_no_coordinator_or_ambiguous_refuses_and_starts_nothing(self):
        async def run():
            for agents, needle in (([], b"no Claude is running"),
                                   (self.agents + [agent("wF:p1", "samvision", ROOTS["samvision"], "sess-x")], b"choose one")):
                m = self.manager(agents)
                s, _ = await m.open("claude:SV")
                c, _ = m.attach(s)
                out = await self.read_until(c, needle)
                self.assertIn(needle, out)
                self.assertNotIn(b"ATTACHED", out)
                await m.close_all()
            m = self.manager()
            s, _ = await m.open("claude:MFE")                # MFE has no coordinator
            c, _ = m.attach(s)
            self.assertIn(b"no Claude is running in " + ROOTS["mfe"].encode(), await self.read_until(c, b"no Claude"))
            await m.close_all()
        asyncio.run(run())

    def test_the_browser_cannot_name_a_pane_command_or_path(self):
        for bad in ("claude:wE:p2", "claude:sv", "claude:XX", "claude:../x", "claude:SV;id", "claude:SV claude",
                    "claude:", "claude", "herdr agent attach wE:p2", "claude:GM"):
            with self.assertRaises(pty_mod.PtyError, msg=bad):
                pty_mod.session_cwd(bad)

    def test_the_spawned_command_is_the_shared_helper_and_nothing_else(self):
        m = pty_mod.PtyManager(shell="/bin/sh")
        exe, argv = m.exec_plan("claude:SV")
        self.assertEqual(exe, sys.executable)
        self.assertEqual(argv[1:], [m.cc_terminal, "claude", "SV"])
        self.assertTrue(m.cc_terminal.endswith(os.path.join("scripts", "cc-terminal")))
        self.assertTrue(os.access(m.cc_terminal, os.X_OK))
        exe, argv = m.exec_plan("claude:GZ", unit="cc-pty-claude-GZ-abc123")
        self.assertTrue(exe.endswith("systemd-run"))
        self.assertEqual(argv[:6], ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit=cc-pty-claude-GZ-abc123"])
        self.assertEqual(argv[argv.index("--") + 1:], [sys.executable, m.cc_terminal, "claude", "GZ"])
        self.assertEqual(m.exec_plan("repo:SV")[1], ["sh", "-l"])

    def test_a_refusal_exits_at_once_instead_of_waiting_for_enter(self):
        async def run():
            m = self.manager([])
            s, _ = await m.open("claude:SV")
            c, _ = m.attach(s)
            out = await self.read_until(c, b"no Claude is running")
            self.assertIn(b"no Claude is running", out)
            deadline = time.monotonic() + 5
            while "claude:SV" in m.sessions and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            self.assertNotIn("claude:SV", m.sessions)   # ended by itself: a later Open starts fresh
        asyncio.run(run())

class ClaudeWriterSlot(ClaudeAttachPty):
    def _writer_slot_once(self):
        # CI runs unittest without -v; this line proves in its log that the test ran, not skipped.
        print("claude-pty writer-slot ran", file=sys.stderr, flush=True)
        async def run():
            m = self.manager()
            m.claude_grace = 0.5
            s, _ = await m.open("claude:SV")
            try:
                c, _ = m.attach(s)
                self.assertIn(b"ATTACHED", await self.read_until(c, b"ATTACHED"))
                m.detach(s, c)
                await asyncio.sleep(0.2)
                self.assertIs(m.sessions.get("claude:SV"), s)
                c2, _ = m.attach(s)              # came back within the grace: same attach
                m.detach(s, c2)
                # CC-131: the grace timer schedules close, which still has to reap the child.
                deadline = time.monotonic() + 5
                while "claude:SV" in m.sessions and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertNotIn("claude:SV", m.sessions,
                                 f"closing={s.closing!r}, clients={len(s.clients)}")
                self.assertIsNone(self.coordinator.poll())
                # repo shells are not released early
                r, _ = await m.open("repo:SV")
                rc, _ = m.attach(r)
                m.detach(r, rc)
                await asyncio.sleep(1.0)
                self.assertIn("repo:SV", m.sessions)
            finally:
                # close_all returns early for a close already in progress (CC-131).
                await m.close_all()
                deadline = time.monotonic() + 5
                while s.closing and not s.ended and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
        asyncio.run(run())

    # PROOF-ONLY (CC-131): repeats the unchanged test above 50 times; removed in the next commit.
    def test_proof_writer_slot_x50(self):
        for i in range(1, 51):
            self._writer_slot_once()
            print(f"writer-slot run {i}/50 ok", file=sys.stderr, flush=True)
