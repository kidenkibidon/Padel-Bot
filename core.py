"""Domain rules, persistent state, and durable notification queue. No external dependencies."""
import json
import sqlite3
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from contextlib import contextmanager, nullcontext
from format_rounds import format_kind
from i18n import tr, trf, dual, format_label, queued_text
from scoring import changes_v1, changes_v2, changes_v3, changes_v4, validate_scores

AED = "AED"


def is_training(data):
    return (data.get("format") or "").strip().casefold() in ("тренировка", "training")



# (letter, inclusive lower threshold, registration rating). Community scale;
# WPPR is a reference for C grades, not a conversion for our rating.
LEVEL_BANDS = (
    ("D", 0.00, 1.50), ("D+", 2.00, 2.25), ("C-", 2.75, 3.00),
    ("C", 3.25, 3.50), ("C+", 3.75, 3.85), ("B-", 4.00, 4.00),
    ("B", 4.50, 4.50), ("B+", 5.00, 5.25), ("A-", 5.75, 5.85),
    ("A", 6.00, 6.50), ("A+", 6.75, 7.00),
)
LEVEL_START_RATINGS = {name: seed for name, _, seed in LEVEL_BANDS}
LEVEL_THRESHOLDS = [(minimum, name) for name, minimum, _ in LEVEL_BANDS]
LEGACY_START_RATINGS = {"D": 1.50, "D+": 2.25, "C": 2.75, "C+": 3.25,
                        "B-": 4.00, "B": 4.50, "B+": 5.25, "A": 6.50}


def level_for_rating(value):
    # Match the three-decimal rating displayed to players at category boundaries.
    value = round(value, 3)
    level = "D"
    for minimum, name in LEVEL_THRESHOLDS:
        if value + 1e-10 >= minimum:
            level = name
    return level


def format_rating_delta(value):
    return f"{value:+.3f}" if round(value, 3) else "0.000"


class RuleError(Exception):
    pass


from scheduling import NotificationRules, TZ as REMINDER_TZ, daytime, reminder_time


from organizer_ops import OrganizerOps


from live_rounds import LiveRounds


def validate_payment_url(value):
    if value in (None, ""):
        return ""
    try:
        if not isinstance(value, str) or len(value) > 2048 or any(
                ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in '<>"\\' for ch in value):
            raise ValueError
        parts = urlsplit(value)
        if (parts.scheme != "https" or not parts.hostname or "." not in parts.hostname
                or parts.username is not None or parts.password is not None
                or "%" in parts.hostname or parts.port not in (None, 443)):
            raise ValueError
    except ValueError:
        raise RuleError(tr('Нужна полная HTTPS-ссылка на страницу оплаты, без пробелов и логина в адресе.')) from None
    return value


from enrollment import EnrollmentRules


