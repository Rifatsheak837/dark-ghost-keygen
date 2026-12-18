# tests/test_ad_selection.py
import unittest
from tests.helpers import dg

class AdSelection(unittest.TestCase):
    def test_host_maps_to_provider(self):
        self.assertEqual(dg.provider_for_host("shrtslug.biz"), "shrtfly")
        self.assertEqual(dg.provider_for_host("www.gplinks.co"), "gplinks")
        self.assertIsNone(dg.provider_for_host("example.com"))

    def test_unmapped_host_is_none(self):
        self.assertIsNone(dg.provider_for_host(""))
        self.assertIsNone(dg.provider_for_host("example.com"))

    def test_known_host_keeps_its_own_provider(self):
        # A known host maps to its own provider, never the offered one.
        self.assertEqual(dg.provider_for_host("shrinki.cc"), "shrinkme")
        self.assertEqual(dg.provider_for_host("shrtslug.biz"), "shrtfly")

    def test_provider_hosts_covers_the_expected_set(self):
        self.assertEqual(dg.PROVIDER_HOSTS, {
            "shrtfly.com": "shrtfly", "shrtslug.biz": "shrtfly", "stfly.me": "shrtfly",
            "shrtfly.net": "shrtfly", "napmap.net": "shrtfly",
            "shrinkme.io": "shrinkme", "shrinki.cc": "shrinkme", "shrinke.me": "shrinkme",
            "shrinkme.click": "shrinkme", "themezon.net": "shrinkme",
            "gplinks.co": "gplinks", "gplinks.in": "gplinks", "gplink.in": "gplinks",
            "gplinks.com": "gplinks",
            "vplink.in": "vplink", "vplink.co": "vplink",
        })
        self.assertEqual(
            set(dg.PROVIDER_HOSTS.values()),
            {"shrtfly", "shrinkme", "gplinks", "vplink"},
        )

    def test_next_link_skips_done_providers(self):
        url, name = dg.next_ad_link({"shrtfly", "shrinkme"})
        self.assertEqual(name, "vplink")

    def test_next_link_falls_back_when_all_done(self):
        url, name = dg.next_ad_link({"shrtfly", "shrinkme", "gplinks", "vplink"})
        self.assertIn(name, {"shrtfly", "shrinkme", "gplinks", "vplink"})

    def test_tiers(self):
        self.assertEqual(dg.KEY_TIERS, {
            "6h": (6, 1), "12h": (12, 2), "18h": (18, 3), "24h": (24, 4),
        })
        self.assertEqual((dg.SEASON_TTL_SECONDS, dg.MANAGED_KEY_TTL_SECONDS), (900, 900))

    def test_hourly_swap_of_shrinkme_and_vplink(self):
        old = dg.SWAP_SHRINKME_VPLINK
        dg.SWAP_SHRINKME_VPLINK = True
        try:
            self.assertEqual(
                [n for _, n in dg.ad_links(now=0)],
                ["shrinkme", "shrtfly", "vplink", "gplinks"])
            self.assertEqual(
                [n for _, n in dg.ad_links(now=3600)],
                ["vplink", "shrtfly", "shrinkme", "gplinks"])
            self.assertEqual(
                [n for _, n in dg.ad_links(now=7200)],
                ["shrinkme", "shrtfly", "vplink", "gplinks"])
            self.assertEqual(dg.next_ad_link(set(), 0, 3600)[1], "vplink")
        finally:
            dg.SWAP_SHRINKME_VPLINK = old
