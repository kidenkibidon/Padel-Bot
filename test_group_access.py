import json
import unittest

from bot import APIError
from group_access import GroupAccess, PRIMARY_GROUP
from miniapp_backend import MiniApp
import test_bot
from test_miniapp_backend import FakeRequest, TOKEN, NOW, signed


class GroupAccessTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_bot.DomainTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.app, self.store, self.api = self.fixture.app, self.fixture.s, self.fixture.api
        self.app.admins = {999, 2}
        self.app.access = GroupAccess(self.app)
        self.roles = {999: "creator", 2: "administrator", 3: "administrator",
                      4: "member", 700: "administrator"}
        self.group = {"id": -123, "type": "supergroup", "username": "existing_test"}
        self.main = {"id": -900, "type": "supergroup", "username": PRIMARY_GROUP}
        base = self.api.call

        def call(method, **kwargs):
            result = base(method, **kwargs)
            if method == "getChatMember":
                if status := self.roles.get(kwargs["user_id"]):
                    return {"status": status}
                return {"status": "left"}
            return result
        self.api.call = call

    def message(self, uid, text, chat=None):
        self.app.handle({"message": {"message_id": 98, "from": {"id": uid, "first_name": "Local"},
                         "chat": chat or {"type": "private", "id": uid},
                         "date": int(self.fixture.now), "text": text}})

    def invite(self, actor, chat, *, old="left", new="member"):
        self.app.handle({"my_chat_member": {
            "chat": chat, "from": {"id": actor}, "old_chat_member": {"status": old},
            "new_chat_member": {"status": new}}})

    def leave_chats(self):
        return [p["chat_id"] for method,p in self.api.calls if method == "leaveChat"]

    def test_outsider_start_forward_and_callback_do_not_touch_database(self):
        uid = 41089
        self.assertFalse(self.store.user(uid))
        self.message(uid, "/start")
        self.message(uid, "/tournaments")
        self.message(uid, "/start e" + "go_" + str(self.fixture.eid))
        self.assertIn("сначала вступите в Telegram-группу", self.api.calls[-1][1]["text"])
        self.fixture.repeat_click(f"go:{self.fixture.eid}", uid=uid)
        self.assertIn("нажмите «Иду» ещё раз", self.api.calls[-1][1]["text"])
        self.assertFalse(self.store.user(uid))
        self.assertIsNone(self.store.session(uid))
        self.assertIsNone(self.store.entry(self.fixture.eid, uid))
        self.assertFalse(any(m == "getChatMember" and p["chat_id"] != -123 for m,p in self.api.calls))

    def test_old_profile_cannot_interact_after_leaving(self):
        prior = dict(self.store.user(1))
        self.message(1, "/start")
        self.fixture.repeat_click(f"go:{self.fixture.eid}", uid=1)
        self.assertEqual(self.store.user(1), prior)
        self.assertIsNone(self.store.entry(self.fixture.eid,1))

    def test_only_two_ids_and_current_telegram_role_admin(self):
        for uid in (999, 2, 3, 4):
            self.message(uid, "/admin")
            sent = self.api.calls[-1][1]["text"]
            self.assertEqual("Административная панель" in sent, uid in (999, 2))
        self.roles[2] = "member"
        self.fixture.repeat_click("new", uid=2)
        self.assertIsNone(self.store.session(2))
        self.assertIn("только для администрации", self.api.calls[-1][1]["text"])
        self.fixture.repeat_click(f"go:{self.fixture.eid}", uid=4)
        self.assertEqual(self.store.entry(self.fixture.eid,4)["status"], "confirmed")

    def test_both_admins_have_moderation_controls_and_private_alerts(self):
        for uid in (999, 2):
            self.message(uid, "/admin")
            keyboard = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertIn("spam", [b["callback_data"] for row in keyboard for b in row])

        self.fixture.repeat_click("spam_mode:-123:review", uid=2)
        self.assertEqual(self.store.get_setting("antispam:-123"), "review")
        self.fixture.repeat_click("spam_mode:-123:off", uid=3)
        self.assertEqual(self.store.get_setting("antispam:-123"), "review")

        self.api.calls.clear()
        self.message(4, "МД Gold и марки", self.group)
        alerts = [p for m, p in self.api.calls if m == "sendMessage"]
        self.assertEqual({p["chat_id"] for p in alerts}, {999, 2})
        keep = alerts[0]["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
        self.fixture.repeat_click(keep, uid=2)
        self.assertFalse(self.store.get_setting("antispam_cases:-123")[0]["pending"])

        self.roles[2] = "member"
        self.fixture.repeat_click("spam_mode:-123:off", uid=2)
        self.assertEqual(self.store.get_setting("antispam:-123"), "review")
        self.api.calls.clear()
        self.message(4, "Есть в наличии МД Gold и марки", self.group)
        self.assertEqual([p["chat_id"] for m, p in self.api.calls if m == "sendMessage"], [999])

    def test_miniapp_denies_outsider_and_revoked_admin_in_existing_session(self):
        app = MiniApp(self.app, TOKEN, (), now=lambda:NOW)
        for uid, admin in [(2, True), (3, False), (4, False), (41089, None), (999, True)]:
            req = FakeRequest("/miniapp/api/bootstrap", "tma " + signed(uid))
            self.assertTrue(app.handle(req))
            body = json.loads(req.wfile.getvalue())
            self.assertEqual(req.status, 403 if admin is None else 200)
            if admin is not None:
                self.assertIs(body["viewer"]["admin"], admin)
        self.roles[2] = "member"
        req = FakeRequest(f"/miniapp/api/tournaments/{self.fixture.eid}/scores", "tma " + signed(2))
        self.assertTrue(app.handle(req, write=True))
        self.assertEqual(req.status, 403)
        self.assertEqual(json.loads(req.wfile.getvalue())["error"], "admin_required")
        roster = FakeRequest(f"/miniapp/api/roster?event_id={self.fixture.eid}", "tma " + signed(3))
        app.handle(roster)
        self.assertEqual(roster.status, 403)

    def test_foreign_group_does_not_get_data_or_become_linked(self):
        foreign = {"id": -901, "type":"supergroup", "username":"other"}
        self.invite(999, foreign)
        self.message(999, "/bind", foreign)
        self.invite(3, self.group)
        self.invite(2, self.group, old="member", new="administrator")
        self.assertEqual(self.leave_chats(), [-901, -123])
        self.assertEqual(self.app.access.bound(), -123)
        self.message(41089, "/start", self.main)
        self.assertFalse(self.store.user(41089))

    def test_named_main_invite_does_not_publish_or_move_existing_cards(self):
        with self.store.db() as c:
            c.execute("UPDATE events SET roster_msg=149 WHERE id=?", (self.fixture.eid,))
        self.invite(2, self.main)
        self.assertEqual(self.leave_chats(), [])
        self.assertEqual(self.app.access.bound(), -123)
        self.assertEqual(self.store.get_setting("approved_group_invite"), -900)
        self.message(2, "/bind", self.main)
        self.assertEqual(self.app.access.bound(), -123)
        self.assertEqual(self.store.event(self.fixture.eid)["roster_msg"], 149)
        self.assertIn("Перенос требует отдельной настройки",self.api.calls[-1][1]["text"])

    def test_unbound_setup_requires_known_group_inviter_and_admin_rights(self):
        self.app.group = None
        chat = self.main
        self.message(2, "/bind", chat)
        self.assertFalse(self.app.access.bound())
        self.invite(3, chat)
        self.assertEqual(self.leave_chats(), [-900])
        self.invite(2, {"id": -555, "type": "channel", "username": PRIMARY_GROUP})
        self.assertEqual(self.leave_chats(), [-900, -555])
        self.invite(2, chat)
        self.assertEqual(self.leave_chats(), [-900, -555])
        self.assertFalse(self.app.access.bound())
        self.roles[700] = "member"
        self.message(2, "/bind", chat)
        self.assertFalse(self.app.access.bound())
        self.roles[700] = "administrator"
        self.message(2, "/bind", chat)
        self.assertEqual(self.app.access.bound(), -900)

    def test_lookup_failure_does_not_create_profile(self):
        original = self.api.call
        def bad_member(method, **params):
            if method == "getChatMember":
                raise APIError(503, "simulated retry")
            return original(method, **params)
        self.api.call = bad_member
        self.message(41444, "/start")
        self.assertFalse(self.store.user(41444))
        self.assertIn("Не удалось проверить", self.api.calls[-1][1]["text"])
