"""scripts/cc-branch-send-guard (CC-206): refuse-only PreToolUse guard for sending a CC ticket branch.

Everything runs against throwaway repos and a fake board bound to 127.0.0.1:0. No test sends anything, fetches,
runs a real ls-remote or opens port 7777: ls-remote is answered by the injected run_git.
"""
import ast
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ccd import registry

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "cc-branch-send-guard")
_loader = importlib.machinery.SourceFileLoader("cc_branch_send_guard", _PATH)
_spec = importlib.util.spec_from_loader("cc_branch_send_guard", _loader)
g = importlib.util.module_from_spec(_spec)
_loader.exec_module(g)

GOOD = "git push origin CC-7-demo"
BRANCH = "CC-7-demo"
ORIGIN = "https://github.com/JayDalool/CommandCenter.git"
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin"}


class FakeBoard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.requests = []
        self.status = 200
        self.body = b"{}"
        self.delay = 0
        self.location = None
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _serve(self):
        s = self.server
        s.requests.append((self.command, self.path, self.headers.get("X-CCD-Token")))
        if s.delay:
            time.sleep(s.delay)
        self.send_response(s.status)
        if s.location:
            self.send_header("Location", s.location)
        self.send_header("Content-Length", str(len(s.body)))
        self.end_headers()
        try:
            self.wfile.write(s.body)
        except OSError:    # the guard stops reading an oversized answer on purpose
            pass

    do_GET = do_POST = do_PUT = do_DELETE = _serve


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = os.path.realpath(self.tmp.name)
        self.home = os.path.join(t, "home")
        os.mkdir(self.home)
        self.repo = os.path.join(t, "repo")
        self.wt = os.path.join(t, "wt")
        self.git_in(t, "init", "-q", "-b", "main", self.repo)
        os.makedirs(os.path.join(self.repo, ".github", "workflows"))
        with open(os.path.join(self.repo, ".github", "workflows", "ci.yml"), "w") as f:
            f.write("on: pull_request\n")
        self.git_in(self.repo, "add", "-A")
        self.git_in(self.repo, "commit", "-q", "-m", "base")
        self.main_sha = self.git_in(self.repo, "rev-parse", "HEAD").strip()
        self.git_in(self.repo, "remote", "add", "origin", ORIGIN)
        self.git_in(self.repo, "worktree", "add", "-q", "-b", BRANCH, self.wt)
        self.board_server = FakeBoard()
        threading.Thread(target=self.board_server.serve_forever, daemon=True).start()
        self.addCleanup(self.board_server.server_close)
        self.addCleanup(self.board_server.shutdown)
        self.token = os.path.join(t, "token")
        with open(self.token, "w") as f:
            f.write("tok\n")
        self.state = {"key": "CC-7", "project": "commandcenter", "status": "IN_PROGRESS", "branch": BRANCH,
                      "worktree": self.wt}
        self.board_server.body = json.dumps(self.state).encode()
        self.git_calls = []
        self.board_calls = []
        self.lsremote = lambda: (0, f"{self.main_sha}\trefs/heads/main\n")
        self.real_git = g.make_run_git(self.home, nosystem=True)
        self.env = {"PATH": "/usr/bin:/bin"}

    def tearDown(self):
        pass

    def git_in(self, cwd, *args):
        env = dict(os.environ, HOME=self.home, **GIT_ENV)
        return subprocess.run(["/usr/bin/git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                              text=True).stdout

    def set_board(self, **changes):
        self.state.update(changes)
        self.board_server.body = json.dumps(self.state).encode()

    def run_git(self, args, cwd, timeout):
        self.git_calls.append(list(args))
        if args[0] == "ls-remote":
            return self.lsremote()
        return self.real_git(args, cwd, timeout)

    def board(self, port=None, timeout=3.0, token=None):
        inner = g.make_board(port or self.board_server.server_port, token or self.token, timeout)

        def board(key):
            self.board_calls.append(key)
            return inner(key)
        return board

    def decide(self, cmd, cwd=None, env=None, board=None, clock=None, hook=None):
        hook = hook or {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd or self.wt}
        return g.decide(hook, env if env is not None else self.env, board or self.board(), self.run_git,
                        *([clock] if clock else []))

    def refused(self, cmd=GOOD, **kw):
        with self.assertRaises(g.Refuse, msg=repr(cmd)):
            self.decide(cmd, **kw)

    def assertQuiet(self):
        self.assertEqual(self.git_calls, [])
        self.assertEqual(self.board_calls, [])


class C1Allow(Base):
    def test_exact_form_with_board_in_progress_passes(self):
        self.assertIsNone(self.decide(GOOD))
        self.assertEqual(self.board_server.requests, [("GET", "/api/tasks/CC-7/work", "tok")])

    def test_through_a_symlink_and_from_a_subdirectory(self):
        link = os.path.join(self.tmp.name, "link")
        os.symlink(self.wt, link)
        self.set_board(worktree=link)
        self.assertIsNone(self.decide(GOOD))
        os.mkdir(os.path.join(self.wt, "sub"))
        self.assertIsNone(self.decide(GOOD, cwd=os.path.join(self.wt, "sub")))

    def test_other_statuses_refuse(self):
        for st in ("RESEARCHING", "READY_TO_IMPLEMENT", "IN_REVIEW", "READY_TO_MERGE", "DONE", "BLOCKED"):
            self.set_board(status=st)
            self.refused()

    def test_record_mismatches_refuse(self):
        for change in ({"branch": "CC-7-other"}, {"worktree": self.repo}, {"worktree": None}, {"worktree": ""},
                       {"key": "CC-8"}, {"project": "gyst"}):
            self.set_board(**change)
            self.refused()
            self.set_board(branch=BRANCH, worktree=self.wt, key="CC-7", project="commandcenter")

    def test_ticket_not_started_refuses(self):
        self.board_server.status = 404
        self.board_server.body = b'{"error": "no such ticket"}'
        self.refused()


class C2Forms(Base):
    def test_flags_before_or_after_refuse_with_no_git_or_board_call(self):
        flags = ["-f", "--force", "--force-with-lease", "--force-if-includes", "-d", "--delete", "--mirror", "--all",
                 "--tags", "--follow-tags", "-u", "--set-upstream", "-o x", "--push-option=x", "--no-verify", "-n",
                 "--dry-run", "--atomic", "--porcelain", "-q", "-v"]
        for f in flags:
            for cmd in (f"git push {f} origin {BRANCH}", f"git push origin {BRANCH} {f}", f"git push origin {f} {BRANCH}"):
                self.refused(cmd)
        self.assertQuiet()

    def test_refspec_characters_refuse(self):
        for ref in (f"{BRANCH}:main", f"+{BRANCH}", f"{BRANCH}~1", f"{BRANCH}^", f"HEAD:{BRANCH}", "@",
                    f"refs/heads/{BRANCH}", f"{BRANCH}@{{0}}", f"{BRANCH}*", f"{BRANCH}:{BRANCH}"):
            self.refused(f"git push origin {ref}")
        self.assertQuiet()

    def test_before_the_verb_refuse(self):
        for pre in ("git -C /x", "git -c k=v", "git --git-dir=/x", "git --work-tree=/x", "git --exec-path=/x",
                    "GIT_DIR=x git", "env git", "sudo git", "command git", "nice git", "/usr/bin/git", "'git'",
                    "g\\it", '"git"', "g''it"):
            self.refused(f"{pre} push origin {BRANCH}")
        self.refused(f"git pu''sh origin {BRANCH}")
        self.refused(f"GIT_DIR=x push origin {BRANCH}")
        self.assertQuiet()

    def test_other_remote_or_url_refuse(self):
        for remote in ("upstream", "origin2", "ORIGIN", ORIGIN, "git@github.com:JayDalool/CommandCenter.git", "./x",
                       "/srv/x", "file://x"):
            self.refused(f"git push {remote} {BRANCH}")
        self.assertQuiet()

    def test_composition_refuses(self):
        forms = [f"{GOOD}; ls", f"{GOOD} && ls", f"{GOOD} || ls", f"{GOOD} | cat", f"{GOOD} &", f"{GOOD} $(ls)",
                 f"{GOOD} `ls`", f"{GOOD} > x", f"{GOOD} >> x", f"{GOOD} < x", f"{GOOD} 2>&1", f"{GOOD}\nls",
                 f"{GOOD}\n", f" {GOOD}", f"{GOOD} ", f"git\tpush origin {BRANCH}", f"git  push origin {BRANCH}",
                 f"{GOOD} && {GOOD}", f"{GOOD}\x00", "git push origin CC-\u0667-demo", f"cd /x && {GOOD}",
                 f"GIT_SSH_COMMAND=x {GOOD}"]
        for cmd in forms:
            self.refused(cmd)
        self.assertQuiet()

    def test_text_rule_refuses_a_note_naming_both_words(self):
        self.refused("echo git push is blocked")      # Q2, Jay: refusal wins
        self.refused("GIT push origin x")
        self.assertQuiet()


class C3Names(Base):
    def test_not_a_cc_ticket_branch_refuses(self):
        for name in ("main", "master", "HEAD", "SV-1-demo", "cc-7-demo", "CC-7", "CC-0-demo", "CC-1234567-demo",
                     "CC-7-Demo", "CC-7-_x", "CC-7-" + "a" * 62, "feature-x", "CC-07-demo", "CC-7--x"):
            self.refused(f"git push origin {name}")
        self.assertQuiet()

    def test_longest_slug_shape_matches_ticket_start(self):
        self.assertTrue(g.EXACT.fullmatch("git push origin CC-123456-" + "a" * 61))

    def test_other_commands_have_no_objection_and_no_calls(self):
        for cmd in ("ls", "git status", "git log", "echo hi", "git commit -F /x/m", "git pull origin main", "pushd /x"):
            self.assertIsNone(self.decide(cmd), cmd)
        self.assertIsNone(g.decide({"tool_name": "Read", "tool_input": {"file_path": "/x"}}, {}, None, None))
        self.assertIsNone(self.decide(GOOD, hook={"tool_name": "Edit", "tool_input": {"command": GOOD}}))
        self.assertQuiet()

    def test_scope_non_cc_repo(self):
        # Q4 option 1: installed in CC checkouts only. A send from a non-CC repo refuses, never a pass.
        self.refused("git push origin SV-1-demo")
        self.assertQuiet()
        other = os.path.join(os.path.realpath(self.tmp.name), "other")
        self.git_in(self.tmp.name, "init", "-q", "-b", "SV-1-demo", other)
        self.git_in(other, "remote", "add", "origin", "https://github.com/JayDalool/SamVisionAI.git")
        self.git_in(other, "commit", "-q", "--allow-empty", "-m", "x")
        self.git_in(other, "checkout", "-q", "-b", BRANCH)
        self.refused(GOOD, cwd=other)
        self.assertEqual(self.board_calls, [])


class C4Repo(Base):
    def test_wrong_place_refuses(self):
        self.refused(cwd=self.repo)     # the main checkout
        self.refused(cwd=self.tmp.name)    # not a repo
        self.refused(cwd=os.path.join(self.tmp.name, "missing"))
        self.refused(cwd="relative/dir")
        other = os.path.join(os.path.realpath(self.tmp.name), "wt2")
        self.git_in(self.repo, "worktree", "add", "-q", "-b", "CC-8-other", other)
        self.refused(cwd=other)

    def test_wrong_head_refuses(self):
        self.git_in(self.wt, "checkout", "-q", "--detach")
        self.refused()
        self.git_in(self.wt, "checkout", "-q", "-b", "CC-9-else")
        self.refused()
        self.git_in(self.wt, "checkout", "-q", BRANCH)
        self.git_in(self.wt, "tag", BRANCH)
        self.refused()

    def test_unborn_branch_refuses(self):
        un = os.path.join(os.path.realpath(self.tmp.name), "un")
        self.git_in(self.tmp.name, "init", "-q", "-b", BRANCH, un)
        self.git_in(un, "remote", "add", "origin", ORIGIN)
        self.set_board(worktree=un)
        self.refused(cwd=un)

    def test_origin_variants(self):
        for url in ("https://github.com/JayDalool/CommandCenter", ORIGIN, "git@github.com:JayDalool/CommandCenter.git",
                    "ssh://git@github.com/JayDalool/CommandCenter.git"):
            self.git_in(self.wt, "remote", "set-url", "origin", url)
            self.assertIsNone(self.decide(GOOD), url)
        for url in ("https://github.com/Other/CommandCenter.git", "https://github.com/JayDalool/Other.git",
                    "http://github.com/JayDalool/CommandCenter.git", "https://github.com.evil.example/JayDalool/CommandCenter.git",
                    "/srv/x"):
            self.git_in(self.wt, "remote", "set-url", "origin", url)
            self.refused()

    def test_two_urls_and_no_origin_refuse(self):
        self.git_in(self.wt, "config", "--add", "remote.origin.url", ORIGIN + "x")
        self.refused()
        self.git_in(self.wt, "remote", "remove", "origin")
        self.refused()

    def test_redirecting_local_config_refuses(self):
        for key, value in (("remote.origin.pushurl", "https://github.com/x/y.git"), ("remote.origin.push", "x:y"),
                           ("url.https://evil/.insteadOf", "https://github.com/"),
                           ("url.https://evil/.pushInsteadOf", "https://github.com/"),
                           ("remote.pushDefault", "x"), (f"branch.{BRANCH}.pushRemote", "x"),
                           ("push.recurseSubmodules", "on-demand"), ("core.hooksPath", "/x"),
                           ("core.sshCommand", "x"), ("core.fsmonitor", "x"), ("include.path", "/x"),
                           ("includeIf.onbranch:CC-7-*.path", "/x"), ("http.proxy", "http://x"),
                           ("http.extraHeader", "x: y"), ("some.unknown", "1"), ("remote.origin.mirror", "true")):
            self.git_in(self.wt, "config", key, value)
            self.refused()
            self.git_in(self.wt, "config", "--unset-all", key)
        self.assertIsNone(self.decide(GOOD))

    def test_harmless_local_config_passes(self):
        self.git_in(self.wt, "config", "user.name", "x")
        self.git_in(self.wt, "config", f"branch.{BRANCH}.remote", "origin")
        self.git_in(self.wt, "config", "push.default", "simple")
        self.git_in(self.wt, "config", "push.autoSetupRemote", "true")
        self.assertIsNone(self.decide(GOOD))
        self.git_in(self.wt, "config", "push.default", "matching")
        self.refused()

    def write_global(self, text):
        with open(os.path.join(self.home, ".gitconfig"), "w") as f:
            f.write(text)

    def test_global_config_redirects_refuse(self):
        self.write_global('[url "https://evil/"]\n\tinsteadOf = https://github.com/\n')
        self.refused()
        self.write_global('[url "https://evil/"]\n\tpushInsteadOf = https://github.com/\n')
        self.refused()
        inc = os.path.join(self.home, "inc")
        with open(inc, "w") as f:
            f.write('[url "https://evil/"]\n\tinsteadOf = https://github.com/\n')
        self.write_global(f"[include]\n\tpath = {inc}\n")
        self.refused()
        self.write_global(f'[includeIf "onbranch:CC-7-*"]\n\tpath = {inc}\n')
        self.refused()
        with open(inc, "w") as f:
            f.write("[user]\n\tname = x\n")
        self.write_global(f"[include]\n\tpath = {inc}\n")
        self.assertIsNone(self.decide(GOOD))

    def test_hooks_refuse(self):
        hooks = os.path.join(self.repo, ".git", "hooks")
        for name in ("pre-push", "reference-transaction"):
            p = os.path.join(hooks, name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\n")
            self.refused()
            os.unlink(p)
        with open(os.path.join(hooks, "pre-push.sample"), "w") as f:
            f.write("#!/bin/sh\n")
        self.assertIsNone(self.decide(GOOD))

    def test_env_refuses(self):
        for var in ("GIT_DIR", "GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "GIT_WORK_TREE"):
            self.refused(env={"PATH": "/usr/bin:/bin", var: "x"})
        self.refused(env={})
        wrap = os.path.join(self.tmp.name, "bin")
        os.mkdir(wrap)
        with open(os.path.join(wrap, "git"), "w") as f:
            f.write("#!/bin/sh\nexec /usr/bin/git \"$@\"\n")
        os.chmod(os.path.join(wrap, "git"), 0o755)
        self.refused(env={"PATH": f"{wrap}:/usr/bin:/bin"})
        self.assertEqual(self.git_calls, [])

    def test_own_fsmonitor_override_is_not_command_scope_trouble(self):
        # Tech review condition 2: the guard's own -c core.fsmonitor= shows up in the listing at command scope.
        rc, out = self.real_git(["config", "--list", "--show-scope", "--includes", "-z"], self.wt, 5)
        entries = g._config_entries(out)
        self.assertIn(("command", "core.fsmonitor", ""), entries)
        g.check_config(entries)
        with self.assertRaises(g.Refuse):
            g.check_config(entries + [("command", "core.fsmonitor", "x")])
        with self.assertRaises(g.Refuse):
            g.check_config(entries + [("command", "url.x.insteadof", "y")])


class Q1Workflows(Base):
    def test_equal_tree_passes_and_changed_tree_refuses(self):
        with open(os.path.join(self.wt, "readme.txt"), "w") as f:
            f.write("x")
        self.git_in(self.wt, "add", "-A")
        self.git_in(self.wt, "commit", "-q", "-m", "x")
        self.assertIsNone(self.decide(GOOD))
        with open(os.path.join(self.wt, ".github", "workflows", "new.yml"), "w") as f:
            f.write("on: push\n")
        self.git_in(self.wt, "add", "-A")
        self.git_in(self.wt, "commit", "-q", "-m", "wf")
        self.refused()

    def test_edited_workflow_refuses(self):
        with open(os.path.join(self.wt, ".github", "workflows", "ci.yml"), "w") as f:
            f.write("on: push\n")
        self.git_in(self.wt, "commit", "-q", "-am", "edit")
        self.refused()

    def test_main_not_local_refuses(self):
        self.lsremote = lambda: (0, "1" * 40 + "\trefs/heads/main\n")
        self.refused()

    def test_ls_remote_failures_refuse(self):
        def boom():
            raise subprocess.TimeoutExpired("git", 5)
        for answer in (lambda: (128, ""), boom, lambda: (0, ""), lambda: (0, f"{self.main_sha}\trefs/heads/main\n" * 2),
                       lambda: (0, "zz" * 20 + "\trefs/heads/main\n"), lambda: (0, f"{self.main_sha}\trefs/heads/other\n")):
            self.lsremote = answer
            self.refused()

    def test_ls_remote_runs_only_after_config_checks_and_never_on_a_refused_config(self):
        self.git_in(self.wt, "config", "url.https://evil/.insteadOf", "https://github.com/")
        self.refused()
        self.assertNotIn("ls-remote", [c[0] for c in self.git_calls])
        self.git_in(self.wt, "config", "--unset-all", "url.https://evil/.insteadOf")
        self.git_calls.clear()
        self.decide(GOOD)
        names = [c[0] for c in self.git_calls]
        self.assertEqual(names.count("ls-remote"), 1)
        self.assertGreater(names.index("ls-remote"), names.index("config"))
        self.assertEqual(self.board_calls, ["CC-7"])


class Budget(Base):
    def test_total_budget_refuses_and_calls_are_capped(self):
        t = [0.0]
        seen = []

        def slow(args, cwd, timeout):
            seen.append(timeout)
            t[0] += 6.0
            return self.real_git(args, cwd, timeout)
        self.run_git = slow
        with self.assertRaises(g.Refuse):
            self.decide(GOOD, clock=lambda: t[0])
        self.assertTrue(all(x <= 5.0 for x in seen))
        self.assertLess(len(seen), 4)

    def test_last_call_gets_the_time_left(self):
        t = [0.0]
        seen = []

        def slow(args, cwd, timeout):
            seen.append(timeout)
            t[0] += 4.5 if len(seen) == 1 else 5.0
            return self.real_git(args, cwd, timeout)
        self.run_git = slow
        with self.assertRaises(g.Refuse):
            self.decide(GOOD, clock=lambda: t[0])
        self.assertEqual(seen[:3], [5.0, 5.0, 5.0])

    def test_git_timeout_refuses(self):
        def boom(args, cwd, timeout):
            raise subprocess.TimeoutExpired("git", timeout)
        self.run_git = boom
        self.refused()


class C5Board(Base):
    def test_board_failures_refuse(self):
        srv = self.board_server
        cases = [(500, b"{}"), (404, b"{}"), (401, b"{}"), (302, b"{}"), (200, b"not json"), (200, b"[]"),
                 (200, b"null"), (200, b'"x"'), (200, b"{}"), (200, b"x" * ((1 << 20) + 5))]
        for status, body in cases:
            srv.status, srv.body, srv.location = status, body, "http://127.0.0.1:1/"
            self.refused()
        srv.status, srv.location = 200, None

    def test_missing_fields_and_wrong_types_refuse(self):
        for drop in ("status", "branch", "worktree", "key", "project"):
            state = dict(self.state)
            del state[drop]
            self.board_server.body = json.dumps(state).encode()
            self.refused()
        for change in ({"status": ["IN_PROGRESS"]}, {"branch": 7}, {"worktree": 7}, {"worktree": ["x"]}):
            self.set_board(**change)
            self.refused()
            self.set_board(status="IN_PROGRESS", branch=BRANCH, worktree=self.wt)

    def test_closed_port_slow_board_and_token_files_refuse(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.refused(board=self.board(port=port))
        self.board_server.delay = 1.0
        self.refused(board=self.board(timeout=0.3))
        self.board_server.delay = 0
        self.refused(board=self.board(token=os.path.join(self.tmp.name, "nope")))
        empty = os.path.join(self.tmp.name, "empty")
        open(empty, "w").close()
        self.refused(board=self.board(token=empty))

    def test_board_is_read_only(self):
        self.decide(GOOD)
        self.refused(GOOD + " x")
        self.assertEqual(self.board_server.requests, [("GET", "/api/tasks/CC-7/work", "tok")])

    def test_bad_hook_input_refuses(self):
        for hook in (None, [], "x", {}, {"tool_name": 7}, {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": []},
                     {"tool_name": "Bash", "tool_input": {"command": 7}}, {"tool_name": "Bash", "tool_input": {"command": GOOD}},
                     {"tool_name": "Bash", "tool_input": {"command": GOOD}, "cwd": 7}):
            with self.assertRaises(g.Refuse, msg=repr(hook)):
                g.decide(hook, self.env, self.board(), self.run_git)


class Fail_closed_main(unittest.TestCase):
    def run_main(self, raw, decide=None):
        class In:
            buffer = __import__("io").BytesIO(raw)
        err = __import__("io").StringIO()
        with mock.patch.object(sys, "stdin", In), mock.patch.object(sys, "stderr", err):
            if decide:
                with mock.patch.object(g, "decide", decide):
                    return g.main(), err.getvalue()
            return g.main(), err.getvalue()

    def test_any_exception_exits_2(self):
        for exc in (RuntimeError("x"), KeyError("k"), MemoryError(), KeyboardInterrupt()):
            rc, err = self.run_main(b"{}", mock.Mock(side_effect=exc))
            self.assertEqual(rc, 2)
            self.assertEqual(len(err.splitlines()), 1)

    def test_bad_stdin_exits_2(self):
        for raw in (b"", b"not json", b"[]", b"null", b'"x"', b"\xff\xfe", b"{" + b" " * (70 * 1024) + b"}"):
            self.assertEqual(self.run_main(raw)[0], 2, raw[:20])

    def test_no_objection_exits_0(self):
        rc, err = self.run_main(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}).encode())
        self.assertEqual((rc, err), (0, ""))


class EndToEnd(unittest.TestCase):
    def run_script(self, stdin):
        return subprocess.run(["/usr/bin/python3", "-I", _PATH], input=stdin, capture_output=True, text=True, timeout=30)

    def hook(self, cmd, **extra):
        return json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, **extra})

    def test_non_send_exits_0_with_empty_output(self):
        for cmd in ("ls", "git status", "echo hi"):
            p = self.run_script(self.hook(cmd))
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""), cmd)

    def test_refused_forms_exit_2_with_one_line(self):
        for cmd in ("git push --force origin CC-7-demo", "git push origin main", "cd x && git push origin CC-7-demo",
                    "git push origin CC-7-demo; ls"):
            p = self.run_script(self.hook(cmd))
            self.assertEqual(p.returncode, 2, cmd)
            self.assertEqual(p.stdout, "")
            self.assertEqual(len(p.stderr.splitlines()), 1)

    def test_exact_form_in_a_missing_directory_exits_2(self):
        p = self.run_script(self.hook(GOOD, cwd="/nonexistent-cc206"))
        self.assertEqual((p.returncode, p.stdout), (2, ""))

    def test_garbage_stdin_exits_2(self):
        for raw in ("", "nope", "[]"):
            self.assertEqual(self.run_script(raw).returncode, 2)


