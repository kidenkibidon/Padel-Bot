"""Private organiser roster actions. Database IDs and result history remain stable."""
from contextlib import nullcontext
from i18n import tr, trf
import secrets


class OrganizerOps:
    def init_ops(self):
        with self.db() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS player_refs(
                  user_id INTEGER PRIMARY KEY REFERENCES users(id), code TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS organizer_checks(
                  event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, actor INTEGER NOT NULL,
                  PRIMARY KEY(event_id,user_id),
                  FOREIGN KEY(event_id,user_id) REFERENCES entries(event_id,user_id));
                CREATE TRIGGER IF NOT EXISTS clear_organizer_check_on_departure
                  AFTER UPDATE OF status ON entries WHEN NEW.status != 'confirmed'
                  BEGIN DELETE FROM organizer_checks WHERE event_id=NEW.event_id AND user_id=NEW.user_id; END;
                CREATE TRIGGER IF NOT EXISTS clear_organizer_checks_on_cancellation
                  AFTER UPDATE OF status ON events WHEN NEW.status = 'cancelled'
                  BEGIN DELETE FROM organizer_checks WHERE event_id=NEW.id; END;
            """)

    def player_ref(self, uid):
        with self.db() as c:
            if not c.execute("SELECT 1 FROM users WHERE id=? AND level IS NOT NULL", (uid,)).fetchone():
                return None
            while True:
                row = c.execute("SELECT code FROM player_refs WHERE user_id=?", (uid,)).fetchone()
                if row:
                    return row[0]
                code = "P-" + secrets.token_hex(4).upper()
                c.execute("INSERT OR IGNORE INTO player_refs VALUES(?,?)", (uid, code))

    def miniapp_calendar_metadata(self, viewer):
        """Stable club references plus private participation evidence for this viewer."""
        with self.db() as c:
            refs = dict((r[0], r[1]) for r in c.execute("SELECT user_id,code FROM player_refs"))
            known = set(refs.values())
            missing = [r[0] for r in c.execute("""
                SELECT u.id FROM users u LEFT JOIN player_refs p ON p.user_id=u.id
                LEFT JOIN player_ratings r ON r.user_id=u.id
                WHERE p.user_id IS NULL AND (u.level IS NOT NULL OR COALESCE(r.rated_events,0)>0)
            """)]
            new = []
            for uid in missing:
                while True:
                    code = "P-" + secrets.token_hex(4).upper()
                    if code not in known:
                        break
                known.add(code)
                refs[uid] = code
                new.append((uid, code))
            if new:
                c.executemany("INSERT INTO player_refs(user_id,code) VALUES(?,?)", new)
            # A confirmed booking alone is not evidence of attendance. The round
            # payload uses JSON player refs with strict quotes, not substring IDs.
            played = {r[0] for r in c.execute("""
                SELECT event_id FROM event_results WHERE user_id=?
                UNION SELECT event_id FROM live_tournament_rounds
                    WHERE instr(matches, json_quote('p:' || ?)) > 0
            """, (viewer, viewer))}
            scored = {r[0] for r in c.execute("SELECT DISTINCT event_id FROM live_tournament_rounds")}
        return refs, played, scored

    def player_by_ref(self, code):
        with self.db() as c:
            row = c.execute("SELECT user_id FROM player_refs WHERE code=?", (code.strip().upper(),)).fetchone()
            return row[0] if row else None

    def organizer_checked(self, eid):
        with self.db() as c:
            return {r[0] for r in c.execute("SELECT user_id FROM organizer_checks WHERE event_id=?", (eid,))}

    def organizer_check(self, actor, eid, uid, checked, stamp):
        from core import RuleError
        with self.db() as c:
            e = self._event(c, eid)
            r = c.execute("SELECT status,joined_at FROM entries WHERE event_id=? AND user_id=?", (eid,uid)).fetchone()
            if e["status"] not in ("published", "closed", "completed") or not r or r["status"] != "confirmed" or r["joined_at"] != stamp:
                raise RuleError(tr('Состав изменился. Откройте игрока заново.'))
            old = c.execute("SELECT 1 FROM organizer_checks WHERE event_id=? AND user_id=?", (eid,uid)).fetchone()
            if bool(old) == bool(checked):
                return
            if checked:
                c.execute("INSERT INTO organizer_checks VALUES(?,?,?)", (eid,uid,actor))
            else:
                c.execute("DELETE FROM organizer_checks WHERE event_id=? AND user_id=?", (eid,uid))
            self.audit(c, actor, "organizer_check", [eid,uid,bool(checked)])

    def _roster_review(self, c, eid, uid, old_uid):
        from core import RuleError
        e = self._event(c, eid)
        if e["status"] not in ("published","closed","completed"):
            raise RuleError(tr('Состав можно изменить только у опубликованного, закрытого или завершённого турнира.'))
        if c.execute("SELECT 1 FROM event_results WHERE event_id=? LIMIT 1", (eid,)).fetchone():
            raise RuleError(tr('Результаты уже сохранены. Состав не изменён: нужна отдельная проверка исторической записи.'))
        u = c.execute("SELECT level,private_started FROM users WHERE id=?", (uid,)).fetchone()
        if not u or not u["level"] or not u["private_started"]:
            raise RuleError(tr('Игрок должен сначала зарегистрироваться в личном чате бота.'))
        def entry(target):
            return c.execute("SELECT * FROM entries WHERE event_id=? AND user_id=?", (eid,target)).fetchone()
        incoming = entry(uid)
        if self.strict_payment(e) and (not incoming or not incoming["paid"]):
            raise RuleError(tr('Сначала подтвердите отдельную оплату нового игрока.'))
        if incoming and incoming["status"] == "confirmed":
            raise RuleError(tr('Этот игрок уже в основном составе.'))
        outgoing = entry(old_uid) if old_uid is not None else None
        if old_uid is not None and (not outgoing or outgoing["status"] != "confirmed"):
            raise RuleError(tr('Заменяемого игрока уже нет в основном составе.'))
        count = c.execute("SELECT count(*) FROM entries WHERE event_id=? AND status IN ('confirmed','pending_payment') AND user_id!=?", (eid,uid)).fetchone()[0]
        count += self._guest_count(c, eid)
        count += c.execute("SELECT COUNT(*) FROM vacancy_reservations WHERE event_id=? AND user_id!=?",(eid,uid)).fetchone()[0]
        if count - int(outgoing is not None) >= e["capacity"]:
            raise RuleError(tr('Свободных мест нет. Откройте карточку игрока для замены.'))
        def snapshot(r):
            return [r[k] for k in ("status","joined_at","paid","paid_amount")] if r else None
        return [e["status"], e["revision"], count, snapshot(incoming), snapshot(outgoing)]

    def roster_preview(self, eid, uid, old_uid=None):
        with self.db() as c:
            return self._roster_review(c, eid, uid, old_uid)

    def roster_apply(self, actor, eid, uid, old_uid, expected, *, _db=None):
        from core import RuleError
        with (self.db() if _db is None else nullcontext(_db)) as c:
            actual = self._roster_review(c, eid, uid, old_uid)
            if actual != expected:
                raise RuleError(tr('Состав или оплата изменились. Откройте новый предпросмотр.'))
            if old_uid is not None:
                c.execute("UPDATE entries SET status='declined',ready_at=NULL,offer_until=NULL WHERE event_id=? AND user_id=?", (eid,old_uid))
            c.execute("""INSERT INTO entries(event_id,user_id,status,joined_at) VALUES(?,?,'confirmed',?)
                         ON CONFLICT(event_id,user_id) DO UPDATE SET status='confirmed',ready_at=NULL,
                         offer_until=NULL,joined_at=excluded.joined_at""", (eid,uid,self.clock()))
            c.execute("UPDATE events SET dirty=1 WHERE id=?", (eid,))
            self.audit(c, actor, "roster_backfill" if actual[0]=="completed" else "roster_change", [eid,old_uid,uid])
            self._fill(c,eid)

    def _withdraw_review(self, c, eid, uid):
        from core import RuleError
        event = self._event(c, eid)
        if event["status"] not in ("published", "closed"):
            raise RuleError(tr('Снять игрока можно только до завершения турнира.'))
        entry = c.execute("SELECT * FROM entries WHERE event_id=? AND user_id=?", (eid,uid)).fetchone()
        if not entry or entry["status"] != "confirmed":
            raise RuleError(tr('Игрок уже не в основном составе.'))
        if c.execute("SELECT 1 FROM event_results WHERE event_id=? LIMIT 1", (eid,)).fetchone():
            raise RuleError(tr('Итоги уже сохранены. Состав не изменён.'))
        if f"p:{uid}" in self._live_data(c, eid)["games"]:
            raise RuleError(tr('У игрока уже есть сыгранный раунд. Сначала проверьте результаты раунда.'))
        return [event["status"], event["revision"], entry["joined_at"], entry["paid"], entry["paid_amount"]]

    def withdraw_preview(self, eid, uid):
        with self.db() as c:
            return self._withdraw_review(c, eid, uid)

    def withdraw_apply(self, actor, eid, uid, expected):
        from core import RuleError
        with self.db() as c:
            if self._withdraw_review(c, eid, uid) != expected:
                raise RuleError(tr('Состав или оплата изменились. Откройте новый предпросмотр.'))
            c.execute("""UPDATE entries SET status='declined',ready_at=NULL,offer_until=NULL
                         WHERE event_id=? AND user_id=?""", (eid,uid))
            c.execute("DELETE FROM organizer_checks WHERE event_id=? AND user_id=?", (eid,uid))
            c.execute("UPDATE events SET dirty=1 WHERE id=?", (eid,))
            self.audit(c, actor, "organizer_withdraw", [eid,uid])
            self._fill(c,eid)
