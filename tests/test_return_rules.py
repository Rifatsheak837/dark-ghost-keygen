# tests/test_return_rules.py
import unittest
from tests.helpers import dg

# What a real Chrome top-level navigation sends (ShrtFly-style headerless return).
BROWSER = {
    "Sec-Fetch-Site": "cross-site",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/150.0.0.0 Mobile Safari/537.36",
}


class ReturnRules(unittest.TestCase):
    def _ctx(self, headers):
        with dg.app.test_request_context("/g/x", headers=headers):
            return dg.return_is_legit()

    def test_headerless_browser_navigation_is_allowed(self):
        self.assertTrue(self._ctx(BROWSER)[0])

    def test_headerless_without_browser_headers_is_rejected(self):
        # A bare HTTP client / link resolver: no Mode/Dest/Accept.
        self.assertFalse(self._ctx({"Sec-Fetch-Site": "cross-site"})[0])

    def test_headerless_no_metadata_is_rejected(self):
        self.assertFalse(self._ctx({})[0])

    def test_unmapped_browser_referer_is_allowed(self):
        headers = dict(BROWSER)
        headers["Referer"] = "android-app://com.google.android.googlequicksearchbox/"
        self.assertTrue(self._ctx(headers)[0])

    def test_site_none_is_rejected(self):
        headers = dict(BROWSER)
        headers["Sec-Fetch-Site"] = "none"
        self.assertFalse(self._ctx(headers)[0])

    def test_known_provider_referer_passes(self):
        self.assertTrue(self._ctx({"Referer": "https://vplink.in/oQAVic"})[0])

    def test_unknown_referer_rejected(self):
        self.assertFalse(self._ctx({"Referer": "https://example.com/x"})[0])

    def test_unmapped_host_has_no_provider(self):
        self.assertIsNone(dg.provider_for_host(""))
        self.assertIsNone(dg.provider_for_host("example.com"))