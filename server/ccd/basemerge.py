"""CC-192: is a new PR head only a merge of the base branch into the head the reviewer and the user checker saw?

Pure decisions plus one reader that takes the `gh` runner as an argument (the daemon passes its own gh_cli, which
carries the timeout). Nothing here writes; the pipeline acts only on the fact the daemon builds from these reads.

All three must hold or the records are not carried (the pipeline then drops them, as before this ticket):
  1. the new head H1 has exactly two parents and the first is H0, the head the records are bound to;
  2. the second parent B1 is in the base branch (GitHub compares B1...base as ahead or identical);
  3. the PR's own diff is unchanged: compare B1...H1 equals compare B1...H0 once the lines that move with the base
     (index hashes and hunk line numbers) are left out.
(1) and (2) catch an extra commit before the merge, a merge of another branch, a rebase and an octopus; (3) catches a
conflict resolution that changes the PR's lines and any change hidden inside the merge commit."""
import hashlib
import json
import re
from urllib.parse import quote

MAX_DIFF = 5_000_000        # bytes of one diff; a bigger one is not read (fail closed)
MAX_FILES = 300             # GitHub lists at most 300 files of a compare; a diff naming that many may be cut off

_SHA = re.compile(r"[0-9a-f]{40}")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


def normalize(text):
    """The diff without what moves when the base moves: `index` lines of a file header and the numbers in `@@` hunk
    headers. The rest, including the hunk's heading text, context, +/- lines, file names, modes, rename and copy
    lines and submodule pointers, stays byte for byte. An `index` line inside a hunk body is content and is kept
    (CC-192 security review): a file header runs from its `diff --git` line to its first `@@`."""
    out, header = [], False
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            header = True
        elif line.startswith("@@"):
            header = False
        elif header and line.startswith("index "):
            continue
        out.append(_HUNK.sub("@@ @@", line, count=1))
    return "\n".join(out)


def diff_digest(text):
    return hashlib.sha256(normalize(text).encode("utf-8", "surrogatepass")).hexdigest()


def diff_files(text):
    return sum(1 for line in text.split("\n") if line.startswith("diff --git "))


def has_binary(text):
    """A binary section's only trace of its content is the `index` line normalize() drops, so a swapped binary would
    digest the same. Any binary section in either diff means no carry (CC-192 security review)."""
    return any(line.startswith(("Binary files ", "GIT binary patch")) for line in text.split("\n"))


def decide(h0, h1, parents, base_contains, added_digest, base_digest, reviewed_digest, new_digest, files=0,
           binary=False, cr=False):
    """The fact the pipeline reads: {ok, from, to, base, reason, diff}. `parents` None or a digest None means the
    read failed; a refusal always says why.

    The primary check is added_digest == base_digest: what the merge adds to H0 (compare H0...H1) is exactly what the
    base changed (compare H0...B1). A merge that moves a reviewed line to an identical-looking spot, or adds anything
    the base did not change, fails it, and so does a merge made when the base had not moved. The PR's own diff
    (B1...H0 against B1...H1) must be unchanged too; line numbers are dropped from every compare, so the first check
    is the one that pins where things are (CC-192 security review, round 4)."""
    b1 = parents[1] if isinstance(parents, list) and len(parents) == 2 else None

    def no(why):
        return {"ok": False, "from": h0, "to": h1, "base": b1, "reason": why, "diff": None}
    if not isinstance(parents, list):
        return no("diff unavailable")
    if len(parents) != 2:
        return no("not a merge")
    if parents[0] != h0:
        return no("first parent is not the reviewed head")
    if base_contains is not True:
        return no("merged branch is not the base")
    if None in (added_digest, base_digest, reviewed_digest, new_digest):
        return no("diff unavailable")
    if files >= MAX_FILES:
        return no("diff too large")
    if binary:
        return no("binary file in the diff")
    if cr:
        return no("carriage return in the diff")
    if added_digest != base_digest:
        return no("merge adds more than the base")
    if reviewed_digest != new_digest:
        return no("PR diff changed")
    return {"ok": True, "from": h0, "to": h1, "base": b1, "reason": "base_merge_same_diff", "diff": new_digest}


def refused(h0, h1, reason="diff unavailable"):
    """A no-carry result for a read that failed or timed out (the daemon caches it like any other result)."""
    return {"ok": False, "from": h0, "to": h1, "base": None, "reason": reason, "diff": None}


def facts(run, repo, base_branch, h0, h1):
    """Read GitHub (6 `gh api` calls at most) and decide. `run(args) -> (code, stdout, stderr)` is bounded by its own
    timeout. Any error, a diff over the cap or a malformed answer gives a refusal, never a carry."""
    if not (_SHA.fullmatch(str(h0)) and _SHA.fullmatch(str(h1)) and re.fullmatch(r"[\w.-]+/[\w.-]+", str(repo))):
        return decide(h0, h1, None, False, None, None, None, None)

    def api(path, *more):
        code, out, _err = run(["gh", "api", *more, f"repos/{repo}/{path}"])
        if code != 0:
            return None
        if isinstance(out, bytes):
            out = out.decode("latin-1")     # one char per byte: nothing is merged, replaced or translated
        return out if isinstance(out, str) else None

    parents = None
    try:
        raw = api(f"commits/{h1}", "--jq", ".parents|map(.sha)")
        got = json.loads(raw) if raw is not None else None
        if isinstance(got, list) and all(isinstance(p, str) and _SHA.fullmatch(p) for p in got):
            parents = got
    except ValueError:
        parents = None
    if parents is None or len(parents) != 2 or parents[0] != h0:
        return decide(h0, h1, parents, False, None, None, None, None)
    b1 = parents[1]
    status = api(f"compare/{b1}...{quote(base_branch, safe='/')}", "--jq", ".status")
    contains = status is not None and status.strip() in ("ahead", "identical")
    if not contains:
        return decide(h0, h1, parents, False, None, None, None, None)
    # The four compares: what the merge adds (H0...H1) against what the base changed (H0...B1), and the PR's own
    # diff against the new base before and after (B1...H0, B1...H1).
    diffs = []
    for left, right in ((h0, h1), (h0, b1), (b1, h0), (b1, h1)):
        text = api(f"compare/{left}...{right}", "-H", "Accept: application/vnd.github.diff")
        diffs.append(text if text is not None and len(text) <= MAX_DIFF else None)
    if None in diffs:
        return decide(h0, h1, parents, True, None, None, None, None)
    # A CR is a line break to some readers and not to others; a diff that holds one is not proven (CC-192).
    d = [diff_digest(x) for x in diffs]
    return decide(h0, h1, parents, True, d[0], d[1], d[2], d[3],
                  cr=any("\r" in x for x in diffs), files=max(diff_files(x) for x in diffs),
                  binary=any(has_binary(x) for x in diffs))
