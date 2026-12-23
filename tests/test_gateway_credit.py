# tests/test_gateway_credit.py
import unittest
from tests.helpers import dg, MemoryStore
from tests.test_tg_wallet import FakeFirebase
from wallet import Wallet

BROWSER = {
    "Sec-Fetch-Site": "cross-site",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/150.0.0.0 Mobile Safari/537.36",
}

class GatewayCredit(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()

    def _challenge(self, provider, age=10):
        now = dg.now_ts()
        dg.store.challenge_add("cid1", "1.2.3.4", "dev", provider, now - age, now + 10 ** 6)
        with self.c.session_transaction() as s:
            s["pending"] = "cid1"; s["d"] = "dev"

    def test_referer_return_credits_one(self):
        self._challenge("shrinkme")
        r = self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                               "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_no_referer_browser_navigation_credits(self):
        self._challenge("shrtfly")
        r = self.c.get("/g/testgate", headers={**BROWSER, "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_no_referer_vplink_credits(self):
        self._challenge("vplink")
        r = self.c.get("/g/testgate", headers={**BROWSER, "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_headerless_on_referer_provider_is_rejected(self):
        # ShrinkMe genuinely sends a Referer; headerless is a bypass.
        self._challenge("shrinkme")
        self.c.get("/g/testgate", headers={**BROWSER, "CF-Connecting-IP": "1.2.3.4"})
        self.assertIsNone(dg.store.season_get("dev", dg.now_ts()))

    def test_shrtfly_accepts_return_without_referer_or_browser_headers(self):
        self._challenge("shrtfly")
        r = self.c.get("/g/testgate", headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["Location"], "/")
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_no_referer_shrtfly_late_still_credits(self):
        self._challenge("shrtfly", age=400)
        self.c.get("/g/testgate", headers={**BROWSER, "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_unmapped_browser_referer_credits(self):
        # e.g. the Android Google app opening the shortener.
        self._challenge("shrinkme")
        headers = {**BROWSER, "CF-Connecting-IP": "1.2.3.4",
                   "Referer": "android-app://com.google.android.googlequicksearchbox/"}
        r = self.c.get("/g/testgate", headers=headers)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_challenge_device_owns_the_credit(self):
        self._challenge("shrinkme")
        with self.c.session_transaction() as s:
            s["d"] = "other-device"
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)
        self.assertIsNone(dg.store.season_get("other-device", dg.now_ts()))

    def test_repeat_provider_credits_zero(self):
        self._challenge("shrinkme")
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self._challenge("shrinkme")  # offered the same provider again
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_repeat_provider_does_not_advance_daily_counter(self):
        ip = "1.2.3.4"
        self.assertIsNone(dg.store.rate_get(ip))
        self._challenge("shrinkme")
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": ip})
        self.assertEqual(dg.store.rate_get(ip)[1], 1)
        self._challenge("shrinkme")  # offered the same provider again
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": ip})
        # A repeat earns nothing and burns no daily slot.
        self.assertEqual(dg.store.rate_get(ip)[1], 1)

    def test_offered_provider_mismatch_is_rejected_for_strict_provider(self):
        self._challenge("shrinkme")
        r = self.c.get("/g/testgate", headers={"Referer": "https://shrtslug.biz/x",
                                               "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(dg.store.season_get("dev", dg.now_ts()))

    def test_used_challenge_does_not_credit_again(self):
        self._challenge("shrinkme")
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        with self.c.session_transaction() as s:
            s["pending"] = "cid1"  # replay the same, now-deleted challenge
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)

    def test_stale_bot_session_does_not_hijack_website_return(self):
        old_wallet = dg.wallet
        dg.wallet = Wallet(FakeFirebase(), node="darkghostTg")
        try:
            self._challenge("shrinkme")
            with self.c.session_transaction() as s:
                s["tg_id"] = "123"  # left over from an earlier bot task
            r = self.c.get("/g/testgate", headers={
                "Referer": "https://shrinki.cc/x",
                "CF-Connecting-IP": "1.2.3.4",
            })
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r.headers["Location"], "/")
            self.assertEqual(dg.store.season_get("dev", dg.now_ts())[0], 1)
            self.assertEqual(dg.wallet.balance("123"), 0)
        finally:
            dg.wallet = old_wallet
