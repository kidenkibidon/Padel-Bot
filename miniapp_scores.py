"""Mini App round views and guarded writes to the native tournament store."""
from collections import Counter
from itertools import product
import hashlib
import hmac
import json

from core import RuleError
from format_rounds import (KING_FORMATS, americano, encounter, fixed_pairs, format_kind,
                           king_next, king_rotating, match, minimum_rounds, pair)
from i18n import using_language


class ScoreRequestError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def published_score_event(event):
    return (event["status"] in ("published", "closed", "completed")
            and (event.get("roster_msg") or event.get("photo_msg"))
            and bool(format_kind(event)))


def _label(name, fallback):
    name = (name or "").strip()
    return name.replace("@", "＠")[:60] if name and not name.isdecimal() else fallback


def _round_history(rounds):
    partners, opponents, points, games, wins = Counter(), Counter(), Counter(), Counter(), Counter()
    for rd in rounds:
        for m in rd["matches"]:
            partners.update([pair(m["a"]), pair(m["b"])])
            opponents.update(pair(t) for t in product(m["a"], m["b"]))
            for side, own, other in (("a", m["score_a"], m["score_b"]),
                                     ("b", m["score_b"], m["score_a"])):
                for ref in m[side]:
                    points[ref] += own
                    games[ref] += 1
                    wins[ref] += int(own > other)
    return partners, opponents, points, games, wins


