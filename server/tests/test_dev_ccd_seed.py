"""CC-196: the dev-ccd.py seed must run to the end on main."""
import ast
import os
import tempfile
import unittest
from pathlib import Path

from ccd import registry
from ccd.config import task_projects
from ccd.tasks import TaskStore

from .helpers import cfg


class DevCcdSeed(unittest.TestCase):
    def test_seed_control_room_runs_to_the_end(self):
        """dev-ccd.py parses argv and writes under ~/command-center on import, so the seed function is taken from the
        source alone. start refuses an unsized ticket (CC-138), which stopped the seed at its first start."""
        src = (Path(__file__).resolve().parents[2] / "scripts" / "dev-ccd.py").read_text()
        fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "_seed_control_room")
        ns = {"os": os, "Path": Path}   # the module globals the function reads
        exec(compile(ast.Module([fn], []), "dev-ccd.py", "exec"), ns)
        ts = TaskStore(":memory:", task_projects(cfg()))
        before = set(os.listdir(tempfile.gettempdir()))
        saved = registry.PIPELINE_DEFAULTS["jay_first"]
        registry.PIPELINE_DEFAULTS["jay_first"] = False
        try:
            ns["_seed_control_room"](ts)
        finally:
            registry.PIPELINE_DEFAULTS["jay_first"] = saved
        self.assertTrue(ts.get("SV-071")["branch"])
        # The seed writes no proof and no temp folder; a fixture must not fake a user check or leave files behind.
        self.assertEqual(set(os.listdir(tempfile.gettempdir())), before)
