"""Telegram transport and Russian UI. Python 3.11+, standard library only."""
import argparse
import fcntl
import html
import json
import logging
import re
import unicodedata
import os
import secrets
import signal
import sqlite3
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
from urllib.parse import quote
import urllib.request
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from scoring import validate_scores
from moderation import ModerationUI
from format_rounds import KING_FIXED_LABEL
from round_admin import LiveRoundUI
from court_catalog import CourtCatalogUI, MAX_PHOTO_BYTES, crop_banner
from core import AED, LEVEL_BANDS, LEVEL_START_RATINGS, RuleError, Store, validate_payment_url, format_rating_delta, is_training

LOG = logging.getLogger("padel")
TZ = ZoneInfo("Asia/Dubai")
DEFAULT_LEVELS = list(LEVEL_START_RATINGS)
LABELS = {"confirmed": "Иду", "ready": "Жду место", "offered": "Предложено место",
          "unsure": "Думает", "declined": "Не иду"}
STATUSES = {"draft": "Черновик", "published": "Запись открыта", "closed": "Запись закрыта",
            "completed": "Завершён", "cancelled": "Отменён", "trash": "Корзина"}
FORMATS = ["Americano", "Mexicano", "Тренировка", "Матчи", "Парные", "Король корта", KING_FIXED_LABEL]
DAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
AVAIL_PERIODS = ("Утро", "День", "Вечер")
INCLUDED_OPTIONS = ("Вода", "Мячи", "Снеки", "Фрукты")
FIELDS = [
    ("photo", "Пришлите одну фотографию корта. Для черновика можно отправить «-»."),
    ("court", "Название корта (до 120 символов):"),
    ("format", "Выберите формат или введите свой (до 120 символов):"),
    ("start", "Дата и время начала по Дубаю: ДД.ММ.ГГГГ ЧЧ:ММ"),
    ("duration", "Продолжительность в минутах, например 90:"),
    ("capacity", "Максимум игроков: 4 / 8 / 12 / 16 / 20 / 24"),
    ("location", "Пришлите pin локации Telegram или https-ссылку на карту:"),
    ("price", "Стоимость с человека в AED, например 150 или 150.50:"),
    ("included", "Что включено (до 250 символов):"),
    ("levels", "Допустимые уровни через запятую или «-» для всех:"),
    ("close_at", "Окончание записи: ДД.ММ.ГГГГ ЧЧ:ММ. «-» — до начала игры."),
    ("payment_url", "Пришлите HTTPS-ссылку на оплату или выберите «Без ссылки»."),
    ("coach", "Введите имя тренера или выберите «Без тренера»."),
]


def esc(v):
    return html.escape(str(v), quote=True)


def telegram_length(text):
    return len(html.unescape(re.sub(r"<[^>]*>", "", text)).encode("utf-16-le")) // 2


def money(cents):
    return f"{cents / 100:.2f}"


def kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def player(r):
    # Public lists use plain profile names, without mentions or profile links.
    name = (r.get("nickname") or r.get("display") or "Игрок").replace("@", "＠")
    return esc(name) + " · " + esc(r.get("level") or "—")


class APIError(Exception):
    def __init__(self, code, description, retry_after=None):
        self.code, self.description, self.retry_after = code, description, retry_after
        super().__init__(f"Telegram {code}: {description}")


class Telegram:
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot" + token + "/"
        self.file_base = "https://api.telegram.org/file/bot" + token + "/"

    def call(self, method, **params):
        raw = json.dumps(params).encode()
        return self.request(method, raw, "application/json")

    def request(self, method, raw, content_type):
        req = urllib.request.Request(self.base + method, raw, {"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=40) as res:
                result = json.load(res)
        except urllib.error.HTTPError as exc:
            try:
                result = json.load(exc)
            except Exception:
                raise APIError(exc.code, "HTTP error") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            # Do not expose URLs containing the bot token.
            raise APIError(0, "Сетевая ошибка") from None
        if not result.get("ok"):
            raise APIError(result.get("error_code", 0), result.get("description", "Ошибка API"),
                           result.get("parameters", {}).get("retry_after"))
        return result["result"]

    def download_photo(self, file_id):
        meta = self.call("getFile", file_id=file_id)
        if meta.get("file_size", 0) > MAX_PHOTO_BYTES or not meta.get("file_path"):
            raise RuleError("Не удалось открыть фото. Пришлите изображение размером до 8 МБ.")
        try:
            with urllib.request.urlopen(self.file_base + quote(meta["file_path"], safe="/"), timeout=15) as response:
                raw = response.read(MAX_PHOTO_BYTES + 1)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RuleError("Не удалось скачать фото. Попробуйте отправить его ещё раз.") from None
        if len(raw) > MAX_PHOTO_BYTES:
            raise RuleError("Фото слишком большое. Пришлите изображение до 8 МБ.")
        return raw

    def send_banner(self, uid, jpeg):
        boundary = secrets.token_hex(24)
        chunks = []
        for key, value in (("chat_id", str(uid)), ("caption", "Предпросмотр шапки турнира · 1200 × 500")):
            chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n"
                           f"\r\n{value}\r\n").encode())
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                       'filename="court.jpg"\r\nContent-Type: image/jpeg\r\n\r\n').encode())
        chunks.extend((jpeg, f"\r\n--{boundary}--\r\n".encode()))
        return self.request("sendPhoto", b"".join(chunks), "multipart/form-data; boundary=" + boundary)

    def send(self, chat, text, keyboard=None, **extra):
        return self.call("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
                         link_preview_options={"is_disabled": True}, **({"reply_markup": keyboard} if keyboard else {}), **extra)


