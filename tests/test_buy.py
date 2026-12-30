# tests/test_buy.py
import unittest, unittest.mock
from tests.helpers import dg, MemoryStore

class Buy(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()
        with self.c.session_transaction() as s:
            s["d"] = "dev"; s["human_until"] = 10 ** 12; s["human_ip"] = "1.2.3.4"
        self.h = {"CF-Connecting-IP": "1.2.3.4"}

    def _coins(self, n):
        now = dg.now_ts()
        for p in ("shrtfly", "shrinkme", "vplink")[:n]:
            dg.store.season_credit("dev", p, now, 86400)

    def test_buy_spends_and_issues_plan_duration(self):
        self._coins(2)
        r = self.c.post("/api/buy", json={"plan": "12h"}, headers=self.h).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 0)
        self.assertEqual(dg.store.key_get(r["key"])[1] - dg.store.key_get(r["key"])[0], 12 * 3600)

    def test_two_hour_plan_costs_one_coin(self):
        self._coins(1)
        r = self.c.post("/api/buy", json={"plan": "2h"}, headers=self.h).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 0)
        self.assertEqual(dg.store.key_get(r["key"])[1] - dg.store.key_get(r["key"])[0], 2 * 3600)

    def test_cannot_double_spend(self):
        self._coins(2)
        self.assertTrue(self.c.post("/api/buy", json={"plan": "12h"}, headers=self.h).get_json()["ok"])
        second = self.c.post("/api/buy", json={"plan": "12h"}, headers=self.h).get_json()
        self.assertFalse(second["ok"])
        self.assertEqual(second["error"], "balance")

    def test_six_hour_plan_removed(self):
        self._coins(2)
        r = self.c.post("/api/buy", json={"plan": "6h"}, headers=self.h)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["error"], "plan")

    def test_no_human_is_refused(self):
        self._coins(2)
        with self.c.session_transaction() as s:
            s["human_until"] = 0
        self.assertEqual(self.c.post("/api/buy", json={"plan": "12h"}, headers=self.h).status_code, 403)

    def test_issuance_failure_refunds(self):
        self._coins(2)
        with unittest.mock.patch.object(dg, "issue_key", return_value=(None, None)):
            r = self.c.post("/api/buy", json={"plan": "12h"}, headers=self.h).get_json()
        self.assertFalse(r["ok"])
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 2)
