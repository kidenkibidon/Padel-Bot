from i18n import using_language, tr, trf
"""Durable vacancy notifications and Dubai quiet-hour scheduling."""
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Dubai')


def daytime(now):
    dt = datetime.fromtimestamp(now, TZ)
    # User-facing times have minute precision; allow the 22:00 dispatch minute.
    return 9*60 <= dt.hour*60+dt.minute <= 22*60


def reminder_time(timestamp):
    dt = datetime.fromtimestamp(timestamp, TZ)
    if dt.hour < 9:
        return dt.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    if (dt.hour, dt.minute, dt.second) > (22, 0, 0):
        return dt.replace(hour=22, minute=0, second=0, microsecond=0).timestamp()
    return timestamp


class NotificationRules:
    def group_activity(self, chat, uid, stamp):
        if not stamp:
            return
        stamp = min(self.clock(), stamp)
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("waitlist_observed_group", str(chat)))
            c.execute("INSERT INTO vacancy_group_activity VALUES(?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE "
                      "SET group_at=MAX(vacancy_group_activity.group_at,excluded.group_at)", (chat,uid,stamp))

    def _eligible(self, c, eid, uid):
        now = self.clock()
        if daytime(now):
            return True
        en = c.execute("SELECT ready_at FROM entries WHERE event_id=? AND user_id=? AND status='ready'", (eid,uid)).fetchone()
        if en and en[0] is not None and 0 <= now-en[0] <= 1800:
            return True
        setting = c.execute("SELECT value FROM settings WHERE key='group_id'").fetchone()
        if not setting:
            setting = c.execute("SELECT value FROM settings WHERE key='waitlist_observed_group'").fetchone()
        if not setting:
            return False
        import json
        chat = json.loads(setting[0])
        activity = c.execute("SELECT group_at FROM vacancy_group_activity WHERE chat_id=? AND user_id=?", (chat,uid)).fetchone()
        return bool(activity and 0 <= now-activity[0] <= 300)

    def _free(self, c, e):
        if e['status'] != 'published' or self.clock() >= min(e['start'], e['close_at']):
            return 0
        occupied = c.execute("SELECT count(*) FROM entries WHERE event_id=? AND status IN ('confirmed','pending_payment')", (e['id'],)).fetchone()[0]
        return max(0, e['capacity'] - occupied - self._guest_count(c, e['id']))

    def _fill(self, c, eid):
        """Offer one FIFO reservation when more than two hours remain."""
        e = self._event(c, eid)
        self._expire_payment_holds(c,eid)
        now=self.clock()
        c.execute("""DELETE FROM vacancy_reservations WHERE event_id=? AND
            (? OR (due IS NOT NULL AND due<=?) OR NOT EXISTS (SELECT 1 FROM entries en
                WHERE en.event_id=vacancy_reservations.event_id AND en.user_id=vacancy_reservations.user_id AND en.status='ready'))""",
            (eid,int(e['start']-now<=7200 or e['status']!='published' or now>=e['close_at']),now))
        free = self._free(c, e)
        chain = c.execute('SELECT * FROM vacancy_chains WHERE event_id=?', (eid,)).fetchone()
        if not free:
            c.execute("DELETE FROM vacancy_reservations WHERE event_id=?",(eid,))
            if chain and chain['active']:
                c.execute('UPDATE vacancy_chains SET active=0 WHERE event_id=?', (eid,))
                c.execute("UPDATE vacancy_notices SET state='cancelled' WHERE event_id=? AND state='pending'", (eid,))
            return
        if not chain or not chain['active']:
            generation = chain['generation'] + 1 if chain else 1
            c.execute('INSERT INTO vacancy_chains(event_id,generation,active,next_due,sent_count,last_uid) VALUES(?,?,1,?,0,NULL) '
                      'ON CONFLICT(event_id) DO UPDATE SET generation=excluded.generation,active=1,next_due=excluded.next_due,sent_count=0,last_uid=NULL',
                      (eid, generation, self.clock()))
            chain = c.execute('SELECT * FROM vacancy_chains WHERE event_id=?', (eid,)).fetchone()
        early=e['start']-now>7200
        if early:
            held=c.execute("SELECT COUNT(*) FROM vacancy_reservations WHERE event_id=?",(eid,)).fetchone()[0]
            remaining=free-held
            if remaining<=0:
                return
        else:
            if now < chain['next_due']:
                return
            if c.execute("SELECT 1 FROM vacancy_notices WHERE event_id=? AND generation=? AND state='pending'", (eid, chain['generation'])).fetchone():
                return
            remaining=1
        candidates = c.execute("SELECT en.user_id FROM entries en JOIN users u ON u.id=en.user_id "
                               "WHERE en.event_id=? AND en.status='ready' AND u.private_started=1 "
                               "AND NOT EXISTS(SELECT 1 FROM vacancy_notices n WHERE n.event_id=en.event_id AND n.user_id=en.user_id AND n.generation=?) "
                               'ORDER BY en.ready_at,en.user_id', (eid, chain['generation'])).fetchall()
        for row in candidates:
            user = c.execute('SELECT level FROM users WHERE id=?', (row[0],)).fetchone()
            if e.get('levels') and self._effective_level(c, row[0], user[0]) not in e['levels']:
                continue
            if self._eligible(c, eid, row[0]):
                notice = c.execute("INSERT INTO vacancy_notices(event_id,generation,user_id,state,retry_at) VALUES(?,?,?,'pending',?)",
                          (eid, chain['generation'], row[0], self.clock()))
                if early:
                    c.execute("INSERT INTO vacancy_reservations(event_id,user_id,notice_id) VALUES(?,?,?)",(eid,row[0],notice.lastrowid))
                remaining-=1
                if remaining<=0:
                    break

    def vacancy_tasks(self):
        """Revalidate at send time; edits reuse the original private message."""
        tasks = []
        with self.db() as c:
            rows = c.execute("SELECT * FROM vacancy_notices WHERE state='pending' OR (message_id IS NOT NULL AND state='sent') ORDER BY id").fetchall()
            for eid in {row["event_id"] for row in rows}:
                self._fill(c,eid)
            for row in rows:
                n = dict(row)
                if n['retry_at'] > self.clock():
                    continue
                e = self._event(c, n['event_id'])
                chain = c.execute('SELECT * FROM vacancy_chains WHERE event_id=?', (n['event_id'],)).fetchone()
                en = c.execute('SELECT status FROM entries WHERE event_id=? AND user_id=?', (n['event_id'], n['user_id'])).fetchone()
                free = self._free(c, e)
                reservation = c.execute("SELECT due FROM vacancy_reservations WHERE notice_id=?",(n['id'],)).fetchone()
                active = bool(chain and chain['active'] and chain['generation'] == n['generation'] and free and en and en[0] == 'ready')
                if active and e.get('levels'):
                    user = c.execute('SELECT level FROM users WHERE id=?', (n['user_id'],)).fetchone()
                    active = bool(user and self._effective_level(c, n['user_id'], user[0]) in e['levels'])
                if e['start']-self.clock()>7200 and n['state']=='sent' and not reservation:
                    active=False
                if n['state'] == 'pending' and (not active or not self._eligible(c, n['event_id'], n['user_id'])):
                    c.execute("DELETE FROM vacancy_reservations WHERE notice_id=?",(n['id'],))
                    c.execute("DELETE FROM vacancy_notices WHERE id=? AND message_id IS NULL", (n['id'],))
                    c.execute('UPDATE vacancy_chains SET next_due=? WHERE event_id=?', (self.clock(), n['event_id']))
                    continue
                with using_language(self.chat_language(n['user_id'], c)):
                    if active:
                        when = datetime.fromtimestamp(e['start'], TZ).strftime('%d.%m.%Y %H:%M')
                        text = (trf('Освободилось мест: {0}. Турнир «{1}» — {2} (Дубай).\nНажмите «Иду», чтобы записаться. Место получит тот, кто подтвердит первым.', format((free), ''), format((e['court']), ''), format((when), '')))
                        if reservation:
                            text = trf('Освободилось место: «{0}» — {1} (Дубай). Место закреплено за вами на 15 минут с момента доставки, но не дольше начала последних двух часов или закрытия записи. Нажмите «Иду», чтобы забрать его.',e['court'],when)
                        keyboard = {'inline_keyboard': [[{'text': tr('Иду'), 'callback_data': f"go:{e['id']}"},
                                                        {'text': tr('Не иду'), 'callback_data': f"no:{e['id']}"},
                                                        {'text': tr('Думаю'), 'callback_data': f"queue:{e['id']}"}]]}
                    else:
                        text = (trf('Турнир «{0}»: ', format((e['court']), '')) + (tr('Вы записаны.') if en and en[0] == 'confirmed'
                                else tr('Место удерживается до подтверждения оплаты.') if en and en[0] == 'pending_payment'
                                else tr('Вы больше не в очереди.') if en and en[0] != 'ready' else tr('Мест больше нет или запись закрыта.')))
                        keyboard = {'inline_keyboard': []}
                import json
                signature = json.dumps([text, keyboard], ensure_ascii=False, sort_keys=True)
                if n['rendered'] != signature:
                    tasks.append({**n, 'text': text, 'keyboard': keyboard, 'signature': signature, 'active': active})
                if len(tasks) >= 20:
                    break
        return tasks

    def vacancy_result(self, n, message_id=None, error=None, permanent=False, retry_after=None):
        with self.db() as c:
            if error:
                c.execute('UPDATE vacancy_notices SET attempts=attempts+1,retry_at=? WHERE id=?',
                          (self.clock()+(retry_after or min(300, 2**min(n['attempts']+1, 8))), n['id']))
                if permanent:
                    c.execute("DELETE FROM vacancy_reservations WHERE notice_id=?",(n['id'],))
                    c.execute("UPDATE vacancy_notices SET state=?,rendered=? WHERE id=?", ('uneditable' if n['message_id'] else 'failed', n['signature'], n['id']))
                    c.execute('UPDATE vacancy_chains SET next_due=? WHERE event_id=?', (self.clock(), n['event_id']))
                c.execute('UPDATE users SET dm_error=? WHERE id=?', (error, n['user_id']))
                if permanent:
                    self._fill(c,n["event_id"])
                return
            c.execute("UPDATE vacancy_notices SET message_id=?,rendered=?,state=?,attempts=0,retry_at=0 WHERE id=?",
                      (message_id or n['message_id'], n['signature'], 'sent' if n['active'] else 'closed', n['id']))
            if n['state'] == 'pending':
                chain = c.execute('SELECT * FROM vacancy_chains WHERE event_id=?', (n['event_id'],)).fetchone()
                e=self._event(c,n['event_id'])
                deadline=min(self.clock()+900,e['start']-7200,e['close_at'])
                c.execute("UPDATE vacancy_reservations SET due=? WHERE notice_id=? AND due IS NULL",(deadline,n['id']))
                delay = 60
                c.execute('UPDATE vacancy_chains SET next_due=?,sent_count=sent_count+1,last_uid=? WHERE event_id=? AND generation=?',
                          (self.clock()+delay, n['user_id'], n['event_id'], n['generation']))

