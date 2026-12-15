# tests/test_return_rules.py
import unittest
from tests.helpers import dg


class ReturnRules(unittest.TestCase):
    def _ctx(self, headers):
        with dg.app.test_request_context("/g/x", headers=headers):
            return dg.return_is_legit()

    def test_headerless_cross_site_is_rejected(self):
        self.assertFalse(self._ctx({"Sec-Fetch-Site": "cross-site"})[0])

    def test_headerless_same_site_is_rejected(self):
        # No flag can relax this: a return with no Referer is never trusted.
        self.assertFalse(self._ctx({"Sec-Fetch-Site": "same-site"})[0])

    def test_headerless_no_metadata_is_rejected(self):
        self.assertFalse(self._ctx({})[0])

    def test_known_provider_referer_passes(self):
        self.assertTrue(self._ctx({"Referer": "https://vplink.in/oQAVic"})[0])

    def test_unknown_referer_rejected(self):
        self.assertFalse(self._ctx({"Referer": "https://example.com/x"})[0])

    def test_unmapped_host_has_no_provider(self):
        self.assertIsNone(dg.provider_for_host(""))
        self.assertIsNone(dg.provider_for_host("example.com"))
