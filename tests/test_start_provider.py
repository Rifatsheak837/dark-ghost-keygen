# tests/test_start_provider.py
import unittest
from tests.helpers import dg, MemoryStore

class StartProvider(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()

    def _human(self, client):
        with client.session_transaction() as s:
            s["human_until"] = 10 ** 12; s["human_ip"] = "1.2.3.4"; s["d"] = "dev"

    def test_offers_a_provider_not_yet_earned(self):
        now = dg.now_ts()
        dg.store.season_credit("dev", "shrtfly", now, 86400)
        dg.store.season_credit("dev", "shrinkme", now, 86400)
        self._human(self.c)
        r = self.c.post("/api/start", headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertTrue(r.get_json()["ok"])
        with self.c.session_transaction() as s:
            cid = s["pending"]
        offered = dg.store.challenge_get(cid)
        self.assertIn(offered[2], ("vplink", "arolinks"))

    def test_old_daily_block_does_not_stop_start(self):
        now = dg.now_ts()
        dg.store.rate_set("1.2.3.4", now, 999, now + 999999)
        self._human(self.c)
        r = self.c.post("/api/start", headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
