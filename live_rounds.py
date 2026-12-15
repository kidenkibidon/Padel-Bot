"""Draft rounds and event-scoped guests. A draft never modifies the rating ledger."""
import json
import math
from scoring import point_places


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

    def _live_event(self, c, eid):
        from core import RuleError
        event = self._event(c, eid)
        if not any(k in (event.get("format") or "").casefold() for k in ("americano","mexicano","американо","мексикано")):
            raise RuleError("Запись раундов доступна для Americano / Mexicano.")
        if event["status"] not in ("published", "closed", "completed"):
            raise RuleError("Для этого турнира нельзя вести раунды.")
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
        return dict(revision=revision,finalized_revision=finalized,finalized=finalized is not None,
                    dirty=revision != finalized,guests=guests,rounds=rounds,points=points,games=games,places=point_places(points),participant_count=len(points))

    def live_rounds(self, eid):
        with self.db() as c:
            self._live_event(c,eid)
            return self._live_data(c,eid)

    def _live_edit(self, c, eid, expected_revision):
        from core import RuleError
        self._live_event(c,eid)
        data = self._live_data(c,eid)
        if expected_revision != data["revision"]:
            raise RuleError("Раунды уже обновил другой администратор. Откройте их заново.")
        if not data["finalized"] and c.execute("SELECT 1 FROM event_results WHERE event_id=? LIMIT 1", (eid,)).fetchone():
            raise RuleError("Итоги уже сохранены другим способом. Раунды не изменены.")
        return data

    def _live_bump(self,c,eid,data):
        revision = data["revision"]+1
        c.execute("""INSERT INTO live_round_state VALUES(?,?,NULL)
          ON CONFLICT(event_id) DO UPDATE SET revision=excluded.revision""",(eid,revision))
        return revision

    def live_guest(self, actor, eid, name, rating, expected_revision):
        from core import RuleError
        name = " ".join(name.split()) if isinstance(name,str) else ""
        if not 1 <= len(name) <= 60 or type(rating) not in (float,int) or not 0 <= rating <= 7 or not math.isfinite(rating):
            raise RuleError("Введите имя (до 60 символов) и рейтинг от 0 до 7.")
        with self.db() as c:
            data = self._live_edit(c,eid,expected_revision)
            old = c.execute("SELECT id,rating FROM live_round_guests WHERE event_id=? AND name_key=?",(eid,name.casefold())).fetchone()
            if old:
                if old[1] != rating:
                    raise RuleError("Гость уже добавлен с другим рейтингом. Выберите его из списка.")
                return f"g:{old[0]}"
            cur = c.execute("INSERT INTO live_round_guests(event_id,name,name_key,rating) VALUES(?,?,?,?)",
                            (eid,name,name.casefold(),rating))
            guest = cur.lastrowid
            self._live_bump(c,eid,data)
            self.audit(c,actor,"live_guest_added",[eid,guest])
            return f"g:{guest}"

    def _live_confirmed(self,c,eid):
        return {r[0] for r in c.execute("SELECT user_id FROM entries WHERE event_id=? AND status='confirmed'",(eid,))}

    @staticmethod
    def _live_validate_matches(matches, allowed):
        from core import RuleError
        if not isinstance(matches,list) or not 1 <= len(matches) <= 6:
            raise RuleError("В раунде нужен хотя бы один матч; максимум шесть кортов.")
        seen = set()
        normalized = []
        for match in matches:
            if not isinstance(match,dict):
                raise RuleError("Укажите состав и счёт каждого матча.")
            a,b,x,y = (match.get(key) for key in ("a","b","score_a","score_b"))
            if not isinstance(a,list) or not isinstance(b,list) or len(a)!=2 or len(b)!=2:
                raise RuleError("На каждой стороне нужны два игрока.")
            for ref in a+b:
                if not isinstance(ref,str) or ref not in allowed or ref in seen:
                    raise RuleError("Игрок должен быть в составе и может сыграть только на одном корте за раунд.")
                seen.add(ref)
            if type(x) is not int or type(y) is not int or not 0 <= min(x,y) <= max(x,y) <= 999 or x+y == 0:
                raise RuleError("Введите действительный счёт матча.")
            normalized.append(dict(a=a,b=b,score_a=x,score_b=y))
        return normalized

    def live_save_round(self,actor,eid,round_no,matches,expected_revision):
        from core import RuleError
        with self.db() as c:
            data = self._live_edit(c,eid,expected_revision)
            if type(round_no) is not int or not 1 <= round_no <= min(60,len(data["rounds"])+1):
                raise RuleError("Сохраняйте раунды по порядку; максимум 60.")
            allowed = {f"p:{uid}" for uid in self._live_confirmed(c,eid)} | {f"g:{row['id']}" for row in data["guests"]}
            if round_no <= len(data["rounds"]):
                for saved in data["rounds"][round_no-1]["matches"]:
                    allowed.update(saved["a"] + saved["b"])
            normalized = self._live_validate_matches(matches,allowed)
            c.execute("""INSERT INTO live_tournament_rounds VALUES(?,?,?)
              ON CONFLICT(event_id,round_no) DO UPDATE SET matches=excluded.matches""",(eid,round_no,json.dumps(normalized)))
            self.audit(c,actor,"live_round_saved",[eid,round_no])
            return self._live_bump(c,eid,data)

    def live_finalize(self,actor,eid,expected_revision):
        from core import RuleError
        with self.db() as c:
            data = self._live_edit(c,eid,expected_revision)
            if len(data["rounds"]) < 5:
                raise RuleError("Сначала сохраните пять сыгранных раундов.")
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
                raise RuleError("Нужен хотя бы один зарегистрированный участник, который действительно играл.")
            previous = {r[0]:r[1] for r in c.execute("SELECT user_id,place FROM event_results WHERE event_id=?", (eid,))}
            c.execute("UPDATE live_round_state SET finalized_revision=? WHERE event_id=?", (data["revision"],eid))
            used_guests = {r:guests[r] for r in data["points"] if r in guests}
            self.save_results(actor,eid,places,current,previous,_live=dict(
                mode="rounds",rows=rows,guests=used_guests,participant_count=data["participant_count"]),_db=c)
            return self._live_data(c,eid)
