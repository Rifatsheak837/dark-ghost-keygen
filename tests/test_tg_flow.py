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
        self.assertNotIn('data-persistent="1"', body)

        self._challenge()
        self.c.get("/g/testgate", headers={"Referer": "https://shrinki.cc/x",
                                           "CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(dg.wallet.balance("123"), 1)
        # Website and Telegram flows do not use a daily cap row.
        self.assertIsNone(dg.store.rate_get("1.2.3.4"))

    def test_bot_buy_spends_wallet_and_issues_key(self):
        now = dg.now_ts()
        dg.wallet.credit("123", "shrinkme", now)
        result = dg.tg_buy_key("123", "2h", now)
        self.assertTrue(result["ok"])
        self.assertTrue(result["key"].startswith("DARK-"))
        self.assertEqual(dg.wallet.balance("123"), 0)
        self.assertIsNotNone(dg.store.key_get(result["key"]))
        # The website's shop is separate and never spends the bot wallet.
        self._session(tg_id="123", human_until=now + 600, human_ip="1.2.3.4")
        response = self.c.post("/api/buy", json={"plan": "12h"},
                               headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(response.status_code, 409)
        # The 6-hour plan is no longer offered by the bot.
        self.assertEqual(dg.tg_buy_key("123", "6h", now)["error"], "plan")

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
            self.assertIn("Tasks total: 1", text)
            self.assertIn("Tasks this round: 1/3", text)
            self.assertIn("Tasks left: 2", text)

            now = dg.now_ts()
            dg.wallet._patch({
                "accounts/123/window_start": now,
                "accounts/123/blocked_until": now + 3600,
            })
            calls.clear()
            self.c.post("/tg/webhook", json=profile,
                        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            text = [p for m, p in calls if m == "sendMessage"][-1]["text"]
            self.assertIn("Tasks this round: 1/3", text)
            self.assertIn("Rest:", text)

            calls.clear()
            buy_cmd = {
                "message": {
                    "message_id": 3,
                    "chat": {"id": 9},
                    "from": {"id": 123, "first_name": "Test", "username": "tester"},
                    "text": "/buy",
                }
            }
            self.c.post("/tg/webhook", json=buy_cmd,
                        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            buy_message = [p for m, p in calls if m == "sendMessage"][-1]
            self.assertIn("Choose a key to buy", buy_message["text"])
            self.assertNotIn("Try again in", buy_message["text"])

            calls.clear()
            getkey = {
                "message": {
                    "message_id": 4,
                    "chat": {"id": 9},
                    "from": {"id": 123, "first_name": "Test", "username": "tester"},
                    "text": "/getkey",
                }
            }
            self.c.post("/tg/webhook", json=getkey,
                        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
            text = [p for m, p in calls if m == "sendMessage"][-1]["text"]
            self.assertIn("Try again in", text)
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
            self.assertIn("Join all three official channels", sent[-1]["text"])
            rows = sent[-1]["reply_markup"]["inline_keyboard"]
            self.assertEqual(rows[0][0].get("url"), "https://t.me/darkff62")
            self.assertEqual(rows[-1][0].get("callback_data"), "check")
        finally:
            telegram_bot.tg_api = original

    def test_callback_buttons(self):
        original = telegram_bot.tg_api
        calls = []
        state = {"member": True}

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "member" if state["member"] else "left"}}
            return {"ok": True, "result": {"message_id": 10}}

        telegram_bot.tg_api = fake_api
        headers = {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}
        base = {
            "id": "cb1",
            "from": {"id": 123, "first_name": "Test", "username": "tester"},
            "message": {"message_id": 10, "chat": {"id": 9}},
        }
        try:
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="menu")}, headers=headers)
            self.assertEqual(calls[0][0], "answerCallbackQuery")
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("DARK GHOST GETKEY", edit["text"])
            self.assertEqual(edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "key")

            calls.clear()
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="key")}, headers=headers)
            self.assertEqual(sum(1 for m, _ in calls if m == "getChatMember"), 3)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("/tg/", edit["reply_markup"]["inline_keyboard"][0][0]["url"])
            self.assertIn("within 15 minutes", edit["text"])

            calls.clear()
            state["member"] = False
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="check")}, headers=headers)
            self.assertTrue(any(m == "answerCallbackQuery" and p.get("show_alert") for m, p in calls))
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Join all three official channels", edit["text"])

            calls.clear()
            state["member"] = True
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="check")}, headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertEqual(edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "key")

            calls.clear()
            now = dg.now_ts()
            dg.wallet._patch({
                "accounts/123/window_start": now,
                "accounts/123/blocked_until": now + 3600,
            })
            # Profile and Buy still work during the rest; only Get Key shows the timer.
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="profile")}, headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Profile", edit["text"])
            self.assertIn("Rest:", edit["text"])
            calls.clear()
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="buy")}, headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Choose a key to buy", edit["text"])
            calls.clear()
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="key")}, headers=headers)
            answers = [p for m, p in calls if m == "answerCallbackQuery"]
            self.assertTrue(answers and "Try again in" in answers[-1]["text"])
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Try again in", edit["text"])
        finally:
            telegram_bot.tg_api = original

    def test_buy_callback_and_task_route(self):
        original = telegram_bot.tg_api
        calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "member"}}
            return {"ok": True, "result": {"message_id": 11}}

        telegram_bot.tg_api = fake_api
        headers = {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}
        try:
            now = dg.now_ts()
            token = dg.wallet.make_link("321", now, "link-secret", ttl=600)
            response = self.c.get("/tg/task/" + token)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.headers["Location"].startswith("http"))
            with self.c.session_transaction() as sess:
                self.assertEqual(sess.get("tg_id"), "321")
                self.assertTrue(sess.get("pending"))

            dg.wallet.credit("123", "shrinkme", now)
            dg.wallet.credit("123", "shrtfly", now)
            base = {
                "id": "cb2",
                "from": {"id": 123, "first_name": "Test", "username": "tester"},
                "message": {"message_id": 11, "chat": {"id": 9}},
            }
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="buy:12h")}, headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Key purchased", edit["text"])
            self.assertIn("<code>DARK-", edit["text"])
            self.assertEqual(dg.wallet.balance("123"), 0)

            calls.clear()
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="mykeys")}, headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("My Keys (1)", edit["text"])
            self.assertIn("DARK-", edit["text"])

            calls.clear()
            self.c.post("/tg/webhook", json={"callback_query": dict(base, data="buy:24h")}, headers=headers)
            answers = [p for m, p in calls if m == "answerCallbackQuery"]
            self.assertTrue(any("Not enough DGC" in (a.get("text") or "") for a in answers))
        finally:
            telegram_bot.tg_api = original

    def test_task_return_credits_and_redirects_to_bot(self):
        original = telegram_bot.tg_api
        calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            return {"ok": True}

        telegram_bot.tg_api = fake_api
        try:
            now = dg.now_ts()
            token = dg.wallet.make_link("555", now, "link-secret", ttl=600)
            response = self.c.get("/tg/task/" + token)
            self.assertEqual(response.status_code, 302)
            returned = self.c.get("/g/testgate", headers={
                "Referer": "https://shrinki.cc/x",
                "CF-Connecting-IP": "1.2.3.4",
            })
            self.assertEqual(returned.status_code, 302)
            self.assertEqual(returned.headers["Location"], dg.TELEGRAM_BOT_URL)
            self.assertEqual(dg.wallet.balance("555"), 1)
            sent = [p for m, p in calls if m == "sendMessage"]
            self.assertTrue(sent and "Task complete" in sent[-1]["text"])
        finally:
            telegram_bot.tg_api = original

    def test_group_messages_are_ignored(self):
        original = telegram_bot.tg_api
        calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            return {"ok": True}

        telegram_bot.tg_api = fake_api
        headers = {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}
        try:
            update = {
                "message": {
                    "message_id": 1,
                    "chat": {"id": -100123, "type": "supergroup"},
                    "from": {"id": 123, "first_name": "Test"},
                    "text": "hello everyone",
                }
            }
            self.c.post("/tg/webhook", json=update, headers=headers)
            self.assertEqual(calls, [])

            callback = {
                "callback_query": {
                    "id": "g1",
                    "from": {"id": 123, "first_name": "Test"},
                    "message": {"message_id": 5, "chat": {"id": -100123, "type": "group"}},
                    "data": "menu",
                }
            }
            self.c.post("/tg/webhook", json=callback, headers=headers)
            self.assertEqual([m for m, _ in calls], ["answerCallbackQuery"])
        finally:
            telegram_bot.tg_api = original

    def test_random_messages_ignored_and_abuse_block(self):
        original = telegram_bot.tg_api
        calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "member"}}
            return {"ok": True}

        telegram_bot.tg_api = fake_api
        headers = {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}

        def msg(text, update_id):
            return {
                "update_id": update_id,
                "message": {
                    "message_id": update_id,
                    "chat": {"id": 123, "type": "private"},
                    "from": {"id": 123, "first_name": "Test"},
                    "text": text,
                },
            }

        try:
            for i in range(4):
                self.c.post("/tg/webhook", json=msg("random spam %d" % i, i + 1), headers=headers)
            self.assertEqual(calls, [])
            self.c.post("/tg/webhook", json=msg("random spam 5", 6), headers=headers)
            self.assertEqual(calls, [])
            self.assertTrue(dg.wallet.abuse_blocked("123", dg.now_ts()))
            self.c.post("/tg/webhook", json=msg("/getkey", 7), headers=headers)
            self.assertEqual(calls, [])
        finally:
            telegram_bot.tg_api = original

    def test_referral_deeplink_and_rewards(self):
        original = telegram_bot.tg_api
        calls = []
        state = {"member": False}

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "member" if state["member"] else "left"}}
            return {"ok": True}

        telegram_bot.tg_api = fake_api
        headers = {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}
        try:
            now = dg.now_ts()
            dg.wallet.touch("100", "Ref", "referrer", now)
            code = dg.wallet.ensure_ref_code("100")

            update = {
                "message": {
                    "message_id": 1,
                    "chat": {"id": 300, "type": "private"},
                    "from": {"id": 300, "first_name": "New", "username": "newuser"},
                    "text": "/start " + code,
                }
            }
            self.c.post("/tg/webhook", json=update, headers=headers)
            self.assertTrue(dg.wallet._get("pending/300"))
            self.assertEqual(dg.wallet.balance("300"), 0)
            self.assertEqual(dg.wallet.balance("100"), 0)

            state["member"] = True
            callback = {
                "callback_query": {
                    "id": "c1",
                    "from": {"id": 300, "first_name": "New", "username": "newuser"},
                    "message": {"message_id": 10, "chat": {"id": 300, "type": "private"}},
                    "data": "check",
                }
            }
            self.c.post("/tg/webhook", json=callback, headers=headers)
            self.assertEqual(dg.wallet.balance("300"), 0.5)
            self.assertEqual(dg.wallet.balance("100"), 0.5)
            info = dg.wallet.referral_info("300")
            self.assertEqual(info["referred_by"], "100")
            self.assertEqual(info["referred_by_username"], "referrer")

            calls.clear()
            refer = {
                "callback_query": {
                    "id": "c2",
                    "from": {"id": 300, "first_name": "New", "username": "newuser"},
                    "message": {"message_id": 11, "chat": {"id": 300, "type": "private"}},
                    "data": "refer",
                }
            }
            self.c.post("/tg/webhook", json=refer, headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Referred by: @referrer", edit["text"])
            self.assertIn("Referred users: 0", edit["text"])
            self.assertIn("?start=" + info["code"], edit["text"])

            # already referred user cannot get referred again
            self.c.post("/tg/webhook", json=update, headers=headers)
            self.assertEqual(dg.wallet.balance("300"), 0.5)
            self.assertEqual(dg.wallet.balance("100"), 0.5)
        finally:
            telegram_bot.tg_api = original


    def test_task_link_reopens_and_bad_link_shows_notice_not_telegram(self):
        now = dg.now_ts()
        token = dg.wallet.make_link("555", now, "link-secret", ttl=600)
        first = self.c.get("/tg/task/" + token)
        self.assertEqual(first.status_code, 302)
        self.assertNotIn(dg.TELEGRAM_BOT_URL, first.headers.get("Location", ""))
        second = self.c.get("/tg/task/" + token)
        self.assertEqual(second.status_code, 302)
        self.assertNotIn(dg.TELEGRAM_BOT_URL, second.headers.get("Location", ""))
        bad = self.c.get("/tg/task/not-a-valid-token")
        self.assertEqual(bad.status_code, 200)
        self.assertNotIn("Location", bad.headers)
        body = bad.get_data(as_text=True)
        self.assertIn("Task link expired", body)
        self.assertIn(dg.TELEGRAM_BOT_URL, body)

    def test_telegram_task_return_is_not_rejected_for_headerless_webview(self):
        now = dg.now_ts()
        token = dg.wallet.make_link("556", now, "link-secret", ttl=600)
        self.c.get("/tg/task/" + token)
        returned = self.c.get("/g/testgate", headers={
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Accept": "text/html",
            "User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/150 Mobile Safari/537.36",
            "CF-Connecting-IP": "1.2.3.4",
        })
        self.assertEqual(returned.status_code, 302)
        self.assertEqual(returned.headers["Location"], dg.TELEGRAM_BOT_URL)
        self.assertEqual(dg.wallet.balance("556"), 1)

    def test_telegram_gateway_error_shows_notice_page_not_telegram(self):
        now = dg.now_ts()
        token = dg.wallet.make_link("557", now, "link-secret", ttl=600)
        self.c.get("/tg/task/" + token)
        # A bare non-browser hit fails validation; it must stay on our notice page.
        bad = self.c.get("/g/testgate", headers={"CF-Connecting-IP": "1.2.3.4"})
        self.assertEqual(bad.status_code, 200)
        self.assertNotIn("Location", bad.headers)
        body = bad.get_data(as_text=True)
        self.assertIn("Task not completed", body)
        self.assertIn(dg.TELEGRAM_BOT_URL, body)
        self.assertEqual(dg.wallet.balance("557"), 0)

    def test_main_menu_has_refer_and_reset_and_profile_has_no_refer(self):
        rows = telegram_bot.menu_keyboard()["inline_keyboard"]
        labels = [btn["text"] for row in rows for btn in row]
        self.assertIn("Refer", labels)
        self.assertIn("Reset Key", labels)
        profile_rows = telegram_bot.profile_keyboard()["inline_keyboard"]
        profile_labels = [btn["text"] for row in profile_rows for btn in row]
        self.assertNotIn("Refer", profile_labels)
        self.assertIn("Back", profile_labels)

    def test_reset_button_prompts_for_key_and_resets(self):
        calls = []
        original_api = telegram_bot.tg_api
        original_reset = dg.tg_reset_key
        reset_calls = []

        def fake_api(method, payload=None, timeout=15):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 11}}

        def fake_reset(tg_id, raw_key, now):
            reset_calls.append((tg_id, raw_key))
            return {"ok": True, "key": raw_key.strip().upper(), "fields": ["devices"],
                    "remaining": 2, "limit": 3}

        telegram_bot.tg_api = fake_api
        dg.tg_reset_key = fake_reset
        headers = {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}
        base = {
            "id": "cb-reset",
            "from": {"id": 123, "first_name": "Test", "username": "tester"},
            "message": {"message_id": 10, "chat": {"id": 9}},
        }
        try:
            # Tap Reset Key in the main menu.
            self.c.post("/tg/webhook",
                        json={"callback_query": dict(base, data="reset")},
                        headers=headers)
            edit = [p for m, p in calls if m == "editMessageText"][-1]
            self.assertIn("Send the key you want to reset", edit["text"])
            self.assertEqual(edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "reset_cancel")

            # Send the key as the next plain message.
            calls.clear()
            update = {
                "message": {
                    "message_id": 12,
                    "chat": {"id": 9, "type": "private"},
                    "from": {"id": 123, "first_name": "Test"},
                    "text": "dark-abc123",
                }
            }
            self.c.post("/tg/webhook", json=update, headers=headers)
            self.assertEqual(reset_calls, [("123", "dark-abc123")])
            sent = [p for m, p in calls if m == "sendMessage"][-1]
            self.assertIn("Key reset successfully", sent["text"])
        finally:
            telegram_bot.tg_api = original_api
            dg.tg_reset_key = original_reset
            telegram_bot._reset_wait_clear("123")


if __name__ == "__main__":
    unittest.main()
