# tests/test_manage_page.py
import unittest
from tests.helpers import dg, MemoryStore, make_human


class ManagePage(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()
        make_human(self.c)

    def test_buy_renders_packages(self):
        r = self.c.get("/buy")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        for label in ("2h", "12h", "24h"):
            self.assertIn(label, html)
        self.assertNotIn('data-plan="6h"', html)

    def test_buy_lists_live_keys(self):
        dg.store.managed_add("dev", "DARK-AAA", 9999999999, 9999999999)
        with self.c.session_transaction() as s:
            s["d"] = "dev"
        self.assertIn("DARK-AAA", self.c.get("/buy").get_data(as_text=True))

    def test_manage_redirects_to_buy(self):
        r = self.c.get("/manage")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/buy"))

    def test_contact_is_minimal(self):
        r = self.c.get("/contact")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        # No old plan / pricing claims survive on the Contact page.
        self.assertNotIn("$1", html)
        self.assertNotIn("$10", html)
        self.assertNotIn("30-day", html)
        self.assertNotIn("3-day", html)

    def test_season_payload_has_masked_tag(self):
        with self.c.session_transaction() as s:
            s["d"] = "raw-device-id-1234"
        season = self.c.get("/api/state").get_json()["season"]
        self.assertEqual(len(season["tag"]), 4)
        self.assertNotEqual(season["tag"], "raw-device-id-1234")


if __name__ == "__main__":
    unittest.main()
