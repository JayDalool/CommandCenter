"""CC-192: ccd.basemerge, the proof that a new PR head is only a merge of the base into the reviewed head."""
import json
import unittest

from ccd import basemerge

H0 = "a" * 40
H1 = "b" * 40
B1 = "c" * 40
REPO = "JayDalool/CommandCenter"

DIFF = """diff --git a/x.py b/x.py
index 1111111..2222222 100644
--- a/x.py
+++ b/x.py
@@ -10,3 +10,4 @@ def f():
 keep
-old
+new
+more
"""


def shifted(text):
    """The same change after the base moved: other index hashes and line numbers."""
    return text.replace("index 1111111..2222222", "index 3333333..4444444").replace("@@ -10,3 +10,4 @@", "@@ -42,3 +45,4 @@")


class Digest(unittest.TestCase):
    def test_index_lines_and_hunk_numbers_are_ignored(self):
        self.assertEqual(basemerge.diff_digest(DIFF), basemerge.diff_digest(shifted(DIFF)))

    def test_anything_else_changes_the_digest(self):
        base = basemerge.diff_digest(DIFF)
        for name, text in {
            "a changed + line": DIFF.replace("+new", "+newer"),
            "a changed - line": DIFF.replace("-old", "-older"),
            "a changed context line": DIFF.replace(" keep", " kept"),
            "a renamed file": DIFF.replace("b/x.py", "b/y.py"),
            "a mode change": DIFF.replace("--- a/x.py", "old mode 100644\nnew mode 100755\n--- a/x.py", 1),
            "the hunk heading": DIFF.replace("def f():", "def g():"),
            "an extra hunk": DIFF + "@@ -50,1 +60,2 @@\n a\n+b\n",
        }.items():
            self.assertNotEqual(base, basemerge.diff_digest(text), name)

    def test_files_are_counted(self):
        self.assertEqual(basemerge.diff_files(DIFF), 1)
        self.assertEqual(basemerge.diff_files(DIFF * 3), 3)


class Decide(unittest.TestCase):
    def ok(self, **over):
        a = dict(h0=H0, h1=H1, parents=[H0, B1], base_contains=True, added_digest="a", base_digest="a",
                 reviewed_digest="d", new_digest="d")
        a.update(over)
        return basemerge.decide(**a)

    def test_a_plain_base_merge_carries(self):
        r = self.ok()
        self.assertEqual((r["ok"], r["from"], r["to"], r["base"], r["reason"]), (True, H0, H1, B1, "base_merge_same_diff"))

    def test_each_refusal_has_its_reason(self):
        for over, why in [({"parents": [H0]}, "not a merge"), ({"parents": [H0, B1, B1]}, "not a merge"),
                          ({"parents": [B1, H0]}, "first parent is not the reviewed head"),
                          ({"base_contains": False}, "merged branch is not the base"),
                          ({"new_digest": "e"}, "PR diff changed"),
                          ({"added_digest": "x"}, "merge adds more than the base"),
                          ({"base_digest": None}, "diff unavailable"),
                          ({"new_digest": None}, "diff unavailable"), ({"parents": None}, "diff unavailable"),
                          ({"files": 300}, "diff too large")]:
            r = self.ok(**over)
            self.assertFalse(r["ok"], over)
            self.assertEqual(r["reason"], why, over)


BASE_CHANGE = "diff --git a/lib.py b/lib.py\nindex 5..6 100644\n--- a/lib.py\n+++ b/lib.py\n@@ -1 +1 @@\n-old\n+base change\n"


class Stub:
    """The gh api calls the facts read, keyed by what they ask for."""

    def __init__(self, parents=(H0, B1), status="ahead", d0=DIFF, d1=None, fail=(), added=BASE_CHANGE, basech=None):
        self.parents, self.status, self.d0, self.d1, self.fail, self.calls = list(parents), status, d0, d1 if d1 is not None else shifted(DIFF), set(fail), []
        self.added, self.basech = added, added if basech is None else basech

    def __call__(self, args):
        self.calls.append(list(args))
        path = next(a for a in args if a.startswith("repos/"))
        left, _, right = path.split("/compare/")[-1].partition("...") if "/compare/" in path else ("", "", "")
        if "/commits/" in path:
            kind = "commit"
        elif right == "main":
            kind = "base"
        else:
            kind = {(H0, H1): "added", (H0, B1): "basech", (B1, H0): "d0", (B1, H1): "d1"}[(left, right)]
        if kind in self.fail:
            return 1, "", "gh: boom"
        if kind == "commit":
            return 0, json.dumps(self.parents), ""
        if kind == "base":
            return 0, self.status + "\n", ""
        return 0, getattr(self, kind), ""


