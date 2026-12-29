"""The project registry: the ONE place a project's identity lives.

A project's ticket prefix decides the keys of every ticket it will ever own, so
it cannot be guessed, derived from a directory name, or written down twice. It
is declared here, once, and every other layer reads it from here:

    tasks.py    allocates keys from the prefix; refuses an unregistered project
    config.py   fills in name and prefix for the board's project list
    model.py    strips and extracts task IDs from PR and issue titles
    daemon.py   validates a dispatch target
    the UI      receives `prefix` per project in /api/state and /api/tasks

Three kinds of prefix, deliberately separate:

  prefix       the live one. New keys use it, and only it (GauzeMate: GM-001…GM-014 are
               its history; GZ-015 was the first key minted after the move to GZ)
  legacy       a prefix this project once minted keys with. Those keys keep
               working — they are looked up, resolved and shown as history —
               but nothing new is ever minted with them (GM-014 stays GM-014)
  board_ids    IDs that only ever lived outside ccd: the legacy board's
               INDEX.md tables and GitHub issue titles. Recognised when reading
               those sources, never a ticket key (GYST-VN-009, VN-073)

Adding a project means adding a row here with a stable prefix. A project with
no row and no explicit prefix in config.json can hold no tickets at all —
better a loud refusal than a ticket key nobody meant.

Prefixes are never recycled: a prefix in `legacy` can never become another
project's live prefix, and the schema enforces it (tasks.py migration 2).
"""
import re

# key → identity. `name` is the display name; config.json may override it.
# `prefix` and `legacy` are authoritative and config.json may not disagree.
#
# `root` is the checkout the Workspace explorer, editor and repo shell may touch,
# and nothing outside it; the browser names a project key, never a path.
# `github` is the project's one repository identity; every GitHub URL ccd hands
# out is built from it (ccd/github.py). config.json may repeat both, not change them.
# CC-082 (Jay, answer 307): Tier 1 only for these file types: code, tests, docs and styles. None of them is a migration,
# rule file, secret, workflow or data file (no sql, toml, yml, yaml, json, env, ini, cfg).
TIER1_EXTS = ("py", "ts", "tsx", "js", "jsx", "go", "sh", "md", "css")
# Answer 416: and only in these folders (each also covers its subfolders, whole path parts only), less the exceptions.
# A folder not named here, a file at the root and anything unsure is Tier 2. Command Center names no server/ccd folder:
# validation/ holds the harness's write guard and skills/ holds agent instruction files.
TIER1_FOLDERS = {"commandcenter": ("server/tests", "web/app/src", "web/app/tests", "web/app/e2e", "docs"),
                 "gyst": ("internal/handlers", "internal/xp", "internal/clock", "internal/tzdb", "web/static/js",
                          "web/static/css", "docs")}
TIER1_NOT = {"commandcenter": ("docs/flow",), "gyst": ("docs/agents",)}

