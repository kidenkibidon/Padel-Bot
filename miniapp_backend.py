"""Authenticated Telegram Mini App transport backed by the running bot store."""
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from core import RuleError
from miniapp_roster import ROSTER, RosterBoard, RosterRequestError, parse_roster_query
from miniapp_scores import ScoreBoard, ScoreRequestError, published_score_event

LOG = logging.getLogger("padel")
MAX_INIT_AGE = 7200
MAX_INIT_BYTES = 8192
ASSETS = {
    "/miniapp/": ("index.html", "text/html; charset=utf-8"),
    "/miniapp/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/miniapp/style.css": ("style.css", "text/css; charset=utf-8"),
    "/miniapp/calculator.js": ("calculator.js", "text/javascript; charset=utf-8"),
    "/miniapp/calculator.css": ("calculator.css", "text/css; charset=utf-8"),
}
BOOTSTRAP = "/miniapp/api/bootstrap"
SCORES = re.compile(r"/miniapp/api/tournaments/([1-9][0-9]{0,15})/scores\Z")
MAX_SCORE_BODY = 16384


def telegram_user(init_data, token, now=None):
    """Validate the official Bot API initData HMAC; never trust initDataUnsafe."""
    if not init_data or len(init_data) > MAX_INIT_BYTES or not init_data.isascii():
        return None
    if re.search(r"%(?![0-9a-fA-F]{2})", init_data):
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True,
                          errors="strict", max_num_fields=32)
        fields = dict(pairs)
        if len(pairs) != len(fields) or any(
            not re.fullmatch(r"[A-Za-z0-9_]+", k) or "\n" in value or "\r" in value
            for k, value in pairs
        ):
            return None
        received = fields.pop("hash", "")
        if not re.fullmatch(r"[0-9a-f]{64}", received):
            return None
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        key = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(received, expected):
            return None
        timestamp = fields.get("auth_date", "")
        if not re.fullmatch(r"[0-9]{1,12}", timestamp):
            return None
        age = (time.time() if now is None else now) - int(timestamp)
        if not -30 <= age <= MAX_INIT_AGE:
            return None
        user = json.loads(fields.get("user", "{}"))
        uid = user.get("id") if isinstance(user, dict) else None
        if type(uid) is int and 0 < uid < (1 << 52):
            return uid
    except (ValueError, UnicodeError, RecursionError):
        return None
    return None


def menu_url(explicit, render_origin):
    """Resolve the launch URL using deployment settings, never the request Host."""
    value = (explicit or render_origin or "").strip()
    if not value or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.port not in (None, 443)
                or url.query or url.fragment or url.path not in ("", "/", "/miniapp", "/miniapp/")
                or not re.fullmatch(r"[a-zA-Z0-9.-]+", url.hostname)):
            return None
    except ValueError:
        return None
    return f"https://{url.netloc}/miniapp/"


def sync_menu(api, url):
    """Configure only the default private-chat menu; keep unrelated Web Apps intact."""
    if not url:
        return "disabled"
    desired = {"type": "web_app", "text": "Padel Escape", "web_app": {"url": url}}
    existing = api.call("getChatMenuButton")
    if not isinstance(existing, dict):
        return "unverified"
    kind = existing.get("type")
    if kind == "web_app":
        return "verified" if existing.get("web_app", {}).get("url") == url else "preserved"
    if kind not in ("default", "commands"):
        return "preserved"
    if api.call("setChatMenuButton", menu_button=desired) is not True:
        return "unverified"
    live = api.call("getChatMenuButton")
    return "verified" if (isinstance(live, dict) and live.get("type") == "web_app"
                          and live.get("web_app", {}).get("url") == url) else "unverified"


def sync_menu_background(api, url):
    if not url:
        return
    def run():
        try:
            LOG.info("Mini App Telegram menu: %s", sync_menu(api, url))
        except Exception:
            # Never log the bot token, raw upstream request, or signed Telegram initData.
            LOG.warning("Mini App Telegram menu could not be verified")
    threading.Thread(target=run, daemon=True, name="miniapp-menu").start()


