import unittest

from i18n import language, using_language
import test_bot


class LanguageTests(unittest.TestCase):
    def setUp(self):
        self.t = test_bot.DomainTests()
        self.t.setUp()
        self.s, self.app, self.eid = self.t.s, self.t.app, self.t.eid

    def tearDown(self):
        self.t.tearDown()

    def send(self, uid, text):
        self.app.handle({"message":{"message_id":1,"date":int(self.t.now),
            "chat":{"id":uid,"type":"private"},"from":{"id":uid,"first_name":f"Player {uid}"},"text":text}})

    def buttons(self):
        return [b["text"] for row in self.t.api.calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row]

    def test_language_per_user_and_round_trip(self):
        self.send(1,"/start")
        self.assertIn("Ближайшие турниры",self.buttons())
        self.send(1,"/eng")
        self.assertEqual(self.s.chat_language(1),"en")
        self.assertIn("Upcoming tournaments",self.buttons())
        self.send(2,"/start")
        self.assertIn("Ближайшие турниры",self.buttons())
        self.send(1,"/start")
        self.assertIn("Upcoming tournaments",self.buttons())
        self.send(1,"/ru")
        self.assertEqual(self.s.chat_language(1),"ru")
        self.assertIn("Ближайшие турниры",self.buttons())
        self.assertEqual(language(),"ru")

    def test_russian_group_card_and_english_one_off_private_photo(self):
        self.s.setting("group_id",-123)
        with using_language("en"):
            self.app.refresh()
        group = next(p for m,p in self.t.api.calls if m=="sendPhoto")
        self.assertIn("Открыть карту",group["caption"])
        self.assertEqual(group["reply_markup"]["inline_keyboard"][-1][0],
                         {"text":"Translate to English","url":f"https://t.me/{self.app.username}?start=en_{self.eid}"})
        self.t.api.calls.clear()
        self.send(1,f"/start en_{self.eid}")
        self.assertEqual(self.s.chat_language(1),"ru")
        self.assertEqual(len(self.t.api.calls),2) # member check, then card in DM
        m, private = self.t.api.calls[-1]
        self.assertEqual((m,private["chat_id"]),("sendPhoto",1))
        self.assertIn("Open map",private["caption"])
        self.assertIn("Court &amp; Club",private["caption"])
        self.assertNotIn("Открыть карту",private["caption"])
        self.assertNotIn("Translate to English",[b["text"] for row in private["reply_markup"]["inline_keyboard"] for b in row])

    def test_unregistered_welcome_can_switch_before_level(self):
        self.send(421,"/start")
        self.assertIn("🇬🇧 English",self.buttons())
        self.t.repeat_click("lang:en",uid=421)
        self.assertEqual(self.s.chat_language(421),"en")
        self.assertIn("🇷🇺 Русский",self.buttons())
        self.t.repeat_click("level_v2:C",uid=421)
        self.assertEqual(self.s.user(421)["level"],"C")
        self.assertIn("Upcoming tournaments",self.buttons())

    def test_queued_notice_renders_at_delivery_in_recipient_language(self):
        self.t.repeat_click("changelevel:1")
        self.t.repeat_click(self.t.repeat_buttons()["B · 4.500"])
        self.t.repeat_click(self.t.repeat_buttons()["Оповестить 📢"])
        self.send(1,"/eng")
        self.t.api.calls.clear()
        self.app.deliver()
        notices=[p for m,p in self.t.api.calls if m=="sendMessage"]
        self.assertEqual([p["chat_id"] for p in notices],[1])
        self.assertIn("An admin changed your level",notices[0]["text"])
        self.assertIn("My profile",[b["text"] for row in notices[0]["reply_markup"]["inline_keyboard"] for b in row])

    def test_english_admin_does_not_translate_domain_values(self):
        self.send(999,"/eng")
        self.send(999,"/admin")
        self.assertIn("Courts",self.buttons())
        self.t.repeat_click("lr_hub:"+str(self.eid))
        self.assertIn("Next round",self.buttons())
        self.assertEqual(self.s.event(self.eid)["format"],"Mexicano")

    def test_existing_card_gets_translate_button_without_reposting(self):
        self.s.setting("group_id",-123)
        self.app.refresh()
        self.t.api.calls.clear()
        self.s.refresh_language_buttons_once()
        self.app.refresh()
        self.assertFalse(any(m in ("sendPhoto","sendMessage") for m,p in self.t.api.calls))
        edits=[p for m,p in self.t.api.calls if m=="editMessageMedia"]
        self.assertEqual(len(edits),1)
        self.assertEqual(edits[0]["reply_markup"]["inline_keyboard"][-1][0]["text"],"Translate to English")
        self.t.api.calls.clear()
        self.s.refresh_language_buttons_once()
        self.app.refresh()
        self.assertFalse(self.t.api.calls)