PROJECTS = {
    "samvision":     {"name": "SamVision",        "prefix": "SV",   "legacy": (),
                      "root": "/srv/server/apps/samvisionai",       "github": "JayDalool/SamVisionAI",
                      # SamVision's own rule: its merges need Jay (docs/jay/MORNING.md, SV-064).
                      "pipeline": {"merge": "owner"},
                      # cc-cleanup (CC-101): its tree shows only its root in the report, no names inside it.
                      "cleanup": {"hide_names": True},
                      # Fleet report (CC-079, docs/fleet-contract.md): the app's own read-only counts endpoint.
                      "fleet": {"url": "http://127.0.0.1:8502/api/internal/fleet/v1/accounts",
                                "token_file": "~/.config/command-center/fleet/samvision.token"},
                      # Jay (2026-10-09): a lot of research, very careful — the night shift's careful mode.
                      "night": "careful"},
    "gauzemate":     {"name": "GauzeMate",        "prefix": "GZ",   "legacy": ("GM",),
                      "root": "/srv/server/repos/GauzeMate",        "github": "JayDalool/GauzeMate",
                      "pipeline": {"merge": "owner"},    # Jay accepts every GauzeMate merge (2026-10-09)
                      # A client's repository (D-024 clause 16): no push, PR, comment or CI change by CommandCenter
                      # during onboarding. The same list as notify's client_projects default.
                      "class": "client",
                      # Paused by Jay (2026-10-09) until he adds designs and files: no agent works on it.
                      # Remove this line to resume.
                      "paused": "Jay paused GauzeMate until he adds designs and files"},
    "mfe":           {"name": "MyFamilyExpenses", "prefix": "MFE",  "legacy": (),
                      "root": "/srv/server/repos/MyFamilyExpenses", "github": "JayDalool/MyFamilyExpenses",
                      "pipeline": {"merge": "owner"},    # Jay accepts every MFE merge (2026-10-09)
                      # cc-cleanup (CC-101 C2): no image, volume or path of this project is ever tier 1 or a lead's.
                      "cleanup": {"data_hold": True},
                      "fleet": {"url": "http://127.0.0.1:3002/api/internal/fleet/v1/accounts",
                                "token_file": "~/.config/command-center/fleet/mfe.token"}},
    "commandcenter": {"name": "Command Center",   "prefix": "CC",   "legacy": (),
                      "root": "/srv/server/repos/CommandCenter",    "github": "JayDalool/CommandCenter",
                      # CC-071: a CC ticket may be linked (by the lead or Jay) to a PR in these other repos.
                      "link_repos": ("JayDalool/jay-dev",),
                      # The only project that may auto-merge, and only its tests and docs (merge_policy.ALLOW).
                      # CC-156: plan_tiers is off by Owner decision. The intake small-ticket floor (pipeline._small_tier2_trigger) runs only while it is on.
                      "pipeline": {"merge": "low-risk", "plan_tiers": False, "tier1_exts": TIER1_EXTS,
                          "tier1_folders": TIER1_FOLDERS["commandcenter"], "tier1_not": TIER1_NOT["commandcenter"],
                          "tier2_paths": (
                          # The D-007 rails, then agent permissions, CI and the agent instruction files (Jay, q218).
                          "server/ccd/autonomy.py", "server/ccd/broker.py", "server/ccd/security.py",
                          "server/ccd/profiles.py", "server/ccd/merge_policy.py", "policy/**", ".claude/**",
                          ".github/**", "AGENTS.md", "CLAUDE.md",
                          # Jay, 2026-12-12 "082 docs yes": the recovery ADR and decision are rules, not docs.
                          "docs/adr/0010-recovery-delegation.md", "docs/decisions/D-058.md")}},
    "gyst":          {"name": "GYST / LifeOps",   "prefix": "GYST", "legacy": (),
                      "root": "/srv/server/repos/gyst-lifeops",     "github": "JayDalool/gyst-lifeops",
                      # CC-156: plan_tiers is off by Owner decision. The intake small-ticket floor (pipeline._small_tier2_trigger) runs only while it is on.
                      "pipeline": {"merge": "owner", "plan_tiers": False, "tier1_exts": TIER1_EXTS,
                          "tier1_folders": TIER1_FOLDERS["gyst"], "tier1_not": TIER1_NOT["gyst"],
                          "tier2_paths": (
                          # Migrations, agent permissions and the D-005 data, auth and crypto paths (Jay, q218).
                          "**/migrations/**", ".claude/**", "**/models/**", "**/schema*", "**/auth/**",
                          "**/crypto/**",
                          # Jay, 2026-12-12 "082 docs yes": rule and authority files under docs/ stay Jay's to approve.
                          "docs/RULES.md", "docs/adr/0003-recovery-delegation.md",
                          "docs/audit/vnext/09_SECURITY_FOUNDATION.md", "docs/audit/vnext/17A_GALAXY_PRESERVATION.md",
                          "docs/audit/vnext/05A_PRODUCT_DECISIONS.md", "docs/audit/vnext/08A_INTEGRATION_DECISIONS.md", "docs/audit/vnext/10A_SECURITY_DECISIONS.md", "docs/audit/vnext/13A_DESIGN_DECISIONS.md")},   # Jay accepts every GYST merge (2026-10-09)
                      # One user by design: no counts endpoint; shown separately, health from its container.
                      "fleet": {"single_user": True, "container": "gyst-lifeops"}},
    "zaylolabs":     {"name": "Zaylo Labs Website", "prefix": "ZL", "legacy": (),
                      "root": "/srv/server/repos/Zaylolabs-Web",    "github": "JayDalool/Zaylolabs-Web",
                      "pipeline": {"merge": "owner"},
                      # CC-105 and its plan gate: registered paused (Jay's answer 262). Lifting it is a PR Jay
                      # merges, which also changes the profile's mode: docs/runbooks/zaylolabs-onboarding.md.
                      "paused": "Onboarding: Jay confirms the steps in MY_ACTIONS.md"},
}

