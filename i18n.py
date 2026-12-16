"""Small offline catalog. Locales never alter stored event values or callback IDs."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import json
import re

_language = ContextVar("padel_language", default="ru")
_fields = re.compile(r"\{([0-9]+)\}")
_format_en = {"Тренировка": "Training", "Матчи": "Matches", "Парные": "Fixed pairs",
              "Король корта": "King of the Court", "Король корта · фикс-пары": "King of the Court · Fixed pairs",
              "Американо": "Americano", "Мексикано": "Mexicano"}
_options = {"Вода": "Water", "Мячи": "Balls", "Снеки": "Snacks", "Фрукты": "Fruit"}
_prefix = "\x1ePADEL_LANG:"
_catalog_path = Path(__file__).with_name("locales_en.json")
_english = json.loads(_catalog_path.read_text(encoding="utf-8")) if _catalog_path.exists() else {}


def language():
    return _language.get()


@contextmanager
def using_language(value):
    token = _language.set("en" if value == "en" else "ru")
    try:
        yield
    finally:
        _language.reset(token)


def russian(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with using_language("ru"):
            return function(*args, **kwargs)
    return wrapped


def tr(source):
    return _english.get(source, source) if language() == "en" else source


def trf(template, *parts):
    return _fields.sub(lambda m: parts[int(m[1])] if int(m[1]) < len(parts) else m[0], tr(template))


def format_label(value):
    if language() != "en" or not isinstance(value, str):
        return value
    return _format_en.get(value, value)


def included_label(value):
    if language() != "en" or not isinstance(value, str):
        return value
    return re.sub(r"[^,;\n]+", lambda m: m[0].replace(m[0].strip(), _options[m[0].strip()], 1)
                  if m[0].strip() in _options else m[0], value)


def dual(render):
    with using_language("ru"):
        ru = render()
    with using_language("en"):
        en = render()
    return _prefix + json.dumps([ru, en], ensure_ascii=False) if en != ru else ru


def queued_text(text, selected=None):
    if not text.startswith(_prefix):
        return tr(text)
    try:
        ru, en = json.loads(text[len(_prefix):])
    except (ValueError, TypeError):
        return text
    return en if (selected or language()) == "en" else ru


def local_keyboard(value):
    if not value or language() != "en" or "inline_keyboard" not in value:
        return value
    return {**value, "inline_keyboard":[[{**button,"text":tr(button["text"])}
            if "text" in button else button for button in row] for row in value["inline_keyboard"]]}
