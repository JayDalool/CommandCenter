"""The ticket pipeline (ccd/pipeline.py): conditional gates, head-bound reviews, durable resumable state."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest

from ccd import pipeline_cli, tasks
from ccd.pipeline import MAX_REVIEW_CYCLES, Pipeline, policy, stage_of
from ccd.tasks import TaskError, TaskStore
from tests.helpers import legacy_plan, legacy_start

PROJECTS = [{"key": "samvision", "name": "SamVision", "prefix": "SV"}, {"key": "gyst", "name": "GYST", "prefix": "GYST"},
            {"key": "commandcenter", "name": "Command Center", "prefix": "CC"}]
PLAN = {"summary": "Show the valuation comparison", "requirements": ["table of comps"], "approach": "new view",
        "affected": ["web/valuation.tsx"], "risk": "low", "tests": ["unit", "ui"], "questions": []}
HEAD = "abcdef1234567890abcdef1234567890abcdef12"


def store():
    return TaskStore(":memory:", PROJECTS)


_HEX = set("0123456789abcdef")


def _class_chars(body):
    """The characters a regex class body spells, ranges expanded, \\d read as digits."""
    out, i = set(), 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            if body[i + 1] == "d":
                out |= set("0123456789")
            else:
                out.add(body[i + 1])
            i += 2
        elif i + 2 < len(body) and body[i + 1] == "-":
            out |= {chr(c) for c in range(ord(body[i]), ord(body[i + 2]) + 1)}
            i += 3
        else:
            out.add(body[i])
            i += 1
    return out


def _is_hex(pattern):
    """True when a pattern has a hex digit class: whatever its spelling (a-f or A-F, order, re.I) the class covers
    exactly 0-9 and a-f once case is folded. A lookahead is not special: `[0-9a-f]{40}(?=$)` is still a SHA shape
    (CC-239)."""
    import re
    if not isinstance(pattern, str):
        return False
    return any({c.lower() for c in _class_chars(m)} == _HEX for m in re.findall(r"\[(?!\^)((?:\\.|[^\]\\])+)\]", pattern))


def _re_names(tree):
    """(names bound to the re module, {local name: function} for `from re import fn [as x]`) in one module."""
    import ast
    mods, funcs = set(), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.asname or "re" for a in node.names if a.name == "re"}
        elif isinstance(node, ast.ImportFrom) and node.module == "re" and not node.level:
            funcs.update({a.asname or a.name: a.name for a in node.names})
    return mods, funcs


def _re_call(node, re_mods, re_funcs):
    """The name of the re function a call reaches (`re.match`, `rx.match`, `match` from `from re import match`), else None."""
    import ast
    f = getattr(node, "func", None)
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in re_mods:
        return f.attr
    if isinstance(f, ast.Name) and f.id in re_funcs:
        return re_funcs[f.id]
    return None


def _pattern_arg(call):
    """The pattern argument of a re call: the first positional argument, else the pattern= keyword."""
    if call.args:
        return call.args[0]
    return next((k.value for k in call.keywords if k.arg == "pattern"), None)


def _compile_pattern(node, re_mods, re_funcs):
    """The pattern string of `re.compile("...")` (any alias of re, or `from re import compile`), else None."""
    import ast
    if isinstance(node, ast.Call) and _re_call(node, re_mods, re_funcs) == "compile":
        a = _pattern_arg(node)
        if isinstance(a, ast.Constant) and isinstance(a.value, str):
            return a.value
    return None


def _assignments(tree):
    """(target, value) for every `T = v` and every annotated `T: ann = v` (an annotation without a value binds nothing)."""
    import ast
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                yield t, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            yield node.target, node.value


def scan_sha_matches(sources):
    """CC-232: every `.match` or `.search` on a hex regex in ccd, as (path, line, defining path, regex name).
    sources: {dotted module: (path, source)}. Names are resolved per module: a hex regex is an assignment (plain or
    annotated) of re.compile(<hex class>); `from . import mod`, `from .mod import NAME as X` and `X = NAME` / `X = mod.NAME`
    aliases are followed to a fixpoint, and `__init__.py` reads relative imports from its own package. re may be
    imported under another name (`import re as rx`, `from re import match`), and the pattern may be passed as pattern=.
    An attribute whose module cannot be resolved (self.X, obj.X) counts when that name is hex in any module, and is
    reported with defining path '?', so no exclusion for a same-named regex elsewhere can hide it. A hex literal is
    reported under its own pattern text.

    Accepted limits (CC-239, a lint cannot follow data across calls): a regex passed as a parameter
    (`def f(p): p.match(h)` called as `f(SHA_RE, h)`), `getattr(R, "match")`, `functools.partial(R.match)`, a regex held
    in a container, and a pattern that is not a string literal (tasks.py builds one by concatenation) are not seen. The
    NewlineShaIsNotASha tests below cover the real SHA entry points."""
    import ast
    trees = {m: ast.parse(src) for m, (_, src) in sources.items()}
    rnames = {m: _re_names(t) for m, t in trees.items()}
    defs = {}                                    # (module, name) -> True for every hex regex
    for m, tree in trees.items():
        for t, v in _assignments(tree):
            if isinstance(t, ast.Name) and _is_hex(_compile_pattern(v, *rnames[m])):
                defs[(m, t.id)] = True
    hex_names_anywhere = {n for (_, n) in defs}
    hits = []
    for m, tree in trees.items():
        re_mods, re_funcs = rnames[m]
        # an __init__.py is its own package: `from .leaf import X` there is ccd.sub.leaf, not ccd.leaf
        package = m if sources[m][0].endswith("__init__.py") else (m.rsplit(".", 1)[0] if "." in m else "")
        mods, names = {}, {}                     # local module aliases; local name -> (module, hex name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name in trees and a.asname:
                        mods[a.asname] = a.name
            elif isinstance(node, ast.ImportFrom):
                parts = package.split(".") if package else []
                if node.level:
                    parts = parts[:len(parts) - (node.level - 1)] if node.level > 1 else parts
                base = ".".join(parts + ([node.module] if node.module else [])) if node.level else (node.module or "")
                for a in node.names:
                    local = a.asname or a.name
                    if f"{base}.{a.name}" in trees:
                        mods[local] = f"{base}.{a.name}"
                    elif (base, a.name) in defs:
                        names[local] = (base, a.name)
        for (dm, dn) in defs:
            if dm == m:
                names[dn] = (dm, dn)
        def resolve(e):
            """(defining module, name) when expression e is a hex regex, '?' marks an unresolved module, else None."""
            if isinstance(e, ast.Name):
                return names.get(e.id)
            if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id in mods:
                return (mods[e.value.id], e.attr) if (mods[e.value.id], e.attr) in defs else None
            if isinstance(e, ast.Attribute) and e.attr in hex_names_anywhere:
                return ("?", e.attr)
            return None

        changed = True
        while changed:
            changed = False
            for t, v in _assignments(tree):
                got = resolve(v)
                if isinstance(t, ast.Name) and got and names.get(t.id) != got and (m, t.id) not in defs:
                    names[t.id] = got
                    changed = True

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn, hit = _re_call(node, re_mods, re_funcs), None
            if fn in ("match", "search"):
                a0 = _pattern_arg(node)
                hit = resolve(a0) or ((m, a0.value) if isinstance(a0, ast.Constant) and _is_hex(a0.value) else None)
            elif fn is None and isinstance(node.func, ast.Attribute) and node.func.attr in ("match", "search"):
                lit = _compile_pattern(node.func.value, re_mods, re_funcs)
                hit = (m, lit) if _is_hex(lit) else resolve(node.func.value)
            if hit:
                # '?' is kept as the defining path: an unresolved attribute never inherits a same-named regex's row
                hits.append((sources[m][0], node.lineno, "?" if hit[0] == "?" else sources[hit[0]][0], hit[1]))
    return sorted(hits)


# CC-232, CC-239: hex IDs that are not commit SHAs, so c1 does not cover them. (caller path, defining path, regex name,
# why). Keyed by caller too, so a new file that reads an excluded regex is stray, and leadchat.py:523 (chat_mod.ID_RE)
# fails the scan if its row goes. The follow-up ticket moves these 13 calls plus notify.py:707 to fullmatch and deletes
# the table.
HEX_ID_EXCLUSIONS = (
    ("attachments.py", "attachments.py", "ID_RE", "attachment id (32 hex), not a commit"),
    ("chat.py", "chat.py", "ID_RE", "chat file id (32 hex), not a commit"),
    ("leadchat.py", "chat.py", "ID_RE", "chat file id (32 hex) read through chat_mod, not a commit"),
    ("hq.py", "hq.py", "ID_RE", "message id (m_ + 12 hex), not a commit"),
    ("onboarding.py", "onboarding.py", "DRAFT_RE", "draft id (d- + 12 hex), not a commit"),
    ("leadreset.py", "leadreset.py", "SESSION_RE", "session UUID, not a commit"),
    ("notify.py", "notify.py", "auto-merge failed at [0-9a-f]{7}(?=:|$)",
     "log-line prefix parse of 7 hex, not a SHA check"),
)


def _ccd_sources():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "ccd"
    out = {}
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root).with_suffix("")
        out[".".join(("ccd",) + rel.parts).removesuffix(".__init__")] = (p.relative_to(root).as_posix(), p.read_text())
    return out


def _snip(code, **other):
    """A one-module world beside a stand-in pipeline that owns a hex SHA_RE, for the guard self-tests."""
    world = {"ccd.pipeline": ("pipeline.py", 'import re\nSHA_RE = re.compile(r"^[0-9a-f]{40}$")\n'),
             "ccd.snip": ("snip.py", code)}
    world.update({f"ccd.{k}": (f"{k}.py", v) for k, v in other.items()})
    return scan_sha_matches(world)


class ShaCheckGuard(unittest.TestCase):
    def test_cc232_no_hex_regex_in_ccd_is_read_with_match_or_search(self):
        # $ matches before a final newline, so SHA_RE.match accepted "<40 hex>\n" (CC-223, CC-232). Every SHA check in
        # ccd uses fullmatch; the hits left are the named hex IDs below.
        self.assertEqual(self.stray(scan_sha_matches(_ccd_sources())), [])

    @staticmethod
    def stray(found):
        """The hits no table row covers; a row covers (caller, defining path, name) exactly (CC-239)."""
        excluded = {(c, d, n) for c, d, n, _ in HEX_ID_EXCLUSIONS}
        return [f"{p}:{line} {name} (defined in {dp})" for p, line, dp, name in found if (p, dp, name) not in excluded]

    def test_cc232_the_exclusion_table_is_the_seven_caller_keyed_rows_and_none_is_stale(self):
        self.assertEqual([r[:3] for r in HEX_ID_EXCLUSIONS],
                         [("attachments.py", "attachments.py", "ID_RE"), ("chat.py", "chat.py", "ID_RE"),
                          ("leadchat.py", "chat.py", "ID_RE"), ("hq.py", "hq.py", "ID_RE"),
                          ("onboarding.py", "onboarding.py", "DRAFT_RE"), ("leadreset.py", "leadreset.py", "SESSION_RE"),
                          ("notify.py", "notify.py", "auto-merge failed at [0-9a-f]{7}(?=:|$)")])
        self.assertEqual(len(HEX_ID_EXCLUSIONS), 7)
        found = scan_sha_matches(_ccd_sources())
        called = {(p, dp, name) for p, _, dp, name in found}
        for c, d, n, why in HEX_ID_EXCLUSIONS:
            self.assertTrue(why)
            self.assertIn((c, d, n), called, f"{c} {d} {n} is no longer a hex regex that is read with .match: drop it")
        # c1: dropping the leadchat row (or the notify row) must fail the ccd scan, naming the call
        for gone in ("leadchat.py", "notify.py"):
            rest = [r for r in HEX_ID_EXCLUSIONS if r[0] != gone]
            excluded = {(c, d, n) for c, d, n, _ in rest}
            left = [h for h in found if (h[0], h[2], h[3]) not in excluded]
            self.assertTrue(left and all(h[0] == gone for h in left), (gone, left))
        self.assertIn(("leadchat.py", 523, "chat.py", "ID_RE"), found)

    def test_cc239_an_unresolved_attribute_call_is_filed_under_no_module_so_no_row_hides_it(self):
        world = {"ccd.chat": ("chat.py", 'import re\nID_RE = re.compile(r"^[0-9a-f]{32}$")\n'),
                 "ccd.other": ("other.py", "class C:\n    def f(self, h):\n        return self.ID_RE.match(h)\n")}
        found = scan_sha_matches(world)
        self.assertEqual(found, [("other.py", 3, "?", "ID_RE")])
        self.assertEqual(len(self.stray(found)), 1)
        # a caller that reads chat.ID_RE through the module is resolved to chat.py, and is covered only when it has a row
        world["ccd.leadchat"] = ("leadchat.py", "from . import chat as chat_mod\nchat_mod.ID_RE.match(h)\n")
        self.assertIn(("leadchat.py", 2, "chat.py", "ID_RE"), scan_sha_matches(world))
        self.assertEqual(len(self.stray(scan_sha_matches(world))), 1)

    def test_cc232_the_guard_flags_every_way_to_read_a_hex_regex_with_match_or_search(self):
        for code in ("import re\nfrom . import pipeline\nre.match(pipeline.SHA_RE, h)\n",
                     "import re\nfrom . import pipeline\nre.search(pipeline.SHA_RE, h)\n",
                     "import re\nfrom .pipeline import SHA_RE\nre.match(SHA_RE, h)\n",
                     "from .pipeline import SHA_RE\nSHA_RE.search(h)\n",
                     "from .pipeline import SHA_RE as R\nR.match(h)\n",
                     "from . import pipeline\nR = pipeline.SHA_RE\nS = R\nS .match( h )\n",
                     "import re\nre.match(r'^[0-9a-f]{40}$', h)\n",
                     "import re\nre.search('^[A-Fa-f0-9]{7,40}$', h)\n",
                     "import re\nre.compile('^[0-9a-f]{40}$').match(h)\n",
                     "import re\nHASH_RE = re.compile(r'^[0-9a-f]{64}$')\nHASH_RE.match(h)\n",
                     "pipeline.SHA_RE.match(x)\n",
                     # CC-239: shapes the first guard missed
                     "import re\nclass C:\n    def f(self, h):\n        return self.SHA_RE.match(h)\n",
                     "import re\nX: re.Pattern = re.compile(r'^[0-9a-f]{40}$')\nX.match(h)\n",
                     "import re as rx\nrx.match(r'^[0-9a-f]{40}$', h)\n",
                     "from re import match\nmatch(r'^[0-9a-f]{40}$', h)\n",
                     "from re import compile as C\nC(r'^[0-9a-f]{40}$').match(h)\n",
                     "import re\nre.match(pattern=r'^[0-9a-f]{40}$', string=h)\n",
                     "import re\nre.compile(pattern=r'^[0-9a-f]{40}$').match(h)\n",
                     "import re\nre.match(r'^[0-9a-f]{40}(?=$)', h)\n",
                     "import re\nre.match(r'auto-merge failed at [0-9a-f]{7}(?=:|$)', line)\n",
                     "class C:\n    def f(self, h):\n        R = self.SHA_RE\n        return R.match(h)\n",
                     "from . import pipeline as p\np.SHA_RE.match(h)\n"):
            with self.subTest(code=code):
                self.assertEqual(len(_snip(code)), 1, code)
        # an __init__.py reads `from .leaf import X` in its own package
        pkg = {"ccd.pkg": ("pkg/__init__.py", "from .leaf import LEAF_RE\nLEAF_RE.match(h)\n"),
               "ccd.pkg.leaf": ("pkg/leaf.py", "import re\nLEAF_RE = re.compile(r'^[0-9a-f]{40}$')\n")}
        self.assertEqual(scan_sha_matches(pkg), [("pkg/__init__.py", 2, "pkg/leaf.py", "LEAF_RE")])

    def test_cc232_the_guard_leaves_fullmatch_and_non_hex_patterns_alone(self):
        for code in ("from .pipeline import SHA_RE\nSHA_RE.fullmatch(h)\n",
                     "import re\nDATE_RE = re.compile(r'^\\d{4}-\\d\\d$')\nDATE_RE.match(h)\n",
                     "import re\nre.match(r'^[A-Za-z0-9_-]{1,64}$', h)\n",
                     "from re import fullmatch\nfullmatch(SHA_RE, h)\n",
                     "import re as rx\nrx.fullmatch(pattern=r'^[0-9a-f]{40}$', string=h)\n",
                     "import re\nre.fullmatch(r'^[0-9a-f]{40}$', h)\n"):
            with self.subTest(code=code):
                self.assertEqual(_snip(code), [], code)
        # a non-hex SESSION_RE here is not a hit because another module's SESSION_RE is hex
        self.assertEqual(_snip("import re\nSESSION_RE = re.compile(r'^[0-9A-Za-z:._-]{3,80}$')\nSESSION_RE.match(s)\n",
                               other='import re\nSESSION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}$")\n'), [])

    def test_cc232_a_hex_class_is_hex_however_it_is_spelled_or_flagged(self):
        for pat in ("^[0-9a-f]{40}$", "^[a-f0-9]{40}$", "^[0-9a-fA-F]{7,40}$", "^[A-Fa-f0-9]{7,40}$", "^[a-fA-F0-9]{7,40}$",
                    "^[0-9A-F]{40}$", "^[\\da-f]{40}$"):
            self.assertTrue(_is_hex(pat), pat)
            self.assertEqual(len(_snip(f"import re\nR = re.compile({pat!r}, re.I)\nR.match(h)\n")), 1, pat)
        for pat in ("^[0-9a-z]{40}$", "^[A-Za-z0-9_-]{1,64}$", "^[\\w:.-]{4,80}$", "^\\d{4}$", "^[0-9]{40}$", "^[a-f]{40}$"):
            self.assertFalse(_is_hex(pat), pat)
        self.assertEqual(_snip("import re\nR = re.compile('^[0-9a-f]{40}$', re.IGNORECASE)\nR.fullmatch(h)\n"), [])


class NewlineShaIsNotASha(unittest.TestCase):
    """CC-232: $ matches before a final newline, so a SHA check read with .match accepted "<sha>\\n"."""
    SHA = "ab" * 20

    def test_github_commit_url(self):
        from ccd import github
        self.assertTrue(github.commit_url("JayDalool/CommandCenter", self.SHA).endswith("/commit/" + self.SHA))
        self.assertIsNone(github.commit_url("JayDalool/CommandCenter", self.SHA + "\n"))

    def test_qc_names_and_reachable(self):
        import os
        from unittest import mock
        from ccd import qc
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, f"20261201T000000Z-{self.SHA[:7]}"))
            os.mkdir(os.path.join(d, f"20261202T000000Z-{self.SHA[:7]}\n"))
            self.assertEqual(qc.release_names(d), [("20261201T000000Z", self.SHA[:7])])
            os.symlink(f"20261202T000000Z-{self.SHA[:7]}\n", os.path.join(d, "current"))
            self.assertEqual(qc.live_release(os.path.join(d, "current")), (None, None))
        with mock.patch("subprocess.run") as run:
            self.assertIsNone(qc.reachable("/nonexistent", self.SHA + "\n"))
            run.assert_not_called()

    def test_receipts_shapes_never_reach_git(self):
        from unittest import mock
        from ccd import receipts

        class FakeGit:
            def has(self, sha):
                return True

            def ancestor(self, a, b):
                return True

        line = {"result": "healthy", "from": "cd" * 20, "to": self.SHA, "web": f"20261201T000000Z-{self.SHA[:7]}",
                "at": "2026-12-01T00:00:00Z"}
        self.assertIs(receipts.accept(line, FakeGit()), True)
        for over in ({"from": "cd" * 20 + "\n"}, {"to": self.SHA + "\n"}, {"web": line["web"] + "\n"}):
            with self.subTest(over=over):
                self.assertIs(receipts.accept(dict(line, **over), FakeGit()), False)
        with mock.patch("subprocess.run") as run:
            self.assertIs(receipts.Git("/nonexistent").has(self.SHA + "\n"), False)
            run.assert_not_called()
        self.assertEqual(receipts.build_short("20261201T000000Z-abc1234"), "abc1234")
        self.assertIsNone(receipts.build_short("20261201T000000Z-abc1234\n"))

    def test_oracle_o_head(self):
        from ccd import profiles
        from ccd.validation import fixtures, oracle
        prof = profiles.load().profile("commandcenter")
        facts = fixtures.ready()
        self.assertEqual(oracle.requirement("merge", prof, facts)["why"], [])
        bad = dict(facts, review_head=self.SHA + "\n", pr_head=self.SHA + "\n", review_at_head=True)
        self.assertIn("O-HEAD", [c for c, _ in oracle.requirement("merge", prof, bad)["why"]])


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(legacy_plan())    # CC-191: the fixtures here plan unsized tickets and need them accepted
        self.ts = store()
        self.pl = Pipeline(self.ts)

    def ticket(self, **fields):
        t, _ = self.ts.create("samvision", "Valuation comparison", **fields)
        return t["key"]

    def seat_of(self, key, actor):
        """CC-234 c1: record the actor's seat through the real role step and return its session, which a handoff or a
        verify must carry. The fixtures that only need the write to go through use it; the refusals are tested below
        with their own sessions."""
        seat = actor[len("agent:"):]
        session = f"{seat}-t1"
        done = [s for r, s in self.pl._role_events(self.ts._id_of(key)) if r == seat]
        if not done or done[-1] != session:      # once per seat: a refusal test compares event counts before and after
            self.pl.role(key, seat, actor, session=session)
        return session

    def handoff(self, key, body, actor, **kw):
        if actor == "jay":      # Jay's own handoff --pr (CC-217) is his with Developer Unlock, with no seat session
            return self.pl.handoff(key, body, actor, developer=True, **kw)
        return self.pl.handoff(key, body, actor, session=self.seat_of(key, actor), **kw)

    def verify(self, key, result, evidence, actor, **kw):
        return self.pl.verify(key, result, evidence, actor, session=self.seat_of(key, actor), **kw)

    def to_review(self, key, branch=None):
        self.pl.plan(key, PLAN, "agent:planner")
        with legacy_start():
            self.pl.start(key, branch or f"{key}-valuation", f"/srv/server/worktrees/sv/{key}", "agent:coordinator")
        self.ts.update(key, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")

    def pr(self, head=HEAD, green=True, draft=False):
        return {"ref": "JayDalool/SamVisionAI#1", "head": head, "ciGreen": green, "draft": draft}


class MessagesApproval(Base):
    def test_pipeline_refuses_shipping_missing_plan_digest_and_urgent_approval(self):
        for gate, extra in (("deploy", {}), ("merge", {}), ("plan", {}),
                            ("plan", {"plan_digest_seen": "digest", "urgent": True})):
            with self.subTest(gate=gate, extra=extra), self.assertRaises(TaskError) as exc:
                self.pl.confirm(self.ticket(), gate, "jay", via="messages", **extra)
            self.assertEqual(exc.exception.status, 403)


class Triage(Base):
    """CC-076 (c20, c8): a blocked ticket names its next step and owner, or the lead triages it today."""

    def blocked(self, **kw):
        key = self.ticket()
        self.pl.plan(key, PLAN, "agent:planner")
        self.pl.block(key, "CI is red on main", "agent:implementer", **kw)
        return key

    def needs(self, key):
        return self.pl.needs_triage(self.ts.get(key), self.pl.work_row(self.ts.get(key)["id"]))

    def test_action_and_owner_together_clear_it_and_anything_less_does_not(self):
        self.assertFalse(self.needs(self.blocked(explain={"action": "Fix the flaky test"}, owner="developer")))
        self.assertTrue(self.needs(self.blocked(explain={"action": "Fix the flaky test"})))
        self.assertTrue(self.needs(self.blocked(owner="developer")))
        self.assertTrue(self.needs(self.blocked()))

    def test_a_later_handoff_with_next_and_owner_clears_it_and_an_earlier_one_does_not(self):
        key = self.ticket()
        self.pl.plan(key, PLAN, "agent:planner")
        self.handoff(key, {"next": "Wait for CI", "owner": "developer"}, "agent:implementer")
        self.pl.block(key, "CI is red", "agent:implementer")
        self.assertTrue(self.needs(key))                                  # that handoff is older than the block
        self.handoff(key, {"next": "Re-run the job"}, "agent:coordinator")
        self.assertTrue(self.needs(key))                                  # no owner
        self.handoff(key, {"next": "Re-run the job", "owner": "lead"}, "agent:coordinator")
        self.assertFalse(self.needs(key))

    def test_an_open_question_or_leaving_blocked_clears_it(self):
        key = self.blocked()
        self.pl.ask(key, [{"text": "Which way?", "kind": "yesno"}], "agent:coordinator")
        self.assertFalse(self.needs(key))
        other = self.blocked()
        self.pl.rework(other, "fix it", "agent:coordinator")
        self.assertFalse(self.needs(other))

    def test_an_owner_outside_the_seat_list_is_refused(self):
        key = self.ticket()
        self.pl.plan(key, PLAN, "agent:planner")
        with self.assertRaises(TaskError) as e:
            self.pl.block(key, "stuck", "agent:implementer", owner="somebody")
        self.assertEqual(e.exception.status, 400)
        with self.assertRaises(TaskError) as e:
            self.handoff(key, {"next": "x", "owner": "somebody"}, "agent:implementer")
        self.assertEqual(e.exception.status, 400)

    def test_the_list_marks_agree_with_the_single_check(self):
        flagged, clear = self.blocked(), self.blocked(explain={"action": "Fix"}, owner="lead")
        ids = [self.ts.get(k)["id"] for k in (flagged, clear)]
        marks = self.pl.compact(ids)
        got = [Pipeline.list_marks(self.ts.get(k), marks[i])["needsTriage"] for k, i in zip((flagged, clear), ids)]
        self.assertEqual(got, [True, False])


class HandoffLinksPr(Base):
    """CC-194: a handoff that names its PR pins it in the same call, only when the PR is provably this ticket's."""

    REF = "JayDalool/SamVisionAI#7"

    def started(self):
        key = self.ticket()
        self.pl.plan(key, PLAN, "agent:planner")
        with legacy_start():
            self.pl.start(key, f"{key}-valuation", f"/srv/server/worktrees/sv/{key}", "agent:coordinator")
        self.seat_of(key, "agent:implementer")     # CC-234: the developer's own role step, before any refused write is measured
        return key

    @staticmethod
    def seen(key, **over):
        return dict({"state": "OPEN", "headRefOid": HEAD, "headRefName": f"{key}-valuation", "title": "Valuation",
                     "isCrossRepository": False}, **over)

    def hand(self, key, pr=None, actor="agent:implementer", seen=True, head=HEAD, **seen_over):
        body = {"done": "PR open", "pr": pr or self.REF}
        if head is not None:
            body["head"] = head
        return self.handoff(key, body, actor, pr_seen=self.seen(key, **seen_over) if seen else None)

    def state(self, key):
        tid = self.ts._id_of(key)
        return (self.ts.db.execute("SELECT COUNT(*) FROM ticket_links WHERE ticket_id=?", (tid,)).fetchone()[0],
                self.ts.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=?", (tid,)).fetchone()[0])

    def refused(self, key, status, **kw):
        """The refusal has this status and wrote nothing: no handoff, no pin, no link row, no event."""
        if kw.get("actor", "agent:implementer") != "jay":
            self.seat_of(key, kw.get("actor", "agent:implementer"))      # the seat is recorded before the refused write
        before = self.state(key)
        with self.assertRaises(TaskError) as e:
            self.hand(key, **kw)
        self.assertEqual(e.exception.status, status, e.exception.message)
        self.assertIsNone(self.pl.work(key)["handoff"])
        self.assertNotIn(key, self.pl.pins().values())
        self.assertEqual(self.state(key), before)
        return e.exception.message

    def test_a_handoff_with_pr_pins_it_and_leaves_the_status_alone(self):
        key = self.started()
        self.hand(key, pr="jaydalool/samvisionai#7")
        self.assertEqual(self.pl.pins()["jaydalool/samvisionai#7"], key)
        self.assertEqual(self.pl.work(key)["handoff"]["done"], "PR open")
        self.assertEqual(self.ts.get(key)["status"], "IN_PROGRESS")

    def test_a_handoff_without_pr_pins_nothing_and_needs_no_read(self):
        key = self.started()
        self.handoff(key, {"done": "PR open"}, "agent:reviewer")
        self.assertNotIn(key, self.pl.pins().values())

    def test_a_refused_pin_refuses_the_whole_handoff(self):
        key, other = self.started(), self.started()
        self.pl.link(other, self.REF, "agent:coordinator")
        self.refused(key, 409)                              # another ticket's pin
        self.refused(key, 400, pr="someone/else#1")
        self.refused(key, 400, pr="not a ref")

    def test_cc217_an_implementer_handoff_never_replaces_the_leads_pin(self):
        for n, lead in enumerate(("agent:coordinator", "jay")):
            a, b = f"JayDalool/SamVisionAI#{50 + n}", f"JayDalool/SamVisionAI#{70 + n}"
            with self.subTest(lead=lead):
                key = self.started()
                self.pl.link(key, a, lead)
                before = self.state(key)
                with self.assertRaises(TaskError) as e:
                    self.hand(key.lower(), pr=b)
                self.assertEqual(e.exception.status, 409)
                self.assertEqual(e.exception.message, f"{key} is pinned to {a} by the lead or "
                                                      f"Jay; hand off without --pr, or the lead re-pins with link")
                self.assertEqual(self.pl.pin_of(key), a)
                self.assertIsNone(self.pl.work(key)["handoff"])
                self.assertEqual(self.state(key), before)

    def test_cc217_a_leads_handoff_pin_is_kept_too(self):
        for n, lead in enumerate(("agent:coordinator", "jay")):
            a, b = f"JayDalool/SamVisionAI#{50 + n}", f"JayDalool/SamVisionAI#{70 + n}"
            with self.subTest(lead=lead):
                key = self.started()
                self.hand(key, pr=a, actor=lead)
                with self.assertRaises(TaskError) as e:
                    self.hand(key, pr=b)
                self.assertEqual(e.exception.status, 409)
                self.assertEqual(self.pl.pin_of(key), a)

    def test_cc217_the_same_pr_as_the_leads_pin_still_hands_off(self):
        key = self.started()
        self.pl.link(key, self.REF, "agent:coordinator")
        before = self.state(key)
        self.hand(key)
        self.assertEqual(self.pl.pin_of(key), self.REF)
        self.assertEqual(self.pl.pin_record(key), (self.REF, "agent:coordinator", True))
        self.assertEqual(self.pl.work(key)["handoff"]["done"], "PR open")
        self.assertEqual(self.state(key)[0], before[0])

    def test_cc217_the_lead_and_jay_still_change_the_pin(self):
        key = self.started()
        self.pl.link(key, "JayDalool/SamVisionAI#5", "agent:coordinator")
        self.pl.link(key, "JayDalool/SamVisionAI#6", "jay")
        self.assertEqual(self.pl.pin_of(key), "JayDalool/SamVisionAI#6")
        self.hand(key, pr="JayDalool/SamVisionAI#9", actor="agent:coordinator")
        self.assertEqual(self.pl.pin_of(key), "JayDalool/SamVisionAI#9")
        self.hand(key, pr="JayDalool/SamVisionAI#10", actor="jay")
        self.assertEqual(self.pl.pin_of(key), "JayDalool/SamVisionAI#10")

    def test_cc217_an_implementer_still_replaces_its_own_pin(self):
        key = self.started()
        self.hand(key, pr="JayDalool/SamVisionAI#7")
        self.hand(key, pr="JayDalool/SamVisionAI#8")
        self.assertEqual(self.pl.pin_of(key), "JayDalool/SamVisionAI#8")

    def test_pin_record_names_who_pinned(self):
        key = self.started()
        self.assertIsNone(self.pl.pin_record(key))
        self.hand(key)
        self.assertEqual(self.pl.pin_record(key), (self.REF, "agent:implementer", False))
        key2 = self.started()
        self.pl.link(key2, "JayDalool/SamVisionAI#9", "agent:coordinator")
        self.assertEqual(self.pl.pin_record(key2), ("JayDalool/SamVisionAI#9", "agent:coordinator", True))
        # CC-216: a lead's pin that a developer's pin row later replaced still counts as lead-pinned.
        key3 = self.started()
        self.pl.link(key3, "JayDalool/SamVisionAI#10", "agent:coordinator")
        self.pl._tx(key3, "agent:implementer", lambda tid, t, w, at: (
            {}, {}, [("pipeline.linked", "pinned", {"pr": self.REF})]))
        self.assertEqual(self.pl.pin_record(key3), (self.REF, "agent:implementer", True))

    def test_pin_record_writes_nothing(self):
        key = self.started()
        self.hand(key)
        before = self.state(key)
        work = self.pl.work(key)
        self.pl.pin_record(key)
        self.assertEqual(self.state(key), before)
        self.assertEqual(self.pl.work(key)["handoff"], work["handoff"])

    def test_limit_a_only_the_tickets_own_repository(self):
        key = self.started()
        t, _ = self.ts.create("commandcenter", "Pin check")     # jay-dev is on Command Center's link_repos
        cc = t["key"]
        self.pl.plan(cc, PLAN, "agent:planner")
        if self.pl.work(cc)["gate"] == "plan":
            self.pl.confirm(cc, "plan", "jay")
        with legacy_start():
            self.pl.start(cc, f"{cc}-x", f"/srv/server/worktrees/cc/{cc}", "agent:coordinator")
        self.refused(cc, 400, pr="JayDalool/jay-dev#9")     # on link_repos, link-only
        self.pl.link(cc, "JayDalool/jay-dev#9", "agent:coordinator")
        self.assertEqual(self.pl.pin_of(cc), "JayDalool/jay-dev#9")
        key2 = self.started()
        self.refused(key2, 409, isCrossRepository=True)
        self.refused(key2, 409, state="MERGED")

    def test_cc217_a_cross_repo_lead_pin_refuses_the_own_repo_handoff(self):
        # CC-217: the lead's jay-dev pin is the main case; an implementer's own-repo PR must not replace it.
        t, _ = self.ts.create("commandcenter", "Pin check")
        cc = t["key"]
        self.pl.plan(cc, PLAN, "agent:planner")
        if self.pl.work(cc)["gate"] == "plan":
            self.pl.confirm(cc, "plan", "jay")
        with legacy_start():
            self.pl.start(cc, f"{cc}-x", f"/srv/server/worktrees/cc/{cc}", "agent:coordinator")
        self.pl.link(cc, "JayDalool/jay-dev#9", "agent:coordinator")
        self.seat_of(cc, "agent:implementer")
        before = self.state(cc)
        with self.assertRaises(TaskError) as e:
            self.hand(cc, pr="JayDalool/CommandCenter#274")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(e.exception.message, f"{cc} is pinned to JayDalool/jay-dev#9 by the lead or "
                                              f"Jay; hand off without --pr, or the lead re-pins with link")
        self.assertEqual(self.pl.pin_of(cc), "JayDalool/jay-dev#9")
        self.assertIsNone(self.pl.work(cc)["handoff"])
        self.assertEqual(self.state(cc), before)

    def test_limit_b_the_pr_head_is_the_handoff_head(self):
        key = self.started()
        self.assertIn("handoff names", self.refused(key, 409, headRefOid="1" * 40))
        self.refused(key, 400, head=None)
        self.hand(key)
        self.assertEqual(self.pl.work(key)["handoff"]["head"], HEAD)

    def test_handoff_linked_head_mismatch_is_409_and_rolls_back(self):
        # CC-178: the daemon passes the linked PR's head; a handoff head that is not it writes nothing.
        key = self.started()
        before = self.state(key)
        for linked in ([{"ref": self.REF, "head": "1" * 40}], [{"ref": self.REF, "head": ""}],
                       [{"ref": self.REF, "head": "1" * 40}, {"ref": "JayDalool/SamVisionAI#8", "head": "2" * 40}]):
            with self.assertRaises(TaskError) as e:
                self.handoff(key, {"done": "fix pushed", "head": HEAD}, "agent:implementer", linked=linked)
            self.assertEqual(e.exception.status, 409)
            self.assertIn("nothing was written", e.exception.message)
            self.assertIsNone(self.pl.work(key)["handoff"])
            self.assertEqual(self.state(key), before)
        self.handoff(key, {"done": "fix pushed", "head": HEAD}, "agent:implementer",
                        linked=[{"ref": self.REF, "head": "1" * 40}, {"ref": "JayDalool/SamVisionAI#8", "head": HEAD}])
        self.assertEqual(self.pl.work(key)["handoff"]["head"], HEAD)

    def test_handoff_with_pr_keeps_limit_b_and_skips_the_linked_check(self):
        key = self.started()
        self.assertIn("handoff names", self.refused(key, 409, headRefOid="1" * 40))   # CC-194 limit b, unchanged
        self.handoff(key, {"done": "PR open", "pr": self.REF, "head": HEAD}, "agent:implementer",
                        pr_seen=self.seen(key), linked=[{"ref": self.REF, "head": "1" * 40}])
        self.assertEqual(self.pl.pins()[self.REF.lower()], key)

    def test_a_handoff_without_head_or_linked_is_not_checked(self):
        key = self.started()
        self.handoff(key, {"done": "x"}, "agent:implementer", linked=[{"ref": self.REF, "head": "1" * 40}])
        self.handoff(key, {"done": "y", "head": HEAD}, "agent:implementer", linked=None)
        self.assertEqual(self.pl.work(key)["handoff"]["head"], HEAD)

    def test_limit_c_the_branch_carries_the_key(self):
        key = self.started()
        self.refused(key, 409, headRefName="feature-x")
        self.refused(key, 409, headRefName="CC-999-x")
        self.hand(key, headRefName=f"{key}-x")
        key2 = self.started()
        self.hand(key2, pr="JayDalool/SamVisionAI#8", headRefName=f"claude/{key2}")
        self.assertEqual(self.pl.pins()["jaydalool/samvisionai#8"], key2)

    def test_limit_d_a_pr_for_another_ticket_is_refused(self):
        key, other = self.started(), self.started()
        self.ts.link(other, "github", "pr", self.REF.upper().replace("JAYDALOOL/SAMVISIONAI", "JayDalool/samvisionai"),
                     None, "x", "system:automation")
        self.refused(key, 409)                               # a link row, other spelling
        third = self.started()
        self.refused(third, 409, title=f"{other}: x")        # the poll would link it to `other` by its title
        fourth = self.started()
        self.pl.link(other, "JayDalool/SamVisionAI#9", "agent:coordinator")
        self.refused(fourth, 409, pr="JayDalool/SamVisionAI#9")

    def test_only_the_implementer_and_the_leads_hand_off_with_pr(self):
        for who in ("agent:reviewer", "agent:user-reviewer", "agent:verifier", "agent:planner"):
            key = self.started()
            self.refused(key, 403, actor=who)
        for n, who in enumerate(("agent:implementer", "agent:coordinator", "jay"), 20):
            key = self.started()
            self.hand(key, pr=f"JayDalool/SamVisionAI#{n}", actor=who)
            self.assertEqual(self.pl.pin_of(key), f"JayDalool/SamVisionAI#{n}")

    def test_no_read_fails_closed(self):
        self.refused(self.started(), 409, seen=False)

    def test_a_ticket_already_in_review_hands_off_without_pr(self):
        key = self.started()
        self.ts.update(key, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        self.assertIn("without --pr", self.refused(key, 409))


class CliBuild(unittest.TestCase):
    """CC-076: the CLI maps --next-owner onto the existing work route."""

    def test_next_owner_goes_with_block_and_handoff_and_must_be_a_seat(self):
        _m, _p, body, _a = pipeline_cli.build(["block", "CC-9", "--role", "coordinator", "--reason", "CI", "--action",
                                               "Fix it", "--next-owner", "developer"])
        self.assertEqual((body["action"], body["owner"]), ("Fix it", "developer"))
        _m, _p, body, _a = pipeline_cli.build(["handoff", "CC-9", "--role", "coordinator", "--next", "Wait",
                                               "--next-owner", "lead", "--session", "lead-1"])
        self.assertEqual(body, {"next": "Wait", "owner": "lead", "session": "lead-1"})
        _m, _p, body, _a = pipeline_cli.build(["handoff", "CC-9", "--role", "implementer", "--done", "x", "--pr",
                                               "JayDalool/CommandCenter#9", "--head", HEAD, "--session", "dev-1"])
        self.assertEqual((body["pr"], body["head"]), ("JayDalool/CommandCenter#9", HEAD))
        with self.assertRaises(SystemExit):
            pipeline_cli.build(["handoff", "CC-9", "--role", "coordinator", "--next", "x", "--next-owner", "nobody",
                                "--session", "lead-1"])

    def test_handoff_puts_head_in_the_body(self):
        head = "ab" * 20
        _m, _p, body, _a = pipeline_cli.build(["handoff", "CC-9", "--role", "implementer", "--done", "fix pushed",
                                               "--head", head, "--session", "dev-1"])
        self.assertEqual(body, {"done": "fix pushed", "head": head, "session": "dev-1"})
        _m, _p, body, _a = pipeline_cli.build(["handoff", "CC-9", "--role", "implementer", "--done", "x",
                                               "--session", "dev-1"])
        self.assertNotIn("head", body)

    def test_handoff_puts_pr_in_the_body(self):
        _m, _p, body, _a = pipeline_cli.build(["handoff", "CC-9", "--role", "implementer", "--done", "x",
                                               "--pr", "JayDalool/CommandCenter#5", "--session", "dev-1"])
        self.assertEqual(body, {"done": "x", "pr": "JayDalool/CommandCenter#5", "session": "dev-1"})

    def test_tasks_marks_a_blocked_ticket_that_needs_triage_whatever_work_mode_says(self):
        import contextlib
        import io
        rows = {"tickets": [{"key": "CC-1", "number": 1, "status": "BLOCKED", "title": "stuck", "needsTriage": True},
                            {"key": "CC-2", "number": 2, "status": "BLOCKED", "title": "owned", "needsTriage": False}]}
        real, pipeline_cli.call = pipeline_cli.call, lambda *a, **kw: (0, rows)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                pipeline_cli.main(["tasks", "commandcenter"])
        finally:
            pipeline_cli.call = real
        self.assertEqual(out.getvalue().splitlines(), ["CC-1\tBLOCKED\tstuck\tTRIAGE TODAY", "CC-2\tBLOCKED\towned"])

    def test_tasks_marks_an_open_row_nobody_sized(self):
        # CC-138: size null, or a policy-risky row on the legacy route (shown 'risky', no techReview in its route).
        import contextlib
        import io
        legacy = ["intake", "investigate", "build", "codeReview", "merge", "release", "done"]
        full = legacy[:2] + ["techReview"] + legacy[2:]
        rows = {"tickets": [
            {"key": "CC-1", "number": 1, "status": "BLOCKED", "title": "a", "size": None, "route": legacy},
            {"key": "CC-2", "number": 2, "status": "BLOCKED", "title": "b", "size": "risky", "route": legacy},
            {"key": "CC-3", "number": 3, "status": "BLOCKED", "title": "c", "size": "standard", "route": full},
            {"key": "CC-4", "number": 4, "status": "BLOCKED", "title": "d", "size": "small", "route": legacy},
            {"key": "CC-5", "number": 5, "status": "DONE", "title": "e", "size": None, "route": legacy},
            {"key": "CC-6", "number": 6, "status": "BLOCKED", "title": "f"}]}
        real, pipeline_cli.call = pipeline_cli.call, lambda *a, **kw: (0, rows)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                pipeline_cli.main(["tasks", "commandcenter"])
        finally:
            pipeline_cli.call = real
        self.assertEqual(out.getvalue().splitlines(),
                         ["CC-1\tBLOCKED\ta\tNOT SIZED", "CC-2\tBLOCKED\tb\tNOT SIZED", "CC-3\tBLOCKED\tc",
                          "CC-4\tBLOCKED\td", "CC-6\tBLOCKED\tf"])


class Stages(Base):
    def test_every_canonical_status_maps_to_one_stage(self):
        self.assertEqual({stage_of(s) for s in tasks.STATUSES},
                         {"PLAN", "BUILD", "REVIEW", "MERGE", "VERIFY", "DONE"})
        for s in tasks.OFF_PIPELINE:
            self.assertIsNone(stage_of(s))

    def test_low_risk_plan_proceeds_without_jay(self):
        k = self.ticket()
        t, _, ev = self.pl.plan(k, PLAN, "agent:planner", model="opus")
        self.assertEqual(t["status"], "READY_TO_IMPLEMENT")
        w = self.pl.work(k)
        self.assertEqual((w["planState"], w["gate"], w["plan"]["summary"]), ("accepted", None, PLAN["summary"]))
        self.assertEqual(w["roles"]["planner"]["model"], "opus")
        self.assertEqual(self.pl.needs(), [])

    def test_risky_plan_waits_for_jay_and_only_jay_opens_it(self):
        for fields in ({"labels": ["migration"]}, {"needs_jay": True}, {"type": "SECURITY"}, {"labels": ["gate:plan"]}):
            k = self.ticket(**fields)
            t, _, _ = self.pl.plan(k, PLAN, "agent:planner")
            self.assertEqual(t["status"], "RESEARCHING", fields)
            self.assertEqual(self.pl.work(k)["gate"], "plan")
            with self.assertRaises(TaskError):
                with legacy_start():
                    self.pl.start(k, f"{k}-x", "/srv/w/x", "agent:coordinator")     # no accepted plan
            with self.assertRaises(TaskError) as e:
                self.pl.confirm(k, "plan", "agent:coordinator")
            self.assertEqual(e.exception.status, 403)
            t, _, _ = self.pl.confirm(k, "plan", "jay")
            self.assertEqual(t["status"], "READY_TO_IMPLEMENT")
        self.assertEqual([n["gate"] for n in self.pl.needs()], [])

    def test_a_new_plan_needs_a_new_approval(self):
        k = self.ticket(labels=["migration"])
        self.pl.plan(k, PLAN, "agent:planner")
        self.pl.confirm(k, "plan", "jay")
        t, _, _ = self.pl.plan(k, dict(PLAN, summary="v2: drop the table"), "agent:planner")
        w = self.pl.work(k)
        self.assertEqual((t["status"], w["gate"], w["planState"]), ("RESEARCHING", "plan", "proposed"))
        self.assertNotIn("plan", w["confirmed"])

    def test_needs_jay_names_the_gate(self):
        k = self.ticket(labels=["architecture"])
        self.pl.plan(k, PLAN, "agent:planner")
        [n] = self.pl.needs()
        self.assertEqual((n["ref"], n["gate"], n["kind"]), (k, "plan", "gate"))
        self.assertTrue(n["text"].startswith("Plan needs approval"))

    def test_gate_counts_are_two_integers_that_only_grow(self):
        self.assertEqual(self.pl.gate_counts(), {"open": 0, "last": 0})
        a = self.ticket(labels=["architecture"])
        self.pl.plan(a, PLAN, "agent:planner")
        c1 = self.pl.gate_counts()
        self.assertEqual(c1["open"], 1)
        self.assertGreater(c1["last"], 0)
        b = self.ticket(labels=["architecture"])
        self.pl.plan(b, PLAN, "agent:planner")
        c2 = self.pl.gate_counts()
        self.assertEqual(c2["open"], 2)
        self.assertGreater(c2["last"], c1["last"])
        self.pl.confirm(a, "plan", "jay")      # closing a gate lowers open, never `last`
        c3 = self.pl.gate_counts()
        self.assertEqual((c3["open"], c3["last"]), (1, c2["last"]))
        self.pl.confirm(b, "plan", "jay")
        self.assertEqual(self.pl.gate_counts(), {"open": 0, "last": c2["last"]})
        self.assertTrue(all(type(v) is int for v in self.pl.gate_counts().values()))

    def test_a_block_moves_the_gate_marker(self):
        k = self.ticket()
        self.to_review(k)
        before = self.pl.gate_counts()["last"]
        self.pl.block(k, "tests keep failing", "agent:coordinator")
        after = self.pl.gate_counts()
        self.assertGreater(after["last"], before)
        self.assertEqual(after["open"], 1)

    def test_start_needs_the_ticket_branch_convention(self):
        k = self.ticket()
        self.pl.plan(k, PLAN, "agent:planner")
        for bad in ("main", "feature/x", f"{k}", f"{k}-UPPER", f"SV-999-{k}", f"{k}-x;rm"):
            with self.assertRaises(TaskError, msg=bad):
                with legacy_start():
                    self.pl.start(k, bad, "/srv/w/x", "agent:coordinator")
        for bad in ("relative/path", "/srv/../etc", "/srv/w x", ""):
            with self.assertRaises(TaskError, msg=bad):
                with legacy_start():
                    self.pl.start(k, f"{k}-x", bad, "agent:coordinator")
        with legacy_start():
            t, _, _ = self.pl.start(k, f"{k}-valuation", f"/srv/w/{k}", "agent:coordinator", model="sonnet")
        self.assertEqual((t["status"], t["branch"]), ("IN_PROGRESS", f"{k}-valuation"))

    def test_every_ticket_can_build_at_once(self):
        # Jay, 2026-11-26: no implementation-lane limit. Starting, reworking and clearing a build blocker are never
        # refused because other builds are running ("2 implementation lanes are already running").
        sv = [self.ticket() for _ in range(5)]
        for k in sv:
            self.pl.plan(k, PLAN, "agent:planner")
        for k in sv:
            with legacy_start():
                self.assertEqual(self.pl.start(k, f"{k}-x", f"/srv/w/{k}", "agent:coordinator")[0]["status"],
                                 "IN_PROGRESS")
        gz, _ = self.ts.create("gyst", "Galaxy keyboard navigation", "jay")
        self.pl.plan(gz["key"], PLAN, "agent:planner")
        with legacy_start():
            self.assertEqual(self.pl.start(gz["key"], f"{gz['key']}-x", "/srv/w/gz", "agent:coordinator")[0]["status"],
                             "IN_PROGRESS")
        self.assertEqual((self.pl.lanes("samvision"), self.pl.lanes("gyst")), (5, 1))


class Review(Base):
    def test_approval_is_tied_to_the_pr_head_and_green_checks(self):
        k = self.ticket()
        self.to_review(k)
        t, _, _ = self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", pr=self.pr(green=False))
        self.assertEqual(t["status"], "IN_REVIEW")                           # CI not green yet
        t, _, _ = self.pl.sync_pr(k, self.pr(green=True))
        self.assertEqual(t["status"], "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["gate"], "merge")                  # owner merge by default
        self.pl.confirm(k, "merge", "jay")                                  # Jay authorised the merge…
        t, _, ev = self.pl.sync_pr(k, self.pr(head="1234567" + "0" * 33))   # …then a new commit lands
        self.assertEqual(t["status"], "IN_REVIEW")
        self.assertEqual([e[0] for e in ev], ["pipeline.review_stale"])
        w = self.pl.work(k)
        self.assertEqual((w["review"]["verdict"], w["gate"], w["review"]["head"]), (None, None, HEAD))
        self.assertNotIn("merge", w["confirmed"])                           # the authorisation was for the old head
        new = "1234567" + "0" * 33
        self.pl.review(k, "APPROVE", new, "agent:reviewer", session="review-1", pr=self.pr(head=new))
        self.assertEqual((self.ts.get(k)["status"], self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))

    def test_an_approval_for_another_head_never_promotes(self):
        k = self.ticket()
        self.to_review(k)
        t, _, _ = self.pl.review(k, "APPROVE", "fedcba9" + "0" * 33, "agent:reviewer", session="review-1", pr=self.pr())
        self.assertEqual(t["status"], "IN_REVIEW")
        self.assertEqual(self.pl.sync_pr(k, self.pr())[0]["status"], "IN_REVIEW")
        for draft in (True,):
            self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", pr=self.pr(draft=draft))
            self.assertEqual(self.ts.get(k)["status"], "IN_REVIEW")

    def test_one_reviewer_session_reviews_several_tickets_each_at_its_own_head(self):
        # CC-068: a day's small tickets may share one review session (FLOW.md, bundled review). ccd must keep
        # each verdict, head and review cycle on its own ticket, and still refuse the session that built one of them.
        a, b, c = self.ticket(), self.ticket(), self.ticket()
        for k in (a, b, c):
            self.to_review(k)
        head_b, head_c = "1234567" + "0" * 33, "7654321" + "0" * 33
        self.pl.role(b, "implementer", "agent:implementer", model="sonnet", session="shared-review")
        self.pl.review(a, "APPROVE", HEAD, "agent:reviewer", session="shared-review", pr=self.pr())
        self.pl.review(c, "APPROVE", head_c, "agent:reviewer", session="shared-review", pr=self.pr(head=head_c))
        with self.assertRaises(TaskError):                                    # it built B, so it may not review B
            self.pl.review(b, "APPROVE", head_b, "agent:reviewer", session="shared-review", pr=self.pr(head=head_b))
        with self.assertRaises(TaskError):                                    # CC-072: nor may it request changes on B
            self.pl.review(b, "REQUEST_CHANGES", head_b, "agent:reviewer", session="shared-review")
        self.assertEqual(self.pl.work(b)["review"]["cycles"], 0)              # the refusal wrote nothing
        self.pl.review(b, "REQUEST_CHANGES", head_b, "agent:reviewer", session="review-2")   # a round on B only
        wa, wb, wc = self.pl.work(a), self.pl.work(b), self.pl.work(c)
        self.assertEqual((wa["review"]["head"], wc["review"]["head"]), (HEAD, head_c))
        self.assertEqual((wa["review"]["cycles"], wb["review"]["cycles"], wc["review"]["cycles"]), (0, 1, 0))

    def test_the_implementer_cannot_request_changes_on_its_own_ticket(self):
        # CC-072: the own-work refusal used to cover APPROVE only.
        k = self.ticket()
        self.to_review(k)
        before = self.pl.work(k)
        for actor, session in (("agent:implementer", "review-1"), ("agent:reviewer", k.lower())):
            with self.assertRaises(TaskError) as e:
                self.pl.review(k, "REQUEST_CHANGES", HEAD, actor, session=session)
            self.assertEqual(e.exception.status, 409)
        after = self.pl.work(k)
        self.assertEqual((after["review"], after["roles"], after["findings"]), (before["review"], before["roles"], before["findings"]))

    def test_a_review_without_a_reviewer_session_is_refused_and_writes_nothing(self):
        # CC-072: REQUEST_CHANGES used to skip the own-work check when no session was given, so a sessionless
        # verdict (and a cycle) could be written by anyone claiming agent:reviewer.
        k = self.ticket()
        self.to_review(k)
        snap = lambda: (self.pl.work(k), self.ts.get(k)["status"],
                        self.pl.db.execute("SELECT COUNT(*) FROM ticket_events").fetchone()[0],
                        self.pl.db.execute("SELECT COUNT(*) FROM ticket_findings").fetchone()[0])
        before = snap()
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            for session in (None, "", "   "):
                with self.subTest(verdict=verdict, session=session):
                    with self.assertRaises(TaskError) as e:
                        self.pl.review(k, verdict, HEAD, "agent:reviewer", findings=[{"summary": "x"}], session=session)
                    self.assertEqual(e.exception.status, 400)
                    self.assertEqual(snap(), before)

    def test_the_implementers_own_session_is_refused_on_both_verdicts_in_either_key_case(self):
        k = self.ticket()
        self.to_review(k)
        self.pl.role(k, "implementer", "agent:implementer", model="sonnet", session="Impl-Session")
        before = self.pl.work(k)
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            for session in ("Impl-Session", k.lower(), k.upper()):
                with self.subTest(verdict=verdict, session=session):
                    with self.assertRaises(TaskError) as e:
                        self.pl.review(k, verdict, HEAD, "agent:reviewer", session=session)
                    self.assertEqual(e.exception.status, 409)
            with self.assertRaises(TaskError) as e:                                  # the implementer actor, any session
                self.pl.review(k, verdict, HEAD, "agent:implementer", session="review-1")
            self.assertEqual(e.exception.status, 409)
        self.assertEqual(self.pl.work(k)["review"], before["review"])

    def test_a_stored_implementer_session_with_whitespace_still_matches_itself(self):
        # CC-072: only the incoming session was trimmed, so "dev-1 " stored earlier no longer matched "dev-1 ".
        k = self.ticket()
        self.to_review(k)
        self.pl.role(k, "implementer", "agent:implementer", model="sonnet", session="dev-1")
        self.pl.db.execute("UPDATE ticket_work SET roles=REPLACE(roles, '\"dev-1\"', '\"dev-1 \"')")
        self.assertEqual(self.pl.work(k)["roles"]["implementer"]["session"], "dev-1 ")
        snap = lambda: (self.pl.work(k)["review"], self.pl.db.execute("SELECT COUNT(*) FROM ticket_events").fetchone()[0])
        before = snap()
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            for session in ("dev-1", "dev-1 ", " dev-1"):
                with self.subTest(verdict=verdict, session=session):
                    with self.assertRaises(TaskError) as e:
                        self.pl.review(k, verdict, HEAD, "agent:reviewer", session=session)
                    self.assertEqual(e.exception.status, 409)
                    self.assertEqual(snap(), before)
        self.assertEqual(self.pl.work(k)["roles"]["implementer"]["session"], "dev-1 ")   # stored record untouched

    def test_a_padded_reviewer_session_keeps_its_model_either_way_round(self):
        # CC-072: the role step stored "rev-1 " while the review trimmed to "rev-1", so the model was lost.
        model = lambda k: self.pl.work(k)["roles"]["reviewer"]["model"]
        for registered, reviewing in (("rev-1 ", "rev-1"), ("rev-1\t", "rev-1"), ("rev-1", "rev-1 "),
                                      ("rev-1", "\nrev-1\t"), (" rev-1\n", "rev-1")):
            with self.subTest(registered=registered, reviewing=reviewing):
                k = self.ticket()
                self.to_review(k)
                try:
                    self.pl.role(k, "reviewer", "agent:reviewer", model="opus", session=registered)
                except TaskError:        # a leading space is refused by the name rule; that is not this test's subject
                    continue
                self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session=reviewing)
                self.assertEqual(model(k), "opus")
                self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="rev-2")   # another session: no inheritance
                self.assertIsNone(model(k))

    def test_a_stored_padded_reviewer_session_from_before_the_trim_keeps_its_model(self):
        k = self.ticket()
        self.to_review(k)
        self.pl.role(k, "reviewer", "agent:reviewer", model="opus", session="rev-1")
        self.pl.db.execute("UPDATE ticket_work SET roles=REPLACE(roles, '\"rev-1\"', '\"rev-1 \"')")
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="rev-1")
        self.assertEqual(self.pl.work(k)["roles"]["reviewer"]["model"], "opus")

    def test_a_whitespace_only_session_is_still_refused_and_changes_nothing(self):
        k = self.ticket()
        self.to_review(k)
        self.pl.role(k, "reviewer", "agent:reviewer", model="opus", session="rev-1")
        snap = lambda: (self.pl.work(k), self.ts.get(k)["status"],
                        self.pl.db.execute("SELECT COUNT(*) FROM ticket_findings").fetchone()[0])
        before = snap()
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            for session in (" ", "\t\n ", "\u00a0"):
                with self.subTest(verdict=verdict, session=session):
                    with self.assertRaises(TaskError):
                        self.pl.review(k, verdict, HEAD, "agent:reviewer", findings=[{"summary": "x"}], session=session)
                    self.assertEqual(snap(), before)
        self.assertEqual(before[0]["review"]["cycles"], 0)

    def test_the_role_step_keeps_the_model_across_padded_spellings(self):
        # Same comparison as review's, reached through the role step itself (incoming not pre-trimmed).
        k = self.ticket()
        self.pl.role(k, "reviewer", "agent:reviewer", model="opus", session="rev-1")
        self.pl.role(k, "reviewer", "agent:reviewer", session="rev-1  ")
        self.assertEqual(self.pl.work(k)["roles"]["reviewer"]["model"], "opus")
        self.pl.role(k, "reviewer", "agent:reviewer", session="rev-2")
        self.assertIsNone(self.pl.work(k)["roles"]["reviewer"]["model"])

    def test_the_role_step_keeps_a_session_as_given(self):
        # CC-072: only the keep-the-model comparison trims; the stored name is unchanged, so no other check moves.
        k = self.ticket()
        self.pl.role(k, "implementer", "agent:implementer", model="sonnet", session="dev-1 ")
        self.assertEqual(self.pl.work(k)["roles"]["implementer"]["session"], "dev-1 ")

    def test_review_keeps_the_model_of_the_same_session_only(self):
        # CC-067: writing the verdict used to reset the model; a new session must not inherit the old one either.
        k = self.ticket()
        self.to_review(k)
        model = lambda: self.pl.work(k)["roles"]["reviewer"]["model"]
        self.pl.role(k, "reviewer", "agent:reviewer", model="opus", session="review-1")
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="review-1")
        self.assertEqual(model(), "opus")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-2")
        self.assertIsNone(model())
        self.pl.role(k, "reviewer", "agent:reviewer", model="sonnet", session="review-2")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-2", model="haiku")
        self.assertEqual(model(), "haiku")

    def test_two_failed_review_cycles_block_for_jay(self):
        k = self.ticket()
        self.to_review(k)
        f = [{"scope": "in", "category": "correctness", "summary": "off by one"},
             {"scope": "out", "category": "perf", "summary": "slow query elsewhere"}]
        t, _, _ = self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", findings=f, session="review-1")
        self.assertEqual(t["status"], "IN_REVIEW")
        t, _, _ = self.pl.review(k, "REQUEST_CHANGES", "1234567" + "0" * 33, "agent:reviewer", session="review-1")
        self.assertEqual(t["status"], "BLOCKED")
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["review"]["cycles"], w["blocked"]["stage"]), ("failure", MAX_REVIEW_CYCLES, "REVIEW"))
        self.assertEqual([(x["scope"], x["category"]) for x in w["findings"]], [("in", "correctness"), ("out", "perf")])
        self.assertEqual(w["stage"], "REVIEW")
        self.assertEqual([s["state"] for s in w["stages"]], ["done", "done", "blocked", "todo", "todo"])
        t, _, _ = self.pl.confirm(k, "failure", "jay")                     # Jay unblocks: back to review
        self.assertEqual((t["status"], self.pl.work(k)["review"]["cycles"]), ("IN_REVIEW", 0))

    def ready_and_authorised(self, k):
        self.to_review(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", pr=self.pr())
        self.assertEqual((self.ts.get(k)["status"], self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))

    def test_changes_requested_after_ready_closes_the_merge_gate(self):
        k = self.ticket()
        self.ready_and_authorised(k)
        t, _, _ = self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="review-1", pr=self.pr())
        w = self.pl.work(k)
        self.assertEqual((t["status"], w["gate"]), ("IN_REVIEW", None))
        self.assertEqual(self.pl.needs(), [])
        with self.assertRaises(TaskError):
            self.pl.confirm(k, "merge", "jay")

    def test_a_merge_authorisation_never_covers_another_head(self):
        k = self.ticket()
        self.ready_and_authorised(k)
        self.pl.confirm(k, "merge", "jay")                                 # Jay authorises head A
        self.assertEqual(self.pl.work(k)["confirmed"], [f"merge:{HEAD}"])
        b = "b" * 40
        t, _, _ = self.pl.review(k, "APPROVE", b, "agent:reviewer", session="review-1", pr=self.pr(head=b))   # before the poll sees B
        self.assertEqual((t["status"], self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))
        self.assertTrue(self.pl.needs()[0]["text"].startswith("Ready to merge"))

    def test_resume_after_a_block_needs_a_new_merge_authorisation_for_a_new_head(self):
        k = self.ticket()
        self.ready_and_authorised(k)
        self.pl.confirm(k, "merge", "jay")
        self.pl.block(k, "CI infra down", "agent:coordinator")
        self.pl.confirm(k, "failure", "jay")
        b = "c" * 40
        self.pl.review(k, "APPROVE", b, "agent:reviewer", session="review-1", pr=self.pr(head=b))
        self.assertEqual((self.ts.get(k)["status"], self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))

    def test_red_checks_or_draft_at_the_same_head_go_back_to_review_and_return(self):
        k = self.ticket()
        self.ready_and_authorised(k)
        t, _, ev = self.pl.sync_pr(k, self.pr(green=False))
        self.assertEqual((t["status"], self.pl.work(k)["gate"], ev[0][0]), ("IN_REVIEW", None, "pipeline.not_ready"))
        self.assertEqual(self.pl.sync_pr(k, self.pr())[0]["status"], "READY_TO_MERGE")      # green again
        self.assertEqual(self.pl.sync_pr(k, self.pr(draft=True))[0]["status"], "IN_REVIEW")

    def test_another_pr_on_the_ticket_says_nothing_about_the_reviewed_one(self):
        k = self.ticket()
        self.to_review(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", pr=self.pr())
        self.assertEqual(self.ts.get(k)["status"], "READY_TO_MERGE")
        other = {"ref": "JayDalool/SamVisionAI#2", "head": "2" * 40, "ciGreen": True, "draft": False}
        t, ch, ev = self.pl.sync_pr(k, other)
        self.assertEqual((t["status"], ch, ev), ("READY_TO_MERGE", [], []))

    def test_bad_input_is_refused(self):
        k = self.ticket()
        self.to_review(k)
        for verdict, head in (("LGTM", HEAD), ("APPROVE", "main"), ("APPROVE", "zzzzzzz"), ("APPROVE", None),
                              ("APPROVE", HEAD[:7]), ("APPROVE", HEAD[:39])):     # a prefix could match another head
            with self.assertRaises(TaskError):
                self.pl.review(k, verdict, head, "agent:reviewer")
        with self.assertRaises(TaskError):
            self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", findings=[{"scope": "maybe", "summary": "x"}])
        k2 = self.ticket()
        with self.assertRaises(TaskError):                                  # no review before a PR
            self.pl.review(k2, "APPROVE", HEAD, "agent:reviewer", session="review-1")


class Verify(Base):
    def merged(self, k):
        self.to_review(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", pr=self.pr())
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
        self.pl.merged(k, "JayDalool/SamVisionAI#1", "9" * 40)

    def test_merge_records_the_pr_and_sha_and_closes_the_merge_gate(self):
        k = self.ticket()
        self.merged(k)
        w = self.pl.work(k)
        self.assertEqual((w["merge"]["pr"], w["merge"]["sha"], w["gate"]), ("JayDalool/SamVisionAI#1", "9" * 40, None))
        _, ch, ev = self.pl.merged(k, "JayDalool/SamVisionAI#1", "9" * 40)   # idempotent
        self.assertEqual((ch, ev), ([], []))

    def test_pass_without_owner_checks_is_done(self):
        k = self.ticket()
        self.merged(k)
        t, _, _ = self.verify(k, "pass", "health ok; /valuation renders", "agent:verifier", model="sonnet")
        self.assertEqual(t["status"], "DONE")
        self.assertIsNotNone(t["completedAt"])
        w = self.pl.work(k)
        self.assertEqual((w["verification"]["result"], [s["state"] for s in w["stages"]]), ("pass", ["done"] * 5))

    def test_ui_review_waits_for_jay_before_done(self):
        k = self.ticket(needs_ui_review=True)
        self.merged(k)
        t, _, _ = self.verify(k, "pass", "deployed", "agent:verifier")
        self.assertEqual((t["status"], self.pl.work(k)["gate"]), ("VERIFYING", "ui"))
        self.assertEqual(self.pl.needs()[0]["gate"], "ui")
        t, _, _ = self.pl.confirm(k, "ui", "jay")
        self.assertEqual(t["status"], "DONE")

    def test_failed_verification_blocks_visibly(self):
        k = self.ticket()
        self.merged(k)
        t, _, _ = self.verify(k, "fail", "500 on /valuation", "agent:verifier")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertIn("500 on /valuation", self.pl.work(k)["blocked"]["reason"])
        with self.assertRaises(TaskError):
            self.verify(k, "pass", "", "agent:verifier")


class Durable(Base):
    def test_everything_needed_to_resume_is_in_one_read(self):
        k = self.ticket()
        self.to_review(k)
        self.handoff(k, {"done": "built the view", "next": "review", "decisions": "reuse table", "blockers": ""},
                        "agent:coordinator")
        w = self.pl.work(k)
        for f in ("plan", "stage", "branch", "worktree", "roles", "review", "gate", "handoff", "policy", "prs", "stages"):
            self.assertIn(f, w)
        self.assertEqual((w["stage"], w["branch"], w["handoff"]["next"]), ("REVIEW", f"{k}-valuation", "review"))
        kinds = [e["kind"] for e in self.ts.timeline(self.ts._id_of(k))]
        for kind in ("pipeline.plan", "pipeline.plan_accepted", "pipeline.started", "pipeline.handoff"):
            self.assertIn(kind, kinds)

    def test_a_refused_step_changes_nothing(self):
        k = self.ticket()
        before = self.pl.work(k)
        with self.assertRaises(TaskError):
            self.verify(k, "pass", "x", "agent:verifier")
        self.assertEqual(self.pl.work(k)["stage"], before["stage"])
        self.assertEqual(self.ts.get(k)["status"], "INBOX")

    def test_migration_3_upgrades_a_v2_file_without_touching_tickets(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        __import__("os").close(fd)
        db = sqlite3.connect(path, isolation_level=None)
        for version, sql in tasks.MIGRATIONS[:2]:
            db.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        db.close()
        ts = TaskStore(path, PROJECTS)
        self.assertEqual(ts.applied, [3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15])
        t, _ = ts.create("samvision", "x")
        self.assertEqual(Pipeline(ts).work(t["key"])["planState"], "none")
        ts.close()

    def test_policy_defaults(self):
        p = policy({"project": "samvision", "labels": [], "flags": [], "type": "FEATURE"})
        self.assertEqual((p["plan"], p["merge"], p["ui"], p["deploy"]), ("auto", "owner", False, False))


class Cli(unittest.TestCase):
    def test_writes_carry_the_agent_role_and_cannot_confirm_gates(self):
        m, path, body, actor = pipeline_cli.build(["review", "SV-056", "--role", "reviewer", "--verdict", "APPROVE",
                                                  "--head", "abcdef1"])
        self.assertEqual((m, path, actor), ("POST", "/api/tasks/SV-056/work/review", "agent:reviewer"))
        self.assertEqual((body["verdict"], body["head"], body["findings"]), ("APPROVE", "abcdef1", []))
        self.assertEqual(pipeline_cli.build(["work", "SV-056"])[:2], ("GET", "/api/tasks/SV-056/work"))
        for argv in (["confirm", "SV-056", "--role", "coordinator"], ["review", "SV-056", "--verdict", "APPROVE"]):
            with self.assertRaises(SystemExit):
                pipeline_cli.build(argv)

    def test_pr_body_lists_each_criterion_with_its_how_met_note(self):
        # CC-195: the body comes from the ticket's criteria; a criterion with no note is refused, nothing is written.
        import contextlib
        import io
        work = {"key": "CC-9", "criteria": [{"id": "c1", "text": "Body is generated"}, {"id": "c2", "text": "No gate changes"}]}
        real, pipeline_cli.call = pipeline_cli.call, lambda *a, **kw: (0, work)
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(pipeline_cli.main(["pr-body", "CC-9", "--met", "c1=new op", "--test", "unit"]), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("c2", err.getvalue())
                self.assertEqual(pipeline_cli.main(["pr-body", "CC-9", "--met", "c1=new op", "--met", "c2=read only",
                                                    "--test", "unit"]), 0)
        finally:
            pipeline_cli.call = real
        self.assertEqual(out.getvalue(), "## Acceptance criteria (CC-9)\n\n- **c1** Body is generated\n  - How met: new op\n"
                                         "- **c2** No gate changes\n  - How met: read only\n\n## Tests run\n\n- unit\n")
        self.assertEqual(pipeline_cli.build(["pr-body", "CC-9"])[:2], ("GET", "/api/tasks/CC-9/work"))

    def test_link_pins_a_ticket_to_a_pr_as_the_lead(self):
        m, path, body, actor = pipeline_cli.build(["link", "SV-087", "--pr", "JayDalool/SamVisionAI#249"])
        self.assertEqual((m, path, body, actor), ("POST", "/api/tasks/SV-087/work/link",
                                                  {"pr": "JayDalool/SamVisionAI#249"}, "agent:coordinator"))

    def test_parent_sets_a_tickets_parent_as_the_lead(self):
        self.assertEqual(pipeline_cli.build(["parent", "SV-087", "--parent", "SV-050"]),
                         ("POST", "/api/tasks/SV-087/work/parent", {"parent": "SV-050"}, "agent:coordinator"))
        with self.assertRaises(SystemExit):
            pipeline_cli.build(["parent", "SV-087"])

    def test_plan_reads_a_json_file(self):
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(PLAN, f)
        f.close()
        _, _, body, _ = pipeline_cli.build(["plan", "SV-056", "--role", "planner", "--plan-file", f.name, "--model", "opus"])
        self.assertEqual((body["plan"]["summary"], body["model"]), (PLAN["summary"], "opus"))


class UiReviewLabel(Base):
    """CC-163: only the lead sets needs:ui-review, and each set leaves an audit row with seat and session."""

    def events(self, key):
        return self.pl.db.execute(
            "SELECT actor, data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
            "WHERE t.key=? AND e.kind='pipeline.ui_review_set'", (key,)).fetchall()

    def test_the_lead_sets_it_and_the_audit_row_names_value_seat_and_session(self):
        key = self.ticket()
        t, _, _ = self.pl.ui_review(key, "on", "agent:coordinator", "lead-1")
        self.assertIn("needs_ui_review", t["flags"])
        (actor, data), = self.events(key)
        self.assertEqual(actor, "agent:coordinator")
        self.assertEqual(json.loads(data), {"value": "on", "seat": "agent:coordinator", "session": "lead-1"})
        t, _, _ = self.pl.ui_review(key, "off", "jay")
        self.assertNotIn("needs_ui_review", t["flags"])
        self.assertEqual(json.loads(self.events(key)[1][1])["session"], "unknown")

    def test_the_lead_cannot_turn_it_off_and_the_flag_stays(self):
        key = self.ticket()
        self.pl.ui_review(key, "on", "agent:coordinator", "lead-1")
        with self.assertRaises(TaskError) as exc:
            self.pl.ui_review(key, "off", "agent:coordinator", "lead-1")
        self.assertEqual(exc.exception.status, 403)
        self.assertIn("flags", self.ts.get(key))
        self.assertIn("needs_ui_review", self.ts.get(key)["flags"])
        self.assertEqual(len(self.events(key)), 1)

    def test_a_bad_value_is_400_and_a_closed_ticket_is_409(self):
        key = self.ticket()
        with self.assertRaises(TaskError) as exc:
            self.pl.ui_review(key, "maybe", "agent:coordinator")
        self.assertEqual(exc.exception.status, 400)
        self.ts.update(key, {"status": "CANCELLED"}, "jay")
        with self.assertRaises(TaskError) as exc:
            self.pl.ui_review(key, "on", "agent:coordinator")
        self.assertEqual(exc.exception.status, 409)
        self.assertEqual(self.events(key), [])

    def test_the_cli_builds_the_request_and_requires_on_or_off(self):
        from ccd import pipeline_cli
        self.assertEqual(
            pipeline_cli.build(["ui-review", "SV-1", "on", "--role", "coordinator", "--session", "lead-1"]),
            ("POST", "/api/tasks/SV-1/work/ui-review", {"value": "on", "session": "lead-1"}, "agent:coordinator"))
        for argv in (["ui-review", "SV-1", "--role", "coordinator"],
                     ["ui-review", "SV-1", "maybe", "--role", "coordinator"]):
            with self.assertRaises(SystemExit):
                pipeline_cli.build(argv)

    def test_another_seat_is_refused_and_nothing_is_written(self):
        key = self.ticket()
        for seat in ("agent:implementer", "agent:reviewer", "agent:planner"):
            with self.subTest(seat=seat), self.assertRaises(TaskError) as exc:
                self.pl.ui_review(key, "on", seat, "s")
            self.assertEqual(exc.exception.status, 403)
            self.assertIn("lead", str(exc.exception))
        self.assertEqual(self.events(key), [])
        self.assertNotIn("needs_ui_review", self.ts.get(key)["flags"])


class SeatIdentity(Base):
    """CC-234 (CC-225 PR A): handoff, role and verify are written under the writer's own seat session, a lead's session
    never becomes the implementer's, and a review reads every other seat's session, past seats included, as barred."""

    LEAD_SESSION = "lead-L"

    def started(self):
        """GYST-321's start: the lead starts the ticket under its own --session."""
        key = self.ticket()
        self.pl.plan(key, PLAN, "agent:planner")
        with legacy_start():
            self.pl.start(key, f"{key}-valuation", f"/srv/server/worktrees/sv/{key}", "agent:coordinator",
                          session=self.LEAD_SESSION)
        return key

    def refused(self, status, fn, *a, **kw):
        with self.assertRaises(TaskError) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.status, status, e.exception.message)
        return e.exception.message

    def count(self, key, kind):
        return self.ts.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(key), kind)).fetchone()[0]

    def test_c1_the_gyst_321_replay_a_leads_session_cannot_become_the_implementer(self):
        key = self.started()
        w = self.pl.work(key)
        self.assertEqual(w["roles"]["coordinator"]["session"], self.LEAD_SESSION)      # the lead's, never the developer's
        self.assertEqual(w["roles"]["implementer"]["session"], key.lower())
        before = self.count(key, "pipeline.handoff")
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session=self.LEAD_SESSION)
        self.refused(409, self.pl.role, key, "implementer", "agent:implementer", session=self.LEAD_SESSION)
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session=key.lower())
        self.refused(409, self.pl.role, key, "implementer", "agent:implementer", session=key)
        self.refused(403, self.pl.role, key, "implementer", "agent:coordinator", session="dev-9")
        self.assertEqual(self.count(key, "pipeline.handoff"), before)
        self.assertIsNone(self.pl.work(key)["handoff"])
        self.assertEqual(self.pl.work(key)["roles"]["implementer"]["session"], key.lower())

    def test_c1_a_session_that_held_coordinator_before_never_takes_another_seat(self):
        key = self.started()
        self.pl.role(key, "coordinator", "agent:coordinator", session="lead-M")
        self.pl.role(key, "coordinator", "agent:coordinator", session="lead-N")       # lead-M left the roles row
        self.refused(409, self.pl.role, key, "implementer", "agent:implementer", session="lead-M")
        self.refused(409, self.pl.role, key, "reviewer", "agent:reviewer", session="lead-N")
        self.pl.role(key, "coordinator", "agent:coordinator", session="lead-M")        # its own seat again is fine

    def test_c1_a_session_that_took_implementer_then_coordinator_cannot_hand_off_or_verify_as_implementer(self):
        # Code review of 07d428b: role refuses a coordinator's session at write time, so this order slipped past it.
        key = self.started()
        self.pl.role(key, "implementer", "agent:implementer", session="dual-1")
        self.pl.role(key, "verifier", "agent:verifier", session="dual-1")
        self.pl.role(key, "coordinator", "agent:coordinator", session="dual-1")
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session="dual-1")
        self.assertIsNone(self.pl.work(key)["handoff"])
        self.ts.update(key, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
        self.refused(409, self.pl.verify, key, "pass", "ok", "agent:verifier", session="dual-1")
        self.assertIsNone(self.pl.work(key)["verification"])
        self.pl.handoff(key, {"done": "x"}, "agent:coordinator", session="dual-1")     # its own seat still writes

    def test_c1_handoff_and_verify_without_a_session_are_refused_400(self):
        key = self.started()
        self.pl.role(key, "implementer", "agent:implementer", session="dev-1")
        for session in (None, "", "   "):
            self.assertIn("--session", self.refused(400, self.pl.handoff, key, {"done": "x"}, "agent:implementer",
                                                    session=session))
        self.assertIsNone(self.pl.work(key)["handoff"])
        self.ts.update(key, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
        for session in (None, ""):
            self.refused(400, self.pl.verify, key, "pass", "ok", "agent:verifier", session=session)
        self.assertIsNone(self.pl.work(key)["verification"])

    def test_c1_a_session_that_is_not_the_seats_latest_role_event_is_refused_409(self):
        key = self.started()
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session="dev-1")   # no role step yet
        self.pl.role(key, "implementer", "agent:implementer", session="dev-1")
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session="dev-2")
        self.pl.role(key, "reviewer", "agent:reviewer", session="rev-1")
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session="rev-1")  # another seat's
        self.pl.role(key, "implementer", "agent:implementer", session="dev-2")
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session="dev-1")   # replaced
        self.assertIsNone(self.pl.work(key)["handoff"])
        self.ts.update(key, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
        self.pl.role(key, "verifier", "agent:verifier", session="ver-1")
        self.refused(409, self.pl.verify, key, "pass", "ok", "agent:verifier", session="dev-2")
        self.assertIsNone(self.pl.work(key)["verification"])

    def test_c1_the_developers_own_role_step_then_handoff_is_accepted_and_stored_with_session_and_seat(self):
        key = self.started()
        self.pl.role(key, "implementer", "agent:implementer", model="sonnet", session="dev-1 ")
        self.pl.handoff(key, {"done": "x", "head": HEAD}, "agent:implementer", session="dev-1")      # compared trimmed
        h = self.pl.work(key)["handoff"]
        self.assertEqual((h["seat"], h["session"], h["by"]), ("implementer", "dev-1", "agent:implementer"))
        ev = [json.loads(d) for (d,) in self.ts.db.execute(
            "SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.handoff'", (self.ts._id_of(key),))]
        self.assertEqual(ev, [{"head": HEAD, "seat": "implementer", "session": "dev-1"}])

    def test_c1_a_handoff_or_verify_with_no_actor_header_or_by_jay_without_unlock_is_refused_403(self):
        key = self.started()
        self.refused(403, self.pl.handoff, key, {"done": "x"}, "jay", session="dev-1")
        self.assertIsNone(self.pl.work(key)["handoff"])
        self.pl.handoff(key, {"done": "x"}, "jay", developer=True)          # Jay's unlock is his proof: seat jay, no session
        h = self.pl.work(key)["handoff"]
        self.assertEqual((h["seat"], h["session"], h["by"]), ("jay", None, "jay"))

    def test_c1_an_in_flight_ticket_seeded_with_a_lead_session_by_an_old_start_stays_closed(self):
        key = self.ticket()
        self.pl.plan(key, PLAN, "agent:planner")
        with legacy_start():
            self.pl.start(key, f"{key}-valuation", f"/srv/server/worktrees/sv/{key}", "agent:implementer")
        # What an old start wrote: the caller's session as the implementer's, and no pipeline.role event for it.
        self.pl._tx(key, "agent:coordinator", lambda tid, t, w, at: (
            {}, {"roles": self.pl._role(w, "implementer", None, self.LEAD_SESSION, at)}, []))
        self.assertEqual(self.pl.work(key)["roles"]["implementer"]["session"], self.LEAD_SESSION)
        self.refused(409, self.pl.handoff, key, {"done": "x"}, "agent:implementer", session=self.LEAD_SESSION)
        self.refused(403, self.pl.role, key, "implementer", "agent:coordinator", session="dev-1")
        self.assertIsNone(self.pl.work(key)["handoff"])

    def test_c1_cli_sends_the_session_and_refuses_handoff_role_and_verify_without_one_before_any_request(self):
        _m, _p, body, _a = pipeline_cli.build(["handoff", "CC-9", "--role", "implementer", "--done", "x",
                                               "--session", "dev-1"])
        self.assertEqual(body["session"], "dev-1")
        calls = []
        real, pipeline_cli.call = pipeline_cli.call, lambda *a, **kw: calls.append(a) or (0, {})
        try:
            for argv in (["handoff", "CC-9", "--role", "implementer", "--done", "x"],
                         ["role", "CC-9", "--role", "implementer"],
                         ["verify", "CC-9", "--role", "verifier", "--result", "pass", "--evidence", "ok"],
                         ["handoff", "CC-9", "--role", "implementer", "--done", "x", "--session", "  "]):
                with self.subTest(argv=argv[0]), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    pipeline_cli.main(argv)
        finally:
            pipeline_cli.call = real
        self.assertEqual(calls, [])

    # ---------- c2: a review reads every other seat's session as barred ----------

    def test_c2_a_review_is_refused_for_a_session_that_held_any_other_seat_now_or_before(self):
        seats = (("planner", "agent:planner"), ("tech-reviewer", "agent:tech-reviewer"),
                 ("user-reviewer", "agent:user-reviewer"), ("design-reviewer", "agent:design-reviewer"),
                 ("security-engineer", "agent:security-engineer"), ("coordinator", "agent:coordinator"),
                 ("verifier", "agent:verifier"), ("implementer", "agent:implementer"))
        key = self.ticket()
        self.to_review(key)
        for seat, actor in seats:
            now, before = f"{seat}-now", f"{seat}-old"
            self.pl.role(key, seat, actor, session=before)
            self.pl.role(key, seat, actor, session=now)         # `before` is no longer on the roles row
            for session in (now, before):
                with self.subTest(seat=seat, session=session):
                    for verdict in ("REQUEST_CHANGES", "APPROVE"):
                        self.refused(409, self.pl.review, key, verdict, HEAD, "agent:reviewer", session=session,
                                     pr=self.pr())
        self.assertEqual(self.pl.work(key)["review"]["cycles"], 0)
        self.pl.role(key, "reviewer", "agent:reviewer", session="rev-1")                # its own seat is not barred
        self.pl.review(key, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="rev-1")
        self.assertEqual(self.pl.work(key)["review"]["cycles"], 1)

    def test_c2_the_plan_reviews_and_the_user_check_events_keep_their_sessions_barred(self):
        key = self.ticket()
        self.to_review(key)
        self.pl._tx(key, "agent:tech-reviewer", lambda tid, t, w, at: (
            {}, {}, [("pipeline.plan_reviewed", "plan approved", {"session": "tr-old", "verdict": "APPROVE"})]))
        self.pl._tx(key, "agent:user-reviewer", lambda tid, t, w, at: (
            {}, {}, [("pipeline.user_checked", "user check passed", {"result": "pass", "session": "ur-old"})]))
        for session in ("tr-old", "ur-old"):
            with self.subTest(session=session):
                self.refused(409, self.pl.review, key, "REQUEST_CHANGES", HEAD, "agent:reviewer", session=session)
        self.pl.review(key, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="rev-fresh")

    def test_c2_the_start_seed_is_barred_but_a_start_with_a_lead_session_is_recorded_as_the_coordinators(self):
        key = self.started()
        self.ts.update(key, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        self.refused(409, self.pl.review, key, "REQUEST_CHANGES", HEAD, "agent:reviewer", session=self.LEAD_SESSION)
        self.refused(409, self.pl.review, key, "REQUEST_CHANGES", HEAD, "agent:reviewer", session=key.lower())
        self.assertEqual(self.count(key, "pipeline.role"), 1)


if __name__ == "__main__":
    unittest.main()
