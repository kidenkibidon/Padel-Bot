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
from contextvars import ContextVar
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from miniapp_backend import MiniApp, menu_url, sync_menu_background
from scoring import validate_scores
from i18n import tr, trf, using_language, language, russian, format_label, included_label, local_keyboard, queued_text
from moderation import ModerationUI
from group_access import GroupAccess, GROUP_TYPES, SECOND_ADMIN_ID, active_member
from format_rounds import KING_FIXED_LABEL
from round_admin import LiveRoundUI
from court_catalog import CourtCatalogUI, MAX_PHOTO_BYTES, crop_banner
from core import AED, LEVEL_BANDS, LEVEL_START_RATINGS, RuleError, Store, validate_payment_url, format_rating_delta, is_training

LOG = logging.getLogger("padel")
TZ = ZoneInfo("Asia/Dubai")
DEFAULT_LEVELS = list(LEVEL_START_RATINGS)
LABELS = {"replacement_payment": "Оплата для замены", "pending_payment": "Ожидает проверки оплаты", "confirmed": "Иду", "ready": "Жду место", "offered": "Предложено место",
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


PODIUM_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def medal_suffix(place):
    return f" {PODIUM_MEDALS[place]}" if place in PODIUM_MEDALS else ""


def player(r, place=None):
    # Public lists use plain profile names, without mentions or profile links.
    name = (r.get("nickname") or r.get("display") or tr('Игрок')).replace("@", "＠")
    return esc(name) + medal_suffix(place) + " · " + esc(r.get("level") or "—")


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
            raise APIError(0, tr('Сетевая ошибка')) from None
        if not result.get("ok"):
            raise APIError(result.get("error_code", 0), result.get("description", tr('Ошибка API')),
                           result.get("parameters", {}).get("retry_after"))
        return result["result"]

    def download_photo(self, file_id):
        meta = self.call("getFile", file_id=file_id)
        if meta.get("file_size", 0) > MAX_PHOTO_BYTES or not meta.get("file_path"):
            raise RuleError(tr('Не удалось открыть фото. Пришлите изображение размером до 8 МБ.'))
        try:
            with urllib.request.urlopen(self.file_base + quote(meta["file_path"], safe="/"), timeout=15) as response:
                raw = response.read(MAX_PHOTO_BYTES + 1)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RuleError(tr('Не удалось скачать фото. Попробуйте отправить его ещё раз.')) from None
        if len(raw) > MAX_PHOTO_BYTES:
            raise RuleError(tr('Фото слишком большое. Пришлите изображение до 8 МБ.'))
        return raw

    def send_banner(self, uid, jpeg):
        boundary = secrets.token_hex(24)
        chunks = []
        for key, value in (("chat_id", str(uid)), ("caption", tr('Предпросмотр шапки турнира · 1200 × 500'))):
            chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n"
                           f"\r\n{value}\r\n").encode())
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                       'filename="court.jpg"\r\nContent-Type: image/jpeg\r\n\r\n').encode())
        chunks.extend((jpeg, f"\r\n--{boundary}--\r\n".encode()))
        return self.request("sendPhoto", b"".join(chunks), "multipart/form-data; boundary=" + boundary)

    def send(self, chat, text, keyboard=None, **extra):
        return self.call("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
                         link_preview_options={"is_disabled": True}, **({"reply_markup": keyboard} if keyboard else {}), **extra)


_telegram_role = ContextVar("telegram_access_role", default=None)


