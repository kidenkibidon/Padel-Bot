"""Group-administrator roster views and atomic reviewed player substitutions."""
import hashlib
import hmac
import json
import re
import secrets
import unicodedata
from urllib.parse import parse_qsl

from core import RuleError, level_for_rating
from format_rounds import format_kind
from i18n import using_language

ROSTER = "/miniapp/api/roster"
PLAYER_CODE = re.compile(r"P-[A-F0-9]{8}\Z")
EVENT_ID = re.compile(r"[1-9][0-9]{0,15}\Z")
REVIEW = re.compile(r"([0-9]{1,12})\.([0-9a-f]{64})\Z")
REVIEW_TTL = 120
INVALID = "invalid_request"


class RosterRequestError(Exception):
    def __init__(self, status, code, message=None):
        self.status, self.code, self.message = status, code, message


def parse_roster_query(query):
    if not 1 <= len(query) <= 600:
        raise RosterRequestError(400, INVALID)
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2, errors="strict")
    except (ValueError, UnicodeError):
        raise RosterRequestError(400, INVALID) from None
    values = dict(pairs)
    value = values.get("event_id", "")
    search = values.get("query", "")
    if (len(pairs) != len(values) or set(values) - {"event_id", "query"}
            or not EVENT_ID.fullmatch(value) or len(search) > 80 or any(ord(s) < 32 for s in search)):
        raise RosterRequestError(400, INVALID)
    return int(value), search


def _member(member):
    return isinstance(member, dict) and (
        member.get("status") in ("member", "administrator", "creator")
        or member.get("status") == "restricted" and member.get("is_member") is True
    )


def _label(value):
    value = " ".join((value or "").split()).replace("@", "＠")
    return value[:60] if value and not value.isdecimal() else "Игрок"


