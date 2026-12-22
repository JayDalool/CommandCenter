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
        a = dict(h0=H0, h1=H1, parents=[H0, B1], base_contains=True, reviewed_digest="d", new_digest="d")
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
                          ({"new_digest": None}, "diff unavailable"), ({"parents": None}, "diff unavailable"),
                          ({"files": 300}, "diff too large")]:
            r = self.ok(**over)
            self.assertFalse(r["ok"], over)
            self.assertEqual(r["reason"], why, over)


class Stub:
    """The gh api calls the facts read, keyed by what they ask for."""

    def __init__(self, parents=(H0, B1), status="ahead", d0=DIFF, d1=None, fail=()):
        self.parents, self.status, self.d0, self.d1, self.fail, self.calls = list(parents), status, d0, d1 if d1 is not None else shifted(DIFF), set(fail), []

    def __call__(self, args):
        self.calls.append(list(args))
        path = next(a for a in args if a.startswith("repos/"))
        kind = "commit" if "/commits/" in path else "base" if path.endswith("...main") else "d0" if path.endswith(f"...{H0}") else "d1"
        if kind in self.fail:
            return 1, "", "gh: boom"
        if kind == "commit":
            return 0, json.dumps(self.parents), ""
        if kind == "base":
            return 0, self.status + "\n", ""
        return 0, self.d0 if kind == "d0" else self.d1, ""


class Facts(unittest.TestCase):
    def run_facts(self, stub):
        return basemerge.facts(stub, REPO, "main", H0, H1)

    def test_a_clean_merge_is_ok_and_asks_gh_with_timeouts_bounded_by_the_runner(self):
        s = Stub()
        r = self.run_facts(s)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["base"], B1)
        self.assertTrue(all(c[0] == "gh" and c[1] == "api" for c in s.calls))
        self.assertEqual(len(s.calls), 4)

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
        for kind in ("commit", "base", "d0", "d1"):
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

    def test_a_malformed_sha_never_reaches_gh(self):
        s = Stub()
        self.assertFalse(basemerge.facts(s, REPO, "main", "x; rm", H1)["ok"])
        self.assertEqual(s.calls, [])


if __name__ == "__main__":
    unittest.main()
