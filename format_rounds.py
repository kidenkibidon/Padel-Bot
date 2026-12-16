"""Pure round scheduling rules shared by the private UI and database."""
from collections import Counter
from itertools import product

KING_FORMATS = ("king", "king_fixed")
KING_FIXED_LABEL = "Король корта · фикс-пары"


def format_kind(event):
    name = (event.get("format") or "").strip().casefold()
    if name in ("парные", "фикс пары", "team americano", "fixed pairs"):
        return "fixed"
    if name in (KING_FIXED_LABEL.casefold(), "король корта фикс пары", "king of the court fixed pairs"):
        return "king_fixed"
    if name in ("король корта", "king of the court"):
        return "king"
    if name in ("матчи", "match", "matches"):
        return "match"
    if name in ("americano", "американо"):
        return "americano"
    if name in ("mexicano", "мексикано"):
        return "mexicano"
    if any(word in name for word in ("americano", "mexicano", "американо", "мексикано")):
        return "legacy"


def minimum_rounds(event):
    return 1 if format_kind(event) in ("fixed", *KING_FORMATS, "match") else 5


def pair(team):
    return tuple(sorted(team))


def teams_of(matches):
    return {pair(m[side]) for m in matches for side in ("a", "b")}


def encounter(m):
    return tuple(sorted((pair(m["a"]), pair(m["b"]))))


def match(a, b):
    return dict(a=list(a), b=list(b), score_a=None, score_b=None)


def rotation(values):
    current = list(values)
    for _ in range(len(current)-1):
        yield list(zip(current[:len(current)//2], reversed(current[len(current)//2:])))
        current[1:] = current[-1:] + current[1:-1]


def americano(roster, rounds, ratings):
    partners, opponents = Counter(), Counter()
    for rd in rounds:
        for m in rd["matches"]:
            partners.update(pair(m[side]) for side in ("a", "b"))
            opponents.update(pair(t) for t in product(m["a"], m["b"]))
    def repetition(teams):
        return sum(partners[pair(t)] for t in teams)
    teams = min(rotation(sorted(roster)), key=repetition)
    if repetition(teams):
        # A manually entered round need not belong to our circle rotation.
        # Try another full matching of fresh partners before repeating anyone.
        budget = 18000
        def fresh(left):
            nonlocal budget
            budget -= 1
            if not left:
                return []
            if budget <= 0:
                return None
            p = min(left, key=lambda u: (sum(v != u and not partners[pair((u,v))]
                                             for v in left), u))
            for v in sorted(left - {p}):
                if not partners[pair((p,v))]:
                    tail = fresh(left - {p,v})
                    if tail is not None:
                        return [(p,v), *tail]
            return None
        teams = fresh(set(roster)) or teams
    out = []
    while teams:
        a = teams.pop(0)
        idx = min(range(len(teams)), key=lambda i: (
            sum(opponents[pair(t)] for t in product(a, teams[i])),
            abs(sum(ratings[p] for p in a) - sum(ratings[p] for p in teams[i])),
            teams[i]))
        out.append(match(a, teams.pop(idx)))
    return out


def fixed_pairs(rounds):
    first = rounds[0]["matches"]
    teams = [pair(m["a"]) for m in first] + [pair(m["b"]) for m in reversed(first)]
    seen = {encounter(m) for rd in rounds for m in rd["matches"]}
    for candidate in rotation(teams):
        matches = [match(a,b) for a,b in candidate]
        if not any(encounter(m) in seen for m in matches):
            return matches
    # Manual schedules can leave a valid round outside our circle rotation.
    def remaining(teams):
        if not teams:
            return []
        a = teams[0]
        for i,b in enumerate(teams[1:],1):
            m = match(a,b)
            if encounter(m) not in seen:
                rest = remaining(teams[1:i] + teams[i+1:])
                if rest is not None:
                    return [m,*rest]
        return None
    return remaining(teams)


def king_next(last):
    winners, losers = [], []
    for m in last:
        a_wins = m["score_a"] > m["score_b"]
        winners.append(m["a" if a_wins else "b"])
        losers.append(m["b" if a_wins else "a"])
    n = len(last)
    return [match(winners[0] if i == 0 else losers[i-1],
                  losers[-1] if i == n-1 else winners[i+1])
            for i in range(n)]


def king_rotating(rounds, ratings):
    if not rounds:
        ranked = sorted(ratings, key=lambda ref: (-ratings[ref], ref))
        return [match((a,d),(b,c)) for a,b,c,d in
                (ranked[i:i+4] for i in range(0,len(ranked),4))]
    history = Counter(pair(m[side]) for rd in rounds for m in rd["matches"] for side in ("a", "b"))
    out = []
    for m in king_next(rounds[-1]["matches"]):
        a,b = m["a"]
        c,d = m["b"]
        options = [((a,c),(b,d)), ((a,d),(b,c))]
        teams = min(options, key=lambda sides: (
            sum(history[pair(t)] for t in sides),
            abs(sum(ratings[x] for x in sides[0]) - sum(ratings[x] for x in sides[1])),
            sides))
        out.append(match(*teams))
    return out


def king_places(last):
    places = {}
    for i,m in enumerate(last):
        a_wins = m["score_a"] > m["score_b"]
        for j,side in enumerate(("a","b") if a_wins else ("b","a")):
            for ref in m[side]:
                places[ref] = 1 + 2*i + j
    return places