class App(LiveRoundUI, CourtCatalogUI, ModerationUI):
    def __init__(self, store, api, owner, admins=(), group=None, username=None, levels=None):
        self.s, self.api, self.owner = store, api, owner
        self.admins = set(admins) | {owner}
        self.s.setting("result_admins", sorted(self.admins))
        self.group = group
        self.username = username or "padel_escape_bot"
        self.levels = levels or DEFAULT_LEVELS

    def admin(self, uid):
        if uid not in self.admins:
            raise RuleError("Доступ только для администрации.")

    def group_id(self):
        g = self.s.get_setting("group_id", self.group)
        if not g:
            raise RuleError("Сначала владелец должен выполнить /bind в тестовой группе.")
        return int(g)

    def send(self, uid, text, keyboard=None):
        return self.api.send(uid, text, keyboard)

    def court_banner_photo(self, uid, file_id):
        self.admin(uid)
        original = self.api.download_photo(file_id)
        try:
            banner = crop_banner(original)
        except (OSError, ValueError, SyntaxError):
            raise RuleError("Не удалось обработать фото. Пришлите другое изображение.") from None
        result = self.api.send_banner(uid, banner)
        # Telegram may return several resolutions; retain the highest one to reuse in events.
        photos = result.get("photo") or []
        if not photos or not photos[-1].get("file_id"):
            raise RuleError("Шапка не сохранилась. Пришлите фото ещё раз.")
        return photos[-1]["file_id"]

    def menu(self, uid):
        rows = [[("Ближайшие турниры", "events"), ("Мои регистрации", "mine")],
                [("Моя очередь", "waiting"), ("Мой профиль", "profile")],
                [("Мой Рейтинг 🏆", "ranking:all:0"), ("Мои результаты", "history:0")],
                [("Моё время 🎾", "avail"), ("Хочу сыграть", "interest")]]
        if uid in self.admins:
            rows.append([("Админка", "admin")])
        return self.send(uid, "🎾 <b>PADEL ESCAPE</b>\nВыберите действие:", kb(rows))

    def profile(self, uid):
        u = self.s.user(uid)
        if not u or not u["level"]:
            return self.start_registration(uid)
        return self.send(uid, player(u) + f"\n🎾 Сыграно турниров: {self.s.tournaments_played(uid)}"
                         + "\n" + self.rating_profile_text(uid)
                         + "\nБуквенный уровень обновляется автоматически по текущему рейтингу после учтённых турниров.",
                         kb([[("Никнейм", "nickname"), ("Мои результаты", "history:0")],
                             [("Меню", "menu")]]))

    def private_panel(self, uid, text, rows, mid=None):
        if mid:
            return self.edit("editMessageText", chat_id=uid, message_id=mid, text=text,
                             parse_mode="HTML", reply_markup=kb(rows))
        return self.send(uid, text, kb(rows))

    def availability_panel(self, uid, step="days", days=None, periods=None, mid=None):
        if days is None:
            days, periods = self.s.player_availability(uid)
        if step == "days":
            daily = [(("✓ " if days & (1 << i) else "") + name,
                      f"avail:days:{days ^ (1 << i)}:{periods}") for i, name in enumerate(DAYS)]
            rows = [daily[i:i+2] for i in range(0, 7, 2)]
            rows.append([("Все дни", f"avail:days:127:{periods}")])
            if days:
                rows.append([("Далее →", f"avail:times:{days}:{periods}")])
            if self.s.player_availability(uid)[0]:
                rows.append([("Очистить расписание", "avail:clear:0:0")])
            text = "<b>Моё время 🎾</b>\nОтметьте все дни, когда обычно можете играть. Время укажете на следующем шаге."
        else:
            rows = [[(("✓ " if periods & (1 << i) else "") + name,
                      f"avail:times:{days}:{periods ^ (1 << i)}") for i, name in enumerate(AVAIL_PERIODS)]]
            if days and periods:
                rows.append([("Сохранить", f"avail:save:{days}:{periods}")])
            rows.append([("← Дни недели", f"avail:days:{days}:{periods}")])
            selected = ", ".join(name for i, name in enumerate(DAYS) if days & (1 << i))
            text = ("<b>Моё время 🎾</b>\n" + esc(selected) +
                    "\n\nВыберите один или несколько периодов для этих дней. Время по Дубаю:\n"
                    "Утро 06:00–12:00 · День 12:00–17:00 · Вечер 17:00–00:00.")
        rows.append([("В меню", "menu")])
        return self.private_panel(uid, text, rows, mid)

    def interest_days(self):
        today = datetime.fromtimestamp(self.s.clock(), TZ).date()
        return today, today + timedelta(days=1)

    def interest_panel(self, uid, mid=None):
        dates = [day.isoformat() for day in self.interest_days()]
        selected = self.s.play_interest_dates(uid, dates)
        rows = []
        for label, day in zip(("Сегодня", "Завтра"), dates):
            active = day in selected
            rows.append([(f"{'✓ ' if active else ''}{label} · {day[8:10]}.{day[5:7]}",
                          f"interest:set:{day}:{0 if active else 1}")])
        rows.append([("В меню", "menu")])
        text = ("<b>Хочу сыграть 🎾</b>\nМожно отметить оба дня по Дубаю. "
                "Нажмите повторно, чтобы убрать отметку.\n"
                "Запрос увидят только админы. Это не запись на турнир.")
        return self.private_panel(uid, text, rows, mid)

    def availability_admin(self, uid, parts, mid=None):
        self.admin(uid)
        tab = parts[1] if len(parts) > 1 else "week"
        today, tomorrow = self.interest_days()
        rows = [[("Неделя", "avadmin:week"), ("Сегодня", "avadmin:0:0"), ("Завтра", "avadmin:1:0")]]
        if tab == "week":
            total, summary = self.s.availability_summary()
            lines = ["<b>Доступность игроков 🎾</b>", f"Заполнили расписание: {total}",
                     "По Дубаю: утро / день / вечер", ""]
            lines += [f"{day}: <b>{a} / {b} / {c}</b>" for day, (a,b,c) in zip(DAYS, summary)]
        elif tab in ("0", "1"):
            day = (today,tomorrow)[int(tab)]
            count, page, pages, roster = self.s.play_interest_roster(day.isoformat(), int(parts[2]))
            lines = [f"<b>Хотят сыграть · {day:%d.%m}</b>", f"Игроков: {count}"]
            for player in roster:
                name = esc(player["name"][:60])
                username = esc((player["username"] or "")[:40])
                lines.append(f"• {name}" + (f" · @{username}" if username else ""))
            nav = []
            if page:
                nav.append(("←", f"avadmin:{tab}:{page-1}"))
            if page+1 < pages:
                nav.append(("→", f"avadmin:{tab}:{page+1}"))
            if nav:
                rows.append(nav)
        else:
            raise RuleError("Откройте статистику заново.")
        rows.append([("В админку", "admin")])
        return self.private_panel(uid, "\n".join(lines), rows, mid)

    def availability_callback(self, uid, parts, mid):
        action = parts[0]
        if action == "avadmin":
            return self.availability_admin(uid, parts, mid)
        if action == "interest":
            if len(parts) > 1:
                _, op, day, value = parts
                dates = {d.isoformat(): d for d in self.interest_days()}
                if op != "set" or value not in ("0","1"):
                    raise RuleError("Откройте запрос заново.")
                if day not in dates:
                    return self.interest_panel(uid, mid)
                expires = datetime.combine(dates[day] + timedelta(days=1), datetime.min.time(), TZ)
                if not self.s.user(uid).get("private_started"):
                    raise RuleError("Нажмите /start в личке бота.")
                self.s.set_play_interest(uid, day, value == "1", min(dates), self.admins, expires.timestamp(),
                                         kb([[("Кто хочет сыграть", "avadmin:week")]]))
            return self.interest_panel(uid, mid)
        if len(parts) == 1:
            return self.availability_panel(uid, mid=mid)
        _, step, d, p = parts
        days, periods = int(d), int(p)
        if not (0 <= days <= 127 and 0 <= periods <= 7):
            raise RuleError("Откройте расписание заново.")
        if step in ("days", "times"):
            return self.availability_panel(uid, step, days, periods, mid)
        if step not in ("save", "clear") or step == "save" and not (days and periods):
            raise RuleError("Выберите дни и периоды.")
        self.s.save_player_availability(uid, days if step == "save" else 0, periods if step == "save" else 0)
        result = "Расписание сохранено." if step == "save" else "Расписание очищено."
        return self.private_panel(uid, result, [[("Моё время 🎾", "avail"), ("В меню", "menu")]], mid)

    def public_roster(self, eid):
        return self.s.entries(eid) + [
            dict(user_id=None, full_name="", display=g["name"], level=None, status="confirmed", guest=True)
            for g in self.s.signup_guests(eid)
        ]

    def card_text(self, e, entries=None, organizer=False, budget=3600):
        raw = json.loads(e["data"])
        if budget <= 1024:
            e = {**e, **{key: ((e.get(key) or "")[:limit-1] + "…")
                         for key, limit in (("format", 48), ("court", 65), ("included", 120))
                         if len(e.get(key) or "") > limit}}
        entries = self.public_roster(e["id"]) if entries is None else entries
        n = sum(r["status"] == "confirmed" for r in entries)
        waiting = sum(r["status"] == "ready" for r in entries)
        unsure = sum(r["status"] == "unsure" for r in entries)
        no = sum(r["status"] == "declined" for r in entries)
        lines = [f"<b>PADEL ESCAPE{(' · ' + esc(e['format'])) if e.get('format') else ''}</b>"]
        details, venue, participation, signups = [], [], [], []
        checked = self.s.verified_level_ids()
        if organizer:
            lines.append(f"Код турнира: <code>T-{e['id']:05d}</code>")
        if e.get("start"):
            start = datetime.fromtimestamp(e["start"], TZ)
            details.append(f"📅 <b>{DAYS[start.weekday()]}, {start:%d.%m.%Y}</b>")
            end = start + timedelta(minutes=e.get("duration") or 0)
            hours = f"{start:%H:%M}" + (f"–{end:%H:%M}" if e.get("duration") else "")
            duration = f" · {e['duration']} мин" if e.get("duration") else ""
            details.append(f"🕒 <b>{hours}</b>{duration} · Дубай")
        elif e.get("duration"):
            details.append(f"Продолжительность: {e['duration']} мин")
        if e.get("court"):
            venue.append("📍 <b>" + esc(e["court"]) + "</b>")
        if e.get("location"):
            venue.append(f'<a href="{esc(e["location"])}">🗺 Открыть карту</a>')
        if raw.get("levels"):
            details.append("Уровни: " + esc(", ".join(e["levels"])))
        if raw.get("price") is not None:
            participation.append(f"💰 <b>{money(e['price'])} {esc(e.get('currency') or '')}</b> с человека")
        if e.get("included"):
            participation.append("✅ Включено: " + esc(e["included"]))
        if is_training(e):
            details.append("<b>Без рейтинга</b>")
            details.append("Тренер: " + esc(e["coach"][:48]) if e.get("coach") else "Без тренера")
            if e.get("capacity"):
                signups.append(f"👥 Мест: {e['capacity']}")
        elif e.get("capacity"):
            courts = e["capacity"] // 4
            court_label = "корт" if courts == 1 else "корта" if 2 <= courts <= 4 else "кортов"
            signups.append(f"👥 {e['capacity']} игроков · {courts} {court_label}")
        if raw.get("close_at"):
            close = datetime.fromtimestamp(e["close_at"], TZ).strftime("%d.%m %H:%M")
            signups.append(f"Запись до {close} (Дубай)")
        signups.append(f"<b>{STATUSES[e['status']]}</b>")
        if e["status"] not in ("draft", "trash"):
            signups.append(f"<b>Идут: {n}/{e['capacity']}</b>\nОчередь: {waiting} · Думает: {unsure} · Не идут: {no}")
        text = "\n\n".join("\n".join(block) for block in (lines, details, venue, participation, signups) if block)
        payment_note = ("\n\n<b>Запись строго после предоплаты ❗️</b>"
                        if self.payment_button(e) else "")
        # Keep full names in the paginated list; leave room for its pointer in photo captions.
        suffix = "\n… Полный список — по кнопке ниже."
        for title, states in (("Идут", ("confirmed",)), ("Очередь", ("ready",)), ("Думает", ("unsure",)), ("Не идут", ("declined",))):
            selected = [r for r in entries if r["status"] in states]
            if not selected:
                continue
            heading = f"\n\n<b>{title}</b>"
            for index, r in enumerate(selected, 1):
                compact = dict(r)
                compact["full_name"] = compact["full_name"][:30]
                compact["display"] = compact["display"][:30]
                if compact.get("nickname"):
                    compact["nickname"] = compact["nickname"][:30]
                label = (esc(compact["display"].replace("@", "＠")) + " · гость") if r.get("guest") else player(compact)
                if not r.get("guest") and (r["user_id"] in checked or (organizer and r["status"] == "confirmed")):
                    rating = self.s.rating_profile(r["user_id"])["rating"]
                    name = (compact.get("nickname") or compact.get("display") or "Игрок").replace("@", "＠")
                    label = f"{esc(name)} · {rating:.3f} {esc(compact.get('level') or '—')}"
                mark = " ☑️" if r["user_id"] in checked else ""
                line = f"\n{index}. {label}{mark}"
                if index == 1:
                    line = heading + line
                if r["status"] in ("unsure", "offered"):
                    line += " · " + LABELS[r["status"]]
                if telegram_length(text + line + suffix + payment_note) > budget:
                    return text + suffix + payment_note
                text += line
        return text + payment_note

    @staticmethod
    def payment_button(e):
        link = e.get("payment_url")
        if link and e["status"] in ("draft", "published", "closed"):
            return {"text": "💳 ОПЛАТИТЬ", "url": link, "style": "success"}

    def event_keyboard(self, eid, event=None):
        event = event if event is not None else self.s.event(eid)
        keyboard = kb([[("Иду", f"go:{eid}"), ("Не иду", f"no:{eid}"), ("Думаю", f"queue:{eid}")],
                  [("Списки игроков", f"list:{eid}:0")]])
        if button := self.payment_button(event):
            keyboard["inline_keyboard"].insert(0, [button])
        return keyboard

    def roster_text(self, eid, page=0):
        entries = self.public_roster(eid)
        pages = max(1, (len(entries) + 14) // 15)
        page = min(max(0, page), pages - 1)
        lines = [f"<b>Состав турнира</b> · {page+1}/{pages}"]
        selected = entries[page*15:(page+1)*15]
        checked = self.s.verified_level_ids()
        for index, r in enumerate(selected, page*15+1):
            label = esc(r["display"].replace("@", "＠")) + " · гость" if r.get("guest") else player(r)
            if r["user_id"] in checked:
                name = (r.get("nickname") or r.get("display") or "Игрок").replace("@", "＠")
                rating = self.s.rating_profile(r["user_id"])["rating"]
                label = f"{esc(name)} · {rating:.3f} {esc(r.get('level') or '—')} ☑️"
            lines.append(f"{index}. {label} — {LABELS[r['status']]}")
        if not entries:
            lines.append("Пока никто не записался.")
        rows = []
        nav = []
        if page:
            nav.append(("←", f"list:{eid}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"list:{eid}:{page+1}"))
        if nav:
            rows.append(nav)
        rows.append([("Открыть турнир", f"event:{eid}")])
        return "\n".join(lines), kb(rows)

    def send_photo_card(self, chat, event, keyboard):
        return self.api.call("sendPhoto", chat_id=chat, photo=event["photo"],
                             caption=self.card_text(event, budget=1024), parse_mode="HTML",
                             **({"reply_markup": keyboard} if keyboard else {}))

    def show_event(self, uid, eid):
        e = self.s.event(eid)
        if e["status"] in ("draft", "trash") and uid not in self.admins:
            raise RuleError("Турнир ещё не опубликован.")
        keyboard = self.event_keyboard(eid, e) if e["status"] not in ("draft", "trash") else (
            {"inline_keyboard": [[self.payment_button(e)]]} if self.payment_button(e) else None)
        if e.get("photo"):
            return self.send_photo_card(uid, e, keyboard)
        return self.send(uid, self.card_text(e), keyboard)

    def refresh(self):
        for e in self.s.events():
            if e["status"] in ("draft", "trash") or not e["dirty"]:
                continue
            try:
                group = self.group_id()
                eid = e["id"]
                keyboard = self.event_keyboard(eid, e)
                if not e["roster_msg"] and not e["photo_msg"] and e.get("photo"):
                    message = self.send_photo_card(group, e, keyboard)
                    with self.s.db() as c:
                        c.execute("UPDATE events SET roster_msg=?,photo_msg=?,dirty=0 WHERE id=?",
                                  (message["message_id"], message["message_id"], eid))
                    continue
                if e["roster_msg"] and e["roster_msg"] == e["photo_msg"]:
                    if e.get("photo"):
                        self.edit("editMessageMedia", chat_id=group, message_id=e["roster_msg"],
                                  media={"type":"photo","media":e["photo"],"caption":self.card_text(e,budget=1024),
                                         "parse_mode":"HTML"}, reply_markup=keyboard)
                        with self.s.db() as c:
                            c.execute("UPDATE events SET dirty=0 WHERE id=?", (eid,))
                    else:
                        # Telegram can't turn a photo message back into a text-only card.
                        message = self.send(group, self.card_text(e), keyboard)
                        with self.s.db() as c:
                            c.execute("UPDATE events SET roster_msg=?,photo_msg=NULL,dirty=0 WHERE id=?",
                                      (message["message_id"], eid))
                        try:
                            self.api.call("deleteMessage", chat_id=group, message_id=e["roster_msg"])
                        except APIError:
                            self.edit("editMessageReplyMarkup", chat_id=group, message_id=e["roster_msg"],
                                      reply_markup={"inline_keyboard":[]})
                    continue
                # Keep older two-message cards, and any pinned roster message, intact.
                if e.get("photo") and not e["photo_msg"]:
                    photo = self.api.call("sendPhoto", chat_id=group, photo=e["photo"])
                    with self.s.db() as c:
                        c.execute("UPDATE events SET photo_msg=? WHERE id=?", (photo["message_id"], eid))
                elif e.get("photo") and e["photo_msg"]:
                    self.edit("editMessageMedia", chat_id=group, message_id=e["photo_msg"],
                              media={"type": "photo", "media": e["photo"]})
                elif not e.get("photo") and e["photo_msg"]:
                    self.api.call("deleteMessage", chat_id=group, message_id=e["photo_msg"])
                    with self.s.db() as c:
                        c.execute("UPDATE events SET photo_msg=NULL WHERE id=?", (eid,))
                if not e["roster_msg"]:
                    r = self.send(group, self.card_text(e), keyboard)
                    with self.s.db() as c:
                        c.execute("UPDATE events SET roster_msg=?,dirty=0 WHERE id=?", (r["message_id"], eid))
                else:
                    self.edit("editMessageText", chat_id=group, message_id=e["roster_msg"],
                              text=self.card_text(e), parse_mode="HTML",
                              link_preview_options={"is_disabled": True}, reply_markup=keyboard)
                    with self.s.db() as c:
                        c.execute("UPDATE events SET dirty=0 WHERE id=?", (eid,))
            except (APIError, RuleError) as exc:
                LOG.warning("Card update failed for event %s: %s", e["id"], exc)

    def edit(self, method, **data):
        try:
            return self.api.call(method, **data)
        except APIError as exc:
            if exc.code == 400 and "message is not modified" in exc.description:
                return None
            raise

    def event_list(self, uid, mode, page=0):
        now = self.s.clock()
        events = []
        for e in self.s.events():
            if mode in ("admin_events", "drafts", "trash", "copy_events", "completed_events"):
                if ((mode == "drafts" and e["status"] == "draft") or
                    (mode == "trash" and e["status"] == "trash") or
                    (mode == "completed_events" and e["status"] == "completed") or
                    (mode == "copy_events" and e["status"] != "trash") or
                    (mode == "admin_events" and e["status"] in ("published", "closed"))):
                    events.append(e)
                continue
            if e["status"] not in ("published", "closed") or e["start"] + e["duration"]*60 <= now:
                continue
            en = self.s.entry(e["id"], uid)
            if mode == "mine" and (not en or en["status"] != "confirmed"):
                continue
            if mode == "waiting" and (not en or en["status"] != "ready"):
                continue
            events.append(e)
        pages = max(1, (len(events)+9)//10)
        page = min(max(page, 0), pages-1)
        rows = []
        for e in events[page*10:(page+1)*10]:
            dt = datetime.fromtimestamp(e["start"], TZ).strftime("%d.%m %H:%M") if e.get("start") else "Без даты"
            prefix = "copy" if mode == "copy_events" else "ae" if mode in ("admin_events", "drafts", "trash", "completed_events") else "event"
            ref = f"T-{e['id']:05d} · " if prefix != "event" else ""
            details = (" · " + (e.get("format") or "Без формата")[:18] + " · " + STATUSES[e["status"]]) if ref else ""
            rows.append([(f"{ref}{dt} · {(e.get('court') or 'Без названия')[:30]}{details}", f"{prefix}:{e['id']}")])
        nav = []
        if page:
            nav.append(("←", f"eventpage:{mode}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"eventpage:{mode}:{page+1}"))
        if nav:
            rows.append(nav)
        self.send(uid, f"Турниры · {page+1}/{pages}" if events else "В этом разделе пока нет турниров.", kb(rows))

    def start_registration(self, uid, pending=None):
        self.s.session(uid, {"kind": "register", "step": "level", "pending": pending})
        self.level_prompt(uid)

    def level_prompt(self, uid):
        self.send(uid, "Выберите свой стартовый уровень игры. Далее числовой рейтинг и буквенный уровень будут обновляться по результатам турниров.",
                  kb([[(f"{level} · {LEVEL_START_RATINGS[level]:.3f}", f"level_v2:{level}")] for i, level in enumerate(self.levels)]))

    def admin_menu(self, uid):
        self.admin(uid)
        self.send(uid, "<b>Административная панель</b>", kb([
            [("Корты", "courts"), ("Турниры", "admin_events")],
            [("Тренировка", "new_training")],
            [("Найти турнир по коду", "tsearch"), ("Найти игрока по коду", "psearch")],
            [("Черновики", "drafts"), ("Корзина", "trash")],
            [("Завершённые / результаты", "completed_events")],
            [("Копировать турнир", "copy_events")],
            [("Участники", "users:0"), ("Сводка", "tasks")],
            [("Доступность и запросы 🎾", "avadmin:week")],
            [("Рассылка", "broadcast"), ("Закреп регистрации", "registration_post")],
            [("Настройки", "settings"), ("Как считается рейтинг", "rating_rules")],
            *([[("Антиспам", "spam")]] if uid == self.owner else []),
        ]))

    def admin_event(self, uid, eid):
        self.admin(uid)
        e = self.s.event(eid)
        if e["status"] in ("draft", "trash"):
            rows = ([[("Продолжить", f"edit:{eid}"), ("Предпросмотр", f"preview:{eid}")],
                     [("Ссылка на оплату", f"edit_pay_url:{eid}")],
                     [("Опубликовать", f"publish:{eid}"), ("В корзину", f"trash_draft:{eid}")],
                      [("Добавить гостя без регистрации", f"signup_guest:{eid}"), ("Гости", f"signup_guests:{eid}")]]
                    if e["status"] == "draft" else
                    [[("Восстановить", f"restore_draft:{eid}"), ("Удалить навсегда", f"delete_draft:{eid}")]])
            self.send(uid, self.card_text(e, organizer=True), kb(rows))
            return
        if e["status"] == "completed" and is_training(e):
            self.send(uid,self.card_text(e,organizer=True) + "\n\nТренировка завершена. Рейтинг не начислялся.",
                      kb([[("Игроки / оплаты", f"participants:{eid}:0"), ("Повторить тренировку", f"repeat:{eid}")],
                          [("Завершённые", "completed_events")]]))
            return
        if e["status"] == "completed":
            places = self.s.results(eid)
            label = "Изменить результаты" if places else "Ввести результаты"
            self.send(uid, self.card_text(e, organizer=True))
            self.send(uid, self.results_text(eid, places), kb([
                [(label, f"complete:{eid}")],
                [("Игроки / оплаты", f"participants:{eid}:0"), ("Повторить турнир", f"repeat:{eid}")],
                *([[("Раунды и счёт", f"lr_hub:{eid}")]] if self.live_format(e) else []),
                [("Срок оплаты", f"pay_setup:{eid}"), ("Завершённые турниры", "completed_events")],
                *([] if places else [[("Внести пропущенного игрока", f"add:{eid}")]])]))
            return
        entries = self.s.entries(eid)
        active = [r for r in entries if r["status"] == "confirmed"]
        paid = [r for r in active if r["paid"]]
        received = sum(r["paid_amount"] for r in entries if r["paid"])
        remaining = sum(e["price"] for r in active if not r["paid"])
        other_paid = sum(r["paid"] and r["status"] != "confirmed" for r in entries)
        self.send(uid, self.card_text(e, organizer=True) +
                  f"\n\n<b>Только для администрации</b>\nОплатили: {len(paid)} из {len(active)}"
                  f"\nПолучено (включая отмены): {money(received)} {esc(e['currency'])}"
                  f"\nОсталось по текущему составу: {money(remaining)} {esc(e['currency'])}"
                  f"\nОплаты вне основного состава для проверки: {other_paid}",
                  kb([
                      [("Предпросмотр", f"preview:{eid}"), ("Редактировать", f"edit:{eid}")],
                      *([[("Ссылка на оплату", f"edit_pay_url:{eid}")]] if e["status"] in ("published", "closed") else []),
                      [("Игроки / оплаты", f"participants:{eid}:0"), ("Повторить турнир", f"repeat:{eid}")],
                      [("Опубликовать", f"publish:{eid}"), ("Закрыть запись", f"close:{eid}")],
                      *([[("Раунды и счёт", f"lr_hub:{eid}")]] if self.live_format(e) and e["status"] in ("published", "closed") else []),
                      [(("Завершить тренировку", f"finish_training:{eid}") if is_training(e) else
                         ("Завершить", f"complete:{eid}")), ("Отменить", f"cancel_event:{eid}")],
                      [("Рассылка игрокам", f"broadcast_event:{eid}"), ("Закрепить", f"pin:{eid}")],
                      [("Добавить игрока", f"add:{eid}")],
                      *([[("Добавить гостя без регистрации", f"signup_guest:{eid}"), ("Гости", f"signup_guests:{eid}")]]
                         if e["status"] in ("published", "closed") else []),
                      *([[("Срок оплаты", f"pay_setup:{eid}")]] if e["status"] in ("published", "closed") else []),
                  ]))

    def payment_timer_callback(self, uid, parts):
        eid = int(parts[1])
        timer = self.s.payment_timer(eid)
        if parts[0] == "pay_setup":
            if self.s.event(eid)["status"] not in ("published", "closed", "completed"):
                raise RuleError("Срок оплаты доступен только для опубликованного или проведённого турнира.")
            if timer and timer["state"] in ("armed", "expired"):
                due = datetime.fromtimestamp(timer["due"], TZ).strftime("%d.%m %H:%M")
                status = f"Срок оплаты: {due} (Дубай)." if timer["state"] == "armed" else "Срок оплаты истёк. Организатор таймера может выбрать действие в уведомлении."
                self.send(uid, status, kb([[("К турниру", f"ae:{eid}")]]))
                return
            version = timer["version"] if timer else 0
            prompt = "Напомнить вам по истечении срока оплаты через…"
            action = "start"
        else:
            version = int(parts[2])
            action = parts[3]
            if action != "more":
                if action not in ("start", "extend", "remind", "skip"):
                    raise RuleError("Кнопка устарела.")
                hours = int(parts[4]) if action in ("start", "extend") else None
                due = self.s.payment_timer_action(uid, eid, version, action, hours)
                if action in ("start", "extend"):
                    until = datetime.fromtimestamp(due, TZ).strftime("%d.%m %H:%M")
                    response = f"Срок оплаты: {until} (Дубай). Тогда бот напомнит вам, а не игрокам."
                elif action == "remind":
                    response = "Запрошено личное напоминание только подтвердившим участие без отметки об оплате."
                else:
                    response = "Пропущено. Игрокам ничего не отправлено."
                self.send(uid, response, kb([[("К турниру", f"ae:{eid}")]]))
                return
            if (not timer or timer["version"] != version or timer["admin_id"] != uid or
                    timer["state"] != "expired" or self.s.event(eid)["status"] not in ("published", "closed", "completed")):
                raise RuleError("Кнопка устарела или предназначена другому администратору.")
            prompt = "На сколько продлить срок оплаты с этого момента?"
            action = "extend"
        self.send(uid, f"Турнир T-{eid:05d}. {prompt}",
                  kb([[(f"{hours} ч", f"pay:{eid}:{version}:{action}:{hours}") for hours in (1, 2, 3, 4)],
                      [("К турниру", f"ae:{eid}")]]))

    @staticmethod
    def player_search_key(text):
        normalized = unicodedata.normalize("NFKC", text or "").casefold().replace("ё", "е")
        return " ".join(normalized.replace("@", " ").split())

    def users_page(self, uid, page, eid=None, search=None):
        self.admin(uid)
        if eid is None:
            rows = self.s.admin_player_roster()
        else:
            rows = self.s.entries(eid)
        if search:
            terms = self.player_search_key(search["query"]).split()
            matches = []
            for row in rows:
                fields = [self.player_search_key(row.get(key)) for key in ("nickname","display","full_name","username")]
                if all(any(term in field for field in fields) for term in terms):
                    query = " ".join(terms)
                    quality = 0 if query in fields else 1 if any(field.startswith(query) for field in fields) else 2
                    label = next((field for field in fields if field), "")
                    matches.append((quality,label,row["id"],row))
            rows = [item[3] for item in sorted(matches, key=lambda item: item[:3])]
        pages = max(1, (len(rows)+9)//10)
        page = min(max(page, 0), pages-1)
        checked = self.s.verified_level_ids() if eid is not None else set()
        buttons = [[("Найти игрока", "users_search")]] if eid is None else []
        for r in rows[page*10:(page+1)*10]:
            rid = r.get("user_id", r.get("id"))
            label = (r.get("nickname") or r.get("full_name") or r.get("username") or r["display"])[:35]
            if search and r.get("username"):
                label = label[:27] + " · @" + r["username"][:24]
            elif search and r.get("nickname") and r.get("display") and r["display"] != r["nickname"]:
                label = label[:27] + " · " + r["display"][:24]
            if eid is None:
                rank = f"{r['rank']}." if r["rank"] is not None else "—"
                if not search:
                    label = label[:24]
                active = "🟢 " if r["upcoming"] else ""
                mark = " ☑️" if r["verified"] else ""
                label = f"{rank} {active}{label} · {r['rating']:.3f} {r.get('level') or '—'}{mark}"
                action = f"person:{rid}" if search else f"person:{rid}:{page}"
            else:
                rating = self.s.rating_profile(rid)
                mark = " ☑️" if rid in checked else ""
                paid = "✓ Оплачено" if r["paid"] else "Не оплачено"
                label = f"{label} · {rating['rating']:.3f} {rating.get('level') or '—'}{mark} · {paid}"
                action = f"participant:{eid}:{rid}"
            buttons.append([(label, action)])
        nav = []
        target = f"users_search_page:{search['token']}" if search else "users" if eid is None else f"participants:{eid}"
        if page:
            nav.append(("←", f"{target}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"{target}:{page+1}"))
        if nav:
            buttons.append(nav)
        if search:
            self.s.session(uid,{**search, "page":page})
            text = f"Поиск: <b>{esc(search['query'])}</b> · найдено: {len(rows)}"
            if rows:
                text += f" · страница {page+1}/{pages}"
            else:
                text += "\nПопробуйте другую часть имени. Видны только зарегистрированные в боте."
            buttons.append([("Все участники", "users:0")])
        else:
            text = f"Участники · {page+1}/{pages} · всего {len(rows)}"
            if eid is None:
                count = sum(bool(r["upcoming"]) for r in rows)
                text += f"\n🟢 Записаны на будущие игры: {count} · — пока без места в рейтинге."
        self.send(uid, text, kb(buttons))

    def withdraw_prompt(self, uid, eid, target):
        self.admin(uid)
        expected = self.s.withdraw_preview(eid, target)
        token = secrets.token_hex(4)
        profile = self.s.user(target)
        self.pause_wizard(uid)
        self.s.session(uid, {"kind":"withdraw_review","token":token,"eid":eid,
                              "target":target,"expected":expected})
        text = f"Снять игрока {player(profile)} с турнира T-{eid:05d}? Место освободится."
        if expected[3]:
            text += "\nОтметка об оплате сохранится для проверки. Возврат не производится автоматически."
        self.send(uid, text, kb([[("Подтвердить снятие", f"withdraw_yes:{token}"),
                                 ("Отмена", f"withdraw_no:{token}")]]))

    def person(self, uid, target, eid=None, return_page=None):
        self.admin(uid)
        u = self.s.user(target)
        if not u:
            raise RuleError("Игрок не найден.")
        checked = target in self.s.verified_level_ids()
        text = player(u)
        text += f"\n🎾 Сыграно турниров: {self.s.tournaments_played(target)}"
        text += "\n" + self.rating_profile_text(target, checked=checked)
        rows = [[("Изменить уровень", f"changelevel:{target}:{eid or 0}")]]
        if u.get("level"):
            current_level = self.s.rating_profile(target)["level"]
            back = f":{return_page}" if return_page is not None else ""
            rows.append([("Снять подтверждение уровня" if checked else "☑️ Подтвердить уровень",
                          f"verify_level:{target}:{current_level}:{int(not checked)}:{eid or 0}{back}")])
        group = self.s.get_setting("group_id", self.group)
        if group and checked:
            rows.append([("Тег уровня в чате · тест", f"tag_level_test:{target}")])
        if group and self.s.roster_level_tag(int(group), target):
            rows.append([("Убрать тестовый тег из чата", f"tag_level_clear:{target}")])
        if u["dm_error"]:
            text += "\n⚠ Личные сообщения не доставлены."
        if eid is not None:
            en = self.s.entry(eid, target)
            if not en:
                raise RuleError("Нет записи игрока.")
            text += f"\nСтатус: {LABELS[en['status']]}\nОплата: " + ("Оплачено" if en["paid"] else "Не оплачено")
            event = self.s.event(eid)
            rows += [[("Оплачено", f"paid:{eid}:{target}:1"), ("Не оплачено", f"paid:{eid}:{target}:0")],
                     [("В основной состав", f"move:{eid}:{target}:go")]]
            if en["status"] == "confirmed":
                if event["status"] in ("published", "closed"):
                    rows += [[("Снять с турнира", f"withdraw:{eid}:{target}"),
                              ("Статус «Думает»", f"move:{eid}:{target}:queue")]]
            else:
                rows += [[("Статус «Думает»", f"move:{eid}:{target}:queue"), ("Не идёт", f"move:{eid}:{target}:no")]]
            if en["status"] == "confirmed":
                if not self.s.results(eid) and self.s.event(eid)["status"] in ("published","closed","completed"):
                    rows += [[("Заменить игрока", f"rstart:{eid}:{target}")]]
        s = self.s.session(uid) if eid is None else None
        if return_page is not None:
            rows.append([("К участникам", f"users:{return_page}")])
        elif s and s.get("kind") == "users_search" and s.get("query"):
            rows.append([("К результатам поиска", f"users_search_page:{s['token']}:{s.get('page',0)}")])
        self.send(uid, text, kb(rows))

    def personal_history(self, uid, page=0):
        history = self.s.player_history(uid, page)
        lines = [f"<b>Мои результаты 🎾</b> · {history['page']+1}/{history['pages']}"]
        if not history["rows"]:
            lines.append("История появится после того, как администратор подтвердит ваши итоговые места в турнире.")
        for row in history["rows"]:
            date = datetime.fromtimestamp(row["start"], TZ).strftime("%d.%m.%Y") if row["start"] else "Без даты"
            delta = format_rating_delta(row["delta"])
            label = esc(row["format"][:40])
            court = " · " + esc(row["court"][:40]) if row["court"] else ""
            lines.append(f"\n<b>{date} · {label}</b>{court}\n"
                         f"Место: {row['place']} из {row['participants']}\n"
                         f"Рейтинг: {row['before_rating']:.3f} → {row['after_rating']:.3f} ({delta}) · {esc(row['level'])}")
        rows = []
        nav = []
        if history["page"]:
            nav.append(("←", f"history:{history['page']-1}"))
        if history["page"]+1 < history["pages"]:
            nav.append(("→", f"history:{history['page']+1}"))
        if nav:
            rows.append(nav)
        rows.append([("Мой профиль", "profile"), ("Меню", "menu")])
        self.send(uid, "\n".join(lines), kb(rows))

    def rating_profile_text(self, uid, checked=False):
        rating = self.s.rating_profile(uid)
        level = esc(rating.get("level") or "—")
        text = f"Мой Рейтинг 🏆: {rating['rating']:.3f}"
        if checked:
            text += f" {level} ☑️"
        ref = self.s.player_ref(uid)
        if ref:
            text += f"\nКод игрока: <code>{ref}</code>"
        if not checked:
            text += "\nУровень игры: " + level
        if rating["rank"] is not None:
            text += f"\n📊 Место в группе: {rating['rank']}"
            delta = rating["last_delta"]
            text += f"\nПоследний турнир: {format_rating_delta(delta)}"
        text += f"\n🏆 Побед: {rating['wins']} · Турниров в рейтинге: {rating['rated_events']}"
        if rating["seed_pending"]:
            text += "\n⚠ Уровень C− больше не используется. Обратитесь к администратору для уточнения уровня и стартового рейтинга."
        if rating["rated_events"] < 3:
            text += "\nПредварительный рейтинг: первые 3 турнира."
        return text

    def ranking(self, chat, level="all", page=0):
        if level != "all" and level not in self.levels:
            raise RuleError("Неизвестный уровень фильтра.")
        players = self.s.leaderboard(None if level == "all" else level)
        pages = max(1, (len(players)+9)//10)
        page = min(max(page, 0), pages-1)
        text = [f"<b>Мой Рейтинг 🏆 · {esc(level) if level != 'all' else 'Все уровни'}</b>",
                f"Страница {page+1}/{pages} · без срока действия"]
        checked = self.s.verified_level_ids()
        for i, player in enumerate(players[page*10:(page+1)*10], start=page*10+1):
            name = player["display"].replace("@", "＠")[:40]
            flag = " · предвар." if player["rated_events"] < 3 else ""
            mark = " ☑️" if player["user_id"] in checked else ""
            text.append(f"{i}. {esc(name)} · <b>{player['rating']:.3f}</b> · {esc(player.get('level') or '—')}{mark}{flag}")
        if not players:
            text.append("Пока нет результатов. Рейтинг появится после подтверждения итогов турнира.")
        rows = [[("Все", "ranking:all:0")]]
        filters = [(value, f"ranking:{value}:0") for value in self.levels]
        rows += [filters[i:i+4] for i in range(0, len(filters), 4)]
        nav = []
        if page:
            nav.append(("←", f"ranking:{level}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"ranking:{level}:{page+1}"))
        if nav:
            rows.append(nav)
        if chat in self.admins:
            rows.append([("Как считается рейтинг", "rating_rules")])
        self.send(chat, "\n".join(text), kb(rows))

    def rating_rules(self, chat):
        self.admin(chat)
        seeds = "; ".join(f"{name} — {seed:.3f}" for name, _, seed in LEVEL_BANDS)
        thresholds = "; ".join(f"{name} от {minimum:.3f}" for name, minimum, _ in LEVEL_BANDS)
        self.send(chat, "<b>Как считается рейтинг</b>\n"
                  f"Старт по уровню: {seeds}.\n"
                  "Срока действия и сезонного обнуления нет.\n"
                  "По местам или итоговым очкам бот сравнивает вас со всем составом по рейтингу до игры. В режиме очков учитывается относительная разница итогов, а в режиме раундов — состав сыгравших пар и счёт.\n"
                  "В новых турнирах со счётом по раундам, победа в раунде даёт положительный вклад, поражение — отрицательный. Разница в счёте меняет величину, а не знак. "
                  "Сила соперников по-прежнему влияет на прибавку. Первое место в новом рейтинговом турнире даёт не меньше +0.020, в том числе при общем первом месте.\n"
                  "Для новых результатов во всех форматах: максимум ±0.25 за каждый из первых 3 рейтинговых турниров и ±0.15 далее. Рейтинг не опускается ниже нуля; бонуса за участие нет.\n"
                  "Ничья даёт сигнал 0.50. При вводе только мест или сумм очков обработка не менялась. Старые турниры сохраняют прежнюю формулу.\n"
                  "При исправлении старых результатов пересчитывается вся последующая история, без повторных начислений.\n"
                  f"После учтённых турниров буквенный уровень определяется текущим рейтингом: {thresholds}.\n"
                  "В промежутках до следующего порога сохраняется нижняя категория. Это внутренняя шкала сообщества.")

    def results_text(self, eid, places, include_rating=True):
        names = {r["user_id"]: r["display"] for r in self.s.entries(eid)}
        if not places:
            return "<b>Итоговые места пока не указаны.</b>"
        rows = ["<b>🏆 Результаты турнира</b>"]
        changes = self.s.event_rating_changes(eid) if include_rating else {}
        for uid, place in sorted(places.items(), key=lambda item: (item[1], item[0])):
            name = names.get(uid, "Игрок").replace("@", "＠")
            short = name
            while len(esc(short)) > 70:
                short = short[:-1]
            label = esc(short) + ("…" if short != name else "")
            line = f"{place} место — {label}"
            if uid in changes:
                history = changes[uid]
                delta = history["delta"]
                line += f" · {history['after_rating']:.3f} ({format_rating_delta(delta)})"
            rows.append(line)
        return "\n".join(rows)

    def start_results(self, uid, eid):
        self.admin(uid)
        e = self.s.event(eid)
        if is_training(e):
            raise RuleError("Тренировка не влияет на рейтинг. Используйте «Завершить тренировку».")
        if e["status"] not in ("published", "closed", "completed"):
            raise RuleError("Этот турнир нельзя завершить или изменить его результаты.")
        self.pause_wizard(uid)
        participants = [r["user_id"] for r in self.s.entries(eid) if r["status"] == "confirmed"]
        previous = self.s.results(eid)
        self.results_prompt(uid, {"kind": "results", "eid": eid, "participants": participants,
                                 "places": {str(k):v for k,v in previous.items()},
                                 "previous": {str(k):v for k,v in previous.items()},
                                 "previous_scoring": self.s.get_setting(f"event_scoring:{eid}"), "index": 0})

    def results_prompt(self, uid, session):
        import secrets
        session["token"] = secrets.token_hex(4)
        token = session["token"]
        eid = session["eid"]
        participants = session["participants"]
        index = session["index"]
        rows = []
        if index < len(participants):
            names = {r["user_id"]: r["display"] for r in self.s.entries(eid)}
            target = participants[index]
            text = (f"🏆 Турнир T-{eid:05d} · итоги {index+1}/{len(participants)}\n"
                    f"Какое место занял(а) {esc(names.get(target, 'Игрок'))}?\n"
                    "Выберите кнопку или введите номер места сообщением.\n"
                    "Одинаковые места допустимы, например для игроков одной пары.")
            options = [(str(n), f"placing:{token}:{n}") for n in range(1, len(participants)+1)]
            rows = [options[i:i+4] for i in range(0, len(options), 4)]
            if str(target) in session["places"]:
                text += f"\nСохранённое в форме место: {session['places'][str(target)]}"
        else:
            places = {int(k):v for k,v in session["places"].items()}
            text = f"Турнир T-{eid:05d} · проверьте итоговые места\n\n" + self.results_text(eid, places, include_rating=False)
            if session.get("scoring"):
                config = session["scoring"]
                label = "итоговые очки (равное число игр)" if config["mode"] == "points" else "фактические пары и счёт"
                text += f"\n\nРейтинг: {label} · строк: {len(config['rows'])}."
                names = {r["user_id"]: r["display"] for r in self.s.entries(eid)}
                if config["mode"] == "points":
                    numbers = {player_id:i for i,player_id in enumerate(participants, 1)}
                    for player_id, total in sorted(config["rows"], key=lambda row: (-row[1], row[0])):
                        text += f"\n{numbers[player_id]}. {esc(names.get(player_id, 'Игрок')[:28])}: {total}"
                else:
                    numbers = {player_id:i for i,player_id in enumerate(participants, 1)}
                    for a,b,c,d,x,y in config["rows"][:6]:
                        text += f"\n{numbers[a]}+{numbers[b]} — {numbers[c]}+{numbers[d]}: {x}:{y}"
                    if len(config["rows"]) > 6:
                        text += f"\nПоказаны первые 6 из {len(config['rows'])} раундов."
            text += "\n\nПодтверждение сохранит результаты и завершит турнир."
            rows.append([("Подтвердить результаты", f"results_save:{token}")])
        if not session["previous"] or self.s.get_setting(f"event_scoring:{eid}"):
            rows.append([("Итоговые очки", f"results_scores:{token}:points"),
                         ("Счёт раундов / пар", f"results_scores:{token}:rounds")])
        if index > 0:
            rows.append([("Назад", f"results_back:{token}")])
        rows.append([("Отмена", f"results_cancel:{token}")])
        self.s.session(uid, session)
        self.send(uid, text, kb(rows))

    def results_session(self, uid, token=None):
        self.admin(uid)
        session = self.s.session(uid)
        if not session or session.get("kind") != "results" or (token and session.get("token") != token):
            raise RuleError("Эта форма результатов устарела. Откройте турнир в админке заново.")
        return session

    def record_place(self, uid, session, place):
        count = len(session["participants"])
        if not 1 <= place <= count or session["index"] >= count:
            raise RuleError(f"Введите номер места от 1 до {count}.")
        target = session["participants"][session["index"]]
        session["places"][str(target)] = place
        session["index"] += 1
        self.results_prompt(uid, session)

    @staticmethod
    def legacy_wizard_index(index):
        # The old currency step (index 8) now resumes at Included.
        return min(len(FIELDS) - 1, index - 1 if index > 8 else index)

    def upgrade_wizard(self, session):
        if session.get("wizard_version") != 2:
            if session.get("token"):
                session["index"] = self.legacy_wizard_index(session["index"])
            session["wizard_version"] = 2
        eid = session.get("eid")
        if eid is None or self.s.event(eid)["status"] == "draft":
            session["data"]["currency"] = AED

    @staticmethod
    def included_items(data):
        return [part.strip() for part in (data.get("included") or "").split(",") if part.strip()]

    def persist_wizard(self, uid, session):
        self.upgrade_wizard(session)
        # New drafts live in events; edits of published cards are staged in durable sessions.
        eid = session.get("eid")
        if eid is None or self.s.event(eid)["status"] == "draft":
            session["eid"] = self.s.save_event(uid, session["data"], eid)
            self.s.setting(f"draft_field:{session['eid']}", FIELDS[min(session["index"], len(FIELDS) - 1)][0])
        self.s.session(uid, session)

    def pause_wizard(self, uid):
        session = self.s.session(uid)
        if session and session.get("kind") == "wizard":
            eid = session.get("eid")
            if eid and self.s.event(eid)["status"] != "draft":
                session["eid"] = None
            self.persist_wizard(uid, session)
            self.send(uid, f"Черновик №{session['eid']} сохранён. Продолжить можно в разделе «Черновики».")
        self.s.session(uid, clear=True)

    def wizard_prompt(self, uid, session, preserve_token=False):
        import secrets
        self.upgrade_wizard(session)
        index = session["index"]
        coach_step = len(FIELDS)-1
        if index == coach_step and not is_training(session["data"]):
            index += 1
            session["index"] = index
        if index >= len(FIELDS):
            try:
                self.save_wizard(uid, session)
            except RuleError as exc:
                session["index"] = coach_step if is_training(session["data"]) else coach_step-1
                self.send(uid, esc(str(exc)))
                self.wizard_prompt(uid, session)
            return
        key, prompt = FIELDS[index]
        prompt = prompt.replace(" Для черновика можно отправить «-».", "")
        if key == "capacity" and is_training(session["data"]):
            prompt = "Сколько участников может записаться на тренировку? От 1 до 24."
        if key == "price" and session["data"].get("currency", AED) != AED:
            prompt = f"Стоимость с человека в {esc(session['data']['currency'])} (валюта существующего турнира):"
        if key == "levels":
            prompt = "Отметьте допустимые уровни. Повторное нажатие снимает отметку. Затем нажмите «Готово»."
        if key == "close_at":
            prompt = "Окончание записи по Дубаю: ДД.ММ.ГГГГ ЧЧ:ММ. Пропуск — запись до начала игры."
        token = session.get("token") if preserve_token else secrets.token_hex(4)
        session["token"] = token
        session["level_catalog"] = "v3"
        rows = []
        if key == "levels":
            selected = session["data"].get("levels") or []
            rows = [[(("✅ " if level in selected else "") + level, f"wiz:{token}:level:{i}")]
                    for i, level in enumerate(self.levels)]
        elif key == "included":
            selected = self.included_items(session["data"])
            rows = [[(("✅ " if value in selected else "") + value, f"wiz:{token}:included:{i}")]
                    for i, value in enumerate(INCLUDED_OPTIONS)]
        else:
            options = {"format": FORMATS,
                       "duration": [60, 90, 120], "capacity": [4, 8, 12, 16, 20, 24],
                       "price": [100, 150, 200]}.get(key, [])
            rows = [[(str(value), f"wiz:{token}:value:{i}")] for i, value in enumerate(options)]
        if key == "capacity" and is_training(session["data"]):
            rows = [[(str(v),f"wiz:{token}:value:{i}") for i,v in enumerate((1,2,3,4,6,8,12))]]
        if key in ("levels", "included") or key in session["data"]:
            label = "Оставить ссылку" if key == "payment_url" else "Готово"
            rows.append([(label, f"wiz:{token}:done")])
        skip_label = {"payment_url":"Без ссылки","coach":"Без тренера"}.get(key,"Пропустить")
        rows.append([(skip_label, f"wiz:{token}:skip"),
                     ("Назад", f"wiz:{token}:back")])
        rows.append([("Сохранить и выйти", f"wiz:{token}:cancel")])
        if session["data"].get(key) is not None and key != "photo":
            value = session["data"][key]
            if key in ("start", "close_at") and value:
                value = datetime.fromtimestamp(value, TZ).strftime("%d.%m.%Y %H:%M")
            prompt += "\nСохранено: " + (f'<a href="{esc(value)}">проверить ссылку</a>'
                                           if key == "payment_url" else esc(value))
        self.persist_wizard(uid, session)
        count = len(FIELDS) if is_training(session["data"]) else len(FIELDS)-1
        text = f"Шаг {index+1}/{count}\n{prompt}\nМожно ввести свой вариант сообщением."
        mid = session.get("prompt_mid")
        if mid:
            try:
                self.edit("editMessageText", chat_id=uid, message_id=mid, text=text,
                          parse_mode="HTML", reply_markup=kb(rows))
                return
            except APIError as exc:
                if exc.code != 400:
                    raise
        result = self.send(uid, text, kb(rows))
        session["prompt_mid"] = result["message_id"]
        self.s.session(uid, session)

    def wizard_callback(self, uid, parts):
        self.admin(uid)
        session = self.s.session(uid)
        if not session or session.get("kind") != "wizard" or session.get("token") != parts[1]:
            raise RuleError("Эта кнопка устарела. Используйте последнее сообщение мастера.")
        if session.get("wizard_version") != 2:
            self.wizard_prompt(uid, session)
            return
        key = FIELDS[session["index"]][0]
        action = parts[2]
        if action == "cancel":
            self.pause_wizard(uid)
            self.admin_menu(uid)
            return
        if action == "back":
            session["index"] = max(0, session["index"] - 1)
        elif action in ("level", "included"):
            if action == "level" and session.get("level_catalog") != "v3":
                raise RuleError("Список уровней обновлён. Откройте черновик в админке заново.")
            options = self.levels if action == "level" else INCLUDED_OPTIONS
            if key != ("levels" if action == "level" else "included"):
                raise RuleError("Кнопка не относится к текущему шагу.")
            value = options[int(parts[3])]
            selected = (list(session["data"].get("levels") or []) if action == "level"
                        else self.included_items(session["data"]))
            selected.remove(value) if value in selected else selected.append(value)
            if action == "level":
                session["data"]["levels"] = [v for v in self.levels if v in selected]
            else:
                session["data"]["included"] = ", ".join(selected)
        else:
            if action == "skip":
                session["data"].pop(key, None)
            elif action == "value":
                options = {"format": FORMATS,
                           "duration": [60, 90, 120], "capacity": [4, 8, 12, 16, 20, 24],
                           "price": [100, 150, 200]}[key]
                if key == "capacity" and is_training(session["data"]):
                    options=(1,2,3,4,6,8,12)
                session["data"][key] = self.parse_field(key, {"text": str(options[int(parts[3])])}, session["data"])
            elif action == "done":
                if key == "levels":
                    session["data"].setdefault("levels", [])
                elif key == "included":
                    session["data"].setdefault("included", "")
                elif key not in session["data"]:
                    raise RuleError("Сначала введите значение или нажмите «Пропустить».")
            else:
                raise RuleError("Неизвестная кнопка.")
            session["index"] += 1
        self.wizard_prompt(uid, session, preserve_token=action in ("level", "included"))

    def repeat_prompt(self, uid, session):
        session["data"]["currency"] = AED
        token = secrets.token_hex(4)
        session["token"] = token
        prefix = f"rep:{token}"
        step = session["step"]
        if step == "date":
            text = ("🔁 <b>Повторить турнир</b>\nВыберите дату по Дубаю или введите вручную. "
                    "Игроки, очередь, оплаты и результаты не переносятся.")
            today = datetime.fromtimestamp(self.s.clock(), TZ).date()
            days = [today + timedelta(days=i) for i in range(14)]
            short = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
            buttons = [(f"{d:%d.%m} {short[d.weekday()]}", f"{prefix}:day:{d:%Y-%m-%d}") for d in days]
            rows = [buttons[i:i+3] for i in range(0, len(buttons), 3)]
            rows.append([("Ввести вручную", f"{prefix}:manual")])
        elif step == "manual":
            text = "Введите дату и время начала по Дубаю: ДД.ММ.ГГГГ ЧЧ:ММ."
            rows = [[("Назад к выбору даты", f"{prefix}:back")]]
        elif step == "time":
            date = datetime.strptime(session["date"], "%Y-%m-%d")
            old_time = session["old_time"]
            text = f"Дата: <b>{date:%d.%m.%Y}</b> · Дубай. Введите время начала (ЧЧ:ММ)."
            rows = []
            old_dt = datetime.strptime(f"{date:%d.%m.%Y} {old_time}", "%d.%m.%Y %H:%M")
            if old_dt.replace(tzinfo=TZ).timestamp() > self.s.clock():
                rows.append([(f"Как в исходном турнире: {old_time}", f"{prefix}:same_time")])
            rows.append([("Назад к выбору даты", f"{prefix}:back")])
        else:
            data = session["data"]
            card = {**data, "id": "новый", "status": "draft", "data": json.dumps(data)}
            text = "<b>Предпросмотр · ещё не опубликовано</b>\n\n" + self.card_text(card, entries=[])
            text += "\n\nИгроки, очередь, оплаты и результаты не перенесены."
            if data.get("photo"):
                text += "\nФото будет взято из исходного турнира."
            if session.get("cutoff_changed"):
                text += "\nСтарый интервал закрытия уже прошёл для этой даты. Запись будет открыта до начала игры."
            rows = [[("Опубликовать в группе", f"{prefix}:publish")],
                    [("Сохранить черновик для правок", f"{prefix}:save")],
                    [("Изменить дату / время", f"{prefix}:back")]]
        rows.append([("Отмена", f"{prefix}:cancel")])
        self.s.session(uid, session)
        mid = session.get("prompt_mid")
        if mid:
            try:
                self.edit("editMessageText", chat_id=uid, message_id=mid, text=text,
                          parse_mode="HTML", reply_markup=kb(rows))
                return
            except APIError as exc:
                if exc.code != 400:
                    raise
        result = self.send(uid, text, kb(rows))
        session["prompt_mid"] = result["message_id"]
        self.s.session(uid, session)

    def repeat_set_start(self, uid, session, text):
        if session["step"] not in ("date", "manual", "time"):
            raise RuleError("Проверьте карточку или выберите «Изменить дату / время».")
        if session["step"] == "time" and len(text) <= 5:
            date = datetime.strptime(session["date"], "%Y-%m-%d")
            text = f"{date:%d.%m.%Y} {text}"
        start = self.parse_field("start", {"text": text}, {})
        data = session["data"]
        deadline = start - session["cutoff_gap"]
        session["cutoff_changed"] = deadline <= self.s.clock()
        data.update(start=start, close_at=start if session["cutoff_changed"] else deadline)
        self.s.validate(data)
        session["step"] = "preview"
        self.repeat_prompt(uid, session)

    def repeat_callback(self, uid, parts):
        self.admin(uid)
        session = self.s.session(uid)
        if not session or session.get("kind") != "repeat" or session.get("token") != parts[1]:
            raise RuleError("Эта кнопка устарела. Используйте последнюю карточку повтора.")
        action = parts[2]
        step = session["step"]
        if action == "cancel":
            self.s.session(uid, clear=True)
            self.send(uid, "Повтор отменён.")
            return
        if action in ("publish", "save") and step == "preview":
            data = session["data"]
            if data.get("currency") != AED:
                self.repeat_prompt(uid, session)
                return
            if action == "publish":
                if data["close_at"] <= self.s.clock():
                    raise RuleError("Время закрытия записи уже прошло. Выберите новую дату / время.")
                self.ensure_group_admin()
            eid = self.s.save_event(uid, data)
            # Polling serializes callbacks. Consume the preview before the next
            # Telegram call, so tapping confirmation twice cannot create a duplicate.
            self.s.session(uid, clear=True)
            if action == "publish":
                self.s.publish(uid, eid)
                self.send(uid, f"Турнир №{eid} опубликован. Карточка отправляется в группу.")
            else:
                self.send(uid, f"Турнир №{eid} сохранён как черновик. В группу ничего не отправлено.")
                self.admin_event(uid, eid)
            return
        if action == "back" and step != "date":
            session["step"] = "date"
        elif action == "manual" and step == "date":
            session["step"] = "manual"
        elif action == "day" and step == "date":
            day = datetime.strptime(parts[3], "%Y-%m-%d").date()
            today = datetime.fromtimestamp(self.s.clock(), TZ).date()
            if not 0 <= (day - today).days < 14:
                raise RuleError("Дата устарела. Введите новую дату вручную.")
            session.update(step="time", date=parts[3])
        elif action == "same_time" and step == "time":
            self.repeat_set_start(uid, session, session["old_time"])
            return
        else:
            raise RuleError("Кнопка не относится к текущему шагу.")
        self.repeat_prompt(uid, session)

    def ensure_group_admin(self):
        member = self.api.call("getChatMember", chat_id=self.group_id(), user_id=self.bot_id)
        if member["status"] not in ("administrator", "creator"):
            raise RuleError("Дайте боту права администратора в подключённой группе.")

    def parse_field(self, key, message, data):
        text = message.get("text", "").strip()
        if text == "=" and key in data:
            return data[key]
        if key == "photo":
            if message.get("photo"):
                return message["photo"][-1]["file_id"]
            if text == "-":
                return None
            raise RuleError("Пришлите фото как изображение или «-».")
        if key in ("start", "close_at"):
            if key == "close_at" and text == "-":
                return data.get("start")
            try:
                dt = datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
            except ValueError:
                raise RuleError("Формат даты: 20.11.2026 19:00") from None
            if dt.timestamp() <= self.s.clock():
                raise RuleError("Укажите дату и время в будущем.")
            if key == "close_at" and data.get("start") and dt.timestamp() > data["start"]:
                raise RuleError("Закрытие записи не позже начала игры.")
            return dt.timestamp()
        if key in ("duration", "capacity"):
            try:
                value = int(text)
            except ValueError:
                raise RuleError("Введите целое число.") from None
            if key == "capacity":
                if is_training(data):
                    if not 1 <= value <= 24:
                        raise RuleError("Вместимость тренировки: от 1 до 24.")
                elif value not in (4, 8, 12, 16, 20, 24):
                    raise RuleError("Вместимость: 4, 8, 12, 16, 20 или 24.")
            if key == "duration" and not 15 <= value <= 1440:
                raise RuleError("Продолжительность: 15–1440 минут.")
            return value
        if key == "price":
            try:
                value = Decimal(text.replace(",", "."))
                if not value.is_finite() or value < 0 or value > 1000000 or value.as_tuple().exponent < -2:
                    raise InvalidOperation
                return int(value * 100)
            except (InvalidOperation, ValueError):
                raise RuleError("Введите сумму от 0 до 1000000, максимум два знака после точки.") from None
        if key == "coach":
            if text=="-":
                return ""
            if not 1 <= len(text) <= 80:
                raise RuleError("Введите имя тренера (до 80 символов) или «-».")
            return " ".join(text.split())
        if key == "payment_url":
            return "" if text == "-" else validate_payment_url(text)
        if key == "location" and "location" in message:
            loc = message["location"]
            return f"https://maps.google.com/?q={loc['latitude']},{loc['longitude']}"
        if key == "location":
            if not text.startswith("https://") or len(text) > 250 or any(x.isspace() for x in text):
                raise RuleError("Нужна https-ссылка без пробелов или pin локации.")
        elif key == "levels":
            if text == "-":
                return []
            levels = [s.strip().replace("−", "-") for s in text.split(",")]
            if not levels or any(s not in self.levels for s in levels):
                raise RuleError("Выберите уровни из указанного перечня.")
            return list(dict.fromkeys(levels))
        elif not 1 <= len(text) <= (250 if key == "included" else 120):
            raise RuleError("Поле пустое или слишком длинное.")
        return text

    def save_wizard(self, uid, session):
        self.s.session(uid, session)
        eid = self.s.save_event(uid, session["data"], session.get("eid"))
        self.s.setting(f"draft_field:{eid}", FIELDS[0][0])
        self.s.session(uid, clear=True)
        self.send(uid, f"Турнир №{eid} сохранён. Проверьте предпросмотр перед публикацией.")
        self.admin_event(uid, eid)

    def registration_post(self, chat, allow_create=True):
        keyboard = {"inline_keyboard": [[{"text": "Открыть бота", "url": f"https://t.me/{self.username}?start=menu"}],
                                         [{"text": "Выбрать уровень игры", "url": f"https://t.me/{self.username}?start=register"}],
                                         [{"text": "Мой Рейтинг 🏆", "callback_data": "ranking:all:0"}]]}
        key = f"registration_post:{chat}"
        pending = f"registration_pin_pending:{chat}"
        mid = self.s.get_setting(key)
        if not mid:
            # Recover only our own visible registration pin after a stateless restart.
            message = self.api.call("getChat", chat_id=chat).get("pinned_message") or {}
            body = message.get("text") or ""
            if (message.get("from", {}).get("id") == self.bot_id
                    and body.startswith("🎾 PADEL ESCAPE")
                    and "Выберите свой уровень игры" in body):
                mid = message.get("message_id")
        text = ("🎾 <b>PADEL ESCAPE</b>\nВыберите свой уровень игры один раз в личном чате. "
                "Там же находятся турниры, ваши записи и профиль.\\n"
                "Хотите сыграть сегодня или завтра? Откройте бота и нажмите «Хочу сыграть».\\n"
                "Запись на конкретный турнир — кнопками под его карточкой. "
                "Ответ на нажатие виден только вам.")
        if mid:
            try:
                self.edit("editMessageText", chat_id=chat, message_id=mid, text=text,
                          parse_mode="HTML", reply_markup=keyboard)
            except APIError as exc:
                if exc.code != 400 or "message to edit not found" not in exc.description.casefold():
                    raise
            else:
                self.s.setting(key, mid)
                if allow_create and self.s.get_setting(pending) == mid:
                    self.api.call("pinChatMessage", chat_id=chat, message_id=mid, disable_notification=True)
                    self.s.setting(pending, None)
                return
        if not allow_create:
            return
        m = self.send(chat, text, keyboard)
        mid = m["message_id"]
        self.s.setting(key, mid)
        self.s.setting(pending, mid)
        self.api.call("pinChatMessage", chat_id=chat, message_id=mid, disable_notification=True)
        self.s.setting(pending, None)

    def welcome(self, chat, user, stamp):
        bound = self.s.get_setting("group_id", self.group)
        if bound and int(bound) == chat and not user.get("is_bot"):
            # The pinned entry point replaces individual welcome posts.
            self.s.touch_user(user)

    def member_update(self, member):
        def active(value):
            return value.get("status") in ("member", "administrator", "creator") or (value.get("status") == "restricted" and value.get("is_member", False))
        if not active(member["old_chat_member"]) and active(member["new_chat_member"]):
            self.welcome(member["chat"]["id"], member["new_chat_member"]["user"], member.get("date", self.s.clock()))

    def handle_message(self, m):
        uid, chat = m["from"]["id"], m["chat"]["id"]
        private = m["chat"]["type"] == "private"
        if not private and m.get("new_chat_members"):
            for user in m["new_chat_members"]:
                self.welcome(chat, user, m.get("date", self.s.clock()))
            return
        self.s.touch_user(m["from"], private)
        text = m.get("text", "").strip()
        cmd, _, destination = (text.split()[0] if text else "").partition("@")
        if cmd.startswith("/") and destination and destination.casefold() != self.username.casefold():
            return
        if cmd == "/id" and private:
            self.send(chat, f"Ваш Telegram ID: <code>{uid}</code>\nID чата: <code>{chat}</code>")
            return
        if cmd == "/rating":
            if not private and int(self.s.get_setting("group_id", self.group) or 0) != chat:
                raise RuleError("Рейтинг доступен в подключённой группе или личном чате бота.")
            if private:
                self.ranking(uid)
            elif self.s.user(uid).get("private_started"):
                self.ranking(uid)
            return
        if not private:
            if cmd == "/bind":
                if uid != self.owner:
                    raise RuleError("Привязать группу может только владелец.")
                old = self.s.get_setting("group_id", self.group)
                if old and int(old) != chat:
                    with self.s.db() as c:
                        exists = c.execute("SELECT 1 FROM events WHERE photo_msg IS NOT NULL OR roster_msg IS NOT NULL LIMIT 1").fetchone()
                    if exists:
                        raise RuleError("Уже есть опубликованные карточки в другой группе. Перенос требует отдельной настройки.")
                self.s.setting("group_id", chat)
                try:
                    configure_group_commands(self.api, chat)
                except APIError as exc:
                    LOG.warning("Could not set group command scope: %s", exc)
                if old and int(old) != chat:
                    try:
                        self.api.call("deleteMyCommands", scope={"type": "chat", "chat_id": int(old)})
                    except APIError as exc:
                        LOG.warning("Could not remove old group command scope: %s", exc)
                self.registration_post(chat)
            elif cmd == "/tournaments" and int(self.s.get_setting("group_id", self.group) or 0) == chat:
                if self.s.user(uid).get("private_started"):
                    self.event_list(uid, "events")
            return
        if cmd == "/cancel":
            self.pause_wizard(uid)
            self.menu(uid)
            return
        if cmd == "/start":
            self.pause_wizard(uid)
            args = text.split(maxsplit=1)
            pending = None
            if len(args) == 2 and args[1].startswith("e"):
                try:
                    action, eid = args[1][1:].split("_")
                    if action in ("go", "queue", "no", "view"):
                        pending = [action, int(eid)]
                except ValueError:
                    pass
            if not self.s.user(uid)["level"]:
                self.start_registration(uid, pending)
            else:
                self.menu(uid)
                if pending:
                    if pending[0] == "view":
                        self.show_event(uid, pending[1])
                    else:
                        self.choice(uid, pending[1], pending[0])
            return
        if cmd == "/admin":
            self.pause_wizard(uid)
            self.admin_menu(uid)
            return
        if cmd == "/availability":
            self.availability_panel(uid)
            return
        if cmd == "/play":
            self.interest_panel(uid)
            return
        if cmd in ("/tournaments", "/my"):
            self.event_list(uid, "events" if cmd == "/tournaments" else "mine")
            return
        if cmd == "/help":
            self.send(uid, "/start — меню\n/admin — админка\n/id — ваш ID\n/cancel — выйти из текущего ввода")
            return
        session = self.s.session(uid)
        if not session:
            self.menu(uid)
            return
        kind = session["kind"]
        if kind == "register":
            session.update(step="level")
            session.pop("name", None)
            self.s.session(uid, session)
            self.level_prompt(uid)
            return
        if kind == "nickname":
            if not text:
                raise RuleError("Пришлите никнейм текстом.")
            self.s.set_nickname(uid, text)
            self.s.session(uid, clear=True)
            self.send(uid, "Никнейм сохранён.")
            self.profile(uid)
            return
        self.admin(uid)
        if kind == "users_search":
            key = self.player_search_key(text)
            if not 2 <= len(key) <= 80 or text.startswith("/") or len(text) > 100:
                raise RuleError("Введите хотя бы два символа имени, никнейма или @username.")
            self.users_page(uid, 0, search={**session, "query":text, "token":secrets.token_hex(4)})
        elif kind == "signup_guest":
            eid = session["eid"]
            if is_training(self.s.event(eid)):
                name, number = text, 0
            else:
                name, sep, rating = text.rpartition("|")
                try:
                    if not sep:
                        raise ValueError
                    number = float(rating.strip().replace(",", "."))
                except ValueError:
                    raise RuleError("Введите имя и рейтинг через |. Например: Анна | 3.50.") from None
            self.s.signup_guest(uid, eid, name, number)
            self.s.session(uid, clear=True)
            self.send(uid, "Гость добавлен и занимает одно место в турнире.")
            self.admin_event(uid, eid)
        elif kind == "court_template":
            self.court_message(uid, session, m)
        elif kind == "live_round":
            self.live_message(uid, session, text)
        elif kind == "results" and session.get("score_input"):
            mode = session["score_input"]
            participants = session["participants"]
            try:
                rows = []
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    nums = [int(v) for v in line.split()]
                    slots = 1 if mode == "points" else 4
                    if len(nums) != (2 if mode == "points" else 6) or not all(1 <= n <= len(participants) for n in nums[:slots]):
                        raise ValueError("Проверьте формат строки и номера игроков.")
                    rows.append([participants[n-1] for n in nums[:slots]] + nums[slots:])
                computed = validate_scores(mode, rows, participants)
            except ValueError as exc:
                raise RuleError("Не удалось прочитать счёт: " + str(exc)) from None
            session["scoring"] = {"mode":mode, "rows":rows}
            session.pop("score_input")
            if computed is not None:
                session["places"] = {str(k):v for k,v in computed.items()}
                session["index"] = len(participants)
            self.results_prompt(uid, session)
        elif kind == "results":
            try:
                place = int(text)
            except ValueError:
                raise RuleError("Введите место числом или выберите кнопку.") from None
            self.record_place(uid, session, place)
        elif kind == "wizard":
            if session.get("wizard_version") != 2:
                self.wizard_prompt(uid, session)
                return
            key = FIELDS[session["index"]][0]
            value = self.parse_field(key, m, session["data"])
            session["data"][key] = value
            session["index"] += 1
            self.wizard_prompt(uid, session)
        elif kind == "repeat":
            self.repeat_set_start(uid, session, text)
        elif kind == "copy":
            source = self.s.event(session["eid"])
            new_start = self.parse_field("start", m, {})
            data = json.loads(source["data"])
            gap = source["start"] - source["close_at"]
            data.update(start=new_start, close_at=new_start-gap, currency=AED)
            eid = self.s.save_event(uid, data)
            self.s.session(uid, clear=True)
            self.admin_event(uid, eid)
        elif kind == "psearch":
            target = self.s.player_by_ref(text)
            if target is None:
                raise RuleError("Код игрока не найден. Проверьте код из личного профиля.")
            self.s.session(uid, clear=True)
            self.person(uid, target)
        elif kind == "tsearch":
            ref = text.strip().upper()
            if not ref.startswith("T-") or not ref[2:].isascii() or not ref[2:].isdigit() or len(ref) > 14:
                raise RuleError("Введите код турнира, например T-00042.")
            self.admin_event(uid, int(ref[2:]))
            self.s.session(uid, clear=True)
        elif kind == "add":
            target = self.s.player_by_ref(text)
            if target is None:
                raise RuleError("Код игрока не найден. Игрок может скопировать код из «Мой рейтинг» в личном чате.")
            eid, outgoing = session["eid"], session.get("outgoing")
            expected = self.s.roster_preview(eid, target, outgoing)
            token = secrets.token_hex(5)
            e = self.s.event(eid)
            action = f"Заменить {player(self.s.user(outgoing))} на {player(self.s.user(target))}" if outgoing is not None else f"Добавить {player(self.s.user(target))}"
            when = datetime.fromtimestamp(e["start"], TZ).strftime("%d.%m.%Y %H:%M") if e.get("start") else "Без даты"
            self.s.session(uid, {"kind":"roster_review","eid":eid,"target":target,"outgoing":outgoing,"expected":expected,"token":token})
            self.send(uid, f"<b>Проверьте действие</b>\nT-{eid:05d} · {when} · {esc(e['court'])}\n{action}.\n"
                           "Оплата остаётся за исходным игроком. Итоги и рейтинг не меняются.",
                      kb([[("Подтвердить", f"ryes:{token}"), ("Отмена", "discard")]]))
        elif kind == "offer_minutes":
            try:
                minutes = int(text)
            except ValueError:
                raise RuleError("Введите число минут.") from None
            if not 1 <= minutes <= 1440:
                raise RuleError("От 1 до 1440 минут.")
            self.s.setting("offer_minutes", minutes)
            self.s.session(uid, clear=True)
            self.send(uid, "Срок новых предложений обновлён.")
        elif kind == "broadcast":
            if not 1 <= len(text) <= 3000:
                raise RuleError("Рассылка: текст до 3000 символов.")
            session.update(kind="broadcast_confirm", text=text)
            self.s.session(uid, session)
            self.send(uid, "<b>Предпросмотр рассылки</b>\n" + esc(text),
                      kb([[("Отправить", "broadcast_confirm"), ("Отмена", "discard")]]))
        else:
            self.send(uid, "Используйте кнопки подтверждения или /cancel.")

    def choice(self, uid, eid, action, confirmed=False):
        u = self.s.user(uid)
        if not u or not u["level"]:
            self.start_registration(uid, [action, eid])
            return
        old = self.s.entry(eid, uid)
        if old and old["status"] == "confirmed" and action in ("no", "queue") and not confirmed:
            self.send(uid, "Освободить ваше подтверждённое место?",
                      kb([[("Да", f"confirm_choice:{eid}:{action}"), ("Оставить место", "menu")]]))
            return
        if old and old["status"] == "offered" and action == "go":
            self.send(uid, "У вас зарезервировано место. Подтвердите участие:",
                      kb([[("Подтвердить", f"accept:{eid}:{old['offer_version']}"),
                           ("Отказаться", f"reject:{eid}:{old['offer_version']}")]]))
            return
        status = self.s.join(eid, uid, action)
        event = self.s.event(eid)
        when = datetime.fromtimestamp(event["start"], TZ).strftime("%d.%m %H:%M") if event.get("start") else ""
        self.send(uid, f"{esc(event.get('court') or 'Турнир')}{' · ' + when if when else ''}: <b>{LABELS[status]}</b>.",
                  kb([[("Открыть турнир", f"event:{eid}"), ("Меню", "menu")]]))

    def group_answer(self, q, text, alert=False):
        self.api.call("answerCallbackQuery", callback_query_id=q["id"],
                      text=text[:200], show_alert=alert, cache_time=0)

    def group_open_private(self, q, parameter):
        self.api.call("answerCallbackQuery", callback_query_id=q["id"],
                      url=f"https://t.me/{self.username}?start={parameter}", cache_time=0)

    def group_private_action(self, q, eid, action):
        """Detailed views and consent stay in DMs, never in the shared group."""
        uid = q["from"]["id"]
        parameter = f"e{action}_{eid}" if action in ("go", "no", "queue") else f"eview_{eid}"
        profile = self.s.user(uid)
        if not profile or not profile.get("level") or not profile.get("private_started"):
            self.group_open_private(q, parameter)
            return
        try:
            if action == "list":
                text, keyboard = self.roster_text(eid)
                self.send(uid, text, keyboard)
                notice = "Список игроков отправлен вам в личный чат бота."
            elif action == "event":
                self.show_event(uid, eid)
                notice = "Подробности турнира отправлены вам в личный чат бота."
            else:
                self.choice(uid, eid, action)
                notice = "Подтвердите действие в личном чате бота. Место пока сохраняется."
        except APIError as exc:
            if exc.code in (400, 403):
                # The bot may have been blocked since registration. No consent action happened.
                self.group_open_private(q, parameter)
                return
            raise
        self.group_answer(q, notice)

    def group_callback(self, q, parts):
        uid = q["from"]["id"]
        chat = q.get("message", {}).get("chat", {}).get("id")
        if not chat or int(self.s.get_setting("group_id", self.group) or 0) != chat:
            raise RuleError("Эта кнопка доступна только в подключённой группе.")
        action = parts[0]
        if action in ("ranking", "profile"):
            profile = self.s.user(uid)
            if not profile or not profile.get("level"):
                self.group_open_private(q, "register")
                return
            rating = self.s.rating_profile(uid)
            lines = [f"Мой Рейтинг 🏆: {rating['rating']:.3f} · {rating.get('level') or '—'}"]
            if rating["rank"] is not None:
                lines.append(f"Место в группе: {rating['rank']}")
            lines.append(f"Сыграно турниров: {self.s.tournaments_played(uid)}")
            self.group_answer(q, "\n".join(lines), alert=True)
            return
        if action not in ("go", "no", "queue", "list", "event"):
            raise RuleError("Откройте личный чат бота.")
        eid = int(parts[1])
        event = self.s.event(eid)
        if event["status"] in ("draft", "trash"):
            raise RuleError("Турнир ещё не опубликован.")
        if action in ("go", "no", "queue") and event["status"] in ("cancelled", "completed"):
            raise RuleError("Запись на этот турнир недоступна.")
        profile = self.s.user(uid)
        if not profile or not profile.get("level") or not profile.get("private_started"):
            self.group_private_action(q, eid, action)
            return
        old = self.s.entry(eid, uid)
        if action in ("list", "event") or (old and (
                old["status"] == "confirmed" and action in ("no", "queue") or
                old["status"] == "offered" and action == "go")):
            self.group_private_action(q, eid, action)
            return
        status = self.s.join(eid, uid, action, protect_confirmed=True)
        messages = {"confirmed": "✅ Вы записаны на турнир.",
                    "ready": "Основной состав заполнен. Вы в листе ожидания.",
                    "unsure": "Вы отметили «Думаю». Место не зарезервировано.",
                    "declined": "Вы отметили «Не иду»."}
        self.group_answer(q, messages[status])

    def callback(self, q):
        uid = q["from"]["id"]
        private = q.get("message", {}).get("chat", {}).get("type") == "private"
        self.s.touch_user(q["from"], False)
        parts = q.get("data", "").split(":")
        action = parts[0]
        if action == "rating_rules":
            self.admin(uid)
            self.api.call("answerCallbackQuery", callback_query_id=q["id"])
            self.rating_rules(uid)
            return
        if not private:
            self.group_callback(q, parts)
            return
        if action in ("avail", "interest", "avadmin"):
            if action == "avadmin":
                self.admin(uid)
            self.s.touch_user(q["from"], True)
            self.api.call("answerCallbackQuery", callback_query_id=q["id"])
            self.availability_callback(uid, parts, q["message"].get("message_id"))
            return
        if action == "ranking":
            self.api.call("answerCallbackQuery", callback_query_id=q["id"])
            self.ranking(uid, parts[1], int(parts[2]))
            return
        self.api.call("answerCallbackQuery", callback_query_id=q["id"])
        if action == "wiz":
            self.wizard_callback(uid, parts)
        elif action == "rep":
            self.repeat_callback(uid, parts)
        elif action == "menu":
            self.menu(uid)
        elif action in ("events", "mine", "waiting"):
            self.event_list(uid, action)
        elif action == "eventpage":
            if parts[1] in ("admin_events", "drafts", "trash", "copy_events", "completed_events"):
                self.admin(uid)
            elif parts[1] not in ("events", "mine", "waiting"):
                raise RuleError("Неизвестный раздел.")
            self.event_list(uid, parts[1], int(parts[2]))
        elif action == "history":
            self.personal_history(uid, int(parts[1]))
        elif action == "nickname":
            u = self.s.user(uid)
            if not u or not u["level"]:
                self.start_registration(uid)
                return
            self.pause_wizard(uid)
            self.s.session(uid, {"kind": "nickname"})
            name = esc((u["nickname"] or u["display"]).replace("@", "＠"))
            self.send(uid, f"Сейчас отображается: <b>{name}</b>\n"
                      "Пришлите имя или ник до 30 символов. Он будет виден в составе турнира и рейтинге.",
                      kb(([[("Убрать никнейм", "nickname_clear")]] if u["nickname"] else [])
                         + [[("Назад", "nickname_cancel")]]))
        elif action in ("nickname_clear", "nickname_cancel"):
            if (self.s.session(uid) or {}).get("kind") != "nickname":
                raise RuleError("Откройте «Никнейм» заново.")
            if action == "nickname_clear":
                self.s.set_nickname(uid, "")
                self.send(uid, "Никнейм убран. Снова показываю имя из Telegram.")
            self.s.session(uid, clear=True)
            self.profile(uid)
        elif action == "profile":
            self.profile(uid)
        elif action == "skip_name":
            s = self.s.session(uid)
            if not s or s["kind"] != "register" or s["step"] != "name":
                raise RuleError("Кнопка устарела. Откройте /start.")
            s.update(step="level", name="")
            self.s.session(uid, s)
            self.level_prompt(uid)
        elif action == "level":
            raise RuleError("Список уровней обновлён. Откройте /start и выберите уровень заново.")
        elif action == "level_v2":
            s = self.s.session(uid)
            if not s or s["kind"] != "register" or s["step"] != "level":
                raise RuleError("Анкета уже заполнена или кнопка устарела.")
            level = parts[1]
            if level not in LEVEL_START_RATINGS:
                raise RuleError("Выберите актуальный уровень.")
            self.s.register(uid, "", level)
            self.s.session(uid, clear=True)
            self.send(uid, "Профиль сохранён. Повторная регистрация не потребуется.")
            self.menu(uid)
            if s.get("pending"):
                if s["pending"][0] == "view":
                    self.show_event(uid, s["pending"][1])
                else:
                    self.choice(uid, s["pending"][1], s["pending"][0])
        elif action in ("go", "no", "queue"):
            self.choice(uid, int(parts[1]), action)
        elif action == "confirm_choice":
            self.choice(uid, int(parts[1]), parts[2], True)
        elif action in ("accept", "reject"):
            self.s.answer_offer(int(parts[1]), uid, int(parts[2]), action == "accept")
            self.send(uid, "Участие подтверждено!" if action == "accept" else "Вы отказались от места.")
        elif action == "event":
            self.show_event(uid, int(parts[1]))
        elif action == "list":
            eid = int(parts[1])
            if self.s.event(eid)["status"] == "draft" and uid not in self.admins:
                raise RuleError("Турнир ещё не опубликован.")
            text, keyboard = self.roster_text(eid, int(parts[2]))
            if q["message"].get("photo"):
                self.send(uid, text, keyboard)
            else:
                self.edit("editMessageText", chat_id=uid, message_id=q["message"]["message_id"],
                          text=text, parse_mode="HTML", reply_markup=keyboard)
        else:
            self.admin_callback(uid, parts)

    def admin_callback(self, uid, p):
        self.admin(uid)
        a = p[0]
        if a in ("spam", "spam_mode", "spam_del", "spam_keep"):
            self.spam_callback(uid, p)
        elif a in ("courts", "court_add", "court_open", "court_edit", "court_use", "court_form"):
            self.court_callback(uid, p)
        elif a in ("lr", "lr_hub", "lr_open", "lr_finish", "lr_final", "lr_table", "lr_config"):
            self.live_callback(uid, p)
        elif a == "admin":
            self.admin_menu(uid)
        elif a in ("admin_events", "drafts", "trash", "copy_events", "completed_events"):
            self.event_list(uid, a)
        elif a in ("new", "new_training"):
            self.pause_wizard(uid)
            data={"format":"Тренировка"} if a == "new_training" else {}
            self.wizard_prompt(uid, {"kind": "wizard", "index": 0, "data": data})
        elif a == "ae":
            self.admin_event(uid, int(p[1]))
        elif a == "signup_guest":
            eid = int(p[1])
            self.pause_wizard(uid)
            self.s.session(uid, {"kind":"signup_guest", "eid":eid})
            prompt = ("Введите только имя гостя. Для тренировки рейтинг не нужен. "
                      if is_training(self.s.event(eid)) else
                      "Введите имя и рейтинг гостя: <code>Анна | 3.50</code> (рейтинг от 0 до 7). ")
            self.send(uid, prompt + "Гость занимает место, но не получает личный профиль или сообщения. /cancel — отмена.")
        elif a == "signup_guests":
            eid = int(p[1])
            guests = self.s.signup_guests(eid)
            rows = [[(f"Убрать: {g['name'][:38]}", f"signup_guest_confirm:{eid}:{g['id']}")] for g in guests]
            rows.append([("К турниру", f"ae:{eid}")])
            self.send(uid, f"Гости без регистрации: {len(guests)}", kb(rows))
        elif a == "signup_guest_confirm":
            eid, gid = int(p[1]), int(p[2])
            self.send(uid, "Убрать гостя из состава и освободить место?",
                      kb([[("Убрать гостя", f"signup_guest_remove:{eid}:{gid}"), ("Назад", f"signup_guests:{eid}")]]))
        elif a == "signup_guest_remove":
            self.s.remove_signup_guest(uid, int(p[1]), int(p[2]))
            self.admin_event(uid, int(p[1]))
        elif a in ("pay_setup", "pay"):
            self.payment_timer_callback(uid, p)
        elif a == "preview":
            self.show_event(uid, int(p[1]))
        elif a in ("edit", "edit_pay_url"):
            self.pause_wizard(uid)
            e = self.s.event(int(p[1]))
            if e["status"] not in ("draft", "published", "closed"):
                raise RuleError("Восстановите черновик или создайте копию турнира.")
            index = 0
            if e["status"] == "draft":
                field = self.s.get_setting(f"draft_field:{e['id']}")
                index = next((i for i, (key, _) in enumerate(FIELDS) if key == field),
                             self.legacy_wizard_index(self.s.get_setting(f"draft_step:{e['id']}", 0)))
            if a == "edit_pay_url":
                index = next(i for i, (key, _) in enumerate(FIELDS) if key == "payment_url")
            self.wizard_prompt(uid, {"kind": "wizard", "index": index, "eid": e["id"],
                                     "data": json.loads(e["data"])})
        elif a == "publish":
            eid = int(p[1])
            self.ensure_group_admin()
            self.s.publish(uid, eid)
            self.send(uid, "Турнир опубликован. Карточка отправляется в группу.")
        elif a == "finish_training":
            eid=int(p[1])
            if not is_training(self.s.event(eid)):
                raise RuleError("Это не тренировка.")
            self.send(uid,"Завершить тренировку? Рейтинг игроков не изменится.",
                      kb([[("Завершить без рейтинга",f"finish_training_yes:{eid}"),
                           ("Назад",f"ae:{eid}")]]))
        elif a == "finish_training_yes":
            eid=int(p[1])
            if not is_training(self.s.event(eid)):
                raise RuleError("Это не тренировка.")
            self.s.change_status(uid,eid,"completed")
            self.admin_event(uid,eid)
        elif a == "complete":
            self.start_results(uid, int(p[1]))
        elif a == "results_scores":
            session = self.results_session(uid, p[1])
            if session["previous"] and not self.s.get_setting(f"event_scoring:{session['eid']}"):
                raise RuleError("Для старых результатов сохраняется прежняя формула.")
            mode = p[2]
            if mode not in ("points", "rounds"):
                raise RuleError("Неизвестный режим.")
            session["score_input"] = mode
            self.s.session(uid, session)
            names = {r["user_id"]: r["display"] for r in self.s.entries(session["eid"])}
            roster = "\n".join(f"{i}. {esc(names.get(player, 'Игрок')[:55])}" for i, player in enumerate(session["participants"], 1))
            if mode == "points":
                instructions = ("Только если все сыграли одинаковое число игр без компенсации за пропуски. Иначе введите реальные раунды или только места. Пришлите одним сообщением, "
                                "по одной строке на игрока: номер очки. Пример: 1 90. Равные очки дают общее место.")
            else:
                instructions = ("Пришлите фактические пары и счёт, по одному раунду на строку: "
                                "игрок1 игрок2 игрок3 игрок4 очки1 очки2. Пример: 1 2 3 4 11 8. "
                                "Каждый игрок должен встретиться хотя бы в одном раунде. Итоговые места вводятся отдельно.")
            self.send(uid, instructions + "\n\n" + roster,
                      kb([[("Отменить ввод итогов", f"results_cancel:{session['token']}")]]))
        elif a in ("placing", "results_save", "results_back", "results_cancel"):
            session = self.results_session(uid, p[1])
            if a == "placing":
                self.record_place(uid, session, int(p[2]))
            elif a == "results_back":
                session["index"] = max(0, session["index"]-1)
                self.results_prompt(uid, session)
            elif a == "results_cancel":
                self.s.session(uid, clear=True)
                self.admin_event(uid, session["eid"])
            else:
                if session.get("score_input") or session["index"] != len(session["participants"]):
                    raise RuleError("Сначала укажите места всех участников.")
                self.s.save_results(uid, session["eid"], {int(k):v for k,v in session["places"].items()},
                                    session["participants"], {int(k):v for k,v in session["previous"].items()}, session.get("scoring"), session.get("previous_scoring", ...))
                self.s.session(uid, clear=True)
                self.send(uid, "Результаты сохранены. Турнир завершён, счётчики и рейтинг пересчитаны.")
                self.admin_event(uid, session["eid"])
        elif a in ("close", "cancel_event"):
            eid = int(p[1])
            self.send(uid, "Подтвердить изменение статуса турнира?",
                      kb([[("Подтвердить", f"status_yes:{eid}:{a}"), ("Отмена", "admin")]]))
        elif a == "status_yes":
            if p[2] == "complete":
                self.start_results(uid, int(p[1]))
                return
            status = {"close": "closed", "complete": "completed", "cancel_event": "cancelled"}[p[2]]
            self.s.change_status(uid, int(p[1]), status)
            self.admin_event(uid, int(p[1]))
        elif a == "repeat":
            source = self.s.event(int(p[1]))
            if source["status"] not in ("published", "closed", "completed", "cancelled") or not source["start"]:
                raise RuleError("Этот турнир нельзя повторить. Для черновика используйте «Копировать турнир».")
            self.pause_wizard(uid)
            raw = json.loads(source["data"])
            data = {key: raw[key] for key, _ in FIELDS
                    if key not in ("start", "close_at", "payment_url") and key in raw and raw[key] is not None}
            if raw.get("payment_url"):
                self.send(uid, "Ссылка прошлого турнира не переносится. Добавьте актуальную в новом черновике.")
            self.repeat_prompt(uid, {"kind": "repeat", "step": "date", "data": data,
                                     "old_time": datetime.fromtimestamp(source["start"], TZ).strftime("%H:%M"),
                                     "cutoff_gap": max(0, source["start"] - source["close_at"])})
        elif a == "copy":
            self.pause_wizard(uid)
            source = self.s.event(int(p[1]))
            if source["status"] == "trash":
                raise RuleError("Сначала восстановите черновик из корзины.")
            data = json.loads(source["data"])
            data.pop("start", None)
            data.pop("close_at", None)
            data.pop("payment_url", None)
            data["currency"] = AED
            eid = self.s.save_event(uid, data)
            self.send(uid, "Копия сохранена. Укажите новую дату и время; записи, очередь и оплаты не копируются.")
            self.wizard_prompt(uid, {"kind": "wizard", "index": 3, "eid": eid, "data": data})
        elif a in ("trash_draft", "restore_draft", "delete_draft", "delete_yes"):
            eid = int(p[1])
            if a == "delete_draft":
                self.send(uid, "Окончательно удалить черновик? Восстановить его будет нельзя.",
                          kb([[("Удалить навсегда", f"delete_yes:{eid}"), ("Отмена", f"ae:{eid}")]]))
                return
            self.s.trash_draft(uid, eid, restore=a == "restore_draft", delete=a == "delete_yes")
            session = self.s.session(uid)
            if session and session.get("eid") == eid:
                self.s.session(uid, clear=True)
            self.send(uid, "Удалено навсегда." if a == "delete_yes" else "Восстановлено." if a == "restore_draft" else "Перемещено в корзину.")
            self.event_list(uid, "drafts" if a == "restore_draft" else "trash")
        elif a == "participants":
            self.users_page(uid, int(p[2]), int(p[1]))
        elif a == "users":
            if (self.s.session(uid) or {}).get("kind") == "users_search":
                self.s.session(uid, clear=True)
            self.users_page(uid, int(p[1]))
        elif a == "users_search":
            self.pause_wizard(uid)
            self.s.session(uid, {"kind":"users_search"})
            self.send(uid, "Введите часть имени, никнейма или @username (от двух символов).",
                      kb([[("Все участники", "users:0")]]))
        elif a == "users_search_page":
            search = self.s.session(uid)
            if not search or search.get("kind") != "users_search" or search.get("token") != p[1]:
                raise RuleError("Этот поиск устарел. Нажмите «Найти игрока» заново.")
            self.users_page(uid, int(p[2]), search=search)
        elif a == "person":
            self.person(uid, int(p[1]), return_page=int(p[2]) if len(p)>2 else None)
        elif a == "participant":
            self.person(uid, int(p[2]), int(p[1]))
        elif a == "changelevel":
            target = int(p[1])
            eid = int(p[2]) if len(p) > 2 else 0
            self.send(uid, "Выберите новый уровень. Рейтинг начнёт считаться от стартового значения этого уровня. "
                           "История уже сыгранных турниров не изменится.",
                      kb([[(f"{v} · {LEVEL_START_RATINGS[v]:.3f}", f"setlevel_v3:{target}:{v}:{eid}")] for v in self.levels]))
        elif a in ("setlevel", "setlevel_v2"):
            raise RuleError("Меню смены уровня обновилось. Откройте карточку игрока заново.")
        elif a == "setlevel_v3":
            target, level, eid = int(p[1]), p[2], int(p[3])
            token = secrets.token_hex(4)
            before, changed = self.s.change_player_level(uid, target, level, token)
            if not changed:
                self.send(uid, f"У игрока уже уровень {esc(level)}.")
                self.person(uid, target, eid or None)
                return
            self.send(uid, f"Уровень изменён: <b>{esc(before)} → {esc(level)}</b>. Сообщить игроку в личке?",
                      kb([[("Оповестить 📢", f"level_notice:{target}:{token}:1:{eid}"),
                           ("Не оповещать ✖️", f"level_notice:{target}:{token}:0:{eid}")]]))
        elif a == "level_notice":
            target, token, notify, eid = int(p[1]), p[2], p[3] == "1", int(p[4])
            self.s.decide_level_notice(uid, target, token, notify)
            self.send(uid, "Уведомление поставлено в очередь." if notify else "Уровень изменён без уведомления.")
            self.person(uid, target, eid or None)
        elif a == "verify_level":
            target, level, verified, eid = int(p[1]), p[2], p[3] == "1", int(p[4])
            self.s.verify_player_level(uid, target, level, verified)
            self.person(uid, target, eid or None, return_page=int(p[5]) if len(p)>5 else None)
        elif a == "tag_level_test":
            target = int(p[1])
            group = self.group_id()
            profile = self.s.user(target)
            if not profile or target not in self.s.verified_level_ids():
                raise RuleError("Сначала подтвердите текущий уровень игрока.")
            title = self.api.call("getChat", chat_id=group).get("title") or "Подключённая группа"
            self.send(uid, f"Показать тег «{esc(self.level_chat_tag(profile['level']))}» рядом с именем {player(profile)} в группе <b>{esc(title)}</b>? "
                           "Сообщение в группу не отправляется.",
                      kb([[("Поставить тестовый тег",f"tag_level_apply:{target}:{group}:{profile['level']}")],
                          [("Отмена",f"person:{target}")]]))
        elif a == "tag_level_apply":
            target, group, level = int(p[1]), int(p[2]), p[3]
            if self.group_id() != group:
                raise RuleError("Подключённая группа изменилась. Откройте карточку игрока заново.")
            self.apply_chat_level_tag(group, target, level)
            self.send(uid, "Telegram подтвердил установку тега. Проверьте, как он выглядит в чате.")
            self.person(uid, target)
        elif a == "tag_level_clear":
            target = int(p[1])
            tracked = self.s.roster_level_tag(self.group_id(),target)
            if not tracked:
                raise RuleError("Тестового тега бота нет.")
            self.clear_chat_level_tag(tracked)
            self.send(uid, "Тестовый тег бота больше не установлен.")
            self.person(uid, target)
        elif a == "paid":
            self.s.paid(uid, int(p[1]), int(p[2]), p[3] == "1")
            self.person(uid, int(p[2]), int(p[1]))
        elif a == "withdraw":
            self.withdraw_prompt(uid, int(p[1]), int(p[2]))
        elif a in ("withdraw_yes", "withdraw_no"):
            s = self.s.session(uid)
            if not s or s.get("kind") != "withdraw_review" or s.get("token") != p[1]:
                raise RuleError("Подтверждение устарело. Откройте игрока заново.")
            eid, target = s["eid"], s["target"]
            if a == "withdraw_yes":
                self.s.withdraw_apply(uid, eid, target, s["expected"])
                self.send(uid, "Игрок снят с турнира. Место освобождено.")
            self.s.session(uid, clear=True)
            self.person(uid, target, eid)
        elif a == "move":
            eid, target = int(p[1]), int(p[2])
            entry = self.s.entry(eid, target)
            if entry and entry["status"] == "confirmed" and p[3] == "no":
                self.withdraw_prompt(uid, eid, target)
                return
            state = self.s.join(eid, target, p[3], force=True, actor=uid)
            self.send(uid, f"Новый статус: {LABELS[state]}.")
            self.person(uid, target, eid)
        elif a == "psearch":
            self.s.session(uid, {"kind": "psearch"})
            self.send(uid, "Введите код игрока P-… из его личного профиля.")
        elif a == "tsearch":
            self.s.session(uid, {"kind":"tsearch"})
            self.send(uid, "Введите код турнира, например T-00042.")
        elif a == "oc":
            raise RuleError("Галочка теперь подтверждает уровень. Откройте карточку игрока заново.")
        elif a in ("add", "rstart"):
            self.s.session(uid, {"kind":"add","eid":int(p[1]),"outgoing":int(p[2]) if a=="rstart" else None})
            self.send(uid, "Введите код игрока P-… из его личного профиля. Перед изменением покажу подтверждение.")
        elif a == "ryes":
            s = self.s.session(uid)
            if not s or s.get("kind") != "roster_review" or s.get("token") != p[1]:
                raise RuleError("Предпросмотр устарел. Начните заново.")
            self.s.roster_apply(uid, s["eid"], s["target"], s["outgoing"], s["expected"])
            self.s.session(uid, clear=True)
            self.send(uid, "Состав обновлён. При необходимости отдельно введите результаты.")
            self.person(uid, s["target"], s["eid"])
        elif a == "pin":
            e = self.s.event(int(p[1]))
            if not e["roster_msg"]:
                raise RuleError("Карточка ещё не отправлена в группу.")
            self.api.call("pinChatMessage", chat_id=self.group_id(), message_id=e["roster_msg"], disable_notification=True)
            self.send(uid, "Карточка закреплена.")
        elif a == "registration_post":
            self.registration_post(self.group_id())
            self.send(uid, "Сообщение регистрации опубликовано и закреплено.")
        elif a in ("broadcast", "broadcast_event"):
            target = "all" if a == "broadcast" else p[1]
            self.s.session(uid, {"kind": "broadcast", "target": target})
            self.send(uid, "Введите текст рассылки. Перед отправкой будет предпросмотр и подтверждение.\n/cancel — отменить.")
        elif a == "broadcast_confirm":
            s = self.s.session(uid)
            if not s or s["kind"] != "broadcast_confirm":
                raise RuleError("Эта рассылка уже отправлена или отменена.")
            n = self.s.queue_broadcast(uid, s["target"], esc(s["text"]))
            self.s.session(uid, clear=True)
            self.send(uid, f"Рассылка поставлена в очередь: {n} получателей.")
        elif a == "discard":
            self.s.session(uid, clear=True)
            self.admin_menu(uid)
        elif a == "settings":
            n = self.s.get_setting("offer_minutes", 30)
            self.send(uid, f"Часовой пояс: Дубай\nСрок подтверждения места: {n} мин\nГотовые игроки идут по времени готовности.\nУровни: {esc(', '.join(self.levels))}",
                      kb([[("Изменить срок", "offer_minutes")]]))
        elif a == "offer_minutes":
            self.s.session(uid, {"kind": "offer_minutes"})
            self.send(uid, "Сколько минут давать для подтверждения места? От 1 до 1440.")
        elif a == "tasks":
            with self.s.db() as c:
                failed = c.execute("SELECT count(*) FROM outbox WHERE state='failed'").fetchone()[0]
                dm = c.execute("SELECT count(*) FROM users WHERE dm_error!=''").fetchone()[0]
                offers = c.execute("SELECT count(*) FROM entries WHERE status='offered'").fetchone()[0]
                review = c.execute("SELECT count(*) FROM entries WHERE paid=1 AND status!='confirmed'").fetchone()[0]
            self.send(uid, f"<b>Сводка администратора</b>\nАктивных предложений: {offers}\nОплат вне состава: {review}\nИгроков с ошибками доставки: {dm}\nНе доставлено сообщений: {failed}")
        else:
            raise RuleError("Кнопка устарела. Откройте /admin.")

    def handle(self, update):
        uid = None
        private = False
        q = update.get("callback_query")
        m = update.get("message")
        try:
            if update.get("chat_member"):
                self.member_update(update["chat_member"])
            elif q:
                uid = q["from"]["id"]
                private = q.get("message", {}).get("chat", {}).get("type") == "private"
                chat = q.get("message", {}).get("chat", {}).get("id")
                if not private and chat and chat == int(self.s.get_setting("group_id", self.group) or 0):
                    self.s.group_activity(chat, uid, self.s.clock())
                self.callback(q)
            elif update.get("edited_message"):
                self.spam_message(update["edited_message"], edited=True)
            elif m and m.get("from") and not m["from"].get("is_bot"):
                if self.spam_message(m):
                    return
                uid = m["from"]["id"]
                private = m["chat"]["type"] == "private"
                chat = m["chat"].get("id")
                if not private and chat and chat == int(self.s.get_setting("group_id", self.group) or 0):
                    self.s.group_activity(chat, uid, m.get("date"))
                self.handle_message(m)
        except (RuleError, ValueError, KeyError, IndexError) as exc:
            error = str(exc) if isinstance(exc, RuleError) else "Кнопка или ввод устарели. Откройте /start."
            if q and not private:
                self.api.call("answerCallbackQuery", callback_query_id=q["id"], text=error[:180], show_alert=True)
            elif uid and private:
                self.send(uid, esc(error))
            elif m:
                self.send(m["chat"]["id"], esc(error))
        except APIError as exc:
            LOG.warning("Telegram action failed: %s", exc)
            if q and not private:
                try:
                    self.group_answer(q, "Не удалось показать ответ. Нажмите кнопку ещё раз для проверки.", alert=True)
                except APIError:
                    pass
            if uid and private:
                try:
                    self.send(uid, "Не удалось выполнить действие в Telegram. Повторите позже; сохранённые данные не потеряны.")
                except APIError:
                    pass

    @staticmethod
    def level_chat_tag(level):
        return f"[{level}] ✓"

    def ensure_chat_tag_right(self, group):
        bot = self.api.call("getChatMember", chat_id=group, user_id=self.bot_id)
        if bot.get("status") not in ("administrator","creator") or not bot.get("can_manage_tags"):
            raise RuleError("Для теста включите у бота право админа «Управление тегами» в этой группе.")

    def apply_chat_level_tag(self, group, target, level):
        profile = self.s.user(target)
        if not profile or profile["level"] != level or target not in self.s.verified_level_ids():
            raise RuleError("Подтверждение уровня устарело. Откройте карточку игрока заново.")
        self.ensure_chat_tag_right(group)
        member = self.api.call("getChatMember", chat_id=group, user_id=target)
        if member.get("status") != "member":
            raise RuleError("Для теста нужен обычный участник группы, не администратор.")
        tracked = self.s.roster_level_tag(group,target)
        existing = member.get("tag") or ""
        if existing and (not tracked or existing != tracked["tag"]):
            raise RuleError("У игрока уже есть другой тег Telegram. Бот его не заменяет.")
        tag = self.level_chat_tag(level)
        if self.api.call("setChatMemberTag", chat_id=group,user_id=target,tag=tag) is not True:
            raise RuleError("Telegram не подтвердил установку тега.")
        self.s.keep_roster_level_tag(group,target,level,tag)

    def clear_chat_level_tag(self, tracked):
        group, target, tag = tracked["chat_id"],tracked["user_id"],tracked["tag"]
        self.ensure_chat_tag_right(group)
        member = self.api.call("getChatMember",chat_id=group,user_id=target)
        if member.get("tag")==tag and member.get("status")=="member":
            if self.api.call("setChatMemberTag",chat_id=group,user_id=target,tag="") is not True:
                raise RuleError("Telegram не подтвердил удаление тега.")
        self.s.forget_roster_level_tag(group,target,tag)

    def clean_stale_level_tags(self):
        for tracked in self.s.due_roster_level_tags():
            try:
                self.clear_chat_level_tag(tracked)
            except (APIError, RuleError):
                self.s.delay_roster_level_tag(tracked["chat_id"],tracked["user_id"],tracked["tag"])

    def deliver_vacancies(self):
        for n in self.s.vacancy_tasks():
            try:
                if n['message_id']:
                    self.edit('editMessageText', chat_id=n['user_id'], message_id=n['message_id'],
                              text=esc(n['text']), parse_mode='HTML', reply_markup=n['keyboard'])
                    mid = n['message_id']
                else:
                    mid = self.send(n['user_id'], esc(n['text']), n['keyboard'])['message_id']
                self.s.vacancy_result(n, mid)
            except APIError as exc:
                self.s.vacancy_result(n, error=f'Telegram {exc.code}', permanent=exc.code in (400,403) or n['attempts']>=7,
                                      retry_after=exc.retry_after)
                if exc.code == 429:
                    self.s.setting('telegram_retry_until', self.s.clock()+(exc.retry_after or 30))
                    return False

    def deliver(self):
        if self.s.get_setting('telegram_retry_until', 0)>self.s.clock():
            return
        if self.deliver_vacancies() is False:
            return
        self.clean_stale_level_tags()
        for n in self.s.due_notifications():
            if ((n["kind"] in ("payment_expiry", "play_interest") and n["user_id"] not in self.admins)
                    or not self.s.notification_valid(n)):
                self.s.notification_result(n, "cancelled")
                continue
            try:
                keyboard = json.loads(n["keyboard"]) if n["keyboard"] else kb([[("Турниры", "events")]])
                text = self.s.personal_result_message(n["event_id"], n["user_id"], updated=n["text"] == "updated") if n["kind"] == "personal_result" else n["text"]
                self.send(n["user_id"], esc(text) if n["kind"] != "broadcast" else text, keyboard)
                self.s.notification_result(n, "sent")
            except APIError as exc:
                permanent = exc.code in (400, 403) or n["attempts"] >= 7
                self.s.notification_result(n, "failed" if permanent else "pending",
                                           f"Telegram {exc.code}", exc.retry_after)
                if exc.code == 429:
                    break
            time.sleep(0.06)


def load_env(path):
    if not Path(path).exists():
        return
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))



def start_health_server():
    """Expose a minimal HTTP endpoint only when the host supplies PORT."""
    port = os.environ.get("PORT")
    if not port:
        return None
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/", "/health"):
                self.send_error(404)
                return
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            self.send_response(200 if self.path in ("/", "/health") else 404)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", int(port)), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    LOG.info("HTTP health server listening on port %s", port)
    return server


def configure_private_commands(api):
    api.call("setMyCommands", scope={"type": "all_private_chats"}, commands=[
        {"command": "start", "description": "Меню и регистрация"},
        {"command": "tournaments", "description": "Ближайшие турниры"},
        {"command": "my", "description": "Мои регистрации"},
        {"command": "rating", "description": "Мой Рейтинг 🏆"},
        {"command": "admin", "description": "Админка"},
        {"command": "id", "description": "Мой Telegram ID"},
        {"command": "cancel", "description": "Отменить текущий ввод"},
        {"command": "availability", "description": "Моё время 🎾"},
        {"command": "play", "description": "Хочу сыграть сегодня или завтра"},
    ])
    # Remove the old global command list that appeared in group chats.
    api.call("deleteMyCommands", scope={"type": "default"})


def configure_group_commands(api, chat):
    api.call("setMyCommands", scope={"type": "chat", "chat_id": chat}, commands=[
        {"command": "tournaments", "description": "Ближайшие турниры · ответ в личку"},
        {"command": "rating", "description": "Рейтинг · ответ в личку"},
    ])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Validate local configuration without Telegram connection")
    parser.add_argument("--env", default=".env")
    args = parser.parse_args()
    load_env(args.env)
    token = os.environ.get("BOT_TOKEN", "")
    owner = os.environ.get("OWNER_ID", "")
    if not token or ":" not in token or not owner.isdigit() or int(owner) <= 0:
        raise SystemExit("Заполните BOT_TOKEN и OWNER_ID в .env. Токен нельзя публиковать.")
    admins = sorted({1672677287} | {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()})
    group = os.environ.get("GROUP_ID")
    db_path = Path(os.environ.get("DB_PATH", "data/padel.sqlite3"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(db_path.parent, 0o700)
    levels = list(DEFAULT_LEVELS)
    if not levels or len(levels) > 20 or len(set(levels)) != len(levels):
        raise SystemExit("LEVELS: от 1 до 20 уникальных уровней.")
    lock = open(str(db_path) + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Этот бот уже запущен с данной базой.") from None
    store = Store(db_path)
    os.chmod(db_path, 0o600)
    if args.check:
        print("Конфигурация и база данных готовы. Соединение с Telegram не проверялось.")
        return
    api = Telegram(token)
    info = api.call("getMe")
    # Polling and webhooks cannot run together. Never silently remove an existing webhook.
    webhook = api.call("getWebhookInfo")
    if webhook.get("url"):
        raise SystemExit("У бота уже настроен webhook. Отключите прежний сервис до запуска polling.")
    app = App(store, api, int(owner), admins, int(group) if group else None, info["username"], levels)
    app.bot_id = info["id"]
    try:
        configure_private_commands(api)
    except APIError as exc:
        LOG.warning("Could not set private command scope: %s", exc)
    bound = store.get_setting("group_id", group)
    if bound:
        try:
            configure_group_commands(api, int(bound))
        except (APIError, ValueError) as exc:
            LOG.warning("Could not set group command scope: %s", exc)
        try:
            app.registration_post(int(bound), allow_create=False)
        except (APIError, ValueError) as exc:
            LOG.warning("Could not refresh the existing registration pin: %s", exc)
    running = True
    def stop(*_):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    health_server = start_health_server()
    LOG.info("Bot started: @%s", info["username"])
    last_refresh = 0
    last_backup = 0
    while running:
        try:
            updates = api.call("getUpdates", offset=store.get_setting("offset", 0),
                               timeout=10, allowed_updates=["message", "edited_message", "callback_query", "chat_member"])
            for u in updates:
                app.handle(u)
                store.setting("offset", u["update_id"]+1)
            store.tick()
            app.deliver()
            if time.time() - last_refresh >= 3:
                app.refresh()
                last_refresh = time.time()
            if time.time() - last_backup >= 86400:
                folder = db_path.parent / "backups"
                folder.mkdir(mode=0o700, exist_ok=True)
                target = folder / (datetime.now(TZ).strftime("%Y-%m-%d") + ".sqlite3")
                store.backup(target)
                os.chmod(target, 0o600)
                for p in sorted(folder.glob("*.sqlite3"))[:-7]:
                    p.unlink()
                last_backup = time.time()
        except APIError as exc:
            LOG.warning("Telegram connection: %s", exc)
            time.sleep(min(exc.retry_after or 3, 30))
        except Exception:
            LOG.exception("Unexpected failure; restarting loop")
            time.sleep(3)
    if health_server is not None:
        health_server.shutdown()
        health_server.server_close()
    LOG.info("Stopped cleanly")


if __name__ == "__main__":
    main()
