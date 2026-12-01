"""CC-105: the Zaylo Labs website is registered paused, and no test may reach its real checkout."""
import os
import unittest

from ccd import registry

import tests
from tests import ZAYLOLABS_ROOT


class SuiteGuard(unittest.TestCase):
    """Runs first (step 1 of CC-105): the guard exists before the registry row does."""

    def test_the_real_checkout_path_is_pinned(self):
        self.assertEqual(ZAYLOLABS_ROOT, "/srv/server/repos/Zaylolabs-Web")

    def test_the_registered_root_is_an_empty_temp_folder(self):
        root = registry.root_of("zaylolabs")
        if root is None:
            self.skipTest("zaylolabs is not registered yet")
        self.assertNotEqual(root, ZAYLOLABS_ROOT)
        self.assertTrue(root.startswith(tests._TMP + os.sep), root)
        self.assertEqual(os.listdir(root), [])  # empty, not missing: terminal tests skip on a missing root


if __name__ == "__main__":
    unittest.main()
