(() => {
  "use strict";
  const words={
    ru:{title:"Калькулятор",close:"Закрыть",format:"Формат",people:"Игроков",courts:"Кортов",
      rounds:"Раундов",sets:"Сетов на матч",points:"Очков на сет",active:"Занятых кортов",playing:"Игроков на кортах",
      bench:"Вне кортов в раунде",matches:"Матчей по плану",totalsets:"Сетов по плану",totalpoints:"Очков по плану",
      fixedteams:"Полных пар",rrMatches:"Матчей «каждый с каждым»",rrRounds:"Минимум раундов для круговой",
      rotation:"Раундов для смены всех партнёров",missing:"Чтобы занять ещё корт, игроков не хватает",
      inactive:"Нужно не меньше четырёх игроков на корт.",bad:"Введи целые числа в пределах, указанных в полях.",
      plain:"Расчёт для парной игры: 4 игрока на корт. Это план, а не запись на турнир.",
      pointHint:"Очки считаются как фиксированная сумма за сет. Если играете до победного счёта, итог очков будет другим.",
      targetHint:"Очки на сет — ориентир. Реальное число очков зависит от счёта.",
      fixedHint:"Пары не меняются. Круговой расчёт включает все полные пары и не фиксирует расписание.",
      kingHint:"Следующие корты зависят от побед и поражений предыдущего раунда.",
      mexicanoHint:"Начиная со второго раунда, команды подбираются по текущему результату.",
      americanoHint:"С полным составом на кортах можно сменить всех партнёров за указанное число раундов.",
      trainingHint:"Тренировка: расчёт нагрузки, не матчей и не рейтинга.",
      matchHint:"Один матч занимает один корт и один раунд."},
    en:{title:"Calculator",close:"Close",format:"Format",people:"Players",courts:"Courts",rounds:"Rounds",
      sets:"Sets per match",points:"Points per set",active:"Courts used",playing:"Players on court",bench:"Off court this round",
      matches:"Planned matches",totalsets:"Planned sets",totalpoints:"Planned points",fixedteams:"Complete pairs",
      rrMatches:"Round-robin matches",rrRounds:"Minimum round-robin rounds",rotation:"Rounds to partner everyone",
      missing:"More players needed for another court",inactive:"Each court needs at least four players.",
      bad:"Use whole numbers within the ranges shown.",plain:"Doubles planning: four players on each court. This does not change signups.",
      pointHint:"Points assume a fixed total per set. Playing to a winning score changes the total.",
      targetHint:"Points per set are a target. Actual total points depend on the score.",
      fixedHint:"Teams stay together. The round-robin estimate includes all complete pairs, not a fixed schedule.",
      kingHint:"Court movement depends on the previous round’s wins and losses.",mexicanoHint:"From round two, teams are based on current results.",
      americanoHint:"When everyone plays at once, this is the number of rounds needed to partner everyone.",
      trainingHint:"Training estimates court capacity, not matches or ratings.",matchHint:"One match uses one court and one round."}
  };
  const englishNames=new Map([["Тренировка","Training"],["Матчи","Matches"],["Парные","Fixed pairs"],
    ["Король корта","King of the Court"],["Король корта · фикс-пары","King of the Court · fixed pairs"]]);
  const kindOf=format=>{
    const v=String(format).toLowerCase().trim();
    if (v==="тренировка"||v==="training") return "training";
    if (/^(матчи|match|matches)$/.test(v)) return "match";
    if (v.includes("король корта")||v.includes("king of the court")) return v.includes("фикс")||v.includes("fixed")?"king-fixed":"king";
    if (/^(парные|фикс пары|fixed pairs|team americano)$/.test(v)) return "fixed";
    if (/americano|американо/.test(v)) return "americano";
    if (/mexicano|мексикано/.test(v)) return "mexicano";
    return "generic";
  };
  const integer=(v,min,max)=>Number.isInteger(v)&&v>=min&&v<=max;
  const bounded={people:[1,24],courts:[1,6],rounds:[1,60],sets:[1,9],points:[1,999]};
  function plan(kind,{people,courts,rounds,sets,points}) {
    if (!integer(people,...bounded.people)||!integer(courts,...bounded.courts)) return null;
    if(kind==="match"){courts=1;rounds=1;}
    if(kind!=="training"&&(!integer(rounds,...bounded.rounds)||!integer(sets,...bounded.sets)||!integer(points,...bounded.points))) return null;
    const active=Math.min(courts,Math.floor(people/4)),playing=active*4;
    const result={active,playing,bench:people-playing};
    if(active<courts) result.missing=4-people%4;
    if(kind==="training") return result;
    result.matches=active*rounds; result.totalsets=result.matches*sets;
    if(["americano","mexicano","fixed"].includes(kind)) result.totalpoints=result.totalsets*points;
    if(kind==="americano"&&active>0&&playing===people) result.rotation=people-1;
    if(kind==="fixed"||kind==="king-fixed") {
      const pairs=Math.floor(people/2);
      result.fixedteams=pairs;
      if(kind==="fixed"&&pairs>=2) {
        result.rrMatches=pairs*(pairs-1)/2;
        result.rrRounds=Math.max(pairs%2?pairs:pairs-1,Math.ceil(result.rrMatches/courts));
      }
    }
    return result;
  }
  if (typeof module==="object" && module.exports) {module.exports={plan,kindOf};return;}
  const el=(tag,cls,value)=>{
    const node=document.createElement(tag);
    if(cls)node.className=cls;
    if(value!==undefined)node.textContent=value;
    return node;
  };
  let lang="ru", formats=[], activeFormat=null;
  const labels=()=>words[lang];
  const launcher=el("button","score-button padel-calc-launch");
  launcher.type="button";
  launcher.setAttribute("aria-haspopup","dialog");
  launcher.setAttribute("aria-controls","padel-calculator");
  const dialog=el("dialog","padel-calculator");
  dialog.id="padel-calculator";
  dialog.setAttribute("aria-labelledby","padel-calculator-title");
  const top=el("div","padel-calc-top"),title=el("h2");
  title.id="padel-calculator-title";
  const close=el("button","score-button");
  close.type="button";
  top.append(title,close);
  const format=el("select"), formatTitle=el("span"), form=el("div","padel-calc-fields"), formatLabel=el("label","field");
  formatLabel.append(formatTitle,format);
  const fields={};
  for(const [key,[min,max]] of Object.entries(bounded)){
    const wrap=el("label","field"), label=el("span"), input=el("input");
    input.type="number";input.inputMode="numeric";input.min=String(min);input.max=String(max);input.step="1";
    input.required=true; input.setAttribute("aria-describedby","padel-calc-range-"+key);
    const range=el("small","padel-calc-range",min+"–"+max);
    range.id="padel-calc-range-"+key;
    wrap.append(label,input,range);form.append(wrap);
    fields[key]={wrap,label,input};
    input.addEventListener("input",render);
  }
  const summary=el("dl","padel-calc-summary");
  summary.setAttribute("aria-live","polite");
  const explainer=el("p","padel-calc-hint");
  dialog.append(top,formatLabel,form,summary,explainer);
  function defaults(){
    const k=kindOf(activeFormat);
    const start={people:k==="match"?4:8,courts:k==="match"?1:2,
      rounds:({match:1,training:1,americano:7,mexicano:7,fixed:3,king:6,"king-fixed":6})[k]??1,
      sets:k==="match"?3:1,points:21};
    for(const [key,value] of Object.entries(start)) fields[key].input.value=String(value);
  }
  function render(){
    const l=labels(), kind=kindOf(activeFormat);
    launcher.textContent=l.title; title.textContent=l.title; close.textContent=l.close; formatTitle.textContent=l.format;
    for(const [key,f] of Object.entries(fields)) f.label.textContent=l[key];
    fields.courts.wrap.hidden=kind==="match";
    fields.rounds.wrap.hidden=kind==="match"||kind==="training";
    fields.points.wrap.hidden=kind==="training";
    fields.sets.wrap.hidden=kind==="training";
    const values=Object.fromEntries(Object.entries(fields).map(([key,f])=>[key,f.input.value===""?NaN:Number(f.input.value)]));
    const result=plan(kind,values);
    summary.replaceChildren();
    if(result) {
      for(const [key,value] of Object.entries(result)){
        const row=el("div");row.append(el("dt","",l[key]),el("dd","",String(value)));summary.append(row);
      }
    }
    const formatHint={fixed:l.fixedHint,"king-fixed":l.kingHint,king:l.kingHint,americano:l.americanoHint,
      mexicano:l.mexicanoHint,training:l.trainingHint,match:l.matchHint}[kind]||"";
    explainer.textContent=!result?l.bad:[
      result.active===0?l.inactive:"",
      l.plain,formatHint,kind!=="training"?(Object.hasOwn(result,"totalpoints")?l.pointHint:l.targetHint):""
    ].filter(Boolean).join(" ");
  }
  function update(event){
    lang=event.detail?.language==="en"?"en":"ru";
    formats=[...new Set((event.detail?.formats||[]).filter(x=>typeof x==="string"&&x.trim()))];
    if(!formats.length)return;
    const prior=activeFormat;
    activeFormat=formats.includes(prior)?prior:formats[0];
    format.replaceChildren(...formats.map(f=>{
      const option=el("option","",lang==="en"?(englishNames.get(f)||f):f);
      option.value=f;return option;
    }));
    format.value=activeFormat;
    if(prior!==activeFormat) defaults();
    const nav=document.getElementById("sections");
    if(!launcher.isConnected && nav){nav.after(launcher);document.getElementById("content").append(dialog);}
    render();
  }
  launcher.addEventListener("click",()=>{
    if(dialog.open)return;
    if(typeof dialog.showModal==="function")dialog.showModal();
    else dialog.setAttribute("open","");
    format.focus();
  });
  close.addEventListener("click",()=>{
    if(typeof dialog.close==="function")dialog.close();
    else {dialog.removeAttribute("open");launcher.focus();}
  });
  dialog.addEventListener("close",()=>launcher.focus());
  format.addEventListener("change",()=>{
    const current=Object.fromEntries(["people","courts"].map(k=>[k,fields[k].input.value]));
    const was=kindOf(activeFormat);
    activeFormat=format.value;defaults();
    fields.people.input.value=current.people;
    if(was!=="match"&&kindOf(activeFormat)!=="match") fields.courts.input.value=current.courts;
    render();
  });
  window.addEventListener("padel:calculator-data",update);
})();
