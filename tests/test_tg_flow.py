import os
import time
import unittest

from tests.helpers import dg, MemoryStore, make_human
from tests.test_tg_wallet import FakeFirebase
from wallet import Wallet
import telegram_bot

BROWSER = {
    "Sec-Fetch-Site": "cross-site",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/150.0.0.0 Mobile Safari/537.36",
}


class TelegramFlow(unittest.TestCase):
    def setUp(self):
        os.environ["TELEGRAM_LINK_SECRET"] = "link-secret"
        os.environ["TELEGRAM_WEBHOOK_SECRET"] = "webhook-secret"
        dg.store = MemoryStore()
        dg.wallet = Wallet(FakeFirebase(), node="darkghostTg")
        self.c = dg.app.test_client()

    def _session(self, **values):
        with self.c.session_transaction() as sess:
            sess.update(values)

    def _challenge(self, provider="shrinkme", device="tg:123"):
        now = dg.now_ts()
        dg.store.challenge_add("cid1", "1.2.3.4", device, provider, now - 5, now + 10 ** 6)
        self._session(pending="cid1")

    def test_link_binds_session_and_credits_wallet(self):
        now = dg.now_ts()
        token = dg.wallet.make_link("123", now, "link-secret", ttl=600)
        response = self.c.get("/tg/" + token)
        self.assertEqual(response.status_code, 302)
        with self.c.session_transaction() as sess:
            self.assertEqual(sess.get("tg_id"), "123")

        make_human(self.c)
        body = self.c.get("/").get_data(as_text=True)
        self.assertIn("data-persistent=\"1\"", body)
        self.assertIn("Saved", body)

        self._challenge()
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.wallet.balance("123"), 1)
        # The secure per-IP daily cap is not used for Telegram users.
        self.assertIsNone(dg.store.rate_get("1.2.3.4"))

    def test_buy_spends_wallet_and_issues_key(self):
        now = dg.now_ts()
        dg.wallet.credit("123", "shrinkme", now)
        self._session(tg_id="123", human_until=now + 600, human_ip="1.2.3.4")
        response = self.c.post("/api/buy", json={"plan": "6h"},
                               headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["key"].startswith("DARK-"))
        self.assertEqual(dg.wallet.balance("123"), 0)
        self.assertIsNotNone(dg.store.key_get(data["key"]))

    def test_webhook_rejects_wrong_secret(self):
        response = self.c.post("/tg/webhook", json={},
                               headers={"X-Telegram-Bot-Api-Secret-Token": "nope"})
        self.assertEqual(response.status_code, 403)

    def test_commands_and_block(self):
        original = telegram_bot.tg_api
        calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "member"}}
            return {"ok": True}

        telegram_bot.tg_api = fake_api
        try:
            update = {
                "message": {
                    "message_id": 1,
                    "chat": {"id": 9},
                    "from": {"id": 123, "first_name": "Test", "username": "tester"},
                    "text": "/getkey",
                }
            }
            response = self.c.post("/tg/webhook", json=update,
                                   headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sum(1 for m, _ in calls if m == "getChatMember"), 3)
            sent = [p for m, p in calls if m == "sendMessage"]
            self.assertTrue(sent)
            self.assertIn("/tg/", sent[-1]["reply_markup"]["inline_keyboard"][0][0]["url"])

            calls.clear()
            dg.wallet.credit("123", "shrinkme", dg.now_ts())
            profile = {
                "message": {
                    "message_id": 2,
                    "chat": {"id": 9},
                    "from": {"id": 123, "first_name": "Test", "username": "tester"},
                    "text": "/profile",
                }
            }
            self.c.post("/tg/webhook", json=profile,
                        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            text = [p for m, p in calls if m == "sendMessage"][-1]["text"]
            self.assertIn("DGC: 1", text)
            self.assertIn("Tasks completed: 1", text)

            calls.clear()
            dg.wallet._patch({"accounts/123/blocked_until": dg.now_ts() + 3600})
            self.c.post("/tg/webhook", json=profile,
                        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            text = [p for m, p in calls if m == "sendMessage"][-1]["text"]
            self.assertIn("Come back in", text)
        finally:
            telegram_bot.tg_api = original

    def test_join_required(self):
        original = telegram_bot.tg_api
        calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "left"}}
            return {"ok": True}

        telegram_bot.tg_api = fake_api
        try:
            update = {
                "message": {
                    "message_id": 3,
                    "chat": {"id": 9},
                    "from": {"id": 123, "first_name": "Test"},
                    "text": "/start",
                }
            }
            self.c.post("/tg/webhook", json=update,
                        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            sent = [p for m, p in calls if m == "sendMessage"]
            self.assertTrue(sent)
            self.assertIn("Please join all our official channels", sent[-1]["text"])
            self.assertTrue(sent[-1]["reply_markup"]["inline_keyboard"])
        finally:
            telegram_bot.tg_api = original


if __name__ == "__main__":
    unittest.main()