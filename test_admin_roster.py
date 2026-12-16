import unittest

from core import RuleError
import test_bot


class AdminRosterTests(unittest.TestCase):
    def setUp(self):
        self.t = test_bot.DomainTests()
        self.t.setUp()
        self.s = self.t.s
        self.eid = self.s.save_event(999, dict(self.t.data,levels=[]))
        self.s.publish(999,self.eid)
        with self.s.db() as c:
            c.executemany("INSERT INTO player_ratings(user_id,rating,rated_events,wins) VALUES(?,?,4,0)",
                          [(1,6.2),(2,4.15),(3,4.15),(4,4.0),(5,3.65),(6,3.3)])

    def tearDown(self):
        self.t.tearDown()

    def actions(self):
        return [(b["text"], b["callback_data"])
                for row in self.t.api.calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row]

    def test_booked_players_move_up_without_renumbering(self):
        for uid in (3,5,7):
            self.s.join(self.eid,uid,"go")
        self.s.join(self.eid,4,"queue") # undecided is not a booking
        self.s.change_status(999,self.eid,"closed")
        roster = self.s.admin_player_roster()
        self.assertEqual([(u["id"],u["rank"]) for u in roster[:7]],
                         [(3,3),(5,5),(7,None),(1,1),(2,2),(4,4),(6,6)])
        self.assertEqual([u["user_id"] for u in self.s.leaderboard()],[1,2,3,4,5,6])
        self.t.repeat_click("users:0")
        by_action = dict((action,label) for label,action in self.actions())
        self.assertEqual(by_action["person:3:0"],"3. 🟢 Player 3 · 4.150 B-")
        self.assertEqual(by_action["person:1:0"],"1. Player 1 · 6.200 A")
        self.assertIn("— 🟢 Player 7",by_action["person:7:0"])
        self.assertNotIn("🟢",by_action["person:4:0"])
        self.t.now += 31*3600
        roster = self.s.admin_player_roster()
        self.assertEqual([u["id"] for u in roster[:7]],[1,2,3,4,5,6,7])
        self.assertFalse(any(u["upcoming"] for u in roster))

    def test_existing_summary_uses_new_label(self):
        self.t.app.admin_menu(999)
        self.assertEqual(dict(self.actions())["Сводка"], "tasks")
        self.t.repeat_click("tasks")
        self.assertIn("Сводка администратора",self.t.api.calls[-1][1]["text"])

    def test_cancelled_and_draft_events_do_not_count(self):
        self.s.join(self.eid,2,"go")
        self.s.change_status(999,self.eid,"cancelled")
        draft=self.s.save_event(999,self.t.data)
        with self.s.db() as c:
            c.execute("INSERT INTO entries(event_id,user_id,status,joined_at) VALUES(?,3,'confirmed',?)",
                      (draft,self.t.now))
        self.assertFalse(any(row["upcoming"] for row in self.s.admin_player_roster()))

    def test_admin_opens_code_and_verifies_effective_rating(self):
        self.t.repeat_click("users:0")
        self.assertNotIn("P-",self.t.api.calls[-1][1]["text"])
        self.t.repeat_click("person:2:0")
        self.assertIn(self.s.player_ref(2),self.t.api.calls[-1][1]["text"])
        with self.s.db() as c:
            self.assertEqual(c.execute("SELECT level FROM users WHERE id=2").fetchone()[0],"C")
        action = dict(self.actions())["☑️ Подтвердить уровень"]
        self.assertIn(":B-:", action)
        self.t.repeat_click(action)
        self.assertIn(2,self.s.verified_level_ids())
        self.assertEqual(dict(self.actions())["К участникам"],"users:0")
        self.t.repeat_click("users:0")
        self.assertIn("☑️",dict((action,label) for label,action in self.actions())["person:2:0"])
        with self.assertRaises(RuleError):
            self.t.app.person(1,2,return_page=0)
