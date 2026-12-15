# tests/test_seasons.py
import unittest
from tests.helpers import MemoryStore

class SeasonStore(unittest.TestCase):
    def setUp(self):
        self.s = MemoryStore()

    def test_first_credit_creates_season(self):
        bal, prov, exp, credited = self.s.season_credit("d1", "shrtfly", 1000, 900)
        self.assertEqual((bal, prov, exp, credited), (1, ("shrtfly",), 1900, True))

    def test_repeat_provider_credits_none_but_refreshes(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        bal, prov, exp, credited = self.s.season_credit("d1", "shrtfly", 1100, 900)
        self.assertEqual((bal, credited, exp), (1, False, 2000))

    def test_new_provider_credits_and_counts(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        bal, prov, exp, credited = self.s.season_credit("d1", "shrinkme", 1000, 900)
        self.assertEqual((bal, prov, credited), (2, ("shrtfly", "shrinkme"), True))

    def test_expired_season_reads_none(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        self.assertIsNone(self.s.season_get("d1", 1901))

    def test_spend_only_when_enough(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        self.s.season_credit("d1", "shrinkme", 1000, 900)  # balance 2
        self.assertTrue(self.s.season_spend("d1", 2, 1200))
        self.assertFalse(self.s.season_spend("d1", 1, 1200))  # balance 0
        self.assertEqual(self.s.season_get("d1", 1200)[0], 0)

    def test_spend_does_not_touch_expiry(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        self.s.season_spend("d1", 1, 1200)
        self.assertEqual(self.s.season_get("d1", 1200)[2], 1900)

    def test_refund_restores_balance_only(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        self.s.season_credit("d1", "shrinkme", 1000, 900)  # balance 2
        self.s.season_spend("d1", 2, 1200)
        self.s.season_refund("d1", 2, 1200)
        bal, prov, exp = self.s.season_get("d1", 1200)
        self.assertEqual((bal, prov, exp), (2, ("shrtfly", "shrinkme"), 1900))

    def test_prune_removes_expired(self):
        self.s.season_credit("d1", "shrtfly", 1000, 900)
        self.assertEqual(self.s.season_prune(1901), 1)
