import hashlib
import hmac
import json
import tempfile
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode

from miniapp_backend import MiniApp, menu_url, sync_menu, telegram_user, tournament_phase
from core import Store
from types import SimpleNamespace

NOW = 1800000000
TOKEN = "999:fake-token-used-only-in-unit-tests"


def signed(uid=17, stamp=NOW):
    fields = {"auth_date": str(stamp), "query_id": "dummy", "signature": "signed-by-test",
              "user": json.dumps({"id": uid, "first_name": "Лео", "username": "private_handle"})}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items())).encode()
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(key, check, hashlib.sha256).hexdigest()})


class FakeRequest:
    def __init__(self, path, auth=None):
        self.path = path
        self.headers = Message()
        if auth:
            self.headers["Authorization"] = auth
        self.wfile = BytesIO()
        self.out = {}
        self.status = None

    def send_response(self, code):
        self.status = code

    def send_error(self, code):
        self.status = code

    def send_header(self, name, val):
        self.out[name] = val

    def end_headers(self):
        pass


class FakeApi:
    def __init__(self):
        self.member = {"status": "member"}
        self.button = {"type": "commands"}
        self.calls = []

    def call(self, method, **kw):
        self.calls.append((method, kw))
        if method == "getChatMember":
            return self.member
        if method == "getChatMenuButton":
            return self.button
        if method == "setChatMenuButton":
            self.button = kw["menu_button"]
            return True
        raise AssertionError(method)


class MiniAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = FakeApi()
        self.reads = 0

        def players():
            self.reads += 1
            return [
                {"id": 17, "nickname": "Leo", "display": "Full name", "rank": None, "verified": False,
                 "rating": 3.25, "level": "C", "username": "privatehandle", "paid": False},
                {"id": 31, "display": "Guest Two", "rank": 1, "verified": True,
                 "rating": 4.25, "level": "B", "username": "never", "paid": True},
                {"id": 3891002, "display": "3891002", "rank": 2, "verified": False,
                 "rating": 4.0, "level": "B-"},
            ]

        def events():
            rows = [("published", 100), ("draft", None), ("published", None), ("trash", 101),
                    ("closed", 102), ("completed", 103), ("cancelled", 104)]
            return [dict(id=i, status=status, roster_msg=post, format="Mexicano", start=NOW + 60 + i,
                         capacity=12, court="Casa", payment_url="private payment", price=60)
                    for i, (status, post) in enumerate(rows)]

        refs = {17:"P-517ABCD0",31:"P-9AB5000A",3891002:"P-C834AC01"}
        store = SimpleNamespace(admin_player_roster=players, events=events, chat_language=lambda _: "en",
                                tournament_lifecycles=lambda: {}, current_podium=lambda: {31:2}, miniapp_calendar_metadata=lambda viewer: (refs, {5} if viewer==17 else set(), {4}))
        app = SimpleNamespace(s=store, api=self.api, admins={17}, group_id=lambda: -1234)
        self.backend = MiniApp(app, TOKEN, ["Americano", "Mexicano"], self.tmp.name, lambda: NOW)

    def get(self, auth=None, path="/miniapp/api/bootstrap", head=False):
        req = FakeRequest(path, auth)
        handled = self.backend.handle(req, head)
        return handled, req

    def test_auth_rejects_missing_unsigned_duplicate_stale_future_and_nonint(self):
        self.assertEqual(telegram_user(signed(), TOKEN, NOW), 17)
        rejects = ["", signed().replace("query_id=dummy", "query_id=modified"), signed(stamp=NOW-7201),
                   signed(stamp=NOW+31), signed(uid="17"), signed() + "&auth_date=1800000000",
                   signed().replace("dummy", "%"), signed().replace("dummy", "%0A")]
        for init_data in rejects:
            with self.subTest(init_data=init_data[:25]):
                self.assertIsNone(telegram_user(init_data, TOKEN, NOW))
                handled, r = self.get("tma " + init_data)
                self.assertTrue(handled)
                self.assertEqual(r.status, 401)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.reads, 0)

    def test_membership_checks_bound_group_before_loading_private_rows(self):
        for member in ({"status": "left"}, {"status": "kicked"}, {"status": "restricted"}, None):
            self.api.member = member
            _, r = self.get("tma " + signed())
            self.assertEqual(r.status, 403)
        self.assertEqual(self.reads, 0)
        self.assertTrue(all(call == ("getChatMember", {"chat_id": -1234, "user_id": 17})
                            for call in self.api.calls))
        self.api.member = {"status": "restricted", "is_member": True}
        self.assertEqual(self.get("tma " + signed())[1].status, 200)

    def test_payload_is_minimal_ranked_and_public(self):
        _, r = self.get("tma " + signed())
        self.assertEqual(r.status, 200)
        self.assertEqual(r.out["Cache-Control"], "no-store")
        body = json.loads(r.wfile.getvalue())
        self.assertEqual(body["viewer"], {"admin": True, "language": "en"})
        self.assertEqual(body["formats"], ["Americano", "Mexicano"])
        self.assertEqual([p["rank"] for p in body["players"]], [1, 2, None])
        self.assertEqual([p["name"] for p in body["players"]], ["Guest Two", "Игрок", "Leo"])
        self.assertEqual([p["podium"] for p in body["players"]], [2, None, None])
        for player in body["players"]:
            self.assertEqual(set(player), {"name", "level", "rating", "rank", "verified", "code", "podium"})
            self.assertRegex(player["code"], r"^P-[A-F0-9]{8}$")
        self.assertEqual([e["status"] for e in body["tournaments"]], ["published", "closed", "completed"])
        for event in body["tournaments"]:
            self.assertEqual(set(event), {"id", "title", "format", "start", "location", "status", "capacity",
                                          "scoreboard", "code", "phase", "played"})
            self.assertIsInstance(event["start"], int)
        self.assertEqual([e["code"] for e in body["tournaments"]], ["T-00000","T-00004","T-00005"])
        self.assertEqual([e["phase"] for e in body["tournaments"]], ["scheduled","live","completed"])
        self.assertEqual([e["played"] for e in body["tournaments"]], [False,False,True])
        _, visitor = self.get("tma " + signed(uid=31))
        visitor_body = json.loads(visitor.wfile.getvalue())
        self.assertFalse(visitor_body["viewer"]["admin"])
        self.assertFalse(any(e["played"] for e in visitor_body["tournaments"]))

    def test_calendar_phase_follows_play_not_registration(self):
        event = {"status":"closed","start":NOW+60,"duration":90}
        self.assertEqual(tournament_phase(event,NOW,False),"scheduled")
        self.assertEqual(tournament_phase(event,NOW,True),"live")
        self.assertEqual(tournament_phase(event,NOW+3600,False),"scheduled")
        self.assertEqual(tournament_phase(event,NOW+5600,False),"pending")
        self.assertEqual(tournament_phase(event,NOW+5600,True),"live")
        self.assertEqual(tournament_phase(event,NOW+8000,True),"live")
        self.assertEqual(tournament_phase({**event,"status":"completed"},NOW+8000,True),"completed")

    def test_assets_exact_and_api_has_no_query_or_head_payload(self):
        asset_root = Path(self.tmp.name)
        self.assertFalse(self.backend.assets_ready())
        for name in ("index.html", "app.js", "style.css", "calculator.css", "calculator.js"):
            (asset_root / name).write_text("sample " + name)
        self.assertTrue(self.backend.assets_ready())
        handled, req = self.get(path="/miniapp/")
        self.assertTrue(handled)
        self.assertEqual(req.status, 200)
        self.assertIn("https://telegram.org", req.out["Content-Security-Policy"])
        self.assertEqual(req.wfile.getvalue(), b"sample index.html")
        for path in ("/health", "/miniapp/secret", "/miniapp/%2E%2E/bot.py", "/miniapp/../bot.py"):
            self.assertFalse(self.get(path=path)[0])
        _, req = self.get("tma " + signed(), path="/miniapp/api/bootstrap?auth=not-allowed")
        self.assertEqual(req.status, 400)
        _, req = self.get("tma " + signed(), head=True)
        self.assertEqual(req.status, 200)
        self.assertEqual(req.wfile.getvalue(), b"")

    def test_menu_sets_default_and_preserves_existing_webapp(self):
        url = "https://test.onrender.com/miniapp/"
        self.assertEqual(menu_url("", "https://test.onrender.com"), url)
        self.assertEqual(menu_url(url, "https://fallback.onrender.com"), url)
        for invalid in ("http://test.example", "https://user@test.example", url+"?secret=1",
                        "https://test.example:81/miniapp", "https://test.example/elsewhere"):
            self.assertIsNone(menu_url(invalid, ""))
        self.assertEqual(sync_menu(self.api, url), "verified")
        self.assertEqual([x[0] for x in self.api.calls],
                         ["getChatMenuButton", "setChatMenuButton", "getChatMenuButton"])
        self.assertEqual(sync_menu(self.api, url), "verified")
        self.assertEqual(sync_menu(self.api, "https://other.onrender.com/miniapp/"), "preserved")
        self.assertEqual([x[0] for x in self.api.calls].count("setChatMenuButton"), 1)


class MiniAppScoreTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s=Store(Path(tmp.name)/"app.sqlite3",lambda:NOW)
        self.group_api=FakeApi()
        self.app=SimpleNamespace(s=self.s,api=self.group_api,admins={17},group_id=lambda:-1234)
        self.mini=MiniApp(self.app,TOKEN,["Mexicano"],now=lambda:NOW)
        self.event=self.s.save_event(17,dict(court="Casa",photo="fake",format="Mexicano",
                                     start=NOW+3600,close_at=NOW+3000,duration=90,
                                     capacity=12,location="https://example.com",price=0,currency="AED",
                                     included="Water",levels=["C"]))
        self.s.publish(17,self.event)
        with self.s.db() as c:
            c.execute("UPDATE events SET roster_msg=99 WHERE id=?",(self.event,))
        for uid in (12345601,12345602,12345603,12345604,12345605,12345606,12345607,12345608):
            self.s.touch_user(dict(id=uid,first_name="Member "+str(uid%100)),True)
            self.s.register(uid,"","C")
        for uid in (12345601,12345602,12345603,12345604,12345605):
            self.s.join(self.event,uid,"go")
        self.s.join(self.event,12345607,"queue")

    def hit(self,uid=17,body=None):
        r=FakeRequest(f"/miniapp/api/tournaments/{self.event}/scores","tma "+signed(uid=uid))
        if body is not None:
            raw=json.dumps(body).encode()
            r.rfile=BytesIO(raw)
            r.headers["Content-Length"]=str(len(raw))
            r.headers["Content-Type"]="application/json"
        self.assertTrue(self.mini.handle(r,write=body is not None))
        return r.status,json.loads(r.wfile.getvalue())

    def view(self):
        status,body=self.hit()
        self.assertEqual(status,200)
        return body

    def suggest(self,view,target,variant=0):
        edit=view["edit"]
        status,body=self.hit(body=dict(action="suggest",revision=edit["revision"],roster=edit["roster"],
                                      round=target,variant=variant))
        self.assertEqual(status,200,body)
        return body

    def submit(self,view,action,**extra):
        edit=view["edit"]
        return self.hit(body=dict(action=action,revision=edit["revision"],roster=edit["roster"],**extra))

    def test_calendar_display_uses_same_codes_and_only_marks_recorded_participation(self):
        def bootstrap(uid):
            r=FakeRequest("/miniapp/api/bootstrap","tma "+signed(uid=uid))
            self.assertTrue(self.mini.handle(r))
            self.assertEqual(r.status,200)
            data=json.loads(r.wfile.getvalue())
            self.assertNotIn("1234560",r.wfile.getvalue().decode())
            return data
        baseline=bootstrap(12345601)
        self.assertFalse(baseline["tournaments"][0]["played"])
        self.assertEqual(baseline["tournaments"][0]["phase"],"scheduled")
        original_ref=self.s.player_ref(12345601)
        self.assertEqual(self.s.player_by_ref(original_ref),12345601)
        self.assertIn(original_ref,[p["code"] for p in baseline["players"]])
        v=self.view()
        draft=self.suggest(v,1)
        values=[dict(x,score_a=13,score_b=8) for x in draft["matches"]]
        self.assertEqual(self.submit(v,"save",round=1,matches=values)[0],200)
        refs={ref for rd in self.s.live_rounds(self.event)["rounds"] for m in rd["matches"] for ref in m["a"]+m["b"]}
        for uid in (12345601,12345602,12345603,12345604,12345605,12345607):
            updated=bootstrap(uid)["tournaments"][0]
            self.assertEqual(updated["played"],f"p:{uid}" in refs)
            self.assertEqual(updated["phase"],"live")
        self.assertEqual(self.s.player_ref(12345601),original_ref)

    def test_actual_start_can_overrun_and_end_keeps_results_pending(self):
        self.s.setting("result_admins", [17])
        baseline=self.view()
        self.assertEqual(baseline["phase"],"scheduled")
        status,started=self.submit(baseline,"start")
        self.assertEqual(status,200,started)
        self.assertEqual(started["phase"],"live")
        self.assertEqual(self.s.event(self.event)["status"],"closed")
        self.s.clock=lambda: NOW+36000
        self.s.tick()
        self.assertEqual(self.view()["phase"],"live")
        self.assertTrue(self.view()["edit"]["can_add"])
        proposal=self.suggest(started,1)
        values=[dict(m,score_a=12,score_b=9) for m in proposal["matches"]]
        status,saved=self.submit(started,"save",round=1,matches=values)
        self.assertEqual(status,200,saved)
        status,ended=self.submit(saved,"end")
        self.assertEqual(status,200,ended)
        self.assertEqual(ended["phase"],"pending")
        self.assertFalse(ended["edit"]["can_add"])
        self.assertEqual(self.submit(ended,"save",round=2,matches=values)[0],409)
        self.assertEqual(self.submit(ended,"save",round=1,matches=values)[0],200)
        self.assertEqual(self.s.results(self.event),{})
        self.assertEqual(self.s.tournaments_played(12345601),0)
        self.s.tick()
        requests=[n for n in self.s.due_notifications() if n["kind"]=="results_request"]
        self.assertEqual(len(requests),1)
        self.assertIn(f"lr_hub:{self.event}",requests[0]["keyboard"])

    def test_live_http_path_admin_edit_member_reads_and_no_private_identifiers(self):
        original=self.view()
        self.assertEqual(original["confirmed"],5)
        self.assertEqual(original["rounds"],[])
        first=self.suggest(original,1)
        self.assertEqual(len(first["matches"]),1)
        self.assertEqual(len(first["bench"]),1)
        variant=self.suggest(original,1,1)
        self.assertNotEqual(first["matches"],variant["matches"])
        self.assertEqual(self.s.live_rounds(self.event)["rounds"],[])
        values=[dict(m,score_a=12,score_b=9) for m in first["matches"]]
        proposal=dict(action="save",revision=original["edit"]["revision"],roster=original["edit"]["roster"],
                      round=1,matches=values)
        self.assertEqual(self.hit(12345607,proposal)[0],403)
        self.assertEqual(self.s.live_rounds(self.event)["rounds"],[])
        self.assertEqual(self.hit(body=proposal)[0],200)
        self.assertEqual(self.s.live_rounds(self.event)["rounds"][0]["matches"][0]["score_a"],12)
        status, member=self.hit(12345601)
        self.assertEqual(status,200)
        self.assertNotIn("edit",member)
        self.assertEqual(member["rounds"][0]["matches"][0]["score_b"],9)
        self.assertNotIn("1234560",json.dumps(member))
        self.assertNotIn("1234560",json.dumps(self.view()))
        self.assertEqual(self.hit(body=proposal)[0],409)
        latest=self.view()
        values=[dict(m,score_a=10,score_b=11) for m in latest["edit"]["rounds"][0]["matches"]]
        self.assertEqual(self.submit(latest,"save",round=1,matches=values)[0],200)
        self.assertEqual(self.s.live_rounds(self.event)["rounds"][0]["matches"][0]["score_a"],10)
        self.group_api.member={"status":"left"}
        self.assertEqual(self.hit(12345601)[0],403)
        self.assertEqual(self.hit(17,proposal)[0],403)

    def test_provisional_draw_reacts_to_signup_without_saving_or_exposing_edit_tokens(self):
        member = 12345601
        initial = self.hit(member)[1]
        self.assertNotIn("edit", initial)
        self.assertEqual(initial["preview"]["round"], 1)
        self.assertEqual(len(initial["preview"]["matches"]), 1)
        self.assertEqual(len(initial["preview"]["bench"]), 1)
        self.assertNotIn("1234560", json.dumps(initial["preview"]))
        for uid in (12345606,12345607,12345608):
            self.s.join(self.event,uid,"go")
        self.assertEqual(len(self.hit(member)[1]["preview"]["matches"]), 2)
        self.s.join(self.event,12345608,"no")
        current = self.hit(member)[1]
        self.assertEqual(len(current["preview"]["matches"]), 1)
        self.assertEqual(len(current["preview"]["bench"]), 3)
        self.assertFalse(self.s.live_rounds(self.event)["rounds"])

    def test_confirmed_roster_changes_before_close_and_stale_draw_cannot_write(self):
        original=self.view()
        related=self.suggest(original,1)
        for uid in (12345606,12345607,12345608):
            self.s.join(self.event,uid,"go")
        stored_scores=[dict(m,score_a=13,score_b=8) for m in related["matches"]]
        self.assertEqual(self.submit(original,"save",round=1,matches=stored_scores)[0],409)
        latest=self.view()
        planned=self.suggest(latest,1)
        self.assertEqual(len(planned["matches"]),2)
        self.assertFalse(planned["bench"])
        rescored=[dict(m,score_a=13,score_b=8) for m in planned["matches"]]
        self.assertEqual(self.submit(latest,"save",round=1,matches=rescored)[0],200)
        second=self.view()
        suggest2=self.suggest(second,2)
        variant2=self.suggest(second,2,1)
        self.assertNotEqual(suggest2["matches"],variant2["matches"])
        fake=[dict(m,score_a=10,score_b=11) for m in suggest2["matches"]]
        fake[1]["a"]=fake[0]["a"]
        self.assertEqual(self.submit(second,"save",round=2,matches=fake)[0],409)
        self.assertEqual(len(self.s.live_rounds(self.event)["rounds"]),1)

    def test_cancelled_tournament_does_not_expose_rounds(self):
        with self.s.db() as c:
            c.execute("UPDATE events SET status='cancelled' WHERE id=?",(self.event,))
        self.assertEqual(self.hit()[0],404)
        self.assertEqual(self.hit(12345601)[0],404)

    def test_finalized_round_correction_uses_same_rating_ledger_and_no_extra_game(self):
        for target in range(1,6):
            board=self.view()
            proposed=self.suggest(board,target)
            scores=[dict(m,score_a=12,score_b=9) for m in proposed["matches"]]
            status,body=self.submit(board,"save",round=target,matches=scores)
            self.assertEqual(status,200,body)
        before_final=self.view()
        self.assertTrue(before_final["edit"]["can_finalize"])
        status,done=self.submit(before_final,"finalize")
        self.assertEqual(status,200,done)
        self.assertTrue(done["finalized"])
        self.assertFalse(done["edit"]["can_add"])
        self.assertTrue(self.s.results(self.event))
        participants=set(self.s.results(self.event))
        ratings_count={uid:self.s.rating_profile(uid)["rated_events"] for uid in participants}
        scores=[dict(m,score_a=8,score_b=13) for m in done["edit"]["rounds"][0]["matches"]]
        status,after_edit=self.submit(done,"save",round=1,matches=scores)
        self.assertEqual(status,200,after_edit)
        self.assertTrue(after_edit["dirty"])
        status,recalculated=self.submit(after_edit,"finalize")
        self.assertEqual(status,200,recalculated)
        self.assertFalse(recalculated["dirty"])
        self.assertEqual(set(self.s.results(self.event)),participants)
        self.assertEqual({uid:self.s.rating_profile(uid)["rated_events"] for uid in participants},ratings_count)
