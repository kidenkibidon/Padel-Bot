from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from bot import App, Telegram, FIELDS
from core import RuleError, Store
from test_bot import FakeAPI


class CourtAPI(FakeAPI):
    def download_photo(self, file_id):
        assert file_id == "incoming"
        out = BytesIO()
        Image.new("RGB", (640, 1100), "#105777").save(out, "JPEG")
        return out.getvalue()

    def send_banner(self, uid, raw):
        with Image.open(BytesIO(raw)) as image:
            assert image.size == (1200, 500)
        self.call("bannerPreview", chat_id=uid)
        return {"photo": [{"file_id": "banner-id"}]}


class CourtCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"court.sqlite3"
        self.s = Store(self.path, lambda: 1800000000.0)
        self.api = CourtAPI()
        self.app = App(self.s, self.api, owner=999, group=-123)

    def message(self, text=None, uid=999, **data):
        self.app.handle({"message": {"from": {"id": uid, "first_name": "Admin"},
                                     "chat": {"id": uid, "type": "private"},
                                     **({"text": text} if text is not None else {}), **data}})

    def click(self, data, uid=999, private=True):
        self.app.handle({"callback_query": {"id":"q", "data": data, "from":{"id":uid,"first_name":"Admin"},
            "message":{"message_id":42,"chat":{"id":uid if private else -123,
                                              "type":"private" if private else "supergroup"}}}})

    def buttons(self):
        for method, payload in reversed(self.api.calls):
            if method == "sendMessage" and payload.get("reply_markup"):
                return {b["text"]:b["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for b in row}
        self.fail("No keyboard was sent")

    def add_court(self, payment=None):
        self.message("/admin")
        self.assertNotIn("Создать турнир", self.buttons())
        self.click(self.buttons()["Корты"])
        self.assertEqual(list(self.buttons())[-1], "Создать турнир")
        self.click(self.buttons()["Добавить корт"])
        self.message("Atlas  Padel")
        self.message(photo=[{"file_id":"incoming", "width":640,"height":1100}])
        self.message(location={"latitude":25.173,"longitude":55.249})
        if payment:
            self.message(payment)
        else:
            self.click(self.buttons()["Без ссылки"])
        save = self.buttons()["Сохранить корт"]
        self.click(save)
        self.click(save)
        self.assertEqual(len(self.s.courts()), 1)
        return self.s.courts()[0]

    def test_admin_adds_cropped_template_and_uses_it_for_draft(self):
        court = self.add_court()
        self.assertEqual(court["photo"], "banner-id")
        self.assertEqual(court["name"], "Atlas Padel")
        self.assertIn("25.173,55.249", court["location"])
        self.assertEqual(Store(self.path, self.s.clock).court(court["id"]), court)
        self.assertEqual(list(self.buttons())[-1], "Создать турнир")
        self.click(self.buttons()["Atlas Padel"])
        self.assertTrue(any(m == "sendPhoto" and p["photo"] == "banner-id" for m,p in self.api.calls))
        self.click(self.buttons()["Использовать корт"])
        s = self.s.session(999)
        self.assertEqual(FIELDS[s["index"]][0], "format")
        e = self.s.event(s["eid"])
        self.assertEqual((e["court"], e["photo"], e["location"]), (court["name"], court["photo"], court["location"]))
        self.assertEqual(e["status"], "draft")
        self.assertFalse(any(p.get("chat_id") == -123 for _,p in self.api.calls))

    def test_update_does_not_change_existing_tournament(self):
        court = self.add_court()
        self.click(self.buttons()["Atlas Padel"])
        self.click(self.buttons()["Использовать корт"])
        eid = self.s.session(999)["eid"]
        self.click(f"court_edit:{court['id']}")
        self.click(self.buttons()["Оставить как есть"])
        self.click(self.buttons()["Оставить как есть"])
        self.message("https://maps.example/other-court")
        self.click(self.buttons()["Без ссылки"])
        self.click(self.buttons()["Сохранить корт"])
        self.assertEqual(self.s.court(court["id"])["location"], "https://maps.example/other-court")
        self.assertEqual(self.s.event(eid)["location"], court["location"])
        with self.assertRaisesRegex(RuleError, "уже изменили"):
            self.s.save_court(999, dict(court=court["name"], photo=court["photo"], location=court["location"]),
                              court["id"], court["revision"])

    def test_admin_only_catalog_and_empty_draft_path(self):
        self.click("court_add", uid=4)
        self.assertIsNone(self.s.session(4))
        self.click("court_add", private=False)
        self.assertIsNone(self.s.session(999))
        self.message("/admin")
        self.click(self.buttons()["Корты"])
        self.click(self.buttons()["Создать турнир"])
        s = self.s.session(999)
        self.assertEqual(FIELDS[s["index"]][0], "photo")
        self.assertIsNone(self.s.event(s["eid"])["photo"])

    def test_reusable_payment_link_can_be_removed_without_changing_existing_draft(self):
        url = "https://checkout.example/court?a=1&b=2"
        court = self.add_court(url)
        self.assertEqual(court["payment_url"], url)
        self.click(f"court_use:{court['id']}")
        eid = self.s.session(999)["eid"]
        self.assertEqual(self.s.event(eid)["payment_url"], url)
        self.click(f"court_edit:{court['id']}")
        for _ in range(3):
            self.click(self.buttons()["Оставить как есть"])
        self.message("http://invalid.example/pay")
        self.assertEqual(self.s.session(999)["index"], 3)
        self.click(self.buttons()["Удалить ссылку"])
        self.click(self.buttons()["Сохранить корт"])
        self.assertEqual(self.s.court(court["id"])["payment_url"], "")
        self.assertEqual(self.s.event(eid)["payment_url"], url)

    def test_photo_transport_uses_private_multipart(self):
        api = Telegram("dummy-test-token")
        with patch.object(api, "request", return_value={"photo":[{"file_id":"x"}]}) as request:
            api.send_banner(999, b"test-jpeg")
        method, body, content_type = request.call_args.args
        self.assertEqual(method, "sendPhoto")
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="chat_id"\r\n\r\n999', body)
        self.assertIn(b"test-jpeg", body)
        self.assertNotIn(b"dummy-test-token", body)
