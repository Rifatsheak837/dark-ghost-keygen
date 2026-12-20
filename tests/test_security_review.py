import json
import os
import unittest

from tests.helpers import dg


class SecurityReviewTests(unittest.TestCase):
    def test_verify_rejects_path_injection_key(self):
        original = dg.firebase.lookup
        called = []
        def fake_lookup(key):
            called.append(key)
            return None, 0
        dg.firebase.lookup = fake_lookup
        try:
            client = dg.app.test_client()
            response = client.get("/api/verify?key=../../darkghostTg/accounts")
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.get_json()["valid"])
            self.assertEqual(called, [])
        finally:
            dg.firebase.lookup = original

    def test_reaction_webhook_requires_a_configured_secret(self):
        os.environ["BOTS_JSON"] = json.dumps([
            {"slug": "nosecret", "token": "tok", "label": "N"},
        ])
        try:
            client = dg.app.test_client()
            response = client.post("/react/webhook/nosecret", json={},
                                   headers={"X-Telegram-Bot-Api-Secret-Token": ""})
            self.assertEqual(response.status_code, 403)
        finally:
            os.environ.pop("BOTS_JSON", None)


if __name__ == "__main__":
    unittest.main()
