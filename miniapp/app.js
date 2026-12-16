(() => {
  "use strict";
  const t = {
    ru: {heads:"Матч-центр",sub:"Турниры, игроки и клубный рейтинг.",events:"Турниры",players:"Игроки",format:"Формат",allFormats:"Все форматы",allLevels:"Все",search:"Поиск по имени",level:"Уровень",rank:"Место",name:"Игрок",rating:"Рейтинг",verified:"Уровень подтверждён",emptyEvents:"Нет турниров по этому фильтру.",emptyPlayers:"Нет игроков по этому фильтру.",loading:"Подключаемся к боту…",noTelegram:"Открой Mini App в Telegram",noTelegramBody:"Для просмотра клубных данных открой приложение из бота Padel Escape.",unauthorized:"Не удалось проверить доступ",unauthorizedBody:"Закрой приложение и открой его заново из бота. Если ошибка повторится, проверь, что ты в группе Padel Escape.",problem:"Не удалось загрузить данные",problemBody:"Сервер может ещё запускаться. Попробуй снова через несколько секунд.",retry:"Повторить",registeredOrganizer:"Создание турнира и ввод счёта пока в админке бота.",openBot:"Открыть админку бота",eventStatuses:{published:"Запись открыта",closed:"Запись закрыта",complete:"Завершён",completed:"Завершён",finished:"Завершён"},locale:"ru-RU"},
    en: {heads:"Match center",sub:"Tournaments, players and club rankings.",events:"Tournaments",players:"Players",format:"Format",allFormats:"All formats",allLevels:"All",search:"Search by name",level:"Level",rank:"Place",name:"Player",rating:"Rating",verified:"Level verified",emptyEvents:"No tournaments match this filter.",emptyPlayers:"No players match this filter.",loading:"Connecting to the bot…",noTelegram:"Open the Mini App in Telegram",noTelegramBody:"Launch it from the Padel Escape bot to see club data.",unauthorized:"Access could not be verified",unauthorizedBody:"Close the app and open it from the bot. If the problem persists, check your Padel Escape group membership.",problem:"Could not load data",problemBody:"The server may still be starting. Try again in a few seconds.",retry:"Retry",registeredOrganizer:"Tournament creation and scoring remain in the bot’s admin menu.",openBot:"Open bot admin",eventStatuses:{published:"Registration open",closed:"Registration closed",complete:"Completed",completed:"Completed",finished:"Completed"},locale:"en-GB"},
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
  const botLink = "https://t.me/padel_escape_bot?start=miniadmin";
  let language = tg && clean(tg.initDataUnsafe?.user?.language_code).startsWith("en") ? "en" : "ru";
  let data = null;
  let busy = false;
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
    const ids = {headline:"heads",subtitle:"sub","show-events":"events","show-players":"players","events-title":"events","players-title":"players","format-label":"format","search-label":"search","level-label":"level","rank-title":"rank","name-title":"name","rating-title":"rating",retry:"retry"};
    for (const [id,key] of Object.entries(ids)) literal($(id),copy()[key]);
    $("sections").setAttribute("aria-label",language === "ru" ? "Разделы" : "Sections");
  }
  function showTab(selected) {
    for (const id of ["events","players"]) {
      $(id).hidden = id !== selected;
      $("show-"+id).setAttribute("aria-pressed",String(id === selected));
    }
  }
  function renderEvents() {
    const selection = $("format").value;
    const events = asList(data.tournaments).filter(event => !selection || clean(event.format) === selection);
    $("event-list").replaceChildren(...events.map(event => {
      const card = create("li","event");
      const format = clean(event.format);
      if (format) card.append(create("span","tag",displayFormat(format)));
      card.append(create("h3","",clean(event.title) || displayFormat(format) || copy().events));
      const meta = [displayDate(event.start),clean(event.location)].filter(Boolean);
      if (meta.length) card.append(create("p","",meta.join(" · ")));
      const status = copy().eventStatuses[clean(event.status)];
      if (typeof status === "string") card.append(create("p","state",status));
      return card;
    }));
    literal($("event-count"),String(events.length));
    literal($("events-empty"),copy().emptyEvents).hidden = events.length !== 0;
  }
  const ratingNumber = new Intl.NumberFormat("en-US",{minimumFractionDigits:3,maximumFractionDigits:3,useGrouping:false});
  function renderPlayers() {
    const terms = norm($("search").value).split(/\s+/).filter(Boolean);
    const level = $("level").value;
    const players = asList(data.players).filter(row =>
      (!level || clean(row.level) === level) && terms.every(term => norm(row.name).includes(term)));
    $("player-list").replaceChildren(...players.map(row => {
      const tr = create("tr");
      const rank = Number.isInteger(row.rank) && row.rank > 0 ? String(row.rank) : "—";
      const name = create("td","",clean(row.name) || "—");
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
    const organizer = $("organizer");
    organizer.hidden = value.viewer.admin !== true;
    if (!organizer.hidden) {
      const link = create("a","",copy().openBot);
      link.href = botLink;
      if (tg && typeof tg.openTelegramLink === "function") link.addEventListener("click", e => {e.preventDefault();tg.openTelegramLink(botLink);});
      organizer.replaceChildren(document.createTextNode(copy().registeredOrganizer+" "),link);
    }
    renderEvents();
    renderPlayers();
    $("notice").hidden = true;
    $("content").hidden = false;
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
  $("format").addEventListener("change",renderEvents);
  $("search").addEventListener("input",renderPlayers);
  $("level").addEventListener("change",renderPlayers);
  $("retry").addEventListener("click",load);
  if (tg && typeof tg.ready === "function") tg.ready();
  void load();
})();
