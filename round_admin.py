"""Private organizer UI for recorded doubles rounds."""
import html
from format_rounds import KING_FORMATS, format_kind, minimum_rounds
import secrets
import re

from core import RuleError


def key(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def clean(name, limit=40):
    return " ".join(str(name).replace("@", "＠").split())[:limit]


class LiveRoundUI:
    @staticmethod
    def live_format(event):
        return format_kind(event) is not None

    @staticmethod
    def is_mexicano(event):
        return (event.get("format") or "").strip().casefold() in ("mexicano","мексикано")

    def mexicano_settings(self,eid):
        return self.s.get_setting(f"mexicano_settings:{eid}", {"courts":0,"points":0})

    def live_standings(self,uid,eid):
        self.admin(uid)
        d=self.s.live_rounds(eid)
        names=self.live_names(eid,d,include_history=True)
        stats={}
        for rd in d["rounds"]:
            for m in rd["matches"]:
                a,b=m["score_a"],m["score_b"]
                for side,x,y in (("a",a,b),("b",b,a)):
                    for ref in m[side]:
                        n=stats.setdefault(ref,[0,0,0,0])
                        n[0 if x>y else 1 if x<y else 2]+=1
                        n[3]+=x-y
        rows=[]
        for ref,place in sorted(d["places"].items(),key=lambda p:(p[1],names.get(p[0],""),p[0]))[:48]:
            w,l,t,diff=stats[ref]
            rows.append(f"{place}. {html.escape(names.get(ref,'Игрок'))} · {d['points'][ref]} очк. · {w}-{l}-{t} · {diff:+d}")
        kind = format_kind(self.s.event(eid))
        heading = ("Места по последнему раунду: победители верхнего корта первые.\n" if kind in KING_FORMATS else "")
        self.send(uid,f"<b>Текущая таблица T-{eid:05d}</b>\n{heading}Очки · победы-поражения-ничьи · разница\n"
                  + ("\n".join(rows) if rows else "Пока нет сыгранных раундов.")
                  + "\nЭто очки турнира, не изменение клубного рейтинга.",
                  key([[("К раундам",f"lr_hub:{eid}")]]))

    def live_names(self, eid, data, round_no=None, include_history=False):
        played = {ref for round_ in data["rounds"]
                  if include_history or round_["round_no"] == round_no
                  for match in round_["matches"] for ref in match["a"] + match["b"]}
        roster = {f"p:{r['user_id']}": clean(r["display"] or "Игрок")
                  for r in self.s.entries(eid)
                  if r["status"] == "confirmed" or f"p:{r['user_id']}" in played}
        for guest in data["guests"]:
            ref = str(guest["id"])
            roster[ref if ref.startswith("g:") else f"g:{ref}"] = clean(guest["name"]) + " (гость)"
        return roster

    def live_hub(self, uid, eid, note=""):
        self.admin(uid)
        e = self.s.event(eid)
        if e["status"] not in ("published", "closed", "completed"):
            raise RuleError("Раунды доступны только для опубликованного турнира.")
        state = self.s.live_rounds(eid)
        rows = state["rounds"]
        kind = format_kind(e)
        minimum = minimum_rounds(e)
        self.s.session(uid, clear=True)
        buttons = [[(f"Раунд {r['round_no']}", f"lr_open:{eid}:{r['round_no']}") for r in rows[i:i+4]]
                   for i in range(0, len(rows), 4)]
        if len(rows) < (1 if kind == "match" else 60):
            buttons.append([("Следующий раунд", f"lr_open:{eid}:{len(rows)+1}")])
        if rows:
            buttons.append([("Текущая таблица",f"lr_table:{eid}")])
        if kind in ("americano", "mexicano", "fixed", *KING_FORMATS) and e["status"] in ("published","closed"):
            buttons.append([("Корты и очки",f"lr_config:{eid}")])
        if len(rows) >= minimum:
            buttons.append([("Проверить и пересчитать" if state["finalized"] else "Проверить и завершить",
                             f"lr_finish:{eid}")])
        buttons.append([("К турниру", f"ae:{eid}")])
        phase = ("Есть правки, пока не учтённые в рейтинге." if state.get("dirty") else "Итоги уже учтены.") if state["finalized"] else "Рейтинг ещё не начислен."
        self.send(uid, f"<b>Раунды турнира T-{eid:05d}</b>\nСохранено: {len(rows)}. {phase}\n"
                       f"Нажмите номер раунда для просмотра или правки. Для завершения нужно раундов: {minimum}."
                       + ("\n\n" + html.escape(note) if note else ""), key(buttons))

    def live_open(self, uid, eid, round_no):
        data = self.s.live_rounds(eid)
        kind = format_kind(self.s.event(eid))
        if round_no not in range(1, min(len(data["rounds"])+2, 2 if kind == "match" else 61)):
            raise RuleError("Откройте существующий или следующий раунд.")
        existing = next((r["matches"] for r in data["rounds"] if r["round_no"] == round_no), [])
        self.pause_wizard(uid)
        self.live_render(uid, {"kind":"live_round", "eid":eid, "round_no":round_no, "matches":existing,
                               "is_new": not existing, "version":data["revision"], "mode":"round"})

    def live_render(self, uid, form):
        eid = form["eid"]
        data = self.s.live_rounds(eid)
        if form["version"] != data["revision"]:
            raise RuleError("Раунды изменились. Откройте их заново из карточки турнира.")
        roster = self.live_names(eid, data, form["round_no"])
        token = secrets.token_hex(4)
        form["token"] = token
        prefix = f"lr:{token}"
        mode = form["mode"]
        kind = format_kind(self.s.event(eid))
        text = f"<b>Турнир T-{eid:05d} · раунд {form['round_no']}</b>"
        rows = []
        if mode in ("round", "review"):
            if not form["matches"]:
                text += "\nНет записанных кортов."
            for i, match in enumerate(form["matches"]):
                sides = [" + ".join(html.escape(roster.get(ref, "Игрок вне состава")) for ref in match[side]) for side in ("a","b")]
                x, y = match["score_a"], match["score_b"]
                a, b = chr(65+2*i), chr(66+2*i)
                score=f"{x}:{y}" if x is not None and y is not None else "счёт не введён"
                text += f"\nКорт {i+1}. {a}: {sides[0]} / {b}: {sides[1]} · {score}"
                if mode == "round":
                    rows.append([(f"Корт {i+1}: счёт", f"{prefix}:score:{i}"),
                                 ("Состав", f"{prefix}:team:{i}"), ("Убрать", f"{prefix}:drop:{i}")])
            if mode == "review":
                text += "\n\nСохранится только этот раунд. Рейтинг изменится после отдельного подтверждения итогов."
                rows.append([("Подтвердить раунд", f"{prefix}:save"), ("Назад", f"{prefix}:back")])
                if form["is_new"] and form["round_no"] < 5 and kind != "match":
                    rows.append([("Сохранить и дальше", f"{prefix}:save_next")])
            else:
                if len(form["matches"]) < (1 if kind == "match" else 6):
                    rows.append([("Добавить корт", f"{prefix}:team:{len(form['matches'])}")])
                rows.append([("Вставить раунд", f"{prefix}:paste"), ("ИГРОК · добавить гостя", f"{prefix}:guest")])
                if form["is_new"] and not form["matches"]:
                    if kind in ("mexicano", "americano", "king") or (kind in ("fixed", "king_fixed") and data["rounds"]):
                        rows.insert(0,[("Предложить пары",f"{prefix}:mexicano")])
                    elif kind in ("fixed", "king_fixed"):
                        text += "\nПервый раунд: назначьте пары вручную. Они сохранятся на весь турнир."
                if form["matches"] and all(m["score_a"] is not None for m in form["matches"]):
                    rows.append([("Проверить раунд", f"{prefix}:review")])
                if form.get("auto_roster") and not any(m["score_a"] is not None for m in form["matches"]):
                    rows.append([("Распределить вручную",f"{prefix}:manual")])
        elif mode == "team":
            selected = form["selected"]
            index = form["court"]
            team = chr(65+2*index+(len(selected)//2))
            used = {ref for i,m in enumerate(form["matches"]) if i != index for ref in m["a"]+m["b"]}
            allowed = set(form.get("auto_roster") or roster)
            choices = [(ref, name) for ref,name in roster.items()
                       if ref in allowed and ref not in selected and ref not in used]
            page = max(0, min(form.get("page",0), max(0,(len(choices)-1)//8)))
            text += f"\n<i>Корт {index+1}, команда {team}: выберите игрока {len(selected)%2+1}/2.</i>"
            if selected:
                text += "\nВыбраны: " + ", ".join(html.escape(roster[ref]) for ref in selected)
            rows.extend([[(name, f"{prefix}:pick:{ref}")] for ref,name in choices[page*8:(page+1)*8]])
            nav = []
            if page:
                nav.append(("←", f"{prefix}:page:{page-1}"))
            if 8*(page+1)<len(choices):
                nav.append(("→", f"{prefix}:page:{page+1}"))
            if nav:
                rows.append(nav)
            rows.append([("ИГРОК · добавить гостя", f"{prefix}:guest"),
                         ("Начать выбор заново", f"{prefix}:team:{index}")])
        elif mode == "config":
            saved=self.mexicano_settings(eid)
            text = (f"<b>Корты и очки · T-{eid:05d}</b>\n"
                    f"Сейчас: корты {saved['courts'] or 'авто'}, очки {saved['points'] or 'без лимита'}.\n"
                    "Введите два числа: например <code>3 21</code> для трёх кортов и 21 очка в сумме. "
                    "<code>0 0</code> — авто по составу, без лимита очков. "
                    "Настройка действует только на новые предложенные раунды.")
        elif mode == "score":
            text += f"\nВведите счёт корта {form['court']+1}: например 14:10. Слева первая команда."
            if kind == "match":
                text = f"<b>Турнир T-{eid:05d} · матч</b>\nВведите итог по сетам, например 2:1. Слева первая команда."
            if kind in KING_FORMATS:
                text += " Можно ввести счёт или 1:0 / 0:1, если записываете только победителя."
            if form.get("point_limit"):
                text += f" Сумма очков должна быть {form['point_limit']}."
        elif mode == "guest":
            text += "\nВведите имя и числовой рейтинг гостя: <code>Анна | 3.50</code>. Гость появится во всех раундах этого турнира."
        elif mode == "paste":
            numbered = list(roster)
            form["numbered"] = numbered
            roster_lines = [f"{i}. {html.escape(roster[ref])}"
                            for i,ref in enumerate(numbered,1)]
            text += ("\nВставьте один фактически сыгранный корт на строку: <code>1 2 3 4 14 10</code>. "
                     "Первые два номера — одна команда, вторые два — другая; затем счёт. "
                     "Номера берите из списка ниже. Вставка заменяет состав этого раунда только после подтверждения."
                     "\n\n" + "\n".join(roster_lines[:48]))
            if len(roster_lines) > 48:
                text += "\n… для остальных игроков используйте выбор на корте."
        if mode not in ("round", "review", "config"):
            rows.append([("Назад к раунду", f"{prefix}:back")])
        rows.append([("Выйти без сохранения раунда", f"{prefix}:exit")])
        self.s.session(uid, form)
        self.send(uid, text, key(rows))

    def live_finish_prompt(self, uid, eid):
        state = self.s.live_rounds(eid)
        minimum = minimum_rounds(self.s.event(eid))
        if len(state["rounds"]) < minimum:
            raise RuleError(f"Для завершения нужно сыгранных раундов: минимум {minimum}.")
        roster = self.live_names(eid, state, include_history=True)
        standings = sorted(state["places"].items(), key=lambda item:(item[1],item[0]))
        lines = [f"{place}. {html.escape(roster.get(ref, 'Игрок'))} — {state['points'][ref]} очк., игр: {state.get('games', {}).get(ref, '—')}"
                 for ref,place in standings[:48]]
        if len(standings) > 48:
            lines.append("… остальные игроки также будут учтены.")
        self.send(uid, f"<b>Предпросмотр итогов T-{eid:05d}</b>\nСохранённых раундов: {len(state['rounds'])}.\n"
                       "После подтверждения рейтинг будет вычислен по фактически сыгранным кортам. "
                       "Повторное подтверждение не начислит рейтинг второй раз.\n\n" + "\n".join(lines),
                  key([[("Подтвердить итоги", f"lr_final:{eid}:{state['revision']}")],
                       [("Вернуться к раундам", f"lr_hub:{eid}")]]))

    def live_callback(self, uid, parts):
        self.admin(uid)
        action = parts[0]
        if action != "lr":
            eid = int(parts[1])
            if action == "lr_hub":
                return self.live_hub(uid,eid)
            if action == "lr_open":
                return self.live_open(uid,eid,int(parts[2]))
            if action == "lr_table":
                return self.live_standings(uid,eid)
            if action == "lr_config":
                event=self.s.event(eid)
                if format_kind(event) not in ("americano","mexicano","fixed",*KING_FORMATS) or event["status"] not in ("published","closed"):
                    raise RuleError("Настройка доступна только в активном турнире с автораспределением.")
                self.pause_wizard(uid)
                d=self.s.live_rounds(eid)
                return self.live_render(uid,dict(kind="live_round",eid=eid,round_no=len(d["rounds"])+1,
                                        matches=[],is_new=True,version=d["revision"],mode="config"))
            if action == "lr_finish":
                return self.live_finish_prompt(uid,eid)
            if action == "lr_final":
                self.s.live_finalize(uid,eid,int(parts[2]))
                return self.live_hub(uid,eid,"Итоги сохранены; рейтинг пересчитан.")
        form = self.s.session(uid)
        if not form or form.get("kind") != "live_round" or form.get("token") != parts[1]:
            raise RuleError("Форма раунда устарела. Используйте последнее сообщение.")
        a, eid = parts[2], form["eid"]
        mode = form["mode"]
        if a == "exit":
            return self.live_hub(uid,eid)
        if a in ("save", "save_next") and mode == "review":
            if any(m["score_a"] is None for m in form["matches"]):
                raise RuleError("Сначала введите результаты всех предложенных кортов.")
            self.s.live_save_round(uid,eid,form["round_no"],form["matches"],form["version"],
                                   auto_roster=form.get("auto_roster"))
            if a == "save_next" and form["is_new"] and form["round_no"] < 5 and format_kind(self.s.event(eid)) != "match":
                return self.live_open(uid,eid,form["round_no"]+1)
            return self.live_hub(uid,eid,f"Раунд {form['round_no']} сохранён.")
        if a == "mexicano" and mode == "round" and form["is_new"] and not form["matches"]:
            cfg=self.mexicano_settings(eid)
            if self.is_mexicano(self.s.event(eid)):
                form["matches"]=self.s.live_mexicano_proposal(eid,form["version"],cfg["courts"])
            else:
                form["matches"]=self.s.live_format_proposal(eid,form["version"],cfg["courts"])
            form["auto_roster"]=[ref for m in form["matches"] for ref in m["a"]+m["b"]]
            form["point_limit"]=cfg["points"] if format_kind(self.s.event(eid)) not in KING_FORMATS else 0
        elif a == "manual" and mode == "round" and form.get("auto_roster") and not any(
                m["score_a"] is not None for m in form["matches"]):
            form["matches"]=[]
            form.pop("auto_roster",None)
            form.pop("point_limit",None)
        elif a in ("score","team","drop"):
            if a == "drop" and form.get("auto_roster"):
                raise RuleError("Чтобы убрать корт, выйдите без сохранения и откройте ручной ввод.")
            i = int(parts[3])
            if not 0 <= i <= len(form["matches"]) or (i == len(form["matches"]) and (a != "team" or i >= 6)):
                raise RuleError("Корт не найден.")
            form["court"] = i
            if a == "drop":
                del form["matches"][i]
            elif a == "score":
                match = form["matches"][i]
                form.update(mode="score", selected=match["a"]+match["b"])
            else:
                form.update(mode="team",selected=[],page=0)
        elif a == "pick" and mode == "team":
            ref = ":".join(parts[3:])
            data = self.s.live_rounds(eid)
            if (form.get("auto_roster") and ref not in form["auto_roster"]) or (
                    ref not in self.live_names(eid,data,form["round_no"])) or ref in form["selected"] or any(
                    ref in m["a"]+m["b"] for i,m in enumerate(form["matches"]) if i!=form["court"]):
                raise RuleError("Этот игрок недоступен для выбора.")
            form["selected"].append(ref)
            form["page"] = 0
            if len(form["selected"]) == 4:
                form["mode"] = "score"
        elif a == "page" and mode == "team":
            form["page"] = int(parts[3])
        elif a == "guest" and mode in ("team","round"):
            form.update(mode="guest", return_mode=mode)
        elif a in ("paste","review") and mode == "round":
            if a=="review" and any(m["score_a"] is None for m in form["matches"]):
                raise RuleError("Сначала введите результаты всех предложенных кортов.")
            form["mode"] = a
        elif a == "back":
            form["mode"] = "round"
        else:
            raise RuleError("Кнопка не относится к этому шагу.")
        self.live_render(uid,form)

    def live_message(self, uid, form, text):
        self.admin(uid)
        eid, mode = form["eid"], form["mode"]
        data = self.s.live_rounds(eid)
        if form["version"] != data["revision"]:
            raise RuleError("Раунды изменились. Откройте форму заново.")
        roster = self.live_names(eid,data,form["round_no"])
        if mode == "config":
            values=re.fullmatch(r"([0-6])\s+([0-9]{1,3})",text.strip())
            if not values:
                raise RuleError("Введите число кортов от 0 до 6 и лимит очков, например 3 21.")
            courts,points=map(int,values.groups())
            if format_kind(self.s.event(eid)) in KING_FORMATS and points:
                raise RuleError("Для Короля корта лимит очков здесь не нужен. Введите число кортов и 0.")
            self.s.setting(f"mexicano_settings:{eid}", {"courts":courts,"points":points})
            return self.live_hub(uid,eid,"Настройки следующих раундов сохранены.")
        elif mode == "guest":
            name, delimiter, rating = text.partition("|")
            try:
                number = float(rating.strip().replace(",", "."))
            except ValueError:
                raise RuleError("Введите имя | рейтинг. Пример: Анна | 3.50.") from None
            if not delimiter or not name.strip() or not 0 <= number <= 7:
                raise RuleError("Введите имя и рейтинг от 0 до 7.")
            self.s.live_guest(uid,eid,name.strip(),number,form["version"])
            form["version"] = self.s.live_rounds(eid)["revision"]
            form["mode"] = form.pop("return_mode")
        elif mode == "score":
            parsed = re.fullmatch(r"([0-9]{1,3})(?:\s*[:–-]\s*|\s+)([0-9]{1,3})", text.strip())
            if not parsed:
                raise RuleError("Введите счёт, например 14:10.")
            match = self.live_match(form["selected"], parsed.groups())
            self.live_check_points(form,match)
            index = form["court"]
            form["matches"][index:index+1] = [match]
            form["mode"] = "round"
        elif mode == "paste":
            matches, seen = [], set()
            for line in text.splitlines():
                if not line.strip():
                    continue
                cells = line.split()
                if len(cells) != 6:
                    raise RuleError("Ожидается шесть значений на корт: 1 2 3 4 14 10.")
                refs = [form["numbered"][int(v)-1] if v.isdecimal() and 1<=int(v)<=len(form["numbered"])
                        else "" for v in cells[:4]]
                if any(ref not in roster or ref in seen for ref in refs):
                    raise RuleError("Проверьте номера: игрока нельзя записать дважды в один раунд.")
                match = self.live_match(refs,cells[4:])
                if len(set(refs) | seen) != len(seen)+4:
                    raise RuleError("Игрока нельзя указать дважды.")
                self.live_check_points(form,match)
                matches.append(match)
                seen.update(refs)
            if not 1 <= len(matches) <= 6:
                raise RuleError("Укажите от 1 до 6 кортов.")
            if form.get("auto_roster") and set(form["auto_roster"]) != seen:
                raise RuleError("Состав не совпадает с предложенным. Начните новый раунд вручную, чтобы изменить число игроков.")
            form.update(mode="review",matches=matches)
        else:
            raise RuleError("Выберите действие кнопкой.")
        self.live_render(uid,form)

    @staticmethod
    def live_check_points(form,match):
        limit=form.get("point_limit")
        if limit and match["score_a"]+match["score_b"]!=limit:
            raise RuleError(f"Сумма очков должна быть {limit}. Проверьте счёт.")

    @staticmethod
    def live_match(refs, values):
        if len(set(refs)) != 4 or not all(v.isascii() and v.isdecimal() and len(v)<=3 for v in values):
            raise RuleError("Нужны четыре разных игрока и два целых неотрицательных очка.")
        x,y = map(int,values)
        if x+y == 0:
            raise RuleError("Счёт 0:0 не подтверждает сыгранный корт.")
        return {"a":refs[:2],"b":refs[2:],"score_a":x,"score_b":y}