class Facts(unittest.TestCase):
    def run_facts(self, stub):
        return basemerge.facts(stub, REPO, "main", H0, H1)

    def test_a_clean_merge_is_ok_and_asks_gh_with_timeouts_bounded_by_the_runner(self):
        s = Stub()
        r = self.run_facts(s)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["base"], B1)
        self.assertTrue(all(c[0] == "gh" and c[1] == "api" for c in s.calls))
        self.assertEqual(len(s.calls), 6)

    def test_extra_change_hidden_in_the_merge_drops(self):
        self.assertEqual(self.run_facts(Stub(d1=DIFF + "@@ -50,1 +60,2 @@\n a\n+b\n"))["reason"], "PR diff changed")

    def test_extra_commit_before_the_merge_drops(self):
        self.assertEqual(self.run_facts(Stub(parents=("e" * 40, B1)))["reason"], "first parent is not the reviewed head")

    def test_a_merge_of_a_non_base_branch_drops(self):
        self.assertEqual(self.run_facts(Stub(status="diverged"))["reason"], "merged branch is not the base")
        self.assertEqual(self.run_facts(Stub(status="behind"))["reason"], "merged branch is not the base")

    def test_one_parent_and_three_parents_drop(self):
        self.assertEqual(self.run_facts(Stub(parents=(H0,)))["reason"], "not a merge")      # a plain commit or a rebase
        self.assertEqual(self.run_facts(Stub(parents=(H0, B1, "e" * 40)))["reason"], "not a merge")

    def test_any_gh_error_fails_closed(self):
        for kind in ("commit", "base", "added", "basech", "d0", "d1"):
            r = self.run_facts(Stub(fail=[kind]))
            self.assertFalse(r["ok"], kind)

    def test_a_diff_over_the_size_cap_fails_closed(self):
        self.assertFalse(self.run_facts(Stub(d1="x" * (basemerge.MAX_DIFF + 1)))["ok"])

    def test_three_hundred_files_means_no_carry(self):
        many = "".join(f"diff --git a/f{i} b/f{i}\n--- a/f{i}\n+++ b/f{i}\n@@ -1 +1 @@\n-a\n+b\n" for i in range(300))
        r = self.run_facts(Stub(d0=many, d1=many))
        self.assertEqual((r["ok"], r["reason"]), (False, "diff too large"))

    def test_a_binary_content_swap_in_the_merge_does_not_carry(self):
        # The index line is the only difference between two binary contents, and normalize() drops it.
        b0 = DIFF + "diff --git a/i.png b/i.png\nindex 1111111..2222222 100644\nBinary files a/i.png and b/i.png differ\n"
        b1 = b0.replace("index 1111111..2222222 100644\nBinary", "index 1111111..9999999 100644\nBinary")
        self.assertEqual(basemerge.diff_digest(b0), basemerge.diff_digest(b1), "the digest alone cannot see it")
        self.assertEqual(self.run_facts(Stub(d0=b0, d1=b1))["reason"], "binary file in the diff")
        patch = DIFF + "diff --git a/f.woff2 b/f.woff2\nindex 1..2 100644\nGIT binary patch\nliteral 3\nabc\n"
        self.assertFalse(self.run_facts(Stub(d0=patch, d1=patch))["ok"])

    # ---- CC-192 security review, round 3: the whole compare, area by area ----

    def refused(self, d0, d1, why=None):
        r = self.run_facts(Stub(d0=d0, d1=d1))
        self.assertFalse(r["ok"], r)
        if why:
            self.assertEqual(r["reason"], why)

    def test_cr_in_any_line_refuses_even_when_gh_text_mode_would_hide_it(self):
        # The attack: a CR plus an "index" line inside a line the PR added. Read in text mode the CR becomes a newline
        # and normalize() dropped the "index" line, so the diffs matched. Read as bytes, the CR is refused.
        sneaky = DIFF.encode().replace(b"+more\n", b"+more\rindex 5..6\n+evil()\n")
        self.refused(DIFF.encode(), sneaky, "carriage return in the diff")
        self.refused(DIFF.encode(), DIFF.encode().replace(b"\n", b"\r\n"), "carriage return in the diff")
        self.refused(DIFF, DIFF.replace("+new", "+new\r"), "carriage return in the diff")

    def test_an_index_line_inside_a_hunk_body_is_content(self):
        hidden = DIFF.replace("+more\n", "+more\n+index 5..6\n")
        self.assertNotEqual(basemerge.diff_digest(DIFF), basemerge.diff_digest(hidden))
        self.assertEqual(basemerge.diff_digest(DIFF), basemerge.diff_digest(DIFF.replace("index 1111111..2222222 100644\n", "")),
                         "a file header's index line is still ignored")

    def test_bytes_are_compared_as_bytes_non_utf8_and_a_bom_included(self):
        base = DIFF.encode()
        self.assertTrue(self.run_facts(Stub(d0=base, d1=shifted(DIFF).encode()))["ok"], "plain bytes carry")
        bom = base.replace(b"+new", b"+\xef\xbb\xbfnew")                      # a BOM at the start of an added line
        self.assertTrue(self.run_facts(Stub(d0=bom, d1=shifted(bom.decode("latin-1")).encode("latin-1")))["ok"])
        self.refused(base, bom, "PR diff changed")                                          # a BOM added by the merge
        self.refused(base, b"\xef\xbb\xbf" + base)                                         # or in front of the diff
        a, b = base.replace(b"+new", b"+n\xe9w"), base.replace(b"+new", b"+n\xc3\xa9w")
        self.assertTrue(self.run_facts(Stub(d0=a, d1=shifted(a.decode("latin-1")).encode("latin-1")))["ok"])
        self.refused(a, b, "PR diff changed")                                               # latin-1 e-acute vs utf-8
        self.refused(base.replace(b"+new", b"+n\xff\xfew"), base.replace(b"+new", "+n\ufffdw".encode()), "PR diff changed")

    def test_renames_copies_modes_and_submodule_entries_are_compared_byte_for_byte(self):
        ren = "diff --git a/a.py b/b.py\nsimilarity index 90%\nrename from a.py\nrename to b.py\nindex 1..2 100644\n--- a/a.py\n+++ b/b.py\n@@ -1 +1 @@\n-x\n+y\n"
        self.assertTrue(self.run_facts(Stub(d0=ren, d1=ren.replace("index 1..2", "index 7..8")))["ok"])
        self.refused(ren, ren.replace("90%", "91%"))
        self.refused(ren, ren.replace("rename to b.py", "rename to c.py"))
        self.refused(ren, ren.replace("rename", "copy"))
        self.refused(DIFF, DIFF.replace("index 1111111..2222222 100644", "old mode 100644\nnew mode 100755\nindex 1111111..2222222"))
        sub = "diff --git a/lib b/lib\nindex 1..2 160000\n--- a/lib\n+++ b/lib\n@@ -1 +1 @@\n-Subproject commit " + "a" * 40 + "\n+Subproject commit " + "b" * 40 + "\n"
        self.assertTrue(self.run_facts(Stub(d0=sub, d1=sub.replace("index 1..2", "index 3..4")))["ok"])
        self.refused(sub, sub.replace("b" * 40, "c" * 40))                                # a moved submodule pointer

    def test_whitespace_context_drift_and_header_text_are_not_ignored(self):
        self.refused(DIFF, DIFF.replace("+new", "+new "))
        self.refused(DIFF, DIFF.replace("+new", "+\tnew"))
        self.refused(DIFF, DIFF.replace(" keep", " keep2"))                                # context moved by the base
        self.refused(DIFF, DIFF.replace("--- a/x.py", "--- a/x.pyy"))
        self.refused(DIFF, DIFF.replace("diff --git a/x.py b/x.py", "diff --git a/x.py b/x.py\nnew file mode 100644"))

    def test_the_diff_is_asked_for_without_any_whitespace_or_rename_option(self):
        s = Stub()
        self.run_facts(s)
        for call in s.calls:
            for a in call:
                self.assertNotRegex(a, r"(?i)(^|[?&])(w|ignore|find|renames)=?")

    def test_a_merge_that_moves_a_reviewed_line_does_not_carry(self):
        # Security review round 4: the PR adds require_admin(user) in delete_all(); a hand-built merge puts it in read().
        # With line numbers dropped, B1...H0 and B1...H1 look the same; what the merge adds to H0 is not what the base
        # changed, which is the primary check.
        moved = ("diff --git a/api.py b/api.py\nindex 1..2 100644\n--- a/api.py\n+++ b/api.py\n"
                 "@@ -40,4 +40,3 @@ def delete_all():\n a\n-    require_admin(user)\n b\n"
                 "@@ -9,3 +8,4 @@ def read():\n a\n+    require_admin(user)\n b\n")
        r = self.run_facts(Stub(added=moved, basech=BASE_CHANGE))
        self.assertEqual((r["ok"], r["reason"]), (False, "merge adds more than the base"))

    def test_a_merge_made_when_the_base_had_not_moved_cannot_add_anything(self):
        # B1 is already in H0: compare H0...B1 is empty, so any change the merge makes is more than the base's.
        r = self.run_facts(Stub(added=BASE_CHANGE, basech=""))
        self.assertEqual(r["reason"], "merge adds more than the base")
        self.assertTrue(self.run_facts(Stub(added="", basech=""))["ok"], "an empty merge adds nothing")

    def test_the_base_changes_must_match_exactly_not_just_in_part(self):
        self.assertFalse(self.run_facts(Stub(added=BASE_CHANGE + BASE_CHANGE.replace("lib.py", "other.py"), basech=BASE_CHANGE))["ok"])
        self.assertFalse(self.run_facts(Stub(added=BASE_CHANGE.replace("base change", "base chang3"), basech=BASE_CHANGE))["ok"])

    def test_a_malformed_sha_never_reaches_gh(self):
        s = Stub()
        self.assertFalse(basemerge.facts(s, REPO, "main", "x; rm", H1)["ok"])
        self.assertEqual(s.calls, [])


