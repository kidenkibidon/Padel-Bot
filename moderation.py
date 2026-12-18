from i18n import using_language, tr, trf
"""Opt-in, local moderation for the one explicitly bound group."""
import hashlib
import html
import logging
import re
import secrets
import unicodedata

from core import RuleError

LOG = logging.getLogger("padel")


TERMS = re.compile(
    r"\b(?:экстази|ecstasy|mdma|мдма|мефедрон\w*|мефедр\w*|кокаин\w*|cocaine|"
    r"героин\w*|heroin|амфетамин\w*|amphetamine|марихуан\w*|marijuana|cannabis|"
    r"шиш(?:ки|ек)|кокс(?:а|ом)?|мя[ув]|мд\s+gold|lsd|лсд|ketamine|кетамин\w*)\b")
STRONG = re.compile(
    r"\b(?:экстази|ecstasy|mdma|мдма|мефедрон\w*|кокаин\w*|cocaine|героин\w*|heroin|"
    r"амфетамин\w*|amphetamine|марихуан\w*|marijuana|lsd|лсд|кетамин\w*|ketamine)\b")
OFFER = re.compile(
    r"\b(?:[вw]\s+наличии|продам|продаю|прода[её]м|прайс|доставка|маякни(?:те)?|"
    r"пиши(?:те)?\s+в\s+лс|есть\s+вс[её]|for sale|in stock|dm (?:me|for)|delivery|price)\b")
PRICE = re.compile(r"(?<!\w)\d{2,5}(?:\s*(?:aed|usd|дирхам\w*|руб\w*))?(?!\w)")
WARNING = re.compile(
    r"\b(?:не\s+покупа\w*|не\s+отвеча\w*|осторожно|предупрежда\w*|жалоб\w*|"
    r"запрещен\w*|антиспам|это спам|донос|пожалуйтесь|scam alert|do not buy|report spam)\b")
CONTEXT = re.compile(r"\b(?:ракетк\w*|турнир\w*|корт\w*|трениров\w*|padel|tennis)\b")
CONFUSABLES = str.maketrans({"a":"а","c":"с","e":"е","k":"к","o":"о","p":"р","x":"х",
                            "y":"у","m":"м","t":"т","b":"в","h":"н","0":"о","3":"з","4":"ч"})


def risk(content):
    text = "".join(c for c in unicodedata.normalize("NFKC", content[:4096]).casefold()
                   if unicodedata.category(c) != "Cf")
    variants = [text, re.sub(r"\b\w*[а-яё]\w*\b", lambda m: m[0].translate(CONFUSABLES), text)]
    matches = {m[0] for v in variants for m in TERMS.finditer(v)}
    if matches and re.search(r"\bмарки\b", text):
        matches.add("марки")
    if not matches or WARNING.search(text):
        return None
    offer = any(OFFER.search(v) for v in variants)
    strong = any(STRONG.search(v) for v in variants)
    price = bool(PRICE.search(text))
    if not CONTEXT.search(text) and (strong and (offer or price and len(matches) >= 2)
                                    or offer and len(matches) >= 2):
        return "high"
    return "review" if (offer or strong or len(matches) >= 2) else None


