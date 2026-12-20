import os
import re
import tempfile
import time
import unittest

from tests.helpers import dg
import admin_panel.app as adm
from admin_panel.store import AdminStore

PREFIX = "/Dark/Ghost/Admin/Panel"


class AdminMount(unittest.TestCase):
    def test_login_page_is_prefixed_and_site_still_works(self):
        client = dg.app.test_client()
        response = client.get(PREFIX + "/login")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Darkghost Admin", html)
        self.assertIn(PREFIX + "/static/style.css", html)
        self.assertIn(PREFIX + "/static/logo.jpg", html)
        self.assertEqual(client.get(PREFIX + "/health").status_code, 200)
        self.assertEqual(client.get("/").status_code, 200)

    def test_login_and_dashboard_under_prefix(self):
        temp = tempfile.mkdtemp()
        old_store, old_owners = adm.store, dict(adm.OWNERS)
        try:
            adm.store = AdminStore(
                None,
                records_file=os.path.join(temp, "records.jsonl"),
                fallback_file=os.path.join(temp, "state.json"),
            )
            adm.OWNERS = {"owner": {"name": "owner", "password": "pw", "balance": 150.0, "role": "admin"}}
            client = dg.app.test_client()
            page = client.get(PREFIX + "/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True)).group(1)
            response = client.post(
                PREFIX + "/login",
                data={"csrf": csrf, "username": "owner", "password": "pw"},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], PREFIX + "/")
            dashboard = client.get(PREFIX + "/")
            self.assertEqual(dashboard.status_code, 200)
            self.assertIn(PREFIX + "/keys", dashboard.get_data(as_text=True))
        finally:
            adm.store, adm.OWNERS = old_store, old_owners

    def _login_reseller(self, client, temp):
        old_store, old_owners = adm.store, dict(adm.OWNERS)
        adm.store = AdminStore(
            None,
            records_file=os.path.join(temp, "records.jsonl"),
            fallback_file=os.path.join(temp, "state.json"),
        )
        adm.OWNERS = {}
        adm.store.save_account("seller", {
            "name": "Seller", "username": "seller", "role": "reseller",
            "password_hash": adm.hash_password("secret1"), "balance": 50,
            "banned": False, "created_at": int(time.time()),
            "expires_at": int(time.time()) + 3600,
        })
        page = client.get(PREFIX + "/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        response = client.post(PREFIX + "/login", data={
            "csrf": csrf, "username": "seller", "password": "secret1",
        })
        self.assertEqual(response.status_code, 302)
        return old_store, old_owners

    def test_expired_reseller_session_is_rejected(self):
        temp = tempfile.mkdtemp()
        client = dg.app.test_client()
        old_store, old_owners = self._login_reseller(client, temp)
        try:
            self.assertEqual(client.get(PREFIX + "/").status_code, 200)
            account = adm.store.get_account("seller")
            account["expires_at"] = int(time.time()) - 1
            adm.store.save_account("seller", account)
            response = client.get(PREFIX + "/")
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login", response.headers["Location"])
            self.assertIsNone(adm.store.get_account("seller"))
        finally:
            adm.store, adm.OWNERS = old_store, old_owners

    def test_password_change_invalidates_existing_session(self):
        temp = tempfile.mkdtemp()
        client = dg.app.test_client()
        old_store, old_owners = self._login_reseller(client, temp)
        try:
            self.assertEqual(client.get(PREFIX + "/").status_code, 200)
            account = adm.store.get_account("seller")
            account["password_hash"] = adm.hash_password("newsecret")
            adm.store.save_account("seller", account)
            response = client.get(PREFIX + "/")
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login", response.headers["Location"])
        finally:
            adm.store, adm.OWNERS = old_store, old_owners


if __name__ == "__main__":
    unittest.main()