H2 = "f" * 40
H3 = "1" * 40
H4 = "2" * 40
B2 = "d" * 40
B3 = "e" * 40
B4 = "9" * 40


class ChainStub:
    """A small commit graph for chain(): commit -> parents, and the compare answers decide() needs for every hop."""

    def __init__(self, commits, bases=(B1, B2, B3, B4), changed=(), fail=()):
        self.commits, self.bases, self.changed, self.fail, self.calls = dict(commits), set(bases), set(changed), set(fail), []

    def __call__(self, args):
        self.calls.append(list(args))
        path = next(a for a in args if a.startswith("repos/"))
        if "/commits/" in path:
            sha = path.rsplit("/", 1)[-1]
            if "commit" in self.fail or sha in self.fail:
                return 1, "", "gh: boom"
            return 0, json.dumps(self.commits.get(sha, ["0" * 40])), ""
        left, _, right = path.split("/compare/")[-1].partition("...")
        if right == "main":
            return 0, "ahead\n", ""
        if "compare" in self.fail:
            return 1, "", "gh: boom"
        if left in self.bases:                       # the PR's own diff at a head, as it reads against that base
            text = DIFF if right not in self.changed else DIFF.replace("+new", "+NEW")
            return 0, shifted(text) if right != H0 else text, ""
        return 0, BASE_CHANGE, ""                    # what a merge adds to a head, and what the base changed