class ModerationUI:
    def _spam_group(self):
        return int(self.s.get_setting("group_id", self.group) or 0)

    def _spam_mode(self, chat):
        return self.s.get_setting(f"antispam:{chat}", "off")

    def _spam_panel(self, uid, chat, note=""):
        labels = {"off":tr('Выключен'), "review":tr('Только уведомления'), "auto":tr('Удалять явный спам')}
        buttons = [[{"text":label, "callback_data":f"spam_mode:{chat}:{mode}"}]
                   for mode,label in labels.items()]
        buttons.append([{"text":tr('Админка'), "callback_data":"admin"}])
        self.send(uid, trf('<b>Антиспам</b> · только привязанная группа\nСейчас: {0}.\nУведомления приходят администраторам в личку. Бан и мут не применяются. Для удаления бот должен быть администратором с правом удалять сообщения.', format((labels[self._spam_mode(chat)]), ''))
                  + ("\n\n" + note if note else ""), {"inline_keyboard":buttons})

    def spam_callback(self, uid, parts):
        self.admin(uid)
        chat = self._spam_group()
        if not chat:
            raise RuleError(tr('Сначала привяжите тестовую группу через /bind.'))
        if parts[0] == "spam":
            return self._spam_panel(uid, chat)
        if len(parts) != 3 or parts[1] != str(chat):
            raise RuleError(tr('Кнопка относится к другой группе или устарела.'))
        if parts[0] == "spam_mode":
            mode = parts[2]
            if mode not in ("off","review","auto"):
                raise RuleError(tr('Неизвестный режим антиспама.'))
            if mode == "auto":
                info = self.api.call("getChatMember", chat_id=chat, user_id=self.bot_id)
                if not info or not (info.get("status") == "creator" or
                                    info.get("status") == "administrator" and info.get("can_delete_messages")):
                    raise RuleError(tr('Не могу включить удаление: дайте боту право удалять сообщения в группе.'))
            self.s.setting(f"antispam:{chat}",mode)
            if mode == "off":
                self.s.setting(f"antispam_cases:{chat}", [])
            return self._spam_panel(uid, chat)
        cases = self._spam_cases(chat)
        case = next((c for c in cases if c["token"] == parts[2] and c["pending"]), None)
        if not case or self._spam_mode(chat) == "off":
            raise RuleError(tr('Это уведомление уже обработано, устарело или антиспам выключен.'))
        if parts[0] == "spam_del":
            if not self._spam_can_target(chat, case["uid"]):
                raise RuleError(tr('Не удалено: не удалось подтвердить, что это сообщение обычного участника.'))
            if not self.api.call("deleteMessage", chat_id=chat, message_id=case["mid"]):
                raise RuleError(tr('Telegram не подтвердил удаление сообщения.'))
        elif parts[0] != "spam_keep":
            raise RuleError(tr('Неизвестное действие.'))
        case["pending"] = False
        self.s.setting(f"antispam_cases:{chat}",cases)
        self.send(uid,tr('Сообщение удалено.') if parts[0] == "spam_del" else tr('Сообщение оставлено.'))

    def _spam_cases(self, chat):
        return [c for c in self.s.get_setting(f"antispam_cases:{chat}", [])
                if self.s.clock() - c["when"] <= 12*3600]

    def _spam_can_target(self, chat, uid):
        try:
            member = self.api.call("getChatMember", chat_id=chat, user_id=uid) or {}
            return member.get("status") in ("member","restricted","left","kicked")
        except Exception:
            # Safeguard: a permissions or lookup failure never results in deletion.
            return False

    def spam_message(self, message, edited=False):
        group = message.get("chat") or {}
        sender = message.get("from") or {}
        chat, uid, mid = group.get("id"), sender.get("id"), message.get("message_id")
        if (group.get("type") not in ("group","supergroup") or not chat or chat != self._spam_group()
                or not uid or not mid or uid in self.admins or sender.get("is_bot") or message.get("sender_chat")):
            return False
        mode = self._spam_mode(chat)
        if mode not in ("review","auto") or self.s.clock() - message.get("date",0) >= 47*3600:
            return False
        content = message.get("text") or message.get("caption") or ""
        severity = None if content.startswith("/") else risk(content)
        if not severity and not edited:
            return False
        cases = self._spam_cases(chat)
        old = next((c for c in cases if c["mid"] == mid), None)
        if not severity:
            if old and old["pending"]:
                old["pending"] = False
                self.s.setting(f"antispam_cases:{chat}",cases)
            return False
        digest = hashlib.sha256(content.encode()).hexdigest()
        if old and old["hash"] == digest:
            return False
        can_target = self._spam_can_target(chat,uid)
        if not can_target:
            return False
        deleted = False
        if severity == "high" and mode == "auto":
            try:
                deleted = self.api.call("deleteMessage", chat_id=chat, message_id=mid) is True
            except Exception:
                pass
        token = secrets.token_hex(6)
        cases = [c for c in cases if c["mid"] != mid][-19:]
        cases.append(dict(mid=mid,uid=uid,token=token,hash=digest,when=self.s.clock(),pending=not deleted))
        self.s.setting(f"antispam_cases:{chat}",cases)
        for admin_id in sorted(self.admins):
            if not self.is_admin(admin_id):
                continue
            try:
                with using_language(self.s.chat_language(admin_id)):
                    snippet = re.sub(r"https?://\S+|(?:t\.me|telegram\.me)/\S+|@[\w_]+|\+?\d[\d ()-]{7,}\d",
                                     tr('[скрыто]'), content[:240], flags=re.I)
                    keyboard = None if deleted else {"inline_keyboard":[[
                        {"text":tr('Удалить'), "callback_data":f"spam_del:{chat}:{token}"},
                        {"text":tr('Оставить'), "callback_data":f"spam_keep:{chat}:{token}"}]]}
                    self.send(admin_id, (tr('<b>Антиспам: сообщение удалено</b>') if deleted else tr('<b>Антиспам: нужна проверка</b>'))
                              + (tr(' · после правки') if edited else "") + "\n\n" + html.escape(snippet), keyboard)
            except Exception as exc:
                # The other admin must still receive the alert if this DM is unavailable.
                # Keep user IDs, snippets and provider response data out of logs.
                LOG.warning("Anti-spam notification failed (%s)", type(exc).__name__)
        return deleted