def suggest_round(kind, ratings, rounds, target, maximum, variant=0):
    """Use confirmed signups; keep fixed teams and king court movement after round 1."""
    before = [rd for rd in rounds if rd["round_no"] < target]
    without_target = [rd for rd in rounds if rd["round_no"] != target]
    past = before if target > len(rounds) else without_target
    partners, opponents, _, _, _ = _round_history(past)
    _, _, points, games, wins = _round_history(before)
    ranked = sorted(ratings, key=lambda ref: (-points[ref], -wins[ref], -ratings[ref], ref))
    size = 4 * min(maximum, len(ranked)//4)
    if not size:
        return [], ranked
    # Prioritize people who sat out when there are spare players.
    selected = set(sorted(ranked, key=lambda ref: games[ref])[:size])
    playing = [ref for ref in ranked if ref in selected]
    bench = [ref for ref in ranked if ref not in selected]

    def alternatives(refs, baseline=None):
        a, b, c, d = refs
        plans = [match((a,b),(c,d)), match((a,c),(b,d)), match((a,d),(b,c))]
        def rank(m):
            return (sum(partners[pair(m[s])] for s in ("a","b")),
                    sum(opponents[pair(t)] for t in product(m["a"],m["b"])),
                    abs(sum(ratings[r] for r in m["a"])-sum(ratings[r] for r in m["b"])))
        plans.sort(key=rank)
        if not variant and baseline is not None:
            return baseline
        if variant and baseline is not None:
            plans = [m for m in plans if encounter(m) != encounter(baseline)] or plans
        return plans[(variant-1 if variant else 0) % len(plans)]

    if kind in ("fixed", "king_fixed") and without_target:
        anchor = without_target[0]["matches"]
        peers = {ref for m in anchor for side in ("a","b") for ref in m[side]}
        if not peers <= ratings.keys() or len(anchor) > maximum:
            return [], ranked
        if kind == "king_fixed" and before:
            out = king_next(before[-1]["matches"])
        else:
            try:
                out = fixed_pairs(without_target) or []
            except (IndexError, ValueError):
                return [], ranked
            if kind == "king_fixed" and not out:
                out = [match(m["a"],m["b"]) for m in anchor]
        if variant and out:
            if kind == "fixed":
                # Keep pair membership and avoid already played encounters; rotate court order.
                shift = variant % len(out)
                out = out[shift:] + out[:shift]
            else:
                out = [match(m["b"],m["a"]) for m in out]
        return out, [ref for ref in ranked if ref not in peers]
    if kind == "king" and before:
        last = before[-1]["matches"]
        peers = {ref for m in last for side in ("a","b") for ref in m[side]}
        if not peers <= ratings.keys() or len(last) > maximum:
            return [], ranked
        if not variant:
            return king_rotating(before, ratings), [ref for ref in ranked if ref not in peers]
        out = []
        for m in king_next(last):
            a,b = m["a"]
            c,d = m["b"]
            plans = [match((a,c),(b,d)), match((a,d),(b,c))]
            plans.sort(key=lambda x: (sum(partners[pair(x[s])] for s in ("a","b")),
                       abs(sum(ratings[r] for r in x["a"])-sum(ratings[r] for r in x["b"]))))
            out.append(plans[variant % 2])
        return out, [ref for ref in ranked if ref not in peers]
    if kind == "americano":
        draw = americano(playing, past, ratings)
        if variant:
            def quality(schedule):
                return (sum(partners[pair(m[side])] for m in schedule for side in ("a","b")),
                        sum(opponents[pair(t)] for m in schedule for t in product(m["a"],m["b"])),
                        sum(abs(sum(ratings[p] for p in m["a"])-sum(ratings[p] for p in m["b"])) for m in schedule))
            def fingerprint(schedule):
                return tuple(sorted(encounter(m) for m in schedule))
            baseline = fingerprint(draw)
            pool = {}
            # Evaluate several bounded alternate draws and prefer fresh partners,
            # then fresh opponents and smaller skill differences.
            for shift in range(1, min(len(playing)-1, 10)+1):
                refs=playing[:1]+playing[1+shift:]+playing[1:1+shift]
                alt=[alternatives(refs[i:i+4]) for i in range(0,size,4)]
                key=fingerprint(alt)
                if key!=baseline:
                    pool[key]=alt
            if len(playing)==4:
                a,b,c,d=playing
                for alt in [[match((a,b),(c,d))],[match((a,c),(b,d))],[match((a,d),(b,c))]]:
                    if fingerprint(alt)!=baseline:
                        pool[fingerprint(alt)]=alt
            if pool:
                ordered=sorted(pool.values(),key=quality)
                best=[o for o in ordered if quality(o)[:2]==quality(ordered[0])[:2]]
                draw=best[(variant-1)%len(best)]
        return draw, bench
    if kind == "king" and not variant:
        return king_rotating([], {ref:ratings[ref] for ref in playing}), bench
    draw = []
    for i in range(0, size, 4):
        a,b,c,d = playing[i:i+4]
        default = match((a,c),(b,d)) if kind in ("mexicano","legacy") else None
        draw.append(alternatives((a,b,c,d), default))
    return draw, bench


class ScoreBoard:
    def __init__(self, app, token):
        self.app = app
        self.secret = hmac.digest(b"PadelMiniScore", token.encode(), "sha256")

    def _digest(self, text):
        return hmac.new(self.secret,text.encode(),"sha256").hexdigest()[:32]

    def _load(self, eid):
        store = self.app.s
        with store.db() as c:
            try:
                event = store._event(c,eid)
            except RuleError:
                raise ScoreRequestError(404,"score_event_unavailable") from None
            if not published_score_event(event):
                raise ScoreRequestError(404,"score_event_unavailable")
            live = store._live_data(c,eid)
            live["lifecycle"] = store.live_lifecycle(c,eid)
            names, ratings = {}, {}
            for row in c.execute("""SELECT en.user_id,en.status,
                   COALESCE(NULLIF(u.nickname,''),u.display),COALESCE(pr.rating,u.rating_seed,2.0)
                FROM entries en JOIN users u ON u.id=en.user_id
                LEFT JOIN player_ratings pr ON pr.user_id=u.id WHERE en.event_id=?""",(eid,)):
                ref = f"p:{row[0]}"
                names[ref] = _label(row[2],"Игрок")
                if row[1] == "confirmed":
                    ratings[ref] = row[3]
            for row in c.execute("SELECT id,name,rating,signed_up FROM live_round_guests WHERE event_id=?",(eid,)):
                ref = f"g:{row[0]}"
                names[ref] = _label(row[1],"Гость")
                if row[3]:
                    ratings[ref] = row[2]
            saved = c.execute("SELECT value FROM settings WHERE key=?",(f"mexicano_settings:{eid}",)).fetchone()
            cfg = json.loads(saved[0]) if saved else {}
            if not isinstance(cfg,dict):
                cfg = {}
        return event,live,names,ratings,cfg

    @staticmethod
    def _teams(matches, names):
        return [{"a":[names.get(ref,"Игрок") for ref in m["a"]],
                 "b":[names.get(ref,"Игрок") for ref in m["b"]],
                 "score_a":m["score_a"],"score_b":m["score_b"]} for m in matches]

    def _view(self, eid, event, live, names, ratings, cfg, admin):
        kind = format_kind(event)
        from miniapp_backend import tournament_phase
        phase = tournament_phase(event,self.app.s.clock(),bool(live["rounds"]),live["lifecycle"])
        pending = live["lifecycle"] == "pending"
        payload = {"phase":phase,"rounds":[{"round":rd["round_no"],"matches":self._teams(rd["matches"],names)}
                             for rd in live["rounds"]],
                   "standings":[{"rank":place,"name":names.get(ref,"Игрок"),
                                 "points":live["points"][ref],"games":live["games"][ref]}
                                for ref,place in sorted(live["places"].items(),
                                        key=lambda item:(item[1],item[0]))],
                   "finalized":live["finalized"],"dirty":live["finalized"] and live["dirty"],
                   "confirmed":len(ratings)}
        target = len(live["rounds"]) + 1
        if event["status"] in ("published", "closed") and not pending and target <= (1 if kind == "match" else 60):
            proposed, bench = suggest_round(kind, ratings, live["rounds"], target, self._maximum(kind,cfg))
            # This is a read-only view of current signups, not a saved draw.
            # Saved round assignments and scores are never updated by the preview.
            payload["preview"] = {"round": target, "matches": self._teams(proposed,names),
                                  "bench": [names[ref] for ref in bench]}
        if admin:
            tokens = {ref:self._digest(f"{eid}:{ref}") for ref in names}
            candidates = set(ratings)
            # Do not enroll or expose private guest placeholders; include previously
            # scored participants so historical rounds can still be corrected.
            for rd in live["rounds"]:
                for m in rd["matches"]:
                    candidates.update(m["a"]+m["b"])
            selectable = [{"key":tokens[ref],"name":names[ref],"confirmed":ref in ratings}
                          for ref in sorted(candidates & names.keys(),key=lambda ref:(names[ref].casefold(),ref))]
            payload["edit"] = {
                "revision":live["revision"],
                "roster":self._digest(f"{eid}:"+",".join(sorted(ratings))),
                "kind":kind, "courts":self._maximum(kind,cfg),
                "point_limit":self._point_limit(kind,cfg),
                "can_finalize":len(live["rounds"])>=minimum_rounds(event),
                "can_start":event["status"] in ("published","closed") and not live["lifecycle"] and not live["rounds"],
                "can_end":event["status"] in ("published","closed") and phase == "live",
                "can_add":event["status"] in ("published","closed") and not pending and len(live["rounds"])<(1 if kind=="match" else 60),
                "candidates":selectable,
                "rounds":[{"round":rd["round_no"],"matches":self._teams(rd["matches"],tokens)}
                          for rd in live["rounds"]]}
        return payload

    @staticmethod
    def _maximum(kind,cfg):
        if kind == "match":
            return 1
        value=cfg.get("courts")
        return value if type(value) is int and 1<=value<=6 else 6

    @staticmethod
    def _point_limit(kind,cfg):
        n=cfg.get("points")
        return n if kind in ("mexicano","americano","fixed") and type(n) is int and n>0 else 0

    def view(self,eid,admin):
        return self._view(eid,*self._load(eid),admin)

    def change(self, actor, eid, body):
        store = self.app.s
        with using_language(store.chat_language(actor)):
            return self._change(actor,eid,body)

    def _change(self, actor, eid, body):
        if actor not in self.app.admins:
            raise ScoreRequestError(403,"admin_required")
        store = self.app.s
        event,live,names,ratings,cfg = self._load(eid)
        if not isinstance(body,dict):
            raise ScoreRequestError(400,"invalid_request")
        action=body.get("action")
        revision=body.get("revision")
        if type(revision) is not int:
            raise ScoreRequestError(400,"invalid_request")
        if revision!=live["revision"]:
            raise ScoreRequestError(409,"rounds_changed")
        kind=format_kind(event)
        roster=self._digest(f"{eid}:"+",".join(sorted(ratings)))
        if body.get("roster")!=roster:
            raise ScoreRequestError(409,"roster_changed")
        if action in ("start","end"):
            store.live_transition(actor,eid,action,revision)
            return self.view(eid,True)
        if action=="finalize":
            store.live_finalize(actor,eid,revision)
            return self.view(eid,True)
        target=body.get("round")
        maximum = 1 if kind=="match" else 60
        if type(target) is not int or not 1<=target<=min(maximum,len(live["rounds"])+1):
            raise ScoreRequestError(400,"invalid_round")
        if (event["status"]=="completed" or live["lifecycle"]=="pending") and target>len(live["rounds"]):
            raise ScoreRequestError(409,"invalid_round")
        if action=="suggest":
            variant=body.get("variant",0)
            if type(variant) is not int or not 0<=variant<=10000:
                raise ScoreRequestError(400,"invalid_request")
            proposed, bench=suggest_round(kind,ratings,live["rounds"],target,self._maximum(kind,cfg),variant)
            keys = {ref:self._digest(f"{eid}:{ref}") for ref in names}
            return {"matches":self._teams(proposed,keys),"bench":[names[r] for r in bench],
                    "revision":revision,"roster":roster}
        if action!="save":
            raise ScoreRequestError(400,"invalid_request")
        raw=body.get("matches")
        if not isinstance(raw,list) or not 1<=len(raw)<=6:
            raise ScoreRequestError(400,"invalid_round")
        keys={self._digest(f"{eid}:{ref}"):ref for ref in names}
        matches=[]
        for item in raw:
            if not isinstance(item,dict):
                raise ScoreRequestError(400,"invalid_round")
            translated={}
            for side in ("a","b"):
                team=item.get(side)
                if not isinstance(team,list) or len(team)!=2 or any(
                    type(key) is not str or key not in keys for key in team):
                    raise ScoreRequestError(400,"invalid_round")
                translated[side]=[keys[key] for key in team]
            for side in ("score_a","score_b"):
                value=item.get(side)
                if type(value) is not int or not 0<=value<=999:
                    raise ScoreRequestError(400,"invalid_score")
                translated[side]=value
            limit=self._point_limit(kind,cfg)
            if target>len(live["rounds"]) and limit and translated["score_a"]+translated["score_b"]!=limit:
                raise ScoreRequestError(400,"invalid_score_total")
            matches.append(translated)
        store.live_save_round(actor,eid,target,matches,revision,expected_confirmed=set(ratings))
        return self.view(eid,True)