def graph(n):
    """H0 <- H1 <- ... <- Hn, every step a merge of the next base branch commit."""
    heads, bases = [H0, H1, H2, H3, H4][:n + 1], [B1, B2, B3, B4]
    return {heads[i]: [heads[i - 1], bases[i - 1]] for i in range(1, n + 1)}, heads


class Chain(unittest.TestCase):
    def run_chain(self, stub, head):
        return basemerge.chain(stub, REPO, "main", H0, head)

    def test_a_one_hop_chain_is_exactly_facts(self):
        c, _ = graph(1)
        s1, s2 = ChainStub(c), ChainStub(c)
        got = self.run_chain(s1, H1)
        self.assertEqual(got, basemerge.facts(s2, REPO, "main", H0, H1))
        self.assertEqual(len(s1.calls), 6)
        self.assertNotIn("via", got)

    def test_a_two_hop_chain_proves_each_hop_on_its_own_pair(self):
        from unittest import mock
        c, _ = graph(2)
        s = ChainStub(c)
        with mock.patch("ccd.basemerge.facts", wraps=basemerge.facts) as f:
            r = self.run_chain(s, H2)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["from"], r["to"], r["via"], r["base"]), (H0, H2, [H1], B2))
        self.assertEqual([c.args[3:] for c in f.call_args_list], [(H0, H2), (H0, H1), (H1, H2)])
        paths = [next(a for a in c if a.startswith("repos/")) for c in s.calls]
        for want in (f"commits/{H1}", f"commits/{H2}", f"compare/{H0}...{H1}", f"compare/{H1}...{H2}"):
            self.assertTrue(any(p.endswith(want) for p in paths), want)
        self.assertFalse(any(p.endswith(f"compare/{H0}...{H2}") for p in paths), "H0...H2 is never a hop")

    def test_a_three_hop_chain_carries_and_a_four_hop_chain_does_not(self):
        c, _ = graph(3)
        r = self.run_chain(ChainStub(c), H3)
        self.assertEqual((r["ok"], r["via"]), (True, [H1, H2]), r)
        c, _ = graph(4)
        r = self.run_chain(ChainStub(c), H4)
        self.assertEqual((r["ok"], r["reason"]), (False, "too many base merges"))

    def test_h0_reached_only_through_a_second_parent_is_refused_without_a_compare(self):
        for commits, head in (({H2: [B1, H0]}, H2), ({H2: [H1, B2], H1: [B1, H0]}, H2)):
            s = ChainStub(commits)
            r = self.run_chain(s, head)
            self.assertEqual((r["ok"], r["reason"]), (False, "first parent chain does not reach the reviewed head"), commits)
            self.assertFalse(any("/compare/" in c[-1] for c in s.calls), "nothing was compared")

    def test_a_one_parent_commit_or_a_rebase_in_the_chain_is_refused(self):
        s = ChainStub({H2: [H1, B2], H1: [B1]})
        self.assertEqual(self.run_chain(s, H2)["reason"], "first parent chain does not reach the reviewed head")
        s = ChainStub({H2: [H1, B2], H1: [B1, B2, B3]})
        self.assertFalse(self.run_chain(s, H2)["ok"])

    def test_a_refused_hop_is_named(self):
        c, _ = graph(2)
        self.assertEqual(self.run_chain(ChainStub(c, changed=[H1]), H2)["reason"], "base merge 1 of 2: PR diff changed")
        c[H2] = [H1, B3]
        s = ChainStub(c)
        inner = s.__call__
        r = basemerge.chain(lambda a: (0, "diverged\n", "") if a[-1].endswith(f"compare/{B3}...main") else inner(a),
                            REPO, "main", H0, H2)             # hop 2 merges a branch that is not the base
        self.assertEqual((r["ok"], r["reason"]), (False, "base merge 2 of 2: merged branch is not the base"))

    def test_every_hop_ok_but_the_pr_diff_differs_end_to_end(self):
        c, _ = graph(2)
        r = self.run_chain(ChainStub(c, changed=[H2]), H2)
        self.assertEqual((r["ok"], r["reason"]), (False, "base merge 2 of 2: PR diff changed"))
        # Every hop's own pair matches, yet Hn differs from H0 once the two are put side by side: simulate it by a diff
        # that is the same at H1 and H2 but not at H0 (H0's own diff is read last, against the last base).
        s = ChainStub(c)
        inner = s.__call__

        def odd(args):
            path = next(a for a in args if a.startswith("repos/"))
            if path.endswith(f"compare/{B2}...{H0}"):
                return 0, DIFF.replace("+new", "+other"), ""
            return inner(args)
        r = basemerge.chain(odd, REPO, "main", H0, H2)
        self.assertEqual((r["ok"], r["reason"]), (False, "PR diff changed"))

    def test_any_gh_error_anywhere_in_the_chain_refuses(self):
        c, _ = graph(2)
        for fail in ("commit", "compare", H1):
            r = self.run_chain(ChainStub(c, fail=[fail]), H2)
            self.assertFalse(r["ok"], fail)
        r = basemerge.chain(lambda a: (1, "", "down"), REPO, "main", H0, H2)
        self.assertFalse(r["ok"])

    def test_binary_cr_and_300_files_at_the_end_refuse(self):
        c, _ = graph(2)
        s = ChainStub(c)
        inner = s.__call__
        for text, why in (("Binary files a/x and b/x differ\n", "binary file in the diff"), ("x\r\n", "carriage return in the diff"),
                          ("".join(f"diff --git a/f{i} b/f{i}\n" for i in range(300)), "diff too large")):
            def odd(args, text=text):
                path = next(a for a in args if a.startswith("repos/"))
                if path.endswith(f"compare/{B2}...{H0}"):
                    return 0, text, ""
                return inner(args)
            r = basemerge.chain(odd, REPO, "main", H0, H2)
            self.assertEqual((r["ok"], r["reason"]), (False, why))


if __name__ == "__main__":
    unittest.main()
