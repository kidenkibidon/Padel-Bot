from uuid import uuid4


class EnrollmentRules:
    @staticmethod
    def strict_payment(event):
        return bool(event.get("price") and event.get("payment_policy") == "strict")

    def init_enrollment(self):
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS payment_holds(
                event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, due REAL NOT NULL,
                claimed INTEGER NOT NULL DEFAULT 0, claim_token TEXT, PRIMARY KEY(event_id,user_id),
                FOREIGN KEY(event_id,user_id) REFERENCES entries(event_id,user_id) ON DELETE CASCADE)""")
            if "claim_token" not in {row[1] for row in c.execute("PRAGMA table_info(payment_holds)")}:
                c.execute("ALTER TABLE payment_holds ADD COLUMN claim_token TEXT")
            c.execute("""CREATE TABLE IF NOT EXISTS vacancy_reservations(
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL, notice_id INTEGER NOT NULL UNIQUE, due REAL, PRIMARY KEY(event_id,user_id))""")

    def _expire_payment_holds(self,c,eid):
        expired=c.execute("""UPDATE entries SET status='declined' WHERE event_id=? AND status='pending_payment' AND paid=0
            AND EXISTS (SELECT 1 FROM payment_holds h WHERE h.event_id=entries.event_id
                AND h.user_id=entries.user_id AND h.claimed=0 AND h.due<=?)""",(eid,self.clock()))
        if expired.rowcount:
            c.execute("UPDATE events SET dirty=1 WHERE id=?",(eid,))
        c.execute("""DELETE FROM payment_holds WHERE event_id=? AND NOT EXISTS (
            SELECT 1 FROM entries en WHERE en.event_id=payment_holds.event_id AND en.user_id=payment_holds.user_id
            AND en.status='pending_payment')""",(eid,))

    def prepare_replacement_payment(self, actor, eid, uid):
        """Create an admin-only payment record; do not take a court slot or mark paid."""
        from core import RuleError
        from i18n import tr
        with self.db() as c:
            e = self._event(c, eid)
            if (e["status"] not in ("published", "closed") or not self.strict_payment(e)
                    or self.live_lifecycle(c, eid) == "pending"):
                raise RuleError(tr('Нельзя подготовить оплату для этого турнира.'))
            if not c.execute("SELECT 1 FROM users WHERE id=? AND level IS NOT NULL AND private_started=1", (uid,)).fetchone():
                raise RuleError(tr('Игрок должен сначала зарегистрироваться в личном чате бота.'))
            added = c.execute("""INSERT OR IGNORE INTO entries(event_id,user_id,status,joined_at)
                                 VALUES(?,?,'replacement_payment',?)""",(eid,uid,self.clock()))
            if added.rowcount:
                self.audit(c, actor, "prepare_replacement_payment", [eid,uid])

    def payment_hold(self,eid,uid):
        with self.db() as c:
            row=c.execute("SELECT due,claimed FROM payment_holds WHERE event_id=? AND user_id=?",(eid,uid)).fetchone()
            return dict(row) if row else None

    def claim_payment(self,eid,uid,admins=()):
        from core import RuleError
        from i18n import dual, tr, trf
        with self.db() as c:
            event=self._event(c,eid)
            if event["status"] not in ("published","closed"):
                raise RuleError(tr('Нет активного резерва. Если уже оплатили, обратитесь к организатору.'))
            before=c.execute("SELECT claimed FROM payment_holds WHERE event_id=? AND user_id=?",(eid,uid)).fetchone()
            result=c.execute("""UPDATE payment_holds SET claimed=1 WHERE event_id=? AND user_id=?
                AND (claimed=1 OR due>?) AND EXISTS (SELECT 1 FROM entries en WHERE
                    en.event_id=payment_holds.event_id AND en.user_id=payment_holds.user_id
                    AND en.status='pending_payment' AND en.paid=0)""",(eid,uid,self.clock()))
            if not result.rowcount:
                raise RuleError(tr('Нет активного резерва. Если уже оплатили, обратитесь к организатору.'))
            if before["claimed"]:
                return
            token = uuid4().hex
            c.execute("UPDATE payment_holds SET claim_token=? WHERE event_id=? AND user_id=?", (token, eid, uid))
            self.audit(c,uid,"payment_claim",[eid,uid])
            keyboard={"inline_keyboard":[[{"text":tr('Игроки / оплаты'),"callback_data":f"participant:{eid}:{uid}"}]]}
            for admin in admins:
                if c.execute("SELECT 1 FROM users WHERE id=? AND private_started=1",(admin,)).fetchone():
                    self.enqueue(c,f"payment-claim:{eid}:{uid}:{admin}:{token}",admin,
                                 dual(lambda: trf('Заявка на проверку оплаты · турнир T-{0}',f'{eid:05d}')),
                                 "payment_claim",eid,keyboard=keyboard)
