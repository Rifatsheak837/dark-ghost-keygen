import json
import os
import unittest

from tests.helpers import dg
import reaction

MAIN_CHANNEL = {"id": -1002959602099, "username": "darkff62", "type": "channel"}


class ReactionTests(unittest.TestCase):
    def test_only_main_channel_posts_are_reacted(self):
        calls = []
        original = reaction.bot_api

        def fake_api(token, method, payload=None, retries=2):
            calls.append((token, method, payload))
            return {"ok": True}

        reaction.bot_api = fake_api
        bot = {"token": "tok", "label": "T"}
        try:
            reaction.handle_update(bot, {
                "channel_post": {"message_id": 5, "chat": MAIN_CHANNEL},
            })
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], "setMessageReaction")
            self.assertEqual(calls[0][2]["chat_id"], -1002959602099)
            self.assertEqual(calls[0][2]["message_id"], 5)

            calls.clear()
            reaction.handle_update(bot, {
                "channel_post": {"message_id": 6, "chat": {"id": -100999, "username": "other"}},
            })
            reaction.handle_update(bot, {
                "message": {"message_id": 7, "chat": {"id": -1002959602099, "type": "supergroup"}},
            })
            self.assertEqual(calls, [])
        finally:
            reaction.bot_api = original

    def test_webhook_slug_and_secret(self):
        os.environ["BOTS_JSON"] = json.dumps([
            {"slug": "b1", "token": "tok", "secret": "sec", "label": "B1"},
        ])
        try:
            client = dg.app.test_client()
            self.assertEqual(client.post("/react/webhook/missing", json={}).status_code, 404)
            self.assertEqual(client.post("/react/webhook/b1", json={}).status_code, 403)
            response = client.post(
                "/react/webhook/b1",
                json={},
                headers={"X-Telegram-Bot-Api-Secret-Token": "sec"},
            )
            self.assertEqual(response.status_code, 200)
        finally:
            os.environ.pop("BOTS_JSON", None)


if __name__ == "__main__":
    unittest.main()