def _key(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е").split())


class RosterBoard:
    def __init__(self, app, token):
        self.app = app
        self.store = app.s
        self.key = hmac.digest(token.encode(), b"padel-miniapp-roster-v1", "sha256")

    def _admin(self, actor):
        if actor not in self.app.admins:
            raise RosterRequestError(403, "admin_required")

    def _event(self, c, eid):
        try:
            event = self.store._event(c, eid)
        except RuleError:
            raise RosterRequestError(404, "tournament_not_found") from None
        if (event["status"] not in ("published", "closed", "completed")
                or not (event.get("roster_msg") or event.get("photo_msg"))):
            raise RosterRequestError(404, "tournament_not_found")
        return event

    def _locked(self, c, event, eid):
        if event["status"] == "completed" or c.execute(
                "SELECT 1 FROM event_results WHERE event_id=? LIMIT 1", (eid,)).fetchone():
            return True
        if c.execute("SELECT 1 FROM live_round_state WHERE event_id=? AND finalized_revision IS NOT NULL",
                     (eid,)).fetchone():
            return True
        lifecycle = getattr(self.store, "live_lifecycle", None)
        if lifecycle is not None:
            phase = lifecycle(c, eid)
        else:
            # Compatible with pre-lifecycle stores during staged deployment/tests.
            row = c.execute("SELECT value FROM settings WHERE key=?", (f"tournament_lifecycle:{eid}",)).fetchone()
            phase = json.loads(row[0]) if row else None
        return phase in ("pending", "completed", "finalized")

    @staticmethod
    def _fixed_players(c, eid, event):
        if format_kind(event) not in ("fixed", "king_fixed"):
            return set()
        rounds = c.execute("SELECT matches FROM live_tournament_rounds WHERE event_id=?", (eid,))
        return {int(ref[2:]) for rd in rounds for m in json.loads(rd[0]) for ref in m["a"] + m["b"]
                if ref.startswith("p:")}

    def _strict(self, event):
        # Shared predicate where the Telegram strict-payment pipeline is installed.
        check = getattr(self.store, "strict_payment", None)
        if check:
            return check(event)
        return bool(event.get("price") and event.get("payment_policy") == "strict")

    @staticmethod
    def _rows(c, eid, roster_only=False):
        filter_sql = "AND e.status IN ('confirmed','pending_payment')" if roster_only else ""
        return [dict(r) for r in c.execute("""
            SELECT u.id, u.display, u.nickname, u.full_name, u.username, u.level, u.private_started,
                   COALESCE(r.rating,u.rating_seed,2.0) AS rating, COALESCE(r.rated_events,0) AS rated,
                   p.code, e.status, COALESCE(e.paid,0) AS paid, e.joined_at
            FROM users u
            LEFT JOIN player_refs p ON p.user_id=u.id
            LEFT JOIN player_ratings r ON r.user_id=u.id
            LEFT JOIN entries e ON e.user_id=u.id AND e.event_id=?
            WHERE (u.level IS NOT NULL OR e.status IN ('confirmed','pending_payment'))
        """ + filter_sql + " ORDER BY e.joined_at,u.id", (eid,))]

    @staticmethod
    def _code(c, row):
        if row.get("code"):
            return row["code"]
        while True:
            code = "P-" + secrets.token_hex(4).upper()
            c.execute("INSERT OR IGNORE INTO player_refs(user_id,code) VALUES(?,?)", (row["id"], code))
            found = c.execute("SELECT code FROM player_refs WHERE user_id=?", (row["id"],)).fetchone()
            if found:
                return found[0]

    def _public(self, c, row, status, replaceable=False):
        code = self._code(c, row)
        return {"ref": code, "code": code, "name": _label(row.get("nickname") or row["display"]),
                "rating": row["rating"], "level": self._level(row), "status": status,
                "replaceable": bool(replaceable)}

    @staticmethod
    def _level(row):
        return level_for_rating(row["rating"]) if row["rated"] else row["level"]

    def _eligible(self, event, row):
        return (row["private_started"] and row["level"]
                and row.get("status") not in ("confirmed", "pending_payment", "offered")
                and (not event.get("levels") or self._level(row) in event["levels"])
                and (not self._strict(event) or row.get("paid") == 1))

    def _view(self, c, eid, event, query=""):
        locked = self._locked(c, event, eid)
        fixed = self._fixed_players(c, eid, event)
        rows = self._rows(c, eid, roster_only=not bool(_key(query)))
        players, candidates = [], []
        search = _key(query)
        for row in rows:
            status = row.get("status")
            if status in ("confirmed", "pending_payment"):
                players.append(self._public(c, row, "confirmed" if status == "confirmed" else "held",
                                            not locked and status == "confirmed" and row["id"] not in fixed))
            elif search and not locked and self._eligible(event, row):
                name = _key(row.get("nickname") or row.get("display"))
                code = _key(row.get("code"))
                if search.startswith("@"):
                    q = search[1:].strip()
                    fields = [_key(row.get("username")).lstrip("@")]
                else:
                    q = search
                    fields = [_key(row.get(field)) for field in ("nickname", "display", "full_name")]
                if q and (any(q in field for field in fields) or search == code):
                    candidates.append((q not in (*fields, code), not any(field.startswith(q) for field in fields),
                                       name, row["id"], row))
        for guest in c.execute("SELECT id,name,rating FROM live_round_guests WHERE event_id=? AND signed_up=1 ORDER BY id", (eid,)):
            ref = hmac.new(self.key, f"guest:{eid}:{guest['id']}".encode(), hashlib.sha256).hexdigest()[:20]
            players.append({"ref": "G-" + ref, "code": "", "name": _label(guest["name"]),
                            "rating": guest["rating"], "level": None, "status": "confirmed",
                            "replaceable": False})
        candidates.sort(key=lambda row: row[:4])
        return {"event_id": eid, "can_substitute": any(p["replaceable"] for p in players),
                "substitution_help": "strict_payment_in_telegram" if self._strict(event) else None,
                "players": players, "candidates": [
                    self._public(c, row[-1], "unconfirmed") for row in candidates[:15]
                ]}

    def view(self, actor, eid, query=""):
        self._admin(actor)
        with self.store.db() as c:
            event = self._event(c, eid)
            return self._view(c, eid, event, query)

    def _review(self, c, event, eid, old, new):
        if self._locked(c, event, eid) or old in self._fixed_players(c, eid, event):
            raise RosterRequestError(409, "roster_rule")
        found = {r["id"]: r for r in self._rows(c, eid) if r["id"] in (old, new)}
        if old not in found or found[old]["status"] != "confirmed" or new not in found or not self._eligible(event, found[new]):
            raise RosterRequestError(409, "roster_rule")
        native = self.store._roster_review(c, eid, new, old)
        # Include every occupied place, its booking stamp, and the round revision.
        # Equal-count substitutions by another admin can therefore never pass a stale review.
        occupied = [list(x) for x in c.execute("""SELECT user_id,status,joined_at,paid,paid_amount
                      FROM entries WHERE event_id=? AND status IN ('confirmed','pending_payment')
                      ORDER BY user_id""", (eid,))]
        guests = [r[0] for r in c.execute("SELECT id FROM live_round_guests WHERE event_id=? AND signed_up=1 ORDER BY id", (eid,))]
        live = c.execute("SELECT revision,finalized_revision FROM live_round_state WHERE event_id=?", (eid,)).fetchone()
        stamp = [native, occupied, guests, list(live) if live else None]
        return found[old], found[new], native, stamp

    def _signature(self, actor, eid, old, new, issued, stamp):
        raw = json.dumps([actor, eid, old, new, issued, stamp], allow_nan=False, separators=(",", ":")).encode()
        return hmac.new(self.key, raw, hashlib.sha256).hexdigest()

    def change(self, actor, payload):
        self._admin(actor)
        fields = {"event_id", "action", "outgoing_ref", "incoming_ref"}
        if not isinstance(payload, dict) or not fields <= payload.keys():
            raise RosterRequestError(400, INVALID)
        action, eid = payload["action"], payload["event_id"]
        if type(eid) is not int or not EVENT_ID.fullmatch(str(eid)) or action not in ("preview", "substitute"):
            raise RosterRequestError(400, INVALID)
        if set(payload) != fields | ({"expected"} if action == "substitute" else set()):
            raise RosterRequestError(400, INVALID)
        out_ref, in_ref = payload["outgoing_ref"], payload["incoming_ref"]
        if out_ref == in_ref or any(not isinstance(ref, str) or not PLAYER_CODE.fullmatch(ref) for ref in (out_ref, in_ref)):
            raise RosterRequestError(400, INVALID)
        old, new = self.store.player_by_ref(out_ref), self.store.player_by_ref(in_ref)
        if old is None or new is None:
            raise RosterRequestError(409, "roster_rule")
        now = int(self.store.clock())
        if action == "substitute":
            expected = payload["expected"]
            parsed = REVIEW.fullmatch(expected) if isinstance(expected, str) else None
            if not parsed or not 0 <= now - int(parsed[1]) <= REVIEW_TTL:
                raise RosterRequestError(409, "roster_rule")
        # Telegram lookup outside the SQLite write lock. The chosen code is stable.
        if not _member(self.app.api.call("getChatMember", chat_id=self.app.group_id(), user_id=new)):
            raise RosterRequestError(409, "roster_rule")
        with using_language(self.store.chat_language(actor)):
            try:
                with self.store.db() as c:
                    event = self._event(c, eid)
                    outgoing, incoming, native, stamp = self._review(c, event, eid, old, new)
                    if action == "preview":
                        sig = self._signature(actor, eid, old, new, now, stamp)
                        return {"event_id": eid, "expected": f"{now}.{sig}",
                                "outgoing": self._public(c, outgoing, "confirmed", True),
                                "incoming": self._public(c, incoming, "unconfirmed")}
                    sig = self._signature(actor, eid, old, new, int(parsed[1]), stamp)
                    if not hmac.compare_digest(parsed[2], sig):
                        raise RosterRequestError(409, "roster_rule")
                    self.store.roster_apply(actor, eid, new, old, native, _db=c)
                    return self._view(c, eid, event)
            except RuleError as exc:
                raise RosterRequestError(409, "roster_rule", str(exc)) from None
