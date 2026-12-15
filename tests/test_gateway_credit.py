# tests/test_gateway_credit.py
import unittest
from tests.helpers import dg, MemoryStore

class GatewayCredit(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()

    def _challenge(self, provider):
        dg.store.challenge_add("cid1", "1.2.3.4", "dev", provider, 0, 10 ** 12)
        with self.c.session_transaction() as s:
            s["pending"] = "cid1"; s["d"] = "dev"

    def test_referer_return_credits_one(self):
        self._challenge("gplinks")
        r = self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                               "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_no_referer_cross_site_is_rejected(self):
        self._challenge("vplink")
        r = self.c.get("/g/testgate", headers={"Sec-Fetch-Site": "cross-site",
                                               "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(dg.store.season_get("dev", dg.now_ts()))

    def test_repeat_provider_credits_zero(self):
        self._challenge("gplinks")
        self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self._challenge("gplinks")  # offered the same provider again
        self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_repeat_provider_does_not_advance_daily_counter(self):
        ip = "1.2.3.4"
        self.assertIsNone(dg.store.rate_get(ip))
        self._challenge("gplinks")
        self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                           "CF-Connecting-IP": ip})
        self.assertEqual(dg.store.rate_get(ip)[1], 1)
        self._challenge("gplinks")  # offered the same provider again
        self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                           "CF-Connecting-IP": ip})
        # A repeat earns nothing and burns no daily slot.
        self.assertEqual(dg.store.rate_get(ip)[1], 1)

    def test_offered_provider_mismatch_is_rejected(self):
        self._challenge("shrtfly")
        r = self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                               "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(dg.store.season_get("dev", dg.now_ts()))

    def test_used_challenge_does_not_credit_again(self):
        self._challenge("gplinks")
        self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        with self.c.session_transaction() as s:
            s["pending"] = "cid1"  # replay the same, now-deleted challenge
        self.c.get("/g/testgate", headers={"Referer": "https://gplinks.co/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)
