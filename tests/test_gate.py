# tests/test_gate.py
import unittest
from tests.helpers import dg, MemoryStore, make_human


class Gate(unittest.TestCase):
    def setUp(self):
        dg.store = MemoryStore()
        self.c = dg.app.test_client()

    def test_page_requires_turnstile_first(self):
        r = self.c.get("/reset")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Performing security verification", r.get_data(as_text=True))

    def test_every_page_is_gated(self):
        for path in ("/", "/buy", "/contact", "/policy", "/reset", "/manage"):
            html = self.c.get(path).get_data(as_text=True)
            self.assertIn("Performing security verification", html, path)

    def test_verified_page_renders(self):
        make_human(self.c)
        html = self.c.get("/reset").get_data(as_text=True)
        self.assertNotIn("Performing security verification", html)
        self.assertIn("Reset", html)

    def test_api_and_static_are_not_gated(self):
        self.assertEqual(self.c.get("/api/state").status_code, 200)

    def test_gateway_is_not_gated(self):
        # Wrong slug -> 404, not the check page.
        self.assertEqual(self.c.get("/g/not-the-slug").status_code, 404)


if __name__ == "__main__":
    unittest.main()