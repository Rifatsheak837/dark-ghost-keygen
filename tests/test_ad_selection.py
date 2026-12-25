# tests/test_ad_selection.py
import unittest
from tests.helpers import dg

class AdSelection(unittest.TestCase):
    def test_host_maps_to_provider(self):
        self.assertEqual(dg.provider_for_host("shrtslug.biz"), "shrtfly")
        self.assertEqual(dg.provider_for_host("www.vplink.in"), "vplink")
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
            "vplink.in": "vplink", "vplink.co": "vplink",
        })
        self.assertEqual(
            set(dg.PROVIDER_HOSTS.values()),
            {"shrtfly", "shrinkme", "vplink"},
        )

    def test_next_link_skips_done_providers(self):
        url, name = dg.next_ad_link({"shrinkme", "vplink"})
        self.assertEqual(name, "arolinks")
        url, name = dg.next_ad_link({"vplink", "arolinks"})
        self.assertEqual(name, "shrinkme")

    def test_next_link_falls_back_when_all_done(self):
        url, name = dg.next_ad_link({"shrinkme", "vplink", "arolinks"})
        self.assertIn(name, {"shrinkme", "vplink", "arolinks"})

    def test_tiers(self):
        self.assertEqual(dg.KEY_TIERS, {
            "6h": (6, 1), "12h": (12, 2), "24h": (24, 3),
        })
        self.assertEqual((dg.SEASON_TTL_SECONDS, dg.MANAGED_KEY_TTL_SECONDS), (900, 900))

    def test_fixed_order_shrinkme_vplink_arolinks(self):
        old = dg.SWAP_SHRINKME_VPLINK
        dg.SWAP_SHRINKME_VPLINK = False
        try:
            self.assertEqual(
                [n for _, n in dg.ad_links(now=0)],
                ["shrinkme", "vplink", "arolinks"])
            self.assertEqual(dg.next_ad_link(set(), 0, 0)[1], "shrinkme")
            # The old hourly flag cannot change the fixed order.
            dg.SWAP_SHRINKME_VPLINK = True
            self.assertEqual(
                [n for _, n in dg.ad_links(now=0)],
                ["shrinkme", "vplink", "arolinks"])
            self.assertEqual(
                [n for _, n in dg.ad_links(now=3600)],
                ["shrinkme", "vplink", "arolinks"])
            self.assertEqual(dg.next_ad_link(set(), 0, 3600)[1], "shrinkme")
        finally:
            dg.SWAP_SHRINKME_VPLINK = old
