"""Draft rounds and event-scoped guests. A draft never modifies the rating ledger."""
from i18n import tr, trf
import json
import math
from scoring import point_places
from format_rounds import (KING_FIXED_LABEL, KING_FORMATS, americano, encounter, fixed_pairs,
                           format_kind, king_next, king_places, king_rotating, minimum_rounds, teams_of)


class LiveRounds:
    def init_live_rounds(self):
        with self.db() as c:
            c.executescript("""
              CREATE TABLE IF NOT EXISTS live_round_state(
                event_id INTEGER PRIMARY KEY REFERENCES events(id), revision INTEGER NOT NULL,
                finalized_revision INTEGER);
              CREATE TABLE IF NOT EXISTS live_round_guests(
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL REFERENCES events(id),
                name TEXT NOT NULL, name_key TEXT NOT NULL, rating REAL NOT NULL,
                UNIQUE(event_id,name_key));
              CREATE TABLE IF NOT EXISTS live_tournament_rounds(
                event_id INTEGER NOT NULL REFERENCES events(id), round_no INTEGER NOT NULL, matches TEXT NOT NULL,
                PRIMARY KEY(event_id,round_no));
            """)
            columns = {r[1] for r in c.execute("PRAGMA table_info(live_round_guests)")}
            if "signed_up" not in columns:
                c.execute("ALTER TABLE live_round_guests ADD COLUMN signed_up INTEGER NOT NULL DEFAULT 0")
            # The only King mode in the previous release used fixed teams. Keep
            # that rule (and the exact scored rounds) for already played events.
            if c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('king_modes_v1','true')").rowcount:
                for row in c.execute("""SELECT DISTINCT e.id,e.data FROM events e
                  JOIN live_tournament_rounds r ON e.id=r.event_id""").fetchall():
                    data = json.loads(row[1])
                    if format_kind(data) == "king":
                        data["format"] = KING_FIXED_LABEL
                        c.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data),row[0]))

    @staticmethod
    def _guest_count(c, eid):
        return c.execute("SELECT count(*) FROM live_round_guests WHERE event_id=? AND signed_up=1", (eid,)).fetchone()[0]

    def signup_guests(self, eid):
        with self.db() as c:
            return [dict(r) for r in c.execute(
                "SELECT id,name FROM live_round_guests WHERE event_id=? AND signed_up=1 ORDER BY id", (eid,))]

    def signup_guest(self, actor, eid, name, rating):
        from core import RuleError
        name = " ".join(name.split()) if isinstance(name,str) else ""
        if (not 1 <= len(name) <= 60 or type(rating) not in (int,float)
                or not math.isfinite(rating) or not 0 <= rating <= 7):
            raise RuleError(tr('Введите имя (до 60 символов) и рейтинг от 0 до 7.'))
        with self.db() as c:
            event = self._event(c, eid)
            if event["status"] not in ("draft", "published", "closed"):
                raise RuleError(tr('Гостя можно добавить в черновик, открытый или закрытый турнир.'))
            old = c.execute("SELECT id,rating,signed_up FROM live_round_guests WHERE event_id=? AND name_key=?",
                            (eid, name.casefold())).fetchone()
            if old and old["rating"] != rating:
                raise RuleError(tr('Гость с таким именем уже есть с другим рейтингом.'))
            if old and old["signed_up"]:
                return
            self._fill(c,eid)
            count = c.execute("SELECT count(*) FROM entries WHERE event_id=? AND status IN ('confirmed','offered','pending_payment')", (eid,)).fetchone()[0]
            count += c.execute("SELECT COUNT(*) FROM vacancy_reservations WHERE event_id=?",(eid,)).fetchone()[0]
            if count + self._guest_count(c, eid) >= event["capacity"]:
                raise RuleError(tr('Нет свободных мест. Проверьте лимит турнира.'))
            c.execute("""INSERT INTO live_round_guests(event_id,name,name_key,rating,signed_up) VALUES(?,?,?,?,1)
                      ON CONFLICT(event_id,name_key) DO UPDATE SET signed_up=1""", (eid,name,name.casefold(),rating))
            self._live_bump(c, eid, self._live_data(c, eid))
            c.execute("UPDATE events SET dirty=1 WHERE id=?", (eid,))
            self.audit(c,actor,"signup_guest",eid)

    def remove_signup_guest(self, actor, eid, gid):
        from core import RuleError
        with self.db() as c:
            e = self._event(c, eid)
            if e["status"] not in ("draft", "published", "closed"):
                raise RuleError(tr('Турнир уже завершён или отменён.'))
            data = self._live_data(c, eid)
            if f"g:{gid}" in data["games"]:
                raise RuleError(tr('У гостя уже есть сыгранный раунд. Сначала исправьте состав раунда.'))
            result = c.execute("DELETE FROM live_round_guests WHERE id=? AND event_id=? AND signed_up=1", (gid,eid))
            if not result.rowcount:
                raise RuleError(tr('Гость уже удалён.'))
            self._live_bump(c, eid, data)
            c.execute("UPDATE events SET dirty=1 WHERE id=?", (eid,))
            self.audit(c, actor, "remove_signup_guest", eid)
            self._fill(c, eid)

    def _live_event(self, c, eid):
        from core import RuleError
        event = self._event(c, eid)
        if not format_kind(event):
            raise RuleError(tr('Этот формат не поддерживает запись раундов.'))
        if event["status"] not in ("published", "closed", "completed"):
            raise RuleError(tr('Для этого турнира нельзя вести раунды.'))
        return event

    def _live_data(self, c, eid):
        state = c.execute("SELECT revision,finalized_revision FROM live_round_state WHERE event_id=?", (eid,)).fetchone()
        guests = [dict(r) for r in c.execute("SELECT id,name,rating FROM live_round_guests WHERE event_id=? ORDER BY id", (eid,))]
        rounds = [{"round_no":r[0], "matches":json.loads(r[1])} for r in c.execute(
            "SELECT round_no,matches FROM live_tournament_rounds WHERE event_id=? ORDER BY round_no", (eid,))]
        points, games = {}, {}
        for round_ in rounds:
            for match in round_["matches"]:
                for team, score in ((match["a"],match["score_a"]),(match["b"],match["score_b"])):
                    for player in team:
                        points[player] = points.get(player,0)+score
                        games[player] = games.get(player,0)+1
        revision = state[0] if state else 0
        finalized = state[1] if state else None
        kind = format_kind(self._event(c, eid))
        places = king_places(rounds[-1]["matches"]) if kind in KING_FORMATS and rounds else point_places(points)
        return dict(revision=revision,finalized_revision=finalized,finalized=finalized is not None,
                    dirty=revision != finalized,guests=guests,rounds=rounds,points=points,games=games,places=places,participant_count=len(points))

    def live_rounds(self, eid):
        with self.db() as c:
            self._live_event(c,eid)
            return self._live_data(c,eid)

    def _live_edit(self, c, eid, expected_revision):
        from core import RuleError
        self._live_event(c,eid)
        data = self._live_data(c,eid)
        if expected_revision != data["revision"]:
            raise RuleError(tr('Раунды уже обновил другой администратор. Откройте их заново.'))
        if not data["finalized"] and c.execute("SELECT 1 FROM event_results WHERE event_id=? LIMIT 1", (eid,)).fetchone():
            raise RuleError(tr('Итоги уже сохранены другим способом. Раунды не изменены.'))
        return data

    def _live_bump(self,c,eid,data):
        revision = data["revision"]+1
        c.execute("""INSERT INTO live_round_state VALUES(?,?,NULL)
          ON CONFLICT(event_id) DO UPDATE SET revision=excluded.revision""",(eid,revision))
        return revision

    @staticmethod
    def supports_live_lifecycle(event):
        return bool(format_kind(event))

    def live_lifecycle(self, c, eid):
        row = c.execute("SELECT value FROM settings WHERE key=?", (f"tournament_lifecycle:{eid}",)).fetchone()
        return json.loads(row[0]) if row else None

    def tournament_lifecycles(self):
        with self.db() as c:
            return {int(row[0].rsplit(":",1)[1]):json.loads(row[1]) for row in c.execute(
                "SELECT key,value FROM settings WHERE key GLOB 'tournament_lifecycle:[0-9]*'")}

    def live_transition(self, actor, eid, action, expected_revision):
        from core import RuleError
        with self.db() as c:
            data = self._live_edit(c, eid, expected_revision)
            event = self._event(c, eid)
            phase = self.live_lifecycle(c, eid)
            if event["status"] not in ("published", "closed") or not self.supports_live_lifecycle(event):
                raise RuleError(tr('Этот турнир уже завершён или недоступен.'))
            if action == "start" and not phase and not data["rounds"]:
                new_phase = "live"
            elif action == "end" and (phase == "live" or not phase and data["rounds"]):
                new_phase = "pending"
            else:
                raise RuleError(tr('Состояние турнира уже изменилось. Откройте его заново.'))
            c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                      (f"tournament_lifecycle:{eid}", json.dumps(new_phase)))
            self._live_bump(c,eid,data)
            if action == "start":
                c.execute("UPDATE events SET status='closed',dirty=1 WHERE id=?", (eid,))
                self._fill(c,eid)
                c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind='reminder' AND state='pending'", (eid,))
            else:
                self.request_results(c,eid)
            self.audit(c,actor,"tournament_"+action,[eid])

    def live_guest(self, actor, eid, name, rating, expected_revision):
        from core import RuleError
        name = " ".join(name.split()) if isinstance(name,str) else ""
        if not 1 <= len(name) <= 60 or type(rating) not in (float,int) or not 0 <= rating <= 7 or not math.isfinite(rating):
            raise RuleError(tr('Введите имя (до 60 символов) и рейтинг от 0 до 7.'))
        with self.db() as c:
            data = self._live_edit(c,eid,expected_revision)
            old = c.execute("SELECT id,rating FROM live_round_guests WHERE event_id=? AND name_key=?",(eid,name.casefold())).fetchone()
            if old:
                if old[1] != rating:
                    raise RuleError(tr('Гость уже добавлен с другим рейтингом. Выберите его из списка.'))
                return f"g:{old[0]}"
            cur = c.execute("INSERT INTO live_round_guests(event_id,name,name_key,rating) VALUES(?,?,?,?)",
                            (eid,name,name.casefold(),rating))
            guest = cur.lastrowid
            self._live_bump(c,eid,data)
            self.audit(c,actor,"live_guest_added",[eid,guest])
            return f"g:{guest}"

    def live_mexicano_proposal(self, eid, expected_revision, courts=None):
        from core import RuleError
        with self.db() as c:
            state = self._live_edit(c, eid, expected_revision)
            e = self._event(c, eid)
            fmt = (e.get("format") or "").strip().casefold()
            if fmt not in ("mexicano", "мексикано") or e["status"] not in ("published", "closed"):
                raise RuleError(tr('Автораспределение доступно для активного Mexicano.'))
            registered = self._live_confirmed(c, eid)
            guests = {f"g:{r[0]}":r[1] for r in c.execute(
                "SELECT id,rating FROM live_round_guests WHERE event_id=? AND signed_up=1", (eid,))}
        # Rated guest placeholders that were entered only for scoring are not auto-enrolled.
        ratings = {f"p:{uid}": self.rating_profile(uid)["rating"] for uid in sorted(registered)}
        ratings.update(guests)
        wanted = 4*courts if courts else len(ratings)
        if not 4 <= wanted <= 24 or wanted % 4 or len(ratings) != wanted:
            if courts:
                raise RuleError(trf('Для {0} кортов нужно {1} игроков в составе, сейчас {2}. Измените число кортов или распределите вручную.', format((courts), ''), format((wanted), ''), format((len(ratings)), '')))
            raise RuleError(trf('Сейчас {0} игроков. Для авто нужно от 4 до 24, по 4 на корт. Исправьте состав или распределите вручную.', format((len(ratings)), '')))
        wins, last = {}, {}
        for rd in state["rounds"]:
            for match in rd["matches"]:
                a,b=match["score_a"],match["score_b"]
                for refs,x,y in ((match["a"],a,b),(match["b"],b,a)):
                    for ref in refs:
                        wins[ref]=wins.get(ref,0)+int(x>y)
                        if rd["round_no"]==state["rounds"][-1]["round_no"]:
                            last[ref]=int(x>y)
        if state["rounds"]:
            ranked = sorted(ratings, key=lambda ref: (-state["points"].get(ref,0),
                            -wins.get(ref,0),-last.get(ref,0),-ratings[ref],ref))
        else:
            ranked = sorted(ratings,key=lambda ref:(-ratings[ref],ref))
        return [dict(a=[a,c],b=[b,d],score_a=None,score_b=None)
                for a,b,c,d in (ranked[i:i+4] for i in range(0,len(ranked),4))]

    def live_format_proposal(self, eid, expected_revision, courts=0):
        from core import RuleError
        with self.db() as c:
            state = self._live_edit(c, eid, expected_revision)
            e = self._event(c, eid)
            kind = format_kind(e)
            if kind not in ("americano", "fixed", *KING_FORMATS) or e["status"] not in ("published", "closed"):
                raise RuleError(tr('Автораспределение доступно только для активного турнира.'))
            registered = self._live_confirmed(c, eid)
            guests = {f"g:{r[0]}":r[1] for r in c.execute(
                "SELECT id,rating FROM live_round_guests WHERE event_id=? AND signed_up=1", (eid,))}
        ratings = {f"p:{uid}": self.rating_profile(uid)["rating"] for uid in registered}
        ratings.update(guests)
        count = len(ratings)
        if not 4 <= count <= 24 or count % 4 or courts and count != 4*courts:
            raise RuleError(tr('Для автораспределения нужно ровно по четыре записанных игрока на корт (4–24).'))
        if kind == "americano":
            return americano(ratings, state["rounds"], ratings)
        if kind == "king":
            if state["rounds"]:
                last = state["rounds"][-1]["matches"]
                previous = {ref for m in last for side in ("a","b") for ref in m[side]}
                if set(ratings) != previous:
                    raise RuleError(tr('Состав изменился после последнего раунда. Проверьте записи или распределите игроков вручную.'))
            return king_rotating(state["rounds"], ratings)
        if not state["rounds"]:
            raise RuleError(tr('Сначала назначьте пары вручную, введите счёт и сохраните первый раунд.'))
        first = state["rounds"][0]["matches"]
        if set(ratings) != {ref for m in first for side in ("a","b") for ref in m[side]}:
            raise RuleError(tr('Состав отличается от первого раунда. Проверьте записи или внесите сыгранный раунд вручную.'))
        matches = fixed_pairs(state["rounds"]) if kind == "fixed" else king_next(state["rounds"][-1]["matches"])
        if not matches:
            raise RuleError(tr('Нет нового раунда без повторных встреч. Завершите турнир или проверьте прошлые раунды.'))
        return matches

    def _live_confirmed(self,c,eid):
        return {r[0] for r in c.execute("SELECT user_id FROM entries WHERE event_id=? AND status='confirmed'",(eid,))}

    @staticmethod
    def _live_validate_matches(matches, allowed):
        from core import RuleError
        if not isinstance(matches,list) or not 1 <= len(matches) <= 6:
            raise RuleError(tr('В раунде нужен хотя бы один матч; максимум шесть кортов.'))
        seen = set()
        normalized = []
        for match in matches:
            if not isinstance(match,dict):
                raise RuleError(tr('Укажите состав и счёт каждого матча.'))
            a,b,x,y = (match.get(key) for key in ("a","b","score_a","score_b"))
            if not isinstance(a,list) or not isinstance(b,list) or len(a)!=2 or len(b)!=2:
                raise RuleError(tr('На каждой стороне нужны два игрока.'))
            for ref in a+b:
                if not isinstance(ref,str) or ref not in allowed or ref in seen:
                    raise RuleError(tr('Игрок должен быть в составе и может сыграть только на одном корте за раунд.'))
                seen.add(ref)
            if type(x) is not int or type(y) is not int or not 0 <= min(x,y) <= max(x,y) <= 999 or x+y == 0:
                raise RuleError(tr('Введите действительный счёт матча.'))
            normalized.append(dict(a=a,b=b,score_a=x,score_b=y))
        return normalized

    def live_save_round(self,actor,eid,round_no,matches,expected_revision,*,auto_roster=None,expected_confirmed=None):
        from core import RuleError
        with self.db() as c:
            data = self._live_edit(c,eid,expected_revision)
            if auto_roster is not None or expected_confirmed is not None:
                expected = {f"p:{uid}" for uid in self._live_confirmed(c,eid)}
                expected.update(f"g:{r[0]}" for r in c.execute(
                    "SELECT id FROM live_round_guests WHERE event_id=? AND signed_up=1",(eid,)))
                check = auto_roster if auto_roster is not None else expected_confirmed
                if (set(check) != expected or auto_roster is not None and
                        {ref for m in matches for ref in m["a"]+m["b"]} != expected):
                    raise RuleError(tr('Состав изменился. Откройте следующий раунд и распределите заново.'))
            if (expected_confirmed is not None and self._event(c,eid)["status"] == "completed"
                    and type(round_no) is int and round_no > len(data["rounds"])):
                raise RuleError(tr('Турнир уже завершён или отменён.'))
            if (self.live_lifecycle(c,eid) == "pending"
                    and type(round_no) is int and round_no > len(data["rounds"])):
                raise RuleError(tr('Игра завершена. Можно исправить сохранённый раунд, но не добавить новый.'))
            if type(round_no) is not int or not 1 <= round_no <= min(60,len(data["rounds"])+1):
                raise RuleError(tr('Сохраняйте раунды по порядку; максимум 60.'))
            allowed = {f"p:{uid}" for uid in self._live_confirmed(c,eid)} | {f"g:{row['id']}" for row in data["guests"]}
            if round_no <= len(data["rounds"]):
                for saved in data["rounds"][round_no-1]["matches"]:
                    allowed.update(saved["a"] + saved["b"])
            normalized = self._live_validate_matches(matches,allowed)
            kind = format_kind(self._event(c, eid))
            if kind == "match" and (round_no != 1 or len(normalized) != 1 or
                    sorted((normalized[0]["score_a"], normalized[0]["score_b"])) not in ([0,2], [1,2])):
                raise RuleError(tr('Для одиночного матча нужен один корт и итог по сетам: 2:0, 2:1, 0:2 или 1:2.'))
            if kind in KING_FORMATS and any(m["score_a"] == m["score_b"] for m in normalized):
                raise RuleError(tr('На каждом корте должен быть победитель. При равном счёте сыграйте решающее очко.'))
            if kind in ("fixed", "king_fixed"):
                other_rounds = [rd for rd in data["rounds"] if rd["round_no"] != round_no]
                for rd in other_rounds:
                    if teams_of(normalized) != teams_of(rd["matches"]):
                        raise RuleError(tr('Пары этого турнира закреплены. В следующих раундах меняются только соперники.'))
                    if kind == "fixed" and {encounter(m) for m in normalized} & {encounter(m) for m in rd["matches"]}:
                        raise RuleError(tr('Эти пары уже встречались. Для кругового турнира выберите другого соперника.'))
            c.execute("""INSERT INTO live_tournament_rounds VALUES(?,?,?)
              ON CONFLICT(event_id,round_no) DO UPDATE SET matches=excluded.matches""",(eid,round_no,json.dumps(normalized)))
            if self._event(c,eid)["status"] in ("published","closed") and not self.live_lifecycle(c,eid):
                c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (f"tournament_lifecycle:{eid}", json.dumps("live")))
                c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind='reminder' AND state='pending'", (eid,))
            if self._event(c,eid)["status"] == "published":
                c.execute("UPDATE events SET status='closed',dirty=1 WHERE id=?", (eid,))
                self._fill(c,eid)
            self.audit(c,actor,"live_round_saved",[eid,round_no])
            return self._live_bump(c,eid,data)

    def live_finalize(self,actor,eid,expected_revision):
        from core import RuleError
        with self.db() as c:
            data = self._live_edit(c,eid,expected_revision)
            minimum = minimum_rounds(self._event(c, eid))
            if len(data["rounds"]) < minimum:
                raise RuleError(trf('Для завершения нужно сыгранных раундов: минимум {0}.', format((minimum), '')))
            if data["finalized_revision"] == data["revision"]:
                return data
            current = self._live_confirmed(c,eid)
            guests = {f"g:{row['id']}":row["rating"] for row in data["guests"]}
            # A later withdrawal cannot invalidate a previously verified match.
            historical = {f"p:{r[0]}" for r in c.execute("SELECT user_id FROM entries WHERE event_id=?", (eid,))}
            allowed = historical | set(guests)
            rows = []
            for rd in data["rounds"]:
                for m in self._live_validate_matches(rd["matches"],allowed):
                    rows.append([*(int(ref[2:]) if ref.startswith("p:") else ref for ref in m["a"]+m["b"]),
                                 m["score_a"],m["score_b"]])
            places = {int(ref[2:]):place for ref,place in data["places"].items() if ref.startswith("p:")}
            if not places:
                raise RuleError(tr('Нужен хотя бы один зарегистрированный участник, который действительно играл.'))
            previous = {r[0]:r[1] for r in c.execute("SELECT user_id,place FROM event_results WHERE event_id=?", (eid,))}
            c.execute("UPDATE live_round_state SET finalized_revision=? WHERE event_id=?", (data["revision"],eid))
            used_guests = {r:guests[r] for r in data["points"] if r in guests}
            self.save_results(actor,eid,places,current,previous,_live=dict(
                mode="rounds",rows=rows,guests=used_guests,participant_count=data["participant_count"]),_db=c)
            return self._live_data(c,eid)
