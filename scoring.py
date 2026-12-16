"""Community tournament scoring. Versioned; never edit replayed formula in place."""
from i18n import tr, trf
from collections import defaultdict
import math

def point_places(points):
    return {uid: 1 + sum(v > value for v in points.values()) for uid, value in points.items()}

def validate_scores(mode, rows, participants):
    ids = set(participants)
    if mode == "points":
        points = dict(rows)
        if len(rows) != len(points) or set(points) != ids or any(not 0 <= n <= 99999 for n in points.values()):
            raise ValueError(tr('Нужна одна сумма очков от 0 до 99999 на каждого игрока.'))
        return point_places(points)
    if mode != "rounds" or not 1 <= len(rows) <= 60:
        raise ValueError(tr('Укажите от 1 до 60 фактически сыгранных раундов.'))
    seen = set()
    for row in rows:
        a,b,c,d,x,y = row
        four = {a,b,c,d}
        if len(four) != 4 or not four <= ids or not 0 <= min(x,y) <= max(x,y) <= 999 or x+y == 0:
            raise ValueError(tr('В раунде нужны четыре разных игрока и действительный счёт.'))
        seen.update(four)
    if seen != ids:
        raise ValueError(tr('В счёте раундов должен присутствовать каждый игрок.'))

def expected(skill, opponent):
    return 1 / (1 + 10 ** max(-12, min(12, opponent-skill)))

def changes_v1(before, counts, mode, rows):
    residuals = defaultdict(list)
    if mode == "points":
        points = dict(rows)
        for u, points_u in points.items():
            for v, points_v in points.items():
                if u == v:
                    continue
                gap = points_u - points_v
                if gap == 0:
                    actual = .5
                else:
                    # League totals are a proxy, not a head-to-head result.
                    # Relative margin is scale-independent and bounded.
                    margin = min(1, 4 * abs(gap) / (points_u + points_v))
                    actual = .5 + math.copysign(.25 + .25 * margin, gap)
                residuals[u].append(actual - expected(before[u], before[v]))
    else:
        for a,b,c,d,x,y in rows:
            p = expected((before[a]+before[b])/2, (before[c]+before[d])/2)
            # Compress score margin into 0..1, keep ties exactly neutral.
            fraction = abs(x-y)/(x+y)
            actual = .5 + math.copysign(.25 + .25*fraction, x-y) if x != y else .5
            for uid, residual in ((a,actual-p),(b,actual-p),(c,p-actual),(d,p-actual)):
                residuals[uid].append(residual)
    return {uid: max(-before[uid], (0.20 if counts.get(uid,0) < 3 else 0.14) *
                     sum(residuals[uid])/max(1,len(residuals[uid]))) for uid in before}

def actual_v2(x, y, use_margin=True):
    """Same evidence mapping for actual scores and comparable event totals."""
    if x == y:
        return .5
    relative_margin = min(1, 4 * abs(x-y)/(x+y)) if use_margin else 0
    return .5 + math.copysign(.25 + .25*relative_margin, x-y)

def changes_v2(before, counts, places, mode, rows):
    """One event-normalized update, independent of tournament format."""
    residuals = defaultdict(list)
    if mode == "rounds":
        for a,b,c,d,x,y in rows:
            p = expected((before[a]+before[b])/2, (before[c]+before[d])/2)
            residual = actual_v2(x,y) - p
            for uid, value in ((a,residual),(b,residual),(c,-residual),(d,-residual)):
                residuals[uid].append(value)
    elif mode in ("points", "places"):
        values = dict(rows) if mode == "points" else {uid: -place for uid,place in places.items()}
        for uid, x in values.items():
            for other, y in values.items():
                if uid != other:
                    residuals[uid].append(actual_v2(x,y,mode == "points") - expected(before[uid], before[other]))
    else:
        raise ValueError("Unknown scoring mode")
    changes = {}
    for uid, rating in before.items():
        cap = .25 if counts.get(uid, 0) < 3 else .15
        mean = sum(residuals[uid]) / max(1, len(residuals[uid]))
        changes[uid] = max(-rating, -cap, min(cap, cap*mean))
    return changes


def changes_v3(before, counts, places, mode, rows):
    """Use v2 performance, with a visible minimum gain for first place."""
    changes = changes_v2(before, counts, places, mode, rows)
    if len(before) >= 2:
        for uid, place in places.items():
            if place == 1:
                changes[uid] = max(changes[uid], .020)
    return changes


def changes_v4(before, counts, places, mode, rows):
    """Preserve the sign of a won/lost court; use margin to scale, not reverse it."""
    if mode != "rounds":
        return changes_v3(before, counts, places, mode, rows)
    residuals = defaultdict(list)
    for a,b,c,d,x,y in rows:
        prob = expected((before[a]+before[b])/2, (before[c]+before[d])/2)
        result = 1.0 if x > y else 0.0 if x < y else .5
        weight = .75 + .25 * min(1,4*abs(x-y)/(x+y)) if x != y else 1.0
        r = (result-prob)*weight
        for uid, value in ((a,r),(b,r),(c,-r),(d,-r)):
            residuals[uid].append(value)
    changes = {}
    for uid,rating in before.items():
        cap = .25 if counts.get(uid,0) < 3 else .15
        mean = sum(residuals[uid])/max(1,len(residuals[uid]))
        delta = max(-rating,-cap,min(cap,cap*mean))
        changes[uid] = max(delta,.020) if places.get(uid) == 1 and len(before) >= 2 else delta
    return changes
