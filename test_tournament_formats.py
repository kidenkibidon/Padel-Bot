import unittest
from itertools import combinations

from core import RuleError
from format_rounds import americano, encounter, fixed_pairs, king_next, king_places, king_rotating, KING_FIXED_LABEL, pair, teams_of
import test_bot


def scored(a,b,x=12,y=9):
    return dict(a=list(a), b=list(b), score_a=x, score_b=y)


class ScheduleTests(unittest.TestCase):
    def test_americano_full_cycle_without_repeated_partners(self):
        for size in (4,8,12,16,20,24):
            refs = [f"p:{i}" for i in range(size)]
            cycles = []
            seen = set()
            for i in range(size-1):
                ms = americano(refs,cycles,{r:3 for r in refs})
                self.assertEqual(len(ms),size//4)
                self.assertCountEqual([p for m in ms for side in ("a","b") for p in m[side]],refs)
                partners = teams_of(ms)
                self.assertFalse(partners & seen)
                seen |= partners
                cycles.append(dict(matches=ms))
            self.assertEqual(seen,{pair(x) for x in combinations(refs,2)})

    def test_fixed_keeps_teams_and_every_team_meets_once(self):
        for courts in range(1,7):
            refs = [f"p:{i}" for i in range(courts*4)]
            first = [scored(refs[i:i+2],refs[i+2:i+4]) for i in range(0,len(refs),4)]
            timeline = [dict(matches=first)]
            teams, seen = teams_of(first), {encounter(m) for m in first}
            for _ in range(courts*2-2):
                ms = fixed_pairs(timeline)
                self.assertEqual(teams_of(ms),teams)
                self.assertFalse({encounter(m) for m in ms} & seen)
                timeline.append(dict(matches=ms))
                seen.update(encounter(m) for m in ms)
            self.assertIsNone(fixed_pairs(timeline))
            self.assertEqual(len(seen),len(list(combinations(teams,2))))

    def test_king_keeps_top_winner_and_bottom_loser(self):
        one = scored(["A","B"],["C","D"],5,10)
        two = scored(["E","F"],["G","H"],1,0)
        three = scored(["I","J"],["K","L"],1,0)
        next_ = king_next([one,two,three])
        self.assertEqual([(x["a"],x["b"]) for x in next_],
                         [(["C","D"],["E","F"]),(["A","B"],["I","J"]),(["G","H"],["K","L"])])
        self.assertEqual(king_places([one,two,three])["C"],1)
        self.assertEqual(king_places([one,two,three])["E"],3)


class FormatFlowTests(unittest.TestCase):
    def setUp(self):
        self.t = test_bot.DomainTests()
        self.t.setUp()
        self.s = self.t.s

    def tearDown(self):
        self.t.tearDown()

    def event(self, format_):
        eid = self.s.save_event(999,dict(self.t.data,format=format_))
        self.s.publish(999,eid)
        for uid in (1,2,3,4):
            self.s.join(eid,uid,"go")
        return eid

    def test_americano_proposal_through_private_admin(self):
        e=self.event("Americano")
        self.t.repeat_click(f"lr_open:{e}:1")
        self.t.repeat_click(self.t.repeat_buttons()["Предложить пары"])
        self.t.repeat_click(self.t.repeat_buttons()["Корт 1: счёт"])
        self.t.repeat_text("12:9")
        self.t.repeat_click(self.t.repeat_buttons()["Проверить раунд"])
        self.t.repeat_click(self.t.repeat_buttons()["Сохранить и дальше"])
        self.t.repeat_click(self.t.repeat_buttons()["Предложить пары"])
        self.assertFalse(teams_of(self.s.session(999)["matches"]) &
                         teams_of(self.s.live_rounds(e)["rounds"][0]["matches"]))

    def test_fixed_prevents_partner_changes_and_repeat_matches(self):
        e=self.event("Парные")
        m=scored(["p:1","p:2"],["p:3","p:4"])
        with self.assertRaisesRegex(RuleError,"первый раунд"):
            self.s.live_format_proposal(e,0)
        self.s.live_save_round(999,e,1,[m],0)
        with self.assertRaisesRegex(RuleError,"закреплены"):
            self.s.live_save_round(999,e,2,[scored(["p:1","p:3"],["p:2","p:4"])],1)
        with self.assertRaisesRegex(RuleError,"уже встречались"):
            self.s.live_save_round(999,e,2,[m],1)
        self.s.live_finalize(999,e,1)
        self.assertEqual(self.s.results(e),{1:1,2:1,3:3,4:3})

    def test_current_podium_rotates_for_all_players_after_new_results_only(self):
        t, s = self.t, self.s
        old = self.event("Americano")
        s.save_results(999, old, {1:1, 2:2, 3:3, 4:4}, range(1,5), {})
        self.assertEqual(s.current_podium(), {1:1, 2:2, 3:3})
        t.app.ranking(1)
        self.assertIn("Player 1 🥇 ·", t.api.calls[-1][1]["text"])
        self.assertIn("Player 3 🥉 ·", t.api.calls[-1][1]["text"])

        later = s.save_event(999, dict(t.data, format="Парные", capacity=8,
                                      start=t.data["start"]+7200, close_at=t.data["close_at"]+7200))
        s.publish(999, later)
        for uid in range(5,13):
            s.join(later, uid, "go")
        first = [scored(["p:5","p:6"],["p:7","p:8"],20,10),
                 scored(["p:9","p:10"],["p:11","p:12"],15,5)]
        s.live_save_round(999, later, 1, first, 0)
        self.assertEqual(s.current_podium(), {1:1, 2:2, 3:3})
        s.live_finalize(999, later, 1)
        self.assertEqual(s.results(later), {5:1,6:1,7:5,8:5,9:3,10:3,11:7,12:7})
        self.assertEqual(s.current_podium(), {5:1,6:1,9:2,10:2,7:3,8:3})
        t.app.ranking(5)
        ranking = t.api.calls[-1][1]["text"]
        self.assertIn("Player 5 🥇 ·", ranking)
        self.assertNotIn("Player 1 🥇 ·", ranking)
        t.app.profile(9)
        self.assertIn("Player 9 🥈 ·", t.api.calls[-1][1]["text"])
        self.assertIn("Player 7 🥉 ·", t.app.roster_text(later)[0])

        # Editing an older tournament never takes the newest tournament's podium.
        s.save_results(999, old, {1:3, 2:2, 3:1, 4:4}, range(1,5), s.results(old))
        self.assertEqual(s.current_podium(), {5:1,6:1,9:2,10:2,7:3,8:3})

        # Draft score corrections do not move medals until the admin confirms.
        edited = [dict(first[0],score_a=7,score_b=21), first[1]]
        s.live_save_round(999, later, 1, edited, 1)
        self.assertEqual(s.current_podium(), {5:1,6:1,9:2,10:2,7:3,8:3})
        s.live_finalize(999, later, 2)
        self.assertEqual(s.current_podium(), {7:1,8:1,9:2,10:2,5:3,6:3})

    def test_king_rejects_ties_and_finalizes_top_court(self):
        e=self.event(KING_FIXED_LABEL)
        m=scored(["p:1","p:2"],["p:3","p:4"],1,1)
        with self.assertRaisesRegex(RuleError,"победитель"):
            self.s.live_save_round(999,e,1,[m],0)
        self.s.live_save_round(999,e,1,[dict(m,score_a=21,score_b=1)],0)
        self.s.live_save_round(999,e,2,[dict(m,score_a=0,score_b=1)],1)
        self.s.live_finalize(999,e,2)
        self.assertEqual(self.s.results(e),{1:2,2:2,3:1,4:1})
        self.assertGreater(self.s.rating_profile(3)["last_delta"],0)

    def test_king_opening_seed_separates_player_levels(self):
        levels = {letter: value for letter,value in
                  zip("ABCDEFGHIJKL",[2.4,4.9,1.9,3.5,4.3,2.2,3.1,1.7,4.0,2.6,1.2,1.4])}
        start = king_rotating([], levels)
        self.assertEqual([(m["a"],m["b"]) for m in start],
                         [(["B","D"],["E","I"]), (["G","F"],["J","A"]), (["C","K"],["H","L"])])

    def test_king_rotating_groups_move_then_split(self):
        first = [scored(["A","B"],["C","D"],9,12),
                 scored(["E","F"],["G","H"],12,9),
                 scored(["I","J"],["K","L"],12,9)]
        ratings = {x:2 for m in first for x in m["a"]+m["b"]}
        result = king_rotating([dict(matches=first)],ratings)
        self.assertEqual([set(m["a"]+m["b"]) for m in result],
                         [set("CDEF"),set("ABIJ"),set("GHKL")])
        self.assertFalse(teams_of(first) & teams_of(result))

    def test_king_rotating_generates_first_and_second_round_in_admin(self):
        t=self.t; e=self.event("Король корта")
        t.repeat_click(f"lr_open:{e}:1")
        t.repeat_click(t.repeat_buttons()["Предложить пары"])
        t.repeat_click(t.repeat_buttons()["Корт 1: счёт"])
        t.repeat_text("12:9")
        t.repeat_click(t.repeat_buttons()["Проверить раунд"])
        t.repeat_click(t.repeat_buttons()["Сохранить и дальше"])
        t.repeat_click(t.repeat_buttons()["Предложить пары"])
        second=self.s.session(999)["matches"]
        self.assertFalse(teams_of(self.s.live_rounds(e)["rounds"][0]["matches"]) & teams_of(second))
        self.s.live_save_round(999,e,2,[dict(second[0],score_a=1,score_b=0)],1)
        self.s.live_finalize(999,e,2)
        self.assertEqual(min(self.s.results(e).values()),1)

    def test_legacy_king_with_saved_round_keeps_fixed_format_and_scores(self):
        e=self.event("Король корта")
        m=scored(["p:1","p:2"],["p:3","p:4"],12,9)
        self.s.live_save_round(999,e,1,[m],0)
        with self.s.db() as c:
            c.execute("DELETE FROM settings WHERE key='king_modes_v1'")
        self.s.init_live_rounds()
        self.assertEqual(self.s.event(e)["format"],KING_FIXED_LABEL)
        self.assertEqual(self.s.live_rounds(e)["rounds"][0]["matches"],[m])
        new_e=self.event("Король корта")
        self.s.live_save_round(999,new_e,1,[m],0)
        self.s.init_live_rounds()
        self.assertEqual(self.s.event(new_e)["format"],"Король корта")

    def test_match_accepts_set_result_not_rally_score(self):
        e=self.event("Матчи")
        m=scored(["p:1","p:2"],["p:3","p:4"])
        with self.assertRaisesRegex(RuleError,"по сетам"):
            self.s.live_save_round(999,e,1,[m],0)
        self.s.live_save_round(999,e,1,[dict(m,score_a=1,score_b=2)],0)
        self.s.live_finalize(999,e,1)
        self.assertEqual(self.s.results(e),{1:3,2:3,3:1,4:1})
