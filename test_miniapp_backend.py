import hashlib
import hmac
import json
import tempfile
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from miniapp_backend import MiniApp, menu_url, sync_menu, telegram_user

NOW = 1800000000
TOKEN = "999:fake-token-used-only-in-unit-tests"


def signed(uid=17, stamp=NOW):
    fields = {"auth_date": str(stamp), "query_id": "dummy", "signature": "signed-by-test",
              "user": json.dumps({"id": uid, "first_name": "Лео", "username": "private_handle"})}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items())).encode()
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(key, check, hashlib.sha256).hexdigest()})


class FakeRequest:
    def __init__(self, path, auth=None):
        self.path = path
        self.headers = Message()
        if auth:
            self.headers["Authorization"] = auth
        self.wfile = BytesIO()
        self.out = {}
        self.status = None

    def send_response(self, code):
        self.status = code

    def send_error(self, code):
        self.status = code

    def send_header(self, name, val):
        self.out[name] = val

    def end_headers(self):
        pass


class FakeApi:
    def __init__(self):
        self.member = {"status": "member"}
        self.button = {"type": "commands"}
        self.calls = []

    def call(self, method, **kw):
        self.calls.append((method, kw))
        if method == "getChatMember":
            return self.member
        if method == "getChatMenuButton":
            return self.button
        if method == "setChatMenuButton":
            self.button = kw["menu_button"]
            return True
        raise AssertionError(method)


class MiniAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = FakeApi()
        self.reads = 0

        def players():
            self.reads += 1
            return [
                {"id": 17, "nickname": "Leo", "display": "Full name", "rank": None, "verified": False,
                 "rating": 3.25, "level": "C", "username": "privatehandle", "paid": False},
                {"id": 31, "display": "Guest Two", "rank": 1, "verified": True,
                 "rating": 4.25, "level": "B", "username": "never", "paid": True},
                {"id": 3891002, "display": "3891002", "rank": 2, "verified": False,
                 "rating": 4.0, "level": "B-"},
            ]

        def events():
            rows = [("published", 100), ("draft", None), ("published", None), ("trash", 101),
                    ("closed", 102), ("completed", 103), ("cancelled", 104)]
            return [dict(id=i, status=status, roster_msg=post, format="Mexicano", start=NOW + i,
                         capacity=12, court="Casa", payment_url="private payment", price=60)
                    for i, (status, post) in enumerate(rows)]

        store = SimpleNamespace(admin_player_roster=players, events=events, chat_language=lambda _: "en")
        app = SimpleNamespace(s=store, api=self.api, admins={17}, group_id=lambda: -1234)
        self.backend = MiniApp(app, TOKEN, ["Americano", "Mexicano"], self.tmp.name, lambda: NOW)

    def get(self, auth=None, path="/miniapp/api/bootstrap", head=False):
        req = FakeRequest(path, auth)
        handled = self.backend.handle(req, head)
        return handled, req

    def test_auth_rejects_missing_unsigned_duplicate_stale_future_and_nonint(self):
        self.assertEqual(telegram_user(signed(), TOKEN, NOW), 17)
        rejects = ["", signed().replace("query_id=dummy", "query_id=modified"), signed(stamp=NOW-7201),
                   signed(stamp=NOW+31), signed(uid="17"), signed() + "&auth_date=1800000000",
                   signed().replace("dummy", "%"), signed().replace("dummy", "%0A")]
        for init_data in rejects:
            with self.subTest(init_data=init_data[:25]):
                self.assertIsNone(telegram_user(init_data, TOKEN, NOW))
                handled, r = self.get("tma " + init_data)
                self.assertTrue(handled)
                self.assertEqual(r.status, 401)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.reads, 0)

    def test_membership_checks_bound_group_before_loading_private_rows(self):
        for member in ({"status": "left"}, {"status": "kicked"}, {"status": "restricted"}, None):
            self.api.member = member
            _, r = self.get("tma " + signed())
            self.assertEqual(r.status, 403)
        self.assertEqual(self.reads, 0)
        self.assertTrue(all(call == ("getChatMember", {"chat_id": -1234, "user_id": 17})
                            for call in self.api.calls))
        self.api.member = {"status": "restricted", "is_member": True}
        self.assertEqual(self.get("tma " + signed())[1].status, 200)

    def test_payload_is_minimal_ranked_and_public(self):
        _, r = self.get("tma " + signed())
        self.assertEqual(r.status, 200)
        self.assertEqual(r.out["Cache-Control"], "no-store")
        body = json.loads(r.wfile.getvalue())
        self.assertEqual(body["viewer"], {"admin": True, "language": "en"})
        self.assertEqual(body["formats"], ["Americano", "Mexicano"])
        self.assertEqual([p["rank"] for p in body["players"]], [1, 2, None])
        self.assertEqual([p["name"] for p in body["players"]], ["Guest Two", "Игрок", "Leo"])
        for player in body["players"]:
            self.assertEqual(set(player), {"name", "level", "rating", "rank", "verified"})
        self.assertEqual([e["status"] for e in body["tournaments"]], ["published", "closed", "completed"])
        for event in body["tournaments"]:
            self.assertEqual(set(event), {"id", "title", "format", "start", "location", "status", "capacity"})
            self.assertIsInstance(event["start"], int)
        _, visitor = self.get("tma " + signed(uid=31))
        self.assertFalse(json.loads(visitor.wfile.getvalue())["viewer"]["admin"])

    def test_assets_exact_and_api_has_no_query_or_head_payload(self):
        asset_root = Path(self.tmp.name)
        self.assertFalse(self.backend.assets_ready())
        for name in ("index.html", "app.js", "style.css"):
            (asset_root / name).write_text("sample " + name)
        self.assertTrue(self.backend.assets_ready())
        handled, req = self.get(path="/miniapp/")
        self.assertTrue(handled)
        self.assertEqual(req.status, 200)
        self.assertIn("https://telegram.org", req.out["Content-Security-Policy"])
        self.assertEqual(req.wfile.getvalue(), b"sample index.html")
        for path in ("/health", "/miniapp/secret", "/miniapp/%2E%2E/bot.py", "/miniapp/../bot.py"):
            self.assertFalse(self.get(path=path)[0])
        _, req = self.get("tma " + signed(), path="/miniapp/api/bootstrap?auth=not-allowed")
        self.assertEqual(req.status, 400)
        _, req = self.get("tma " + signed(), head=True)
        self.assertEqual(req.status, 200)
        self.assertEqual(req.wfile.getvalue(), b"")

    def test_menu_sets_default_and_preserves_existing_webapp(self):
        url = "https://test.onrender.com/miniapp/"
        self.assertEqual(menu_url("", "https://test.onrender.com"), url)
        self.assertEqual(menu_url(url, "https://fallback.onrender.com"), url)
        for invalid in ("http://test.example", "https://user@test.example", url+"?secret=1",
                        "https://test.example:81/miniapp", "https://test.example/elsewhere"):
            self.assertIsNone(menu_url(invalid, ""))
        self.assertEqual(sync_menu(self.api, url), "verified")
        self.assertEqual([x[0] for x in self.api.calls],
                         ["getChatMenuButton", "setChatMenuButton", "getChatMenuButton"])
        self.assertEqual(sync_menu(self.api, url), "verified")
        self.assertEqual(sync_menu(self.api, "https://other.onrender.com/miniapp/"), "preserved")
        self.assertEqual([x[0] for x in self.api.calls].count("setChatMenuButton"), 1)