class App(LiveRoundUI, CourtCatalogUI, ModerationUI):
    def __init__(self, store, api, owner, admins=(), group=None, username=None, levels=None, *, lock_group=False):
        self.s, self.api, self.owner = store, api, owner
        self.admins = set(admins) | {owner}
        self.s.setting("result_admins", sorted(self.admins))
        self.group = group
        self.access = GroupAccess(self) if lock_group else None
        self.username = username or "padel_escape_bot"
        self.levels = levels or DEFAULT_LEVELS
        self.mini_app_url = None

    def is_admin(self, uid, member=None):
        if uid not in self.admins or not self.access:
            return uid in self.admins
        if member is None:
            role = _telegram_role.get()
            if role and role[0] == uid:
                member = role[1]
            else:
                bound = self.access.bound()
                if not bound:
                    return False
                try:
                    member = self.access.member(bound, uid)
                except APIError:
                    return False
        return self.access.allowed_admin(uid, member)

    def admin(self, uid):
        if not self.is_admin(uid):
            raise RuleError(tr('Доступ только для администрации.'))

    def group_id(self):
        g = self.s.get_setting("group_id", self.group)
        if not g:
            raise RuleError(tr('Сначала владелец должен выполнить /bind в тестовой группе.'))
        return int(g)

    def send(self, uid, text, keyboard=None):
        return self.api.send(uid, text, keyboard)

    def court_banner_photo(self, uid, file_id):
        self.admin(uid)
        original = self.api.download_photo(file_id)
        try:
            banner = crop_banner(original)
        except (OSError, ValueError, SyntaxError):
            raise RuleError(tr('Не удалось обработать фото. Пришлите другое изображение.')) from None
        result = self.api.send_banner(uid, banner)
        # Telegram may return several resolutions; retain the highest one to reuse in events.
        photos = result.get("photo") or []
        if not photos or not photos[-1].get("file_id"):
            raise RuleError(tr('Шапка не сохранилась. Пришлите фото ещё раз.'))
        return photos[-1]["file_id"]

    def menu(self, uid, show_commands=False):
        rows = [[(tr('Ближайшие турниры'), "events"), (tr('Мои регистрации'), "mine")],
                [(tr('Моя очередь'), "waiting"), (tr('Мой профиль'), "profile")],
                [(tr('Мой Рейтинг 🏆'), "ranking:all:0"), (tr('Мои результаты'), "history:0")],
                [(tr('Моё время 🎾'), "avail"), (tr('Хочу сыграть'), "interest")]]
        rows.append([("🇷🇺 Русский" if language() == "en" else "🇬🇧 English",
                      "lang:ru" if language() == "en" else "lang:en")])
        if self.is_admin(uid):
            rows.append([(tr('Админка'), "admin")])
        if show_commands:
            rows.insert(0, [("Commands" if language() == "en" else "Команды", "commands")])
        keyboard = kb(rows)
        return self.send(uid, tr('🎾 <b>PADEL ESCAPE</b>\nВыберите действие:'), keyboard)

    def open_commands(self, uid):
        english = language() == "en"
        registered = bool((self.s.user(uid) or {}).get("level"))
        rows = [[(f"/tournaments · {tr('Ближайшие турниры')}", "events")]]
        if registered:
            rows += [[(f"/my · {tr('Мои регистрации')}", "mine")],
                     [(f"/rating · {tr('Мой Рейтинг 🏆')}", "ranking:all:0")]]
        else:
            rows.append([("Choose your level" if english else "Выбрать уровень", "commands_register")])
        if self.is_admin(uid):
            rows.append([(f"/admin · {tr('Админка')}", "admin")])
        if registered:
            rows.append([(f"/start · {tr('Меню')}", "menu")])
        keyboard = kb(rows)
        return self.send(uid, "<b>Commands</b>" if english else "<b>Команды</b>", keyboard)

    def mini_app_button(self):
        label = "🎾 Open Mini App" if language() == "en" else "🎾 Открыть Mini App"
        return [{"text": label, "web_app": {"url": self.mini_app_url}}]

    def select_language(self, uid, choice):
        if choice not in ("ru", "en"):
            raise RuleError(tr('Неизвестный язык.'))
        self.s.setting(f"language:{uid}", choice)
        with using_language(choice):
            try:
                self.api.call("setMyCommands", scope={"type":"chat","chat_id":uid}, commands=private_commands())
            except APIError:
                pass
            if (self.s.user(uid) or {}).get("level"):
                return self.menu(uid)
            return self.level_prompt(uid) if (self.s.session(uid) or {}).get("kind") == "register" else self.start_registration(uid)

    def profile(self, uid):
        u = self.s.user(uid)
        if not u or not u["level"]:
            return self.start_registration(uid)
        return self.send(uid, player(u, self.s.current_podium().get(uid)) + trf('\n🎾 Сыграно турниров: {0}', format((self.s.tournaments_played(uid)), ''))
                         + "\n" + self.rating_profile_text(uid)
                         + tr('\nБуквенный уровень обновляется автоматически по текущему рейтингу после учтённых турниров.'),
                         kb([[(tr('Никнейм'), "nickname"), (tr('Мои результаты'), "history:0")],
                             [(tr('Меню'), "menu")]]))

    def private_panel(self, uid, text, rows, mid=None):
        if mid:
            return self.edit("editMessageText", chat_id=uid, message_id=mid, text=text,
                             parse_mode="HTML", reply_markup=kb(rows))
        return self.send(uid, text, kb(rows))

    def availability_panel(self, uid, step="days", days=None, periods=None, mid=None):
        if days is None:
            days, periods = self.s.player_availability(uid)
        if step == "days":
            daily = [(("✓ " if days & (1 << i) else "") + tr(name),
                      f"avail:days:{days ^ (1 << i)}:{periods}") for i, name in enumerate(DAYS)]
            rows = [daily[i:i+2] for i in range(0, 7, 2)]
            rows.append([(tr('Все дни'), f"avail:days:127:{periods}")])
            if days:
                rows.append([(tr('Далее →'), f"avail:times:{days}:{periods}")])
            if self.s.player_availability(uid)[0]:
                rows.append([(tr('Очистить расписание'), "avail:clear:0:0")])
            text = tr('<b>Моё время 🎾</b>\nОтметьте все дни, когда обычно можете играть. Время укажете на следующем шаге.')
        else:
            rows = [[(("✓ " if periods & (1 << i) else "") + tr(name),
                      f"avail:times:{days}:{periods ^ (1 << i)}") for i, name in enumerate(AVAIL_PERIODS)]]
            if days and periods:
                rows.append([(tr('Сохранить'), f"avail:save:{days}:{periods}")])
            rows.append([(tr('← Дни недели'), f"avail:days:{days}:{periods}")])
            selected = ", ".join(tr(name) for i, name in enumerate(DAYS) if days & (1 << i))
            text = (tr('<b>Моё время 🎾</b>\n') + esc(selected) +
                    tr('\n\nВыберите один или несколько периодов для этих дней. Время по Дубаю:\nУтро 06:00–12:00 · День 12:00–17:00 · Вечер 17:00–00:00.'))
        rows.append([(tr('В меню'), "menu")])
        return self.private_panel(uid, text, rows, mid)

    def interest_days(self):
        today = datetime.fromtimestamp(self.s.clock(), TZ).date()
        return today, today + timedelta(days=1)

    def interest_panel(self, uid, mid=None):
        dates = [day.isoformat() for day in self.interest_days()]
        selected = self.s.play_interest_dates(uid, dates)
        rows = []
        for label, day in zip((tr('Сегодня'), tr('Завтра')), dates):
            active = day in selected
            rows.append([(f"{'✓ ' if active else ''}{label} · {day[8:10]}.{day[5:7]}",
                          f"interest:set:{day}:{0 if active else 1}")])
        rows.append([(tr('В меню'), "menu")])
        text = (tr('<b>Хочу сыграть 🎾</b>\nМожно отметить оба дня по Дубаю. Нажмите повторно, чтобы убрать отметку.\nЗапрос увидят только админы. Это не запись на турнир.'))
        return self.private_panel(uid, text, rows, mid)

    def availability_admin(self, uid, parts, mid=None):
        self.admin(uid)
        tab = parts[1] if len(parts) > 1 else "week"
        today, tomorrow = self.interest_days()
        rows = [[(tr('Неделя'), "avadmin:week"), (tr('Сегодня'), "avadmin:0:0"), (tr('Завтра'), "avadmin:1:0")]]
        if tab == "week":
            total, summary = self.s.availability_summary()
            lines = [tr('<b>Доступность игроков 🎾</b>'), trf('Заполнили расписание: {0}', format((total), '')),
                     tr('По Дубаю: утро / день / вечер'), ""]
            lines += [f"{tr(day)}: <b>{a} / {b} / {c}</b>" for day, (a,b,c) in zip(DAYS, summary)]
        elif tab in ("0", "1"):
            day = (today,tomorrow)[int(tab)]
            count, page, pages, roster = self.s.play_interest_roster(day.isoformat(), int(parts[2]))
            lines = [trf('<b>Хотят сыграть · {0}</b>', format((day), f'%d.%m')), trf('Игроков: {0}', format((count), ''))]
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
            raise RuleError(tr('Откройте статистику заново.'))
        rows.append([(tr('В админку'), "admin")])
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
                    raise RuleError(tr('Откройте запрос заново.'))
                if day not in dates:
                    return self.interest_panel(uid, mid)
                expires = datetime.combine(dates[day] + timedelta(days=1), datetime.min.time(), TZ)
                if not self.s.user(uid).get("private_started"):
                    raise RuleError(tr('Нажмите /start в личке бота.'))
                self.s.set_play_interest(uid, day, value == "1", min(dates), self.admins, expires.timestamp(),
                                         kb([[("Кто хочет сыграть", "avadmin:week")]]))
            return self.interest_panel(uid, mid)
        if len(parts) == 1:
            return self.availability_panel(uid, mid=mid)
        _, step, d, p = parts
        days, periods = int(d), int(p)
        if not (0 <= days <= 127 and 0 <= periods <= 7):
            raise RuleError(tr('Откройте расписание заново.'))
        if step in ("days", "times"):
            return self.availability_panel(uid, step, days, periods, mid)
        if step not in ("save", "clear") or step == "save" and not (days and periods):
            raise RuleError(tr('Выберите дни и периоды.'))
        self.s.save_player_availability(uid, days if step == "save" else 0, periods if step == "save" else 0)
        result = tr('Расписание сохранено.') if step == "save" else tr('Расписание очищено.')
        return self.private_panel(uid, result, [[(tr('Моё время 🎾'), "avail"), (tr('В меню'), "menu")]], mid)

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
        podium = self.s.current_podium() if entries and e["status"] in ("published", "closed") else {}
        n = sum(r["status"] == "confirmed" for r in entries)
        waiting = sum(r["status"] == "ready" for r in entries)
        unsure = sum(r["status"] == "unsure" for r in entries)
        no = sum(r["status"] == "declined" for r in entries)
        lines = [f"<b>PADEL ESCAPE{(' · ' + esc(format_label(e['format']))) if e.get('format') else ''}</b>"]
        details, venue, participation, signups = [], [], [], []
        checked = self.s.verified_level_ids()
        if organizer:
            lines.append(trf('Код турнира: <code>T-{0}</code>', format((e['id']), f'05d')))
        if e.get("start"):
            start = datetime.fromtimestamp(e["start"], TZ)
            details.append(f"📅 <b>{tr(DAYS[start.weekday()])}, {start:%d.%m.%Y}</b>")
            end = start + timedelta(minutes=e.get("duration") or 0)
            hours = f"{start:%H:%M}" + (f"–{end:%H:%M}" if e.get("duration") else "")
            duration = trf(' · {0} мин', format((e['duration']), '')) if e.get("duration") else ""
            details.append(trf('🕒 <b>{0}</b>{1} · Дубай', format((hours), ''), format((duration), '')))
        elif e.get("duration"):
            details.append(trf('Продолжительность: {0} мин', format((e['duration']), '')))
        if e.get("court"):
            venue.append("📍 <b>" + esc(e["court"]) + "</b>")
        if e.get("location"):
            venue.append(trf('<a href="{0}">🗺 Открыть карту</a>', format((esc(e["location"])), '')))
        if raw.get("levels"):
            details.append(tr('Уровни: ') + esc(", ".join(e["levels"])))
        if raw.get("price") is not None:
            participation.append(trf('💰 <b>{0} {1}</b> с человека', format((money(e['price'])), ''), format((esc(e.get('currency') or '')), '')))
        if e.get("included"):
            participation.append(tr('✅ Включено: ') + esc(included_label(e["included"])))
        if is_training(e):
            details.append(tr('<b>Без рейтинга</b>'))
            details.append(tr('Тренер: ') + esc(e["coach"][:48]) if e.get("coach") else tr('Без тренера'))
            if e.get("capacity"):
                signups.append(trf('👥 Мест: {0}', format((e['capacity']), '')))
        elif e.get("capacity"):
            courts = e["capacity"] // 4
            court_label = tr('корт') if courts == 1 else tr('корта') if 2 <= courts <= 4 else tr('кортов')
            signups.append(trf('👥 {0} игроков · {1} {2}', format((e['capacity']), ''), format((courts), ''), format((court_label), '')))
        if raw.get("close_at"):
            close = datetime.fromtimestamp(e["close_at"], TZ).strftime("%d.%m %H:%M")
            signups.append(trf('Запись до {0} (Дубай)', format((close), '')))
        signups.append(f"<b>{tr(STATUSES[e['status']])}</b>")
        if self.s.strict_payment(e) and (held:=sum(r["status"]=="pending_payment" for r in entries)):
            signups.append(trf('Мест временно удерживается под оплату: {0}',str(held)))
        if e["status"] not in ("draft", "trash"):
            signups.append(trf('<b>Идут: {0}/{1}</b>\nОчередь: {2} · Думает: {3} · Не идут: {4}', format((n), ''), format((e['capacity']), ''), format((waiting), ''), format((unsure), ''), format((no), '')))
        text = "\n\n".join("\n".join(block) for block in (lines, details, venue, participation, signups) if block)
        if self.s.strict_payment(e):
            payment_note = tr('\n\n<b>Подтверждение после оплаты.</b> «Иду» удерживает место обычно на 30 минут (или до срока организатора). После оплаты нажмите «Я оплатил» в личном чате. Не платите до получения резерва.')
        else:
            payment_note = tr('\n\n<b>Оплата не подтверждается автоматически.</b>') if self.payment_button(e) else ""
        # Keep full names in the paginated list; leave room for its pointer in photo captions.
        suffix = tr('\n… Полный список — по кнопке ниже.')
        for title, states in ((tr('Идут'), ("confirmed",)), (tr('Очередь'), ("ready",)), (tr('Думает'), ("unsure",)), (tr('Не идут'), ("declined",))):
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
                place = podium.get(r["user_id"])
                label = (esc(compact["display"].replace("@", "＠")) + tr(' · гость')) if r.get("guest") else player(compact, place)
                if not r.get("guest") and (r["user_id"] in checked or (organizer and r["status"] == "confirmed")):
                    rating = self.s.rating_profile(r["user_id"])["rating"]
                    name = (compact.get("nickname") or compact.get("display") or tr('Игрок')).replace("@", "＠")
                    label = f"{esc(name)}{medal_suffix(place)} · {rating:.3f} {esc(compact.get('level') or '—')}"
                mark = " ☑️" if r["user_id"] in checked else ""
                line = f"\n{index}. {label}{mark}"
                if index == 1:
                    line = heading + line
                if r["status"] in ("unsure", "offered"):
                    line += " · " + tr(LABELS[r["status"]])
                if telegram_length(text + line + suffix + payment_note) > budget:
                    return text + suffix + payment_note
                text += line
        return text + payment_note

    @staticmethod
    def payment_button(e):
        link = e.get("payment_url")
        if link and e["status"] in ("draft", "published", "closed"):
            return {"text": tr('💳 ОПЛАТИТЬ'), "url": link, "style": "success"}

    def event_keyboard(self, eid, event=None, group_card=False):
        event = event if event is not None else self.s.event(eid)
        if event["status"] == "cancelled":
            return kb([])
        keyboard = kb([[(tr('Иду'), f"go:{eid}"), (tr('Не иду'), f"no:{eid}"), (tr('Думаю'), f"queue:{eid}")],
                  [(tr('Списки игроков'), f"list:{eid}:0")]])
        if (not self.s.strict_payment(event)) and (button := self.payment_button(event)):
            keyboard["inline_keyboard"].insert(0, [button])
        if group_card and event["status"] in ("published", "closed", "completed"):
            keyboard["inline_keyboard"].append([{"text":"Translate to English",
                "url":f"https://t.me/{self.username}?start=en_{eid}"}])
        return keyboard

    def roster_text(self, eid, page=0):
        entries = self.public_roster(eid)
        pages = max(1, (len(entries) + 14) // 15)
        page = min(max(0, page), pages - 1)
        lines = [trf('<b>Состав турнира</b> · {0}/{1}', format((page+1), ''), format((pages), ''))]
        selected = entries[page*15:(page+1)*15]
        checked = self.s.verified_level_ids()
        podium = self.s.current_podium()
        for index, r in enumerate(selected, page*15+1):
            place = podium.get(r["user_id"])
            label = esc(r["display"].replace("@", "＠")) + tr(' · гость') if r.get("guest") else player(r, place)
            if r["user_id"] in checked:
                name = (r.get("nickname") or r.get("display") or tr('Игрок')).replace("@", "＠")
                rating = self.s.rating_profile(r["user_id"])["rating"]
                label = f"{esc(name)}{medal_suffix(place)} · {rating:.3f} {esc(r.get('level') or '—')} ☑️"
            lines.append(f"{index}. {label} — {tr(LABELS[r['status']])}")
        if not entries:
            lines.append(tr('Пока никто не записался.'))
        rows = []
        nav = []
        if page:
            nav.append(("←", f"list:{eid}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"list:{eid}:{page+1}"))
        if nav:
            rows.append(nav)
        rows.append([(tr('Открыть турнир'), f"event:{eid}")])
        return "\n".join(lines), kb(rows)

    def send_photo_card(self, chat, event, keyboard):
        return self.api.call("sendPhoto", chat_id=chat, photo=event["photo"],
                             caption=self.card_text(event, budget=1024), parse_mode="HTML",
                             **({"reply_markup": keyboard} if keyboard else {}))

    def show_event(self, uid, eid):
        e = self.s.event(eid)
        if e["status"] in ("draft", "trash") and not self.is_admin(uid):
            raise RuleError(tr('Турнир ещё не опубликован.'))
        keyboard = self.event_keyboard(eid, e) if e["status"] not in ("draft", "trash") else (
            {"inline_keyboard": [[self.payment_button(e)]]} if self.payment_button(e) else None)
        if keyboard and self.s.strict_payment(e) and (self.s.entry(eid,uid) or {}).get("status")=="pending_payment":
            keyboard["inline_keyboard"].insert(0,[(dict(text=tr('Мой резерв / оплата'),callback_data=f"pay_hold:{eid}"))])
        if e.get("photo"):
            return self.send_photo_card(uid, e, keyboard)
        return self.send(uid, self.card_text(e), keyboard)

    @russian
    def refresh(self):
        for e in self.s.events():
            if e["status"] in ("draft", "trash") or not e["dirty"]:
                continue
            try:
                eid = e["id"]
                if e["status"] == "cancelled" and not (e["roster_msg"] or e["photo_msg"]):
                    with self.s.db() as c:
                        c.execute("UPDATE events SET dirty=0 WHERE id=?", (eid,))
                    continue
                group = self.group_id()
                keyboard = self.event_keyboard(eid, e, group_card=True)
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
        if mode == "trash":
            self.admin(uid)
        now = self.s.clock()
        events = []
        for e in self.s.events():
            if mode in ("admin_events", "drafts", "trash", "copy_events", "completed_events"):
                if ((mode == "drafts" and e["status"] == "draft") or
                    (mode == "trash" and e["status"] in ("trash", "cancelled")) or
                    (mode == "completed_events" and e["status"] == "completed") or
                    (mode == "copy_events" and e["status"] not in ("trash", "cancelled")) or
                    (mode == "admin_events" and e["status"] in ("published", "closed"))):
                    events.append(e)
                continue
            if e["status"] not in ("published", "closed") or e["start"] + e["duration"]*60 <= now:
                continue
            en = self.s.entry(e["id"], uid)
            if mode == "mine" and (not en or en["status"] not in ("confirmed","pending_payment")):
                continue
            if mode == "waiting" and (not en or en["status"] != "ready"):
                continue
            events.append(e)
        pages = max(1, (len(events)+9)//10)
        page = min(max(page, 0), pages-1)
        rows = []
        for e in events[page*10:(page+1)*10]:
            dt = datetime.fromtimestamp(e["start"], TZ).strftime("%d.%m %H:%M") if e.get("start") else tr('Без даты')
            prefix = "copy" if mode == "copy_events" else "ae" if mode in ("admin_events", "drafts", "trash", "completed_events") else "event"
            ref = f"T-{e['id']:05d} · " if prefix != "event" else ""
            details = (" · " + (format_label(e.get("format")) or tr('Без формата'))[:18] + " · " + tr(STATUSES[e["status"]])) if ref else ""
            rows.append([(f"{ref}{dt} · {(e.get('court') or tr('Без названия'))[:30]}{details}", f"{prefix}:{e['id']}")])
        nav = []
        if page:
            nav.append(("←", f"eventpage:{mode}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"eventpage:{mode}:{page+1}"))
        if nav:
            rows.append(nav)
        if mode == "trash":
            if events:
                rows.append([(tr('Удалить всё'), "trash_clear")])
            rows.append([(tr('Назад'), "admin")])
        self.send(uid, trf('Турниры · {0}/{1}', format((page+1), ''), format((pages), '')) if events else tr('В этом разделе пока нет турниров.'), kb(rows))

    def trash_confirmation(self, uid, event_id=None):
        self.admin(uid)
        token = secrets.token_hex(12)
        if event_id is None:
            count, snapshot = self.s.trash_snapshot()
            if not count:
                return self.event_list(uid, "trash")
            target = {"snapshot": snapshot}
            text = tr('Удалить все турниры из корзины навсегда? Восстановить их будет нельзя.') + f" ({count})"
            label = tr('Удалить всё')
        else:
            if self.s.event(event_id)["status"] not in ("trash", "cancelled"):
                raise RuleError(tr('Удалять можно только турниры из корзины.'))
            target = {"event_id": event_id}
            text = tr('Окончательно удалить турнир? Восстановить его будет нельзя.')
            label = tr('Удалить навсегда')
        self.s.setting(f"trash_confirm:{uid}", {**target, "token": token, "expires": self.s.clock() + 300})
        return self.send(uid, text, kb([[(label, f"trash_confirm:{token}"),
                                         (tr('Отмена'), f"trash_abort:{token}")]]))

    def start_registration(self, uid, pending=None):
        self.s.session(uid, {"kind": "register", "step": "level", "pending": pending})
        self.level_prompt(uid)

    def level_prompt(self, uid):
        rows = [[(f"{level} · {LEVEL_START_RATINGS[level]:.3f}", f"level_v2:{level}")] for level in self.levels]
        rows.append([("🇷🇺 Русский" if language() == "en" else "🇬🇧 English",
                      "lang:ru" if language() == "en" else "lang:en")])
        rows.append([("Commands" if language() == "en" else "Команды", "commands")])
        self.send(uid, tr('Выберите свой стартовый уровень игры. Далее числовой рейтинг и буквенный уровень будут обновляться по результатам турниров.'), kb(rows))

    def admin_menu(self, uid):
        self.admin(uid)
        self.send(uid, tr('<b>Административная панель</b>'), kb([
            [(tr('Корты'), "courts"), (tr('Турниры'), "admin_events")],
            [(tr('Тренировка'), "new_training")],
            [(tr('Найти турнир по коду'), "tsearch"), (tr('Найти игрока по коду'), "psearch")],
            [(tr('Черновики'), "drafts"), (tr('Корзина'), "trash")],
            [(tr('Завершённые / результаты'), "completed_events")],
            [(tr('Копировать турнир'), "copy_events")],
            [(tr('Участники'), "users:0"), (tr('Сводка'), "tasks")],
            [(tr('Доступность и запросы 🎾'), "avadmin:week")],
            [(tr('Рассылка'), "broadcast"), (tr('Закреп регистрации'), "registration_post")],
            [(tr('Настройки'), "settings"), (tr('Как считается рейтинг'), "rating_rules")],
            *([[(tr('Антиспам'), "spam")]] if uid == self.owner else []),
        ]))

    def admin_event(self, uid, eid):
        self.admin(uid)
        e = self.s.event(eid)
        if e["status"] == "cancelled":
            self.send(uid, self.card_text(e, organizer=True), kb([
                [(tr('Игроки / оплаты'), f"participants:{eid}:0")],
                [(tr('Удалить навсегда'), f"delete_draft:{eid}")],
                [(tr('Назад'), "trash")]]))
            return
        if e["status"] in ("draft", "trash"):
            rows = ([[(tr('Продолжить'), f"edit:{eid}"), (tr('Предпросмотр'), f"preview:{eid}")],
                     [(tr('Ссылка на оплату'), f"edit_pay_url:{eid}")],
                     [(tr('Опубликовать'), f"publish:{eid}"), (tr('В корзину'), f"trash_draft:{eid}")],
                      [(tr('Добавить гостя без регистрации'), f"signup_guest:{eid}"), (tr('Гости'), f"signup_guests:{eid}")]]
                    if e["status"] == "draft" else
                    [[(tr('Восстановить'), f"restore_draft:{eid}"), (tr('Удалить навсегда'), f"delete_draft:{eid}")]])
            self.send(uid, self.card_text(e, organizer=True), kb(rows))
            return
        if e["status"] == "completed" and is_training(e):
            self.send(uid,self.card_text(e,organizer=True) + tr('\n\nТренировка завершена. Рейтинг не начислялся.'),
                      kb([[(tr('Игроки / оплаты'), f"participants:{eid}:0"), (tr('Повторить тренировку'), f"repeat:{eid}")],
                          [(tr('Завершённые'), "completed_events")]]))
            return
        if e["status"] == "completed":
            places = self.s.results(eid)
            label = tr('Изменить результаты') if places else tr('Ввести результаты')
            self.send(uid, self.card_text(e, organizer=True))
            self.send(uid, self.results_text(eid, places), kb([
                [(label, f"complete:{eid}")],
                [(tr('Игроки / оплаты'), f"participants:{eid}:0"), (tr('Повторить турнир'), f"repeat:{eid}")],
                *([[(tr('Раунды и счёт'), f"lr_hub:{eid}")]] if self.live_format(e) else []),
                [(tr('Срок оплаты'), f"pay_setup:{eid}"), (tr('Завершённые турниры'), "completed_events")],
                *([] if places else [[(tr('Внести пропущенного игрока'), f"add:{eid}")]])]))
            return
        entries = self.s.entries(eid)
        active = [r for r in entries if r["status"] == "confirmed"]
        paid = [r for r in active if r["paid"]]
        received = sum(r["paid_amount"] for r in entries if r["paid"])
        remaining = sum(e["price"] for r in active if not r["paid"])
        other_paid = sum(r["paid"] and r["status"] != "confirmed" for r in entries)
        self.send(uid, self.card_text(e, organizer=True) +
                  trf('\n\n<b>Только для администрации</b>\nОплатили: {0} из {1}\nПолучено (включая отмены): {2} {3}\nОсталось по текущему составу: {4} {5}\nОплаты вне основного состава для проверки: {6}', format((len(paid)), ''), format((len(active)), ''), format((money(received)), ''), format((esc(e['currency'])), ''), format((money(remaining)), ''), format((esc(e['currency'])), ''), format((other_paid), '')),
                  kb([
                      [(tr('Предпросмотр'), f"preview:{eid}"), (tr('Редактировать'), f"edit:{eid}")],
                      *([[(tr('Ссылка на оплату'), f"edit_pay_url:{eid}")]] if e["status"] in ("published", "closed") else []),
                      [(tr('Игроки / оплаты'), f"participants:{eid}:0"), (tr('Повторить турнир'), f"repeat:{eid}")],
                      [(tr('Опубликовать'), f"publish:{eid}"), (tr('Закрыть запись'), f"close:{eid}")],
                      *([[(tr('Раунды и счёт'), f"lr_hub:{eid}")]] if self.live_format(e) and e["status"] in ("published", "closed") else []),
                      [((tr('Завершить тренировку'), f"finish_training:{eid}") if is_training(e) else
                         (tr('Завершить'), f"complete:{eid}")), (tr('Отменить'), f"cancel_event:{eid}")],
                      [(tr('Рассылка игрокам'), f"broadcast_event:{eid}"), (tr('Закрепить'), f"pin:{eid}")],
                      [(tr('Добавить игрока'), f"add:{eid}")],
                      *([[(tr('Добавить гостя без регистрации'), f"signup_guest:{eid}"), (tr('Гости'), f"signup_guests:{eid}")]]
                         if e["status"] in ("published", "closed") else []),
                      *([[(tr('Срок оплаты'), f"pay_setup:{eid}")]] if e["status"] in ("published", "closed") else []),
                  ]))

    def payment_timer_callback(self, uid, parts):
        eid = int(parts[1])
        timer = self.s.payment_timer(eid)
        if parts[0] == "pay_setup":
            if self.s.event(eid)["status"] not in ("published", "closed", "completed"):
                raise RuleError(tr('Срок оплаты доступен только для опубликованного или проведённого турнира.'))
            if timer and timer["state"] in ("armed", "expired"):
                due = datetime.fromtimestamp(timer["due"], TZ).strftime("%d.%m %H:%M")
                status = trf('Срок оплаты: {0} (Дубай).', format((due), '')) if timer["state"] == "armed" else tr('Срок оплаты истёк. Организатор таймера может выбрать действие в уведомлении.')
                self.send(uid, status, kb([[(tr('К турниру'), f"ae:{eid}")]]))
                return
            version = timer["version"] if timer else 0
            prompt = tr('Напомнить вам по истечении срока оплаты через…')
            action = "start"
        else:
            version = int(parts[2])
            action = parts[3]
            if action != "more":
                if action not in ("start", "extend", "remind", "skip"):
                    raise RuleError(tr('Кнопка устарела.'))
                hours = int(parts[4]) if action in ("start", "extend") else None
                due = self.s.payment_timer_action(uid, eid, version, action, hours)
                if action in ("start", "extend"):
                    until = datetime.fromtimestamp(due, TZ).strftime("%d.%m %H:%M")
                    response = trf('Срок оплаты: {0} (Дубай). Тогда бот напомнит вам, а не игрокам.', format((until), ''))
                elif action == "remind":
                    response = tr('Запрошено личное напоминание только подтвердившим участие без отметки об оплате.')
                else:
                    response = tr('Пропущено. Игрокам ничего не отправлено.')
                self.send(uid, response, kb([[(tr('К турниру'), f"ae:{eid}")]]))
                return
            if (not timer or timer["version"] != version or timer["admin_id"] != uid or
                    timer["state"] != "expired" or self.s.event(eid)["status"] not in ("published", "closed", "completed")):
                raise RuleError(tr('Кнопка устарела или предназначена другому администратору.'))
            prompt = tr('На сколько продлить срок оплаты с этого момента?')
            action = "extend"
        self.send(uid, trf('Турнир T-{0}. {1}', format((eid), f'05d'), format((prompt), '')),
                  kb([[(trf('{0} ч', format((hours), '')), f"pay:{eid}:{version}:{action}:{hours}") for hours in (1, 2, 3, 4)],
                      [(tr('К турниру'), f"ae:{eid}")]]))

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
        buttons = [[(tr('Найти игрока'), "users_search")]] if eid is None else []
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
                paid = tr('✓ Оплачено') if r["paid"] else tr('Не оплачено')
                if r["status"]=="pending_payment":
                    hold=self.s.payment_hold(eid,rid)
                    paid=tr('Заявлена оплата') if hold and hold["claimed"] else tr('Резерв под оплату')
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
            text = trf('Поиск: <b>{0}</b> · найдено: {1}', format((esc(search['query'])), ''), format((len(rows)), ''))
            if rows:
                text += trf(' · страница {0}/{1}', format((page+1), ''), format((pages), ''))
            else:
                text += tr('\nПопробуйте другую часть имени. Видны только зарегистрированные в боте.')
            buttons.append([(tr('Все участники'), "users:0")])
        else:
            text = trf('Участники · {0}/{1} · всего {2}', format((page+1), ''), format((pages), ''), format((len(rows)), ''))
            if eid is None:
                count = sum(bool(r["upcoming"]) for r in rows)
                text += trf('\n🟢 Записаны на будущие игры: {0} · — пока без места в рейтинге.', format((count), ''))
        self.send(uid, text, kb(buttons))

    def withdraw_prompt(self, uid, eid, target):
        self.admin(uid)
        expected = self.s.withdraw_preview(eid, target)
        token = secrets.token_hex(4)
        profile = self.s.user(target)
        self.pause_wizard(uid)
        self.s.session(uid, {"kind":"withdraw_review","token":token,"eid":eid,
                              "target":target,"expected":expected})
        text = trf('Снять игрока {0} с турнира T-{1}? Место освободится.', format((player(profile)), ''), format((eid), f'05d'))
        if expected[3]:
            text += tr('\nОтметка об оплате сохранится для проверки. Возврат не производится автоматически.')
        self.send(uid, text, kb([[(tr('Подтвердить снятие'), f"withdraw_yes:{token}"),
                                 (tr('Отмена'), f"withdraw_no:{token}")]]))

    def person(self, uid, target, eid=None, return_page=None):
        self.admin(uid)
        u = self.s.user(target)
        if not u:
            raise RuleError(tr('Игрок не найден.'))
        checked = target in self.s.verified_level_ids()
        text = player(u)
        text += trf('\n🎾 Сыграно турниров: {0}', format((self.s.tournaments_played(target)), ''))
        text += "\n" + self.rating_profile_text(target, checked=checked)
        rows = [[(tr('Изменить уровень'), f"changelevel:{target}:{eid or 0}")]]
        if u.get("level"):
            current_level = self.s.rating_profile(target)["level"]
            back = f":{return_page}" if return_page is not None else ""
            rows.append([(tr('Снять подтверждение уровня') if checked else tr('☑️ Подтвердить уровень'),
                          f"verify_level:{target}:{current_level}:{int(not checked)}:{eid or 0}{back}")])
        group = self.s.get_setting("group_id", self.group)
        if group and checked:
            rows.append([(tr('Тег уровня в чате · тест'), f"tag_level_test:{target}")])
        if group and self.s.roster_level_tag(int(group), target):
            rows.append([(tr('Убрать тестовый тег из чата'), f"tag_level_clear:{target}")])
        if u["dm_error"]:
            text += tr('\n⚠ Личные сообщения не доставлены.')
        if eid is not None:
            en = self.s.entry(eid, target)
            if not en:
                raise RuleError(tr('Нет записи игрока.'))
            text += trf('\nСтатус: {0}\nОплата: ', format((tr(LABELS[en['status']])), '')) + (tr('Оплачено') if en["paid"] else tr('Не оплачено'))
            event = self.s.event(eid)
            if en["status"]=="pending_payment":
                hold=self.s.payment_hold(eid,target)
                if hold and hold["claimed"]:
                    text += tr('\n⚠ Игрок заявил оплату. Подтвердите её или явно отклоните.')
            rows += [[(tr('Оплачено'), f"paid:{eid}:{target}:1"), (tr('Не оплачено'), f"paid:{eid}:{target}:0")],
                     [(tr('В основной состав'), f"move:{eid}:{target}:go")]]
            if en["status"] == "confirmed":
                if event["status"] in ("published", "closed"):
                    rows += [[(tr('Снять с турнира'), f"withdraw:{eid}:{target}"),
                              (tr('Статус «Думает»'), f"move:{eid}:{target}:queue")]]
            else:
                rows += [[(tr('Статус «Думает»'), f"move:{eid}:{target}:queue"), (tr('Не идёт'), f"move:{eid}:{target}:no")]]
            if en["status"] == "confirmed":
                if not self.s.results(eid) and self.s.event(eid)["status"] in ("published","closed","completed"):
                    rows += [[(tr('Заменить игрока'), f"rstart:{eid}:{target}")]]
        s = self.s.session(uid) if eid is None else None
        if return_page is not None:
            rows.append([(tr('К участникам'), f"users:{return_page}")])
        elif s and s.get("kind") == "users_search" and s.get("query"):
            rows.append([(tr('К результатам поиска'), f"users_search_page:{s['token']}:{s.get('page',0)}")])
        self.send(uid, text, kb(rows))

    def personal_history(self, uid, page=0):
        history = self.s.player_history(uid, page)
        lines = [trf('<b>Мои результаты 🎾</b> · {0}/{1}', format((history['page']+1), ''), format((history['pages']), ''))]
        if not history["rows"]:
            lines.append(tr('История появится после того, как администратор подтвердит ваши итоговые места в турнире.'))
        for row in history["rows"]:
            date = datetime.fromtimestamp(row["start"], TZ).strftime("%d.%m.%Y") if row["start"] else tr('Без даты')
            delta = format_rating_delta(row["delta"])
            label = esc(format_label(row["format"])[:40])
            court = " · " + esc(row["court"][:40]) if row["court"] else ""
            lines.append(trf('\n<b>{0} · {1}</b>{2}\nМесто: {3} из {4}\nРейтинг: {5} → {6} ({7}) · {8}', format((date), ''), format((label), ''), format((court), ''), format((row['place']), ''), format((row['participants']), ''), format((row['before_rating']), f'.3f'), format((row['after_rating']), f'.3f'), format((delta), ''), format((esc(row['level'])), '')))
        rows = []
        nav = []
        if history["page"]:
            nav.append(("←", f"history:{history['page']-1}"))
        if history["page"]+1 < history["pages"]:
            nav.append(("→", f"history:{history['page']+1}"))
        if nav:
            rows.append(nav)
        rows.append([(tr('Мой профиль'), "profile"), (tr('Меню'), "menu")])
        self.send(uid, "\n".join(lines), kb(rows))

    def rating_profile_text(self, uid, checked=False):
        rating = self.s.rating_profile(uid)
        level = esc(rating.get("level") or "—")
        text = trf('Мой Рейтинг 🏆: {0}', format((rating['rating']), f'.3f'))
        if checked:
            text += f" {level} ☑️"
        ref = self.s.player_ref(uid)
        if ref:
            text += trf('\nКод игрока: <code>{0}</code>', format((ref), ''))
        if not checked:
            text += tr('\nУровень игры: ') + level
        if rating["rank"] is not None:
            text += trf('\n📊 Место в группе: {0}', format((rating['rank']), ''))
            delta = rating["last_delta"]
            text += trf('\nПоследний турнир: {0}', format((format_rating_delta(delta)), ''))
        text += trf('\n🏆 Побед: {0} · Турниров в рейтинге: {1}', format((rating['wins']), ''), format((rating['rated_events']), ''))
        if rating["seed_pending"]:
            text += tr('\n⚠ Уровень C− больше не используется. Обратитесь к администратору для уточнения уровня и стартового рейтинга.')
        if rating["rated_events"] < 3:
            text += tr('\nПредварительный рейтинг: первые 3 турнира.')
        return text

    def ranking(self, chat, level="all", page=0):
        if level != "all" and level not in self.levels:
            raise RuleError(tr('Неизвестный уровень фильтра.'))
        players = self.s.leaderboard(None if level == "all" else level)
        pages = max(1, (len(players)+9)//10)
        page = min(max(page, 0), pages-1)
        text = [trf('<b>Мой Рейтинг 🏆 · {0}</b>', format((esc(level) if level != 'all' else tr('Все уровни')), '')),
                trf('Страница {0}/{1} · без срока действия', format((page+1), ''), format((pages), ''))]
        checked = self.s.verified_level_ids()
        podium = self.s.current_podium()
        for i, player in enumerate(players[page*10:(page+1)*10], start=page*10+1):
            name = player["display"].replace("@", "＠")[:40]
            flag = tr(' · предвар.') if player["rated_events"] < 3 else ""
            mark = " ☑️" if player["user_id"] in checked else ""
            medal = medal_suffix(podium.get(player["user_id"]))
            text.append(f"{i}. {esc(name)}{medal} · <b>{player['rating']:.3f}</b> · {esc(player.get('level') or '—')}{mark}{flag}")
        if not players:
            text.append(tr('Пока нет результатов. Рейтинг появится после подтверждения итогов турнира.'))
        rows = [[(tr('Все'), "ranking:all:0")]]
        filters = [(value, f"ranking:{value}:0") for value in self.levels]
        rows += [filters[i:i+4] for i in range(0, len(filters), 4)]
        nav = []
        if page:
            nav.append(("←", f"ranking:{level}:{page-1}"))
        if page+1 < pages:
            nav.append(("→", f"ranking:{level}:{page+1}"))
        if nav:
            rows.append(nav)
        if self.is_admin(chat):
            rows.append([(tr('Как считается рейтинг'), "rating_rules")])
        self.send(chat, "\n".join(text), kb(rows))

    def rating_rules(self, chat):
        self.admin(chat)
        seeds = "; ".join(f"{name} — {seed:.3f}" for name, _, seed in LEVEL_BANDS)
        thresholds = "; ".join(trf('{0} от {1}', format((name), ''), format((minimum), f'.3f')) for name, minimum, _ in LEVEL_BANDS)
        self.send(chat, trf('<b>Как считается рейтинг</b>\nСтарт по уровню: {0}.\nСрока действия и сезонного обнуления нет.\nПо местам или итоговым очкам бот сравнивает вас со всем составом по рейтингу до игры. В режиме очков учитывается относительная разница итогов, а в режиме раундов — состав сыгравших пар и счёт.\nВ новых турнирах со счётом по раундам, победа в раунде даёт положительный вклад, поражение — отрицательный. Разница в счёте меняет величину, а не знак. Сила соперников по-прежнему влияет на прибавку. Первое место в новом рейтинговом турнире даёт не меньше +0.020, в том числе при общем первом месте.\nДля новых результатов во всех форматах: максимум ±0.25 за каждый из первых 3 рейтинговых турниров и ±0.15 далее. Рейтинг не опускается ниже нуля; бонуса за участие нет.\nНичья даёт сигнал 0.50. При вводе только мест или сумм очков обработка не менялась. Старые турниры сохраняют прежнюю формулу.\nПри исправлении старых результатов пересчитывается вся последующая история, без повторных начислений.\nПосле учтённых турниров буквенный уровень определяется текущим рейтингом: {1}.\nВ промежутках до следующего порога сохраняется нижняя категория. Это внутренняя шкала сообщества.', format((seeds), ''), format((thresholds), '')))

    def results_text(self, eid, places, include_rating=True):
        names = {r["user_id"]: r["display"] for r in self.s.entries(eid)}
        if not places:
            return tr('<b>Итоговые места пока не указаны.</b>')
        rows = [tr('<b>🏆 Результаты турнира</b>')]
        changes = self.s.event_rating_changes(eid) if include_rating else {}
        for uid, place in sorted(places.items(), key=lambda item: (item[1], item[0])):
            name = names.get(uid, tr('Игрок')).replace("@", "＠")
            short = name
            while len(esc(short)) > 70:
                short = short[:-1]
            label = esc(short) + ("…" if short != name else "")
            line = trf('{0} место — {1}', format((place), ''), format((label), ''))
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
            raise RuleError(tr('Тренировка не влияет на рейтинг. Используйте «Завершить тренировку».'))
        if e["status"] not in ("published", "closed", "completed"):
            raise RuleError(tr('Этот турнир нельзя завершить или изменить его результаты.'))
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
            text = (trf('🏆 Турнир T-{0} · итоги {1}/{2}\nКакое место занял(а) {3}?\nВыберите кнопку или введите номер места сообщением.\nОдинаковые места допустимы, например для игроков одной пары.', format((eid), f'05d'), format((index+1), ''), format((len(participants)), ''), format((esc(names.get(target, tr('Игрок')))), '')))
            options = [(str(n), f"placing:{token}:{n}") for n in range(1, len(participants)+1)]
            rows = [options[i:i+4] for i in range(0, len(options), 4)]
            if str(target) in session["places"]:
                text += trf('\nСохранённое в форме место: {0}', format((session['places'][str(target)]), ''))
        else:
            places = {int(k):v for k,v in session["places"].items()}
            text = trf('Турнир T-{0} · проверьте итоговые места\n\n', format((eid), f'05d')) + self.results_text(eid, places, include_rating=False)
            if session.get("scoring"):
                config = session["scoring"]
                label = tr('итоговые очки (равное число игр)') if config["mode"] == "points" else tr('фактические пары и счёт')
                text += trf('\n\nРейтинг: {0} · строк: {1}.', format((label), ''), format((len(config['rows'])), ''))
                names = {r["user_id"]: r["display"] for r in self.s.entries(eid)}
                if config["mode"] == "points":
                    numbers = {player_id:i for i,player_id in enumerate(participants, 1)}
                    for player_id, total in sorted(config["rows"], key=lambda row: (-row[1], row[0])):
                        text += f"\n{numbers[player_id]}. {esc(names.get(player_id, tr('Игрок'))[:28])}: {total}"
                else:
                    numbers = {player_id:i for i,player_id in enumerate(participants, 1)}
                    for a,b,c,d,x,y in config["rows"][:6]:
                        text += f"\n{numbers[a]}+{numbers[b]} — {numbers[c]}+{numbers[d]}: {x}:{y}"
                    if len(config["rows"]) > 6:
                        text += trf('\nПоказаны первые 6 из {0} раундов.', format((len(config['rows'])), ''))
            text += tr('\n\nПодтверждение сохранит результаты и завершит турнир.')
            rows.append([(tr('Подтвердить результаты'), f"results_save:{token}")])
        if not session["previous"] or self.s.get_setting(f"event_scoring:{eid}"):
            rows.append([(tr('Итоговые очки'), f"results_scores:{token}:points"),
                         (tr('Счёт раундов / пар'), f"results_scores:{token}:rounds")])
        if index > 0:
            rows.append([(tr('Назад'), f"results_back:{token}")])
        rows.append([(tr('Отмена'), f"results_cancel:{token}")])
        self.s.session(uid, session)
        self.send(uid, text, kb(rows))

    def results_session(self, uid, token=None):
        self.admin(uid)
        session = self.s.session(uid)
        if not session or session.get("kind") != "results" or (token and session.get("token") != token):
            raise RuleError(tr('Эта форма результатов устарела. Откройте турнир в админке заново.'))
        return session

    def record_place(self, uid, session, place):
        count = len(session["participants"])
        if not 1 <= place <= count or session["index"] >= count:
            raise RuleError(trf('Введите номер места от 1 до {0}.', format((count), '')))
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
            self.send(uid, trf('Черновик №{0} сохранён. Продолжить можно в разделе «Черновики».', format((session['eid']), '')))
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
        prompt = tr(prompt.replace(" Для черновика можно отправить «-».", ""))
        if key == "capacity" and is_training(session["data"]):
            prompt = tr('Сколько участников может записаться на тренировку? От 1 до 24.')
        if key == "price" and session["data"].get("currency", AED) != AED:
            prompt = trf('Стоимость с человека в {0} (валюта существующего турнира):', format((esc(session['data']['currency'])), ''))
        if key == "levels":
            prompt = tr('Отметьте допустимые уровни. Повторное нажатие снимает отметку. Затем нажмите «Готово».')
        if key == "close_at":
            prompt = tr('Окончание записи по Дубаю: ДД.ММ.ГГГГ ЧЧ:ММ. Пропуск — запись до начала игры.')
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
            rows = [[(("✅ " if value in selected else "") + included_label(value), f"wiz:{token}:included:{i}")]
                    for i, value in enumerate(INCLUDED_OPTIONS)]
        else:
            options = {"format": FORMATS,
                       "duration": [60, 90, 120], "capacity": [4, 8, 12, 16, 20, 24],
                       "price": [100, 150, 200]}.get(key, [])
            rows = [[(format_label(str(value)), f"wiz:{token}:value:{i}")] for i, value in enumerate(options)]
        if key == "capacity" and is_training(session["data"]):
            rows = [[(str(v),f"wiz:{token}:value:{i}") for i,v in enumerate((1,2,3,4,6,8,12))]]
        if key == "payment_url" and session["data"].get("price") and (not session.get("eid") or self.s.event(session["eid"])["status"]=="draft"):
            mode=session["data"].get("payment_policy", "strict")
            rows.append([(("✓ " if mode=="strict" else "")+tr('До подтверждения'),f"wiz:{token}:policy:strict"),
                         (("✓ " if mode=="later" else "")+tr('Можно позже'),f"wiz:{token}:policy:later")])
        if key in ("levels", "included") or key in session["data"]:
            label = tr('Оставить ссылку') if key == "payment_url" else tr('Готово')
            rows.append([(label, f"wiz:{token}:done")])
        skip_label = {"payment_url":tr('Без ссылки'),"coach":tr('Без тренера')}.get(key,tr('Пропустить'))
        rows.append([(skip_label, f"wiz:{token}:skip"),
                     (tr('Назад'), f"wiz:{token}:back")])
        rows.append([(tr('Сохранить и выйти'), f"wiz:{token}:cancel")])
        if session["data"].get(key) is not None and key != "photo":
            value = session["data"][key]
            if key in ("start", "close_at") and value:
                value = datetime.fromtimestamp(value, TZ).strftime("%d.%m.%Y %H:%M")
            prompt += tr('\nСохранено: ') + (trf('<a href="{0}">проверить ссылку</a>', format((esc(value)), ''))
                                           if key == "payment_url" else esc(value))
        self.persist_wizard(uid, session)
        count = len(FIELDS) if is_training(session["data"]) else len(FIELDS)-1
        text = trf('Шаг {0}/{1}\n{2}\nМожно ввести свой вариант сообщением.', format((index+1), ''), format((count), ''), format((prompt), ''))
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
            raise RuleError(tr('Эта кнопка устарела. Используйте последнее сообщение мастера.'))
        if session.get("wizard_version") != 2:
            self.wizard_prompt(uid, session)
            return
        key = FIELDS[session["index"]][0]
        action = parts[2]
        if action == "cancel":
            self.pause_wizard(uid)
            self.admin_menu(uid)
            return
        if action == "policy":
            if key != "payment_url" or len(parts)!=4 or parts[3] not in ("strict","later") or (session.get("eid") and self.s.event(session["eid"])["status"]!="draft"):
                raise RuleError(tr('Неизвестная кнопка.'))
            session["data"]["payment_policy"]=parts[3]
            self.wizard_prompt(uid,session,preserve_token=True)
            return
        if action == "back":
            session["index"] = max(0, session["index"] - 1)
        elif action in ("level", "included"):
            if action == "level" and session.get("level_catalog") != "v3":
                raise RuleError(tr('Список уровней обновлён. Откройте черновик в админке заново.'))
            options = self.levels if action == "level" else INCLUDED_OPTIONS
            if key != ("levels" if action == "level" else "included"):
                raise RuleError(tr('Кнопка не относится к текущему шагу.'))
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
                    raise RuleError(tr('Сначала введите значение или нажмите «Пропустить».'))
            else:
                raise RuleError(tr('Неизвестная кнопка.'))
            session["index"] += 1
        self.wizard_prompt(uid, session, preserve_token=action in ("level", "included"))

    def repeat_prompt(self, uid, session):
        session["data"]["currency"] = AED
        token = secrets.token_hex(4)
        session["token"] = token
        prefix = f"rep:{token}"
        step = session["step"]
        if step == "date":
            text = (tr('🔁 <b>Повторить турнир</b>\nВыберите дату по Дубаю или введите вручную. Игроки, очередь, оплаты и результаты не переносятся.'))
            today = datetime.fromtimestamp(self.s.clock(), TZ).date()
            days = [today + timedelta(days=i) for i in range(14)]
            short = (tr('Пн'), tr('Вт'), tr('Ср'), tr('Чт'), tr('Пт'), tr('Сб'), tr('Вс'))
            buttons = [(f"{d:%d.%m} {short[d.weekday()]}", f"{prefix}:day:{d:%Y-%m-%d}") for d in days]
            rows = [buttons[i:i+3] for i in range(0, len(buttons), 3)]
            rows.append([(tr('Ввести вручную'), f"{prefix}:manual")])
        elif step == "manual":
            text = tr('Введите дату и время начала по Дубаю: ДД.ММ.ГГГГ ЧЧ:ММ.')
            rows = [[(tr('Назад к выбору даты'), f"{prefix}:back")]]
        elif step == "time":
            date = datetime.strptime(session["date"], "%Y-%m-%d")
            old_time = session["old_time"]
            text = trf('Дата: <b>{0}</b> · Дубай. Введите время начала (ЧЧ:ММ).', format((date), f'%d.%m.%Y'))
            rows = []
            old_dt = datetime.strptime(f"{date:%d.%m.%Y} {old_time}", "%d.%m.%Y %H:%M")
            if old_dt.replace(tzinfo=TZ).timestamp() > self.s.clock():
                rows.append([(trf('Как в исходном турнире: {0}', format((old_time), '')), f"{prefix}:same_time")])
            rows.append([(tr('Назад к выбору даты'), f"{prefix}:back")])
        else:
            data = session["data"]
            card = {**data, "id": tr('новый'), "status": "draft", "data": json.dumps(data)}
            text = tr('<b>Предпросмотр · ещё не опубликовано</b>\n\n') + self.card_text(card, entries=[])
            text += tr('\n\nИгроки, очередь, оплаты и результаты не перенесены.')
            if data.get("photo"):
                text += tr('\nФото будет взято из исходного турнира.')
            if session.get("cutoff_changed"):
                text += tr('\nСтарый интервал закрытия уже прошёл для этой даты. Запись будет открыта до начала игры.')
            rows = [[(tr('Опубликовать в группе'), f"{prefix}:publish")],
                    [(tr('Сохранить черновик для правок'), f"{prefix}:save")],
                    [(tr('Изменить дату / время'), f"{prefix}:back")]]
        rows.append([(tr('Отмена'), f"{prefix}:cancel")])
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
            raise RuleError(tr('Проверьте карточку или выберите «Изменить дату / время».'))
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
            raise RuleError(tr('Эта кнопка устарела. Используйте последнюю карточку повтора.'))
        action = parts[2]
        step = session["step"]
        if action == "cancel":
            self.s.session(uid, clear=True)
            self.send(uid, tr('Повтор отменён.'))
            return
        if action in ("publish", "save") and step == "preview":
            data = session["data"]
            if data.get("currency") != AED:
                self.repeat_prompt(uid, session)
                return
            if action == "publish":
                if data["close_at"] <= self.s.clock():
                    raise RuleError(tr('Время закрытия записи уже прошло. Выберите новую дату / время.'))
                self.ensure_group_admin()
            eid = self.s.save_event(uid, data)
            # Polling serializes callbacks. Consume the preview before the next
            # Telegram call, so tapping confirmation twice cannot create a duplicate.
            self.s.session(uid, clear=True)
            if action == "publish":
                self.s.publish(uid, eid)
                self.send(uid, trf('Турнир №{0} опубликован. Карточка отправляется в группу.', format((eid), '')))
            else:
                self.send(uid, trf('Турнир №{0} сохранён как черновик. В группу ничего не отправлено.', format((eid), '')))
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
                raise RuleError(tr('Дата устарела. Введите новую дату вручную.'))
            session.update(step="time", date=parts[3])
        elif action == "same_time" and step == "time":
            self.repeat_set_start(uid, session, session["old_time"])
            return
        else:
            raise RuleError(tr('Кнопка не относится к текущему шагу.'))
        self.repeat_prompt(uid, session)

    def ensure_group_admin(self):
        member = self.api.call("getChatMember", chat_id=self.group_id(), user_id=self.bot_id)
        if member["status"] not in ("administrator", "creator"):
            raise RuleError(tr('Дайте боту права администратора в подключённой группе.'))

    def parse_field(self, key, message, data):
        text = message.get("text", "").strip()
        if text == "=" and key in data:
            return data[key]
        if key == "photo":
            if message.get("photo"):
                return message["photo"][-1]["file_id"]
            if text == "-":
                return None
            raise RuleError(tr('Пришлите фото как изображение или «-».'))
        if key in ("start", "close_at"):
            if key == "close_at" and text == "-":
                return data.get("start")
            try:
                dt = datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
            except ValueError:
                raise RuleError(tr('Формат даты: 20.11.2026 19:00')) from None
            if dt.timestamp() <= self.s.clock():
                raise RuleError(tr('Укажите дату и время в будущем.'))
            if key == "close_at" and data.get("start") and dt.timestamp() > data["start"]:
                raise RuleError(tr('Закрытие записи не позже начала игры.'))
            return dt.timestamp()
        if key in ("duration", "capacity"):
            try:
                value = int(text)
            except ValueError:
                raise RuleError(tr('Введите целое число.')) from None
            if key == "capacity":
                if is_training(data):
                    if not 1 <= value <= 24:
                        raise RuleError(tr('Вместимость тренировки: от 1 до 24.'))
                elif value not in (4, 8, 12, 16, 20, 24):
                    raise RuleError(tr('Вместимость: 4, 8, 12, 16, 20 или 24.'))
            if key == "duration" and not 15 <= value <= 1440:
                raise RuleError(tr('Продолжительность: 15–1440 минут.'))
            return value
        if key == "price":
            try:
                value = Decimal(text.replace(",", "."))
                if not value.is_finite() or value < 0 or value > 1000000 or value.as_tuple().exponent < -2:
                    raise InvalidOperation
                return int(value * 100)
            except (InvalidOperation, ValueError):
                raise RuleError(tr('Введите сумму от 0 до 1000000, максимум два знака после точки.')) from None
        if key == "coach":
            if text=="-":
                return ""
            if not 1 <= len(text) <= 80:
                raise RuleError(tr('Введите имя тренера (до 80 символов) или «-».'))
            return " ".join(text.split())
        if key == "payment_url":
            return "" if text == "-" else validate_payment_url(text)
        if key == "location" and "location" in message:
            loc = message["location"]
            return f"https://maps.google.com/?q={loc['latitude']},{loc['longitude']}"
        if key == "location":
            if not text.startswith("https://") or len(text) > 250 or any(x.isspace() for x in text):
                raise RuleError(tr('Нужна https-ссылка без пробелов или pin локации.'))
        elif key == "levels":
            if text == "-":
                return []
            levels = [s.strip().replace("−", "-") for s in text.split(",")]
            if not levels or any(s not in self.levels for s in levels):
                raise RuleError(tr('Выберите уровни из указанного перечня.'))
            return list(dict.fromkeys(levels))
        elif not 1 <= len(text) <= (250 if key == "included" else 120):
            raise RuleError(tr('Поле пустое или слишком длинное.'))
        return text

    def save_wizard(self, uid, session):
        self.s.session(uid, session)
        eid = self.s.save_event(uid, session["data"], session.get("eid"))
        self.s.setting(f"draft_field:{eid}", FIELDS[0][0])
        self.s.session(uid, clear=True)
        self.send(uid, trf('Турнир №{0} сохранён. Проверьте предпросмотр перед публикацией.', format((eid), '')))
        self.admin_event(uid, eid)

    @russian
    def registration_post(self, chat, allow_create=True):
        keyboard = {"inline_keyboard": [[{"text": tr('Открыть бота'), "url": f"https://t.me/{self.username}?start=menu"}],
                                         [{"text": tr('Выбрать уровень игры'), "url": f"https://t.me/{self.username}?start=register"}],
                                         [{"text": tr('Мой Рейтинг 🏆'), "callback_data": "ranking:all:0"}]]}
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
                "Там же находятся турниры, ваши записи и профиль.\n"
                "Хотите сыграть сегодня или завтра? Откройте бота и нажмите «Хочу сыграть».\n"
                "Запись на конкретный турнир — кнопками под его карточкой. "
                "Ответ на нажатие виден только вам.\n\n"
                "English: open the bot and send /eng.")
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
        if private and cmd in ("/eng", "/ru"):
            self.select_language(uid, "en" if cmd == "/eng" else "ru")
            return
        if cmd == "/id" and private:
            self.send(chat, trf('Ваш Telegram ID: <code>{0}</code>\nID чата: <code>{1}</code>', format((uid), ''), format((chat), '')))
            return
        if cmd == "/rating":
            if not private and int(self.s.get_setting("group_id", self.group) or 0) != chat:
                raise RuleError(tr('Рейтинг доступен в подключённой группе или личном чате бота.'))
            if private:
                self.ranking(uid)
            elif self.s.user(uid).get("private_started"):
                with using_language(self.s.chat_language(uid)):
                    self.ranking(uid)
            return
        if not private:
            if cmd == "/bind":
                if self.access:
                    if m.get("sender_chat") or not self.access.may_bind(m["chat"], uid):
                        raise RuleError(tr('Эту группу нельзя привязать.'))
                elif uid != self.owner:
                    raise RuleError(tr('Привязать группу может только владелец.'))
                old = self.s.get_setting("group_id", self.group)
                if old and int(old) != chat:
                    with self.s.db() as c:
                        exists = c.execute("SELECT 1 FROM events WHERE photo_msg IS NOT NULL OR roster_msg IS NOT NULL LIMIT 1").fetchone()
                    if exists:
                        raise RuleError(tr('Уже есть опубликованные карточки в другой группе. Перенос требует отдельной настройки.'))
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
                    with using_language(self.s.chat_language(uid)):
                        self.event_list(uid, "events")
            return
        if cmd == "/miniapp":
            if self.mini_app_url:
                return self.send(uid, "🎾 Padel Escape Mini App",
                                 {"inline_keyboard": [self.mini_app_button()]})
            return self.send(uid, "Mini App временно недоступен." if language() != "en"
                             else "The Mini App is temporarily unavailable.")
        if cmd == "/cancel":
            self.pause_wizard(uid)
            self.menu(uid)
            return
        if cmd == "/start":
            args = text.split(maxsplit=1)
            if len(args) == 2 and args[1] == "miniadmin":
                self.admin(uid)
                self.admin_menu(uid)
                return
            if len(args) == 2 and re.fullmatch(r"en_[1-9][0-9]{0,17}", args[1]):
                with using_language("en"):
                    try:
                        eid = int(args[1][3:])
                        event = self.s.event(eid)
                        if event["status"] not in ("published", "closed", "completed"):
                            raise RuleError("Tournament is no longer available.")
                        if uid != self.owner:
                            member = self.api.call("getChatMember", chat_id=self.group_id(), user_id=uid)
                            if member.get("status") not in ("creator", "administrator", "member") and not (
                                    member.get("status") == "restricted" and member.get("is_member")):
                                self.send(uid, "This card is only available to members of the tournament group.")
                                return
                        self.show_event(uid, eid)
                    except RuleError:
                        self.send(uid, "This tournament is no longer available.")
                    except APIError:
                        self.send(uid, "I couldn't open this tournament. Try the button again in a moment.")
                return
            self.pause_wizard(uid)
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
            elif pending:
                self.menu(uid)
                if pending[0] == "view":
                    self.show_event(uid, pending[1])
                else:
                    self.choice(uid, pending[1], pending[0])
            else:
                self.menu(uid, show_commands=True)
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
            self.send(uid, tr('/start — меню\n/admin — админка\n/id — ваш ID\n/cancel — выйти из текущего ввода'))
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
                raise RuleError(tr('Пришлите никнейм текстом.'))
            self.s.set_nickname(uid, text)
            self.s.session(uid, clear=True)
            self.send(uid, tr('Никнейм сохранён.'))
            self.profile(uid)
            return
        self.admin(uid)
        if kind == "users_search":
            key = self.player_search_key(text)
            if not 2 <= len(key) <= 80 or text.startswith("/") or len(text) > 100:
                raise RuleError(tr('Введите хотя бы два символа имени, никнейма или @username.'))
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
                    raise RuleError(tr('Введите имя и рейтинг через |. Например: Анна | 3.50.')) from None
            self.s.signup_guest(uid, eid, name, number)
            self.s.session(uid, clear=True)
            self.send(uid, tr('Гость добавлен и занимает одно место в турнире.'))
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
                        raise ValueError(tr('Проверьте формат строки и номера игроков.'))
                    rows.append([participants[n-1] for n in nums[:slots]] + nums[slots:])
                computed = validate_scores(mode, rows, participants)
            except ValueError as exc:
                raise RuleError(tr('Не удалось прочитать счёт: ') + str(exc)) from None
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
                raise RuleError(tr('Введите место числом или выберите кнопку.')) from None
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
                raise RuleError(tr('Код игрока не найден. Проверьте код из личного профиля.'))
            self.s.session(uid, clear=True)
            self.person(uid, target)
        elif kind == "tsearch":
            ref = text.strip().upper()
            if not ref.startswith("T-") or not ref[2:].isascii() or not ref[2:].isdigit() or len(ref) > 14:
                raise RuleError(tr('Введите код турнира, например T-00042.'))
            self.admin_event(uid, int(ref[2:]))
            self.s.session(uid, clear=True)
        elif kind == "add":
            target = self.s.player_by_ref(text)
            if target is None:
                raise RuleError(tr('Код игрока не найден. Игрок может скопировать код из «Мой рейтинг» в личном чате.'))
            eid, outgoing = session["eid"], session.get("outgoing")
            e = self.s.event(eid)
            entry = self.s.entry(eid, target)
            if self.s.strict_payment(e) and not (entry and entry["paid"]):
                token = secrets.token_hex(5)
                self.s.session(uid, {"kind":"roster_pay_review","eid":eid,"target":target,"token":token})
                return self.send(uid, tr('Подготовить отдельную оплату этого игрока? Место и состав не изменятся. Отмечайте оплату только после проверки.'),
                                 kb([[(tr('Открыть карточку оплаты'), f"rpay:{token}"), (tr('Отмена'), "discard")]]))
            expected = self.s.roster_preview(eid, target, outgoing)
            token = secrets.token_hex(5)
            action = trf('Заменить {0} на {1}', format((player(self.s.user(outgoing))), ''), format((player(self.s.user(target))), '')) if outgoing is not None else trf('Добавить {0}', format((player(self.s.user(target))), ''))
            when = datetime.fromtimestamp(e["start"], TZ).strftime("%d.%m.%Y %H:%M") if e.get("start") else tr('Без даты')
            self.s.session(uid, {"kind":"roster_review","eid":eid,"target":target,"outgoing":outgoing,"expected":expected,"token":token})
            self.send(uid, trf('<b>Проверьте действие</b>\nT-{0} · {1} · {2}\n{3}.\nОплата остаётся за исходным игроком. Итоги и рейтинг не меняются.', format((eid), f'05d'), format((when), ''), format((esc(e['court'])), ''), format((action), '')),
                      kb([[(tr('Подтвердить'), f"ryes:{token}"), (tr('Отмена'), "discard")]]))
        elif kind == "offer_minutes":
            try:
                minutes = int(text)
            except ValueError:
                raise RuleError(tr('Введите число минут.')) from None
            if not 1 <= minutes <= 1440:
                raise RuleError(tr('От 1 до 1440 минут.'))
            self.s.setting("offer_minutes", minutes)
            self.s.session(uid, clear=True)
            self.send(uid, tr('Срок новых предложений обновлён.'))
        elif kind == "broadcast":
            if not 1 <= len(text) <= 3000:
                raise RuleError(tr('Рассылка: текст до 3000 символов.'))
            session.update(kind="broadcast_confirm", text=text)
            self.s.session(uid, session)
            self.send(uid, tr('<b>Предпросмотр рассылки</b>\n') + esc(text),
                      kb([[(tr('Отправить'), "broadcast_confirm"), (tr('Отмена'), "discard")]]))
        else:
            self.send(uid, tr('Используйте кнопки подтверждения или /cancel.'))

    def choice(self, uid, eid, action, confirmed=False):
        u = self.s.user(uid)
        if not u or not u["level"]:
            self.start_registration(uid, [action, eid])
            return
        old = self.s.entry(eid, uid)
        if old and old["status"] in ("confirmed","pending_payment") and action in ("no", "queue") and not confirmed:
            self.send(uid, tr('Освободить ваше подтверждённое место?'),
                      kb([[(tr('Да'), f"confirm_choice:{eid}:{action}"), (tr('Оставить место'), "menu")]]))
            return
        if old and old["status"] == "offered" and action == "go":
            self.send(uid, tr('У вас зарезервировано место. Подтвердите участие:'),
                      kb([[(tr('Подтвердить'), f"accept:{eid}:{old['offer_version']}"),
                           (tr('Отказаться'), f"reject:{eid}:{old['offer_version']}")]]))
            return
        status = self.s.join(eid, uid, action)
        event = self.s.event(eid)
        if status == "pending_payment":
            return self.payment_hold_panel(uid,event)
        when = datetime.fromtimestamp(event["start"], TZ).strftime("%d.%m %H:%M") if event.get("start") else ""
        self.send(uid, f"{esc(event.get('court') or tr('Турнир'))}{' · ' + when if when else ''}: <b>{tr(LABELS[status])}</b>.",
                  kb([[(tr('Открыть турнир'), f"event:{eid}"), (tr('Меню'), "menu")]]))

    def payment_hold_panel(self,uid,event):
        hold=self.s.payment_hold(event["id"],uid)
        if not hold:
            raise RuleError(tr('Нет активного резерва. Если уже оплатили, обратитесь к организатору.'))
        if hold["claimed"]:
            return self.send(uid,tr('Оплата заявлена; ждём подтверждения организатора. Повторно платить не нужно.'))
        if hold["due"] <= self.s.clock():
            raise RuleError(tr('Срок резерва истёк. Если уже оплатили, обратитесь к организатору.'))
        when=datetime.fromtimestamp(hold["due"],TZ).strftime("%d.%m %H:%M")
        keyboard=kb([[(tr('Я оплатил'),f"pay_claim:{event['id']}")],[(tr('Не иду'),f"no:{event['id']}")]])
        if button:=self.payment_button(event):
            keyboard["inline_keyboard"].insert(0,[button])
        return self.send(uid,trf('Место временно удерживается до {0} (Дубай). После оплаты нажмите «Я оплатил». Если ссылки нет, уточните способ у организатора.',when),keyboard)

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
            with using_language(self.s.chat_language(uid)):
                self._group_private_response(uid, eid, action)
            if action == "list":
                notice = tr('Список игроков отправлен вам в личный чат бота.')
            elif action == "event":
                notice = tr('Подробности турнира отправлены вам в личный чат бота.')
            elif action == "go" and self.s.strict_payment(self.s.event(eid)):
                notice = tr('Проверьте статус записи и оплаты в личном чате бота.')
            else:
                notice = tr('Подтвердите действие в личном чате бота. Место пока сохраняется.')
        except APIError as exc:
            if exc.code in (400, 403):
                self.group_open_private(q, parameter)
                return
            raise
        self.group_answer(q, notice)

    def _group_private_response(self, uid, eid, action):
        if action == "list":
            text, keyboard = self.roster_text(eid)
            self.send(uid, text, keyboard)
        elif action == "event":
            self.show_event(uid, eid)
        else:
            self.choice(uid, eid, action)

    def group_callback(self, q, parts):
        uid = q["from"]["id"]
        chat = q.get("message", {}).get("chat", {}).get("id")
        if not chat or int(self.s.get_setting("group_id", self.group) or 0) != chat:
            raise RuleError(tr('Эта кнопка доступна только в подключённой группе.'))
        action = parts[0]
        if action in ("ranking", "profile"):
            profile = self.s.user(uid)
            if not profile or not profile.get("level"):
                self.group_open_private(q, "register")
                return
            rating = self.s.rating_profile(uid)
            lines = [trf('Мой Рейтинг 🏆: {0} · {1}', format((rating['rating']), f'.3f'), format((rating.get('level') or '—'), ''))]
            if rating["rank"] is not None:
                lines.append(trf('Место в группе: {0}', format((rating['rank']), '')))
            lines.append(trf('Сыграно турниров: {0}', format((self.s.tournaments_played(uid)), '')))
            self.group_answer(q, "\n".join(lines), alert=True)
            return
        if action not in ("go", "no", "queue", "list", "event"):
            raise RuleError(tr('Откройте личный чат бота.'))
        eid = int(parts[1])
        event = self.s.event(eid)
        if event["status"] in ("draft", "trash"):
            raise RuleError(tr('Турнир ещё не опубликован.'))
        if action in ("go", "no", "queue") and event["status"] in ("cancelled", "completed"):
            raise RuleError(tr('Запись на этот турнир недоступна.'))
        profile = self.s.user(uid)
        if not profile or not profile.get("level") or not profile.get("private_started"):
            self.group_private_action(q, eid, action)
            return
        old = self.s.entry(eid, uid)
        if self.s.strict_payment(event) and action == "go":
            return self.group_private_action(q,eid,action)
        if action in ("list", "event") or (old and (
                old["status"] in ("confirmed","pending_payment") and action in ("no", "queue") or
                old["status"] == "offered" and action == "go")):
            self.group_private_action(q, eid, action)
            return
        status = self.s.join(eid, uid, action, protect_confirmed=True)
        messages = {"confirmed": tr('✅ Вы записаны на турнир.'),
                    "ready": tr('Основной состав заполнен. Вы в листе ожидания.'),
                    "unsure": tr('Вы отметили «Думаю». Место не зарезервировано.'),
                    "declined": tr('Вы отметили «Не иду».')}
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
        if action in ("pay_claim","pay_hold"):
            self.api.call("answerCallbackQuery",callback_query_id=q["id"])
            eid=int(parts[1])
            if action=="pay_claim":
                self.s.claim_payment(eid,uid,admins=self.admins)
            return self.payment_hold_panel(uid,self.s.event(eid))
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
        if action == "lang" and len(parts) == 2:
            self.select_language(uid, parts[1])
        elif action == "wiz":
            self.wizard_callback(uid, parts)
        elif action == "rep":
            self.repeat_callback(uid, parts)
        elif action == "menu":
            self.menu(uid, show_commands=True)
        elif action == "commands":
            self.open_commands(uid)
        elif action == "commands_register":
            if (self.s.user(uid) or {}).get("level"):
                self.menu(uid)
            elif (self.s.session(uid) or {}).get("kind") == "register":
                self.level_prompt(uid)
            else:
                self.start_registration(uid)
        elif action in ("events", "mine", "waiting"):
            self.event_list(uid, action)
        elif action == "eventpage":
            if parts[1] in ("admin_events", "drafts", "trash", "copy_events", "completed_events"):
                self.admin(uid)
            elif parts[1] not in ("events", "mine", "waiting"):
                raise RuleError(tr('Неизвестный раздел.'))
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
            self.send(uid, trf('Сейчас отображается: <b>{0}</b>\nПришлите имя или ник до 30 символов. Он будет виден в составе турнира и рейтинге.', format((name), '')),
                      kb(([[(tr('Убрать никнейм'), "nickname_clear")]] if u["nickname"] else [])
                         + [[(tr('Назад'), "nickname_cancel")]]))
        elif action in ("nickname_clear", "nickname_cancel"):
            if (self.s.session(uid) or {}).get("kind") != "nickname":
                raise RuleError(tr('Откройте «Никнейм» заново.'))
            if action == "nickname_clear":
                self.s.set_nickname(uid, "")
                self.send(uid, tr('Никнейм убран. Снова показываю имя из Telegram.'))
            self.s.session(uid, clear=True)
            self.profile(uid)
        elif action == "profile":
            self.profile(uid)
        elif action == "skip_name":
            s = self.s.session(uid)
            if not s or s["kind"] != "register" or s["step"] != "name":
                raise RuleError(tr('Кнопка устарела. Откройте /start.'))
            s.update(step="level", name="")
            self.s.session(uid, s)
            self.level_prompt(uid)
        elif action == "level":
            raise RuleError(tr('Список уровней обновлён. Откройте /start и выберите уровень заново.'))
        elif action == "level_v2":
            s = self.s.session(uid)
            if not s or s["kind"] != "register" or s["step"] != "level":
                raise RuleError(tr('Анкета уже заполнена или кнопка устарела.'))
            level = parts[1]
            if level not in LEVEL_START_RATINGS:
                raise RuleError(tr('Выберите актуальный уровень.'))
            self.s.register(uid, "", level)
            self.s.session(uid, clear=True)
            self.send(uid, tr('Профиль сохранён. Повторная регистрация не потребуется.'))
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
            self.send(uid, tr('Участие подтверждено!') if action == "accept" else tr('Вы отказались от места.'))
        elif action == "event":
            self.show_event(uid, int(parts[1]))
        elif action == "list":
            eid = int(parts[1])
            if self.s.event(eid)["status"] == "draft" and not self.is_admin(uid):
                raise RuleError(tr('Турнир ещё не опубликован.'))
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
        elif a in ("lr", "lr_hub", "lr_open", "lr_finish", "lr_final", "lr_table", "lr_config", "lr_start", "lr_end_check", "lr_end"):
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
            prompt = (tr('Введите только имя гостя. Для тренировки рейтинг не нужен. ')
                      if is_training(self.s.event(eid)) else
                      tr('Введите имя и рейтинг гостя: <code>Анна | 3.50</code> (рейтинг от 0 до 7). '))
            self.send(uid, prompt + tr('Гость занимает место, но не получает личный профиль или сообщения. /cancel — отмена.'))
        elif a == "signup_guests":
            eid = int(p[1])
            guests = self.s.signup_guests(eid)
            rows = [[(trf('Убрать: {0}', format((g['name'][:38]), '')), f"signup_guest_confirm:{eid}:{g['id']}")] for g in guests]
            rows.append([(tr('К турниру'), f"ae:{eid}")])
            self.send(uid, trf('Гости без регистрации: {0}', format((len(guests)), '')), kb(rows))
        elif a == "signup_guest_confirm":
            eid, gid = int(p[1]), int(p[2])
            self.send(uid, tr('Убрать гостя из состава и освободить место?'),
                      kb([[(tr('Убрать гостя'), f"signup_guest_remove:{eid}:{gid}"), (tr('Назад'), f"signup_guests:{eid}")]]))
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
                raise RuleError(tr('Восстановите черновик или создайте копию турнира.'))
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
            self.send(uid, tr('Турнир опубликован. Карточка отправляется в группу.'))
        elif a == "finish_training":
            eid=int(p[1])
            if not is_training(self.s.event(eid)):
                raise RuleError(tr('Это не тренировка.'))
            self.send(uid,tr('Завершить тренировку? Рейтинг игроков не изменится.'),
                      kb([[(tr('Завершить без рейтинга'),f"finish_training_yes:{eid}"),
                           (tr('Назад'),f"ae:{eid}")]]))
        elif a == "finish_training_yes":
            eid=int(p[1])
            if not is_training(self.s.event(eid)):
                raise RuleError(tr('Это не тренировка.'))
            self.s.change_status(uid,eid,"completed")
            self.admin_event(uid,eid)
        elif a == "complete":
            self.start_results(uid, int(p[1]))
        elif a == "results_scores":
            session = self.results_session(uid, p[1])
            if session["previous"] and not self.s.get_setting(f"event_scoring:{session['eid']}"):
                raise RuleError(tr('Для старых результатов сохраняется прежняя формула.'))
            mode = p[2]
            if mode not in ("points", "rounds"):
                raise RuleError(tr('Неизвестный режим.'))
            session["score_input"] = mode
            self.s.session(uid, session)
            names = {r["user_id"]: r["display"] for r in self.s.entries(session["eid"])}
            roster = "\n".join(f"{i}. {esc(names.get(player, tr('Игрок'))[:55])}" for i, player in enumerate(session["participants"], 1))
            if mode == "points":
                instructions = (tr('Только если все сыграли одинаковое число игр без компенсации за пропуски. Иначе введите реальные раунды или только места. Пришлите одним сообщением, по одной строке на игрока: номер очки. Пример: 1 90. Равные очки дают общее место.'))
            else:
                instructions = (tr('Пришлите фактические пары и счёт, по одному раунду на строку: игрок1 игрок2 игрок3 игрок4 очки1 очки2. Пример: 1 2 3 4 11 8. Каждый игрок должен встретиться хотя бы в одном раунде. Итоговые места вводятся отдельно.'))
            self.send(uid, instructions + "\n\n" + roster,
                      kb([[(tr('Отменить ввод итогов'), f"results_cancel:{session['token']}")]]))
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
                    raise RuleError(tr('Сначала укажите места всех участников.'))
                self.s.save_results(uid, session["eid"], {int(k):v for k,v in session["places"].items()},
                                    session["participants"], {int(k):v for k,v in session["previous"].items()}, session.get("scoring"), session.get("previous_scoring", ...))
                self.s.session(uid, clear=True)
                self.send(uid, tr('Результаты сохранены. Турнир завершён, счётчики и рейтинг пересчитаны.'))
                self.admin_event(uid, session["eid"])
        elif a in ("close", "cancel_event"):
            eid = int(p[1])
            self.send(uid, tr('Подтвердить изменение статуса турнира?'),
                      kb([[(tr('Подтвердить'), f"status_yes:{eid}:{a}"), (tr('Отмена'), "admin")]]))
        elif a == "status_yes":
            if p[2] == "complete":
                self.start_results(uid, int(p[1]))
                return
            status = {"close": "closed", "complete": "completed", "cancel_event": "cancelled"}[p[2]]
            self.s.change_status(uid, int(p[1]), status)
            if status == "cancelled":
                self.send(uid, tr('Турнир отменён и перемещён в корзину.'))
                self.event_list(uid, "trash")
            else:
                self.admin_event(uid, int(p[1]))
        elif a == "repeat":
            source = self.s.event(int(p[1]))
            if source["status"] not in ("published", "closed", "completed", "cancelled") or not source["start"]:
                raise RuleError(tr('Этот турнир нельзя повторить. Для черновика используйте «Копировать турнир».'))
            self.pause_wizard(uid)
            raw = json.loads(source["data"])
            data = {key: raw[key] for key, _ in FIELDS
                    if key not in ("start", "close_at", "payment_url") and key in raw and raw[key] is not None}
            if raw.get("payment_url"):
                self.send(uid, tr('Ссылка прошлого турнира не переносится. Добавьте актуальную в новом черновике.'))
            self.repeat_prompt(uid, {"kind": "repeat", "step": "date", "data": data,
                                     "old_time": datetime.fromtimestamp(source["start"], TZ).strftime("%H:%M"),
                                     "cutoff_gap": max(0, source["start"] - source["close_at"])})
        elif a == "copy":
            self.pause_wizard(uid)
            source = self.s.event(int(p[1]))
            if source["status"] in ("trash", "cancelled"):
                raise RuleError(tr('Нельзя копировать турнир из корзины.'))
            data = json.loads(source["data"])
            data.pop("start", None)
            data.pop("close_at", None)
            data.pop("payment_url", None)
            data["currency"] = AED
            eid = self.s.save_event(uid, data)
            self.send(uid, tr('Копия сохранена. Укажите новую дату и время; записи, очередь и оплаты не копируются.'))
            self.wizard_prompt(uid, {"kind": "wizard", "index": 3, "eid": eid, "data": data})
        elif a in ("trash_clear", "delete_draft"):
            return self.trash_confirmation(uid, int(p[1]) if a == "delete_draft" else None)
        elif a in ("trash_confirm", "trash_abort"):
            key = f"trash_confirm:{uid}"
            pending = self.s.get_setting(key)
            if (len(p) != 2 or not pending or pending["token"] != p[1]
                    or pending["expires"] <= self.s.clock()):
                raise RuleError(tr('Подтверждение устарело. Откройте корзину и попробуйте снова.'))
            self.s.setting(key, None)
            if a == "trash_confirm":
                if "event_id" in pending:
                    self.s.trash_draft(uid, pending["event_id"], delete=True)
                    self.send(uid, tr('Удалено навсегда.'))
                else:
                    self.s.purge_trash(uid, pending["snapshot"])
                    self.send(uid, tr('Корзина очищена.'))
            self.event_list(uid, "trash")
        elif a in ("trash_draft", "restore_draft"):
            eid = int(p[1])
            self.s.trash_draft(uid, eid, restore=a == "restore_draft")
            session = self.s.session(uid)
            if session and session.get("eid") == eid:
                self.s.session(uid, clear=True)
            self.send(uid, tr('Восстановлено.') if a == "restore_draft" else tr('Перемещено в корзину.'))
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
            self.send(uid, tr('Введите часть имени, никнейма или @username (от двух символов).'),
                      kb([[(tr('Все участники'), "users:0")]]))
        elif a == "users_search_page":
            search = self.s.session(uid)
            if not search or search.get("kind") != "users_search" or search.get("token") != p[1]:
                raise RuleError(tr('Этот поиск устарел. Нажмите «Найти игрока» заново.'))
            self.users_page(uid, int(p[2]), search=search)
        elif a == "person":
            self.person(uid, int(p[1]), return_page=int(p[2]) if len(p)>2 else None)
        elif a == "participant":
            self.person(uid, int(p[2]), int(p[1]))
        elif a == "changelevel":
            target = int(p[1])
            eid = int(p[2]) if len(p) > 2 else 0
            self.send(uid, tr('Выберите новый уровень. Рейтинг начнёт считаться от стартового значения этого уровня. История уже сыгранных турниров не изменится.'),
                      kb([[(f"{v} · {LEVEL_START_RATINGS[v]:.3f}", f"setlevel_v3:{target}:{v}:{eid}")] for v in self.levels]))
        elif a in ("setlevel", "setlevel_v2"):
            raise RuleError(tr('Меню смены уровня обновилось. Откройте карточку игрока заново.'))
        elif a == "setlevel_v3":
            target, level, eid = int(p[1]), p[2], int(p[3])
            token = secrets.token_hex(4)
            before, changed = self.s.change_player_level(uid, target, level, token)
            if not changed:
                self.send(uid, trf('У игрока уже уровень {0}.', format((esc(level)), '')))
                self.person(uid, target, eid or None)
                return
            self.send(uid, trf('Уровень изменён: <b>{0} → {1}</b>. Сообщить игроку в личке?', format((esc(before)), ''), format((esc(level)), '')),
                      kb([[(tr('Оповестить 📢'), f"level_notice:{target}:{token}:1:{eid}"),
                           (tr('Не оповещать ✖️'), f"level_notice:{target}:{token}:0:{eid}")]]))
        elif a == "level_notice":
            target, token, notify, eid = int(p[1]), p[2], p[3] == "1", int(p[4])
            self.s.decide_level_notice(uid, target, token, notify)
            self.send(uid, tr('Уведомление поставлено в очередь.') if notify else tr('Уровень изменён без уведомления.'))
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
                raise RuleError(tr('Сначала подтвердите текущий уровень игрока.'))
            title = self.api.call("getChat", chat_id=group).get("title") or tr('Подключённая группа')
            self.send(uid, trf('Показать тег «{0}» рядом с именем {1} в группе <b>{2}</b>? Сообщение в группу не отправляется.', format((esc(self.level_chat_tag(profile['level']))), ''), format((player(profile)), ''), format((esc(title)), '')),
                      kb([[(tr('Поставить тестовый тег'),f"tag_level_apply:{target}:{group}:{profile['level']}")],
                          [(tr('Отмена'),f"person:{target}")]]))
        elif a == "tag_level_apply":
            target, group, level = int(p[1]), int(p[2]), p[3]
            if self.group_id() != group:
                raise RuleError(tr('Подключённая группа изменилась. Откройте карточку игрока заново.'))
            self.apply_chat_level_tag(group, target, level)
            self.send(uid, tr('Telegram подтвердил установку тега. Проверьте, как он выглядит в чате.'))
            self.person(uid, target)
        elif a == "tag_level_clear":
            target = int(p[1])
            tracked = self.s.roster_level_tag(self.group_id(),target)
            if not tracked:
                raise RuleError(tr('Тестового тега бота нет.'))
            self.clear_chat_level_tag(tracked)
            self.send(uid, tr('Тестовый тег бота больше не установлен.'))
            self.person(uid, target)
        elif a == "paid":
            self.s.paid(uid, int(p[1]), int(p[2]), p[3] == "1")
            self.person(uid, int(p[2]), int(p[1]))
        elif a == "withdraw":
            self.withdraw_prompt(uid, int(p[1]), int(p[2]))
        elif a in ("withdraw_yes", "withdraw_no"):
            s = self.s.session(uid)
            if not s or s.get("kind") != "withdraw_review" or s.get("token") != p[1]:
                raise RuleError(tr('Подтверждение устарело. Откройте игрока заново.'))
            eid, target = s["eid"], s["target"]
            if a == "withdraw_yes":
                self.s.withdraw_apply(uid, eid, target, s["expected"])
                self.send(uid, tr('Игрок снят с турнира. Место освобождено.'))
            self.s.session(uid, clear=True)
            self.person(uid, target, eid)
        elif a == "move":
            eid, target = int(p[1]), int(p[2])
            entry = self.s.entry(eid, target)
            if entry and entry["status"] == "confirmed" and p[3] == "no":
                self.withdraw_prompt(uid, eid, target)
                return
            state = self.s.join(eid, target, p[3], force=True, actor=uid)
            self.send(uid, trf('Новый статус: {0}.', format((tr(LABELS[state])), '')))
            self.person(uid, target, eid)
        elif a == "psearch":
            self.s.session(uid, {"kind": "psearch"})
            self.send(uid, tr('Введите код игрока P-… из его личного профиля.'))
        elif a == "tsearch":
            self.s.session(uid, {"kind":"tsearch"})
            self.send(uid, tr('Введите код турнира, например T-00042.'))
        elif a == "oc":
            raise RuleError(tr('Галочка теперь подтверждает уровень. Откройте карточку игрока заново.'))
        elif a in ("add", "rstart"):
            self.s.session(uid, {"kind":"add","eid":int(p[1]),"outgoing":int(p[2]) if a=="rstart" else None})
            self.send(uid, tr('Введите код игрока P-… из его личного профиля. Перед изменением покажу подтверждение.'))
        elif a == "rpay":
            session = self.s.session(uid)
            if not session or session.get("kind") != "roster_pay_review" or session.get("token") != p[1]:
                raise RuleError(tr('Предпросмотр устарел. Начните заново.'))
            self.s.prepare_replacement_payment(uid, session["eid"], session["target"])
            self.s.session(uid, clear=True)
            self.person(uid, session["target"], session["eid"])
        elif a == "ryes":
            s = self.s.session(uid)
            if not s or s.get("kind") != "roster_review" or s.get("token") != p[1]:
                raise RuleError(tr('Предпросмотр устарел. Начните заново.'))
            self.s.roster_apply(uid, s["eid"], s["target"], s["outgoing"], s["expected"])
            self.s.session(uid, clear=True)
            self.send(uid, tr('Состав обновлён. При необходимости отдельно введите результаты.'))
            self.person(uid, s["target"], s["eid"])
        elif a == "pin":
            e = self.s.event(int(p[1]))
            if not e["roster_msg"]:
                raise RuleError(tr('Карточка ещё не отправлена в группу.'))
            self.api.call("pinChatMessage", chat_id=self.group_id(), message_id=e["roster_msg"], disable_notification=True)
            self.send(uid, tr('Карточка закреплена.'))
        elif a == "registration_post":
            self.registration_post(self.group_id())
            self.send(uid, tr('Сообщение регистрации опубликовано и закреплено.'))
        elif a in ("broadcast", "broadcast_event"):
            target = "all" if a == "broadcast" else p[1]
            self.s.session(uid, {"kind": "broadcast", "target": target})
            self.send(uid, tr('Введите текст рассылки. Перед отправкой будет предпросмотр и подтверждение.\n/cancel — отменить.'))
        elif a == "broadcast_confirm":
            s = self.s.session(uid)
            if not s or s["kind"] != "broadcast_confirm":
                raise RuleError(tr('Эта рассылка уже отправлена или отменена.'))
            n = self.s.queue_broadcast(uid, s["target"], esc(s["text"]))
            self.s.session(uid, clear=True)
            self.send(uid, trf('Рассылка поставлена в очередь: {0} получателей.', format((n), '')))
        elif a == "discard":
            self.s.session(uid, clear=True)
            self.admin_menu(uid)
        elif a == "settings":
            n = self.s.get_setting("offer_minutes", 30)
            self.send(uid, trf('Часовой пояс: Дубай\nСрок подтверждения места: {0} мин\nГотовые игроки идут по времени готовности.\nУровни: {1}', format((n), ''), format((esc(', '.join(self.levels))), '')),
                      kb([[(tr('Изменить срок'), "offer_minutes")]]))
        elif a == "offer_minutes":
            self.s.session(uid, {"kind": "offer_minutes"})
            self.send(uid, tr('Сколько минут давать для подтверждения места? От 1 до 1440.'))
        elif a == "tasks":
            with self.s.db() as c:
                failed = c.execute("SELECT count(*) FROM outbox WHERE state='failed'").fetchone()[0]
                dm = c.execute("SELECT count(*) FROM users WHERE dm_error!=''").fetchone()[0]
                offers = c.execute("SELECT count(*) FROM entries WHERE status='offered'").fetchone()[0]
                review = c.execute("SELECT count(*) FROM entries WHERE paid=1 AND status!='confirmed'").fetchone()[0]
            self.send(uid, trf('<b>Сводка администратора</b>\nАктивных предложений: {0}\nОплат вне состава: {1}\nИгроков с ошибками доставки: {2}\nНе доставлено сообщений: {3}', format((offers), ''), format((review), ''), format((dm), ''), format((failed), '')))
        else:
            raise RuleError(tr('Кнопка устарела. Откройте /admin.'))

    def handle(self, update):
        callback = update.get("callback_query") or {}
        message = callback.get("message") or update.get("message") or {}
        sender = callback.get("from") or message.get("from") or {}
        private = (message.get("chat") or {}).get("type") == "private"
        with using_language(self.s.chat_language(sender["id"]) if private and sender.get("id") else "ru"):
            if not self.access:
                return self._handle(update)
            return self.handle_group_locked(update, message, sender, private)

    def handle_group_locked(self, update, message, sender, private):
        if change := update.get("my_chat_member"):
            try:
                self.access.bot_membership(change)
            except APIError as exc:
                cid = (change.get("chat") or {}).get("id")
                if exc.code not in (400, 403):
                    raise  # transient: retry the update without advancing the offset
                if cid:
                    try:
                        self.api.call("leaveChat", chat_id=cid)
                    except APIError as leave:
                        if leave.code not in (400, 403):
                            raise
            return
        bound = self.access.bound()
        if change := update.get("chat_member"):
            if bound and change.get("chat", {}).get("id") == bound:
                return self._handle(update)
            return
        uid = sender.get("id")
        if not uid or sender.get("is_bot"):
            return
        chat = message.get("chat") or {}
        if not private:
            if chat.get("type") not in GROUP_TYPES:
                return
            if chat.get("id") == bound:
                return self._handle(update)
            # A verified invitation to the named main group allows setup,
            # not an automatic move away from the existing binding.
            cmd = (message.get("text") or "").split()
            name, _, destination = (cmd[0] if cmd else "").partition("@")
            if (not update.get("callback_query") and not message.get("sender_chat")
                    and name == "/bind" and (not destination or destination.casefold() == self.username.casefold())):
                try:
                    if self.access.may_bind(chat, uid):
                        return self._handle(update)
                except APIError:
                    pass
            return
        if chat.get("id") != uid:
            return
        try:
            member = self.access.member(bound, uid) if bound else {}
        except APIError:
            return self._locked_reply(update, uid, tr('Не удалось проверить членство в группе. Попробуйте чуть позже.'))
        if not active_member(member):
            return self._locked_reply(update, uid, tr('Чтобы записаться на турнир, сначала вступите в Telegram-группу. Затем вернитесь в бот и нажмите «Иду» ещё раз.'))
        tag = _telegram_role.set((uid, member))
        try:
            return self._handle(update)
        finally:
            _telegram_role.reset(tag)

    def _locked_reply(self, update, uid, text):
        try:
            if q := update.get("callback_query"):
                self.api.call("answerCallbackQuery", callback_query_id=q["id"], text=text, show_alert=True)
            else:
                self.send(uid, esc(text))
        except APIError:
            # An unapproved account must not be able to stall polling.
            return

    def _handle(self, update):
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
            error = str(exc) if isinstance(exc, RuleError) else tr('Кнопка или ввод устарели. Откройте /start.')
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
                    self.group_answer(q, tr('Не удалось показать ответ. Нажмите кнопку ещё раз для проверки.'), alert=True)
                except APIError:
                    pass
            if uid and private:
                try:
                    self.send(uid, tr('Не удалось выполнить действие в Telegram. Повторите позже; сохранённые данные не потеряны.'))
                except APIError:
                    pass

    @staticmethod
    def level_chat_tag(level):
        return f"[{level}] ✓"

    def ensure_chat_tag_right(self, group):
        bot = self.api.call("getChatMember", chat_id=group, user_id=self.bot_id)
        if bot.get("status") not in ("administrator","creator") or not bot.get("can_manage_tags"):
            raise RuleError(tr('Для теста включите у бота право админа «Управление тегами» в этой группе.'))

    def apply_chat_level_tag(self, group, target, level):
        profile = self.s.user(target)
        if not profile or profile["level"] != level or target not in self.s.verified_level_ids():
            raise RuleError(tr('Подтверждение уровня устарело. Откройте карточку игрока заново.'))
        self.ensure_chat_tag_right(group)
        member = self.api.call("getChatMember", chat_id=group, user_id=target)
        if member.get("status") != "member":
            raise RuleError(tr('Для теста нужен обычный участник группы, не администратор.'))
        tracked = self.s.roster_level_tag(group,target)
        existing = member.get("tag") or ""
        if existing and (not tracked or existing != tracked["tag"]):
            raise RuleError(tr('У игрока уже есть другой тег Telegram. Бот его не заменяет.'))
        tag = self.level_chat_tag(level)
        if self.api.call("setChatMemberTag", chat_id=group,user_id=target,tag=tag) is not True:
            raise RuleError(tr('Telegram не подтвердил установку тега.'))
        self.s.keep_roster_level_tag(group,target,level,tag)

    def clear_chat_level_tag(self, tracked):
        group, target, tag = tracked["chat_id"],tracked["user_id"],tracked["tag"]
        self.ensure_chat_tag_right(group)
        member = self.api.call("getChatMember",chat_id=group,user_id=target)
        if member.get("tag")==tag and member.get("status")=="member":
            if self.api.call("setChatMemberTag",chat_id=group,user_id=target,tag="") is not True:
                raise RuleError(tr('Telegram не подтвердил удаление тега.'))
        self.s.forget_roster_level_tag(group,target,tag)

    def clean_stale_level_tags(self):
        for tracked in self.s.due_roster_level_tags():
            try:
                self.clear_chat_level_tag(tracked)
            except (APIError, RuleError):
                self.s.delay_roster_level_tag(tracked["chat_id"],tracked["user_id"],tracked["tag"])

    def _can_notify(self, uid, staff=False):
        if not self.access:
            return not staff or uid in self.admins
        if staff and uid not in self.admins:
            return False
        bound = self.access.bound()
        if not bound:
            return False
        member = self.access.member(bound, uid)
        return self.is_admin(uid, member) if staff else active_member(member)

    def deliver_vacancies(self):
        for n in self.s.vacancy_tasks():
            try:
                if not self._can_notify(n['user_id']):
                    self.s.vacancy_result(n, error="Group membership ended", permanent=True)
                    continue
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
            if not self.s.notification_valid(n):
                self.s.notification_result(n, "cancelled")
                continue
            try:
                staff = n["kind"] in ("payment_expiry", "payment_claim", "play_interest", "results_request")
                if not self._can_notify(n["user_id"], staff):
                    self.s.notification_result(n, "cancelled")
                    continue
                with using_language(self.s.chat_language(n["user_id"])):
                    keyboard = local_keyboard(json.loads(n["keyboard"])) if n["keyboard"] else kb([[(tr("Турниры"), "events")]])
                    text = (self.s.personal_result_message(n["event_id"], n["user_id"], updated=n["text"] == "updated")
                            if n["kind"] == "personal_result" else n["text"] if n["kind"] == "broadcast" else queued_text(n["text"]))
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



def start_health_server(miniapp=None):
    """Serve health independently of the optional Mini App on the host port."""
    port = os.environ.get("PORT")
    if not port:
        return None
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if miniapp is not None and miniapp.handle(self):
                return
            if self.path not in ("/", "/health"):
                self.send_error(404)
                return
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if miniapp is not None and miniapp.handle(self, write=True):
                return
            self.send_error(404)

        def do_HEAD(self):
            if miniapp is not None and miniapp.handle(self, head=True):
                return
            self.send_response(200 if self.path in ("/", "/health") else 404)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", int(port)), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    LOG.info("HTTP health server listening on port %s", port)
    return server


def private_commands():
    return [
        {"command": "start", "description": tr('Меню и регистрация')},
        {"command": "tournaments", "description": tr('Ближайшие турниры')},
        {"command": "my", "description": tr('Мои регистрации')},
        {"command": "rating", "description": tr('Мой Рейтинг 🏆')},
        {"command": "admin", "description": tr('Админка')},
        {"command": "id", "description": tr('Мой Telegram ID')},
        {"command": "cancel", "description": tr('Отменить текущий ввод')},
        {"command": "availability", "description": tr('Моё время 🎾')},
        {"command": "play", "description": tr('Хочу сыграть сегодня или завтра')},
        {"command": "eng", "description": "English"},
        {"command": "ru", "description": tr('Русский')},
    ]


@russian
def configure_private_commands(api):
    api.call("setMyCommands", scope={"type": "all_private_chats"}, commands=private_commands())
    # Remove the old global command list that appeared in group chats.
    api.call("deleteMyCommands", scope={"type": "default"})


def configure_english_description(api):
    current = api.call("getMyDescription", language_code="en").get("description")
    if not current or current == api.call("getMyDescription").get("description"):
        api.call("setMyDescription", language_code="en",
                 description="🎾 Sign up for padel games and training in Dubai. See your results and rating. Send /eng to use the bot in English.")


@russian
def configure_group_commands(api, chat):
    api.call("setMyCommands", scope={"type": "chat", "chat_id": chat}, commands=[
        {"command": "tournaments", "description": tr('Ближайшие турниры · ответ в личку')},
        {"command": "rating", "description": tr('Рейтинг · ответ в личку')},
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
    admins = (SECOND_ADMIN_ID,)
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
    remote_url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    remote_token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if bool(remote_url) != bool(remote_token):
        raise SystemExit("Укажите обе настройки Turso или оставьте обе пустыми.")
    if remote_url:
        if args.check:
            from database_remote import _safe_url
            _safe_url(remote_url)
            print("Настройки Turso корректны по формату. Сеть и база не проверялись.")
            return
        from database_remote import connect as connect_remote
        try:
            store = Store(db_path, remote_connection=lambda: connect_remote(remote_url, remote_token))
        except Exception:
            raise SystemExit("Turso не удалось открыть; локальная база не включена автоматически.") from None
    else:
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
    app = App(store, api, int(owner), admins, int(group) if group else None, info["username"], levels, lock_group=True)
    app.bot_id = info["id"]
    try:
        configure_private_commands(api)
    except APIError as exc:
        LOG.warning("Could not set private command scope: %s", exc)
    try:
        configure_english_description(api)
    except APIError:
        LOG.warning("Could not configure English bot description")
    bound = store.get_setting("group_id", group)
    if bound:
        store.refresh_language_buttons_once()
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
    miniapp = MiniApp(app, token, FORMATS)
    health_server = start_health_server(miniapp)
    if health_server is not None and miniapp.assets_ready():
        app.mini_app_url = menu_url(os.environ.get("MINI_APP_URL"),
                                   os.environ.get("RENDER_EXTERNAL_URL"))
        sync_menu_background(api, app.mini_app_url)
    LOG.info("Bot started: @%s", info["username"])
    LOG.info("Telegram access guard: enabled; authorized administrators: %d", len(app.admins))
    if bound:
        try:
            binding = api.call("getChat", chat_id=int(bound))
            LOG.info("Telegram group binding: %s",
                     "PADEL ESCAPE DUBAI confirmed" if app.access.is_primary(binding)
                     else "existing binding retained; main group not active")
        except APIError:
            LOG.info("Telegram group binding: existing binding retained; Telegram metadata unavailable")
    else:
        LOG.info("Telegram group binding: awaiting approved invitation")
    last_refresh = 0
    last_backup = 0
    while running:
        try:
            updates = api.call("getUpdates", offset=store.get_setting("offset", 0),
                               timeout=10, allowed_updates=["message", "edited_message", "callback_query", "chat_member", "my_chat_member"])
            for u in updates:
                app.handle(u)
                store.setting("offset", u["update_id"]+1)
            store.tick()
            app.deliver()
            if time.time() - last_refresh >= 3:
                app.refresh()
                last_refresh = time.time()
            if not remote_url and time.time() - last_backup >= 86400:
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
