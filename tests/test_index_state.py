# tests/test_index_state.py
import unittest, unittest.mock
from tests.helpers import dg, MemoryStore, make_human

class IndexState(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()
        make_human(self.c)

    def _boot(self, html):
        import json, re
        return json.loads(re.search(r'id="boot"[^>]*>(.*?)</script>', html, re.S).group(1))

    def test_balance_and_left_in_boot(self):
        dg.store.season_credit("dev", "shrinkme", 1000, 900)
        with self.c.session_transaction() as s:
            s["d"] = "dev"
        with unittest.mock.patch.object(dg, "now_ts", return_value=1100):
            boot = self._boot(self.c.get("/").get_data(as_text=True))
        self.assertIn("season", boot)
        self.assertEqual(boot["season"]["balance"], 1)

    def test_state_endpoint_has_season(self):
        with self.c.session_transaction() as s:
            s["d"] = "dev"
        self.assertIn("season", self.c.get("/api/state").get_json())

    def test_public_website_shows_maintenance_and_points_to_bot(self):
        old = dg.SITE_MAINTENANCE
        dg.SITE_MAINTENANCE = True
        try:
            response = self.c.get("/")
            self.assertEqual(response.status_code, 503)
            html = response.get_data(as_text=True)
            self.assertIn("Under maintenance", html)
            self.assertIn("Use our bot @Dark_Ghost_Key_bot", html)
            self.assertIn("https://t.me/Dark_Ghost_Key_bot", html)
            self.assertIn("https://t.me/darkff62", html)
            self.assertEqual(self.c.get("/buy").status_code, 503)
            self.assertEqual(self.c.get("/api/start").status_code, 503)
            blocked = self.c.post("/api/start", json={})
            self.assertEqual(blocked.status_code, 503)
            self.assertEqual(blocked.get_json()["error"], "maintenance")
            self.assertEqual(self.c.get("/health").status_code, 200)
            self.assertEqual(self.c.get("/api/verify?key=nope").status_code, 200)
            self.assertEqual(self.c.get("/react/health").status_code, 200)
        finally:
            dg.SITE_MAINTENANCE = old

    def test_website_welcome_dialog_links(self):
        with self.c.session_transaction() as s:
            s["d"] = "dev"
        html = self.c.get("/").get_data(as_text=True)
        self.assertIn('id="welcome"', html)
        self.assertIn("Official Channel", html)
        self.assertIn("GetKey Bot", html)
        self.assertIn("https://t.me/darkff62", html)
        self.assertIn("https://t.me/Dark_Ghost_Key_bot", html)
        self.assertIn("dg_welcome_v1", self.c.get("/static/app.js").get_data(as_text=True))

    def test_failure_note_is_rendered(self):
        with self.c.session_transaction() as s:
            s["d"] = "dev"; s["error"] = "unconfirmed"
        html = self.c.get("/").get_data(as_text=True)
        self.assertIn("We couldn't confirm the sponsor", html)
        self.assertIn(
            "This protection prevents bots, fraud and illegal bypass methods. "
            "If you are a legitimate user, please try clearing your browser data "
            "and try again, or report it in our Telegram.",
            html,
        )
        self.assertIn("Join Telegram", html)
        self.assertIn("Try again", html)
