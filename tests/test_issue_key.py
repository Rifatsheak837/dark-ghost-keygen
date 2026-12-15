# tests/test_issue_key.py
import unittest
from tests.helpers import dg, MemoryStore

class IssueKey(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()

    def test_local_copy_lasts_the_plan_duration(self):
        key, expires = dg.issue_key("1.2.3.4", "d1", 1000, 24 * 3600)
        self.assertTrue(key.startswith("DARK-"))
        self.assertEqual(expires, 1000 + 24 * 3600)
        self.assertEqual(dg.store.key_get(key), (1000, 1000 + 24 * 3600))
