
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

    def test_mexicano_private_proposal_requires_scores_and_advances(self):
        t=self.fixture; eid=self.e; s=self.s
        t.repeat_click(f"lr_config:{eid}")
        t.repeat_text("1 21")
        t.repeat_click(f"lr_open:{eid}:1")
        t.repeat_click(t.repeat_buttons()["Предложить пары"])
        draft=s.session(999)
        self.assertEqual(draft["matches"],[{"a":["p:1","p:3"],"b":["p:2","p:4"], "score_a":None,"score_b":None}])
        self.assertNotIn("Проверить раунд",t.repeat_buttons())
        self.assertEqual(s.live_rounds(eid)["rounds"],[])
        t.repeat_click(t.repeat_buttons()["Корт 1: счёт"])
        t.repeat_text("10:10")
        self.assertIsNone(s.session(999)["matches"][0]["score_a"])
        t.repeat_text("12:9")
        t.repeat_click(t.repeat_buttons()["Проверить раунд"])
        t.repeat_click(t.repeat_buttons()["Сохранить и дальше"])
        self.assertEqual(s.session(999)["round_no"],2)
        self.assertEqual(s.live_rounds(eid)["points"]["p:1"],12)
        t.repeat_click(f"lr_table:{eid}")
        self.assertIn("1. Player 1 · 12 очк.", t.api.calls[-1][1]["text"])
        self.assertFalse(any(m=="sendMessage" and p["chat_id"]==-123 for m,p in t.api.calls))

    def test_proposal_includes_signed_up_guest_and_rejects_changed_roster(self):
        s,e=self.s,self.e
        s.join(e,4,"no")
        s.signup_guest(999,e,"Demo guest",4.0)
        snap=s.live_rounds(e)
        proposal=s.live_mexicano_proposal(e,snap["revision"],1)
        refs=proposal[0]["a"]+proposal[0]["b"]
        self.assertIn("g:1",refs)
        s.remove_signup_guest(999,e,1)
        s.join(e,4,"go")
        now=s.live_rounds(e)
        with self.assertRaisesRegex(RuleError,"Состав изменился"):
            s.live_save_round(999,e,1,[dict(proposal[0],score_a=11,score_b=10)],
                              now["revision"],auto_roster=refs)

    def test_reference_rounds_are_grouped_by_accumulated_points(self):
        from itertools import permutations
        rows=[[[1,2,3,4,13,8],[5,6,7,8,11,10],[9,10,11,12,2,19]],[[1,11,12,2,17,4],[8,6,7,5,18,3],[4,10,3,9,11,10]],[[8,1,11,6,5,16],[4,2,3,12,8,13],[9,10,7,5,11,10]],[[1,6,11,12,11,10],[3,2,8,4,11,10],[7,5,9,10,10,11]],[[12,6,1,11,7,14],[3,2,8,4,12,9],[7,9,10,5,9,12]],[[3,6,1,11,10,11],[8,10,12,2,10,11],[7,4,9,5,11,10]],[[12,6,1,11,4,17],[8,10,3,2,8,13],[7,5,9,4,5,16]]]
        scores={i:0 for i in range(1,13)}
        for i,rd in enumerate(rows):
            if i:
                sorted_scores=sorted(scores.values(),reverse=True)
                for j,(a,b,c,d,_,_) in enumerate(rd):
                    self.assertEqual(sorted([scores[x] for x in (a,b,c,d)],reverse=True),
                                     sorted_scores[j*4:j*4+4])
                    self.assertTrue(any(
                        all(scores[p[k]]>=scores[p[k+1]] for k in range(3))
                        and {frozenset((p[0],p[2])),frozenset((p[1],p[3]))}
                            == {frozenset((a,b)),frozenset((c,d))}
                        for p in permutations((a,b,c,d))))
            for a,b,c,d,x,y in rd:
                for uid,value in ((a,x),(b,x),(c,y),(d,y)):scores[uid]+=value
        self.assertEqual(sorted(scores.values(),reverse=True),[104,88,77,77,73,72,70,69,68,65,61,58])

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

