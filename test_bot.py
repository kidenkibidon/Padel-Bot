import concurrent.futures
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from core import RuleError, Store, level_for_rating
from bot import App, APIError, FIELDS, telegram_length, configure_private_commands, configure_group_commands


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.i = 0

    def call(self, method, **kwargs):
        self.calls.append((method, kwargs))
        self.i += 1
        return {"message_id": self.i, "status": "administrator"}

    def send(self, chat, text, keyboard=None):
        return self.call("sendMessage", chat_id=chat, text=text, reply_markup=keyboard)


class DomainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"test.sqlite3"
        self.now = 1800000000.0
        self.s = Store(self.path, lambda: self.now)
        self.api = FakeAPI()
        self.app = App(self.s, self.api, owner=999, group=-123)
        self.app.bot_id = 700
        for uid in range(1, 15):
            self.s.touch_user({"id": uid, "first_name": f"Player {uid}"}, True)
            self.s.register(uid, "", "C")
        self.data = dict(photo="file123", court="Court & Club", format="Mexicano",
                         start=self.now+30*3600, close_at=self.now+29*3600,
                         duration=90, capacity=4, location="https://maps.google.com/?q=1,2",
                         price=15000, currency="AED", payment_policy="later", included="Water & balls", levels=["C"])
        self.eid = self.s.save_event(999, self.data)
        self.s.publish(999, self.eid)

    def tearDown(self):
        self.tmp.cleanup()

    def fill(self):
        for uid in range(1, 5):
            self.s.join(self.eid, uid, "go")

    def test_payment_resubmission_notifies_organizer_once_through_telegram_path(self):
        eid = self.s.save_event(999, {**self.data, "payment_policy": "strict"})
        self.s.publish(999, eid)
        self.s.touch_user({"id": 999, "first_name": "Organizer"}, True)
        self.repeat_click(f"go:{eid}", uid=1)
        self.assertEqual(self.repeat_buttons()["Я оплатил"], f"pay_claim:{eid}")
        def delivered():
            return [payload for method, payload in self.api.calls
                    if method == "sendMessage" and payload["chat_id"] == 999
                    and "Заявка на проверку оплаты" in payload["text"]]

        self.repeat_click(f"pay_claim:{eid}", uid=1)
        self.app.deliver()
        self.assertEqual(len(delivered()), 1)
        self.repeat_click(f"paid:{eid}:1:0")
        self.repeat_click(f"pay_claim:{eid}", uid=1)
        self.repeat_click(f"pay_claim:{eid}", uid=1)
        self.app.deliver()
        self.assertEqual(len(delivered()), 2)
        button = delivered()[-1]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["callback_data"], f"participant:{eid}:1")
        self.repeat_click(f"paid:{eid}:1:1")
        self.assertEqual(self.s.entry(eid, 1)["status"], "confirmed")

    def test_tournament_card_uses_reference_sections_without_changing_names_or_buttons(self):
        for uid, status in ((1, "go"), (2, "queue"), (3, "no")):
            self.s.join(self.eid, uid, status)
        e = self.s.event(self.eid)
        card = self.app.card_text(e)
        for token in ("PADEL ESCAPE · Mexicano", "Дубай", "Уровни:", "Court &amp; Club",
                      "Открыть карту", "150.00 AED", "Включено:", "4 игроков · 1 корт",
                      "Запись открыта", "Идут: 1/4", "<b>Идут</b>", "Player 1"):
            self.assertIn(token, card)
        self.assertIn("Уровни: C\n\n📍", card)
        self.assertIn("с человека\n✅ Включено:", card)
        self.assertNotIn("T-00001", card)
        self.assertEqual(self.app.event_keyboard(self.eid)["inline_keyboard"],
                         [[{"text": "Иду", "callback_data": f"go:{self.eid}"},
                           {"text": "Не иду", "callback_data": f"no:{self.eid}"},
                           {"text": "Думаю", "callback_data": f"queue:{self.eid}"}],
                          [{"text": "Списки игроков", "callback_data": f"list:{self.eid}:0"}]])

    def test_nickname_in_profile_and_rating_rules_not_in_home(self):
        def actions():
            return {b["callback_data"] for row in
                    self.api.calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row}
        self.app.menu(999)
        self.assertIn("admin", actions())
        self.assertNotIn("rating_rules", actions())
        self.app.ranking(999)
        self.assertIn("rating_rules", actions())
        self.app.menu(1)
        self.assertNotIn("nickname", actions())
        self.repeat_click("profile", uid=1)
        self.assertIn("nickname", actions())
        self.repeat_click("nickname", uid=1)
        self.repeat_click("nickname_cancel", uid=1)
        self.assertIn("nickname", actions())

    def test_miniapp_launch_button_is_private_and_works_without_default_menu(self):
        self.app.mini_app_url = "https://test.example/miniapp/"
        self.app.menu(1)
        menu = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(menu[0][0]["web_app"], {"url": self.app.mini_app_url})
        message = {"from": {"id": 1, "first_name": "Player"}, "text": "/miniapp",
                   "chat": {"id": -123, "type": "supergroup"}}
        n = len(self.api.calls)
        self.app.handle({"message": message})
        self.assertEqual(len(self.api.calls), n)
        message["chat"] = {"id": 1, "type": "private"}
        self.app.handle({"message": message})
        only_row, = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(only_row[0]["web_app"], {"url": self.app.mini_app_url})

    def test_commands_button_opens_private_player_menu_and_hides_admin_from_players(self):
        self.app.mini_app_url = "https://test.example/miniapp/"
        self.app.handle({"message": {"from": {"id": 1, "first_name": "Player"},
            "chat": {"id": 1, "type": "private"}, "text": "/start"}})
        rows = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn({"text": "Команды", "callback_data": "commands"}, [b for row in rows for b in row])
        self.repeat_click("commands", uid=1)
        rows = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertTrue(any(b.get("callback_data") == "events" for row in rows for b in row))
        self.assertFalse(any(b.get("callback_data") == "admin" for row in rows for b in row))
        self.assertEqual(rows[0][0]["web_app"]["url"], self.app.mini_app_url)
        self.s.touch_user({"id": 999, "first_name": "Owner"}, True)
        self.s.register(999, "", "C")
        self.repeat_click("commands", uid=999)
        rows = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertTrue(any(b.get("callback_data") == "admin" for row in rows for b in row))
        self.s.setting("language:1", "en")
        self.app.handle({"message": {"from": {"id": 1, "first_name": "Player"},
            "chat": {"id": 1, "type": "private"}, "text": "/start"}})
        rows = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn({"text": "Commands", "callback_data": "commands"}, [b for row in rows for b in row])

    def test_commands_during_registration_preserves_tournament_invite(self):
        uid = 77
        self.app.handle({"message": {"from": {"id": uid, "first_name": "New"},
            "chat": {"id": uid, "type": "private"}, "text": f"/start ego_{self.eid}"}})
        before = self.s.session(uid)
        self.assertEqual(before["pending"], ["go", self.eid])
        rows = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertTrue(any(b.get("callback_data") == "commands" for row in rows for b in row))
        self.repeat_click("commands", uid=uid)
        rows = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertTrue(any(b.get("callback_data") == "commands_register" for row in rows for b in row))
        self.repeat_click("commands_register", uid=uid)
        self.assertEqual(self.s.session(uid), before)

    def test_optional_nickname_changes_only_public_label(self):
        self.s.join(self.eid, 1, "go")
        before = self.s.rating_profile(1)
        self.repeat_click("nickname", uid=1)
        self.app.handle({"message": {"from": {"id": 1, "first_name": "Original"}, "text":"Капитан <Тест>",
                                     "chat": {"id": 1, "type": "private"}}})
        self.assertEqual(self.s.user(1)["display"], "Original")
        self.assertEqual(self.s.rating_profile(1), before)
        self.assertIn("Капитан &lt;Тест&gt;", self.app.card_text(self.s.event(self.eid)))
        self.repeat_click("nickname", uid=1)
        self.repeat_click("nickname_clear", uid=1)
        self.assertFalse(self.s.user(1)["nickname"])
        self.assertIn(self.s.user(1)["display"], self.app.card_text(self.s.event(self.eid)))

    def test_guest_signup_reserves_seat_without_user_or_dm(self):
        self.repeat_click(f"ae:{self.eid}")
        self.repeat_click(self.repeat_buttons()["Добавить гостя без регистрации"])
        self.repeat_text("Зоя | 3.50")
        guest = self.s.signup_guests(self.eid)[0]
        self.assertEqual(guest["name"], "Зоя")
        self.assertIn(f"g:{guest['id']}", self.app.live_names(self.eid, self.s.live_rounds(self.eid)))
        self.assertIn("Зоя · гость", self.app.roster_text(self.eid)[0])
        for uid in (1,2,3):
            self.assertEqual(self.s.join(self.eid, uid, "go"), "confirmed")
        self.assertEqual(self.s.join(self.eid, 4, "go"), "ready")
        self.assertEqual(len(self.s.entries(self.eid)), 4)
        self.assertIn("Идут: 4/4", self.app.card_text(self.s.event(self.eid)))
        self.assertNotIn("3.50", self.app.card_text(self.s.event(self.eid)))
        with self.assertRaisesRegex(RuleError, "Нет свободных"):
            self.s.signup_guest(999, self.eid, "Лея", 2.5)
        self.s.remove_signup_guest(999, self.eid, guest["id"])
        self.assertEqual(self.s.join(self.eid, 4, "go"), "confirmed")

    def test_photo_caption_keeps_full_roster_via_button(self):
        entries = [dict(status="confirmed",display="🟠"*30,full_name="",level="B",user_id=i) for i in range(1,25)]
        e = self.s.event(self.eid)
        caption = self.app.card_text(e, entries, budget=1024)
        self.assertLessEqual(telegram_length(caption), 1024)
        self.assertIn("Полный список", caption)
        self.app.handle({"callback_query": {"id":"q", "from":{"id":1,"first_name":"P"},
            "data":f"list:{self.eid}:0", "message":{"message_id":42,"photo":[{"file_id":"p"}],
                                                   "chat":{"id":1,"type":"private"}}}})
        self.assertEqual(self.api.calls[-1][0], "sendMessage")
        self.assertIn("Состав турнира", self.api.calls[-1][1]["text"])

    def test_admin_can_withdraw_self_confirmed_player_with_payment_preserved(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        joined = self.s.entry(self.eid, 1)["joined_at"]
        self.s.organizer_check(999, self.eid, 1, True, joined)
        self.repeat_click(f"participant:{self.eid}:1")
        self.repeat_click(self.repeat_buttons()["Снять с турнира"])
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        confirm = self.repeat_buttons()["Подтвердить снятие"]
        self.repeat_click(confirm, uid=2)
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        self.repeat_click(confirm)
        self.repeat_click(confirm)
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "declined")
        self.assertEqual(self.s.entry(self.eid, 1)["paid_amount"], 15000)
        self.assertNotIn(1, self.s.organizer_checked(self.eid))
        self.assertEqual(self.s.join(self.eid, 2, "go"), "confirmed")

    def test_admin_can_add_after_registration_closed_before_start(self):
        self.now = self.data["close_at"] + 1
        self.s.tick()
        self.assertEqual(self.s.event(self.eid)["status"], "closed")
        with self.assertRaisesRegex(RuleError, "Запись закрыта"):
            self.s.join(self.eid, 1, "go")
        self.repeat_click(f"ae:{self.eid}")
        self.repeat_click(self.repeat_buttons()["Добавить игрока"])
        self.repeat_text(self.s.player_ref(1))
        self.repeat_click(self.repeat_buttons()["Подтвердить"])
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")

    def test_admin_cannot_withdraw_a_player_with_saved_round(self):
        for uid in (1, 2, 3, 4):
            self.s.join(self.eid, uid, "go")
        self.s.live_save_round(999,self.eid,1,
                               [{"a":["p:1","p:2"],"b":["p:3","p:4"],"score_a":12,"score_b":8}],
                               self.s.live_rounds(self.eid)["revision"])
        with self.assertRaisesRegex(RuleError, "сыгранный раунд"):
            self.s.withdraw_preview(self.eid,1)
        self.assertEqual(self.s.entry(self.eid,1)["status"],"confirmed")

    def test_admin_user_search_matches_name_nickname_and_username_in_large_roster(self):
        for i in range(50,460):
            self.s.touch_user({"id":i, "first_name":"Другой игрок", "username":f"player_{i}"}, True)
            self.s.register(i,"","C")
        self.s.touch_user({"id":459,"first_name":"Пётр","last_name":"Грачёв","username":"PJServe"},True)
        self.s.set_nickname(459,"Капитан")
        self.s.touch_user({"id":460,"first_name":"Не зарегистрирован","username":"PJServeNew"},True)
        self.repeat_click("users:0")
        self.repeat_click(self.repeat_buttons()["Найти игрока"])
        for value in ("грачев ПЕТ", "капит", "@pJsErVe"):
            self.repeat_text(value)
            buttons = self.repeat_buttons()
            self.assertEqual([v for v in buttons.values() if v.startswith("person:")], ["person:459"])
        self.repeat_click("person:459")
        self.assertIn("К результатам поиска", self.repeat_buttons())
        self.repeat_click(self.repeat_buttons()["К результатам поиска"])
        self.repeat_text("совсемнет")
        self.assertIn("найдено: 0", self.api.calls[-1][1]["text"])
        self.assertIn("Все участники", self.repeat_buttons())
        self.repeat_click("users_search",uid=2)
        self.assertIsNone(self.s.session(2))

    def test_profile_unique_after_username_change(self):
        self.s.touch_user({"id": 1, "first_name": "New", "username": "new_name"}, True)
        self.s.register(1, "Different", "A")
        u = self.s.user(1)
        self.assertEqual(u["level"], "C")
        self.assertEqual(u["username"], "new_name")
        self.assertEqual(self.s.join(self.eid, 1, "go"), "confirmed")

    def test_last_place_concurrency(self):
        for uid in range(1, 4):
            self.s.join(self.eid, uid, "go")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda uid: self.s.join(self.eid, uid, "go"), range(4, 12)))
        self.assertEqual(results.count("confirmed"), 1)
        self.assertEqual(results.count("ready"), 7)
        self.assertEqual(sum(r["status"] == "confirmed" for r in self.s.entries(self.eid)), 4)

    def test_duplicate_click_not_duplicate_entry(self):
        self.s.join(self.eid, 1, "go")
        self.s.join(self.eid, 1, "go")
        self.assertEqual(len(self.s.entries(self.eid)), 1)

    def test_thinking_is_shown_in_tournament_card_without_reserving_a_place(self):
        self.s.join(self.eid, 1, "queue")
        self.assertEqual(self.s.entries(self.eid)[0]["status"], "unsure")
        e = self.s.event(self.eid)
        self.assertIn("Думает: 1", self.app.card_text(e))
        self.assertIn("<b>Думает</b>", self.app.card_text(e))
        self.assertIn("— Думает", self.app.roster_text(self.eid)[0])

    def test_fifo_waitlist_reserves_and_stale_offer_buttons_do_not_mutate(self):
        self.fill()
        self.s.join(self.eid, 5, "go")
        self.s.join(self.eid, 1, "no")
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "ready")
        self.assertEqual(self.s.join(self.eid, 7, "go"), "ready")
        with self.assertRaises(RuleError):
            self.s.answer_offer(self.eid, 5, 1, True)
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "ready")
        self.assertEqual([n["user_id"] for n in self.s.vacancy_tasks() if n["active"]], [5])
        self.assertEqual(self.s.join(self.eid, 5, "go"), "confirmed")

    def test_multiple_vacancies_each_have_their_own_durable_fifteen_minute_offer(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self.now = datetime(2027, 1, 15, 15, tzinfo=ZoneInfo("Asia/Dubai")).timestamp()
        self.fill()
        for uid in (5, 6, 7):
            self.s.join(self.eid, uid, "go")
        self.s.join(self.eid, 1, "no")
        self.s.join(self.eid, 2, "no")
        notices = [n for n in self.s.vacancy_tasks() if n["active"]]
        self.assertEqual([n["user_id"] for n in notices], [5,6])
        for i, notice in enumerate(notices):
            self.assertIn("15 минут", notice["text"])
            self.s.vacancy_result(notice, 100+i)
        self.s = Store(self.path, lambda: self.now)
        self.now += 899
        self.s.tick()
        self.assertFalse([n for n in self.s.vacancy_tasks() if n["user_id"]==7])
        self.now += 1
        self.s.tick()
        self.assertEqual([n["user_id"] for n in self.s.vacancy_tasks() if n["active"]], [7])
        self.assertEqual([self.s.entry(self.eid, u)["status"] for u in (5,6,7)], ["ready"] * 3)

    def test_sleep_exception_is_recent_queue_or_this_group_activity(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self.now = datetime(2027, 1, 15, 23, tzinfo=ZoneInfo("Asia/Dubai")).timestamp()
        self.s.setting("group_id", -123)
        self.fill()
        self.s.join(self.eid, 5, "go")
        self.s.join(self.eid, 6, "go")
        self.now += 1801
        self.s.group_activity(-999, 5, self.now)
        self.s.group_activity(-123, 6, self.now)
        self.s.join(self.eid, 1, "no")
        first, = self.s.vacancy_tasks()
        self.assertEqual(first["user_id"], 6)
        self.s.vacancy_result(first, 100)
        self.now += 901
        self.s.tick()
        self.assertFalse([n for n in self.s.vacancy_tasks() if n["active"]])
        self.s.group_activity(-123, 5, self.now)
        self.s.tick()
        second, = [n for n in self.s.vacancy_tasks() if n["active"]]
        self.assertEqual(second["user_id"], 5)

    def test_unsure_not_promoted(self):
        self.s.join(self.eid, 5, "queue")
        self.s.tick()
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "unsure")
        self.assertEqual(self.s.join(self.eid, 5, "go"), "confirmed")

    def test_ready_time_not_unsure_time_sets_priority(self):
        self.fill()
        self.s.join(self.eid, 5, "queue")
        self.now += 10
        self.s.join(self.eid, 6, "go")
        self.now += 10
        self.s.join(self.eid, 5, "go")
        self.s.join(self.eid, 1, "no")
        self.assertEqual(self.s.entry(self.eid, 6)["status"], "ready")
        first, = self.s.vacancy_tasks()
        self.assertEqual(first["user_id"], 6)

    def test_payment_retained_after_cancellation_private(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        self.s.join(self.eid, 1, "no")
        en = self.s.entry(self.eid, 1)
        self.assertEqual(en["paid_amount"], 15000)
        self.assertEqual(en["paid"], 1)
        text = self.app.card_text(self.s.event(self.eid))
        roster, _ = self.app.roster_text(self.eid)
        self.assertNotIn("Оплачено", text + roster)
        self.assertNotIn("paid", text + roster)

    def test_price_edit_keeps_historical_payment_currency_guard(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        changed = dict(self.data, price=20000)
        self.s.save_event(999, changed, self.eid)
        self.assertEqual(self.s.entry(self.eid, 1)["paid_amount"], 15000)
        with self.assertRaises(RuleError):
            self.s.save_event(999, dict(changed, currency="USD"), self.eid)

    def test_unauthorized_admin_callbacks_no_mutation(self):
        self.s.join(self.eid, 1, "go")
        actions = [f"paid:{self.eid}:1:1", "setlevel:1:8", f"move:{self.eid}:1:no",
                   "users:0", f"ae:{self.eid}", f"participants:{self.eid}:0", "broadcast"]
        for action in actions:
            self.app.handle({"callback_query": {"id": "q", "from": {"id": 1, "first_name": "P"},
                "data": action, "message": {"message_id": 1, "chat": {"id": 1, "type": "private"}}}})
        self.assertEqual(self.s.entry(self.eid, 1)["paid"], 0)
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        self.assertEqual(self.s.user(1)["level"], "C")
        self.assertTrue(all("Доступ только" in p["text"] for m,p in self.api.calls if m == "sendMessage"))

    def test_unregistered_and_level_constraints(self):
        self.s.touch_user({"id": 20, "first_name": "N"}, True)
        with self.assertRaises(RuleError):
            self.s.join(self.eid, 20, "go")
        self.s.set_level(999, 1, "B")
        with self.assertRaises(RuleError):
            self.s.join(self.eid, 1, "go")
        self.assertEqual(self.s.join(self.eid, 1, "go", force=True, actor=999), "confirmed")

    def test_capacity_cannot_shrink_below_occupied(self):
        data = dict(self.data, capacity=8)
        self.s.save_event(999, data, self.eid)
        for uid in range(1, 6):
            self.s.join(self.eid, uid, "go")
        with self.assertRaises(RuleError):
            self.s.save_event(999, self.data, self.eid)

    def test_closed_cancelled_completed(self):
        self.fill()
        self.s.join(self.eid, 5, "go")
        self.s.join(self.eid, 1, "no")
        self.s.change_status(999, self.eid, "closed")
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "ready")
        with self.assertRaises(RuleError):
            self.s.join(self.eid, 6, "go")
        self.s.join(self.eid, 2, "no")
        self.s.change_status(999, self.eid, "cancelled")
        self.s.tick()
        self.assertFalse(any(n["kind"] in ("offer", "reminder") for n in self.s.due_notifications()))

    def test_reminder_dedup_after_restart(self):
        self.s.join(self.eid, 1, "go")
        self.s.tick()
        self.now += 6*3600
        self.s.tick()
        due = [n for n in self.s.due_notifications() if n["kind"] == "reminder"]
        self.assertEqual(len(due), 1)
        self.assertTrue(self.s.notification_valid(due[0]))
        self.s.notification_result(due[0], "sent")
        self.s = Store(self.path, lambda: self.now)
        self.s.tick()
        self.assertFalse(self.s.due_notifications())

    def test_late_join_no_past_reminders(self):
        self.now += 29.2*3600
        self.s.join(self.eid, 1, "go", force=True, actor=999)
        self.s.tick()
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM outbox WHERE kind='reminder'").fetchone()[0], 0)

    def test_reschedule_invalidates_old_reminders(self):
        self.s.join(self.eid, 1, "go")
        self.s.tick()
        self.now += 6*3600
        old = self.s.due_notifications()[0]
        self.s.save_event(999, dict(self.data, start=self.data["start"]+86400, close_at=self.data["close_at"]+86400), self.eid)
        self.assertFalse(self.s.notification_valid(old))
        self.s.tick()
        self.assertFalse(any(n["kind"] == "reminder" for n in self.s.due_notifications()))

    def test_cancelled_then_rejoined_old_reminder_invalid(self):
        self.s.join(self.eid, 1, "go")
        self.s.tick()
        self.now += 6*3600
        old = self.s.due_notifications()[0]
        self.s.join(self.eid, 1, "no")
        self.now += 1
        self.s.join(self.eid, 1, "go")
        self.assertFalse(self.s.notification_valid(old))

    def test_publish_optional_photo_and_required_future(self):
        eid = self.s.save_event(999, dict(self.data, photo=None))
        self.s.publish(999, eid)
        self.assertEqual(self.s.event(eid)["status"], "published")
        past = self.s.save_event(999, dict(self.data, start=self.now-1, close_at=self.now-2))
        with self.assertRaises(RuleError):
            self.s.publish(999, past)
        with self.assertRaises(RuleError):
            self.s.publish(999, self.eid)

    def test_backup_restore_profiles_entries_payment(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        backup = Path(self.tmp.name)/"backup.sqlite3"
        self.s.backup(backup)
        restored = Store(backup, lambda: self.now)
        self.assertEqual(restored.user(1)["level"], "C")
        self.assertEqual(restored.entry(self.eid, 1)["paid_amount"], 15000)

    def test_html_escape_and_paginated_roster(self):
        self.s.touch_user({"id": 1, "first_name": "<script>&"}, True)
        self.s.join(self.eid, 1, "go")
        text, _ = self.app.roster_text(self.eid)
        self.assertIn("&lt;script&gt;&amp;", text)
        self.assertIn("Court &amp; Club", self.app.card_text(self.s.event(self.eid)))

    def test_registration_flow_with_return_to_event(self):
        uid = 100
        def msg(text):
            self.app.handle({"message": {"from": {"id": uid, "first_name": "Егор"}, "chat": {"id": uid, "type": "private"}, "text": text}})
        def click(data):
            self.app.handle({"callback_query": {"id": "q", "from": {"id": uid, "first_name": "Егор"},
                "data": data, "message": {"message_id": 1, "chat": {"id": uid, "type": "private"}}}})
        msg(f"/start ego_{self.eid}")
        self.assertEqual(self.s.session(uid)["step"], "level")
        click("level_v2:C")
        self.assertEqual(self.s.user(uid)["level"], "C")
        self.assertEqual(self.s.entry(self.eid, uid)["status"], "confirmed")
        self.assertIsNone(self.s.session(uid))

    def test_group_signup_uses_private_popup_without_chat_messages(self):
        self.app.handle({"callback_query": {"id": "q", "from": {"id": 1, "first_name": "P"}, "data": f"go:{self.eid}",
            "message": {"message_id": 10, "chat": {"id": -123, "type": "supergroup"}}}})
        call = self.api.calls[-1]
        self.assertEqual(call[0], "answerCallbackQuery")
        self.assertIn("Вы записаны", call[1]["text"])
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        self.assertFalse(any(m == "sendMessage" for m,p in self.api.calls))

    def test_photo_publication_refresh_does_not_duplicate(self):
        self.app.refresh()
        e = self.s.event(self.eid)
        self.assertIsNotNone(e["photo_msg"])
        self.assertEqual(e["photo_msg"], e["roster_msg"])
        photo = next(p for m,p in self.api.calls if m == "sendPhoto")
        self.assertIn("PADEL ESCAPE", photo["caption"])
        self.assertEqual(photo["reply_markup"], self.app.event_keyboard(self.eid, group_card=True))
        self.s.join(self.eid, 1, "go")
        self.app.refresh()
        self.assertEqual(sum(m == "sendPhoto" for m,p in self.api.calls), 1)
        self.assertEqual(sum(m == "sendMessage" for m,p in self.api.calls), 0)
        self.assertTrue(any(m == "editMessageMedia" and "Идут: 1/4" in p["media"]["caption"] for m,p in self.api.calls))

    def test_broadcast_is_private_and_not_sent_without_confirm(self):
        self.app.admin_callback(999, ["broadcast"])
        self.assertEqual(self.s.due_notifications(), [])
        self.s.session(999, {"kind": "broadcast_confirm", "target": str(self.eid), "text": "Hello"})
        self.s.join(self.eid, 1, "go")
        self.app.admin_callback(999, ["broadcast_confirm"])
        self.assertEqual(len(self.s.due_notifications()), 1)
        self.assertEqual(self.s.due_notifications()[0]["user_id"], 1)

    def test_wizard_persists_and_creates_draft(self):
        session = {"kind": "wizard", "index": 0, "data": dict(self.data)}
        self.s.session(999, session)
        restored = Store(self.path, lambda: self.now)
        self.assertEqual(restored.session(999)["data"]["court"], self.data["court"])
        self.app.save_wizard(999, session)
        self.assertEqual(len(self.s.events()), 2)
        self.assertEqual(self.s.events()[-1]["status"], "draft")

    def test_payment_link_button_and_note_render_in_same_live_card(self):
        url = "https://checkout.example/pay?event=42&lang=ru"
        self.repeat_click(f"edit_pay_url:{self.eid}")
        self.assertEqual(FIELDS[self.s.session(999)["index"]][0], "payment_url")
        for bad in ("http://checkout.example/pay", "https://checkout.example@other.example/pay",
                    "https://checkout.example:9999/pay", "https://checkout.example/with space"):
            self.repeat_text(bad)
            self.assertEqual(FIELDS[self.s.session(999)["index"]][0], "payment_url")
        self.repeat_text(url)
        self.assertIsNone(self.s.session(999))
        self.assertEqual(self.s.event(self.eid)["payment_url"], url)
        self.app.refresh()
        cards = [p for m,p in self.api.calls if m == "sendPhoto" and p.get("chat_id") == -123]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertTrue(card["caption"].endswith("<b>Оплата не подтверждается автоматически.</b>"))
        self.assertNotIn(url, card["caption"])
        self.assertEqual(card["reply_markup"]["inline_keyboard"][0][0],
                         {"text":"💳 ОПЛАТИТЬ","style":"success","url":url})
        self.assertLessEqual(telegram_length(card["caption"]), 1024)
        self.repeat_click(f"edit_pay_url:{self.eid}")
        self.repeat_click(self.repeat_buttons()["Без ссылки"])
        self.app.refresh()
        edits = [p for m,p in self.api.calls if m == "editMessageMedia" and p.get("chat_id")==-123]
        self.assertNotIn("предоплаты", edits[-1]["media"]["caption"])
        self.assertFalse(any(b.get("url") == url for row in edits[-1]["reply_markup"]["inline_keyboard"] for b in row))

    def test_payment_link_is_not_copied_or_shown_on_cancelled_event(self):
        self.s.save_event(999, dict(self.data, payment_url="https://checkout.example/specific"), self.eid)
        self.repeat_click(f"repeat:{self.eid}")
        self.assertNotIn("payment_url", self.s.session(999)["data"])
        self.repeat_click(f"copy:{self.eid}")
        self.assertNotIn("payment_url", self.s.session(999)["data"])
        self.s.change_status(999, self.eid, "cancelled")
        self.assertNotIn("предоплаты", self.app.card_text(self.s.event(self.eid)))
        self.assertFalse(any("url" in row[0] for row in self.app.event_keyboard(self.eid)["inline_keyboard"]))

    def test_full_admin_wizard_to_publication(self):
        self.app.admin_callback(999, ["new"])
        inputs = [
            {"photo": [{"file_id": "new_photo"}]},
            {"text": "Padel Club"}, {"text": "Americano"}, {"text": "20.01.2030 19:00"},
            {"text": "90"}, {"text": "8"}, {"location": {"latitude": 25.1, "longitude": 55.2}},
            {"text": "150.50"}, {"text": "AED"}, {"text": "Вода и мячи"},
            {"text": "D+, C, C+"}, {"text": "-"},
        ]
        for payload in inputs:
            self.app.handle({"message": {"from": {"id": 999, "first_name": "Егор"},
                "chat": {"id": 999, "type": "private"}, **payload}})
        event = self.s.events()[-1]
        self.assertEqual(event["price"], 15050)
        self.assertEqual(event["capacity"], 8)
        self.assertEqual(event["status"], "draft")
        self.assertEqual(FIELDS[self.s.session(999)["index"]][0], "payment_url")
        self.wiz("skip")
        self.assertIsNone(self.s.session(999))
        self.app.admin_callback(999, ["publish", str(event["id"])])
        self.app.refresh()
        self.assertIsNotNone(self.s.event(event["id"])["roster_msg"])

    def test_long_public_lists_fit_and_private_names_remain_complete(self):
        for uid in range(30, 230):
            self.s.touch_user({"id": uid, "first_name": "Имя" * 20, "username": "u" * 25 + str(uid)}, True)
            self.s.register(uid, "Полное имя" * 10, "C")
            self.s.join(self.eid, uid, "no")
        text = self.app.card_text(self.s.event(self.eid))
        self.assertLess(len(text), 3900)
        self.assertIn("Полный список", text)
        roster, _ = self.app.roster_text(self.eid)
        self.assertIn("Имя" * 20, roster)
        self.assertNotIn("tg://", roster)
        self.assertNotIn("@", roster)

    def wiz(self, action, value=None, uid=999):
        session = self.s.session(uid)
        parts = ["wiz", session["token"], action]
        if value is not None:
            parts.append(str(value))
        self.app.wizard_callback(uid, parts)

    def test_exact_eleven_levels(self):
        self.assertEqual(self.app.levels, ["D", "D+", "C-", "C", "C+", "B-", "B", "B+", "A-", "A", "A+"])

    def test_all_steps_skip_to_incomplete_draft_and_publish_guard(self):
        self.app.admin_callback(999, ["new"])
        for _ in FIELDS[:-1]:
            self.wiz("skip")
        self.assertIsNone(self.s.session(999))
        event = self.s.events()[0]  # Undated draft sorts first.
        self.assertEqual(event["status"], "draft")
        self.assertEqual(json.loads(event["data"]), {"currency": "AED", "payment_policy": "strict"})
        text = self.app.card_text(event)
        for unwanted in ("💰", "Включено", "Открыть карту", "1970", "*", "None"):
            self.assertNotIn(unwanted, text)
        with self.assertRaisesRegex(RuleError, "Дата и время"):
            self.s.publish(999, event["id"])

    def test_multiselect_toggle_and_stale_buttons(self):
        levels_index = next(i for i, (key, _) in enumerate(FIELDS) if key == "levels")
        self.app.wizard_prompt(999, {"kind": "wizard", "index": levels_index, "data": dict(self.data, levels=[])})
        old = self.s.session(999)["token"]
        self.wiz("level", 0)
        self.assertEqual(self.s.session(999)["token"], old)
        self.wiz("level", 3)
        self.assertEqual(self.s.session(999)["data"]["levels"], ["D", "C"])
        self.wiz("level", 0)
        self.wiz("done")
        self.assertEqual(self.s.session(999)["index"], levels_index + 1)
        with self.assertRaises(RuleError):
            self.app.wizard_callback(999, ["wiz", old, "level", "1"])
        self.assertEqual(self.s.session(999)["data"]["levels"], ["C"])
        self.wiz("back")
        self.assertEqual(self.s.session(999)["index"], levels_index)

    def test_draft_autosave_restart_cancel_trash_restore_delete(self):
        self.app.admin_callback(999, ["new"])
        self.wiz("skip")
        session = self.s.session(999)
        session["data"]["court"] = "Saved court"
        session["index"] = 2
        self.app.wizard_prompt(999, session)
        eid = self.s.session(999)["eid"]
        restored = Store(self.path, lambda: self.now)
        self.assertEqual(restored.event(eid)["court"], "Saved court")
        self.assertEqual(restored.session(999)["index"], 2)
        self.wiz("cancel")
        self.assertIsNone(self.s.session(999))
        self.s.trash_draft(999, eid)
        self.assertEqual(self.s.event(eid)["status"], "trash")
        with self.assertRaises(RuleError):
            self.s.publish(999, eid)
        self.s.trash_draft(999, eid, restore=True)
        self.assertEqual(self.s.event(eid)["court"], "Saved court")
        with self.assertRaises(RuleError):
            self.s.trash_draft(999, eid, delete=True)
        self.s.trash_draft(999, eid)
        self.app.admin_callback(999, ["delete_draft", str(eid)])
        self.assertEqual(self.s.event(eid)["status"], "trash")
        confirm = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.app.admin_callback(999, confirm.split(":"))
        with self.assertRaises(RuleError):
            self.s.event(eid)
        with self.assertRaises(RuleError):
            self.s.trash_draft(999, self.eid)

    def test_cancelled_events_in_trash_and_purge_preserves_notice(self):
        self.s.join(self.eid, 1, "go")
        self.s.change_status(999, self.eid, "cancelled")
        self.app.event_list(999, "trash")
        self.assertIn("trash_clear", [b["callback_data"] for row in
            self.api.calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row])
        self.assertFalse(self.app.event_keyboard(self.eid)["inline_keyboard"])
        self.s.trash_draft(999, self.eid, delete=True)
        with self.assertRaises(RuleError):
            self.s.event(self.eid)
        notices = [n for n in self.s.due_notifications() if n["kind"] == "cancel"]
        self.assertEqual(len(notices), 1)
        self.assertIsNone(notices[0]["event_id"])

    def test_purge_trash_confirm_snapshot_and_keep_active(self):
        first = self.s.save_event(999, self.data)
        self.s.trash_draft(999, first)
        count, token = self.s.trash_snapshot()
        self.assertEqual(count, 1)
        second = self.s.save_event(999, self.data)
        self.s.trash_draft(999, second)
        with self.assertRaises(RuleError):
            self.s.purge_trash(999, token)
        count, token = self.s.trash_snapshot()
        self.assertEqual(count, 2)
        self.assertEqual(self.s.purge_trash(999, token), 2)
        self.assertEqual(self.s.event(self.eid)["status"], "published")
        self.assertEqual(self.s.trash_snapshot()[0], 0)

    def test_cancelled_trash_confirmation_permissions_expiry_and_snapshot(self):
        self.s.join(self.eid, 1, "go")
        self.repeat_click(f"status_yes:{self.eid}:cancel_event")
        self.assertEqual(self.s.event(self.eid)["status"], "cancelled")
        buttons = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn(f"ae:{self.eid}", {b["callback_data"] for row in buttons for b in row})
        self.app.admins.add(998)
        self.app.admin_callback(999, ["delete_draft", str(self.eid)])
        yes, no = (b["callback_data"].split(":") for b in
                   self.api.calls[-1][1]["reply_markup"]["inline_keyboard"][0])
        with self.assertRaises(RuleError):
            self.app.admin_callback(1, yes)
        with self.assertRaises(RuleError):
            self.app.admin_callback(998, yes)
        self.app.admin_callback(999, no)
        with self.assertRaises(RuleError):
            self.app.admin_callback(999, yes)
        self.assertEqual(self.s.event(self.eid)["status"], "cancelled")
        self.app.admin_callback(999, ["trash_clear"])
        old = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")
        self.now += 305
        with self.assertRaises(RuleError):
            self.app.admin_callback(999, old)
        self.app.admin_callback(999, ["trash_clear"])
        fresh = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")
        self.app.admin_callback(999, fresh)
        with self.assertRaises(RuleError):
            self.s.event(self.eid)
        with self.assertRaises(RuleError):
            self.app.admin_callback(999, fresh)

    def test_cancelled_trash_protects_recorded_ratings_and_group_card(self):
        self.s.change_status(999, self.eid, "cancelled")
        with self.s.db() as c:
            c.execute("UPDATE events SET roster_msg=123, dirty=1 WHERE id=?", (self.eid,))
        with self.assertRaises(RuleError):
            self.s.trash_draft(999, self.eid, delete=True)
        with self.s.db() as c:
            c.execute("UPDATE events SET dirty=0 WHERE id=?", (self.eid,))
            c.execute("INSERT INTO rating_history VALUES(?,?,?,?,?)", (self.eid, 1, 3.0, 3.02, 0.02))
        with self.assertRaises(RuleError):
            self.s.trash_draft(999, self.eid, delete=True)
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT delta FROM rating_history WHERE event_id=?", (self.eid,)).fetchone()[0], 0.02)

    def test_score_points_ties_via_private_telegram_entry(self):
        updated = dict(self.data, capacity=12)
        self.s.save_event(999, updated, self.eid)
        for uid in range(1, 13):
            self.s.join(self.eid, uid, "go")
        self.repeat_click(f"complete:{self.eid}")
        self.repeat_click(self.repeat_buttons()["Итоговые очки"])
        totals = (90,87,82,82,79,74,70,67,64,61,60,56)
        self.repeat_text("\n".join(f"{i} {n}" for i,n in enumerate(totals,1)))
        self.assertEqual(self.s.results(self.eid), {})
        self.repeat_click(self.repeat_buttons()["Подтвердить результаты"])
        places = self.s.results(self.eid)
        self.assertEqual((places[3], places[4], places[5]), (3,3,5))
        self.assertEqual(self.s.get_setting(f"event_scoring:{self.eid}")["version"], 4)
        self.assertEqual(self.s.rating_profile(4)["rated_events"], 1)

    def test_aggregate_scoring_uses_both_relative_margin_and_prior_skill(self):
        from scoring import changes_v1
        even = {1:4.0, 2:4.0}
        close = [[1,90],[2,82]]
        wide = [[1,90],[2,60]]
        def delta(before, scores):
            return changes_v1(before, {}, "points", scores)[1]
        self.assertGreater(delta(even, wide), delta(even, close))
        self.assertGreater(delta({1:4.0, 2:4.5}, close), delta(even, close))
        self.assertEqual(delta(even, [[1,81],[2,81]]), 0.0)
        self.assertLess(delta({1:4.5, 2:4.0}, [[1,81],[2,81]]), 0.0)
        self.assertAlmostEqual(delta(even, close), delta(even, [[1,180],[2,164]]))
        self.assertLessEqual(delta({1:1.0, 2:7.0}, [[1,100],[2,0]]), .20)

    def test_scoring_v1_rounds_strength_margin_and_cap(self):
        from scoring import changes_v1, validate_scores
        even = {1:3.0, 2:3.0, 3:3.0, 4:3.0}
        narrow = [[1,2,3,4,11,10]]
        wide = [[1,2,3,4,11,0]]
        with self.assertRaises(ValueError):
            validate_scores("rounds", [[1,1,3,4,11,0]], even)
        self.assertGreater(changes_v1(even, {}, "rounds", wide)[1], changes_v1(even, {}, "rounds", narrow)[1])
        self.assertGreater(changes_v1(even, {}, "rounds", wide)[1], changes_v1(even, {1:8}, "rounds", wide)[1])
        strong = {1:3.0,2:4.0,3:3.0,4:3.0}
        self.assertLess(changes_v1(strong, {}, "rounds", wide)[1], changes_v1(even, {}, "rounds", wide)[1])
        self.assertTrue(all(abs(v) <= .20 for v in changes_v1(strong, {}, "rounds", wide).values()))

    def test_rounds_saved_and_later_replay_keeps_legacy_formula(self):
        self.fill()
        places = {1:1, 2:1, 3:3, 4:3}
        self.s.save_results(999, self.eid, places, places, {})
        # Emulate an approved no-version event with a genuine original replay.
        with self.s.db() as c:
            c.execute("DELETE FROM settings WHERE key=?", (f"event_scoring:{self.eid}",))
            self.s._rebuild_ratings(c)
        self.assertIsNone(self.s.get_setting(f"event_scoring:{self.eid}"))
        old = self.s.event_rating_changes(self.eid)
        data = dict(self.data, start=self.data["start"]+3600, close_at=self.data["close_at"]+3600)
        later = self.s.save_event(999, data)
        self.s.publish(999, later)
        for u in places:
            self.s.join(later, u, "go")
        self.repeat_click(f"complete:{later}")
        self.repeat_click(self.repeat_buttons()["Счёт раундов / пар"])
        ids = self.s.session(999)["participants"]
        self.repeat_text("1 2 3 4 11 5")
        for uid in ids:
            self.repeat_click(self.repeat_buttons()[str(places[uid])])
        self.repeat_click(self.repeat_buttons()["Подтвердить результаты"])
        self.assertEqual(self.s.get_setting(f"event_scoring:{later}")["mode"], "rounds")
        self.assertEqual(self.s.event_rating_changes(self.eid), old)
        self.assertEqual(self.s.rating_profile(1)["rated_events"], 2)

    def test_copy_is_clean_draft_without_date_entries_or_payments(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        self.app.admin_callback(999, ["copy", str(self.eid)])
        session = self.s.session(999)
        eid = session["eid"]
        self.assertNotEqual(eid, self.eid)
        self.assertEqual(self.s.event(eid)["status"], "draft")
        self.assertEqual(self.s.entries(eid), [])
        data = json.loads(self.s.event(eid)["data"])
        self.assertNotIn("start", data)
        self.assertNotIn("close_at", data)
        self.assertEqual(data["court"], self.data["court"])
        self.assertEqual(self.s.entry(self.eid, 1)["paid"], 1)


    def repeat_click(self, data, uid=999, private=True):
        self.app.handle({"callback_query": {"id": "test", "data": data,
                        "from": {"id": uid, "first_name": "Test"},
                        "message": {"message_id": 42,
                                    "chat": {"id": uid if private else -123,
                                             "type": "private" if private else "supergroup"}}}})

    def repeat_text(self, text):
        self.app.handle({"message": {"from": {"id": 999, "first_name": "Test"}, "text": text,
                                     "chat": {"id": 999, "type": "private"}}})

    def repeat_buttons(self):
        for method, payload in reversed(self.api.calls):
            if method in ("sendMessage", "editMessageText") and payload.get("reply_markup"):
                buttons = payload["reply_markup"]["inline_keyboard"]
                return {button["text"]: button["callback_data"] for row in buttons for button in row}
        self.fail("No interactive message")

    def test_repeat_completed_tournament_is_private_until_confirmed(self):
        self.fill()
        self.s.paid(999, self.eid, 1, True)
        self.now = self.data["start"] + self.data["duration"] * 60 + 1
        self.s.save_results(999, self.eid, {n: n for n in range(1, 5)}, set(range(1, 5)), {})
        player_before = self.s.rating_profile(1)
        self.app.refresh()
        self.api.calls.clear()

        self.repeat_click(f"ae:{self.eid}")
        self.repeat_click(self.repeat_buttons()["Повторить турнир"])
        dates = [action for action in self.repeat_buttons().values() if ":day:" in action]
        self.assertEqual(len(dates), 14)
        self.repeat_click(dates[2])
        same = next(action for text, action in self.repeat_buttons().items() if "Как в исходном" in text)
        self.repeat_click(same)
        preview = self.repeat_buttons()
        self.assertEqual(len(self.s.events()), 1)
        self.assertTrue(any(method == "editMessageText" and "Предпросмотр" in call["text"] and
                            "Court &amp; Club" in call["text"] for method, call in self.api.calls))
        self.assertTrue(all(call.get("chat_id") in (999, None) for _, call in self.api.calls))

        self.repeat_click(preview["Опубликовать в группе"])
        self.repeat_click(preview["Опубликовать в группе"])  # stale/replayed callback
        latest = self.s.events()[-1]
        self.assertEqual(len(self.s.events()), 2)
        self.assertEqual(latest["status"], "published")
        self.assertEqual(latest["start"] - latest["close_at"], 3600)
        self.assertEqual(latest["photo"], "file123")
        self.assertEqual(latest["price"], 15000)
        self.assertEqual(latest["levels"], ["C"])
        self.assertEqual(self.s.entries(latest["id"]), [])
        self.assertEqual(self.s.results(latest["id"]), {})
        self.assertEqual(self.s.results(self.eid), {n: n for n in range(1, 5)})
        self.assertEqual(self.s.entry(self.eid, 1)["paid"], 1)
        self.assertEqual(self.s.rating_profile(1), player_before)
        self.app.refresh()
        group_cards = [(method, call) for method, call in self.api.calls
                       if call.get("chat_id") == -123 and method in ("sendMessage", "sendPhoto")]
        self.assertEqual([method for method, _ in group_cards], ["sendPhoto"])
        self.assertIn("PADEL ESCAPE", group_cards[0][1]["caption"])

    def test_repeat_manual_date_validation_private_cancel_and_save_draft(self):
        self.repeat_click(f"repeat:{self.eid}", uid=1)
        self.assertIsNone(self.s.session(1))
        self.repeat_click(f"repeat:{self.eid}", private=False)
        self.assertIsNone(self.s.session(999))
        self.repeat_click(f"repeat:{self.eid}")
        self.repeat_click(self.repeat_buttons()["Ввести вручную"])
        self.repeat_text("01.01.2000 07:30")
        self.assertEqual(self.s.session(999)["step"], "manual")
        self.repeat_text("27.12.2030 18:30")
        self.assertEqual(self.s.session(999)["step"], "preview")
        self.repeat_click(self.repeat_buttons()["Отмена"])
        self.assertIsNone(self.s.session(999))
        self.assertEqual(len(self.s.events()), 1)

        self.repeat_click(f"repeat:{self.eid}")
        self.repeat_text("27.12.2030 18:30")
        self.repeat_click(self.repeat_buttons()["Сохранить черновик для правок"])
        latest = self.s.events()[-1]
        self.assertEqual(latest["status"], "draft")
        self.assertEqual(self.s.entries(latest["id"]), [])
        self.assertEqual(self.s.event(self.eid)["start"], self.data["start"])
        self.assertFalse(any(call.get("chat_id") == -123 for _, call in self.api.calls))

    def test_repeat_same_day_recalculates_expired_cutoff_and_warns(self):
        from datetime import datetime
        from bot import TZ

        self.repeat_click(f"repeat:{self.eid}")
        soon = datetime.fromtimestamp(self.now + 900, TZ)
        self.repeat_text(soon.strftime("%d.%m.%Y %H:%M"))
        session = self.s.session(999)
        self.assertEqual(session["data"]["close_at"], session["data"]["start"])
        self.assertTrue(any(method == "editMessageText" and "Запись будет открыта до начала игры" in call["text"]
                            for method, call in self.api.calls))
        self.assertEqual(len(self.s.events()), 1)


    def start_payment(self, hours=1, uid=999):
        self.repeat_click(f"pay_setup:{self.eid}", uid=uid)
        self.repeat_click(self.repeat_buttons()[f"{hours} ч"], uid=uid)
        return self.s.payment_timer(self.eid)

    def payment_pending(self, kind):
        return [n for n in self.s.due_notifications() if n["kind"] == kind]

    def test_payment_expiry_is_private_durable_and_extend_has_full_choices(self):
        self.fill()
        self.repeat_click(f"ae:{self.eid}")
        self.assertIn("Срок оплаты", self.repeat_buttons())
        timer = self.start_payment()
        self.assertEqual(timer["due"], self.now + 3600)
        self.repeat_click(f"pay:{self.eid}:0:start:1")  # double-click
        self.assertEqual(self.s.payment_timer(self.eid), timer)
        self.now += 4000  # timer matured while bot was offline
        self.s = Store(self.path, lambda: self.now)
        self.app = App(self.s, self.api, owner=999, group=-123)
        self.s.tick()
        self.s.tick()
        alerts = self.payment_pending("payment_expiry")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["user_id"], 999)
        self.assertEqual(self.payment_pending("payment_reminder"), [])
        self.api.calls.clear()
        self.app.deliver()
        self.assertEqual(self.payment_pending("payment_expiry"), [])
        self.assertEqual([call["chat_id"] for method, call in self.api.calls if method == "sendMessage"], [999])
        buttons = self.repeat_buttons()
        self.assertEqual(set(buttons), {"Продлить срок", "Напомнить игрокам", "Пропустить"})
        self.repeat_click(buttons["Продлить срок"])
        choices = self.repeat_buttons()
        self.assertTrue({"1 ч", "2 ч", "3 ч", "4 ч"}.issubset(choices))
        self.repeat_click(choices["3 ч"])
        extended = self.s.payment_timer(self.eid)
        self.assertEqual(extended["due"], self.now + 10800)
        self.assertEqual(extended["version"], 2)
        self.repeat_click(choices["3 ч"])
        self.repeat_click(buttons["Напомнить игрокам"])
        self.assertEqual(self.s.payment_timer(self.eid), extended)
        self.assertEqual(self.payment_pending("payment_reminder"), [])
        self.now += 10800
        self.s.tick()
        self.app.deliver()
        self.assertEqual(set(self.repeat_buttons()), {"Продлить срок", "Напомнить игрокам", "Пропустить"})
        skip = self.repeat_buttons()["Пропустить"]
        self.repeat_click(skip)
        self.repeat_click(skip)
        self.assertEqual(self.s.payment_timer(self.eid)["state"], "skip")
        self.assertEqual(self.payment_pending("payment_reminder"), [])
        self.assertEqual(len(self.s.entries(self.eid)), 4)

    def test_vacancy_group_activity_expires_strictly_after_five_minutes(self):
        self.s.group_activity(-123, 5, self.now)
        self.now += 300
        self.s.tick()
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM vacancy_group_activity").fetchone()[0], 1)
        self.now += 0.1
        self.s.tick()
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM vacancy_group_activity").fetchone()[0], 0)

    def test_vacancy_and_payment_alerts_stay_private_and_distinct(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self.now = datetime(2027, 1, 15, 15, tzinfo=ZoneInfo("Asia/Dubai")).timestamp()
        self.fill()
        self.s.join(self.eid, 5, "go")
        self.s.paid(999, self.eid, 1, True)
        self.start_payment()
        self.now += 3601
        self.s.join(self.eid, 1, "no")
        self.s.tick()
        self.api.calls.clear()
        self.app.deliver()
        self.app.deliver()
        chats = [p["chat_id"] for m,p in self.api.calls if m == "sendMessage"]
        self.assertEqual(chats, [5, 999])
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "ready")
        self.assertEqual(self.s.entry(self.eid, 1)["paid"], 1)

    def test_payment_reminder_filters_at_choice_and_delivery(self):
        self.fill()
        self.s.join(self.eid, 5, "go")  # queue only, not confirmed
        self.s.paid(999, self.eid, 1, True)
        self.start_payment()
        self.now += 3600
        self.s.tick()
        self.app.deliver()
        remind = self.repeat_buttons()["Напомнить игрокам"]
        self.repeat_click(remind)
        self.repeat_click(remind)
        self.assertEqual({n["user_id"] for n in self.payment_pending("payment_reminder")}, {2, 3, 4})
        self.s.paid(999, self.eid, 2, True)
        self.s.join(self.eid, 3, "no")
        self.api.calls.clear()
        self.app.deliver()
        notice = [(c["chat_id"], c["text"]) for method, c in self.api.calls
                  if method == "sendMessage" and "Напоминание об оплате" in c["text"]]
        self.assertEqual(len(notice), 1)
        self.assertEqual(notice[0][0], 4)
        self.assertNotIn("Player", notice[0][1])
        self.assertNotIn("http", notice[0][1])
        self.assertNotIn("AED", notice[0][1])
        self.assertEqual(self.s.entry(self.eid, 4)["status"], "confirmed")

    def test_payment_timer_is_admin_private_bound_and_not_copied(self):
        self.repeat_click(f"pay:{self.eid}:0:start:1", uid=1)
        self.repeat_click(f"pay:{self.eid}:0:start:1", private=False)
        self.assertIsNone(self.s.payment_timer(self.eid))
        self.app.admins.add(101)
        timer = self.start_payment(uid=101)
        self.assertEqual(timer["admin_id"], 101)
        self.repeat_click(f"repeat:{self.eid}")
        self.repeat_text("27.12.2030 18:30")
        self.repeat_click(self.repeat_buttons()["Сохранить черновик для правок"])
        clone = self.s.events()[-1]
        self.assertIsNone(self.s.payment_timer(clone["id"]))
        self.now += 3600
        self.s.tick()
        self.app.deliver()
        self.assertEqual(self.s.payment_timer(self.eid)["state"], "expired")
        self.repeat_click(f"pay:{self.eid}:1:skip")  # another administrator cannot consume it
        self.assertEqual(self.s.payment_timer(self.eid)["state"], "expired")
        self.repeat_click(f"pay:{self.eid}:1:skip", uid=101)
        self.assertEqual(self.s.payment_timer(self.eid)["state"], "skip")

    def test_payment_cancelled_event_suppresses_expiry(self):
        self.start_payment()
        self.now += 3600
        self.s.tick()
        alert = self.payment_pending("payment_expiry")[0]
        self.s.change_status(999, self.eid, "cancelled")
        self.assertFalse(self.s.notification_valid(alert))
        self.repeat_click(f"pay:{self.eid}:1:remind")
        self.assertEqual(self.payment_pending("payment_reminder"), [])
        self.s.tick()
        self.assertEqual(self.s.payment_timer(self.eid)["state"], "inactive")

    def test_payment_timer_survives_completion_and_can_extend_after_play(self):
        self.fill()
        finish = self.data["start"] + self.data["duration"] * 60
        self.now = finish - 60
        self.start_payment(hours=4)
        self.now += 14400
        self.s.tick()
        self.s.change_status(999,self.eid,"completed")
        self.assertEqual(self.s.event(self.eid)["status"], "completed")
        self.assertTrue(self.s.notification_valid(self.payment_pending("payment_expiry")[0]))
        self.app.deliver()
        self.repeat_click(f"ae:{self.eid}")
        self.assertIn("Срок оплаты", self.repeat_buttons())
        self.repeat_click(f"pay:{self.eid}:1:more")
        self.repeat_click(self.repeat_buttons()["2 ч"])
        self.assertEqual(self.s.payment_timer(self.eid)["due"], self.now + 7200)
        self.now += 7200
        self.s.tick()
        self.app.deliver()
        self.repeat_click(f"pay:{self.eid}:2:remind")
        self.assertEqual(len(self.payment_pending("payment_reminder")), 4)

    def test_publish_without_optional_fields_and_photo_refresh(self):
        data = {k:v for k,v in self.data.items() if k not in ("photo", "included", "location", "price", "currency", "close_at", "levels")}
        eid = self.s.save_event(999, data)
        self.s.publish(999, eid)
        self.app.refresh()
        event = self.s.event(eid)
        self.assertIsNotNone(event["roster_msg"])
        self.assertIsNone(event["photo_msg"])
        self.assertFalse(event["dirty"])
        text = self.app.card_text(event)
        for value in ("💰", "Включено", "Открыть карту", "Запись до", "Уровни:"):
            self.assertNotIn(value, text)
        self.s.join(eid, 1, "go")
        self.s.tick()
        self.assertEqual(self.s.entry(eid, 1)["status"], "confirmed")

    def test_published_edit_autosave_does_not_change_live_until_saved(self):
        self.s.join(self.eid, 1, "go")
        self.app.admin_callback(999, ["edit", str(self.eid)])
        session = self.s.session(999)
        session["data"]["court"] = "New court"
        self.app.wizard_prompt(999, session)
        self.assertEqual(self.s.event(self.eid)["court"], self.data["court"])
        self.assertFalse(any(n["kind"] == "change" for n in self.s.due_notifications()))
        self.app.pause_wizard(999)
        draft = [e for e in self.s.events() if e["status"] == "draft"][0]
        self.assertEqual(draft["court"], "New court")
        self.assertEqual(self.s.event(self.eid)["court"], self.data["court"])
        self.assertEqual(self.s.entries(draft["id"]), [])

    def test_notification_describes_date_court_and_location_changes(self):
        self.s.join(self.eid, 1, "go")
        self.s.save_event(999, dict(self.data, court="New court", location="https://example.com/map", start=self.data["start"]+3600), self.eid)
        notices = [n for n in self.s.due_notifications() if n["kind"] == "change"]
        self.assertEqual(len(notices), 1)
        for part in ("Дата и время", "Корт", "Локация", "New court", "→"):
            self.assertIn(part, notices[0]["text"])

    def test_group_joins_are_silent_and_preserve_existing_level(self):
        user = {"id":100, "first_name":"<Iegor>", "username":"secret_name"}
        self.app.handle({"chat_member":{"chat":{"id":-123},"date":self.now,
            "old_chat_member":{"status":"left","user":user},
            "new_chat_member":{"status":"member","user":user}}})
        self.s.register(100, "", "C")
        self.app.handle({"message":{"from":{"id":999},"chat":{"id":-123,"type":"supergroup"},
            "new_chat_members":[user],"date":self.now}})
        self.assertEqual(self.s.user(100)["level"], "C")
        self.assertFalse(any(m == "sendMessage" for m,p in self.api.calls))
        self.app.welcome(-999, {"id":101,"first_name":"Elsewhere"}, self.now)
        self.assertIsNone(self.s.user(101))

    def test_bind_posts_one_pin_with_private_link_without_group_ack(self):
        message = {"from":{"id":999},"chat":{"id":-123,"type":"supergroup"},"text":"/bind"}
        self.app.handle_message(message)
        self.app.handle_message(message)
        posts = [p for m,p in self.api.calls if m == "sendMessage"]
        self.assertEqual(len(posts), 1)
        buttons = posts[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0], {"text":"Открыть бота","url":"https://t.me/padel_escape_bot?start=menu"})
        self.assertEqual(sum(m == "pinChatMessage" for m,p in self.api.calls), 1)
        self.assertTrue(any(m == "setMyCommands" and p["scope"] == {"type": "chat", "chat_id": -123}
                            for m, p in self.api.calls))
        self.assertTrue(any(m=="editMessageText" and p["chat_id"]==-123 for m,p in self.api.calls))
        self.assertEqual(self.s.user(1)["level"], "C")

    def test_bind_retries_failed_pin_without_reposting(self):
        original = self.api.call
        def permissions_missing(method, **kwargs):
            if method == "pinChatMessage":
                raise APIError(400, "not enough rights")
            return original(method, **kwargs)
        self.api.call = permissions_missing
        with self.assertRaises(APIError):
            self.app.registration_post(-123)
        self.api.call = original
        self.app.registration_post(-123)
        self.assertEqual(sum(m=="sendMessage" for m,p in self.api.calls),1)
        self.assertEqual(sum(m=="pinChatMessage" for m,p in self.api.calls),1)

    def test_startup_updates_our_existing_pin_but_never_posts_a_new_one(self):
        self.app.registration_post(-123, allow_create=False)
        self.assertFalse(any(m in ("sendMessage","pinChatMessage") for m,p in self.api.calls))
        original = self.api.call
        def pinned(method, **kwargs):
            if method == "getChat":
                return {"pinned_message":{"message_id":42,"from":{"id":700},
                        "text":"🎾 PADEL ESCAPE\nВыберите свой уровень игры D–A один раз."}}
            return original(method, **kwargs)
        self.api.call = pinned
        self.app.registration_post(-123, allow_create=False)
        self.assertEqual(self.s.get_setting("registration_post:-123"),42)
        self.assertTrue(any(m=="editMessageText" and p["message_id"]==42 for m,p in self.api.calls))
        self.assertFalse(any(m in ("sendMessage","pinChatMessage") for m,p in self.api.calls))

    def test_availability_private_ui_multiselect_and_admin_counts(self):
        def click(uid, data, chat_type="private"):
            self.app.handle({"callback_query": {
                "id": "cb", "from": {"id": uid, "first_name": "Player"},
                "message": {"chat": {"type": chat_type, "id": uid if chat_type == "private" else -123},
                            "message_id": 100}, "data": data}})
        click(1, "avail")
        click(1, "avail:times:127:7")
        self.assertEqual(self.s.player_availability(1), (0,0))
        click(1, "avail:save:127:7")
        click(2, "avail:save:1:4")
        self.assertEqual(self.s.availability_summary(), (2, [[1,1,2]] + [[1,1,1]]*6))
        click(1, "avail:clear:0:0", "supergroup")
        self.assertEqual(self.s.player_availability(1), (127,7))
        click(1, "avadmin:week")
        self.assertFalse(any("Заполнили расписание" in p.get("text","") for m,p in self.api.calls))
        click(999, "avadmin:week")
        self.assertTrue(any(m == "editMessageText" and p["chat_id"] == 999
                            and "Понедельник: <b>1 / 1 / 2" in p["text"] for m,p in self.api.calls))
        click(1, "avail:clear:0:0")
        self.assertEqual(self.s.player_availability(1), (0,0))
        self.assertEqual(Store(self.path, lambda: self.now).player_availability(2), (1,4))

    def test_quiet_play_intent_is_private_deduped_and_expires_in_dubai(self):
        self.s.touch_user({"id":999,"first_name":"Organizer"}, True)
        day, tomorrow = [d.isoformat() for d in self.app.interest_days()]
        def click(uid, data, group=False):
            self.app.handle({"callback_query": {
                "id": "cb", "from": {"id": uid, "first_name": f"Player {uid}"},
                "message": {"chat": {"id": -123 if group else uid,
                                     "type": "supergroup" if group else "private"},
                            "message_id": 100}, "data": data}})
        click(1, f"interest:set:{day}:1", group=True)
        self.assertEqual(self.s.play_interest_roster(day,0)[0], 0)
        click(1, f"interest:set:{day}:1")
        click(1, f"interest:set:{day}:1")
        click(2, f"interest:set:{day}:1")
        click(1, f"interest:set:{tomorrow}:1")
        click(2, f"interest:set:{day}:0")
        self.assertEqual(self.s.play_interest_roster(day,0)[0], 1)
        notice = [n for n in self.s.due_notifications() if n["kind"] == "play_interest"]
        self.assertEqual([n["user_id"] for n in notice], [999,999])
        click(2, "avadmin:0:0")
        click(999, "avadmin:0:0")
        self.assertFalse(any("Хотят сыграть" in p.get("text","") and p.get("chat_id") != 999
                             for m,p in self.api.calls))
        self.assertTrue(any("Хотят сыграть" in p.get("text","") and p.get("chat_id") == 999
                            for m,p in self.api.calls))
        self.now = notice[0]["expires"]
        click(3, f"interest:set:{day}:1")  # Previous day button cannot write after midnight.
        self.s.tick()
        self.assertEqual(self.s.play_interest_roster(day,0)[0], 0)
        self.assertEqual(self.s.play_interest_roster(tomorrow,0)[0], 1)
        self.assertFalse(self.s.notification_valid(notice[0]))

    def test_group_menu_is_scoped_to_bound_chat_and_has_no_admin_commands(self):
        configure_group_commands(self.api, -123)
        method, request = self.api.calls[-1]
        self.assertEqual(method, "setMyCommands")
        self.assertEqual(request["scope"], {"type": "chat", "chat_id": -123})
        self.assertEqual([item["command"] for item in request["commands"]], ["tournaments", "rating"])

    def test_commands_live_in_private_menu_and_group_tournaments_are_private(self):
        configure_private_commands(self.api)
        self.assertEqual(self.api.calls[0][0], "setMyCommands")
        self.assertEqual(self.api.calls[0][1]["scope"], {"type":"all_private_chats"})
        self.assertEqual(self.api.calls[1], ("deleteMyCommands", {"scope":{"type":"default"}}))
        for cmd in ("/admin","/my","/start","/cancel","/id","/tournaments@different_bot"):
            self.app.handle_message({"from":{"id":1,"first_name":"Player"},
                                     "chat":{"id":-123,"type":"supergroup"},"text":cmd})
        self.assertFalse(any(m=="sendMessage" for m,p in self.api.calls))
        self.app.handle_message({"from":{"id":1,"first_name":"Player"},
                                 "chat":{"id":-123,"type":"supergroup"},"text":"/tournaments@padel_escape_bot"})
        self.assertEqual([p["chat_id"] for m,p in self.api.calls if m=="sendMessage"], [1])

    def test_included_buttons_and_presets(self):
        self.app.wizard_prompt(999, {"kind": "wizard", "index": next(i for i, (key, _) in enumerate(FIELDS) if key == "included"), "data": {}})
        self.assertEqual(set(self.repeat_buttons()), {"Вода", "Мячи", "Снеки", "Фрукты", "Готово", "Пропустить", "Назад", "Сохранить и выйти"})
        self.repeat_click(self.repeat_buttons()["Снеки"])
        self.repeat_click(self.repeat_buttons()["Фрукты"])
        self.repeat_click(self.repeat_buttons()["Готово"])
        self.assertEqual(self.s.session(999)["data"]["included"], "Снеки, Фрукты")
        self.wiz("back")
        self.wiz("skip")
        self.assertNotIn("included", self.s.session(999)["data"])
        self.app.pause_wizard(999)
        self.app.wizard_prompt(999, {"kind": "wizard", "index": 5, "data": {}})
        self.wiz("value", 2)
        self.assertEqual(self.s.session(999)["data"]["capacity"], 12)

    def test_price_evaluated_in_aed_and_walks_directly_to_included(self):
        index = next(i for i, (key, _) in enumerate(FIELDS) if key == "price")
        self.app.wizard_prompt(999, {"kind": "wizard", "index": index, "data": {}})
        self.assertIn("AED", self.api.calls[-1][1]["text"])
        self.repeat_click(self.repeat_buttons()["150"])
        self.assertIn("Фрукты", self.repeat_buttons())
        self.assertEqual(self.s.session(999)["data"]["price"], 15000)
        self.assertEqual(self.s.session(999)["data"]["currency"], "AED")
        self.repeat_click(self.repeat_buttons()["Назад"])
        self.assertIn("150", self.repeat_buttons())
        self.repeat_click(self.repeat_buttons()["Пропустить"])
        self.assertIn("Снеки", self.repeat_buttons())
        self.assertNotIn("price", self.s.session(999)["data"])

    def test_legacy_draft_resumes_after_price_without_reusing_stale_buttons(self):
        data = dict(self.data, currency="USD", included="Вода")
        eid = self.s.save_event(999, data)
        self.s.setting(f"draft_step:{eid}", 9)
        self.s.session(999, {"kind": "wizard", "index": 9, "eid": eid, "token": "old", "data": data})
        self.repeat_click("wiz:old:included:1")  # used to mean juice, not balls
        self.assertEqual(self.s.event(eid)["included"], "Вода")
        self.assertIn("✅ Вода", self.repeat_buttons())
        self.assertNotIn("Соки", self.repeat_buttons())
        self.assertEqual(self.s.event(eid)["currency"], "AED")
        self.app.pause_wizard(999)
        self.repeat_click(f"edit:{eid}")
        self.assertIn("Фрукты", self.repeat_buttons())

    def test_direct_publication_uses_aed_without_a_currency_step(self):
        data = dict(self.data)
        del data["currency"]
        eid = self.s.save_event(999, data)
        self.s.publish(999, eid)
        self.assertEqual(self.s.event(eid)["currency"], "AED")
        self.assertIn("150.00 AED", self.app.card_text(self.s.event(eid)))

    def test_unauthorized_wizard_cannot_mutate(self):
        self.app.admin_callback(999, ["new"])
        token = self.s.session(999)["token"]
        with self.assertRaises(RuleError):
            self.app.wizard_callback(1, ["wiz", token, "skip"])
        self.assertEqual(self.s.session(999)["index"], 0)

    def test_start_cannot_reset_registered_level(self):
        self.app.handle_message({"from": {"id": 1, "first_name": "Player"}, "chat": {"id": 1, "type": "private"}, "text": "/start"})
        self.assertIsNone(self.s.session(1))
        self.assertEqual(self.s.user(1)["level"], "C")

    def test_played_count_only_completed_confirmed_and_survives_restart(self):
        self.s.join(self.eid, 1, "go")
        self.s.join(self.eid, 2, "go")
        self.s.join(self.eid, 2, "no")
        self.s.join(self.eid, 3, "queue")
        self.assertEqual(self.s.tournaments_played(1), 0)
        self.s.change_status(999, self.eid, "completed")
        self.assertEqual(self.s.tournaments_played(1), 1)
        self.assertEqual(self.s.tournaments_played(2), 0)
        self.assertEqual(self.s.tournaments_played(3), 0)
        self.assertEqual(self.s.tournaments_played(4), 0)
        self.s.tick()
        restored = Store(self.path, lambda: self.now)
        self.assertEqual(restored.tournaments_played(1), 1)
        with self.assertRaises(RuleError):
            self.s.change_status(999, self.eid, "completed")
        self.assertEqual(self.s.tournaments_played(1), 1)
        second = self.s.save_event(999, self.data)
        self.s.publish(999, second)
        self.s.join(second, 1, "go")
        self.s.change_status(999, second, "cancelled")
        self.assertEqual(self.s.tournaments_played(1), 1)
        third = self.s.save_event(999, self.data)
        self.s.publish(999, third)
        self.s.join(third, 1, "go")
        self.s.join(third, 1, "go")
        self.s.change_status(999, third, "completed")
        self.assertEqual(self.s.tournaments_played(1), 2)

    def test_played_count_after_explicit_completion_and_in_profiles(self):
        self.s.join(self.eid, 1, "go")
        self.now = self.data["start"] + self.data["duration"]*60 + 1
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.s.tournaments_played(1), 0)
        self.s.change_status(999,self.eid,"completed")
        self.assertEqual(self.s.tournaments_played(1), 1)
        self.app.person(999, 1)
        self.assertIn("Сыграно турниров: 1", self.api.calls[-1][1]["text"])
        self.app.callback({"id": "profile", "from": {"id": 1, "first_name": "Player"},
            "data": "profile", "message": {"chat": {"id": 1, "type": "private"}}})
        self.assertIn("Сыграно турниров: 1", self.api.calls[-1][1]["text"])

    def test_results_flow_ties_preview_confirm_and_profile_count(self):
        self.s.join(self.eid, 1, "go")
        self.s.join(self.eid, 2, "go")
        self.app.admin_callback(999, ["complete", str(self.eid)])
        self.assertEqual(self.s.event(self.eid)["status"], "published")
        for _ in range(2):
            session = self.s.session(999)
            self.app.admin_callback(999, ["placing", session["token"], "1"])
        session = self.s.session(999)
        self.assertEqual(self.s.results(self.eid), {})
        self.assertEqual(session["index"], 2)
        self.app.admin_callback(999, ["results_save", session["token"]])
        self.assertEqual(self.s.results(self.eid), {1:1, 2:1})
        self.assertEqual(self.s.event(self.eid)["status"], "completed")
        self.assertEqual(self.s.tournaments_played(1), 1)
        self.assertIn("1 место", self.api.calls[-1][1]["text"])
        restored = Store(self.path, lambda: self.now)
        self.assertEqual(restored.results(self.eid), {1:1, 2:1})
        with self.assertRaises(RuleError):
            self.app.admin_callback(999, ["results_save", session["token"]])

    def test_results_validate_full_roster_places_and_concurrent_edits(self):
        self.s.join(self.eid, 1, "go")
        self.s.join(self.eid, 2, "go")
        for places in ({1:1}, {1:0,2:1}, {1:3,2:1}, {1:True,2:1}):
            with self.assertRaises(RuleError):
                self.s.save_results(999, self.eid, places, [1,2], {})
        self.assertEqual(self.s.results(self.eid), {})
        with self.assertRaises(RuleError):
            self.s.save_results(999, self.eid, {1:1,2:2}, [1], {})
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        with self.assertRaises(RuleError):
            self.s.save_results(999, self.eid, {1:2,2:1}, [1,2], {})
        self.s.save_results(999, self.eid, {1:2,2:1}, [1,2], {1:1,2:2})
        self.assertEqual(self.s.results(self.eid), {2:1,1:2})
        self.assertEqual(self.s.tournaments_played(1), 1)

    def test_clock_does_not_complete_tournament_or_request_results(self):
        self.s.join(self.eid, 1, "go")
        self.now = self.data["start"] + self.data["duration"]*60 + 1
        self.s.tick()
        self.s.tick()
        requests = [n for n in self.s.due_notifications() if n["kind"] == "results_request"]
        self.assertEqual(requests, [])
        self.assertEqual(self.s.event(self.eid)["status"],"closed")
        self.app.start_results(999, self.eid)
        session = self.s.session(999)
        self.app.record_place(999, session, 1)
        self.app.admin_callback(999, ["results_save", self.s.session(999)["token"]])
        self.assertFalse(any(n["kind"] == "results_request" for n in self.s.due_notifications()))

    def test_results_cancel_back_restart_and_unauthorized_access(self):
        self.s.join(self.eid, 1, "go")
        self.app.start_results(999, self.eid)
        initial = self.s.session(999)
        with self.assertRaises(RuleError):
            self.app.start_results(1, self.eid)
        with self.assertRaises(RuleError):
            self.app.record_place(999, initial, 0)
        self.app.admin_callback(999, ["placing", initial["token"], "1"])
        with self.assertRaises(RuleError):
            self.app.admin_callback(999, ["placing", initial["token"], "1"])
        session = Store(self.path, lambda: self.now).session(999)
        self.assertEqual(session["places"], {"1":1})
        self.app.admin_callback(999, ["results_back", session["token"]])
        self.assertEqual(self.s.session(999)["index"], 0)
        self.app.admin_callback(999, ["results_cancel", self.s.session(999)["token"]])
        self.assertEqual(self.s.event(self.eid)["status"], "published")
        self.assertEqual(self.s.results(self.eid), {})

    def test_completed_archive_and_results_message_input(self):
        self.s.join(self.eid, 1, "go")
        self.app.start_results(999, self.eid)
        self.app.handle_message({"from": {"id":999,"first_name":"Admin"}, "chat":{"id":999,"type":"private"}, "text":"1"})
        self.app.admin_callback(999, ["results_save", self.s.session(999)["token"]])
        self.app.event_list(999, "completed_events")
        buttons = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], f"ae:{self.eid}")

    def test_universal_rating_ignores_tournament_format_labels(self):
        output = []
        for label in ("Americano", "Mexicano", "Fixed Doubles", "King of Court"):
            s = Store(Path(self.tmp.name)/f"{label}.sqlite3", lambda: self.now)
            for uid in (1,2,3,4):
                s.touch_user({"id":uid, "first_name":f"P{uid}"}, True)
                s.register(uid, "", "C")
            eid = s.save_event(999, dict(self.data, format=label))
            s.publish(999, eid)
            for uid in (1,2,3,4):
                s.join(eid, uid, "go")
            s.save_results(999, eid, {1:1,2:1,3:3,4:3}, [1,2,3,4], {})
            self.assertEqual(s.get_setting(f"event_scoring:{eid}"), {"version":4, "mode":"places", "rows":[]})
            output.append(s.event_rating_changes(eid))
        self.assertTrue(all(result == output[0] for result in output))

    def test_first_place_has_positive_floor_against_weaker_field_in_every_input_mode(self):
        from scoring import changes_v2, changes_v3
        ratings = {1:7.0, 2:6.5, 3:2.25, 4:2.25}
        places = {1:1,2:1,3:3,4:3}
        for mode, rows in (("places", []), ("points", [[1,50],[2,50],[3,49],[4,49]]),
                           ("rounds", [[1,2,3,4,12,11]])):
            with self.subTest(mode=mode):
                before = changes_v2(ratings, {1:5}, places, mode, rows)
                self.assertLess(before[1], 0)
                after = changes_v3(ratings, {1:5}, places, mode, rows)
                self.assertEqual((after[1],after[2]), (.020,.020))
                self.assertEqual((after[3],after[4]), (before[3],before[4]))
        self.assertEqual(changes_v3({1:7.0}, {}, {1:1}, "places", [])[1], 0)

    def test_v2_replay_stays_unchanged_but_new_winner_gets_visible_gain(self):
        self.s.set_level(999, 1, "A+")
        for uid in (1,2,3,4):
            self.s.join(self.eid,uid,"go",force=True)
        places={1:1,2:2,3:3,4:4}
        self.s.setting(f"event_scoring:{self.eid}",dict(version=2,mode="places",rows=[]))
        self.s.save_results(999,self.eid,places,places,{})
        historical = self.s.event_rating_changes(self.eid)
        self.assertLess(historical[1]["delta"],0)
        new = self.s.save_event(999,dict(self.data,start=self.data["start"]+86400,
                                       close_at=self.data["close_at"]+86400))
        self.s.publish(999,new)
        for uid in places:
            self.s.join(new,uid,"go",force=True)
        self.s.save_results(999,new,places,places,{})
        self.assertAlmostEqual(self.s.event_rating_changes(new)[1]["delta"],.020)
        self.assertIn("(+0.020)", self.s.personal_result_message(new,1))
        self.assertEqual(self.s.event_rating_changes(self.eid),historical)

    def test_v4_narrow_sweep_stays_positive_even_without_first_place(self):
        from scoring import changes_v3, changes_v4
        before={1:5.,2:5.,3:3.,4:3.}
        places={1:4,2:1,3:2,4:3}
        rows=[[1,2,3,4,11,10]]*5
        old=changes_v3(before,{1:5},places,"rounds",rows)
        self.assertLess(old[1],0)
        new=changes_v4(before,{1:5},places,"rounds",rows)
        self.assertGreater(new[1],0)
        self.assertEqual(new[2],.020)
        self.assertLess(new[3],0)
        self.assertGreater(changes_v4(before,{1:5},places,"rounds",[[1,2,3,4,21,0]])[1],new[1])
        mixed=changes_v4(before,{1:5},places,"rounds",[[1,2,3,4,11,10],[1,2,3,4,10,11]])
        self.assertLess(mixed[1],0)
        self.assertTrue(all(abs(x)<=.25 for x in new.values()))

    def test_training_wizard_coach_and_small_group_stay_unrated(self):
        self.repeat_click("new_training")
        session=self.s.session(999)
        self.assertEqual(session["data"]["format"],"Тренировка")
        self.assertEqual(self.app.parse_field("capacity",{"text":"2"},session["data"]),2)
        with self.assertRaises(RuleError):
            self.app.parse_field("capacity",{"text":"2"},self.data)
        eid=session["eid"]
        self.app.wizard_prompt(999,{"kind":"wizard","index":len(FIELDS)-1,"eid":eid,
            "data":dict(self.data,format="Тренировка",capacity=2,levels=[])})
        self.repeat_text("Ольга")
        self.assertEqual(self.s.event(eid)["coach"],"Ольга")
        self.assertIn("Тренер: Ольга",self.app.card_text(self.s.event(eid)))
        self.assertIn("Без рейтинга",self.app.card_text(self.s.event(eid)))
        self.s.publish(999,eid)
        for uid in (1,2):
            self.s.join(eid,uid,"go")
        with self.assertRaisesRegex(RuleError,"рейтинговый режим"):
            self.s.save_event(999,dict(self.data,capacity=4),eid)
        with self.assertRaisesRegex(RuleError,"нет рейтинговых"):
            self.s.save_results(999,eid,{1:1,2:2},[1,2],{})
        self.repeat_click(f"finish_training:{eid}")
        self.repeat_click(self.repeat_buttons()["Завершить без рейтинга"])
        self.assertEqual(self.s.event(eid)["status"],"completed")
        self.assertEqual(self.s.results(eid),{})
        self.assertEqual(self.s.rating_profile(1)["rated_events"],0)

    def test_guest_at_training_needs_only_name_and_reserves_place(self):
        eid=self.s.save_event(999,dict(self.data,format="Тренировка",capacity=1))
        self.s.publish(999,eid)
        self.repeat_click(f"signup_guest:{eid}")
        self.repeat_text("Саша")
        self.assertEqual([g["name"] for g in self.s.signup_guests(eid)],["Саша"])
        self.assertIsNone(self.s.session(999))
        self.assertIn("Идут: 1/1",self.app.card_text(self.s.event(eid)))

    def test_training_without_coach_auto_finishes_without_results_request(self):
        eid=self.s.save_event(999,dict(self.data,format="Тренировка",capacity=1,levels=[]))
        self.s.publish(999,eid)
        self.s.join(eid,1,"go")
        self.now=self.data["start"]+self.data["duration"]*60+1
        self.s.tick()
        self.assertEqual(self.s.event(eid)["status"],"completed")
        self.assertIn("Без тренера",self.app.card_text(self.s.event(eid)))
        self.assertFalse(any(n["kind"]=="results_request" and n["event_id"]==eid
                             for n in self.s.due_notifications()))

    def test_universal_rating_shared_margin_and_experience_caps(self):
        from scoring import actual_v2, changes_v2
        self.assertEqual(actual_v2(22, 10), actual_v2(11, 5))
        self.assertEqual(actual_v2(-1, -3, False), .75)
        places = {1:1,2:1,3:3,4:3}
        rounds = [[1,2,3,4,11,0]]
        even = {u:3.0 for u in places}
        novice_and_mature = changes_v2(even, {1:2,2:3}, places, "rounds", rounds)
        self.assertAlmostEqual(novice_and_mature[1], .125)
        self.assertAlmostEqual(novice_and_mature[2], .075)
        upset = changes_v2({1:1.0,2:1.0,3:13.0,4:13.0}, {1:2,2:3,3:3},
                           places, "rounds", rounds)
        for u, cap in ((1,.25),(2,.15),(3,.15),(4,.25)):
            self.assertLessEqual(abs(upset[u]), cap)
            self.assertAlmostEqual(abs(upset[u]), cap, places=6)

    def test_v1_results_and_corrections_keep_original_scoring(self):
        from scoring import changes_v1
        self.fill()
        places = {1:1,2:1,3:3,4:3}
        rounds = {"mode":"rounds", "rows":[[1,2,3,4,11,8]]}
        self.s.save_results(999, self.eid, places, places, {}, rounds)
        self.s.setting(f"event_scoring:{self.eid}", dict(rounds, version=1))
        corrected = {"mode":"rounds", "rows":[[1,2,3,4,11,3]]}
        self.s.save_results(999, self.eid, places, places, places, corrected)
        self.assertEqual(self.s.get_setting(f"event_scoring:{self.eid}"), dict(corrected, version=1))
        history = self.s.event_rating_changes(self.eid)
        expected = changes_v1({uid:row["before_rating"] for uid,row in history.items()}, {}, "rounds", corrected["rows"])
        self.assertEqual({uid:row["delta"] for uid,row in history.items()}, expected)

    def test_rating_strength_bonus_and_favorite_loss_are_bounded(self):
        places = {1:1, 2:2, 3:3, 4:4, 5:5}
        equal = Store.rating_changes({uid:2.0 for uid in places}, places)
        upset = Store.rating_changes({1:2.0, 2:3.5, 3:3.5, 4:3.5, 5:3.5}, places)
        self.assertAlmostEqual(equal[1], 0.1)
        self.assertGreater(upset[1], 0.19)
        self.assertLess(upset[1], 0.20)
        favorite_loss = Store.rating_changes({1:2.0,2:2.0,3:2.0,4:2.0,5:3.5}, places)
        self.assertLess(favorite_loss[5], equal[5])
        self.assertGreaterEqual(favorite_loss[5], -0.20)
        self.assertAlmostEqual(sum(equal.values()), 0.0)
        self.assertAlmostEqual(sum(upset.values()), 0.0)
        for count in (2,4,8,12,24):
            values = Store.rating_changes({uid:2.0 for uid in range(count)}, {uid:uid+1 for uid in range(count)})
            self.assertAlmostEqual(values[0], 0.1)
            self.assertTrue(all(abs(delta) <= 0.2 for delta in values.values()))

    def test_rating_ties_single_player_and_zero_floor(self):
        tied = Store.rating_changes({1:2.0,2:2.0}, {1:1,2:1})
        self.assertEqual(tied, {1:0.0,2:0.0})
        self.assertEqual(Store.rating_changes({1:2.0}, {1:1}), {1:0.0})
        low = Store.rating_changes({1:0.01,2:0.01}, {1:2,2:1})
        self.assertEqual(low[1], -0.01)

    def test_rating_uses_only_confirmed_results_never_attendance(self):
        self.s.join(self.eid, 1, "go")
        self.s.join(self.eid, 2, "go")
        self.s.change_status(999, self.eid, "completed")
        self.assertEqual(self.s.rating_profile(1)["rating"], 3.50)
        self.assertEqual(self.s.rating_profile(1)["rated_events"], 0)
        self.assertEqual(self.s.leaderboard(), [])
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        self.assertAlmostEqual(self.s.rating_profile(1)["rating"], 3.5625)
        self.assertAlmostEqual(self.s.rating_profile(2)["rating"], 3.4375)
        self.assertEqual(self.s.rating_profile(1)["wins"], 1)
        self.assertEqual(self.s.rating_profile(1)["rank"], 1)
        self.assertEqual(self.s.rating_profile(2)["rank"], 2)
        self.assertEqual(self.s.rating_profile(3)["rating"], 3.50)
        self.assertIsNone(self.s.rating_profile(3)["rank"])
        self.assertEqual(self.s.rating_profile(3)["rated_events"], 0)

    def test_historical_correction_replays_later_events_without_double_credit(self):
        for uid in (1,2):
            self.s.join(self.eid, uid, "go")
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        second = self.s.save_event(999, dict(self.data, start=self.data["start"]+86400, close_at=self.data["close_at"]+86400))
        self.s.publish(999, second)
        for uid in (1,2):
            self.s.join(second, uid, "go")
        self.s.save_results(999, second, {1:1,2:2}, [1,2], {})
        self.assertAlmostEqual(self.s.event_rating_changes(second)[1]["before_rating"], 3.5625)
        self.s.save_results(999, self.eid, {1:2,2:1}, [1,2], {1:1,2:2})
        history = self.s.event_rating_changes(second)
        self.assertAlmostEqual(history[1]["before_rating"], 3.4375)
        from scoring import changes_v2
        expected = 3.4375 + changes_v2({1:3.4375,2:3.5625}, {1:1,2:1}, {1:1,2:2}, "places", [])[1]
        self.assertAlmostEqual(self.s.rating_profile(1)["rating"], expected)
        self.assertEqual(self.s.rating_profile(1)["rated_events"], 2)
        self.assertEqual(self.s.rating_profile(1)["wins"], 1)
        self.s.save_results(999, self.eid, {1:2,2:1}, [1,2], {1:2,2:1})
        self.assertAlmostEqual(self.s.rating_profile(1)["rating"], expected)
        self.now += 365*86400*5
        restored = Store(self.path, lambda: self.now)
        self.assertAlmostEqual(restored.rating_profile(1)["rating"], expected)
        self.assertEqual(restored.rating_profile(1)["rated_events"], 2)

    def test_ratings_rebuild_in_playing_order_even_if_results_entered_late(self):
        for uid in (1,2):
            self.s.join(self.eid, uid, "go")
        second = self.s.save_event(999, dict(self.data, start=self.data["start"]+86400, close_at=self.data["close_at"]+86400))
        self.s.publish(999, second)
        for uid in (1,2):
            self.s.join(second, uid, "go")
        self.s.save_results(999, second, {1:1,2:2}, [1,2], {})
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        self.assertAlmostEqual(self.s.event_rating_changes(self.eid)[1]["before_rating"], 3.50)
        self.assertAlmostEqual(self.s.event_rating_changes(second)[1]["before_rating"], 3.5625)
        self.assertEqual(self.s.rating_profile(1)["rated_events"], 2)

    def test_rating_ui_profiles_group_access_and_level_filter(self):
        for uid in (1,2):
            self.s.join(self.eid, uid, "go")
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        self.s.set_level(999, 2, "B")
        self.assertEqual([r["user_id"] for r in self.s.leaderboard("C")], [1,2])
        self.app.person(999, 1)
        self.assertIn("Мой Рейтинг 🏆: 3.56", self.api.calls[-1][1]["text"])
        self.app.callback({"id":"q", "from":{"id":1,"first_name":"Player"}, "data":"ranking:all:0",
                           "message":{"chat":{"id":-123,"type":"supergroup"}}})
        self.assertEqual(self.api.calls[-1][0], "answerCallbackQuery")
        self.assertTrue(self.api.calls[-1][1]["show_alert"])
        self.assertIn("3.56", self.api.calls[-1][1]["text"])
        with self.assertRaises(RuleError):
            self.app.callback({"id":"q", "from":{"id":1}, "data":"ranking:all:0",
                               "message":{"chat":{"id":-999,"type":"supergroup"}}})
        saved = self.app.results_text(self.eid, self.s.results(self.eid))
        preview = self.app.results_text(self.eid, self.s.results(self.eid), include_rating=False)
        self.assertIn("+0.06", saved)
        self.assertNotIn("+0.06", preview)

    def test_startup_keeps_ratings_and_history_without_algorithm_marker(self):
        for uid in (1,2):
            self.s.join(self.eid, uid, "go")
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        with self.s.db() as c:
            c.execute("DELETE FROM settings WHERE key='rating_algorithm'")
        before = self.s.event_rating_changes(self.eid)
        profiles = {uid:self.s.rating_profile(uid) for uid in (1,2)}
        restored = Store(self.path, lambda: self.now)
        self.assertEqual(restored.event_rating_changes(self.eid), before)
        self.assertEqual({uid:restored.rating_profile(uid) for uid in (1,2)}, profiles)

    def test_level_start_midpoints_and_registration_cannot_reset_seed(self):
        mapping = {"D":1.5,"D+":2.25,"C-":3.00,"C":3.50,"C+":3.85,"B-":4.00,"B":4.50,"B+":5.25,"A-":5.85,"A":6.50,"A+":7.00}
        for uid,(level,value) in enumerate(mapping.items(), start=101):
            self.s.touch_user({"id":uid,"first_name":level}, True)
            self.s.register(uid, "", level)
            self.assertEqual(self.s.rating_profile(uid)["rating"], value)
            self.assertEqual(self.s.user(uid)["rating_seed"], value)
            self.assertEqual(level_for_rating(value), level)
            self.s.register(uid, "", "A")
            self.assertEqual(self.s.user(uid)["level"], level)
            self.assertEqual(self.s.rating_profile(uid)["rating"], value)
        with self.assertRaises(RuleError):
            self.s.register(101, "", "C--")

    def test_level_seeds_used_for_opponent_adjusted_first_tournament(self):
        self.s.set_level(999, 1, "D")
        self.s.set_level(999, 2, "B")
        unrestricted = dict(self.data, levels=[])
        eid = self.s.save_event(999, unrestricted)
        self.s.publish(999, eid)
        for uid in (1,2):
            self.s.join(eid, uid, "go")
        self.s.save_results(999, eid, {1:1,2:2}, [1,2], {})
        history = self.s.event_rating_changes(eid)
        self.assertEqual(history[1]["before_rating"], 1.5)
        self.assertEqual(history[2]["before_rating"], 4.50)
        self.assertGreater(history[1]["delta"], 0.18)
        # A later letter correction does not reset established competitive history.
        before = self.s.rating_profile(1)["rating"]
        self.s.set_level(999, 1, "C")
        self.assertEqual(self.s.rating_profile(1)["rating"], before)
        self.assertEqual(self.s.user(1)["rating_seed"], 1.5)

    def test_legacy_level_migration_keeps_c_minus_pending_until_admin_clarifies(self):
        with self.s.db() as c:
            c.execute("UPDATE users SET level='C-',rating_seed=NULL WHERE id=1")
            c.execute("UPDATE users SET rating_seed=NULL WHERE id=2")
            c.execute("INSERT OR REPLACE INTO settings VALUES('rating_algorithm',?)", (json.dumps("community-v1"),))
        migrated = Store(self.path, lambda: self.now)
        self.assertTrue(migrated.rating_profile(2)["seed_pending"])
        self.assertEqual(migrated.rating_profile(2)["rating"], 2.0)
        self.assertTrue(migrated.rating_profile(1)["seed_pending"])
        self.assertEqual(migrated.user(1)["level"], "C-")
        migrated.set_level(999, 1, "C")
        self.assertFalse(migrated.rating_profile(1)["seed_pending"])
        self.assertEqual(migrated.rating_profile(1)["rating"], 3.50)
        self.assertEqual(Store(self.path, lambda: self.now).user(1)["rating_seed"], 3.50)

    def test_old_registration_level_buttons_rejected_instead_of_reinterpreted(self):
        uid = 101
        self.s.touch_user({"id":uid,"first_name":"Player"}, True)
        self.app.start_registration(uid)
        q = {"id":"q", "from":{"id":uid,"first_name":"Player"},
             "data":"level:2", "message":{"chat":{"id":uid,"type":"private"}}}
        with self.assertRaises(RuleError):
            self.app.callback(q)
        self.assertIsNone(self.s.user(uid)["level"])
        q["data"]="level_v2:C"
        self.app.callback(q)
        self.assertEqual(self.s.user(uid)["level"], "C")
        self.assertEqual(self.s.rating_profile(uid)["rating"], 3.50)
        with self.assertRaises(RuleError):
            self.app.admin_callback(999, ["setlevel","101","2"])

    def test_new_bands_keep_old_scores_and_results_on_startup(self):
        with self.s.db() as c:
            c.execute("UPDATE users SET rating_seed=2.75 WHERE id IN (1,2)")
        for uid in (1,2):
            self.s.join(self.eid, uid, "go")
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        with self.s.db() as c:
            c.execute("DELETE FROM settings WHERE key=?", (f"event_scoring:{self.eid}",))
            self.s._rebuild_ratings(c)
        def snapshot(store):
            with store.db() as c:
                return {name:[tuple(row) for row in c.execute(f"SELECT * FROM {name} ORDER BY 1,2")]
                        for name in ("users", "event_results", "player_ratings", "rating_history")}
        original = snapshot(self.s)
        for _ in range(2):
            restarted = Store(self.path, lambda: self.now)
            self.assertEqual(snapshot(restarted), original)
            self.assertEqual(restarted.rating_profile(1)["rating"], 2.85)
            self.assertEqual(restarted.rating_profile(1)["level"], "C-")
            self.assertEqual(restarted.user(1)["declared_level"], "C")

    def test_c_minus_registration_and_tournament_filter(self):
        uid = 101
        self.s.touch_user({"id":uid, "first_name":"Player"}, True)
        self.app.start_registration(uid)
        buttons = self.api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn("level_v2:C-", [b["callback_data"] for row in buttons for b in row])
        self.app.callback({"id":"q","from":{"id":uid},"data":"level_v2:C-",
                           "message":{"chat":{"id":uid,"type":"private"}}})
        self.assertEqual(self.s.rating_profile(uid)["rating"], 3.0)
        eid = self.s.save_event(999, dict(self.data, levels=["C-"]))
        self.s.publish(999, eid)
        self.assertEqual(self.s.join(eid, uid, "go"), "confirmed")
        self.s.set_level(999, 3, "C-")
        self.assertEqual(self.s.rating_profile(3)["level"], "C-")

    def test_old_level_wizard_index_cannot_select_new_category(self):
        self.app.wizard_prompt(999, {"kind":"wizard","index":next(i for i, (key, _) in enumerate(FIELDS) if key == "levels"),"data":dict(self.data,levels=[])})
        session = self.s.session(999)
        session["level_catalog"] = "v2"
        self.s.session(999, session)
        with self.assertRaisesRegex(RuleError, "Список уровней обновлён"):
            self.wiz("level", 2)
        self.assertEqual(self.s.session(999)["data"]["levels"], [])

    def test_old_database_schema_migrates_once_with_level_seed(self):
        path = Path(self.tmp.name)/"old.sqlite3"
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT,display TEXT NOT NULL,full_name TEXT DEFAULT '',level TEXT,private_started INTEGER DEFAULT 0,dm_error TEXT DEFAULT '')")
            c.execute("INSERT INTO users(id,display,level) VALUES(101,'Old player','B+')")
        migrated = Store(path, lambda: self.now)
        self.assertEqual(migrated.user(101)["rating_seed"], 5.25)
        self.assertEqual(migrated.rating_profile(101)["rating"], 5.25)
        self.assertEqual(Store(path, lambda: self.now).rating_profile(101)["rating"], 5.25)

    def test_older_b_seeds_and_rating_history_unchanged_on_restart(self):
        with self.s.db() as c:
            # These were the old main starting values and a shared legacy baseline.
            c.execute("UPDATE users SET level='B',rating_seed=4.0 WHERE id=1")
            c.execute("UPDATE users SET level='B-',rating_seed=4.5 WHERE id=2")
            c.execute("UPDATE users SET level='B',rating_seed=4.25 WHERE id=3")
            c.execute("INSERT OR REPLACE INTO settings VALUES('rating_algorithm',?)", (json.dumps("community-v3-b-seeds"),))
        for uid in (1,2):
            self.s.join(self.eid, uid, "go", force=True, actor=999)
        self.s.save_results(999, self.eid, {1:1,2:2}, [1,2], {})
        history = self.s.event_rating_changes(self.eid)
        profiles = {uid:self.s.rating_profile(uid) for uid in (1,2,3)}
        restarted = Store(self.path, lambda: self.now)
        self.assertEqual(restarted.event_rating_changes(self.eid), history)
        self.assertEqual({uid:restarted.rating_profile(uid) for uid in (1,2,3)}, profiles)
        self.assertEqual([restarted.user(uid)["rating_seed"] for uid in (1,2,3)], [4.0,4.5,4.25])

    def test_letter_thresholds_gaps_and_display_rounding(self):
        cases = [(0,"D"),(1.99,"D"),(2.0,"D+"),(2.74,"D+"),(2.75,"C-"),
                 (3.24,"C-"),(3.25,"C"),(3.74,"C"),(3.75,"C+"),(3.99,"C+"),
                 (4.0,"B-"),(4.49,"B-"),(4.5,"B"),(4.99,"B"),
                 (5.0,"B+"),(5.74,"B+"),(5.75,"A-"),(5.99,"A-"),
                 (6.0,"A"),(6.74,"A"),(6.75,"A+"),(8.0,"A+"),(2.749,"D+"),(2.7496,"C-"),(4.499,"B-"),(4.4996,"B")]
        for rating, expected in cases:
            self.assertEqual(level_for_rating(rating), expected)

    def test_auto_promotion_demotion_history_and_tournament_eligibility(self):
        with self.s.db() as c:
            c.execute("UPDATE users SET rating_seed=3.62 WHERE id IN (1,2)")
        event_ids = []
        for index in range(4):
            eid = self.s.save_event(999, dict(self.data, levels=[], start=self.data["start"]+index*86400,
                                            close_at=self.data["close_at"]+index*86400))
            self.s.publish(999, eid)
            for uid in (1,2):
                self.s.join(eid, uid, "go")
            self.s.save_results(999, eid, {1:1,2:2}, [1,2], {})
            event_ids.append(eid)
        self.assertEqual(self.s.user(1)["level"], "C+")
        self.assertEqual(self.s.user(1)["declared_level"], "C")
        self.assertEqual(self.s.rating_profile(1)["level"], "C+")
        self.assertIn("Уровень игры: C+", self.app.rating_profile_text(1))
        self.assertEqual(next(r for r in self.s.entries(event_ids[-1]) if r["user_id"]==1)["level"], "C+")
        next_event = self.s.save_event(999, dict(self.data, levels=["C+"]))
        self.s.publish(999, next_event)
        self.assertEqual(self.s.join(next_event, 1, "go"), "confirmed")
        self.s.save_results(999, event_ids[-1], {1:2,2:1}, [1,2], {1:1,2:2})
        self.assertEqual(self.s.user(1)["level"], "C")
        self.assertEqual(self.s.rating_profile(1)["level"], "C")
        self.assertEqual(Store(self.path, lambda: self.now).user(1)["level"], "C")
        restricted = self.s.save_event(999, dict(self.data, levels=["C+"]))
        self.s.publish(999, restricted)
        with self.assertRaises(RuleError):
            self.s.join(restricted, 1, "go")

    def test_rating_rule_visibility_and_enforced_admin_access(self):
        def buttons():
            return [b for row in self.api.calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
        self.app.menu(1)
        self.assertIn("Мой Рейтинг 🏆", [b["text"] for b in buttons()])
        self.assertNotIn("rating_rules", [b["callback_data"] for b in buttons()])
        self.app.menu(999)
        self.assertNotIn("rating_rules", [b["callback_data"] for b in buttons()])
        self.app.ranking(-123)
        self.assertNotIn("rating_rules", [b["callback_data"] for b in buttons()])
        self.app.ranking(1)
        self.assertNotIn("rating_rules", [b["callback_data"] for b in buttons()])
        self.app.ranking(999)
        self.assertIn("rating_rules", [b["callback_data"] for b in buttons()])
        for chat, kind in ((1,"private"),(-123,"supergroup")):
            with self.assertRaises(RuleError):
                self.app.callback({"id":"q", "from":{"id":1}, "data":"rating_rules",
                                   "message":{"chat":{"id":chat,"type":kind}}})
        with self.assertRaises(RuleError):
            self.app.rating_rules(1)
        self.app.callback({"id":"q", "from":{"id":999}, "data":"rating_rules",
                           "message":{"chat":{"id":-123,"type":"supergroup"}}})
        self.assertEqual(self.api.calls[-1][1]["chat_id"], 999)
        self.assertIn("Как считается", self.api.calls[-1][1]["text"])

    def group_query(self, action, uid=1, chat=-123):
        return {"id":"group-query", "from":{"id":uid,"first_name":"Player"}, "data":action,
                "message":{"message_id":10,"chat":{"id":chat,"type":"supergroup"}}}

    def test_quiet_full_waitlist_duplicate_signup_and_unsure(self):
        self.fill()
        self.app.callback(self.group_query(f"go:{self.eid}", 5))
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "ready")
        self.assertIn("листе ожидания", self.api.calls[-1][1]["text"])
        self.app.callback(self.group_query(f"go:{self.eid}", 5))
        self.assertEqual(len(self.s.entries(self.eid)), 5)
        self.app.callback(self.group_query(f"queue:{self.eid}", 6))
        self.assertEqual(self.s.entry(self.eid, 6)["status"], "unsure")
        self.assertIn("Думаю", self.api.calls[-1][1]["text"])
        self.assertTrue(all(m == "answerCallbackQuery" for m,p in self.api.calls))

    def test_group_confirmed_cancellation_requires_private_consent_keeps_payment(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        self.app.callback(self.group_query(f"no:{self.eid}"))
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        sends = [p for m,p in self.api.calls if m == "sendMessage"]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["chat_id"], 1)
        self.assertIn("Освободить", sends[0]["text"])
        self.assertIn("Место пока сохраняется", self.api.calls[-1][1]["text"])
        self.app.callback({"id":"q", "from":{"id":1}, "data":f"confirm_choice:{self.eid}:no",
                           "message":{"message_id":1,"chat":{"id":1,"type":"private"}}})
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "declined")
        self.assertEqual(self.s.entry(self.eid, 1)["paid"], 1)
        self.assertFalse(any(m == "sendMessage" and p["chat_id"]==-123 for m,p in self.api.calls))

    def test_unregistered_group_click_opens_registration_without_changing_entry(self):
        self.app.callback(self.group_query(f"go:{self.eid}", 101))
        self.assertIsNone(self.s.entry(self.eid, 101))
        self.assertIn(f"ego_{self.eid}", self.api.calls[-1][1]["url"])
        self.assertFalse(any(m == "sendMessage" for m,p in self.api.calls))
        self.app.callback(self.group_query("ranking:all:0", 101))
        self.assertIn("start=register", self.api.calls[-1][1]["url"])

    def test_group_roster_only_sent_privately_and_popup_rating_has_no_chat_output(self):
        self.s.join(self.eid, 1, "go")
        self.s.paid(999, self.eid, 1, True)
        self.app.callback(self.group_query(f"list:{self.eid}:0"))
        sends = [p for m,p in self.api.calls if m=="sendMessage"]
        self.assertEqual([p["chat_id"] for p in sends], [1])
        self.assertNotIn("Оплачено", sends[0]["text"])
        self.assertNotIn("paid", sends[0]["text"])
        self.api.calls.clear()
        self.app.callback(self.group_query("ranking:all:0"))
        self.assertEqual(len(self.api.calls), 1)
        self.assertEqual(self.api.calls[0][0], "answerCallbackQuery")
        self.assertTrue(self.api.calls[0][1]["show_alert"])
        self.assertIn("Мой Рейтинг", self.api.calls[0][1]["text"])

    def test_blocked_private_chat_redirect_preserves_confirmed_place(self):
        self.s.join(self.eid, 1, "go")
        original = self.api.send
        def blocked(*args, **kwargs):
            raise APIError(403, "blocked")
        self.api.send = blocked
        try:
            self.app.callback(self.group_query(f"no:{self.eid}"))
        finally:
            self.api.send = original
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        self.assertIn(f"eno_{self.eid}", self.api.calls[-1][1]["url"])

    def test_group_waiter_joins_in_one_tap_and_outside_group_cannot_mutate(self):
        self.fill()
        self.s.join(self.eid, 5, "go")
        self.s.join(self.eid, 1, "no")
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "ready")
        self.app.callback(self.group_query(f"go:{self.eid}", 5))
        self.assertEqual(self.s.entry(self.eid, 5)["status"], "confirmed")
        self.assertFalse(any(m == "sendMessage" and p["chat_id"]==5 for m,p in self.api.calls))
        with self.assertRaises(RuleError):
            self.app.callback(self.group_query(f"go:{self.eid}", 6, -999))
        self.assertIsNone(self.s.entry(self.eid, 6))
        self.app.handle({"callback_query":self.group_query(f"paid:{self.eid}:5:1", 5)})
        self.assertEqual(self.s.entry(self.eid, 5)["paid"], 0)
        self.assertFalse(any(m=="sendMessage" and p["chat_id"]<0 for m,p in self.api.calls))

    def test_atomic_confirmed_place_guard_and_closed_event_popup(self):
        self.s.join(self.eid, 1, "go")
        with self.assertRaises(RuleError):
            self.s.join(self.eid, 1, "no", protect_confirmed=True)
        self.assertEqual(self.s.entry(self.eid, 1)["status"], "confirmed")
        self.s.change_status(999, self.eid, "cancelled")
        self.app.handle({"callback_query":self.group_query(f"go:{self.eid}", 2)})
        self.assertIsNone(self.s.entry(self.eid, 2))
        self.assertEqual(self.api.calls[-1][0], "answerCallbackQuery")
        self.assertIn("недоступна", self.api.calls[-1][1]["text"])
        self.assertTrue(self.api.calls[-1][1]["show_alert"])

    def completed_history_event(self, offset=0, winner=1):
        data = dict(self.data, start=self.data["start"]+offset*86400,
                    close_at=self.data["close_at"]+offset*86400, levels=[])
        eid = self.s.save_event(999, data)
        self.s.publish(999, eid)
        for uid in (1,2):
            self.s.join(eid, uid, "go")
        self.s.save_results(999, eid, {1:1 if winner==1 else 2,2:2 if winner==1 else 1}, [1,2], {})
        return eid

    def test_personal_history_own_results_chronology_pagination_and_restart(self):
        ids = [self.completed_history_event(i) for i in range(7)]
        first = self.s.player_history(1)
        self.assertEqual(first["total"], 7)
        self.assertEqual(first["pages"], 2)
        self.assertEqual([r["event_id"] for r in first["rows"]], list(reversed(ids))[0:5])
        self.assertTrue(all(r["user_id"]==1 and r["place"]==1 and r["participants"]==2 for r in first["rows"]))
        second = self.s.player_history(1, 1)
        self.assertEqual(len(second["rows"]), 2)
        self.assertEqual(self.s.player_history(3)["total"], 0)
        self.assertEqual(self.s.player_history(1, 999)["page"], 1)
        restored = Store(self.path, lambda: self.now)
        self.assertEqual(restored.player_history(1)["total"], 7)
        self.assertEqual(restored.player_history(2)["rows"][0]["place"], 2)

    def test_result_notice_once_and_no_duplicates_after_same_save_or_restart(self):
        eid = self.completed_history_event()
        pending = [n for n in self.s.due_notifications() if n["kind"]=="personal_result"]
        self.assertEqual(len(pending), 2)
        self.assertEqual({n["user_id"] for n in pending}, {1,2})
        self.assertTrue(all(self.s.notification_valid(n) for n in pending))
        self.s.save_results(999, eid, {1:1,2:2}, [1,2], {1:1,2:2})
        self.assertEqual(len([n for n in self.s.due_notifications() if n["kind"]=="personal_result"]), 2)
        self.app.deliver()
        messages = [p for m,p in self.api.calls if m=="sendMessage"]
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(p["chat_id"] in (1,2) for p in messages))
        self.assertIn("Ваше место: 1 из 2", messages[0]["text"])
        self.assertIn("3.500 → 3.562", messages[0]["text"])
        self.assertIn("history:0", str(messages[0]["reply_markup"]))
        self.assertEqual(Store(self.path, lambda: self.now).due_notifications(), [])

    def test_result_corrections_replace_pending_notice_and_refresh_history(self):
        eid = self.completed_history_event()
        old = [n for n in self.s.due_notifications() if n["kind"]=="personal_result"][0]
        self.s.save_results(999, eid, {1:2,2:1}, [1,2], {1:1,2:2})
        self.assertFalse(self.s.notification_valid(old))
        self.assertEqual(self.s.player_history(1)["rows"][0]["place"], 2)
        pending = [n for n in self.s.due_notifications() if n["kind"]=="personal_result"]
        self.assertEqual(len(pending), 2)
        self.app.deliver()
        messages = [p for m,p in self.api.calls if m=="sendMessage" and p["chat_id"]==1]
        self.assertEqual(len(messages), 1)
        self.assertIn("Итоги турнира обновлены", messages[0]["text"])
        self.assertIn("Ваше место: 2 из 2", messages[0]["text"])
        self.assertIn("3.500 → 3.438", messages[0]["text"])

    def test_queued_result_text_uses_latest_replayed_rating_history(self):
        first = self.completed_history_event(0)
        second = self.completed_history_event(1)
        queued = [n for n in self.s.due_notifications() if n["event_id"]==second and n["user_id"]==1][0]
        self.s.save_results(999, first, {1:2,2:1}, [1,2], {1:1,2:2})
        self.assertTrue(self.s.notification_valid(queued))
        self.assertIn("3.438 →", self.s.personal_result_message(second, 1))
        self.assertAlmostEqual(self.s.player_history(1)["rows"][0]["before_rating"], 3.4375)

    def test_history_ui_private_only_no_payment_changes_or_disclosure(self):
        eid = self.completed_history_event()
        self.s.paid(999, eid, 1, True)
        before = self.s.entry(eid, 1)
        self.app.callback({"id":"q", "from":{"id":1}, "data":"history:0",
                           "message":{"chat":{"id":1,"type":"private"}}})
        message = self.api.calls[-1][1]
        self.assertEqual(message["chat_id"], 1)
        self.assertIn("Место: 1 из 2", message["text"])
        self.assertNotIn("Оплата", message["text"])
        self.assertNotIn("Оплачено", message["text"])
        self.assertEqual(self.s.entry(eid, 1)["paid_amount"], before["paid_amount"])
        self.assertEqual(self.s.entry(eid, 1)["paid"], 1)
        self.api.calls.clear()
        self.app.handle({"callback_query":self.group_query("history:0", 1)})
        self.assertFalse(any(m=="sendMessage" and p["chat_id"]<0 for m,p in self.api.calls))
        self.assertEqual(self.api.calls[-1][0], "answerCallbackQuery")
        self.assertNotIn("Место: 1 из 2", self.api.calls[-1][1]["text"])
        self.app.personal_history(3)
        self.assertIn("История появится", self.api.calls[-1][1]["text"])


    def test_admin_refs_stay_private_but_level_verification_is_public(self):
        self.s.join(self.eid, 1, "go")
        token = self.s.player_ref(1)
        self.assertNotEqual(token, str(1))
        self.assertEqual(Store(self.path, lambda: self.now).player_ref(1), token)
        self.assertNotIn(token, self.app.card_text(self.s.event(self.eid)))
        self.assertNotIn("T-00001", self.app.card_text(self.s.event(self.eid)))
        self.repeat_click("tsearch")
        self.repeat_text(f"T-{self.eid:05d}")
        self.assertIn(f"T-{self.eid:05d}", self.api.calls[-1][1]["text"])
        self.repeat_click(f"participant:{self.eid}:1")
        key = self.repeat_buttons()["☑️ Подтвердить уровень"]
        self.repeat_click(key, uid=1)
        self.assertEqual(self.s.verified_level_ids(), set())
        self.repeat_click(key)
        self.assertEqual(self.s.verified_level_ids(), {1})
        self.assertIn("3.500 C ☑️", self.api.calls[-1][1]["text"])
        self.assertIn("3.500 C ☑️", self.app.card_text(self.s.event(self.eid), organizer=True))
        self.repeat_click(f"participants:{self.eid}:0")
        self.assertTrue(any("3.500 C ☑️" in label and not label.startswith("☑️")
                            for label in self.repeat_buttons()))
        self.assertIn("3.500 C ☑️", self.app.card_text(self.s.event(self.eid)))
        self.assertIn("3.500 C ☑️", self.app.roster_text(self.eid)[0])
        self.s.join(self.eid, 1, "no")
        self.assertEqual(self.s.verified_level_ids(), {1})
        self.app.person(999,1)
        self.assertIn("Снять подтверждение уровня", self.repeat_buttons())

    def test_public_tag_pilot_is_explicit_and_clears_only_its_own_tag(self):
        self.s.join(self.eid,1,"go")
        self.app.refresh()
        self.assertFalse(self.s.event(self.eid)["dirty"])
        self.s.verify_player_level(999,1,"C",True)
        self.assertTrue(self.s.event(self.eid)["dirty"])
        self.assertIn("3.500 C ☑️", self.app.card_text(self.s.event(self.eid)))
        self.api.calls.clear()
        original = self.api.call
        state = {"existing":"","right":True}
        def api(method,**params):
            if method == "getChatMember":
                if params["user_id"] == 700:
                    return {"status":"administrator","can_manage_tags":state["right"]}
                return {"status":"member","tag":state["existing"]}
            if method == "setChatMemberTag":
                self.api.calls.append((method,params))
                state["existing"] = params["tag"]
                return True
            return original(method,**params)
        self.api.call = api
        self.repeat_click("person:1")
        self.repeat_click(self.repeat_buttons()["Тег уровня в чате · тест"])
        self.assertFalse(any(m=="setChatMemberTag" for m,p in self.api.calls))
        apply = self.repeat_buttons()["Поставить тестовый тег"]
        self.repeat_click(apply,uid=2)
        self.assertFalse(any(m=="setChatMemberTag" for m,p in self.api.calls))
        state["right"] = False
        self.repeat_click(apply)
        self.assertFalse(any(m=="setChatMemberTag" for m,p in self.api.calls))
        state["right"],state["existing"] = True,"Личный тег"
        self.repeat_click(apply)
        self.assertEqual(state["existing"],"Личный тег")
        state["existing"] = ""
        self.repeat_click(apply)
        self.assertEqual(state["existing"],"[C] ✓")
        self.assertTrue(self.s.roster_level_tag(-123,1))
        self.s.change_player_level(999,1,"B","switch")
        self.app.clean_stale_level_tags()
        self.assertEqual(state["existing"],"")
        self.assertIsNone(self.s.roster_level_tag(-123,1))
        self.assertNotIn("☑️",self.app.card_text(self.s.event(self.eid)))
        self.assertFalse(any(m=="sendMessage" and p.get("chat_id")==-123 for m,p in self.api.calls))

    def test_admin_level_change_can_be_quiet_or_send_one_private_notice(self):
        self.s.verify_player_level(999, 1, "C", True)
        self.repeat_click("person:1")
        self.repeat_click(self.repeat_buttons()["Изменить уровень"])
        self.repeat_click(self.repeat_buttons()["B · 4.500"])
        self.assertEqual(self.s.rating_profile(1)["level"], "B")
        self.assertEqual(self.s.verified_level_ids(), set())
        menu = self.repeat_buttons()
        self.assertFalse(any(n["kind"]=="level_notice" for n in self.s.due_notifications()))
        self.repeat_click(menu["Не оповещать ✖️"])
        self.repeat_click(menu["Оповестить 📢"])
        self.assertFalse(any(n["kind"]=="level_notice" for n in self.s.due_notifications()))
        self.repeat_click("changelevel:1")
        self.repeat_click(self.repeat_buttons()["B+ · 5.250"])
        yes = self.repeat_buttons()["Оповестить 📢"]
        self.repeat_click(yes, uid=2)
        self.repeat_click(yes)
        self.repeat_click(yes)
        self.assertEqual(len([n for n in self.s.due_notifications() if n["kind"]=="level_notice"]),1)
        self.app.deliver()
        notices = [p for m,p in self.api.calls if m=="sendMessage" and "Администратор изменил ваш уровень" in p["text"]]
        self.assertEqual([p["chat_id"] for p in notices], [1])

    def test_manual_level_change_preserves_past_history_and_seeds_future_results(self):
        self.fill()
        places = {1:1,2:2,3:3,4:4}
        self.s.save_results(999,self.eid,places,[1,2,3,4],{})
        historic = self.s.event_rating_changes(self.eid)
        self.s.change_player_level(999,1,"B","once")
        self.assertEqual(self.s.rating_profile(1)["rating"],4.5)
        self.assertEqual(self.s.rating_profile(1)["rated_events"],1)
        self.assertEqual(self.s.event_rating_changes(self.eid),historic)
        later = self.s.save_event(999,dict(self.data,start=self.data["start"]+86400,close_at=self.data["close_at"]+86400,levels=[]))
        self.s.publish(999,later)
        for uid in places:
            self.s.join(later,uid,"go")
        self.s.save_results(999,later,places,[1,2,3,4],{})
        self.assertEqual(self.s.event_rating_changes(self.eid),historic)
        self.assertEqual(self.s.event_rating_changes(later)[1]["before_rating"],4.5)
        self.assertEqual(self.s.rating_profile(1)["rated_events"],2)

    def test_guest_ref_lookup_and_points_history_via_telegram(self):
        for uid in (1,2,3):
            self.s.join(self.eid, uid, "go")
        self.s.change_status(999, self.eid, "completed")
        uid = 14
        ref = self.s.player_ref(uid)
        self.repeat_click("profile", uid=uid)
        self.assertIn(ref, self.api.calls[-1][1]["text"])
        self.api.calls.clear()
        self.repeat_click("psearch", uid=2)
        self.assertIsNone(self.s.session(2))
        self.assertFalse(any(ref in p.get("text","") for _,p in self.api.calls))
        self.repeat_click("psearch")
        self.repeat_text(ref)
        self.assertIn(ref, self.api.calls[-1][1]["text"])
        self.repeat_click("tsearch")
        self.repeat_text(f"T-{self.eid:05d}")
        self.repeat_click(f"add:{self.eid}")
        self.repeat_text(ref)
        self.repeat_click(self.repeat_buttons()["Подтвердить"])
        self.assertEqual(self.s.entry(self.eid,uid)["status"], "confirmed")
        self.assertFalse(self.s.player_history(uid)["rows"])
        self.repeat_click(f"complete:{self.eid}")
        session = self.s.session(999)
        totals = {1:90, 2:82, 3:82, 14:76}
        self.repeat_click(self.repeat_buttons()["Итоговые очки"])
        self.repeat_text("\n".join(f"{i} {totals[player]}" for i,player in enumerate(session["participants"],1)))
        self.assertIn(f"{session['participants'].index(uid)+1}. Test: 76", self.api.calls[-1][1]["text"])
        self.repeat_click(self.repeat_buttons()["Подтвердить результаты"])
        self.assertEqual(self.s.results(self.eid), {1:1,2:2,3:2,14:4})
        self.assertEqual(self.s.player_history(uid)["rows"][0]["event_id"], self.eid)
        self.assertEqual(self.s.rating_profile(uid)["rated_events"], 1)
        self.assertNotIn(ref, self.s.personal_result_message(self.eid, uid))
        self.assertNotIn(f"T-{self.eid:05d}", self.s.personal_result_message(self.eid, uid))

    def test_new_format_shortcuts_preserve_existing_indices(self):
        self.app.wizard_prompt(999, {"kind": "wizard", "index": 2, "data": {}})
        options = self.repeat_buttons()
        self.assertTrue(options["Парные"].endswith(":value:4"))
        self.assertTrue(options["Король корта"].endswith(":value:5"))
        self.repeat_click(options["Король корта"])
        self.assertEqual(self.s.session(999)["data"]["format"], "Король корта")

    def test_reviewed_replacement_keeps_original_payment_and_rates_actual_player(self):
        self.s.join(self.eid, 1, "go")
        self.s.join(self.eid, 2, "go")
        self.s.paid(999, self.eid, 1, True)
        self.s.organizer_check(999, self.eid, 1, True, self.s.entry(self.eid,1)["joined_at"])
        self.s.change_status(999, self.eid, "completed")
        self.repeat_click(f"rstart:{self.eid}:1")
        self.repeat_text(self.s.player_ref(3))
        self.assertEqual(self.s.entry(self.eid,1)["status"], "confirmed")
        key = self.repeat_buttons()["Подтвердить"]
        self.repeat_click(key)
        self.repeat_click(key)
        self.assertEqual(self.s.entry(self.eid,1)["status"], "declined")
        self.assertEqual(self.s.entry(self.eid,1)["paid"], 1)
        self.assertEqual(self.s.entry(self.eid,3)["paid"], 0)
        self.assertEqual(self.s.organizer_checked(self.eid), set())
        self.assertEqual(self.s.results(self.eid), {})
        self.s.save_results(999, self.eid, {3:1,2:2}, [2,3], {})
        self.assertEqual(self.s.rating_profile(1)["rated_events"], 0)
        self.assertEqual(self.s.rating_profile(3)["rated_events"], 1)
        with self.assertRaises(RuleError):
            self.s.roster_preview(self.eid, 4, 3)


if __name__ == "__main__":
    unittest.main()
