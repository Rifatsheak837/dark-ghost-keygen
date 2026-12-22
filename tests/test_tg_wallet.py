import unittest

from wallet import Wallet


class FakeFirebase:
    """In-memory stand-in for the Firebase REST calls the wallet makes."""

    enabled = True

    def __init__(self):
        self.data = {}

    def _get(self, path):
        node = self.data
        if not path:
            return node
        for part in path.split("/"):
            if not isinstance(node, dict):
                return None
            node = node.get(part)
            if node is None:
                return None
        return node

    def _set(self, path, value):
        parts = [p for p in path.split("/") if p]
        if not parts:
            return
        node = self.data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        if value is None:
            node.pop(parts[-1], None)
        else:
            node[parts[-1]] = value

    def _call(self, method, path, payload=None, timeout=8):
        if method == "GET":
            return self._get(path.strip("/"))
        if method == "PATCH":
            for key, value in (payload or {}).items():
                self._set(key.strip("/"), value)
            return None
        if method == "PUT":
            self._set(path.strip("/"), payload)
            return payload
        if method == "DELETE":
            self._set(path.strip("/"), None)
            return None
        raise AssertionError("unexpected method " + method)


class WalletTests(unittest.TestCase):
    def setUp(self):
        self.wallet = Wallet(FakeFirebase(), node="darkghostTg")

    def test_credit_once_per_provider(self):
        balance, credited, status = self.wallet.credit("1", "shrinkme", 1000)
        self.assertEqual((balance, credited, status), (1, True, "ok"))
        balance, credited, status = self.wallet.credit("1", "shrinkme", 1001)
        self.assertEqual((balance, credited, status), (1, False, "repeat"))
        balance, credited, status = self.wallet.credit("1", "vplink", 1002)
        self.assertEqual((balance, credited, status), (2, True, "ok"))

    def test_three_tasks_then_twelve_hour_rest(self):
        now = 10_000
        for provider in ("shrinkme", "vplink", "shrtfly"):
            _balance, credited, _status = self.wallet.credit("2", provider, now)
            self.assertTrue(credited)
        status = self.wallet.status("2", now + 1)
        self.assertEqual(status["tasks_total"], 3)
        self.assertEqual(status["task_limit"], 3)
        self.assertEqual(status["tasks_left"], 0)
        self.assertGreater(status["block_seconds_left"], 11 * 3600)
        _balance, credited, result = self.wallet.credit("2", "other", now + 2)
        self.assertEqual(result, "blocked")
        self.assertFalse(credited)
        # The round resets exactly 12 hours after its first task.
        later = now + 12 * 3600 + 5
        balance, credited, result = self.wallet.credit("2", "shrinkme", later)
        self.assertEqual((balance, credited, result), (4, True, "ok"))

    def test_one_task_still_resets_after_twelve_hours(self):
        start = 20_000
        _balance, credited, result = self.wallet.credit("6", "shrinkme", start)
        self.assertEqual((credited, result), (True, "ok"))
        # Still the same round after 11 hours: the used task is remembered.
        status = self.wallet.status("6", start + 11 * 3600)
        self.assertEqual(status["tasks_window"], 1)
        self.assertEqual(status["tasks_left"], 2)
        # After 12 hours the round resets even though only one task was done.
        status = self.wallet.status("6", start + 12 * 3600)
        self.assertEqual(status["tasks_window"], 0)
        self.assertEqual(status["tasks_left"], 3)
        self.assertEqual(status["block_seconds_left"], 0)
        balance, credited, result = self.wallet.credit(
            "6", "shrinkme", start + 12 * 3600 + 1)
        self.assertEqual((balance, credited, result), (2, True, "ok"))

    def test_round_resets_twelve_hours_after_first_task(self):
        start = 30_000
        self.wallet.credit("8", "shrinkme", start)
        self.wallet.credit("8", "shrtfly", start + 4 * 3600)
        _balance, credited, _status = self.wallet.credit(
            "8", "vplink", start + 6 * 3600)
        self.assertTrue(credited)
        # Blocked until start + 12h, not 12h after the third task.
        status = self.wallet.status("8", start + 6 * 3600 + 1)
        self.assertEqual(status["block_seconds_left"], 6 * 3600 - 1)
        fresh = start + 12 * 3600
        self.assertEqual(self.wallet.status("8", fresh)["tasks_left"], 3)
        balance, credited, result = self.wallet.credit("8", "shrinkme", fresh)
        self.assertEqual((balance, credited, result), (4, True, "ok"))

    def test_spend_and_refund(self):
        self.wallet.credit("3", "shrinkme", 100)
        self.assertTrue(self.wallet.spend("3", 1, 101))
        self.assertEqual(self.wallet.balance("3"), 0)
        self.assertFalse(self.wallet.spend("3", 1, 102))
        self.wallet.refund("3", 1, 103)
        self.assertEqual(self.wallet.balance("3"), 1)

    def test_link_is_single_use_and_signed(self):
        token = self.wallet.make_link("4", 500, "secret", ttl=600)
        self.assertEqual(self.wallet.consume_link(token, 501, "secret"), "4")
        self.assertIsNone(self.wallet.consume_link(token, 502, "secret"))
        other = self.wallet.make_link("4", 503, "secret", ttl=600)
        self.assertIsNone(self.wallet.consume_link(other, 504, "wrong"))
        self.assertIsNone(self.wallet.consume_link(other, 2000, "secret"))

    def test_task_link_can_reopen_until_ttl(self):
        token = self.wallet.make_link("4", 500, "secret", ttl=600)
        self.assertEqual(self.wallet.open_task_link(token, 501, "secret"), "4")
        self.assertEqual(self.wallet.open_task_link(token, 502, "secret"), "4")
        self.assertIsNone(self.wallet.open_task_link(token, 1200, "secret"))
        self.assertIsNone(self.wallet.open_task_link(token, 501, "wrong"))

    def test_prune_links(self):
        self.wallet.make_link("5", 100, "secret", ttl=1)
        self.assertEqual(self.wallet.prune_links(100 + 3600 + 2), 1)
        self.assertFalse(self.wallet._get("links"))

    def test_abuse_block_after_five_messages(self):
        for i in range(4):
            self.assertFalse(self.wallet.bump_abuse("9", 1000 + i))
        self.assertTrue(self.wallet.bump_abuse("9", 1005))
        self.assertTrue(self.wallet.abuse_blocked("9", 1006))
        self.assertFalse(self.wallet.abuse_blocked("9", 1005 + 1800 + 1))
        self.assertFalse(self.wallet.bump_abuse("9", 1005 + 1800 + 2))

    def test_keys_list_and_expiry_cleanup(self):
        self.wallet.add_key("7", "DARK-AAA", "6h", 6, 1000, 4600)
        self.wallet.add_key("7", "DARK-BBB", "24h", 24, 1000, 100000)
        active = self.wallet.list_keys("7", 2000)
        self.assertEqual([row["key"] for row in active], ["DARK-AAA", "DARK-BBB"])
        active = self.wallet.list_keys("7", 5000)
        self.assertEqual([row["key"] for row in active], ["DARK-BBB"])
        self.assertIsNone(self.wallet._get("keys/7/DARK-AAA"))

    def test_referral_flow_and_idempotency(self):
        self.wallet.touch("100", "Ref", "referrer", 1000)
        code = self.wallet.ensure_ref_code("100")
        self.assertRegex(code, r"^\d{12}[a-z]+$")

        # an existing user can never be referred
        self.wallet.touch("200", "Old", "olduser", 1000)
        self.assertFalse(self.wallet.is_new_user("200"))
        self.assertFalse(self.wallet.attach_referral("200", code, 1001))
        self.assertIsNone(self.wallet.complete_referral("200", 1002))

        # a new user through the link (attach happens before the first touch)
        self.assertTrue(self.wallet.is_new_user("300"))
        self.assertTrue(self.wallet.attach_referral("300", code, 1001))
        self.wallet.touch("300", "New", "newuser", 1000)
        self.assertFalse(self.wallet.attach_referral("100", code, 1001))  # self
        result = self.wallet.complete_referral("300", 1002)
        self.assertEqual(result["reward"], 0.5)
        self.assertEqual(self.wallet.balance("300"), 0.5)
        self.assertEqual(self.wallet.balance("100"), 0.5)
        self.assertEqual(self.wallet.referral_info("100")["referrals"], 1)

        # no double reward, no second referrer
        self.assertIsNone(self.wallet.complete_referral("300", 1003))
        self.assertFalse(self.wallet.attach_referral("300", code, 1004))
        self.assertEqual(self.wallet.balance("100"), 0.5)
        info = self.wallet.referral_info("300")
        self.assertEqual(info["referred_by"], "100")
        self.assertEqual(info["referred_by_username"], "referrer")

        # two referrals = 1 DGC for the referrer
        self.assertTrue(self.wallet.attach_referral("400", code, 2001))
        self.wallet.touch("400", "New2", "new2", 2000)
        self.wallet.complete_referral("400", 2002)
        self.assertEqual(self.wallet.balance("100"), 1.0)
        self.assertEqual(self.wallet.referral_info("100")["referrals"], 2)

    def test_referral_is_direct_only_no_upline(self):
        # A (1000) refers B (2000)
        self.wallet.touch("1000", "A", "user_a", 100)
        code_a = self.wallet.ensure_ref_code("1000")
        self.assertTrue(self.wallet.attach_referral("2000", code_a, 101))
        self.wallet.touch("2000", "B", "user_b", 102)
        first = self.wallet.complete_referral("2000", 103)
        self.assertEqual(first["referrer"], "1000")
        self.assertEqual(self.wallet.balance("1000"), 0.5)
        self.assertEqual(self.wallet.balance("2000"), 0.5)

        # B refers C (3000)
        code_b = self.wallet.ensure_ref_code("2000")
        self.assertTrue(self.wallet.attach_referral("3000", code_b, 104))
        self.wallet.touch("3000", "C", "user_c", 105)
        second = self.wallet.complete_referral("3000", 106)
        self.assertEqual(second["referrer"], "2000")

        # C pays B only; A (the upline) gets nothing
        self.assertEqual(self.wallet.balance("3000"), 0.5)
        self.assertEqual(self.wallet.balance("2000"), 1.0)
        self.assertEqual(self.wallet.balance("1000"), 0.5)
        self.assertEqual(self.wallet.referral_info("1000")["referrals"], 1)
        self.assertEqual(self.wallet.referral_info("2000")["referrals"], 1)
        self.assertEqual(self.wallet.referral_info("3000")["referred_by"], "2000")
        history_a = [row for row in self.wallet.history("1000", limit=10)
                     if row.get("reason") == "referral"]
        self.assertEqual(len(history_a), 1)

    def test_rotate_referral_code_drops_old_pending(self):
        code = self.wallet.ensure_ref_code("100")
        self.assertTrue(self.wallet.attach_referral("200", code, 1000))
        self.assertIsNotNone(self.wallet._get("pending/200"))
        new_code = self.wallet.rotate_ref_code("100", 1005)
        self.assertNotEqual(code, new_code)
        self.assertIsNone(self.wallet._get("refcodes/%s" % code))
        self.assertIsNone(self.wallet._get("pending/200"))
        self.assertFalse(self.wallet.attach_referral("300", code, 1010))

    def test_prune_pending_clears_after_three_hours(self):
        code = self.wallet.ensure_ref_code("100")
        self.assertTrue(self.wallet.attach_referral("200", code, 1000))
        self.assertTrue(self.wallet.attach_referral("300", code, 1000 + 3 * 3600 - 10))
        # Still inside the 3h window: preserved.
        self.assertEqual(self.wallet.prune_pending(1000 + 3600), 0)
        self.assertIsNotNone(self.wallet._get("pending/200"))
        # Entry at 1000 is now 3h old; entry at 300 is almost 3h old.
        self.assertEqual(self.wallet.prune_pending(1000 + 3 * 3600), 1)
        self.assertIsNone(self.wallet._get("pending/200"))
        self.assertIsNotNone(self.wallet._get("pending/300"))
        self.assertEqual(self.wallet.prune_pending(1000 + 6 * 3600), 1)
        self.assertIsNone(self.wallet._get("pending/300"))

    def test_stale_pending_never_pays(self):
        code = self.wallet.ensure_ref_code("100")
        self.assertTrue(self.wallet.attach_referral("200", code, 1000))
        self.assertIsNone(self.wallet.complete_referral("200", 1000 + 3 * 3600))
        self.assertIsNone(self.wallet._get("pending/200"))
        self.assertEqual(self.wallet.balance("100"), 0)
        self.assertEqual(self.wallet.balance("200"), 0)

    def test_referral_code_must_be_alphanumeric(self):
        self.wallet.touch("100", "Ref", "referrer", 1000)
        self.assertFalse(self.wallet.attach_referral("200", "../accounts/100", 1001))
        self.assertFalse(self.wallet.attach_referral("201", "bad/code", 1001))


if __name__ == "__main__":
    unittest.main()