# Ticket pipeline defaults (plans/TICKET-PIPELINE-V1.md), the one place they live.
# merge: "owner" (the default) — Jay accepts and merges every PR. "low-risk" — ccd itself merges a PR that
# merge_policy.classify calls low-risk (tests and docs only, small, reviewed at its exact head), and only while
# config.json `auto_merge` is true and ~/command-center/state/auto-merge.stop does not exist; anything else
# opens a merge gate for Jay (CC-025, docs/adr/0007-auto-merge-policy.md). Agents never merge. Any other value
# (including the retired "auto") is read as "owner" (pipeline.policy). A live deployment always waits for Jay.
# jay_first: a ticket does not start (pipeline `start`) while it — or an open ticket it is blocked by — has an
# open question for Jay, a plan waiting on his approval or a blocker only he can clear (Pipeline.held). Every
# other ticket goes ahead. Lawyer tasks (needs:legal, type LEGAL) and sign-offs on finished work do not hold.
# Implementation lanes and investigations: no limit per project (Jay, 2026-11-26: every task can run at once).
# plan_tiers / tier1_exts / tier2_paths (CC-082, GYST and Command Center only, never in PIPELINE_DEFAULTS). CC-156: plan_tiers is
# off by Owner decision, so none of this applies until it is turned on again. While on, the technical reviewer
# records Tier 1 or 2 at plan review. Tier 2 opens Jay's plan gate; Tier 1 goes straight to build. tier2_paths is the
# floor: a ticket whose plan touches one of them can never be Tier 1. D-005 and D-007 stand; Jay's list is questions
# 204 and 218. A project without plan_tiers is untouched (SamVision, MyFamilyExpenses, GauzeMate).
# A project overrides with a "pipeline" dict in PROJECTS above.
PIPELINE_DEFAULTS = {"merge": "owner", "ui_review": False, "jay_first": True}


def fleet_apps():
    """project key → its fleet-report entry, for the projects that have one (CC-079)."""
    return {k: dict(v["fleet"]) for k, v in PROJECTS.items() if v.get("fleet")}


def paused(key):
    """Why the project is paused (no agent works on it: no night shift, task check, dispatch, Go Live or agent
    pipeline step), or None."""
    return (PROJECTS.get(key) or {}).get("paused") or None


def night_mode(key):
    """The night shift's mode for the project: "normal", or "careful" (research first, one task at a time)."""
    return (PROJECTS.get(key) or {}).get("night") or "normal"


def ui_fix(key):
    """What a UI test run does with its findings: "ask" — Jay decides each one in Command Center (the first weeks,
    Jay 2026-10-10) — or "auto" — Claude makes a task per showstopper/major finding and fixes it."""
    return (PROJECTS.get(key) or {}).get("ui_fix") or UI_FIX_DEFAULT


UI_FIX_DEFAULT = "ask"


def pipeline_of(key):
    return dict(PIPELINE_DEFAULTS, **((PROJECTS.get(key) or {}).get("pipeline") or {}))


# IDs that appear only in sources outside ccd (INDEX.md rows, issue titles).
# They are not ticket prefixes and never mint a key; the importer keeps them as
# `legacy` ticket_links.
BOARD_ID_PREFIXES = ("GYST-VN", "VN", "OPS")

# A live prefix: letters and digits, short enough to read in a table.
PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]{1,5}$")
# A retired or external prefix may carry the hyphen a hand-written ID had.
WIDE_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]{0,8}(?:-[A-Z0-9]{1,8})?$")


class RegistryError(Exception):
    pass


def project(key):
    return PROJECTS.get(key)


def name_of(key):
    return (PROJECTS.get(key) or {}).get("name") or key


def prefix_of(key):
    """The live prefix of a registered project, or None."""
    return (PROJECTS.get(key) or {}).get("prefix")


def legacy_of(key):
    return tuple((PROJECTS.get(key) or {}).get("legacy") or ())


def prefixes():
    """live prefix → project key."""
    return {p["prefix"]: k for k, p in PROJECTS.items()}


