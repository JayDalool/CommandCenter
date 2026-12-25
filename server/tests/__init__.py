"""Test package. Points ccd at throwaway directories before any ccd module loads."""
import atexit
import os
import shutil
import tempfile

# One temp root per test run. Every mkdtemp/mkstemp/TemporaryDirectory in the tests (and TMPDIR for the
# processes they start) lands under it, and it is removed when the run exits, so /tmp does not fill up.
_TMP = tempfile.mkdtemp(prefix="ccd-tests-")
tempfile.tempdir = _TMP
os.environ["TMPDIR"] = _TMP
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ["CCD_STATE_DIR"] = os.path.join(_TMP, "state")
os.environ["CCD_HANDOFF"] = os.path.join(_TMP, "handoff")
os.environ["CCD_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["CCD_TOKEN_FILE"] = os.path.join(_TMP, "token")
os.environ["CCD_CONFIG"] = os.path.join(_TMP, "no-config.json")  # never read the real one (ntfy URL)
os.makedirs(os.environ["CCD_STATE_DIR"], exist_ok=True)
os.makedirs(os.environ["CCD_HANDOFF"], exist_ok=True)

# CC-105 hazard 2: the suite runs git in every registered project root (workspace, scm, polls). The Zaylo Labs
# checkout has not been reviewed, and git there obeys its own .git/config (hooks, fsmonitor), so no test may reach it.
# Keep its real path (read from the registry row BEFORE the swap below, so test_registry pins the row's own root and
# not a literal compared to itself) for the tripwire and the registry pin, and point the row (once it exists) at an EMPTY folder under
# _TMP: empty, not missing, because test_cc_terminal skips when any registered root is missing (test_claude_pty makes its own roots since CC-131 and no longer skips).
# This covers this process only; no test starts a zaylolabs terminal, child ccd or cc-terminal.
from ccd import registry as _registry  # noqa: E402  (after the env lines above, as every ccd import must be)

# KeyError, not a default, when the row or its root is missing: the suite must not start on a row without a root.
ZAYLOLABS_ROOT = _registry.PROJECTS["zaylolabs"]["root"]

if "zaylolabs" in _registry.PROJECTS:
    _zl_root = os.path.join(_TMP, "zaylolabs-root")
    os.makedirs(_zl_root, exist_ok=True)
    _registry.PROJECTS["zaylolabs"]["root"] = _zl_root

import logging  # noqa: E402

logging.getLogger("ccd").addHandler(logging.NullHandler())
logging.getLogger("ccd").propagate = False
