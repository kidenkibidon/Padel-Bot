import unittest

from core import RuleError
from moderation import risk
import test_bot


class ModerationTests(unittest.TestCase):
    def setUp(self):
        self.t = test_bot.DomainTests()
        self.t.setUp()
        self.s, self.app = self.t.s, self.t.app
        self.s.setting("group_id",-123)
        self.app.bot_id=700
        saved = self.t.api.call
        self.role = "member"
        self.permission = True
        def call(method, **params):
            saved(method, **params)
            if method == "getChatMember":
                if params["user_id"] == 700:
                    return {"status":"administrator","can_delete_messages": self.permission}
                return {"status":self.role}
            if method == "deleteMessage":
                return True
        self.t.api.call = call

    def tearDown(self):
        self.t.tearDown()

    def msg(self, text, mid=12, chat=-123):
        return dict(message_id=mid, **{"from":{"id":1,"first_name":"Demo"}},
                    chat={"type":"supergroup","id":chat}, text=text, date=int(self.t.now))

    def defaulthigh(self):
        return "ЭкстаЗи 320, шишки"

    def calls(self, method):
        return [p for m,p in self.t.api.calls if m == method]

    def test_rules_do_not_block_terms_in_padel_or_warnings(self):
        self.assertEqual(risk(self.defaulthigh()), "high")
        self.assertEqual(risk("МД Gold и марки"), "review")
        self.assertEqual(risk("Есть всё! К0кс, Мяв маякни"), "high")
        for text in ("Где ракетки в наличии?", "Корт 320 AED https://maps.google.com/",
                     "Осторожно, предлагают кокаин, не покупайте", "Шишки после падения на корте",
                     "Ищу пару на турнир сегодня"):
            self.assertIsNone(risk(text))

    def test_off_by_default_and_only_bound_group(self):
        self.app.handle({"message":self.msg(self.defaulthigh())})
        self.assertEqual(self.t.api.calls, [])
        self.s.setting("antispam:-123", "auto")
        self.app.handle({"message":self.msg(self.defaulthigh(),chat=-777)})
        self.assertEqual(self.t.api.calls, [])

    def test_admin_enables_auto_only_with_delete_permission(self):
        self.permission=False
        with self.assertRaises(RuleError):
            self.app.spam_callback(999,["spam_mode","-123","auto"])
        self.assertEqual(self.s.get_setting("antispam:-123"),None)
        with self.assertRaises(RuleError):
            self.app.spam_callback(1,["spam_mode","-123","review"])
        self.permission=True
        self.app.spam_callback(999,["spam_mode","-123","auto"])
        self.assertEqual(self.s.get_setting("antispam:-123"),"auto")

    def test_edited_high_confidence_deleted_and_only_owner_notified(self):
        self.s.setting("antispam:-123","auto")
        user_edit={"edited_message":dict(self.msg(self.defaulthigh()),edit_date=int(self.t.now))}
        self.app.handle(user_edit)
        self.app.handle(user_edit)
        self.assertEqual(self.calls("deleteMessage"),[dict(chat_id=-123,message_id=12)])
        self.assertEqual([x["chat_id"] for x in self.calls("sendMessage")],[999])
        self.assertIn("после правки",self.calls("sendMessage")[0]["text"])

    def test_review_leaves_unclear_and_allows_authorized_delete(self):
        self.s.setting("antispam:-123","review")
        self.app.handle({"message":self.msg(self.defaulthigh()+" https://t.me/suspicious",17)})
        self.assertFalse(self.calls("deleteMessage"))
        alert=self.calls("sendMessage")[-1]
        self.assertNotIn("https://",alert["text"])
        action=alert["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.app.spam_callback(999,action.split(":"))
        self.assertEqual(self.calls("deleteMessage"),[dict(chat_id=-123,message_id=17)])

    def test_edits_to_safe_text_invalidate_old_button_and_admins_exempt(self):
        self.s.setting("antispam:-123","review")
        self.app.handle({"message":self.msg("МД Gold и марки")})
        action=self.calls("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.app.handle({"edited_message":self.msg("Запишусь на тренировку")})
        with self.assertRaises(RuleError):
            self.app.spam_callback(999,action.split(":"))
        self.role="administrator"
        self.app.handle({"message":self.msg(self.defaulthigh(),mid=18)})
        self.assertEqual(len(self.calls("sendMessage")),1)
        self.assertFalse(self.calls("deleteMessage"))
