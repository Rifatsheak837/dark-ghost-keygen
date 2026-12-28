# tests/test_skip.py
import unittest
import time
from tests.helpers import dg, MemoryStore


class SkipLinks(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()

    def test_skip1_accepted_and_sets_session(self):
        r = self.c.get("/skip1/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Request has been accepted", r.get_data(as_text=True))
        with self.c.session_transaction() as s:
            self.assertEqual(s.get("skip"), 1)
            self.assertGreater(s.get("skip_until", 0), int(time.time()))
        self.assertEqual(dg.SKIP_TTL_SECONDS, 60)

    def test_skip2_sets_two(self):
        r = self.c.get("/skip2/")
        self.assertIn("Request has been accepted", r.get_data(as_text=True))
        with self.c.session_transaction() as s:
            self.assertEqual(s.get("skip"), 2)

    def test_skip0_resets(self):
        self.c.get("/skip2/")
        self.c.get("/skip0/")
        with self.c.session_transaction() as s:
            self.assertIn(s.get("skip"), (None, 0))
            self.assertIsNone(s.get("skip_until"))

    def test_skip_rejected_when_disabled(self):
        old = dg.SKIP_ENABLED
        dg.SKIP_ENABLED = False
        try:
            r = self.c.get("/skip1/")
            self.assertEqual(r.status_code, 403)
            self.assertIn("Request has been rejected", r.get_data(as_text=True))
            with self.c.session_transaction() as s:
                self.assertIsNone(s.get("skip"))
        finally:
            dg.SKIP_ENABLED = old

    def test_skip_selects_second_and_third_provider(self):
        self.assertEqual(dg.next_ad_link(set(), 1, 0)[1], "vplink")
        self.assertEqual(dg.next_ad_link(set(), 2, 0)[1], "arolinks")
        self.assertEqual(dg.next_ad_link(set(), 1, 3600)[1], "arolinks")
        self.assertEqual(dg.next_ad_link(set(), 2, 3600)[1], "vplink")

    def test_skip_page_not_turnstile_gated(self):
        html = self.c.get("/skip1/").get_data(as_text=True)
        self.assertNotIn("Performing security verification", html)

    def test_start_respects_session_skip(self):
        with self.c.session_transaction() as s:
            s["human_until"] = 10 ** 12
            s["human_ip"] = "1.2.3.4"
            s["d"] = "dev"
            s["skip"] = 1
            s["skip_until"] = int(time.time()) + 60
        r = self.c.post("/api/start", headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertTrue(r.get_json()["ok"])
        with self.c.session_transaction() as s:
            cid = s["pending"]
        self.assertIn(dg.store.challenge_get(cid)[2], ("vplink", "arolinks"))

    def test_skip_expires_after_a_minute(self):
        with self.c.session_transaction() as s:
            s["human_until"] = 10 ** 12
            s["human_ip"] = "1.2.3.4"
            s["d"] = "dev"
            s["skip"] = 1
            s["skip_until"] = int(time.time()) - 5
        r = self.c.post("/api/start", headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertTrue(r.get_json()["ok"])
        with self.c.session_transaction() as s:
            cid = s["pending"]
        self.assertEqual(dg.store.challenge_get(cid)[2], "shrinkme")


if __name__ == "__main__":
    unittest.main()
