"""Community tournament scoring. Version 1; never edit replayed formula in place."""
from collections import defaultdict
import math

def point_places(points):
    return {uid: 1 + sum(v > value for v in points.values()) for uid, value in points.items()}

def validate_scores(mode, rows, participants):
    ids = set(participants)
    if mode == "points":
        points = dict(rows)
        if len(rows) != len(points) or set(points) != ids or any(not 0 <= n <= 99999 for n in points.values()):
            raise ValueError("Нужна одна сумма очков от 0 до 99999 на каждого игрока.")
        return point_places(points)
    if mode != "rounds" or not 1 <= len(rows) <= 60:
        raise ValueError("Укажите от 1 до 60 фактически сыгранных раундов.")
    seen = set()
    for row in rows:
        a,b,c,d,x,y = row
        four = {a,b,c,d}
        if len(four) != 4 or not four <= ids or not 0 <= min(x,y) <= max(x,y) <= 999 or x+y == 0:
            raise ValueError("В раунде нужны четыре разных игрока и действительный счёт.")
        seen.update(four)
    if seen != ids:
        raise ValueError("В счёте раундов должен присутствовать каждый игрок.")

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