def legacy_prefixes():
    """retired prefix → project key. Resolvable, never minted."""
    out = {}
    for key, p in PROJECTS.items():
        for old in p.get("legacy") or ():
            out[old] = key
    return out


def all_prefixes():
    """every prefix that can start a ticket key → (project key, is_legacy)."""
    out = {pre: (key, False) for pre, key in prefixes().items()}
    out.update({pre: (key, True) for pre, key in legacy_prefixes().items()})
    return out


def board_id_prefixes():
    """Every prefix that can start an ID in a PR title, issue title or INDEX.md row."""
    return tuple(sorted(set(prefixes()) | set(legacy_prefixes()) | set(BOARD_ID_PREFIXES),
                        key=lambda p: (-len(p), p)))


def board_id_pattern():
    """`(SV|GZ|GM|GYST-VN|…)` — longest alternative first, so GYST-VN beats GYST."""
    return "(?:" + "|".join(re.escape(p) for p in board_id_prefixes()) + ")"


def resolve_prefix(prefix):
    """(project key, is_legacy) for a prefix, case-insensitively. None if unknown."""
    wanted = (prefix or "").upper()
    for known, (key, legacy) in all_prefixes().items():
        if known.upper() == wanted:
            return known, key, legacy
    return None


def check(key, prefix=None, legacy=()):
    """Validate a prefix for `key`, against the registry. Returns the prefix to use.

    A registered project's prefix comes from the registry; config.json may
    repeat it but not contradict it. An unregistered project must declare one.
    """
    known = PROJECTS.get(key)
    if known:
        if prefix and prefix != known["prefix"]:
            raise RegistryError(
                f"{key}'s ticket prefix is {known['prefix']} in the project registry; config.json says {prefix}. "
                f"Change registry.py (and retire the old prefix), not the config.")
        return known["prefix"]
    if not prefix:
        raise RegistryError(
            f"project {key} has no entry in the project registry and no 'prefix' in its config, so it can hold no "
            f"tickets. Add it to ccd/registry.py with a stable prefix.")
    if not PREFIX_RE.match(prefix):
        raise RegistryError(f"bad ticket prefix {prefix!r} for {key}: {PREFIX_RE.pattern}")
    taken = all_prefixes().get(prefix)
    if taken and taken[0] != key:
        raise RegistryError(f"ticket prefix {prefix} belongs to {taken[0]}"
                            f"{' as a retired prefix' if taken[1] else ''}; prefixes are never recycled")
    for old in legacy or ():
        if not WIDE_PREFIX_RE.match(old):
            raise RegistryError(f"bad legacy prefix {old!r} for {key}")
    return prefix


def root_of(key):
    """The registered checkout of a project, or None. The only source of a Workspace root."""
    return (PROJECTS.get(key) or {}).get("root")


CLASSES = ("own", "client", "employer")


def class_of(key):
    """Whose repository the project is: "own" (Jay's, the default), "client" or "employer" (D-024 clause 16). A
    value this code does not know is read as "client", the strictest, as D-024 says for an unknown class."""
    c = (PROJECTS.get(key) or {}).get("class") or "own"
    return c if c in CLASSES else "client"


def github_of(key):
    """`owner/repo` of a registered project, or None."""
    return (PROJECTS.get(key) or {}).get("github")


def project_of_repo(slug):
    """The registered project whose own repository is `owner/repo` (case-insensitive), or None (CC-202): a PR pinned
    from another repo is held to that repo's own protected-path rule."""
    low = str(slug or "").lower()
    for k, p in PROJECTS.items():
        if low and str(p.get("github") or "").lower() == low:
            return k
    return None


def link_repos(key):
    """Repositories (`owner/repo`) a lead may explicitly link a ticket's PR from: the project's own repo plus the
    extras its registry row names (CC-071). The ONLY allow list ccd reads for explicit PR links; a repo not here is
    refused, so a typo or another project's repo can never be read from GitHub."""
    p = PROJECTS.get(key) or {}
    own = p.get("github")
    return tuple(([own] if own else []) + list(p.get("link_repos") or ()))


def rows():
    """The registry as data, for docs and the UI."""
    return [{"key": k, "name": p["name"], "prefix": p["prefix"], "legacy": list(p.get("legacy") or ()),
             "example": f"{p['prefix']}-012"} for k, p in sorted(PROJECTS.items())]
