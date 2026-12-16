import concurrent.futures
import json
import unittest
from unittest.mock import patch

from miniapp_roster import RosterBoard, RosterRequestError, parse_roster_query
import test_bot
from test_miniapp_backend import FakeRequest, signed, NOW, TOKEN
from miniapp_backend import MiniApp


class MiniAppRosterTests(unittest.TestCase):
    def setUp(self):
        self.t = test_bot.DomainTests()
        self.t.setUp()
        self.addCleanup(self.t.tearDown)
        self.s = self.t.s
        self.eid = self.s.save_event(999, dict(self.t.data, levels=[], payment_policy="later"))
        self.s.publish(999, self.eid)
        with self.s.db() as c:
            c.execute("UPDATE events SET roster_msg=1 WHERE id=?", (self.eid,))
        for uid in (1, 2, 3, 4):
            self.s.join(self.eid, uid, "go")
        self.board = RosterBoard(self.t.app, TOKEN)
        self.codes = {uid: self.s.player_ref(uid) for uid in range(1, 11)}

    def payload(self, outgoing, incoming, action="preview", **extra):
        return {"event_id": self.eid, "action": action, "outgoing_ref": self.codes[outgoing],
                "incoming_ref": self.codes[incoming], **extra}

    def preview(self, outgoing, incoming):
        return self.board.change(999, self.payload(outgoing, incoming))["expected"]

    def apply(self, outgoing, incoming, expected):
        return self.board.change(999, self.payload(outgoing, incoming, "substitute", expected=expected))

    def rows(self):
        return {x["user_id"]: x for x in self.s.entries(self.eid)}

    def test_candidate_projection_search_permissions_and_route(self):
        with self.assertRaises(RosterRequestError) as error:
            self.board.view(12, self.eid, "Player")
        self.assertEqual(error.exception.status, 403)
        api = MiniApp(self.t.app, TOKEN, ["Mexicano"], now=lambda: NOW)
        uri = f"/miniapp/api/roster?event_id={self.eid}&query=Player%205"
        auth = "tma " + signed(uid=999)
        r = FakeRequest(uri, auth)
        self.assertTrue(api.handle(r))
        self.assertEqual(r.status, 200)
        body = json.loads(r.wfile.getvalue())
        self.assertEqual(len(body["players"]), 4)
        self.assertEqual(body["candidates"][0]["ref"], self.codes[5])
        self.assertEqual(set(body["candidates"][0]),
                         {"name","code","ref","level","rating","status","replaceable"})
        r = FakeRequest(uri, "tma " + signed(uid=12))
        self.assertTrue(api.handle(r))
        self.assertEqual(r.status, 403)

    def test_strict_holds_visible_but_not_searchable_replaceable_or_implicitly_paid(self):
        with self.s.db() as c:
            c.execute("INSERT INTO entries(event_id,user_id,status,joined_at) VALUES(?,5,'pending_payment',?)",
                      (self.eid,self.t.now))
        with patch.object(self.s, "strict_payment", return_value=True, create=True):
            view = self.board.view(999, self.eid, "Player")
            held = [p for p in view["players"] if p["status"] == "held"]
            self.assertEqual([(p["code"], p["replaceable"]) for p in held], [(self.codes[5], False)])
            self.assertEqual(view["candidates"], [])
            with self.assertRaises(RosterRequestError):
                self.preview(1, 5)
            with self.assertRaises(RosterRequestError):
                self.preview(1, 6)

    def test_substitution_preserves_payment_and_scored_round_history(self):
        self.s.paid(999, self.eid, 1, True)
        with self.s.db() as c:
            c.execute("UPDATE entries SET paid_amount=1234 WHERE event_id=? AND user_id=1", (self.eid,))
        result = [{"a":["p:1","p:2"],"b":["p:3","p:4"],"score_a":9,"score_b":12}]
        self.s.live_save_round(999,self.eid,1,result,0)
        review = self.preview(1, 5)
        self.apply(1, 5, review)
        rows = self.rows()
        self.assertEqual((rows[1]["status"],rows[1]["paid"],rows[1]["paid_amount"]), ("declined",1,1234))
        self.assertEqual((rows[5]["status"],rows[5]["paid"],rows[5]["paid_amount"]), ("confirmed",0,0))
        self.assertEqual(self.s.live_rounds(self.eid)["rounds"][0]["matches"],result)
        self.assertEqual(self.s.live_rounds(self.eid)["revision"],1)
        with self.assertRaises(RosterRequestError):
            self.apply(1, 5, review)

    def test_review_rejects_equal_count_competing_roster_edits_and_expired_tokens(self):
        old_review = self.preview(1, 5)
        self.s.roster_apply(999,self.eid,6,2,self.s.roster_preview(self.eid,6,2))
        with self.assertRaises(RosterRequestError):
            self.apply(1, 5, old_review)
        fresh = self.preview(1, 5)
        self.t.now += 121
        with self.assertRaises(RosterRequestError):
            self.apply(1, 5, fresh)
        self.assertEqual(self.rows()[1]["status"], "confirmed")

    def test_simultaneous_reviews_only_one_swaps_a_player(self):
        a,b=self.preview(1,5),self.preview(1,6)
        def attempt(pair):
            incoming,expected=pair
            try:
                self.apply(1,incoming,expected)
            except RosterRequestError as exc:
                return exc.status
            return 200
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt,[(5,a),(6,b)])), [200,409])
        self.assertEqual(sum(r["status"]=="confirmed" for r in self.rows().values()),4)

    def test_fixed_pairs_protect_saved_pairings_and_invalid_queries(self):
        with self.s.db() as c:
            event = self.s._event(c,self.eid)
            data = json.loads(event["data"])
            data["format"] = "Парные"
            c.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data),self.eid))
        result = [{"a":["p:1","p:2"],"b":["p:3","p:4"],"score_a":9,"score_b":12}]
        self.s.live_save_round(999,self.eid,1,result,0)
        self.assertFalse(self.board.view(999,self.eid)["can_substitute"])
        with self.assertRaises(RosterRequestError):
            self.preview(1,5)
        for value in ("", "event_id=1&event_id=2", "event_id=1&unexpected=2", "event_id=-1"):
            with self.assertRaises(RosterRequestError):
                parse_roster_query(value)

    def test_searches_handle_and_original_names_but_returns_current_public_nickname(self):
        with self.s.db() as c:
            c.execute("UPDATE users SET username='private_handle',display='Alex Directory',full_name='Alex Original',nickname='Ace' WHERE id=5")
        for q in ("@private_handle", "alex directory", "alex original", "Ace", self.codes[5]):
            candidate = self.board.view(999, self.eid, q)["candidates"][0]
            self.assertEqual(candidate["name"], "Ace")
            for private in ("private_handle", "Alex Directory", "Alex Original"):
                self.assertNotIn(private, json.dumps(candidate))

    def test_pending_lifecycle_and_finalized_marker_block_swaps(self):
        review = self.preview(1, 5)
        self.s.setting(f"tournament_lifecycle:{self.eid}", "pending")
        self.assertFalse(self.board.view(999, self.eid)["can_substitute"])
        with self.assertRaises(RosterRequestError):
            self.apply(1, 5, review)
        self.s.setting(f"tournament_lifecycle:{self.eid}", "live")
        with self.s.db() as c:
            c.execute("INSERT INTO live_round_state VALUES(?,1,1)", (self.eid,))
        with self.assertRaises(RosterRequestError):
            self.preview(1, 5)
        self.assertEqual(self.rows()[1]["status"], "confirmed")

    def test_closed_strict_event_prepares_separate_payment_without_a_second_slot(self):
        with self.s.db() as c:
            e = self.s._event(c, self.eid)
            c.execute("UPDATE events SET data=? WHERE id=?",
                      (json.dumps({**json.loads(e["data"]), "payment_policy":"strict"}), self.eid))
        self.s.change_status(999, self.eid, "closed")
        self.t.repeat_click(f"rstart:{self.eid}:1")
        self.t.repeat_text(self.codes[5])
        self.t.repeat_click(self.t.repeat_buttons()["Открыть карточку оплаты"])
        self.assertEqual(self.rows()[5]["status"], "replacement_payment")
        self.assertEqual(sum(r["status"] == "confirmed" for r in self.rows().values()), 4)
        self.t.repeat_click(f"paid:{self.eid}:5:1")
        self.assertEqual(self.rows()[5]["status"], "replacement_payment")
        self.assertEqual(self.rows()[5]["paid_amount"], 15000)
        self.apply(1, 5, self.preview(1, 5))
        self.assertEqual(self.rows()[5]["status"], "confirmed")
        self.assertEqual(self.rows()[1]["status"], "declined")

    def test_full_strict_event_only_accepts_separately_paid_waiting_entry(self):
        with self.s.db() as c:
            event = self.s._event(c, self.eid)
            data = json.loads(event["data"])
            data["payment_policy"] = "strict"
            c.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data), self.eid))
            c.execute("INSERT INTO entries(event_id,user_id,status,joined_at,paid,paid_amount) VALUES(?,5,'ready',?,1,2468)",
                      (self.eid, self.t.now))
        roster = self.board.view(999, self.eid, "Player")
        self.assertEqual(roster["substitution_help"], "strict_payment_in_telegram")
        self.assertEqual([p["ref"] for p in roster["candidates"]], [self.codes[5]])
        self.apply(1, 5, self.preview(1, 5))
        self.assertEqual(self.rows()[5]["paid_amount"], 2468)