class Store(NotificationRules, OrganizerOps, LiveRounds, EnrollmentRules):
    def __init__(self, path, clock=time.time, *, remote_connection=None):
        self.path, self.clock = str(path), clock
        self.remote_connection = remote_connection
        with self.db() as c:
            c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS vacancy_group_activity(chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,group_at REAL NOT NULL,PRIMARY KEY(chat_id,user_id));
            CREATE TABLE IF NOT EXISTS vacancy_chains(event_id INTEGER PRIMARY KEY REFERENCES events(id),
              generation INTEGER NOT NULL,active INTEGER NOT NULL,next_due REAL NOT NULL,
              sent_count INTEGER NOT NULL DEFAULT 0,last_uid INTEGER);
            CREATE TABLE IF NOT EXISTS vacancy_notices(id INTEGER PRIMARY KEY AUTOINCREMENT,
              event_id INTEGER NOT NULL REFERENCES events(id),generation INTEGER NOT NULL,user_id INTEGER NOT NULL,
              state TEXT NOT NULL,message_id INTEGER,rendered TEXT NOT NULL DEFAULT '',
              attempts INTEGER NOT NULL DEFAULT 0,retry_at REAL NOT NULL DEFAULT 0,
              UNIQUE(event_id,generation,user_id));
            CREATE TABLE IF NOT EXISTS users(
              id INTEGER PRIMARY KEY, username TEXT, display TEXT NOT NULL,
              full_name TEXT DEFAULT '', level TEXT, private_started INTEGER DEFAULT 0,
              dm_error TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS player_availability(
              user_id INTEGER PRIMARY KEY REFERENCES users(id),
              days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 127),
              periods INTEGER NOT NULL CHECK(periods BETWEEN 1 AND 7));
            CREATE TABLE IF NOT EXISTS player_play_interest(
              date TEXT NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
              PRIMARY KEY(date,user_id));
            CREATE TABLE IF NOT EXISTS events(
              id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'draft', revision INTEGER NOT NULL DEFAULT 1,
              photo_msg INTEGER, roster_msg INTEGER, dirty INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS entries(
              event_id INTEGER NOT NULL REFERENCES events(id), user_id INTEGER NOT NULL REFERENCES users(id),
              status TEXT NOT NULL, ready_at REAL, joined_at REAL NOT NULL,
              offer_until REAL, offer_version INTEGER NOT NULL DEFAULT 0,
              paid INTEGER NOT NULL DEFAULT 0, paid_amount INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(event_id,user_id));
            CREATE TABLE IF NOT EXISTS payment_timers(
              event_id INTEGER PRIMARY KEY REFERENCES events(id), admin_id INTEGER NOT NULL,
              version INTEGER NOT NULL, due REAL NOT NULL, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS event_results(
              event_id INTEGER NOT NULL REFERENCES events(id),
              user_id INTEGER NOT NULL REFERENCES users(id), place INTEGER NOT NULL CHECK(place>0),
              PRIMARY KEY(event_id,user_id));
            CREATE TABLE IF NOT EXISTS player_level_checks(
              user_id INTEGER PRIMARY KEY REFERENCES users(id), level TEXT NOT NULL, actor INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS player_chat_level_tags(
              chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id), level TEXT NOT NULL,
              tag TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id));
            CREATE TABLE IF NOT EXISTS player_rating_adjustments(
              id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL REFERENCES users(id),
              effective_at REAL NOT NULL,rating REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS player_ratings(
              user_id INTEGER PRIMARY KEY REFERENCES users(id), rating REAL NOT NULL,
              rated_events INTEGER NOT NULL, wins INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS rating_history(
              event_id INTEGER NOT NULL REFERENCES events(id), user_id INTEGER NOT NULL REFERENCES users(id),
              before_rating REAL NOT NULL, after_rating REAL NOT NULL, delta REAL NOT NULL,
              PRIMARY KEY(event_id,user_id));
            CREATE TABLE IF NOT EXISTS court_templates(
              id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
              name_key TEXT NOT NULL UNIQUE, photo TEXT NOT NULL, location TEXT NOT NULL,
              revision INTEGER NOT NULL DEFAULT 1, payment_url TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS sessions(user_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox(
              id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe TEXT UNIQUE NOT NULL,
              user_id INTEGER NOT NULL, text TEXT NOT NULL, keyboard TEXT,
              event_id INTEGER, revision INTEGER, kind TEXT NOT NULL,
              due REAL NOT NULL, expires REAL, attempts INTEGER NOT NULL DEFAULT 0,
              state TEXT NOT NULL DEFAULT 'pending', error TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
              actor INTEGER NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
            """)
        with self.db() as c:
            columns = {r[1] for r in c.execute("PRAGMA table_info(users)")}
            court_columns = {r[1] for r in c.execute("PRAGMA table_info(court_templates)")}
            if "payment_url" not in court_columns:
                c.execute("ALTER TABLE court_templates ADD COLUMN payment_url TEXT NOT NULL DEFAULT ''")
            if "nickname" not in columns:
                c.execute("ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT ''")
            if "rating_seed" not in columns:
                c.execute("ALTER TABLE users ADD COLUMN rating_seed REAL")
                # Initialize genuinely old schemas only. A deploy must not re-seed
                # players in an existing rating database or replay saved results.
                for level, value in LEGACY_START_RATINGS.items():
                    c.execute("UPDATE users SET rating_seed=? WHERE level=? AND rating_seed IS NULL", (value, level))

        if self.get_setting("waitlist_algorithm") != "vacancy-no-reserve-v1":
            with self.db() as c:
                c.execute("UPDATE events SET dirty=1 WHERE id IN (SELECT event_id FROM entries WHERE status='offered')")
                c.execute("UPDATE entries SET status='ready',ready_at=COALESCE(ready_at,joined_at),offer_until=NULL WHERE status='offered'")
                c.execute("UPDATE outbox SET state='cancelled' WHERE kind='offer' AND state='pending'")
                c.execute("INSERT OR REPLACE INTO settings VALUES('waitlist_algorithm',?)", (json.dumps('vacancy-no-reserve-v1'),))

        self.init_ops()
        self.init_live_rounds()
        self.init_enrollment()

    @contextmanager
    def db(self):
        if self.remote_connection is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
        else:
            c = self.remote_connection()
        began = False
        try:
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("BEGIN IMMEDIATE")
            began = True
            yield c
            c.commit()
        except Exception:
            if began:
                try:
                    c.rollback()
                except Exception:
                    pass
            raise
        finally:
            c.close()

    def get_setting(self, key, default=None):
        with self.db() as c:
            r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(r[0]) if r else default

    def setting(self, key, value):
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value)))

    def session(self, uid, data=None, clear=False):
        with self.db() as c:
            if clear:
                c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                return
            if data is not None:
                c.execute("INSERT OR REPLACE INTO sessions VALUES(?,?)", (uid, json.dumps(data)))
                return
            r = c.execute("SELECT data FROM sessions WHERE user_id=?", (uid,)).fetchone()
            return json.loads(r[0]) if r else None

    def touch_user(self, u, private=False):
        with self.db() as c:
            c.execute("""INSERT INTO users(id,username,display,private_started) VALUES(?,?,?,?)
              ON CONFLICT(id) DO UPDATE SET username=excluded.username,display=excluded.display,
              private_started=MAX(users.private_started,excluded.private_started)""",
              (u["id"], u.get("username"), " ".join(filter(None, [u.get("first_name"), u.get("last_name")])) or str(u["id"]), int(private)))
            if private:
                c.execute("UPDATE users SET dm_error='' WHERE id=?", (u["id"],))

    def user(self, uid):
        with self.db() as c:
            r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not r:
                return None
            result = dict(r)
            result["declared_level"] = result["level"]
            result["level"] = self._effective_level(c, uid, result["level"])
            return result

    def set_nickname(self, uid, text):
        if type(text) is not str:
            raise RuleError(tr('Пришлите никнейм текстом.'))
        normalized = unicodedata.normalize("NFC", text)
        if any(unicodedata.category(ch).startswith("C") and not ch.isspace() for ch in normalized):
            raise RuleError(tr('Уберите невидимые символы из никнейма.'))
        name = " ".join(normalized.split())
        if len(name) > 30 or (text and not name) or name.startswith("/"):
            raise RuleError(tr('Введите от 1 до 30 символов или выберите «Убрать никнейм».'))
        with self.db() as c:
            result = c.execute("UPDATE users SET nickname=? WHERE id=? AND level IS NOT NULL", (name, uid))
            if not result.rowcount:
                raise RuleError(tr('Сначала зарегистрируйтесь через /start.'))
            c.execute("""UPDATE events SET dirty=1 WHERE status IN ('published','closed')
                         AND id IN (SELECT event_id FROM entries WHERE user_id=?)""", (uid,))

    def _effective_level(self, c, uid, fallback):
        rating = c.execute("SELECT rating,rated_events FROM player_ratings WHERE user_id=?", (uid,)).fetchone()
        return level_for_rating(rating["rating"]) if rating and rating["rated_events"] else fallback

    def tournaments_played(self, uid):
        """Count confirmed entries in completed events, including existing history."""
        with self.db() as c:
            return c.execute("""
                SELECT count(*) FROM entries en
                JOIN events e ON e.id=en.event_id
                WHERE en.user_id=? AND e.status='completed'
                AND ((en.status='confirmed' AND NOT EXISTS (SELECT 1 FROM live_round_state ls
                                  WHERE ls.event_id=e.id AND ls.finalized_revision IS NOT NULL))
                     OR EXISTS (SELECT 1 FROM event_results r WHERE r.event_id=e.id AND r.user_id=en.user_id))
            """, (uid,)).fetchone()[0]

    def register(self, uid, name, level):
        if level not in LEVEL_START_RATINGS:
            raise RuleError(tr('Уровень устарел. Откройте /start и выберите актуальный уровень.'))
        with self.db() as c:
            c.execute("UPDATE users SET full_name=?,level=?,rating_seed=? WHERE id=? AND level IS NULL",
                      (name, level, LEVEL_START_RATINGS[level], uid))

    def set_level(self, actor, uid, level):
        if level not in LEVEL_START_RATINGS:
            raise RuleError(tr('Выберите актуальный уровень из списка.'))
        with self.db() as c:
            user = c.execute("SELECT rating_seed FROM users WHERE id=?", (uid,)).fetchone()
            if not user:
                raise RuleError(tr('Игрок не найден.'))
            has_results = c.execute("SELECT 1 FROM event_results WHERE user_id=? LIMIT 1", (uid,)).fetchone()
            if not has_results or user[0] is None:
                c.execute("UPDATE users SET rating_seed=? WHERE id=?", (LEVEL_START_RATINGS[level], uid))
            c.execute("UPDATE users SET level=? WHERE id=?", (level, uid))
            self._rebuild_ratings(c)
            c.execute("UPDATE events SET dirty=1 WHERE id IN (SELECT event_id FROM entries WHERE user_id=?)", (uid,))
            self.audit(c, actor, "level", [uid, level])

    def verified_level_ids(self):
        with self.db() as c:
            return {row[0] for row in c.execute("SELECT user_id FROM player_level_checks")}

    def verify_player_level(self, actor, uid, level, verified):
        with self.db() as c:
            u = c.execute("SELECT level FROM users WHERE id=?", (uid,)).fetchone()
            if not u or not u[0] or self._effective_level(c, uid, u[0]) != level:
                raise RuleError(tr('Уровень игрока изменился. Откройте карточку заново.'))
            if verified:
                c.execute("INSERT OR REPLACE INTO player_level_checks VALUES(?,?,?)", (uid, level, actor))
            else:
                c.execute("DELETE FROM player_level_checks WHERE user_id=?", (uid,))
            c.execute("""UPDATE events SET dirty=1 WHERE status IN ('published','closed')
                         AND id IN (SELECT event_id FROM entries WHERE user_id=?)""", (uid,))
            self.audit(c, actor, "verify_player_level", [uid, level, verified])

    def roster_level_tag(self, chat, uid):
        with self.db() as c:
            row = c.execute("SELECT * FROM player_chat_level_tags WHERE chat_id=? AND user_id=?", (chat,uid)).fetchone()
            return dict(row) if row else None

    def keep_roster_level_tag(self, chat, uid, level, tag):
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO player_chat_level_tags VALUES(?,?,?,?,0)", (chat,uid,level,tag))

    def forget_roster_level_tag(self, chat, uid, tag):
        with self.db() as c:
            c.execute("DELETE FROM player_chat_level_tags WHERE chat_id=? AND user_id=? AND tag=?", (chat,uid,tag))

    def due_roster_level_tags(self):
        with self.db() as c:
            return [dict(r) for r in c.execute("""SELECT t.* FROM player_chat_level_tags t
                LEFT JOIN player_level_checks v ON t.user_id=v.user_id
                WHERE (v.level IS NULL OR v.level<>t.level) AND t.retry_at<=? ORDER BY t.retry_at LIMIT 6""", (self.clock(),))]

    def delay_roster_level_tag(self, chat, uid, tag):
        with self.db() as c:
            c.execute("UPDATE player_chat_level_tags SET retry_at=? WHERE chat_id=? AND user_id=? AND tag=?",
                      (self.clock()+900,chat,uid,tag))

    def change_player_level(self, actor, uid, level, token):
        if level not in LEVEL_START_RATINGS:
            raise RuleError(tr('Выберите актуальный уровень.'))
        with self.db() as c:
            u = c.execute("SELECT level FROM users WHERE id=?", (uid,)).fetchone()
            if not u or not u[0]:
                raise RuleError(tr('Игрок не зарегистрирован.'))
            before = self._effective_level(c, uid, u[0])
            if before == level:
                return before, False
            number = LEVEL_START_RATINGS[level]
            has_history = c.execute("SELECT 1 FROM event_results WHERE user_id=? LIMIT 1", (uid,)).fetchone()
            if has_history:
                # Place the correction after all already recorded games. Their
                # history stays intact, and later games start from this value.
                last = c.execute("""SELECT max(CAST(json_extract(e.data,'$.start') AS REAL))
                      FROM events e WHERE e.status='completed'
                      AND EXISTS (SELECT 1 FROM event_results r WHERE r.event_id=e.id)""").fetchone()[0]
                effective = max(self.clock(), (last or 0) + 0.000001)
                c.execute("INSERT INTO player_rating_adjustments(user_id,effective_at,rating) VALUES(?,?,?)",
                          (uid,effective,number))
                c.execute("UPDATE player_ratings SET rating=? WHERE user_id=?", (number,uid))
                c.execute("UPDATE users SET level=? WHERE id=?", (level,uid))
            else:
                c.execute("UPDATE users SET level=?,rating_seed=? WHERE id=?", (level,number,uid))
            c.execute("DELETE FROM player_level_checks WHERE user_id=?", (uid,))
            c.execute("UPDATE events SET dirty=1 WHERE status IN ('published','closed') AND id IN (SELECT event_id FROM entries WHERE user_id=?)", (uid,))
            c.execute("UPDATE outbox SET state='cancelled' WHERE user_id=? AND kind='level_notice' AND state='pending'", (uid,))
            c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (f"pending_level_notice:{uid}",json.dumps([token,before,level,actor])))
            self.audit(c,actor,"manual_player_level",[uid,before,level,number])
            return before, True

    def decide_level_notice(self, actor, uid, token, notify):
        with self.db() as c:
            key = f"pending_level_notice:{uid}"
            record = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            pending = json.loads(record[0]) if record else None
            if not pending or pending[0] != token or pending[3] != actor:
                raise RuleError(tr('Решение уже принято или уровень снова изменился.'))
            u = c.execute("SELECT level,private_started FROM users WHERE id=?", (uid,)).fetchone()
            if notify and (not u or not u["private_started"] or self._effective_level(c,uid,u["level"]) != pending[2]):
                raise RuleError(tr('Не могу отправить: игрок не начал личный чат с ботом или уровень уже изменился.'))
            if notify:
                self.enqueue(c, f"level_notice:{uid}:{token}", uid,
                             dual(lambda: trf('Администратор изменил ваш уровень: {0} → {1}.', format((pending[1]), ''), format((pending[2]), ''))),
                             "level_notice", expires=self.clock()+86400,
                             keyboard={"inline_keyboard":[[{"text":"Мой профиль","callback_data":"profile"}]]})
            c.execute("DELETE FROM settings WHERE key=?", (key,))
            self.audit(c,actor,"level_notice_decision",[uid,notify])

    def audit(self, c, actor, action, detail):
        c.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)",
                  (self.clock(), actor, action, json.dumps(detail, ensure_ascii=False)))

    def _event(self, c, eid):
        r = c.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if not r:
            raise RuleError(tr('Турнир не найден.'))
        data = json.loads(r["data"])
        defaults = dict(photo=None, court="", format="", start=0, close_at=0,
                        duration=0, capacity=0, location="", price=0, currency="", included="", levels=[])
        defaults.update({k: v for k, v in data.items() if v is not None})
        if not defaults["close_at"]:
            defaults["close_at"] = defaults["start"]
        return {**dict(r), **defaults}

    def event(self, eid):
        with self.db() as c:
            return self._event(c, eid)

    def events(self):
        with self.db() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM events")]
            return sorted([self._event(c, i) for i in ids], key=lambda e: e.get("start") or 0)

    def validate(self, data):
        labels = {"court": tr('Название корта'), "format": tr('Формат'), "start": tr('Дата и время'),
                  "duration": tr('Продолжительность'), "capacity": tr('Количество игроков')}
        missing = [label for key, label in labels.items() if not data.get(key)]
        if missing:
            raise RuleError(tr('Перед публикацией заполните: ') + ", ".join(missing))
        for k in ("court", "format", "included"):
            if data.get(k) and (not isinstance(data[k], str) or len(data[k]) > (250 if k == "included" else 120)):
                raise RuleError(tr('Некорректное поле: ') + k)
        if is_training(data):
            if type(data["capacity"]) is not int or not 1 <= data["capacity"] <= 24:
                raise RuleError(tr('Вместимость тренировки: от 1 до 24.'))
            coach = data.get("coach") or ""
            if not isinstance(coach,str) or len(coach)>80:
                raise RuleError(tr('Имя тренера: до 80 символов.'))
        elif data["capacity"] not in (4, 8, 12, 16, 20, 24):
            raise RuleError(tr('Вместимость: 4, 8, 12, 16, 20 или 24.'))
        if not 15 <= data["duration"] <= 1440:
            raise RuleError(tr('Продолжительность: от 15 до 1440 минут.'))
        price = data.get("price")
        if price is not None and not 0 <= price <= 100000000:
            raise RuleError(tr('Некорректная стоимость.'))
        currency = data.get("currency") or ""
        if price is not None and (len(currency) != 3 or not currency.isascii() or not currency.isalpha()):
            raise RuleError(tr('Укажите валюту стоимости, например AED.'))
        location = data.get("location")
        if location and (not location.startswith("https://") or len(location) > 250):
            raise RuleError(tr('Нужна https-ссылка на карту или Telegram-локация.'))
        if (data.get("close_at") or data["start"]) > data["start"]:
            raise RuleError(tr('Запись должна закрываться не позже начала.'))

    def courts(self):
        with self.db() as c:
            return [dict(row) for row in c.execute("SELECT * FROM court_templates ORDER BY name_key, id")]

    def court(self, cid):
        with self.db() as c:
            row = c.execute("SELECT * FROM court_templates WHERE id=?", (cid,)).fetchone()
            if not row:
                raise RuleError(tr('Корт не найден. Откройте список заново.'))
            return dict(row)

    def save_court(self, actor, data, cid=None, revision=None):
        name = " ".join((data.get("court") or "").split())
        photo, location = data.get("photo"), data.get("location")
        if not 1 <= len(name) <= 120 or not photo or not location or not location.startswith("https://"):
            raise RuleError(tr('Для заготовки нужны название, фото и локация.'))
        payment_url = validate_payment_url(data.get("payment_url"))
        values = (name, name.casefold(), photo, location, payment_url)
        with self.db() as c:
            duplicate = c.execute("SELECT id FROM court_templates WHERE name_key=?", (values[1],)).fetchone()
            if duplicate and duplicate["id"] != cid:
                raise RuleError(tr('Корт с таким названием уже есть. Откройте его из списка и отредактируйте.'))
            if cid is None:
                cid = c.execute("INSERT INTO court_templates(name,name_key,photo,location,payment_url) VALUES(?,?,?,?,?)",
                                values).lastrowid
            else:
                result = c.execute("""UPDATE court_templates SET name=?,name_key=?,photo=?,location=?,payment_url=?,revision=revision+1
                                      WHERE id=? AND revision=?""", (*values, cid, revision))
                if result.rowcount != 1:
                    raise RuleError(tr('Заготовку уже изменили. Откройте её заново.'))
            self.audit(c, actor, "save_court", cid)
            return cid

    def save_event(self, actor, data, eid=None):
        validate_payment_url(data.get("payment_url"))
        with self.db() as c:
            if eid is None:
                data = {**data, "payment_policy": data.get("payment_policy") or "strict"}
                eid = c.execute("INSERT INTO events(data) VALUES(?)", (json.dumps(data),)).lastrowid
            else:
                old = self._event(c, eid)
                if "payment_policy" not in data and "payment_policy" in old:
                    data={**data,"payment_policy":old["payment_policy"]}
                if old["status"] in ("cancelled", "completed", "trash"):
                    raise RuleError(tr('Завершённый или отменённый турнир не редактируется. Создайте копию.'))
                occupied = c.execute("SELECT count(*) FROM entries WHERE event_id=? AND status IN ('confirmed','offered','pending_payment')", (eid,)).fetchone()[0]
                if old["status"] != "draft":
                    if old.get("payment_policy") != data.get("payment_policy"):
                        raise RuleError(tr('Правило оплаты меняется только в черновике.'))
                    if is_training(old) != is_training(data):
                        raise RuleError(tr('Нельзя менять рейтинговый режим после публикации. Создайте новое событие.'))
                    if format_kind(old) != format_kind(data) and c.execute(
                            "SELECT 1 FROM live_tournament_rounds WHERE event_id=? LIMIT 1", (eid,)).fetchone():
                        raise RuleError(tr('Нельзя менять формат после записи первого раунда.'))
                    self.validate(data)
                occupied += c.execute("SELECT COUNT(*) FROM vacancy_reservations WHERE event_id=?",(eid,)).fetchone()[0]
                if (data.get("capacity") or 0) < occupied + self._guest_count(c, eid):
                    raise RuleError(tr('Новый лимит меньше числа занятых и зарезервированных мест.'))
                if old["currency"] != (data.get("currency") or "") and c.execute(
                    "SELECT 1 FROM entries WHERE event_id=? AND paid=1 LIMIT 1", (eid,)
                ).fetchone():
                    raise RuleError(tr('Нельзя менять валюту при сохранённых оплатах. Создайте новый турнир.'))
                c.execute("UPDATE events SET data=?,revision=revision+1,dirty=1 WHERE id=?", (json.dumps(data), eid))
                c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind='reminder' AND state='pending'", (eid,))
                if old["status"] != "draft":
                    for r in c.execute("SELECT user_id FROM entries WHERE event_id=? AND status IN ('confirmed','ready','unsure','offered','pending_payment')", (eid,)).fetchall():
                        self.enqueue(c, f"change:{eid}:{old['revision']+1}:{r[0]}", r[0],
                                     dual(lambda: self.change_text(eid, old, self._event(c, eid))),
                                     "change", eid)
                # An increased capacity may create offers for the existing ready queue.
                self._fill(c, eid)
            self.audit(c, actor, "save_event", eid)
            return eid

    @staticmethod
    def change_text(eid, old, new):
        labels = {"start": tr('Дата и время'), "court": tr('Корт'), "location": tr('Локация'),
                  "duration": tr('Длительность'), "capacity": tr('Мест'), "price": tr('Стоимость'),
                  "currency": tr('Валюта'), "included": tr('Включено'), "levels": tr('Уровни'),
                  "format": tr('Формат'), "close_at": tr('Закрытие записи')}
        lines = [trf('Изменения турнира «{0}»', format((new['court']), ''))]
        def display(key, value):
            if key in ("start", "close_at") and value:
                return datetime.fromtimestamp(value, ZoneInfo("Asia/Dubai")).strftime("%d.%m.%Y %H:%M")
            if key == "price":
                return f"{(value or 0)/100:.2f}"
            if isinstance(value, list):
                return ", ".join(value) or tr('Все уровни')
            return str(value) if value not in (None, "") else tr('Не указано')
        for key, label in labels.items():
            if old.get(key) != new.get(key):
                lines.append(f"{tr(label)}: {display(key, old.get(key))} → {display(key, new.get(key))}")
        if (old.get("payment_url") or "") != (new.get("payment_url") or ""):
            lines.append(tr('Ссылка на оплату изменилась. Используйте только кнопку в актуальной карточке.'))
        lines.append(tr('Актуальная карточка — в разделе «Турниры».'))
        return "\n".join(lines)

    @staticmethod
    def _trash_ids(c):
        return [r[0] for r in c.execute(
            "SELECT id FROM events WHERE status IN ('trash','cancelled') ORDER BY id")]

    @staticmethod
    def _trash_token(ids):
        import hashlib
        return hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:20]

    def trash_snapshot(self):
        with self.db() as c:
            ids = self._trash_ids(c)
            return len(ids), self._trash_token(ids)

    def _purge_trashed_event(self, c, actor, eid):
        e = self._event(c, eid)
        if e["status"] not in ("trash", "cancelled"):
            raise RuleError(tr('Удалять можно только турниры из корзины.'))
        # A completed tournament and its rating ledger must never be deleted.
        for table in ("event_results", "rating_history"):
            if c.execute(f"SELECT 1 FROM {table} WHERE event_id=? LIMIT 1", (eid,)).fetchone():
                raise RuleError(tr('Нельзя удалить турнир с начисленным рейтингом.'))
        if c.execute("SELECT 1 FROM live_round_state WHERE event_id=? AND finalized_revision IS NOT NULL",
                     (eid,)).fetchone():
            raise RuleError(tr('Нельзя удалить турнир с начисленным рейтингом.'))
        if e["status"] == "trash" and c.execute("SELECT 1 FROM entries WHERE event_id=?", (eid,)).fetchone():
            raise RuleError(tr('Нельзя удалить турнир с записями игроков.'))
        if e["status"] == "cancelled" and e["dirty"] and (e["roster_msg"] or e["photo_msg"]):
            raise RuleError(tr('Сначала дождитесь обновления карточки отменённого турнира в группе.'))
        # Retain recorded payment amounts in the admin audit trail, not in the
        # visible tournament list; cancellation does not itself refund money.
        payments = [dict(r) for r in c.execute(
            "SELECT user_id,paid,paid_amount FROM entries WHERE event_id=? AND (paid!=0 OR paid_amount!=0)", (eid,))]
        if payments:
            self.audit(c, actor, "purged_event_payments", dict(event_id=eid, currency=e.get("currency"), entries=payments))
        # Keep cancellation notices deliverable even if the event is purged
        # before the notification worker next runs.
        c.execute("UPDATE outbox SET event_id=NULL WHERE event_id=? AND kind='cancel' AND state='pending'", (eid,))
        c.execute("DELETE FROM outbox WHERE event_id=?", (eid,))
        for table in ("organizer_checks", "vacancy_notices", "vacancy_chains",
                      "payment_timers", "live_tournament_rounds", "live_round_state",
                      "live_round_guests", "entries"):
            c.execute(f"DELETE FROM {table} WHERE event_id=?", (eid,))
        for prefix in ("event_scoring", "result_notice_revision", "draft_field", "draft_step", "mexicano_settings"):
            c.execute("DELETE FROM settings WHERE key=?", (f"{prefix}:{eid}",))
        c.execute("DELETE FROM settings WHERE key LIKE ?", (f"miniapp_shuffle:{eid}:%",))
        # Clear any stale admin edit session without touching other tournaments.
        for row in c.execute("SELECT user_id,data FROM sessions").fetchall():
            try:
                session = json.loads(row["data"])
            except (ValueError, TypeError):
                continue
            if isinstance(session, dict) and session.get("eid") == eid:
                c.execute("DELETE FROM sessions WHERE user_id=?", (row["user_id"],))
        c.execute("DELETE FROM events WHERE id=?", (eid,))
        self.audit(c, actor, "delete", eid)

    def purge_trash(self, actor, expected_token):
        with self.db() as c:
            ids = self._trash_ids(c)
            if expected_token != self._trash_token(ids):
                raise RuleError(tr('Корзина изменилась. Откройте её и подтвердите удаление заново.'))
            for eid in ids:
                self._purge_trashed_event(c, actor, eid)
            return len(ids)

    def trash_draft(self, actor, eid, restore=False, delete=False):
        with self.db() as c:
            if delete:
                self._purge_trashed_event(c, actor, eid)
                return
            e = self._event(c, eid)
            expected = "trash" if restore else "draft"
            if e["status"] != expected:
                raise RuleError(tr('Действие доступно только для черновика в соответствующем разделе.'))
            if c.execute("SELECT 1 FROM entries WHERE event_id=?", (eid,)).fetchone():
                raise RuleError(tr('Нельзя удалить турнир с записями игроков.'))
            c.execute("UPDATE events SET status=? WHERE id=?", ("draft" if restore else "trash", eid))
            self.audit(c, actor, "restore" if restore else "trash", eid)

    def publish(self, actor, eid):
        with self.db() as c:
            e = self._event(c, eid)
            if e["status"] != "draft":
                raise RuleError(tr('Турнир уже опубликован.'))
            data = json.loads(e["data"])
            data["currency"] = AED
            self.validate(data)
            if e["start"] <= self.clock() or e["close_at"] <= self.clock():
                raise RuleError(tr('Укажите будущие даты турнира и закрытия записи.'))
            c.execute("UPDATE events SET status='published',dirty=1,data=? WHERE id=?", (json.dumps(data), eid))
            self.audit(c, actor, "publish", eid)

    def results(self, eid):
        with self.db() as c:
            return {r["user_id"]: r["place"] for r in c.execute(
                "SELECT user_id,place FROM event_results WHERE event_id=? ORDER BY place,user_id", (eid,))}

    def current_podium(self):
        """Use the latest game with confirmed standings, not the latest edit."""
        with self.db() as connection:
            event = connection.execute("""
                SELECT e.id, e.data, json_extract(s.value,'$.mode') AS scoring_mode
                FROM events e LEFT JOIN settings s ON s.key='event_scoring:' || e.id
                WHERE e.status='completed'
                  AND EXISTS (SELECT 1 FROM event_results r WHERE r.event_id=e.id)
                ORDER BY CAST(json_extract(e.data,'$.start') AS REAL) DESC, e.id DESC LIMIT 1
            """).fetchone()
            if not event:
                return {}
            # Fixed-pair points use player ranks (1,1,3,3,5,5). Medals use
            # pair ranks (1,1,2,2,3,3); don't change recorded places or ratings.
            paired_points = (format_kind(json.loads(event["data"])) in ("fixed", "match")
                             and event["scoring_mode"] in ("points", "rounds"))
            podium = {}
            for uid, place in connection.execute(
                    "SELECT user_id,place FROM event_results WHERE event_id=? AND place<=?",
                    (event["id"], 6 if paired_points else 3)):
                podium[uid] = (place + 1) // 2 if paired_points else place
            return podium

    def save_results(self, actor, eid, places, participants, previous, scoring=None, previous_scoring=..., *, _live=None, _db=None):
        """Save the full standings and completion atomically; reject concurrent edits."""
        with (self.db() if _db is None else nullcontext(_db)) as c:
            e = self._event(c, eid)
            if is_training(e):
                raise RuleError(tr('У тренировки нет рейтинговых результатов.'))
            if e["status"] not in ("published", "closed", "completed"):
                raise RuleError(tr('Результаты доступны только для проведённого турнира.'))
            if _live is None and c.execute("SELECT 1 FROM live_tournament_rounds WHERE event_id=? LIMIT 1", (eid,)).fetchone():
                raise RuleError(tr('Для турнира уже записаны раунды. Сохраните итоги в разделе раундов.'))
            current = {r[0] for r in c.execute("SELECT user_id FROM entries WHERE event_id=? AND status='confirmed'", (eid,))}
            if current != set(participants):
                raise RuleError(tr('Состав изменился. Откройте ввод результатов заново.'))
            saved = {r[0]:r[1] for r in c.execute("SELECT user_id,place FROM event_results WHERE event_id=?", (eid,))}
            if saved != previous:
                raise RuleError(tr('Другой администратор уже изменил результаты. Откройте их заново.'))
            if _live is None and (set(places) != current or any(type(v) is not int or not 1 <= v <= len(current) for v in places.values())):
                raise RuleError(tr('Укажите место каждого игрока: от 1 до числа участников.'))
            score_key = f"event_scoring:{eid}"
            saved_meta = c.execute("SELECT value FROM settings WHERE key=?", (score_key,)).fetchone()
            old_scoring = json.loads(saved_meta[0]) if saved_meta else None
            if previous_scoring is not ... and previous_scoring != old_scoring:
                raise RuleError(tr('Другой администратор уже изменил счёт. Откройте результаты заново.'))
            new_scoring = old_scoring
            if _live is not None:
                new_scoring = {"version": old_scoring["version"] if old_scoring else 4, **_live}
            elif old_scoring and "guests" in old_scoring:
                raise RuleError(tr('Этот турнир ведётся раундами. Правьте итоги через раунды.'))
            elif scoring is not None:
                if saved and not saved_meta:
                    raise RuleError(tr('Сохранённые результаты пересчитываются по прежней формуле.'))
                try:
                    computed = validate_scores(scoring["mode"], scoring["rows"], current)
                except ValueError as exc:
                    raise RuleError(str(exc)) from None
                if computed is not None and computed != places:
                    raise RuleError(tr('Итоговые места не совпадают с очками.'))
                version = old_scoring["version"] if old_scoring else 4
                new_scoring = {"version": version, "mode": scoring["mode"], "rows": scoring["rows"]}
            elif old_scoring:
                if old_scoring["mode"] == "points" and places != saved:
                    raise RuleError(tr('Для изменения мест заново введите итоговые очки.'))
            elif not saved and places:
                new_scoring = {"version": 4, "mode": "places", "rows": []}
            if new_scoring != old_scoring:
                c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (score_key, json.dumps(new_scoring)))
            c.execute("DELETE FROM event_results WHERE event_id=?", (eid,))
            c.executemany("INSERT INTO event_results(event_id,user_id,place) VALUES(?,?,?)",
                          [(eid, uid, place) for uid,place in places.items()])
            c.execute("UPDATE events SET status='completed',dirty=1 WHERE id=?", (eid,))
            c.execute("UPDATE entries SET status='ready',offer_until=NULL WHERE event_id=? AND status='offered'", (eid,))
            c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind IN ('offer','reminder','results_request') AND state='pending'", (eid,))
            self._rebuild_ratings(c)
            if saved != places or new_scoring != old_scoring:
                key = f"result_notice_revision:{eid}"
                old_revision = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                revision = (json.loads(old_revision[0]) if old_revision else 0) + 1
                c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(revision)))
                c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind='personal_result' AND state='pending'", (eid,))
                keyboard = {"inline_keyboard": [[{"text": "Мои результаты", "callback_data": "history:0"},
                                                  {"text": "Мой профиль", "callback_data": "profile"}]]}
                for uid in places:
                    self.enqueue(c, f"personal_result:{eid}:{revision}:{uid}", uid,
                                 "updated" if saved else "initial", "personal_result", eid, revision, keyboard=keyboard)
            self.audit(c, actor, "results", [eid, places])

    @staticmethod
    def rating_changes(before, places):
        """Tournament-normalized Elo-style update, not official padel skill ratings.

        Every opponent contributes equally. K=0.20 is the *whole event* cap;
        all expectations use pre-event values, including ties. No attendance bonus.
        """
        count = len(places)
        if count < 2:
            return {uid: 0.0 for uid in places}
        changes = {}
        for uid, place in places.items():
            score = expected = 0.0
            for other, other_place in places.items():
                if other == uid:
                    continue
                score += 1.0 if place < other_place else 0.5 if place == other_place else 0.0
                gap = max(-12.0, min(12.0, before[other]-before[uid]))
                expected += 1.0 / (1.0 + 10.0 ** gap)
            delta = 0.20 * (score-expected) / (count-1)
            changes[uid] = max(-before[uid], delta)  # Ratings never drop below zero.
        return changes

    def _rebuild_ratings(self, c):
        # Replay in game-date order so correcting an old result adjusts later expectations.
        c.execute("DELETE FROM rating_history")
        c.execute("DELETE FROM player_ratings")
        ratings, counts, wins = {}, {}, {}
        seeds = {r[0]:r[1] for r in c.execute("SELECT id,rating_seed FROM users WHERE rating_seed IS NOT NULL")}
        events = [self._event(c, r[0]) for r in c.execute(
            "SELECT DISTINCT e.id FROM events e JOIN event_results r ON r.event_id=e.id WHERE e.status='completed'").fetchall()]
        adjustments = iter(c.execute("SELECT user_id,effective_at,rating FROM player_rating_adjustments ORDER BY effective_at,id").fetchall())
        next_adjustment = next(adjustments, None)
        for event in sorted(events, key=lambda e: (e["start"], e["id"])):
            while next_adjustment is not None and next_adjustment["effective_at"] <= event["start"]:
                ratings[next_adjustment["user_id"]] = next_adjustment["rating"]
                next_adjustment = next(adjustments, None)
            places = {r[0]:r[1] for r in c.execute(
                "SELECT user_id,place FROM event_results WHERE event_id=? ORDER BY user_id", (event["id"],))}
            before = {uid: ratings.get(uid, seeds.get(uid, 2.0)) for uid in places}
            meta = c.execute("SELECT value FROM settings WHERE key=?", (f"event_scoring:{event['id']}",)).fetchone()
            if meta:
                config = json.loads(meta[0])
                if config["version"] == 1:
                    changes = changes_v1(before, counts, config["mode"], config["rows"])
                elif config["version"] in (2, 3, 4):
                    scorer = {2:changes_v2,3:changes_v3,4:changes_v4}[config["version"]]
                    changes = scorer({**before, **config.get("guests", {})}, counts, places, config["mode"], config["rows"])
                else:
                    raise RuleError(tr('Неизвестная версия рейтинга.'))
            else:
                changes = self.rating_changes(before, places)
            played_count = len(places) + len({x for row in config["rows"] for x in row[:4] if isinstance(x, str)}) if meta and "guests" in config else len(places)
            for uid in places:
                after = before[uid] + changes[uid]
                ratings[uid] = after
                counts[uid] = counts.get(uid, 0) + (1 if played_count >= 2 else 0)
                wins[uid] = wins.get(uid, 0) + (1 if places[uid] == 1 and played_count >= 2 else 0)
                c.execute("INSERT INTO rating_history VALUES(?,?,?,?,?)",
                          (event["id"], uid, before[uid], after, changes[uid]))
        while next_adjustment is not None:
            ratings[next_adjustment["user_id"]] = next_adjustment["rating"]
            next_adjustment = next(adjustments, None)
        c.executemany("INSERT INTO player_ratings VALUES(?,?,?,?)",
                      [(uid,value,counts[uid],wins[uid]) for uid,value in ratings.items() if uid in counts])
        for row in c.execute("""SELECT v.user_id,v.level,u.level AS declared FROM player_level_checks v
                                 JOIN users u ON u.id=v.user_id""").fetchall():
            if self._effective_level(c,row["user_id"],row["declared"]) != row["level"]:
                c.execute("DELETE FROM player_level_checks WHERE user_id=?", (row["user_id"],))

        # Refresh active cards in place for both rating changes and podium badges.
        c.execute("UPDATE events SET dirty=1 WHERE status IN ('published','closed')")

    def rating_profile(self, uid):
        with self.db() as c:
            row = c.execute("SELECT * FROM player_ratings WHERE user_id=?", (uid,)).fetchone()
            user = c.execute("SELECT level,rating_seed FROM users WHERE id=?", (uid,)).fetchone()
            seed = user["rating_seed"] if user and user["rating_seed"] is not None else 2.0
            result = dict(row) if row else dict(user_id=uid, rating=seed, rated_events=0, wins=0)
            result["seed"] = seed
            result["seed_pending"] = bool(user and user["level"] and user["rating_seed"] is None)
            result["level"] = level_for_rating(result["rating"]) if result["rated_events"] else (user["level"] if user else None)
            last = c.execute("""SELECT h.delta FROM rating_history h JOIN events e ON e.id=h.event_id
                WHERE h.user_id=? ORDER BY json_extract(e.data,'$.start') DESC,e.id DESC LIMIT 1""", (uid,)).fetchone()
            result["last_delta"] = last[0] if last else 0.0
            result["rank"] = (1+c.execute("SELECT count(*) FROM player_ratings WHERE rated_events>0 AND rating>?",
                                         (result["rating"]+1e-10,)).fetchone()[0]) if result["rated_events"] else None
            return result

    def leaderboard(self, level=None):
        with self.db() as c:
            rows = [dict(r) for r in c.execute("""
                SELECT r.*,COALESCE(NULLIF(u.nickname,''),u.display) AS display,u.level AS declared_level FROM player_ratings r
                JOIN users u ON u.id=r.user_id WHERE r.rated_events>0 ORDER BY r.rating DESC,r.user_id
            """)]
            for row in rows:
                row["level"] = level_for_rating(row["rating"])
            return [row for row in rows if level is None or row["level"] == level]

    def chat_language(self, uid, connection=None):
        key = f"language:{uid}"
        if connection is None:
            return self.get_setting(key, "ru")
        row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else "ru"

    def refresh_language_buttons_once(self):
        """Queue edits for well-formed existing cards only, never re-publish cards."""
        with self.db() as c:
            if not c.execute("INSERT OR IGNORE INTO settings VALUES('language_buttons_v1','true')").rowcount:
                return
            c.execute("""UPDATE events SET dirty=1
              WHERE status IN ('published','closed') AND roster_msg IS NOT NULL
              AND json_extract(data,'$.start') + COALESCE(json_extract(data,'$.duration'),0) * 60 > ?
              AND ((COALESCE(json_extract(data,'$.photo'),'')='' AND photo_msg IS NULL)
                OR (COALESCE(json_extract(data,'$.photo'),'')<>'' AND photo_msg=roster_msg))""", (self.clock(),))

    def admin_player_roster(self):
        """All registered profiles in one snapshot; retain positions from the public all-level board."""
        with self.db() as c:
            rows = [dict(r) for r in c.execute("""
                WITH upcoming AS (
                    SELECT en.user_id, count(*) AS bookings
                    FROM entries en JOIN events e ON e.id=en.event_id
                    WHERE en.status='confirmed' AND e.status IN ('published','closed')
                      AND json_extract(e.data,'$.start') > ?
                    GROUP BY en.user_id
                )
                SELECT u.id, u.nickname, u.full_name, u.username, u.display, u.level,
                       COALESCE(r.rating,u.rating_seed,2.0) AS rating,
                       COALESCE(r.rated_events,0) AS rated_events,
                       (v.user_id IS NOT NULL) AS verified,
                       COALESCE(upcoming.bookings,0) AS upcoming
                FROM users u
                LEFT JOIN player_ratings r ON r.user_id=u.id
                LEFT JOIN player_level_checks v ON v.user_id=u.id
                LEFT JOIN upcoming ON upcoming.user_id=u.id
                WHERE u.level IS NOT NULL OR COALESCE(r.rated_events,0)>0
                ORDER BY COALESCE(r.rated_events,0)>0 DESC, rating DESC, u.id
            """, (self.clock(),))]
        rank = 0
        for row in rows:
            if row["rated_events"]:
                rank += 1
                row["rank"] = rank
                row["level"] = level_for_rating(row["rating"])
            else:
                row["rank"] = None
        return sorted(rows, key=lambda r: r["upcoming"] == 0)

    def event_rating_changes(self, eid):
        with self.db() as c:
            return {r["user_id"]:dict(r) for r in c.execute("SELECT * FROM rating_history WHERE event_id=?", (eid,))}

    @staticmethod
    def _history_rows(c, uid, eid=None, limit=5, offset=0):
        sql = """SELECT h.*,r.place,e.data,
                 COALESCE((SELECT json_extract(keyval.value, '$.participant_count') FROM settings keyval
                           WHERE keyval.key='event_scoring:' || e.id),
                          (SELECT count(*) FROM event_results p WHERE p.event_id=e.id)) AS participants
                 FROM rating_history h JOIN events e ON e.id=h.event_id
                 JOIN event_results r ON r.event_id=h.event_id AND r.user_id=h.user_id
                 WHERE h.user_id=? AND e.status='completed'"""
        args = [uid]
        if eid is not None:
            sql += " AND e.id=?"
            args.append(eid)
        sql += " ORDER BY json_extract(e.data,'$.start') DESC,e.id DESC LIMIT ? OFFSET ?"
        args.extend([limit, offset])
        rows = []
        for row in c.execute(sql, args):
            data = json.loads(row["data"])
            rows.append({**dict(row), "start":data.get("start"), "format":data.get("format") or tr('Турнир'),
                         "court":data.get("court") or "", "level":level_for_rating(row["after_rating"])})
        return rows

    def player_history(self, uid, page=0, page_size=5):
        with self.db() as c:
            total = c.execute("""SELECT count(*) FROM rating_history h JOIN events e ON e.id=h.event_id
                                WHERE h.user_id=? AND e.status='completed'""", (uid,)).fetchone()[0]
            pages = max(1, (total+page_size-1)//page_size)
            page = min(max(page, 0), pages-1)
            return {"total":total, "page":page, "pages":pages,
                    "rows":self._history_rows(c, uid, limit=page_size, offset=page*page_size)}

    def personal_result_message(self, eid, uid, updated=False):
        with self.db() as c:
            rows = self._history_rows(c, uid, eid=eid, limit=1)
        if not rows:
            raise RuleError(tr('Результат не найден.'))
        row = rows[0]
        date = datetime.fromtimestamp(row["start"], ZoneInfo("Asia/Dubai")).strftime("%d.%m.%Y") if row["start"] else ""
        delta = format_rating_delta(row["delta"])
        title = tr('Итоги турнира обновлены 🎾') if updated else tr('Турнир завершён 🎾')
        return (trf('{0}\n{1} · {2}\n{3}\nВаше место: {4} из {5}\nРейтинг за турнир: {6} → {7} ({8}) · {9}', format((title), ''), format((date), ''), format((format_label(row['format'])), ''), format((row['court']), ''), format((row['place']), ''), format((row['participants']), ''), format((row['before_rating']), f'.3f'), format((row['after_rating']), f'.3f'), format((delta), ''), format((row['level']), '')))

    def request_results(self, c, eid):
        if is_training(self._event(c,eid)):
            return
        admins = c.execute("SELECT value FROM settings WHERE key='result_admins'").fetchone()
        for uid in json.loads(admins[0]) if admins else []:
            self.enqueue(c, f"results_request:{eid}:{uid}", uid,
                         dual(lambda: trf('Турнир №{0} завершён. Введите итоговые места участников в админке этого турнира.', format((eid), ''))),
                         "results_request", eid, keyboard={"inline_keyboard": [[
                             {"text": "Ввести результаты", "callback_data": f"lr_hub:{eid}" if self.live_lifecycle(c,eid) == "pending" else f"complete:{eid}"},
                             {"text": "Открыть турнир", "callback_data": f"ae:{eid}"}]]})

    def change_status(self, actor, eid, status):
        if status not in ("closed", "cancelled", "completed"):
            raise RuleError(tr('Неизвестный статус.'))
        with self.db() as c:
            e = self._event(c, eid)
            if e["status"] in ("cancelled", "completed"):
                raise RuleError(tr('Турнир уже завершён или отменён.'))
            if e["status"] in ("draft", "trash"):
                raise RuleError(tr('Сначала опубликуйте турнир.'))
            c.execute("UPDATE events SET status=?,dirty=1 WHERE id=?", (status, eid))
            kinds = "'offer'" if status == "closed" else "'offer','reminder'"
            c.execute(f"UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind IN ({kinds}) AND state='pending'", (eid,))
            c.execute("UPDATE entries SET status='ready',offer_until=NULL WHERE event_id=? AND status='offered'", (eid,))
            if status == "cancelled":
                for r in c.execute("SELECT user_id FROM entries WHERE event_id=? AND status NOT IN ('declined','replacement_payment')", (eid,)).fetchall():
                    self.enqueue(c, f"cancel:{eid}:{r[0]}", r[0], dual(lambda: trf('Турнир «{0}» отменён.', format((e['court']), ''))), "cancel", eid)
            self.audit(c, actor, "status", [eid, status])

    def entries(self, eid):
        with self.db() as c:
            rows = [dict(r) for r in c.execute("""SELECT en.*,u.username,COALESCE(NULLIF(u.nickname,''),u.display) AS display,u.nickname,u.full_name,u.level,u.dm_error
              FROM entries en JOIN users u ON en.user_id=u.id WHERE event_id=?
              ORDER BY CASE status WHEN 'confirmed' THEN 0 WHEN 'offered' THEN 1 WHEN 'ready' THEN 2
              WHEN 'unsure' THEN 3 ELSE 4 END, COALESCE(ready_at,joined_at),user_id""", (eid,))]
            for row in rows:
                row["declared_level"] = row["level"]
                row["level"] = self._effective_level(c, row["user_id"], row["level"])
            return rows

    def entry(self, eid, uid):
        with self.db() as c:
            r = c.execute("SELECT * FROM entries WHERE event_id=? AND user_id=?", (eid, uid)).fetchone()
            return dict(r) if r else None

    def player_availability(self, uid):
        with self.db() as c:
            row = c.execute("SELECT days,periods FROM player_availability WHERE user_id=?", (uid,)).fetchone()
            return tuple(row) if row else (0, 0)

    def save_player_availability(self, uid, days, periods):
        if (days, periods) != (0, 0) and not (1 <= days <= 127 and 1 <= periods <= 7):
            raise RuleError(tr('Выберите хотя бы один день и один период.'))
        with self.db() as c:
            if days:
                c.execute("INSERT OR REPLACE INTO player_availability VALUES(?,?,?)", (uid, days, periods))
            else:
                c.execute("DELETE FROM player_availability WHERE user_id=?", (uid,))

    def availability_summary(self):
        with self.db() as c:
            options = list(c.execute("SELECT days,periods FROM player_availability"))
        return len(options), [
            [sum(bool(days & (1 << day) and periods & (1 << slot)) for days, periods in options)
             for slot in range(3)] for day in range(7)]

    def play_interest_dates(self, uid, dates):
        with self.db() as c:
            return {r[0] for r in c.execute(
                "SELECT date FROM player_play_interest WHERE user_id=? AND date IN (?,?)", (uid, *dates))}

    def set_play_interest(self, uid, day, value, today, admins, expires, keyboard):
        with self.db() as c:
            c.execute("DELETE FROM player_play_interest WHERE date < ?", (today,))
            if not value:
                c.execute("DELETE FROM player_play_interest WHERE date=? AND user_id=?", (day, uid))
                return
            added = c.execute("INSERT OR IGNORE INTO player_play_interest VALUES(?,?)", (day, uid)).rowcount
            if not added:
                return
            for admin in admins:
                if c.execute("SELECT 1 FROM users WHERE id=? AND private_started=1", (admin,)).fetchone():
                    self.enqueue(c, f"play-interest:{day}:{admin}", admin,
                                 dual(lambda: trf('Есть запрос сыграть {0}.{1}. Актуальный список в админке.', format((day[8:10]), ''), format((day[5:7]), ''))),
                                 "play_interest", keyboard=keyboard, expires=expires)

    def play_interest_roster(self, day, page, limit=10):
        with self.db() as c:
            count = c.execute("SELECT COUNT(*) FROM player_play_interest WHERE date=?", (day,)).fetchone()[0]
            pages = max(1, (count + limit - 1) // limit)
            page = min(max(0, page), pages - 1)
            rows = c.execute("""SELECT coalesce(nullif(u.nickname,''),u.display) name,u.username
                                FROM player_play_interest i JOIN users u ON u.id=i.user_id
                                WHERE i.date=? ORDER BY name COLLATE NOCASE,u.id LIMIT ? OFFSET ?""",
                             (day, limit, page*limit)).fetchall()
        return count, page, pages, rows

    def enqueue(self, c, key, uid, text, kind, eid=None, revision=None, keyboard=None, due=None, expires=None):
        c.execute("""INSERT OR IGNORE INTO outbox(dedupe,user_id,text,keyboard,event_id,revision,kind,due,expires)
          VALUES(?,?,?,?,?,?,?,?,?)""", (key, uid, text, json.dumps(keyboard) if keyboard else None,
                                        eid, revision, kind, self.clock() if due is None else due, expires))

    def join(self, eid, uid, choice, force=False, actor=None, protect_confirmed=False):
        if choice not in ("go", "queue", "no"):
            raise RuleError(tr('Неизвестный вариант.'))
        now = self.clock()
        with self.db() as c:
            e = self._event(c, eid)
            u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not u or not u["level"] or not u["private_started"]:
                raise RuleError(tr('Сначала пройдите регистрацию в личном чате.'))
            if e["status"] in ("draft", "trash", "cancelled", "completed"):
                raise RuleError(tr('Запись на этот турнир недоступна.'))
            if choice != "no":
                if (e["status"] != "published" or now >= min(e["start"], e["close_at"])) and not force:
                    raise RuleError(tr('Запись закрыта.'))
                if e.get("levels") and self._effective_level(c, uid, u["level"]) not in e["levels"] and not force:
                    raise RuleError(tr('Ваш уровень не подходит для этого турнира. Обратитесь к администратору.'))
            self._fill(c, eid)
            old = c.execute("SELECT * FROM entries WHERE event_id=? AND user_id=?", (eid, uid)).fetchone()
            if old and old["status"] == "pending_payment" and choice != "go":
                if old["paid"] or c.execute("SELECT 1 FROM payment_holds WHERE event_id=? AND user_id=? AND claimed=1",(eid,uid)).fetchone():
                    raise RuleError(tr('Оплата на проверке. Для отмены обратитесь к организатору.'))
            if protect_confirmed and old and old["status"] in ("confirmed", "pending_payment") and choice in ("no", "queue"):
                raise RuleError(tr('У вас подтверждённое место. Нажмите кнопку ещё раз: бот предложит подтверждение в личном чате.'))
            occupied = c.execute("SELECT count(*) FROM entries WHERE event_id=? AND status IN ('confirmed','pending_payment') AND user_id!=?", (eid, uid)).fetchone()[0]
            occupied += self._guest_count(c, eid)
            reserved = {r[0] for r in c.execute("SELECT user_id FROM vacancy_reservations WHERE event_id=?",(eid,))}
            occupied += len(reserved-{uid})
            if choice == "no":
                status = "declined"
            elif choice == "queue":
                status = "unsure"
            elif old and old["status"] in ("confirmed","pending_payment"):
                return old["status"]
            else:
                status = ("pending_payment" if self.strict_payment(e) and not (old and old["paid"]) else "confirmed") if occupied < e["capacity"] else "ready"
            ready_at = old["ready_at"] if old and old["status"] == "ready" and status == "ready" else (now if status == "ready" else None)
            joined = old["joined_at"] if old and old["status"] == "confirmed" and status == "confirmed" else now
            c.execute("""INSERT INTO entries(event_id,user_id,status,ready_at,joined_at) VALUES(?,?,?,?,?)
              ON CONFLICT(event_id,user_id) DO UPDATE SET status=excluded.status,ready_at=excluded.ready_at,
              joined_at=excluded.joined_at,offer_until=NULL""", (eid, uid, status, ready_at, joined))
            if status == "pending_payment":
                timer=c.execute("SELECT due FROM payment_timers WHERE event_id=? AND state='armed' AND due>?",(eid,now)).fetchone()
                due=min(e["start"],timer[0] if timer else now+1800)
                c.execute("INSERT INTO payment_holds(event_id,user_id,due) VALUES(?,?,?)",(eid,uid,due))
            if uid in reserved and status != "ready":
                c.execute("DELETE FROM vacancy_reservations WHERE event_id=? AND user_id=?",(eid,uid))
            if old and old["status"] == "offered":
                c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND user_id=? AND kind='offer' AND state='pending'", (eid, uid))
            c.execute("UPDATE events SET dirty=1 WHERE id=?", (eid,))
            self._fill(c, eid)
            if actor:
                self.audit(c, actor, "move", [eid, uid, status])
            return status

    def answer_offer(self, eid, uid, version, accept):
        raise RuleError(tr('Резервирование отменено. Откройте турнир и нажмите «Иду»; место доступно первому подтвердившему.'))

    def paid(self, actor, eid, uid, value):
        with self.db() as c:
            e = self._event(c, eid)
            if not c.execute("SELECT 1 FROM entries WHERE event_id=? AND user_id=?", (eid, uid)).fetchone():
                raise RuleError(tr('Нет записи игрока.'))
            c.execute("UPDATE entries SET paid=?,paid_amount=? WHERE event_id=? AND user_id=?",
                      (int(value), e["price"] if value else 0, eid, uid))
            if value and e["status"] in ("published","closed"):
                confirmed = c.execute("UPDATE entries SET status='confirmed' WHERE event_id=? AND user_id=? AND status='pending_payment'", (eid,uid))
                if confirmed.rowcount:
                    joined = c.execute("SELECT joined_at FROM entries WHERE event_id=? AND user_id=?", (eid,uid)).fetchone()[0]
                    self.enqueue(c, f"payment-confirmed:{eid}:{uid}:{joined}", uid, dual(lambda: trf(
                        'Оплата подтверждена организатором. Ваше место на турнире T-{0} подтверждено.', f'{eid:05d}')),
                        "payment_confirmed", eid)
            elif not value:
                c.execute("UPDATE payment_holds SET claimed=0 WHERE event_id=? AND user_id=?",(eid,uid))
            c.execute("UPDATE events SET dirty=1 WHERE id=?",(eid,))
            self._fill(c,eid)
            self.audit(c, actor, "payment", [eid, uid, value])

    def payment_timer(self, eid):
        with self.db() as c:
            row = c.execute("SELECT * FROM payment_timers WHERE event_id=?", (eid,)).fetchone()
            return dict(row) if row else None

    def _payment_event(self, c, eid):
        event = self._event(c, eid)
        if event["status"] not in ("published", "closed", "completed"):
            raise RuleError(tr('Срок оплаты доступен только для опубликованного или проведённого турнира.'))
        return event

    def payment_timer_action(self, actor, eid, version, action, hours=None):
        with self.db() as c:
            now = self.clock()
            e = self._payment_event(c, eid)
            row = c.execute("SELECT * FROM payment_timers WHERE event_id=?", (eid,)).fetchone()
            if version != (row["version"] if row else 0):
                raise RuleError(tr('Кнопка устарела. Откройте карточку турнира заново.'))
            if action == "start":
                if row and row["state"] in ("armed", "expired"):
                    raise RuleError(tr('Таймер уже запущен. После истечения его можно продлить из уведомления.'))
            elif action in ("extend", "remind", "skip"):
                if not row or row["state"] != "expired" or row["admin_id"] != actor:
                    raise RuleError(tr('Решение уже принято или кнопка предназначена другому администратору.'))
            else:
                raise RuleError(tr('Кнопка устарела.'))
            if action in ("start", "extend"):
                if hours not in (1, 2, 3, 4):
                    raise RuleError(tr('Выберите срок от 1 до 4 часов.'))
                due = now + hours * 3600
                c.execute("""INSERT INTO payment_timers(event_id,admin_id,version,due,state)
                          VALUES(?,?,?,?,'armed') ON CONFLICT(event_id) DO UPDATE SET
                          admin_id=excluded.admin_id,version=excluded.version,due=excluded.due,state='armed'""",
                          (eid, actor, version+1, due))
                self.audit(c, actor, "payment_timer_" + action, [eid, version+1, due])
                return due
            c.execute("UPDATE payment_timers SET state=? WHERE event_id=?", (action, eid))
            if action == "remind":
                for player in c.execute("""SELECT user_id,joined_at FROM entries
                                        WHERE event_id=? AND status='confirmed' AND paid=0""", (eid,)).fetchall():
                    self.enqueue(c, f"payment-reminder:{eid}:{version}:{player['user_id']}:{player['joined_at']}",
                                 player["user_id"], dual(lambda: trf('Напоминание об оплате участия в турнире «{0}». Если уже оплатили, повторно платить не нужно. По вопросам обратитесь к организатору.', format((e['court']), ''))),
                                 "payment_reminder", eid)
            self.audit(c, actor, "payment_timer_" + action, [eid, version])

    def _tick_payment_timers(self, c, now):
        c.execute("""UPDATE payment_timers SET state='inactive' WHERE state IN ('armed','expired')
                  AND event_id IN (SELECT id FROM events WHERE status NOT IN ('published','closed','completed'))""")
        for row in c.execute("""SELECT * FROM payment_timers WHERE state='armed' AND due<=?""", (now,)).fetchall():
            eid, version = row["event_id"], row["version"]
            c.execute("UPDATE payment_timers SET state='expired' WHERE event_id=?", (eid,))
            prefix = f"pay:{eid}:{version}"
            keyboard = {"inline_keyboard": [
                [{"text": "Продлить срок", "callback_data": f"{prefix}:more"}],
                [{"text": "Напомнить игрокам", "callback_data": f"{prefix}:remind"}],
                [{"text": "Пропустить", "callback_data": f"{prefix}:skip"}]]}
            self.enqueue(c, f"payment-expiry:{eid}:{version}", row["admin_id"],
                         dual(lambda: trf('Срок оплаты турнира №{0} истёк. Игрокам ничего не отправлено. Что сделать?', format((eid), ''))),
                         "payment_expiry", eid, version, keyboard=keyboard)

    def tick(self):
        with self.db() as c:
            now = self.clock()
            c.execute("DELETE FROM vacancy_group_activity WHERE group_at < ?", (now-300,))
            c.execute("DELETE FROM player_play_interest WHERE date < date(?, 'unixepoch', '+4 hours')", (now,))
            for er in c.execute("SELECT id FROM events WHERE status IN ('published','closed')").fetchall():
                eid = er[0]
                e = self._event(c, eid)
                if e["status"] == "published" and now >= e["close_at"]:
                    c.execute("UPDATE events SET status='closed',dirty=1 WHERE id=?", (eid,))
                    c.execute("UPDATE entries SET status='ready',offer_until=NULL WHERE event_id=? AND status='offered'", (eid,))
                    c.execute("UPDATE outbox SET state='cancelled' WHERE event_id=? AND kind='offer' AND state='pending'", (eid,))
                self._fill(c, eid)
                if (now >= e["start"] + e["duration"] * 60
                        and (is_training(e) or not self.supports_live_lifecycle(e))):
                    c.execute("UPDATE events SET status='completed',dirty=1 WHERE id=?", (eid,))
                    self.request_results(c, eid)
                    continue
                if self.live_lifecycle(c, eid):
                    continue
                for en in c.execute("SELECT * FROM entries WHERE event_id=? AND status='confirmed'", (eid,)).fetchall():
                    used = set()
                    starts = datetime.fromtimestamp(e["start"], REMINDER_TZ).strftime("%d.%m %H:%M")
                    for hours in (24, 12, 2, 1):
                        original = e["start"] - hours * 3600
                        due = reminder_time(original)
                        key = f"reminder:{eid}:{e['revision']}:{en['user_id']}:{hours}:{en['joined_at']}"
                        if original <= en["joined_at"] or not en["joined_at"] < due < e["start"] or due in used:
                            c.execute("UPDATE outbox SET state='cancelled' WHERE dedupe=? AND state='pending'", (key,))
                            continue
                        used.add(due)
                        expires = min(due + 900, e["start"])
                        msg = dual(lambda: trf('Напоминание: «{0}» начинается {1} (Дубай). Локация в разделе «Турниры».', e["court"], starts))
                        self.enqueue(c, key, en["user_id"], msg, "reminder", eid, e["revision"], due=due, expires=expires)
                        if due != original:
                            # Move an existing unsent legacy notice without resetting a retry.
                            c.execute("""UPDATE outbox SET due=?,expires=?,text=? WHERE dedupe=?
                                         AND state='pending' AND attempts=0 AND due=?""",
                                      (due, expires, msg, key, original))

            self._tick_payment_timers(c, now)

    def due_notifications(self):
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM outbox WHERE state='pending' AND due<=? ORDER BY due,id LIMIT 20", (self.clock(),))]

    def notification_valid(self, n):
        if n["kind"] == "reminder" and not daytime(self.clock()):
            return False
        if n["expires"] and n["expires"] <= self.clock():
            return False
        if n["kind"] == "payment_confirmed":
            e = self.event(n["event_id"])
            en = self.entry(n["event_id"], n["user_id"])
            return bool(e["status"] in ("published", "closed", "completed") and en and en["paid"]
                        and en["status"] == "confirmed"
                        and float(n["dedupe"].rsplit(":", 1)[1]) == en["joined_at"])
        if n["kind"] == "payment_claim":
            target=int(n["dedupe"].split(":")[2])
            with self.db() as c:
                state=c.execute("SELECT status FROM events WHERE id=?",(n["event_id"],)).fetchone()
                return bool(state and state[0] in ("published","closed") and c.execute("""SELECT 1
                    FROM payment_holds h JOIN entries en USING(event_id,user_id)
                    WHERE h.event_id=? AND h.user_id=? AND h.claimed=1 AND en.status='pending_payment' AND en.paid=0""",
                    (n["event_id"],target)).fetchone())
        if n["kind"] in ("payment_expiry", "payment_reminder"):
            with self.db() as c:
                try:
                    self._payment_event(c, n["event_id"])
                except RuleError:
                    return False
                if n["kind"] == "payment_expiry":
                    row = c.execute("SELECT * FROM payment_timers WHERE event_id=?", (n["event_id"],)).fetchone()
                    return bool(row and row["state"] == "expired" and row["version"] == n["revision"]
                                and row["admin_id"] == n["user_id"])
                return bool(c.execute("""SELECT 1 FROM entries WHERE event_id=? AND user_id=?
                                         AND status='confirmed' AND paid=0 AND joined_at=?""",
                                      (n["event_id"], n["user_id"], float(n["dedupe"].rsplit(":", 1)[1]))).fetchone())
        if n["kind"] == "results_request" and n["event_id"]:
            return not is_training(self.event(n["event_id"]))
        if n["kind"] == "play_interest":
            day = n["dedupe"].split(":")[1]
            with self.db() as c:
                return bool(c.execute("SELECT 1 FROM player_play_interest WHERE date=? LIMIT 1", (day,)).fetchone())
        if n["kind"] == "level_notice":
            profile = self.user(n["user_id"])
            expected_level = queued_text(n["text"], "ru").rsplit("→",1)[-1].strip().rstrip(".")
            return bool(profile and profile["private_started"] and profile["level"] == expected_level)
        if n["kind"] == "personal_result":
            revision = self.get_setting(f"result_notice_revision:{n['event_id']}")
            if revision != n["revision"]:
                return False
            with self.db() as c:
                return bool(self._history_rows(c, n["user_id"], eid=n["event_id"], limit=1))
        if n["event_id"] and n["kind"] in ("offer", "reminder"):
            e = self.event(n["event_id"])
            en = self.entry(n["event_id"], n["user_id"])
            if e["status"] in ("draft", "trash", "cancelled", "completed") or not en:
                return False
            if n["kind"] == "offer":
                return en["status"] == "offered" and en["offer_until"] > self.clock()
            return (en["status"] == "confirmed" and n["revision"] == e["revision"]
                    and float(n["dedupe"].rsplit(":", 1)[1]) == en["joined_at"])
        return True

    def notification_result(self, n, state, error="", retry_after=None):
        with self.db() as c:
            c.execute("UPDATE outbox SET state=?,error=?,attempts=attempts+1,due=? WHERE id=?",
                      (state, error, self.clock() + (retry_after or min(300, 2 ** min(n["attempts"]+1, 8))), n["id"]))
            if error:
                c.execute("UPDATE users SET dm_error=? WHERE id=?", (error, n["user_id"]))

    def queue_broadcast(self, actor, target, text):
        with self.db() as c:
            if target == "all":
                users = c.execute("SELECT id FROM users WHERE private_started=1 AND level IS NOT NULL").fetchall()
            else:
                self._event(c, int(target))
                users = c.execute("SELECT user_id FROM entries WHERE event_id=? AND status!='declined'", (int(target),)).fetchall()
            batch = f"broadcast:{actor}:{self.clock()}"
            for r in users:
                self.enqueue(c, f"{batch}:{r[0]}", r[0], text, "broadcast")
            self.audit(c, actor, "broadcast", [target, len(users)])
            return len(users)

    def backup(self, target):
        with sqlite3.connect(self.path) as src, sqlite3.connect(target) as dst:
            src.backup(dst)