def _active_member(member):
    if not isinstance(member, dict):
        return False
    status = member.get("status")
    return status in ("member", "administrator", "creator") or (
        status == "restricted" and member.get("is_member") is True)


def _name(row):
    display = (row.get("nickname") or row.get("display") or "").strip()
    # Store can fall back to the numeric Telegram ID if no display name exists.
    return (display.replace("@", "＠")[:40] if display and display != str(row["id"])
            else "Игрок")


def tournament_phase(event, now, scored, lifecycle=None):
    """The schedule does not start or end a score-enabled event."""
    if event["status"] == "completed":
        return "completed"
    if lifecycle in ("live", "pending"):
        return lifecycle
    if scored:
        return "live"
    start = event.get("start") or 0
    duration = event.get("duration") or 0
    if start and now >= start + (duration if 15 <= duration <= 1440 else 90) * 60:
        return "pending"
    return "scheduled"


class MiniApp:
    def __init__(self, app, token, formats, asset_dir=None, now=None):
        self.app = app
        self.token = token
        self.formats = tuple(formats)
        self.asset_dir = Path(asset_dir or (Path(__file__).resolve().parent / "miniapp"))
        self.now = now
        self.capacity = threading.BoundedSemaphore(8)
        self.scoring = ScoreBoard(app, token)
        self.roster = RosterBoard(app, token)

    def assets_ready(self):
        return all((self.asset_dir / name).is_file() for name, _ in ASSETS.values())

    @staticmethod
    def _reply(handler, code, body, mime, head=False, asset=False):
        handler.send_response(code)
        handler.send_header("Content-Type", mime)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        if asset:
            handler.send_header("Content-Security-Policy",
                                "default-src 'none'; script-src 'self' https://telegram.org; "
                                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                                "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org")
        handler.end_headers()
        if not head and body:
            try:
                handler.wfile.write(body)
            except (BrokenPipeError,ConnectionResetError):
                pass

    def _json(self, handler, code, payload, head):
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        self._reply(handler, code, data, "application/json; charset=utf-8", head)

    def _payload(self, uid, is_admin=None):
        store = self.app.s
        refs, played, scored = store.miniapp_calendar_metadata(uid)
        now = self.now() if self.now else time.time()
        rows = sorted(store.admin_player_roster(),
                      key=lambda row: (row["rank"] is None, row["rank"] or 0,
                                       _name(row).casefold(), row["id"]))
        podium = store.current_podium()
        players = [
            {"name": _name(row), "level": row.get("level"), "rating": row["rating"],
             "rank": row["rank"], "verified": bool(row["verified"]), "code": refs.get(row["id"], ""),
             "podium": podium.get(row["id"])}
            for row in rows
        ]
        lifecycle = store.tournament_lifecycles()
        tournaments = []
        for event in store.events():
            if (event["status"] not in ("published", "closed", "completed")
                    or not (event.get("roster_msg") or event.get("photo_msg"))):
                continue
            fmt = event.get("format") or ""
            tournaments.append(
                {"id": event["id"], "code": f"T-{event['id']:05d}",
                 "phase": tournament_phase(event, now, event["id"] in scored, lifecycle.get(event["id"])),
                 "played": event["id"] in played,
                 "title": event.get("title") or fmt or "Padel Escape",
                 "format": fmt, "start": int(event["start"] or 0),
                 "location": event.get("court") or "",
                 "status": event["status"], "capacity": int(event["capacity"] or 0),
                 "scoreboard": bool(published_score_event(event))}
            )
        return {"viewer": {"admin": (uid in self.app.admins if is_admin is None else is_admin),
                           "language": "en" if store.chat_language(uid) == "en" else "ru"},
                "players": players, "formats": list(self.formats), "tournaments": tournaments}

    def _score_body(self, handler):
        types = handler.headers.get_all("Content-Type", [])
        sizes = handler.headers.get_all("Content-Length", [])
        if len(types) != 1 or types[0].split(";",1)[0].strip().casefold() != "application/json":
            raise ScoreRequestError(415,"invalid_request")
        if handler.headers.get("Transfer-Encoding") or len(sizes)!=1 or not re.fullmatch(r"[0-9]{1,6}",sizes[0]):
            raise ScoreRequestError(400,"invalid_request")
        size=int(sizes[0])
        if not 1<=size<=MAX_SCORE_BODY:
            raise ScoreRequestError(413,"invalid_request")
        try:
            if hasattr(handler,"connection"):
                handler.connection.settimeout(6)
            raw=handler.rfile.read(size)
            if len(raw)!=size:
                raise ValueError("incomplete")
            return json.loads(raw.decode())
        except (ValueError,UnicodeError,RecursionError,OSError):
            raise ScoreRequestError(400,"invalid_request") from None

    def handle(self, handler, head=False, write=False):
        route, sep, query = handler.path.partition("?")
        if route == "/miniapp" and not sep and not write:
            handler.send_response(308)
            handler.send_header("Location", "/miniapp/")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return True
        if route in ASSETS and not write:
            name, mime = ASSETS[route]
            try:
                body = (self.asset_dir / name).read_bytes()
            except OSError:
                handler.send_error(404)
                return True
            self._reply(handler, 200, body, mime, head, asset=True)
            return True
        match = SCORES.fullmatch(route)
        roster = route == ROSTER
        if not match and not roster and (route != BOOTSTRAP or write):
            return False
        if (sep and (not roster or write)) or (roster and not write and not sep):
            self._json(handler, 400, {"error": "invalid_request"}, head)
            return True
        headers = handler.headers.get_all("Authorization", [])
        auth = headers[0] if len(headers) == 1 else ""
        uid = telegram_user(auth[4:], self.token, self.now() if self.now else None) if auth.startswith("tma ") else None
        if uid is None:
            self._json(handler, 401, {"error": "telegram_auth_required"}, head)
            return True
        if not self.capacity.acquire(blocking=False):
            self._json(handler, 503, {"error": "temporarily_unavailable"}, head)
            return True
        try:
            try:
                group = self.app.group_id()
                member = self.app.api.call("getChatMember", chat_id=group, user_id=uid)
                admin_check = getattr(self.app, "is_admin", None)
                is_admin = bool(_active_member(member) and (
                    admin_check(uid, member) if admin_check else uid in self.app.admins))
                if not _active_member(member):
                    status, payload = 403, {"error": "group_membership_required"}
                elif (write or roster) and not is_admin:
                    status, payload = 403, {"error":"admin_required"}
                elif roster:
                    if write:
                        payload = self.roster.change(uid, self._score_body(handler))
                    else:
                        eid, search = parse_roster_query(query)
                        payload = self.roster.view(uid, eid, search)
                    status = 200
                elif match:
                    eid = int(match[1])
                    payload = (self.scoring.change(uid,eid,self._score_body(handler)) if write
                               else self.scoring.view(eid,is_admin))
                    status = 200
                else:
                    status, payload = 200, self._payload(uid, is_admin)
            except RosterRequestError as exc:
                status, payload = exc.status, {"error": exc.code}
                if exc.message:
                    payload["message"] = exc.message
            except ScoreRequestError as exc:
                status, payload = exc.status, {"error":exc.code}
            except RuleError as exc:
                status, payload = 409, {"error":"score_rule","message":str(exc)}
            except Exception:
                LOG.warning("Mini App data request unavailable")
                status, payload = 503, {"error": "temporarily_unavailable"}
            self._json(handler, status, payload, head)
        finally:
            self.capacity.release()
        return True
