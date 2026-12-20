# tests/test_maintenance.py
import unittest

from tests.helpers import dg, MemoryStore

NOW = 999999


class Maintenance(unittest.TestCase):
    def _seed(self):
        # A test store with one expired and one live season/key. ``season_get``
        # and ``managed_list`` hide expired rows, so pruning is asserted on the
        # underlying containers too.
        dg.store = MemoryStore()
        # Expired at NOW: season expires 1900, display window ends 1500.
        dg.store.season_credit("dev", "shrinkme", 1000, 900)
        dg.store.managed_add("dev", "DARK-AAA", 5000, 1500)
        # Still live at NOW: season expires 1000899, display window 1000899.
        dg.store.season_credit("live", "vplink", NOW, 900)
        dg.store.managed_add("live", "DARK-LIVE", 2000000, 1000899)

    def _assert_live_survived(self):
        self.assertIsNotNone(dg.store.season_get("live", NOW))
        self.assertEqual(
            [k for k, _exp, _disp in dg.store.managed_list("live", NOW)],
            ["DARK-LIVE"],
        )

    def test_cleanup_prunes_expired_and_keeps_live(self):
        self._seed()
        dg._last_cleanup = 0
        dg.maybe_cleanup(NOW)
        self.assertEqual(dg.store._seasons, {"live": [1, ["vplink"], 1000899]})
        self.assertEqual(dg.store._managed, {("live", "DARK-LIVE"): [2000000, 1000899]})
        self.assertIsNone(dg.store.season_get("dev", NOW))
        self.assertEqual(dg.store.managed_list("dev", NOW), [])
        self._assert_live_survived()

    def test_maintenance_prunes_expired_and_keeps_live(self):
        self._seed()
        dg.run_maintenance(NOW)
        self.assertEqual(dg.store._seasons, {"live": [1, ["vplink"], 1000899]})
        self.assertEqual(dg.store._managed, {("live", "DARK-LIVE"): [2000000, 1000899]})
        self._assert_live_survived()

    def test_maintenance_prunes_pending_referrals(self):
        class FakeWallet:
            calls = []
            def prune_links(self, now):
                return 0
            def prune_pending(self, now):
                self.calls.append(now)
                return 2

        old_wallet = dg.wallet
        fake = FakeWallet()
        dg.wallet = fake
        try:
            dg.run_maintenance(NOW)
            self.assertEqual(fake.calls, [NOW])
            dg._last_cleanup = 0
            dg.maybe_cleanup(NOW)
            self.assertEqual(fake.calls, [NOW, NOW])
        finally:
            dg.wallet = old_wallet


if __name__ == "__main__":
    unittest.main()
