
import unittest
import test_bot
from core import RuleError, Store
from scoring import changes_v2, changes_v3


class LiveRoundsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_bot.DomainTests()
        self.fixture.setUp()
        self.s = self.fixture.s
        self.e = self.fixture.eid
        for uid in (1,2,3,4):
            self.s.join(self.e, uid, "go")

    def tearDown(self):
        self.fixture.tearDown()

    def test_draft_guest_rounds_and_explicit_rerate(self):
        s,e = self.s,self.e
        guest = s.live_guest(999,e,"Outside Player",6.0,0)
        self.assertEqual(s.live_guest(999,e,"outside player",6.0,1),guest)
        match = {"a":["p:1",guest],"b":["p:2","p:3"],"score_a":11,"score_b":8}
        with self.assertRaises(RuleError):
            s.live_save_round(999,e,1,[match,match],1)
        with self.assertRaises(RuleError):
            s.live_save_round(999,e,1,[match],0)
        with self.assertRaises(RuleError):
            s.live_finalize(999,e,1)
        for rd in range(1,6):
            s.live_save_round(999,e,rd,[match],rd)
        self.assertEqual(s.results(e),{})
        with self.assertRaises(RuleError):
            s.save_results(999,e,{1:1,2:2,3:3,4:4},[1,2,3,4],{})
        s.join(e,3,"no")  # substitution after a scored round cannot erase it.
        with self.assertRaises(RuleError):
            s.live_save_round(999,e,6,[match],6)
        s = Store(self.fixture.path, lambda:self.fixture.now)
        snapshot = s.live_finalize(999,e,6)
        self.assertEqual(snapshot["points"]["p:1"],55)
        self.assertEqual(snapshot["games"][guest],5)
        self.assertEqual(s.results(e),{1:1,2:3,3:3})
        self.assertEqual(s.player_history(2)["rows"][0]["participants"],4)
        self.assertEqual(s.tournaments_played(4),0)
        self.assertEqual(s.tournaments_played(3),1)
        before = {uid:s.user(uid)["rating_seed"] for uid in (1,2,3)}
        before[guest] = 6.0
        self.assertLess(changes_v2(before,{},s.results(e),"rounds",[[1,guest,2,3,11,8]]*5)[1],0)
        expected = changes_v3(before,{},s.results(e),"rounds",[[1,guest,2,3,11,8]]*5)
        self.assertEqual(expected[1], .020)
        self.assertAlmostEqual(s.rating_profile(1)["last_delta"],expected[1])
        self.assertEqual({n["user_id"] for n in s.due_notifications() if n["kind"]=="personal_result"},{1,2,3})
        self.assertEqual(len(s.leaderboard()),3)
        same = s.event_rating_changes(e)
        s.live_finalize(999,e,6)
        self.assertEqual(s.event_rating_changes(e),same)
        s.live_save_round(999,e,5,[dict(match,score_b=13)],6)
        self.assertEqual(s.event_rating_changes(e),same)
        s.live_finalize(999,e,7)
        self.assertNotEqual(s.event_rating_changes(e),same)
        self.assertEqual(s.rating_profile(1)["rated_events"],1)

