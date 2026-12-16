"""Private court templates and compact tournament banners."""
from i18n import tr, trf
from html import escape
from io import BytesIO
from urllib.parse import urlsplit
import secrets

from core import RuleError

BANNER_SIZE = (1200, 500)
MAX_PHOTO_BYTES = 8 * 1024 * 1024
FIELDS = ("court", "photo", "location", "payment_url")
PROMPTS = (
    "Введите название корта.",
    "Пришлите фото как изображение. Бот сделает широкую шапку 1200 × 500, обрезав по центру.",
    "Пришлите геолокацию Telegram или ссылку на карту (https://).",
    "Пришлите постоянную HTTPS-ссылку на оплату. Она будет предложена для новых турниров на этом корте.",
)


def crop_banner(source):
    from PIL import Image, ImageOps
    try:
        with Image.open(BytesIO(source), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 24_000_000:
                raise ValueError("Image too large")
            banner = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGB"),
                                  BANNER_SIZE, method=Image.Resampling.LANCZOS)
            out = BytesIO()
            banner.save(out, format="JPEG", quality=88, optimize=True)
            return out.getvalue()
    except Image.DecompressionBombError as exc:
        raise ValueError("Image too large") from exc


def keyboard(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": action}
                                 for label, action in row] for row in rows]}


def html(value):
    return escape(value, quote=True)


class CourtCatalogUI:
    def courts_menu(self, uid, page=0):
        self.admin(uid)
        courts = self.s.courts()
        last = max(0, (len(courts) - 1) // 8)
        page = max(0, min(page, last))
        rows = [[(court["name"][:54], f"court_open:{court['id']}")] for court in courts[page*8:page*8+8]]
        nav = []
        if page:
            nav.append(("←", f"courts:{page-1}"))
        if page < last:
            nav.append(("→", f"courts:{page+1}"))
        if nav:
            rows.append(nav)
        rows.extend([[(tr('Добавить корт'), "court_add")], [(tr('Назад'), "admin")],
                     [(tr('Создать турнир'), "new")]])
        hint = (tr('Выберите заготовку или создайте турнир с нуля.') if courts
                else tr('Здесь будут заготовки регулярных кортов: название, фото и локация.'))
        self.send(uid, trf('<b>Корты</b>\n{0}', format((hint), '')), keyboard(rows))

    def court_card(self, uid, court):
        self.api.call("sendPhoto", chat_id=uid, photo=court["photo"])
        self.send(uid, trf('<b>{0}</b>\n<a href="{1}">🗺 Открыть карту</a>', format((html(court['name'])), ''), format((html(court["location"])), ''))
                       + (trf('\nСсылка на оплату: <a href="{0}">открыть ссылку</a>', format((html(court["payment_url"])), ''))
                          if court.get("payment_url") else ""),
                  keyboard([[(tr('Использовать корт'), f"court_use:{court['id']}")],
                            [(tr('Редактировать корт'), f"court_edit:{court['id']}")],
                            [(tr('Назад'), "courts")]]))

    def court_form(self, uid, s):
        s["token"] = secrets.token_hex(4)
        token = s["token"]
        prefix = f"court_form:{token}:"
        index = s["index"]
        data = s["data"]
        rows = []
        if index < len(FIELDS):
            key = FIELDS[index]
            text = trf('<b>Заготовка корта · {0}/{1}</b>\n', format((index+1), ''), format((len(FIELDS)), '')) + tr(PROMPTS[index])
            if data.get(key):
                rows.append([(tr('Оставить как есть'), prefix+"keep")])
            if key == "payment_url":
                rows.append([(tr('Удалить ссылку') if data.get(key) else tr('Без ссылки'), prefix+"clear_pay")])
        else:
            text = (trf('<b>Проверьте заготовку</b>\n📍 {0}\n<a href="{1}">🗺 Открыть карту</a>\nФото будет использоваться как шапка турнира.', format((html(data['court'])), ''), format((html(data["location"])), '')))
            text += tr('\nСсылка на оплату: ') + (trf('<a href="{0}">открыть ссылку</a>', format((html(data["payment_url"])), ''))
                                              if data.get("payment_url") else tr('не задана'))
            rows.append([(tr('Сохранить корт'), prefix+"save")])
        if index:
            rows.append([(tr('Назад'), prefix+"back")])
        rows.append([(tr('Отмена'), prefix+"cancel")])
        self.s.session(uid, s)
        self.send(uid, text, keyboard(rows))

    def court_message(self, uid, s, message):
        index = s["index"]
        if index >= len(FIELDS):
            raise RuleError(tr('Проверьте заготовку и нажмите «Сохранить корт» или «Назад».'))
        key = FIELDS[index]
        if key == "photo":
            if not message.get("photo"):
                raise RuleError(tr('Пришлите фотографию как изображение, не как файл.'))
            value = self.court_banner_photo(uid, message["photo"][-1]["file_id"])
        else:
            value = self.parse_field(key, message, s["data"])
            if key == "court":
                value = " ".join(value.split())
            elif key == "location":
                try:
                    valid = bool(urlsplit(value).hostname)
                except ValueError:
                    valid = False
                if not valid:
                    raise RuleError(tr('Нужна корректная https-ссылка на карту или Telegram-локация.'))
        s["data"][key] = value
        s["index"] += 1
        self.court_form(uid, s)

    def court_callback(self, uid, p):
        self.admin(uid)
        action = p[0]
        if action == "courts":
            if (self.s.session(uid) or {}).get("kind") == "court_template":
                self.s.session(uid, clear=True)
            self.courts_menu(uid, int(p[1]) if len(p) == 2 else 0)
            return
        if action == "court_form":
            s = self.s.session(uid)
            if not s or s.get("kind") != "court_template" or s.get("token") != p[1]:
                raise RuleError(tr('Эта форма устарела. Откройте «Корты» заново.'))
            choice = p[2]
            if choice == "cancel":
                self.s.session(uid, clear=True)
                self.courts_menu(uid)
                return
            if choice == "save" and s["index"] == len(FIELDS):
                self.s.save_court(uid, s["data"], s.get("id"), s.get("revision"))
                self.s.session(uid, clear=True)
                self.courts_menu(uid)
                return
            if choice == "back" and s["index"]:
                s["index"] -= 1
            elif choice == "keep" and s["index"] < len(FIELDS) and s["data"].get(FIELDS[s["index"]]):
                s["index"] += 1
            elif choice == "clear_pay" and s["index"] == FIELDS.index("payment_url"):
                s["data"].pop("payment_url", None)
                s["index"] += 1
            else:
                raise RuleError(tr('Кнопка не относится к этому шагу.'))
            self.court_form(uid, s)
            return
        court = None if action == "court_add" else self.s.court(int(p[1]))
        if action == "court_open":
            self.court_card(uid, court)
            return
        self.pause_wizard(uid)
        data = (dict(court=court["name"], photo=court["photo"], location=court["location"]) if court else {})
        if court and court.get("payment_url"):
            data["payment_url"] = court["payment_url"]
        if action == "court_use":
            self.wizard_prompt(uid, {"kind": "wizard", "index": 2, "data": data})
        elif action in ("court_add", "court_edit"):
            s = {"kind": "court_template", "index": 0, "data": data}
            if court:
                s.update(id=court["id"], revision=court["revision"])
            self.court_form(uid, s)