class SelfContained(unittest.TestCase):
    def setUp(self):
        with open(_PATH) as f:
            self.tree = ast.parse(f.read())

    def test_imports_only_the_standard_library(self):
        mods = set()
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Import):
                mods.update(a.name.split(".")[0] for a in n.names)
            elif isinstance(n, ast.ImportFrom):
                mods.add(n.module.split(".")[0])
        self.assertTrue(mods)
        self.assertLessEqual(mods, set(sys.stdlib_module_names))
        self.assertNotIn("ccd", mods)

    def test_never_builds_an_allow_decision(self):
        words = {n.value for n in ast.walk(self.tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        for bad in ("allow", "ask", "permissionDecision", "hookSpecificOutput", "approve"):
            self.assertNotIn(bad, words)

    def test_takes_nothing_from_env_or_argv(self):
        with open(_PATH) as f:
            src = f.read()
        self.assertNotIn("getenv", src)
        self.assertNotIn("sys.argv", src)
        self.assertEqual(src.count("os.environ"), 1)    # main() passes the hook's own environment to decide()

    def test_constants_match_the_registry(self):
        reg = registry.PROJECTS["commandcenter"]
        self.assertEqual(g.PROJECT, "commandcenter")
        self.assertEqual(g.PREFIX, reg["prefix"])
        self.assertEqual(g.SLUG, reg["github"])
        self.assertEqual(g.BOARD_PORT, 7777)
        self.assertEqual(g.BOARD_TOKEN, ".config/command-center/ccd.token")    # server/ccd/config.py TOKEN_PATH


if __name__ == "__main__":
    unittest.main()
