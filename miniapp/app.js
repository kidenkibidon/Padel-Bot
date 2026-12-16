(() => {
  "use strict";
  const t = {
    ru: {heads:"Матч-центр",sub:"Турниры, игроки и клубный рейтинг.",events:"Турниры",players:"Игроки",calendar:"Календарь",eventSearch:"Поиск по названию или коду",format:"Формат",allFormats:"Все форматы",allLevels:"Все",search:"Поиск по имени или коду",level:"Уровень",rank:"Место",name:"Игрок",rating:"Рейтинг",verified:"Уровень подтверждён",emptyEvents:"Нет турниров по этому фильтру.",emptyPlayers:"Нет игроков по этому фильтру.",loading:"Подключаемся к боту…",noTelegram:"Открой Mini App в Telegram",noTelegramBody:"Для просмотра клубных данных открой приложение из бота Padel Escape.",unauthorized:"Не удалось проверить доступ",unauthorizedBody:"Закрой приложение и открой его заново из бота. Если ошибка повторится, проверь, что ты в группе Padel Escape.",problem:"Не удалось загрузить данные",problemBody:"Сервер может ещё запускаться. Попробуй снова через несколько секунд.",retry:"Повторить",eventStatuses:{published:"Запись открыта",closed:"Запись закрыта",complete:"Завершён",completed:"Завершён",finished:"Завершён"},locale:"ru-RU"},
    en: {heads:"Match center",sub:"Tournaments, players and club rankings.",events:"Tournaments",players:"Players",calendar:"Calendar",eventSearch:"Search by title or code",format:"Format",allFormats:"All formats",allLevels:"All",search:"Search by name or code",level:"Level",rank:"Place",name:"Player",rating:"Rating",verified:"Level verified",emptyEvents:"No tournaments match this filter.",emptyPlayers:"No players match this filter.",loading:"Connecting to the bot…",noTelegram:"Open the Mini App in Telegram",noTelegramBody:"Launch it from the Padel Escape bot to see club data.",unauthorized:"Access could not be verified",unauthorizedBody:"Close the app and open it from the bot. If the problem persists, check your Padel Escape group membership.",problem:"Could not load data",problemBody:"The server may still be starting. Try again in a few seconds.",retry:"Retry",eventStatuses:{published:"Registration open",closed:"Registration closed",complete:"Completed",completed:"Completed",finished:"Completed"},locale:"en-GB"},
  };
  const formatNames = new Map([
    ["Тренировка","Training"],["Матчи","Matches"],["Парные","Fixed pairs"],
    ["Король корта","King of the Court"],["Король корта · фикс-пары","King of the Court · fixed pairs"],
  ]);
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = id => document.getElementById(id);
  const literal = (node, value) => { node.textContent = value; return node; };
  const create = (tag, klass, value) => {
    const el = document.createElement(tag);
    if (klass) el.className = klass;
    if (value !== undefined) literal(el, value);
    return el;
  };
  const asList = value => Array.isArray(value) ? value.filter(x => x && typeof x === "object") : [];
  const clean = value => typeof value === "string" ? value.trim() : "";
  const norm = value => clean(value).normalize("NFKC").toLowerCase().replace(/ё/g,"е").replace(/@/g," ");
  let language = tg && clean(tg.initDataUnsafe?.user?.language_code).startsWith("en") ? "en" : "ru";
  let data = null;
  let busy = false;
  let selectedTab = "events";
  let selectedDate = "";
  let calendarMonth = "";
  let clubRefreshBusy = false;
  const copy = () => t[language];
  const displayFormat = value => language === "en" ? (formatNames.get(value) || value) : value;
  const displayDate = value => {
    if (typeof value !== "number" || !Number.isFinite(value) || Math.abs(value)>8.64e12) return "";
    const date = new Date(value * 1000);
    if (Number.isNaN(date.getTime())) return "";
    return new Intl.DateTimeFormat(copy().locale,{dateStyle:"medium",timeStyle:"short",timeZone:"Asia/Dubai"}).format(date) + " · GST";
  };
  const putOptions = (select, values, first, label = String) => {
    const initial = create("option", "", first);
    initial.value = "";
    const options = values.filter(Boolean).map(value => { const option = create("option","",label(value));option.value=value;return option; });
    select.replaceChildren(initial,...options);
  };
  function applyLanguage() {
    document.documentElement.lang = language;
    const calendarCopy = calendarWords[language];
    $("calendar-prev").setAttribute("aria-label",calendarCopy.prev);
    $("calendar-next").setAttribute("aria-label",calendarCopy.next);
    const ids = {headline:"heads",subtitle:"sub","show-events":"events","show-players":"players","show-calendar":"calendar","calendar-title":"calendar","event-search-label":"eventSearch","events-title":"events","players-title":"players","format-label":"format","search-label":"search","level-label":"level","rank-title":"rank","name-title":"name","rating-title":"rating",retry:"retry"};
    for (const [id,key] of Object.entries(ids)) literal($(id),copy()[key]);
    $("sections").setAttribute("aria-label",language === "ru" ? "Разделы" : "Sections");
  }
  function showTab(selected) {
    if (selected!==selectedTab) closeScores();
    selectedTab = selected;
    for (const id of ["events","players","calendar"]) {
      $(id).hidden = id !== selected;
      $("show-"+id).setAttribute("aria-pressed",String(id === selected));
    }
    if (selected === "calendar" && data) {
      renderCalendar();
    }
    if (selected === "calendar" || selected === "players") void refreshClubViews();
  }
  const terms = value => norm(value).split(/\s+/).filter(Boolean);
  const codeDigits = value => clean(value).replace(/[^a-z0-9]/gi,"").toLowerCase();
  const matchesSearch = (field, code, searchTerms) => searchTerms.every(term =>
    norm(field).includes(term) || (codeDigits(term) && codeDigits(code).includes(codeDigits(term))));
  function makeEventCard(event, inCalendar=false) {
    const card = create("li",inCalendar ? "event calendar-event" : "event");
    const format = clean(event.format);
    const phase = phaseOf(event);
    if (format) card.append(create("span","tag",displayFormat(format)));
    if (clean(event.code)) card.append(create("code","reference",event.code));
    card.append(create("h3","",clean(event.title) || displayFormat(format) || copy().events));
    const meta = [displayDate(event.start),clean(event.location)].filter(Boolean);
    if (meta.length) card.append(create("p","",meta.join(" · ")));
    if (inCalendar || phase==="live" || phase==="pending") {
      card.append(create("span","phase-pill phase-"+phase,calendarWords[language][phase]));
    } else {
      const status = copy().eventStatuses[clean(event.status)];
      if (typeof status === "string") card.append(create("p","state",status));
    }
    if (inCalendar && event.played === true) {
      card.classList.add("played");
      card.append(create("p","played-label",calendarWords[language].played));
    }
    if (event.scoreboard===true && Number.isSafeInteger(event.id) && event.id>0) scorePicker(event,card);
    return card;
  }
  function renderEvents() {
    if (selectedTab==="events") closeScores();
    const selection = $("format").value;
    const searchTerms = terms($("event-search").value);
    const events = asList(data.tournaments).filter(event =>
      (!selection || clean(event.format) === selection) &&
      matchesSearch([event.title,event.location,event.format].map(clean).join(" "),event.code,searchTerms));
    $("event-list").replaceChildren(...events.map(event=>makeEventCard(event)));
    literal($("event-count"),String(events.length));
    literal($("events-empty"),copy().emptyEvents).hidden = events.length !== 0;
  }
  const calendarWords = {
    ru:{scheduled:"Запланирован",live:"Идёт сейчас",completed:"Завершён",pending:"Ждём итоги",played:"Ты играл(а)",today:"Сегодня",prev:"Предыдущий месяц",next:"Следующий месяц",none:"На этот день турниров нет.",week:["Пн","Вт","Ср","Чт","Пт","Сб","Вс"]},
    en:{scheduled:"Scheduled",live:"In progress",completed:"Completed",pending:"Awaiting results",played:"You played",today:"Today",prev:"Previous month",next:"Next month",none:"No tournaments on this day.",week:["Mon","Tue","Wed","Thu","Fri","Sat","Sun"]}
  };
  const phaseOf = event => ["scheduled","live","completed","pending"].includes(clean(event.phase)) ?
    event.phase : event.status==="completed" ? "completed" : "scheduled";
  const dateKey = new Intl.DateTimeFormat("en-CA",{timeZone:"Asia/Dubai",year:"numeric",month:"2-digit",day:"2-digit"});
  function dubaiDay(date) {
    if (Number.isNaN(date.getTime())) return "";
    const parts = Object.fromEntries(dateKey.formatToParts(date).map(x=>[x.type,x.value]));
    return [parts.year.padStart(4,"0"),parts.month,parts.day].join("-");
  }
  const dateFormat = opts => new Intl.DateTimeFormat(copy().locale,{...opts,timeZone:"Asia/Dubai"});
  const isoDate = key => new Date(key+"T00:00:00+04:00");
  function calendarSelect(key) {
    if (key===selectedDate) return;
    closeScores();
    selectedDate=key;
    renderCalendar(true);
  }
  function shiftCalendar(offset) {
    if (!calendarMonth) return;
    const [year,month]=calendarMonth.split("-").map(Number);
    const next=new Date(Date.UTC(year,month-1+offset,1,12));
    const candidate=dubaiDay(next);
    if (next.getUTCFullYear()<2000 || next.getUTCFullYear()>2100) return;
    closeScores();
    calendarMonth=candidate.slice(0,7);
    selectedDate=candidate;
    renderCalendar();
  }
  function renderCalendar(restoreFocus=false) {
    if (!data) return;
    const words=calendarWords[language];
    const today=dubaiDay(new Date());
    if (!calendarMonth) {
      calendarMonth=today.slice(0,7);
      selectedDate=today;
    }
    const [year,month]=calendarMonth.split("-").map(Number);
    const first=new Date(Date.UTC(year,month-1,1,12));
    const count=new Date(Date.UTC(year,month,0,12)).getUTCDate();
    const offset=(first.getUTCDay()+6)%7;
    const byDay=new Map();
    for (const event of asList(data.tournaments)) {
      if (!Number.isFinite(event.start) || event.start<=0 || Math.abs(event.start)>8.64e12) continue;
      const key=dubaiDay(new Date(event.start*1000));
      if (key.slice(0,7)!==calendarMonth) continue;
      if (!byDay.has(key)) byDay.set(key,[]);
      byDay.get(key).push(event);
    }
    const monthName = dateFormat({month:"long",year:"numeric"}).format(first);
    literal($("calendar-month"),monthName);
    const phases=["scheduled","live","completed","pending"];
    const dayFmt=dateFormat({dateStyle:"long"});
    const cells=words.week.map(day=>create("span","calendar-weekday",day));
    for (let i=0;i<offset;i++) cells.push(create("span","calendar-pad"));
    for (let day=1;day<=count;day++) {
      const key=calendarMonth+"-"+String(day).padStart(2,"0");
      const rows=byDay.get(key)||[];
      const labels=phases.filter(p=>rows.some(e=>phaseOf(e)===p));
      const played=rows.some(e=>e.played===true);
      const tile=create("button","calendar-tile"+(played?" played":""));
      tile.type="button";
      tile.dataset.day=key;
      tile.setAttribute("aria-pressed",String(key===selectedDate));
      if (key===today) tile.setAttribute("aria-current","date");
      tile.setAttribute("aria-label",[dayFmt.format(isoDate(key)),key===today?words.today:"",...labels.map(p=>words[p]),played?words.played:""].filter(Boolean).join(" · "));
      tile.addEventListener("click",()=>calendarSelect(key));
      tile.append(create("span","calendar-number",String(day)));
      const dots=create("span","calendar-dots");
      dots.setAttribute("aria-hidden","true");
      for (const p of labels) dots.append(create("span","calendar-dot phase-"+p));
      tile.append(dots);
      cells.push(tile);
    }
    $("calendar-grid").replaceChildren(...cells);
    const selected=byDay.get(selectedDate)||[];
    const dayTitle=$("calendar-day");
    dayTitle.replaceChildren(create("span","",dayFmt.format(isoDate(selectedDate))));
    if (selectedDate===today) dayTitle.append(create("span","calendar-today",words.today));
    $("calendar-list").replaceChildren(...selected.map(event=>makeEventCard(event,true)));
    literal($("calendar-empty"),words.none).hidden=selected.length>0;
    const legend=phases.map(p=>{
      const item=create("li");
      item.append(create("span","calendar-dot phase-"+p),create("span","",words[p]));
      return item;
    });
    const outline=create("li");
    outline.append(create("span","calendar-outline"),create("span","",words.played));
    $("calendar-legend").replaceChildren(...legend,outline);
    if (restoreFocus) {
      const active=cells.find(x=>x.dataset?.day===selectedDate);
      if (active) active.focus();
    }
  }
  async function refreshClubViews() {
    if (!data || !tg?.initData || opened || document.hidden || !["calendar","players"].includes(selectedTab) || clubRefreshBusy) return;
    clubRefreshBusy=true;
    const controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),20000);
    try {
      const response=await fetch("/miniapp/api/bootstrap",{
        method:"GET",headers:{Authorization:"tma "+tg.initData,Accept:"application/json"},
        cache:"no-store",credentials:"omit",redirect:"error",signal:controller.signal
      });
      if (!response.ok) return;
      const value=await response.json();
      if (opened || !["calendar","players"].includes(selectedTab)) return;
      if (Array.isArray(value.players) && JSON.stringify(data.players)!==JSON.stringify(value.players)) {
        data.players=value.players;
        const level=$("level").value;
        putOptions($("level"),[...new Set(asList(value.players).map(x=>clean(x.level)))].sort((a,b)=>a.localeCompare(b)),copy().allLevels);
        if (asList(value.players).some(row=>row.level===level)) $("level").value=level;
        renderPlayers();
      }
      if (Array.isArray(value.tournaments) && JSON.stringify(data.tournaments)!==JSON.stringify(value.tournaments)) {
        data.tournaments=value.tournaments;
        renderCalendar();
        renderEvents();
      }
    } catch {
      // Keep the last verified view available during a transient connection failure.
    } finally {
      clearTimeout(timer);
      clubRefreshBusy=false;
    }
  }
  const scoreWords = {
    ru: {open:"Счёт и раунды",close:"Свернуть счёт",loading:"Загрузка счёта…",none:"Счёт пока не внесён.",standings:"Текущая таблица",round:"Раунд",court:"Корт",refresh:"Обновить",next:"Следующий раунд",edit:"Исправить",shuffle:"Перемешать",add:"Добавить корт",remove:"Убрать корт",cancel:"Отмена",save:"Сохранить счёт",saved:"Счёт сохранён.",final:"Завершить и начислить рейтинг",recalc:"Пересчитать рейтинг",finalCheck:"Подтвердить результаты и пересчитать рейтинг?",finalized:"Результаты учтены в рейтинге.",dirty:"Счёт исправлен. Чтобы обновить рейтинг, подтверди результаты ещё раз.",scoreA:"Счёт команды А",scoreB:"Счёт команды Б",teamA:"Команда А",teamB:"Команда Б",choose:"Игрок",confirmed:"Подтверждено",bench:"Вне кортов в этом раунде",notEnough:"Для авто нужно по 4 игрока на корт. Можно подождать записи или заполнить состав вручную.",fixedHint:"Пары остаются прежними там, где этого требуют правила формата.",discard:"Заменить состав и сбросить введённый счёт в форме? Сохранённый раунд не изменится, пока не нажмёшь «Сохранить».",change:"Состав или раунды уже изменились. Обнови счёт и открой раунд заново.",invalid:"Проверь состав и счёт: 4 разных игрока на корт, никто не играет на двух кортах.",failure:"Не удалось обновить счёт. Попробуй ещё раз.",scoreTotal:"Нужна сумма очков",unchanged:"Другая раскладка недоступна без изменения правил формата."},
    en: {open:"Scores and rounds",close:"Close scoreboard",loading:"Loading scores…",none:"No scores have been saved yet.",standings:"Current standings",round:"Round",court:"Court",refresh:"Refresh",next:"Next round",edit:"Edit",shuffle:"Reshuffle",add:"Add court",remove:"Remove court",cancel:"Cancel",save:"Save scores",saved:"Scores saved.",final:"Finalize and update ratings",recalc:"Recalculate ratings",finalCheck:"Confirm the results and recalculate ratings?",finalized:"Results are included in the ratings.",dirty:"Scores were edited. Confirm the results again to update the ratings.",scoreA:"Team A score",scoreB:"Team B score",teamA:"Team A",teamB:"Team B",choose:"Player",confirmed:"Confirmed",bench:"Not on court this round",notEnough:"An automatic draw needs four players per court. Wait for more registrations or choose the teams manually.",fixedHint:"Teams stay fixed where the format requires it.",discard:"Replace the draft teams and clear all scores in this form? The saved round won't change until you press Save.",change:"The roster or rounds have changed. Refresh and reopen the round.",invalid:"Check teams and scores: four unique players per court, with no player on two courts.",failure:"Could not update the score. Please try again.",scoreTotal:"Required total points",unchanged:"No different draw is available without changing the format rules."}
  };
  const scores = () => scoreWords[language];
  const organizerWords = {
    ru: {
      start:"Начать турнир",end:"Завершить турнир",startAsk:"Начать турнир и закрыть регистрацию?",
      endAsk:"Завершить игру? Начисление рейтинга подтверждается отдельно.",
      started:"Турнир начался.",ended:"Турнир завершён.",
      roster:"Состав и замены",back:"Назад к счёту",title:"Состав турнира",
      current:"Участники",held:"Место удерживается",out:"Кого заменить",none:"В составе пока нет игроков.",
      paymentHelp:"Отметьте отдельную оплату нового игрока в Telegram. Если его ещё нет в списке, откройте «Заменить игрока» в боте и введите код нового игрока.",
      choose:"Выберите игрока",search:"Имя, ник, @username или код",results:"Кандидаты на замену",
      noResults:"Подходящих игроков нет.",type:"Введите имя или код, чтобы найти игрока.",
      selectFirst:"Сначала выберите, кто выходит из состава.",selected:"На замену",
      preview:"Проверить замену",apply:"Подтвердить замену",change:"Изменить выбор",
      outgoing:"Вместо",incoming:"Входит",replaced:"Состав обновлён.",
      stale:"Состав изменился. Снова выберите игроков и подтвердите замену.",
      failed:"Не удалось обновить состав. Попробуйте ещё раз."
    },
    en: {
      start:"Start tournament",end:"End tournament",startAsk:"Start the tournament and close registration?",
      endAsk:"End play? Rating updates are confirmed separately.",
      started:"Tournament started.",ended:"Tournament ended.",
      roster:"Roster & substitutions",back:"Back to scores",title:"Tournament roster",
      current:"Participants",held:"Spot held",out:"Player to replace",none:"No confirmed players yet.",
      paymentHelp:"Confirm the replacement player’s own payment in Telegram. If they are not listed, open Replace player in the bot and enter their player code.",
      choose:"Select a player",search:"Name, nickname, @username or code",results:"Available replacements",
      noResults:"No matching players.",type:"Enter a name or a code to find a player.",
      selectFirst:"Select the outgoing player first.",selected:"Replacement",
      preview:"Review substitution",apply:"Confirm substitution",change:"Edit selection",
      outgoing:"Outgoing",incoming:"Incoming",replaced:"Roster updated.",
      stale:"The roster changed. Select the players and confirm again.",
      failed:"Could not update the roster. Try again."
    }
  };
  const organizer = () => organizerWords[language];
  const makeButton = (label, fn, klass="score-button") => {
    const b = create("button",klass,label);
    b.type="button";
    b.addEventListener("click",fn);
    return b;
  };
  let opened = null;
  function closeScores() {
    if (!opened) return;
    clearInterval(opened.timer);
    if (opened.org) {
      clearTimeout(opened.org.searchTimer);
      if (opened.org.request) opened.org.request.abort();
    }
    opened.panel.hidden = true;
    opened.button.textContent = scores().open;
    opened.button.setAttribute("aria-expanded","false");
    opened = null;
  }
  async function scoreFetch(id, body) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(),25000);
    try {
      const headers = {Authorization:"tma "+clean(tg?.initData),Accept:"application/json"};
      if (body) headers["Content-Type"] = "application/json";
      const r = await fetch("/miniapp/api/tournaments/"+id+"/scores", {
        method:body?"POST":"GET",body:body?JSON.stringify(body):undefined,headers,
        cache:"no-store",credentials:"omit",redirect:"error",signal:ctrl.signal
      });
      const result=await r.json();
      if (!r.ok) throw result;
      return result;
    } finally {
      clearTimeout(timer);
    }
  }
  function scoreFailure(err) {
    if (err?.error==="rounds_changed" || err?.error==="roster_changed") return scores().change;
    if (err?.error==="invalid_round" || err?.error==="invalid_score") return scores().invalid;
    if (err?.error==="invalid_score_total") return scores().scoreTotal;
    return clean(err?.message) || scores().failure;
  }
  async function refreshScores(state, quiet=false) {
    if (state.busy || opened!==state || state.form || state.org) return;
    state.busy=true;
    if (!quiet) literal(state.notice,scores().loading);
    try {
      const value = await scoreFetch(state.id);
      if (opened!==state) return;
      const signature=JSON.stringify(value);
      if (state.signature!==signature || !quiet) {
        state.board=value;
        state.signature=signature;
        updateScorePhase(state,value.phase);
        renderScoreBoard(state);
      }
      if (!quiet) literal(state.notice,"");
    } catch (err) {
      if (opened===state && !quiet) literal(state.notice,scoreFailure(err));
    } finally {
      state.busy=false;
    }
  }
  function scorePicker(event,card) {
    const panel=create("section","score-panel");
    panel.id="score-"+event.id+(card.className.includes("calendar-event")?"-calendar":"");
    panel.hidden=true;
    const button = makeButton(scores().open,()=>{
      if (opened?.id===event.id) {
        closeScores();
        if (selectedTab==="calendar") renderCalendar();
        return;
      }
      closeScores();
      const notice=create("p","score-notice",scores().loading);
      notice.setAttribute("role","status");
      const content=create("div","score-content");
      panel.replaceChildren(notice,content);
      panel.hidden=false;
      button.textContent=scores().close;
      button.setAttribute("aria-expanded","true");
      const state={id:event.id,card,panel,button,notice,content};
      opened=state;
      state.timer=setInterval(()=>{ if(!document.hidden) void refreshScores(state,true); },20000+Math.floor(Math.random()*8000));
      void refreshScores(state);
    });
    button.setAttribute("aria-controls",panel.id);
    button.setAttribute("aria-expanded","false");
    card.append(button,panel);
  }
  function updateScorePhase(state, phase) {
    if (!["scheduled","live","pending","completed"].includes(phase)) return;
    const event=asList(data?.tournaments).find(e=>e.id===state.id);
    if (event) event.phase=phase;
    if (!state.card) return;
    const badge=Array.from(state.card.children).find(node=>String(node.className).split(" ").some(token=>token==="phase-pill"||token==="state"));
    if (badge) {
      badge.className="phase-pill phase-"+phase;
      literal(badge,calendarWords[language][phase]);
    }
  }
  function lifecycleAction(state, action) {
    if (state.busy) return;
    const prompt=action==="start"?organizer().startAsk:organizer().endAsk;
    if (window.confirm(prompt)) void submitScoreChange(state,{action});
  }
  function renderScoreBoard(state) {
    const board=state.board;
    if (!board) return;
    const out=[];
    const actions=create("div","score-actions");
    actions.append(makeButton(scores().refresh,()=>void refreshScores(state)));
    const life=board.edit;
    if (life?.can_start) actions.append(makeButton(organizer().start,()=>lifecycleAction(state,"start"),"score-button lifecycle-primary"));
    if (life?.can_end) actions.append(makeButton(organizer().end,()=>lifecycleAction(state,"end"),"score-button lifecycle-end"));
    if (life && life.can_roster!==false) actions.append(makeButton(organizer().roster,()=>void openOrganizer(state)));
    if (board.edit && board.edit.can_add) {
      actions.append(makeButton(scores().next,()=>void openScoreForm(state,board.rounds.length+1)));
    }
    out.push(actions);
    out.push(create("p","score-meta",scores().confirmed+": "+board.confirmed));
    if (board.dirty) out.push(create("p","score-meta",scores().dirty));
    else if (board.finalized) out.push(create("p","score-meta",scores().finalized));
    if (!board.rounds.length) out.push(create("p","score-meta",scores().none));
    if (board.preview && board.rounds.length === 0) {
      const preview=board.preview, en=language==="en";
      const block=create("section","round-card padel-projected");
      block.append(create("h4","", (en?"Provisional draw · round ":"Предварительный состав · раунд ")+preview.round));
      block.append(create("p","score-meta", en?"Updates as registrations change. This is not a saved round.":"Обновляется при изменении записей. Это ещё не сохранённый раунд."));
      if (!preview.matches.length) block.append(create("p","score-meta",en?"Four confirmed players are needed per court.":"На корт нужно четыре подтверждённых игрока."));
      for (const [i,m] of preview.matches.entries()) {
        const row=create("div","score-line");
        row.append(create("span","",scores().court+" "+(i+1)),create("span","",m.a.join(" + ")),
          create("strong","","vs"),create("span","",m.b.join(" + ")));
        block.append(row);
      }
      if (preview.bench.length && preview.matches.length) {
        block.append(create("p","score-meta",scores().bench+": "+preview.bench.join(", ")));
      }
      out.push(block);
    }
    for (const rd of board.rounds.slice().reverse()) {
      const block=create("section","round-card");
      const head=create("div","score-actions");
      head.append(create("h4","",scores().round+" "+rd.round));
      if (board.edit) head.append(makeButton(scores().edit,()=>void openScoreForm(state,rd.round)));
      block.append(head);
      rd.matches.forEach((m,i)=>{
        const row=create("div","score-line");
        row.append(create("span","",scores().court+" "+(i+1)),
          create("span","",m.a.join(" + ")),create("strong","",m.score_a+" : "+m.score_b),
          create("span","",m.b.join(" + ")));
        block.append(row);
      });
      out.push(block);
    }
    if (board.standings.length) {
      const table=create("section","round-card");
      table.append(create("h4","",scores().standings));
      for(const r of board.standings) {
        const row=create("div","score-actions");
        row.append(create("span","",r.rank+". "+r.name),create("strong","",String(r.points)));
        table.append(row);
      }
      out.push(table);
    }
    if (board.edit?.can_finalize && (!board.finalized || board.dirty)
        && (board.finalized || board.phase==="pending" || typeof board.edit.can_end!=="boolean")) {
      out.push(makeButton(board.finalized?scores().recalc:scores().final,()=>{
        if (window.confirm(scores().finalCheck)) void submitScoreChange(state,{action:"finalize"});
      }));
    }
    state.content.replaceChildren(...out);
  }
  function validRoster(body) {
    return body && Array.isArray(body.players) && Array.isArray(body.candidates);
  }
  function rosterLabel(row) {
    return [clean(row?.name),clean(row?.code),clean(row?.level)].filter(Boolean).join(" · ");
  }
  async function organizerRequest(id, body=null, query="", external=null) {
    const controller=external||new AbortController();
    const timer=setTimeout(()=>controller.abort(),25000);
    try {
      const headers={Authorization:"tma "+clean(tg?.initData),Accept:"application/json"};
      if (body) headers["Content-Type"]="application/json";
      const params=new URLSearchParams({event_id:String(id)});
      if (query) params.set("query",query);
      const url="/miniapp/api/roster"+(body?"":"?"+params.toString());
      const response=await fetch(url,{
        method:body?"POST":"GET",body:body?JSON.stringify({event_id:id,...body}):undefined,
        headers,cache:"no-store",credentials:"omit",redirect:"error",signal:controller.signal
      });
      const value=await response.json();
      if (!response.ok) throw value;
      return value;
    } finally {
      clearTimeout(timer);
    }
  }
  function organizerActive(state,org) { return opened===state && state.org===org; }
  async function openOrganizer(state) {
    if (state.busy || !state.board?.edit || state.org || !data?.viewer?.admin) return;
    const org={out:"",incoming:null,query:"",candidates:[],busy:false,message:"",preview:null,request:null};
    state.org=org;
    literal(state.notice,"");
    await loadOrganizer(state,org);
  }
  function closeOrganizer(state,org) {
    if (!organizerActive(state,org) || org.busy) return;
    clearTimeout(org.searchTimer);
    if (org.request) org.request.abort();
    state.org=null;
    renderScoreBoard(state);
    void refreshScores(state,true);
  }
  async function loadOrganizer(state,org,clear=false) {
    if (!organizerActive(state,org)) return;
    org.busy=true;
    renderOrganizer(state,org);
    try {
      const value=await organizerRequest(state.id);
      if (!organizerActive(state,org)) return;
      if (!validRoster(value)) throw new Error("Unexpected roster response");
      org.data=value;
      if (clear) {
        org.out=""; org.incoming=null; org.preview=null; org.query=""; org.candidates=[];
      }
    } catch (err) {
      if (organizerActive(state,org)) org.message=clean(err?.message)||organizer().failed;
    } finally {
      org.busy=false;
      if (organizerActive(state,org)) renderOrganizer(state,org);
    }
  }
  function renderOrganizerCandidates(state,org) {
    if (!organizerActive(state,org) || !org.results) return;
    const words=organizer();
    const heading=create("h5","",words.results);
    const choices=asList(org.candidates).filter(row=>clean(row.ref)).map(row=>{
      const button=makeButton(rosterLabel(row)||words.choose,()=>{
        if (org.busy) return;
        org.incoming=row;
        renderOrganizerCandidates(state,org);
      },"score-button organizer-option");
      button.setAttribute("aria-pressed",String(row.ref===org.incoming?.ref));
      button.disabled=org.busy;
      return button;
    });
    const stateNote=org.searching?scores().loading:org.searchError||
      (!clean(org.query)?words.type:choices.length?"":words.noResults);
    const status=create("p","score-meta organizer-status",stateNote);
    status.setAttribute("role","status");
    const preview=org.previewButton;
    if (preview) preview.disabled=org.busy||!org.out||!org.incoming;
    const selected=org.incoming?create("p","score-meta",words.selected+": "+rosterLabel(org.incoming)):null;
    org.results.replaceChildren(...[heading,status,...choices,selected].filter(Boolean));
  }
  async function searchOrganizer(state,org) {
    const query=clean(org.query);
    if (!organizerActive(state,org)||!query||org.busy) return;
    const request=new AbortController();
    org.request=request;
    try {
      const value=await organizerRequest(state.id,null,query,request);
      if (!organizerActive(state,org)||org.request!==request||clean(org.query)!==query) return;
      if (!validRoster(value)) throw new Error("Unexpected roster response");
      org.candidates=value.candidates;
    } catch (err) {
      if (!request.signal.aborted && organizerActive(state,org) && org.request===request)
        org.searchError=clean(err?.message)||organizer().failed;
    } finally {
      if (organizerActive(state,org) && org.request===request) {
        org.request=null;
        org.searching=false;
        renderOrganizerCandidates(state,org);
      }
    }
  }
  function organizerInputChanged(state,org,input) {
    clearTimeout(org.searchTimer);
    if (org.request) org.request.abort();
    org.request=null;
    org.query=input.value;
    org.candidates=[];
    org.incoming=null;
    org.searchError="";
    org.searching=!!clean(org.query);
    renderOrganizerCandidates(state,org);
    if (org.searching) org.searchTimer=setTimeout(()=>void searchOrganizer(state,org),300);
  }
  function renderOrganizer(state,org) {
    if (!organizerActive(state,org)) return;
    const words=organizer(), block=create("section","round-card organizer-panel");
    const bar=create("div","score-actions");
    const back=makeButton(words.back,()=>closeOrganizer(state,org));
    back.disabled=org.busy;
    bar.append(create("h4","",words.title),back);
    block.append(bar);
    const notice=create("p","score-meta",org.busy?scores().loading:org.message);
    notice.setAttribute("role","status");
    block.append(notice);
    const board=org.data;
    if (!board) {
      if (!org.busy) block.append(makeButton(copy().retry,()=>void loadOrganizer(state,org)));
      state.content.replaceChildren(block);
      return;
    }
    const players=asList(board.players);
    const roster=create("ul","organizer-roster");
    players.forEach(row=>{
      const item=create("li","",rosterLabel(row)||"—");
      if (row.status==="held") item.append(create("span","organizer-held",words.held));
      roster.append(item);
    });
    block.append(create("h5","",words.current),players.length?roster:create("p","score-meta",words.none));
    if (board.can_substitute && board.substitution_help==="strict_payment_in_telegram")
      block.append(create("p","score-meta",words.paymentHelp));
    if (org.preview) {
      const panel=create("div","organizer-confirm");
      panel.append(create("h5","",words.preview),
        create("p","score-meta",words.outgoing+": "+rosterLabel(org.preview.outgoing)),
        create("p","score-meta",words.incoming+": "+rosterLabel(org.preview.incoming)));
      const confirm=makeButton(words.apply,()=>void submitOrganizer(state,org,true),"score-button lifecycle-primary");
      const cancel=makeButton(words.change,()=>{
        org.preview=null;org.message="";renderOrganizer(state,org);
      });
      confirm.disabled=org.busy;
      cancel.disabled=org.busy;
      panel.append(confirm,cancel);
      block.append(panel);
    } else if (board.can_substitute===true) {
      const options=players.filter(row=>row.replaceable===true && clean(row.ref));
      const outgoing=create("label","field");
      const select=create("select");
      putOptions(select,options.map(row=>row.ref),words.choose,
        ref=>rosterLabel(options.find(row=>row.ref===ref)));
      select.value=org.out;
      select.disabled=org.busy||!options.length;
      select.addEventListener("change",()=>{
        org.out=select.value;
        org.message="";
        if(org.previewButton) org.previewButton.disabled=!org.out||!org.incoming;
      });
      outgoing.append(create("span","",words.out),select);
      const search=create("label","field");
      const input=create("input");
      input.type="search";
      input.maxLength=80;
      input.autocomplete="off";
      input.enterKeyHint="search";
      input.value=org.query;
      input.disabled=org.busy||!options.length;
      input.addEventListener("input",()=>organizerInputChanged(state,org,input));
      search.append(create("span","",words.search),input);
      org.results=create("div","organizer-candidates");
      org.previewButton=makeButton(words.preview,()=>void submitOrganizer(state,org,false),"score-button lifecycle-primary");
      block.append(outgoing,search,org.results,org.previewButton);
      renderOrganizerCandidates(state,org);
    }
    state.content.replaceChildren(block);
  }
  async function submitOrganizer(state,org,apply) {
    if (!organizerActive(state,org)||org.busy||!org.out||!org.incoming
        ||(apply&&!org.preview?.expected)) return;
    clearTimeout(org.searchTimer);
    if (org.request) org.request.abort();
    org.request=null;
    org.searching=false;
    org.busy=true;
    org.message="";
    renderOrganizer(state,org);
    let stale=false;
    try {
      const body={action:apply?"substitute":"preview",outgoing_ref:org.out,incoming_ref:org.incoming.ref};
      if (apply) body.expected=org.preview.expected;
      const value=await organizerRequest(state.id,body);
      if (!organizerActive(state,org)) return;
      if (apply) {
        if (!validRoster(value)) throw new Error("Unexpected roster response");
        org.data=value;
        org.preview=null;
        org.out=""; org.incoming=null; org.query=""; org.candidates=[];
        org.message=organizer().replaced;
      } else {
        if (!clean(value?.expected)||!value.outgoing||!value.incoming) throw new Error("Unexpected preview response");
        org.preview=value;
      }
    } catch (err) {
      if (organizerActive(state,org)) {
        stale=err?.error==="roster_rule"||err?.error==="roster_changed";
        org.message=clean(err?.message)||(stale?organizer().stale:organizer().failed);
      }
    } finally {
      org.busy=false;
      if (organizerActive(state,org)) {
        if (stale) {
          org.preview=null;
          void loadOrganizer(state,org,true);
        } else renderOrganizer(state,org);
      }
    }
  }
  const blankMatch = () => ({a:["",""],b:["",""],score_a:null,score_b:null});
  async function openScoreForm(state, round) {
    if (state.busy || !state.board.edit || opened!==state) return;
    const stored=state.board.edit.rounds.find(r=>r.round===round);
    state.form={round,matches:stored?stored.matches.map(m=>({...m,a:[...m.a],b:[...m.b]})):[],variant:0,bench:[],
      existing:!!stored};
    literal(state.notice,"");
    if (stored) renderScoreForm(state);
    else await suggestScores(state,false);
  }
  async function suggestScores(state, varied) {
    if (state.busy || !state.form) return;
    const form=state.form;
    if (varied && form.matches.some(m=>m.score_a!==null || m.score_b!==null)
        && !window.confirm(scores().discard)) return;
    state.busy=true;
    literal(state.notice,scores().loading);
    renderScoreForm(state);
    try {
      const edit=state.board.edit;
      if (varied) form.variant=(form.variant%9999)+1;
      const proposal=await scoreFetch(state.id,{action:"suggest",round:form.round,
        revision:edit.revision,roster:edit.roster,variant:form.variant});
      if (opened!==state || state.form!==form) return;
      const old=form.matches.map(m=>[m.a,m.b]);
      const fresh=proposal.matches.map(m=>[m.a,m.b]);
      if (proposal.matches.length && (!varied || JSON.stringify(old)!==JSON.stringify(fresh))) {
        form.matches=proposal.matches;
        form.bench=proposal.bench;
        literal(state.notice,"");
      } else {
        if (!form.matches.length) form.matches=[blankMatch()];
        form.bench=proposal.matches.length ? proposal.bench : [];
        literal(state.notice,proposal.matches.length?scores().unchanged:scores().notEnough);
      }
    } catch (err) {
      if (!form.matches.length) form.matches=[blankMatch()];
      literal(state.notice,scoreFailure(err));
    } finally {
      state.busy=false;
      if (opened===state && state.form===form) renderScoreForm(state);
    }
  }
  function renderScoreForm(state) {
    const form=state.form, edit=state.board.edit;
    const out=[create("h4","",scores().round+" "+form.round)];
    const toolbar=create("div","score-actions");
    const shuffle=makeButton(scores().shuffle,()=>void suggestScores(state,true));
    shuffle.disabled=state.busy;
    const quit=makeButton(scores().cancel,()=>{
      state.form=null;
      literal(state.notice,"");
      renderScoreBoard(state);
    });
    quit.disabled=state.busy;
    toolbar.append(shuffle,quit);
    out.push(toolbar);
    if (form.bench.length) out.push(create("p","score-meta",scores().bench+": "+form.bench.join(", ")));
    if (edit.kind.includes("fixed")) out.push(create("p","score-meta",scores().fixedHint));
    if (edit.point_limit && !form.existing) out.push(create("p","score-meta",scores().scoreTotal+": "+edit.point_limit));
    form.matches.forEach((m,i)=>{
      const field=create("fieldset","round-card");
      field.disabled=state.busy;
      field.append(create("legend","",scores().court+" "+(i+1)));
      for (const side of ["a","b"]) {
        const upper=side.toUpperCase();
        for (let j=0;j<2;j++) {
          const label=create("label","score-field");
          label.append(create("span","",scores()["team"+upper]+" · "+(j+1)));
          const select=create("select");
          const options=edit.candidates.filter(p=>p.confirmed || form.existing);
          putOptions(select,options.map(p=>p.key),scores().choose,
            key=>options.find(p=>p.key===key)?.name || "—");
          select.value=m[side][j];
          select.addEventListener("change",()=>{m[side][j]=select.value;});
          label.append(select);
          field.append(label);
        }
        const scoreLabel=create("label","score-field");
        scoreLabel.append(create("span","",scores()["score"+upper]));
        const input=create("input");
        input.type="number"; input.min="0"; input.max="999"; input.step="1"; input.inputMode="numeric";
        input.value=m["score_"+side]===null?"":String(m["score_"+side]);
        input.addEventListener("input",()=>{m["score_"+side]=input.value===""?null:input.valueAsNumber;});
        scoreLabel.append(input);
        field.append(scoreLabel);
      }
      if (form.matches.length>1) field.append(makeButton(scores().remove,()=>{
        form.matches.splice(i,1);
        renderScoreForm(state);
      }));
      out.push(field);
    });
    const saveOptions=create("div","score-actions");
    if (form.matches.length<(form.existing && edit.kind!=="match"?6:edit.courts)) {
      const add=makeButton(scores().add,()=>{form.matches.push(blankMatch());renderScoreForm(state);});
      add.disabled=state.busy;
      saveOptions.append(add);
    }
    const save=makeButton(scores().save,()=>{
      const refs=form.matches.flatMap(m=>m.a.concat(m.b));
      if (refs.some(x=>!x)||new Set(refs).size!==refs.length||form.matches.some(m=>
        !Number.isInteger(m.score_a)||!Number.isInteger(m.score_b)||
        m.score_a<0||m.score_b<0||m.score_a>999||m.score_b>999||m.score_a+m.score_b===0)) {
        literal(state.notice,scores().invalid);
        return;
      }
      void submitScoreChange(state,{action:"save",round:form.round,matches:form.matches});
    });
    save.disabled=state.busy;
    saveOptions.append(save);
    out.push(saveOptions);
    state.content.replaceChildren(...out);
  }
  async function submitScoreChange(state, details) {
    if (state.busy || !state.board.edit) return;
    state.busy=true;
    literal(state.notice,scores().loading);
    if (state.form) renderScoreForm(state);
    try {
      const {revision,roster}=state.board.edit;
      const board=await scoreFetch(state.id,{...details,revision,roster});
      if (opened!==state) return;
      state.board=board;
      state.signature=JSON.stringify(board);
      state.form=null;
      updateScorePhase(state,board.phase);
      renderScoreBoard(state);
      const success={finalize:scores().finalized,start:organizer().started,end:organizer().ended};
      literal(state.notice,success[details.action]||scores().saved);
    } catch (err) {
      if (opened===state) literal(state.notice,scoreFailure(err));
    } finally {
      state.busy=false;
      if (opened===state && state.form) renderScoreForm(state);
    }
  }
  const ratingNumber = new Intl.NumberFormat("en-US",{minimumFractionDigits:3,maximumFractionDigits:3,useGrouping:false});
  function renderPlayers() {
    const searchTerms = terms($("search").value);
    const level = $("level").value;
    const players = asList(data.players).filter(row =>
      (!level || clean(row.level) === level) && matchesSearch(row.name,row.code,searchTerms));
    $("player-list").replaceChildren(...players.map(row => {
      const tr = create("tr");
      const rank = Number.isInteger(row.rank) && row.rank > 0 ? String(row.rank) : "—";
      const name = create("td","",clean(row.name) || "—");
      if (Number.isInteger(row.podium) && row.podium>=1 && row.podium<=3) {
        const medal = create("span","",[""," 🥇"," 🥈"," 🥉"][row.podium]);
        const label = (language==="en"
          ? ["","First place in the latest tournament","Second place in the latest tournament","Third place in the latest tournament"]
          : ["","Первое место в последнем турнире","Второе место в последнем турнире","Третье место в последнем турнире"])[row.podium];
        medal.setAttribute("role","img");
        medal.setAttribute("aria-label",label);
        medal.setAttribute("title",label);
        name.append(medal);
      }
      if (clean(row.code)) name.append(create("code","reference player-reference",row.code));
      const meta = [clean(row.level),row.verified === true ? "✓ "+copy().verified : ""].filter(Boolean);
      if (meta.length) name.append(create("span","player-meta",meta.join(" · ")));
      const rating = typeof row.rating === "number" && Number.isFinite(row.rating) ? ratingNumber.format(row.rating) : "—";
      tr.append(create("td","",rank),name,create("td","",rating));
      return tr;
    }));
    literal($("player-count"),String(players.length));
    literal($("players-empty"),copy().emptyPlayers).hidden = players.length !== 0;
    $("rank-table").hidden = players.length === 0;
  }
  function notice(title, description, retry) {
    $("content").hidden = true;
    $("notice").hidden = false;
    literal($("notice-title"),copy()[title]);
    literal($("notice-detail"),description ? copy()[description] : "");
    $("retry").hidden = !retry;
  }
  function useData(value) {
    if (!value || !value.viewer || !Array.isArray(value.players) || !Array.isArray(value.formats) || !Array.isArray(value.tournaments)) throw new Error("Unexpected bootstrap response");
    data = value;
    language = value.viewer.language === "en" ? "en" : "ru";
    applyLanguage();
    putOptions($("format"),[...new Set(value.formats.map(clean))],copy().allFormats,displayFormat);
    putOptions($("level"),[...new Set(asList(value.players).map(x => clean(x.level)))].sort((a,b)=>a.localeCompare(b)),copy().allLevels);
    renderEvents();
    renderPlayers();
    $("notice").hidden = true;
    $("content").hidden = false;
    window.dispatchEvent?.(new CustomEvent("padel:calculator-data",{detail:{language, formats:value.formats}}));
  }
  async function load() {
    if (busy) return;
    const initData = tg && clean(tg.initData);
    if (!initData) { notice("noTelegram","noTelegramBody",false);return; }
    busy = true;
    notice("loading",null,false);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(),60000);
    try {
      const res = await fetch("/miniapp/api/bootstrap",{
        method:"GET",headers:{Authorization:"tma "+initData,Accept:"application/json"},
        cache:"no-store",credentials:"omit",redirect:"error",signal:controller.signal
      });
      if (res.status === 401 || res.status === 403) {
        notice("unauthorized","unauthorizedBody",false);return;
      }
      if (!res.ok) throw new Error("Bootstrap unavailable");
      useData(await res.json());
    } catch {
      notice("problem","problemBody",true);
    } finally {
      clearTimeout(timer);
      busy = false;
    }
  }
  applyLanguage();
  $("show-events").addEventListener("click",() => showTab("events"));
  $("show-players").addEventListener("click",() => showTab("players"));
  $("show-calendar").addEventListener("click",() => showTab("calendar"));
  $("calendar-prev").addEventListener("click",() => shiftCalendar(-1));
  $("calendar-next").addEventListener("click",() => shiftCalendar(1));
  $("event-search").addEventListener("input",renderEvents);
  document.addEventListener("visibilitychange",()=>void refreshClubViews());
  setInterval(()=>void refreshClubViews(),55000 + Math.floor(Math.random()*12000));
  $("format").addEventListener("change",renderEvents);
  $("search").addEventListener("input",renderPlayers);
  $("level").addEventListener("change",renderPlayers);
  $("retry").addEventListener("click",load);
  if (tg && typeof tg.ready === "function") tg.ready();
  void load();
})();
