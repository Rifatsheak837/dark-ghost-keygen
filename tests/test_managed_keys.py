# tests/test_managed_keys.py
import unittest
from tests.helpers import MemoryStore

class ManagedStore(unittest.TestCase):
    def setUp(self):
        self.s = MemoryStore()

    def test_add_and_list_live_only(self):
        self.s.managed_add("d1", "DARK-AAA", 5000, 2000)
        self.s.managed_add("d1", "DARK-BBB", 5000, 1500)
        keys = [k for k, _, _ in self.s.managed_list("d1", 1600)]
        self.assertEqual(keys, ["DARK-AAA"])

    def test_list_is_per_device(self):
        self.s.managed_add("d1", "DARK-AAA", 5000, 2000)
        self.assertEqual(self.s.managed_list("d2", 1600), [])

    def test_prune_drops_expired_display(self):
        self.s.managed_add("d1", "DARK-AAA", 5000, 2000)
        self.assertEqual(self.s.managed_prune(2001), 1)

    def test_challenge_keeps_provider(self):
        self.s.challenge_add("c1", "1.2.3.4", "d1", "vplink", 100, 900)
        self.assertEqual(self.s.challenge_get("c1")[2], "vplink")