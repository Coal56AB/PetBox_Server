"use strict";
const $ = id => document.getElementById(id);
const state = {session:null, devices:[], selected:null, tab:"overview", register:false, code:new URLSearchParams(location.hash.slice(1)).get("pair"), revision:0, firmwareRevision:0};
if (location.hash) history.replaceState(null,"",location.pathname);
const errors = {
  bad_account:"Логин должен содержать 3–48 латинских букв, цифр, точек или дефисов. Пароль — от 10 символов.",
  bad_credentials:"Неверный логин или пароль.", account_exists:"Этот логин уже занят.", rate_limit:"Слишком много попыток. Попробуйте позже.",
  bad_code:"Проверьте код с дисплея.", pair_code:"Код истёк или уже использован. Получите новый код на колонке.",
  already_bound:"К вашему аккаунту уже привязана колонка.", device_owned:"Эта колонка привязана к другому аккаунту.",
  pending:"Предыдущее изменение ещё ожидает применения.", no_snapshot:"Колонка ещё не передала настройки.",
  unsupported_setting:"Эта настройка пока недоступна на колонке.", bad_setting:"Проверьте значение настройки.",
  session_required:"Войдите снова.", unavailable:"Не удалось связаться с сервером.", forbidden:"Недостаточно прав.",
  bad_firmware:"Выберите подписанный файл приложения PetBox (.bin).",
  firmware_variant:"Прошивка предназначена для другого варианта PetBox.",
  firmware_pending:"Колонка ещё обновляется. Дождитесь результата.",
  body_size:"Файл превышает допустимый размер."
};
const el = (tag, cls, text) => {
  const item=document.createElement(tag); if(cls) item.className=cls; if(text!==undefined&&text!==null) item.textContent=String(text); return item;
};
function button(text, cls, action) {
  const b=el("button",cls,text); b.type="button"; b.addEventListener("click",action); return b;
}
function showNotice(target,text,error=false) {
  target.hidden=!text; target.textContent=text||""; target.classList.toggle("error",error);
}
function displayError(error) { return errors[error.message] || "Не удалось выполнить действие. Повторите попытку."; }
async function api(path, body) {
  const options={cache:"no-store",credentials:"same-origin",headers:{}};
  if(body!==undefined) {
    options.method="POST"; options.headers["Content-Type"]=body instanceof Blob?"application/octet-stream":"application/json"; options.headers["X-PetBox-Request"]="1";
    if(state.session) options.headers["X-CSRF-Token"]=state.session.csrf;
    options.body=body instanceof Blob?body:JSON.stringify(body);
  }
  let response;
  try { response=await fetch("/web/api"+path,options); } catch { throw new Error("unavailable"); }
  let data;
  try { data=await response.json(); } catch { throw new Error(response.status===413?"body_size":"unavailable"); }
  if(!response.ok) throw new Error(data.error||"unavailable");
  return data;
}
function devicePath(suffix) { return "/devices/"+encodeURIComponent(state.selected)+"/"+suffix; }
function currentDevice() { return state.devices.find(d=>d.device_id===state.selected); }
function deviceName(d) { return d.values?.pet_name||d.label||d.device_id; }
function dt(value) {
  if(!value) return "Ещё нет данных";
  const date=new Date(typeof value==="number"?value*1000:value);
  return Number.isNaN(date.valueOf())?"Неизвестно":date.toLocaleString("ru-RU",{day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit"});
}
function status(text,good,bad=false) { return el("span","status"+(good?" good":bad?" bad":""),text); }
function card(title) { const result=el("section","card"); if(title) result.append(el("h2","",title)); return result; }
function row(label,value) {
  const r=el("div","row"); r.append(el("span","row-label",label),typeof value==="string"?el("span","value",value):value); return r;
}
function metric(label,value) {
  const m=el("div","metric"); m.append(el("small","",label),el("strong","",value)); return m;
}
function empty(title,description,action) {
  const e=el("section","card empty"); e.append(el("h2","",title),el("p","",description)); if(action) e.append(action); return e;
}
const viewStorage="petbox-view";
function restoreView() {
  try {
    const saved=JSON.parse(sessionStorage.getItem(viewStorage));
    if(saved&&saved.login===state.session.login) {
      state.selected=typeof saved.device==="string"?saved.device:null;
      state.tab=Object.hasOwn(tabs,saved.tab)?saved.tab:"overview";
    }
  } catch {}
}
function rememberView() {
  try {sessionStorage.setItem(viewStorage,JSON.stringify({login:state.session.login,device:state.selected,tab:state.tab}));} catch {}
}
function showAuth() {
  state.session=null; state.selected=null; state.devices=[]; state.tab="overview"; state.revision++;
  try {sessionStorage.removeItem(viewStorage);} catch {}
  $("workspace").hidden=true; $("auth").hidden=false;
  $("auth-form").reset(); showNotice($("auth-error"),"");
}
function authMode(register) {
  state.register=register;
  $("auth-title").textContent=register?"Создать аккаунт":"Вход в PetBox";
  $("auth-description").textContent=state.code?"Войдите, чтобы завершить привязку колонки.":"Управляйте своей колонкой с любого устройства.";
  $("auth-submit").textContent=register?"Зарегистрироваться":"Войти";
  $("auth-switch").textContent=register?"Уже есть аккаунт? Войти":"Создать аккаунт";
  $("auth-form").password.autocomplete=["current-password","new-password"][Number(register)];
  showNotice($("auth-error"),"");
}
$("auth-switch").addEventListener("click",()=>authMode(!state.register));
$("auth-form").addEventListener("submit",async event=>{
  event.preventDefault(); const f=event.currentTarget, submit=$("auth-submit"); submit.disabled=true;
  try {
    state.session=await api(state.register?"/register":"/login",{login:f.login.value,password:f.password.value});
    f.reset(); await workspace();
  } catch(error) { showNotice($("auth-error"),displayError(error),true); }
  finally { submit.disabled=false; }
});
async function workspace() {
  $("auth").hidden=true; $("workspace").hidden=false;
  $("account-name").textContent=state.session.login; $("account-avatar").textContent=state.session.login[0].toUpperCase();
  $("account-role").textContent=state.session.role==="admin"?"Администратор":"Владелец";
  $("pair-open").hidden=state.session.role!=="owner"||!!state.session.device;
  restoreView();
  await reloadDevices();
  if(state.code&&state.session.role==="owner") openPair();
}
async function reloadDevices() {
  try {
    const selected=state.selected;
    state.devices=await api("/devices");
    if(!currentDevice()) {state.selected=state.devices[0]?.device_id||null;state.tab="overview";}
    renderSidebar();
    if(state.tab==="voice"&&state.selected===selected&&$("voice-journal"))await refreshVoice(true);
    else await render();
  } catch(error) {
    if(error.message==="session_required") return showAuth();
    showNotice($("global-notice"),displayError(error),true);
  }
}
function renderSidebar() {
  const list=$("device-list"); list.replaceChildren();
  for(const d of state.devices) {
    const b=button("","nav-button"+(d.device_id===state.selected?" selected":""),()=>{state.selected=d.device_id;showNotice($("global-notice"),"");renderSidebar();render();});
    b.append(el("span","device-dot"+(d.online?" online":"")),el("span","",deviceName(d)));
    list.append(b);
  }
}
const tabs={overview:"Обзор",settings:"Настройки",voice:"Голосовой шлюз",music:"Музыка",firmware:"Прошивка",diagnostics:"Диагностика"};
async function render() {
  const revision=++state.revision,d=currentDevice(),content=$("content"),admin=state.session.role==="admin";
  if(!Object.hasOwn(tabs,state.tab)||(!admin&&!["overview","settings"].includes(state.tab)))state.tab="overview";
  rememberView();
  $("tabs").hidden=!d; $("refresh").hidden=!d;
  $("page-title").textContent=d?deviceName(d):"Колонки";
  $("section-label").textContent=admin?"Управление устройствами":"Моё устройство";
  if(!d) {
    content.replaceChildren(empty(admin?"Нет зарегистрированных колонок":"Подключите свою колонку",
      admin?"Добавьте устройства в конфигурацию сервера.":"Получите QR-код на экране удалённого доступа колонки и привяжите его к аккаунту.",
      admin?null:button("Привязать колонку","primary",openPair))); return;
  }
  const nav=$("tabs"); nav.replaceChildren();
  for(const [key,title] of Object.entries(tabs)) {
    if(!admin&&!["overview","settings"].includes(key)) continue;
    nav.append(button(title,"tab"+(state.tab===key?" selected":""),()=>{state.tab=key;showNotice($("global-notice"),"");render();}));
  }
  if(state.tab==="overview") return content.replaceChildren(renderOverview(d));
  if(state.tab==="settings") return content.replaceChildren(renderSettings(d));
  content.replaceChildren(empty("Загрузка…","Получаем состояние службы."));
  try {
    const data=await api(devicePath(state.tab)); if(revision!==state.revision) return;
    if(state.tab==="voice") content.replaceChildren(...renderVoice(data));
    if(state.tab==="music") content.replaceChildren(renderMusic(data));
    if(state.tab==="firmware") content.replaceChildren(...renderFirmware(data,d));
    if(state.tab==="diagnostics") content.replaceChildren(renderDiagnostics(data,d));
  } catch(error) {
    if(revision!==state.revision) return;
    content.replaceChildren(empty("Служба недоступна",displayError(error),button("Повторить","secondary",render)));
  }
}
const firmwareStates={
  waiting:"Ожидает простоя колонки", downloading:"Загрузка прошивки", restarting:"Перезапуск и проверка",
  installed:"Обновление установлено", failed:"Не удалось обновить", rollback:"Восстановлена предыдущая прошивка"
};
const firmwareFailures={
  offline:"Нет подключения к Wi-Fi", clock:"Не установлено время", timeout:"Истекло время загрузки",
  download:"Ошибка скачивания", variant:"Другой вариант PetBox", image:"Ошибка проверки образа",
  storage:"Ошибка записи", rollback:"Ошибка запуска", version_mismatch:"Колонка сообщила другую версию"
};
function updateFirmwareView(data,info,form) {
  const {current,job}=data, active=job&&["waiting","downloading","restarting"].includes(job.status);
  info.replaceChildren();
  if(job) {
    const indicator=status(firmwareStates[job.status]||"Неизвестно",
      job.status==="installed",["failed","rollback"].includes(job.status));
    indicator.classList.add("firmware-status");info.append(indicator);
    if(job.status==="downloading") {
      const progress=el("progress","firmware-progress");
      progress.value=job.progress;progress.max=100;progress.setAttribute("aria-label","Загрузка прошивки");
      const meter=el("div","firmware-meter");
      meter.append(progress,el("strong","",job.progress+"%"));info.append(meter);
    }
    if(job.failure) info.append(row("Причина",firmwareFailures[job.failure]||job.failure));
  }
  info.append(row("Текущая версия",current?.version||"Колонка ещё не сообщила версию"));
  if(current) info.append(row("Вариант",current.variant==="petbox_gift"?"Подарочная":"Обычная"));
  if(job) info.append(row("Загруженная версия",job.version),row("Отправлено",dt(job.requested_at)));
  else info.append(row("Обновление","Нет загруженной прошивки"));
  if(current) info.append(row("Последний отчёт",dt(current.reported_at)));
  form.dataset.pending=active?"1":"0";
  form.hidden=!!active;
  form.previousElementSibling.textContent=active
    ?"Дождитесь окончания обновления, чтобы загрузить следующий файл."
    :"Колонка установит прошивку автоматически, когда освободится.";
  if(form.dataset.uploading!=="1") {
    form.image.disabled=!!active;
    form.chooseImage.disabled=!!active;
    form.submitImage.disabled=!!active||!form.image.files.length;
  }
}
function renderFirmware(data,d) {
  const overview=card("Состояние прошивки"),info=el("div");
  info.id="firmware-info";overview.append(info);
  const upload=card("Новая прошивка"),form=el("form","firmware-form");
  form.id="firmware-form";
  const description=el("p","muted","Колонка установит прошивку автоматически, когда освободится.");
  const label=el("div","firmware-picker"),input=el("input");
  input.type="file";input.name="image";input.accept=".bin";input.hidden=true;
  const choose=button("Выбрать файл","secondary",()=>input.click()),filename=el("span","muted","Файл не выбран");
  choose.name="chooseImage";
  choose.setAttribute("aria-label","Выбрать подписанный файл приложения (.bin)");
  label.append(el("small","","Подписанный файл приложения (.bin)"),choose,filename,input);
  const submit=el("button","primary","Загрузить и обновить");submit.type="submit";submit.name="submitImage";
  const notice=el("p","notice");notice.hidden=true;notice.setAttribute("role","status");
  form.append(label,submit,notice);upload.append(description,form);
  input.addEventListener("change",()=>{
    filename.textContent=input.files[0]?.name||"Файл не выбран";
    submit.disabled=!input.files.length||form.dataset.pending==="1";
  });
  form.addEventListener("submit",async event=>{
    event.preventDefault();
    const file=input.files[0];if(!file||form.dataset.pending==="1"||form.dataset.uploading==="1")return;
    if(!file.name.toLowerCase().endsWith(".bin"))return showNotice(notice,errors.bad_firmware,true);
    if(file.size>0x780000)return showNotice(notice,errors.body_size,true);
    ++state.firmwareRevision;form.dataset.uploading="1";input.disabled=true;submit.disabled=true;choose.disabled=true;
    showNotice(notice,"Загружаем файл на сервер…");
    try {
      const result=await api("/devices/"+encodeURIComponent(d.device_id)+"/firmware",file);
      form.reset();filename.textContent="Файл не выбран";showNotice(notice,"");
      updateFirmwareView(result,info,form);
    } catch(error) {showNotice(notice,displayError(error),true);}
    finally {
      form.dataset.uploading="0";input.disabled=form.dataset.pending==="1";
      submit.disabled=input.disabled||!input.files.length;
      choose.disabled=input.disabled;
    }
  });
  updateFirmwareView(data,info,form);
  return [overview,upload];
}
async function refreshFirmware() {
  const info=$("firmware-info"),form=$("firmware-form"),revision=++state.firmwareRevision;
  if(!info||!form||form.dataset.uploading==="1")return;
  const data=await api(devicePath("firmware"));
  if(revision===state.firmwareRevision&&state.tab==="firmware"&&info.isConnected&&form.dataset.uploading!=="1")
    updateFirmwareView(data,info,form);
}
function renderOverview(d) {
  const grid=el("div","overview"),hero=card();hero.classList.add("hero");
  const title=el("div");title.append(el("h2","",d.online?"Колонка на связи":"Нет свежего снимка"),el("p","muted","Последнее обновление: "+dt(d.updated_at)));
  const face=el("div","hero-display");face.setAttribute("aria-hidden","true");face.append(el("span","pet-icon"));
  hero.append(title,face);grid.append(hero);
  const c=card("Основные настройки"),m=el("div","metrics"),v=d.values;
  if(v) m.append(metric("Громкость",volumeLevel(v.volume)+" / 10"),metric("Яркость",v.brightness+"%"),metric("Чувствительность",v.sensitivity+"%"));
  else m.append(el("p","muted","Колонка ещё не передала настройки."));
  c.append(m,button("Открыть настройки","secondary",()=>{state.tab="settings";render();}));grid.append(c);
  const connection=card("Удалённый доступ");
  connection.append(row("Изменения",d.pending?"Ожидают применения":"Нет ожидающих"));
  if(state.session.role==="admin") { connection.append(row("Владелец",d.owner||"Не привязан"),row("ID устройства",d.device_id)); if(d.owner) connection.append(button("Отвязать аккаунт","secondary",()=>confirmUnbind(d))); }
  grid.append(connection);

  return grid;
}
async function confirmUnbind(d) {
  $("confirm-title").textContent="Отвязать аккаунт?";
  $("confirm-text").textContent="Владелец "+d.owner+" потеряет доступ к колонке "+deviceName(d)+". Для новой привязки потребуется QR-код.";
  $("confirm-action").textContent="Отвязать";
  const dialog=$("confirm-dialog");dialog.showModal();
  dialog.addEventListener("close",async()=>{
    if(dialog.returnValue!=="confirm") return;
    try{await api("/devices/"+encodeURIComponent(d.device_id)+"/unbind",{});await reloadDevices();}
    catch(error){showNotice($("global-notice"),displayError(error),true);}
  },{once:true});
}
async function changeSetting(setting,value,control) {
  control.disabled=true;
  try {
    await api(devicePath("settings"),{setting,value});
    showNotice($("global-notice"),"Изменение отправлено. Ждём подтверждение колонки.");
    await reloadDevices();
  } catch(error) {showNotice($("global-notice"),displayError(error),true);control.disabled=false;}
}
function settingRow(label,description,input,save) {
  const r=el("div","row setting-row"),caption=el("div","row-label",label),controls=el("div","setting-controls");
  if(description) caption.append(el("small","",description)); controls.append(input,save);r.append(caption,controls);return r;
}
function volumeLevel(percent) { return percent?Math.max(1,Math.round(percent/10)):0; }
function rangeSetting(d,key,label,description,min,max,step=1,scale=1,suffix="%") {
  const i=el("input","setting-range"+(key==="sleep"?" sleep-range":""));i.type="range";i.min=min;i.max=max;i.step=step;i.value=key==="volume"?volumeLevel(d.values[key]):Math.round(d.values[key]/scale);
  i.setAttribute("aria-label",label);i.disabled=!!d.pending;
  const caption=()=>key==="sleep"&&Number(i.value)===0?"Никогда":i.value+suffix;
  const output=el("span","range-value"+(key==="sleep"?" sleep-value":""),caption());i.addEventListener("input",()=>output.textContent=caption());
  const b=button("Сохранить","primary",()=>changeSetting(key,Number(i.value)*scale,b));b.disabled=!!d.pending;
  const r=settingRow(label,description,i,b);r.querySelector(".setting-controls").insertBefore(output,b);return r;
}
function selectSetting(d,key,label,choices) {
  const i=el("select");i.setAttribute("aria-label",label);
  for(const [value,name] of choices){const option=el("option","",name);option.value=value;i.append(option);}
  i.value=d.values[key];i.disabled=!!d.pending;
  const b=button("Сохранить","primary",()=>changeSetting(key,Number(i.value),b));b.disabled=!!d.pending;
  return settingRow(label,"",i,b);
}
function renderSettings(d) {
  const list=el("div","content");
  if(!d.values) { list.append(empty("Настройки пока недоступны","Включите удалённый доступ на колонке и дождитесь первого снимка."));return list;}
  if(d.pending) list.append(el("div","notice","Изменение ожидает применения на колонке. Новые команды будут доступны после подтверждения."));
  else if(d.last_result) list.append(el("div","notice"+(d.last_result.saved?"":" error"),d.last_result.saved?"Последнее изменение сохранено на колонке.":"Колонка не сохранила последнее изменение."));
  const sound=card("Звук и экран");
  sound.append(rangeSetting(d,"volume","Громкость","Общий уровень звука",0,10,1,10,""),
    rangeSetting(d,"brightness","Яркость","Подсветка дисплея",5,100),
    rangeSetting(d,"sensitivity","Чувствительность","Чувствительность микрофона",0,100),
    selectSetting(d,"sounds","Звуки питомца",[[1,"Включены"],[0,"Выключены"]]),
    selectSetting(d,"dnd","Не беспокоить",[[0,"Выключен"],[1,"Включён"]]));
  list.append(sound);
  const pet=card("Питомец");
  if("pet_name" in d.values) {
    const i=el("input");i.value=d.values.pet_name;i.maxLength=12;i.setAttribute("aria-label","Имя питомца");i.disabled=!!d.pending;
    const b=button("Сохранить","primary",()=>changeSetting("pet_name",i.value.trim(),b));b.disabled=!!d.pending;
    pet.append(settingRow("Имя","Имя для голосового обращения",i,b));
  }
  pet.append(rangeSetting(d,"sleep","Сон через","Минуты бездействия",0,30,1,1," мин"),
    selectSetting(d,"temperament","Характер",[[0,"Спокойный"],[1,"Обычный"],[2,"Живой"]]));
  list.append(pet);
  const alarmKeys=["alarm_1","alarm_2","alarm_3"].filter(key=>d.values[key]);
  if(alarmKeys.length) {
    const alarms=card("Будильники");for(const [index,key] of alarmKeys.entries()) alarms.append(renderAlarm(d,key,index+1));list.append(alarms);
  }
  if("weather_place" in d.values) list.append(renderWeather(d));
  return list;
}
function field(name,type,value) {
  const label=el("label","",name),input=el("input");input.type=type;input.value=value;label.append(input);return [label,input];
}
function renderAlarm(d,key,index) {
  const alarm=d.values[key],box=el("div","log-item");
  box.append(el("h3","","Будильник "+index));
  const grid=el("div","alarm-grid"),[time,timeInput]=field("Время","time",String(alarm.hour).padStart(2,"0")+":"+String(alarm.minute).padStart(2,"0")),
    [volume,volInput]=field("Громкость (0–10)","number",volumeLevel(alarm.volume));
  volInput.min=0;volInput.max=10;volInput.step=1;grid.append(time,volume);
  const days=el("div","alarm-days"),dayInputs=[];
  for(const [name,bit] of [["Пн",1],["Вт",2],["Ср",3],["Чт",4],["Пт",5],["Сб",6],["Вс",0]]) {
    const label=el("label"),input=el("input");input.type="checkbox";input.checked=!!(alarm.days&(1<<bit));label.append(input,document.createTextNode(name));days.append(label);dayInputs.push([input,bit]);
  }
  const dayMask=()=>dayInputs.reduce((value,[input,bit])=>value|(input.checked?1<<bit:0),0);
  const once=el("p","muted alarm-once","Без выбранных дней будильник сработает один раз.");once.hidden=!!dayMask();
  days.addEventListener("change",()=>once.hidden=!!dayMask());
  const enabled=el("label","alarm-enabled"),check=el("input");check.type="checkbox";check.checked=!!alarm.enabled;enabled.append(check,document.createTextNode("Включён"));grid.append(enabled);
  const save=button("Сохранить будильник","primary",()=>{
    if(!timeInput.value||!volInput.value||!volInput.checkValidity()) return;
    const [hour,minute]=timeInput.value.split(":").map(Number);
    const level=Number(volInput.value),volume=level===volumeLevel(alarm.volume)?alarm.volume:level*10;
    changeSetting(key,{hour,minute,days:dayMask(),volume,enabled:check.checked?1:0},save);
  });
  box.append(grid,days,once,save);if(d.pending) for(const node of box.querySelectorAll("input,button"))node.disabled=true;return box;
}
const regionNames=typeof Intl.DisplayNames==="function"?new Intl.DisplayNames(["ru"],{type:"region",fallback:"none"}):null;
function countryName(code) { return code&&(regionNames?.of(code)||code); }
function canonicalCountry(code) { return typeof Intl.Locale==="function"?new Intl.Locale("und-"+code).region:code; }
function countryOptions() {
  const regions=[];
  for(const first of "ABCDEFGHIJKLMNOPQRSTUVWXYZ") for(const second of "ABCDEFGHIJKLMNOPQRSTUVWXYZ") {
    const code=first+second,name=regionNames?.of(code);
    if(name&&canonicalCountry(code)===code)regions.push([name,code]);
  }
  return regions.sort(([a],[b])=>a.localeCompare(b,"ru"));
}
function renderWeather(d) {
  const weather=d.values.weather_place,c=card("Погода"),form=el("form","weather-form");
  const current=weather?[weather.name||[weather.lat,weather.lon].map(v=>(v/100).toFixed(2)+"°").join(", "),countryName(weather.country)].filter(Boolean).join(", "):"Не задано";
  c.append(el("p","muted weather-current","Текущее место: "+current));
  const [country,k]=field("Страна","text",countryName(weather?.country)||""),[city,n]=field("Город или район","search",weather?.name||"");
  const suggestions=el("datalist"),results=el("div","weather-results"),note=el("div","notice weather-note");
  suggestions.id="weather-countries";k.setAttribute("list",suggestions.id);k.placeholder="Любая страна";k.autocomplete="off";k.maxLength=64;
  n.maxLength=64;n.autocomplete="off";n.placeholder="Название места";
  const regions=countryOptions(),codes=new Map(regions.map(([name,code])=>[name.toLocaleLowerCase("ru"),code]));
  for(const [name] of regions){const option=el("option");option.value=name;suggestions.append(option);}
  const search=el("button","secondary","Найти");search.type="submit";
  let selected=null,revision=0;
  const save=button("Сохранить город","primary",()=>{if(selected)changeSetting("weather_place",selected,save);});
  save.disabled=true;note.hidden=true;note.setAttribute("role","status");results.hidden=true;results.setAttribute("aria-label","Результаты поиска");
  function clearSearch(){
    revision++;selected=null;save.disabled=true;results.replaceChildren();results.hidden=true;search.disabled=!!d.pending;showNotice(note,"");
  }
  for(const input of [k,n])input.addEventListener("input",clearSearch);
  form.addEventListener("submit",async event=>{
    event.preventDefault();clearSearch();
    const query=n.value.trim(),entered=k.value.trim(),filter=!entered?"":/^[A-Za-z]{2}$/.test(entered)?canonicalCountry(entered.toUpperCase()):codes.get(entered.toLocaleLowerCase("ru"));
    if(query.length<2){showNotice(note,"Введите хотя бы два символа названия.",true);return;}
    if(filter===undefined){showNotice(note,"Выберите страну из списка или введите её двухбуквенный код.",true);return;}
    const request=revision;search.disabled=true;showNotice(note,"Поиск…");
    try{
      const places=await api("/devices/"+encodeURIComponent(d.device_id)+"/weather-search",{query,country:filter});
      if(request!==revision)return;
      for(const {place,details} of places){
        const detail=[...details,countryName(place.country)].filter(Boolean);
        const result=button(place.name,"weather-result",()=>{
          results.querySelector('[aria-pressed="true"]')?.setAttribute("aria-pressed","false");
          result.setAttribute("aria-pressed","true");selected=place;save.disabled=!!d.pending;
          showNotice(note,"Выбрано: "+[place.name,...new Set(detail)].join(", "));
        });
        result.setAttribute("aria-pressed","false");if(detail.length)result.append(el("small","",[...new Set(detail)].join(", ")));results.append(result);
      }
      results.hidden=!results.children.length;
      showNotice(note,results.hidden?"Место не найдено. Измените название или страну.":"Выберите место из списка.");
    }catch(error){if(request===revision)showNotice(note,error.message==="rate_limit"?displayError(error):"Поиск города временно недоступен. Повторите попытку.",true);}
    finally{if(request===revision)search.disabled=!!d.pending;}
  });
  form.append(country,city,search,suggestions);c.append(form,note,results,save);
  if(d.pending)for(const node of c.querySelectorAll("input,button"))node.disabled=true;
  return c;
}
function renderVoiceOverview(data) {
  const overview=card("Состояние шлюза");
  overview.id="voice-overview";
  const s=data.status||{};
  overview.dataset.snapshot=JSON.stringify([data.available,s.requests,s.errors,s.last_seen,s.model_ready]);
  overview.append(row("Связь",status(data.available?"Шлюз отвечает":"Шлюз недоступен",data.available,!data.available)));
  if(data.available) {
    const m=el("div","metrics");m.append(metric("Запросы",s.requests??0),metric("Ошибки",s.errors??0),metric("Последняя активность",dt(s.last_seen)));
    overview.append(m,row("Готовность модели",s.model_ready===null?"Ещё нет запросов":s.model_ready?"Готова":"Не готова"));
  }
  return overview;
}
function updateVoiceOverview(data) {
  const current=$("voice-overview"),next=renderVoiceOverview(data);
  if(current&&current.dataset.snapshot!==next.dataset.snapshot)current.replaceWith(next);
}
function updateVoiceConfiguration(details,c) {
  details.replaceChildren();
  if(c) {
    details.append(row("STT",[c.stt?.backend,c.stt?.model].filter(Boolean).join(" · ")||"Неизвестно"),
      row("Резерв STT",c.stt?.fallback||"Не задан"),row("Языковая модель",c.llm?.backend||"Неизвестно"));
    for(const provider of c.llm?.providers||[]) details.append(row(provider.provider||"LLM",provider.model||""));
    if(c.llm?.model) details.append(row("Модель",c.llm.model));
    details.append(row("Синтез речи",[c.tts?.backend,c.tts?.female,c.tts?.male].filter(Boolean).join(" · ")||"Неизвестно"));
  } else details.append(el("p","muted","Конфигурация моделей ещё не опубликована."));
}
const voiceJobLabels={queued:"Запрос в очереди",running:"Применяется",done:"Профиль применён",failed:"Не удалось применить"};
function updateVoiceJob(job,notice,apply) {
  const pending=["queued","running"].includes(job?.state);
  showNotice(notice,voiceJobLabels[job?.state]||"",job?.state==="failed");
  apply.disabled=pending;
  return pending;
}
function watchVoiceJob(path,notice,apply,details) {
  const watch=String(Number(notice.dataset.watch||0)+1);notice.dataset.watch=watch;
  const watching=()=>notice.isConnected&&notice.dataset.watch===watch;
  const poll=async()=>{
    if(!watching())return;
    try {
      const {job}=await api(path+"/voice-preset");
      if(!watching())return;
      if(updateVoiceJob(job,notice,apply)) {
        setTimeout(poll,1500);return;
      }
      apply.disabled=true;
      const data=await voiceSnapshot(path,$("voice-journal"));
      if(watching()) {
        updateVoiceConfiguration(details,data.configuration);
        apply.disabled=false;
      }
    } catch(error) {
      if(error.message==="session_required")return showAuth();
      if(watching())setTimeout(poll,1500);
    }
  };
  setTimeout(poll,1500);
}
function voiceText(...values) {
  return values.find(value=>typeof value==="string"&&value.trim())?.trim()||"";
}
function voiceEventText(event) {
  const transcript=voiceText(event.transcript,event.text,event.heard,event.music_transcript);
  const command=["command","music_fallback"].includes(event.route)||event.output==="command"||
    /^(PLAN|ACTION) /.test(voiceText(event.answer,event.caption));
  const answer=voiceText(event.spoken_answer,command?"":event.answer,command?"":event.caption).replace(/^ANSWER /,"");
  let note="",problem=false;
  if(event.interrupted) {
    note=event.interrupted_phase==="upload"?"Запись прервана":event.interrupted_phase==="download"?"Передача ответа прервана":"Запрос прерван";
    problem=true;
  } else if(event.error) {
    note=({
      speech_not_recognized:"Речь не распознана",stt_failed:"Ошибка распознавания речи",
      tts_failed:"Ошибка озвучивания",tts_stream_failed:"Озвучивание не завершилось",
      connection_closed:"Соединение прервано"
    })[event.error]||"Не удалось обработать запрос";
    problem=event.error!=="speech_not_recognized";
  } else if(command&&!answer) note="Команда передана колонке";
  else if(event.route==="reply_resume_noise") note="Шум. Продолжено воспроизведение ответа";
  else if(event.route==="reply_resume"&&!answer) note="Запрошено продолжение ответа";
  else if(event.route==="barge_wait") note="Ожидание продолжения разговора";
  else if(event.route==="music"&&!answer) note="Фоновое распознавание, команды нет";
  else if(!transcript&&!answer) note="Запись без распознанной речи";
  return {transcript,answer,note,problem,background:event.route==="music"||event.route==="reply_resume_noise"};
}
function changedText(node,value) {
  if(node.textContent!==value)node.textContent=value;
}
function chatBubble(side) {
  const bubble=el("div","chat-bubble "+side);
  bubble.append(el("small","chat-speaker"),el("p","chat-message"));
  return bubble;
}
function createVoiceTurn(key) {
  const turn=el("article","chat-turn");turn.dataset.key=key;
  const details=el("details","chat-details");
  details.append(el("summary"),el("pre"));
  turn.append(el("time","chat-time"),chatBubble("chat-user"),chatBubble("chat-reply"),el("p","chat-note"),details);
  return turn;
}
function updateVoiceTurn(turn,event,device,path) {
  const {transcript,answer,note,problem,background}=voiceEventText(event),
    stamp=turn.querySelector(".chat-time"),user=turn.querySelector(".chat-user"),
    reply=turn.querySelector(".chat-reply"),messageNote=turn.querySelector(".chat-note"),
    details=turn.querySelector(".chat-details"),recording=event.recording===true;
  stamp.hidden=!event.time;
  if(event.time) {
    const date=new Date(typeof event.time==="number"?event.time*1000:event.time);
    if(Number.isFinite(date.valueOf())) {
      stamp.dateTime=date.toISOString();
      changedText(stamp,date.toLocaleString("ru-RU",{day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit",second:"2-digit"}));
    } else stamp.hidden=true;
  }
  user.hidden=!transcript&&!recording;
  changedText(user.querySelector(".chat-speaker"),background?"Распознано":"Вы");
  changedText(user.querySelector(".chat-message"),transcript||"Речь не распознана");
  user.querySelector(".chat-message").classList.toggle("muted",!transcript);
  let player=user.querySelector(".chat-recording");
  if(recording&&!player) {
    player=el("div","chat-recording");
    const audio=el("audio");audio.controls=true;audio.preload="none";audio.src="/web/api"+path+"/audio/"+event.id;
    audio.setAttribute("aria-label","Запись с микрофона");
    player.append(el("small","muted","Запись с микрофона"),audio);user.append(player);
  } else if(!recording&&player)player.remove();
  user.classList.toggle("has-recording",recording);
  reply.hidden=!answer;
  changedText(reply.querySelector(".chat-speaker"),device);
  changedText(reply.querySelector(".chat-message"),answer);
  messageNote.hidden=!note||(recording&&!transcript&&note==="Речь не распознана");
  messageNote.classList.toggle("error",problem);changedText(messageNote,note);
  const total=event.total_ms??event.timings?.total_ms;
  changedText(details.querySelector("summary"),"Подробности"+(Number.isFinite(total)?" · "+total+" мс":""));
  changedText(details.querySelector("pre"),JSON.stringify(event,null,2));
}
function chatAtBottom(log) {
  return log.scrollHeight-log.scrollTop-log.clientHeight<4;
}
function updateChatFragment(log) {
  const previous=log.querySelector(".chat-fragment");
  let fragment=null;
  if(chatAtBottom(log)) {
    const top=log.getBoundingClientRect().top;
    const first=Array.from(log.children).find(turn=>turn.getBoundingClientRect().bottom>top);
    if(first&&first!==log.lastElementChild) {
      const bounds=first.getBoundingClientRect(),audio=first.querySelector("audio");
      // Короткий обрывок предыдущей реплики у верхней границы не мешает чтению последних сообщений.
      // При прокрутке вверх реплика сразу возвращается целиком; ее высота не меняется.
      if(bounds.top<top-1&&bounds.bottom-top<96&&!first.contains(document.activeElement)&&(!audio||audio.paused))
        fragment=first;
    }
  }
  if(previous!==fragment){previous?.classList.remove("chat-fragment");fragment?.classList.add("chat-fragment");}
}
function updateVoiceJournal(journal,data) {
  const log=journal.querySelector(".voice-chat"),empty=journal.querySelector(".chat-empty");
  // При временной недоступности шлюза сохраняется уже полученная переписка.
  if(!data.available) {
    empty.hidden=log.childElementCount>0;
    log.hidden=!log.childElementCount;
    changedText(empty,"Журнал временно недоступен.");
    return;
  }
  const device=deviceName(currentDevice()),path="/devices/"+encodeURIComponent(state.selected);
  const events=(Array.isArray(data.events)?data.events:[]).filter(event=>event&&Number.isSafeInteger(event.id)&&event.id>0);
  events.sort((a,b)=>a.id-b.id);
  const keyOf=event=>JSON.stringify([data.status?.started_at||"",event.id,event.time||""]);
  const keys=new Set(events.map(keyOf)),before=Array.from(log.children),previousTop=log.scrollTop;
  const atBottom=chatAtBottom(log);
  const bounds=log.getBoundingClientRect();
  const anchor=atBottom?null:before.find(node=>keys.has(node.dataset.key)&&node.getBoundingClientRect().bottom>bounds.top);
  const anchorTop=anchor?.getBoundingClientRect().top;
  const existing=new Map(before.map(node=>[node.dataset.key,node]));
  for(const node of before)if(!keys.has(node.dataset.key))node.remove();
  for(const [index,event] of events.entries()) {
    const key=keyOf(event),turn=existing.get(key)||createVoiceTurn(key);
    updateVoiceTurn(turn,event,device,path);
    if(log.children[index]!==turn)log.insertBefore(turn,log.children[index]||null);
  }
  empty.hidden=events.length>0;
  changedText(empty,"Журнал пока пуст.");
  log.hidden=!events.length;
  if(atBottom)log.scrollTop=log.scrollHeight;
  else if(anchor?.isConnected)log.scrollTop=previousTop+anchor.getBoundingClientRect().top-anchorTop;
  else log.scrollTop=previousTop;
  updateChatFragment(log);
}
async function voiceSnapshot(path,journal) {
  const revision=journal?String(Number(journal.dataset.snapshot||0)+1):"";
  if(journal)journal.dataset.snapshot=revision;
  const data=await api(path+"/voice");
  if(journal?.isConnected&&journal.dataset.snapshot===revision) {
    updateVoiceOverview(data);updateVoiceJournal(journal,data);
  }
  return data;
}
async function refreshVoice(manual=false) {
  const journal=$("voice-journal");
  if(!journal||journal.dataset.refreshing==="1")return;
  journal.dataset.refreshing="1";
  try {
    const data=await voiceSnapshot("/devices/"+encodeURIComponent(state.selected),journal);
    if(manual&&journal.isConnected)updateVoiceConfiguration($("voice-configuration"),data.configuration);
  }
  finally{journal.dataset.refreshing="0";}
}
function renderVoice(data) {
  const overview=renderVoiceOverview(data);
  const configuration=card("Распознавание и озвучивание"),details=el("div");
  configuration.id="voice-profile";
  details.id="voice-configuration";
  updateVoiceConfiguration(details,data.configuration);
  configuration.append(details);
  if(data.presets?.length) {
    const select=el("select");select.setAttribute("aria-label","Профиль моделей");
    for(const preset of data.presets) {const option=el("option","",preset.label);option.value=preset.id;select.append(option);}
    const notice=el("div","notice");notice.setAttribute("role","status");
    const path="/devices/"+encodeURIComponent(state.selected);
    const b=button("Применить","primary",async()=>{
      b.disabled=true;
      try {
        await api(path+"/voice-preset",{preset:select.value});
        if(notice.isConnected) {
          updateVoiceJob({state:"queued"},notice,b);watchVoiceJob(path,notice,b,details);
        }
      } catch(error) {
        if(notice.isConnected){showNotice(notice,displayError(error),true);b.disabled=false;}
      }
    });
    configuration.append(settingRow("Профиль моделей","Применение перезапускает голосовую службу",select,b));
    configuration.append(notice);
    if(updateVoiceJob(data.job,notice,b))watchVoiceJob(path,notice,b,details);
  } else configuration.append(el("p","muted","Доступные для переключения профили не настроены."));
  const journal=card("Журнал голосовых запросов"),log=el("div","voice-chat"),empty=el("p","muted chat-empty");
  journal.id="voice-journal";
  log.tabIndex=0;log.setAttribute("role","log");log.setAttribute("aria-label","Переписка с колонкой");
  log.addEventListener("scroll",()=>updateChatFragment(log),{passive:true});
  log.addEventListener("toggle",()=>updateChatFragment(log),true);
  journal.append(log,empty);updateVoiceJournal(journal,data);
  requestAnimationFrame(()=>{if(log.isConnected){log.scrollTop=log.scrollHeight;updateChatFragment(log);}});
  const grid=el("div","voice-grid");grid.append(overview,configuration,journal);return [grid];
}
function renderMusic(data) {
  const c=card("Музыкальные сервисы");
  c.append(row("Музыкальный портал",status(data.available?"Доступен":"Недоступен",data.available,!data.available)));
  const d=currentDevice();
  for(const [key,name] of [["yandex","Яндекс Музыка"],["vk","VK Музыка"]]) {
    const connected=!!data.providers?.[key],controls=el("div","music-controls");
    controls.append(status(connected?"Подключён":data.available?"Не подключён":"Нет данных",connected));
    if(connected) controls.append(button("Отключить","secondary",()=>confirmMusicDisconnect(d,key,name)));
    c.append(row(name,controls));
  }
  c.append(el("p","muted","Подключение аккаунта выполняется через QR-код на экране «Сервисы» колонки."));
  return c;
}
function confirmMusicDisconnect(d,key,name) {
  $("confirm-title").textContent="Отключить "+name+"?";
  $("confirm-text").textContent="Аккаунт будет отключён от колонки "+deviceName(d)+". Для повторного входа потребуется QR-код на дисплее колонки.";
  $("confirm-action").textContent="Отключить";
  const dialog=$("confirm-dialog");dialog.showModal();
  dialog.addEventListener("close",async()=>{
    if(dialog.returnValue!=="confirm") return;
    try { await api("/devices/"+encodeURIComponent(d.device_id)+"/music-disconnect",{provider:key});showNotice($("global-notice"),name+" отключена.");await render(); }
    catch(error) { showNotice($("global-notice"),displayError(error),true); }
  },{once:true});
}
function renderDiagnostics(data,d) {
  const c=card("Проверка соединений");
  for(const item of data) {
    const r=row(item.name,status(item.available?"Доступно":"Недоступно",item.available,!item.available));
    r.querySelector(".row-label").append(el("small","",item.detail));c.append(r);
  }
  c.append(row("Последний снимок",dt(d.updated_at)),row("Изменения настроек",d.pending?"Ожидают подтверждения":d.last_result?.saved===false?"Ошибка сохранения":"Нет ожидающих"));
  return c;
}
function openPair() {
  const dialog=$("pair-dialog");$("pair-form").code.value=state.code||"";showNotice($("pair-error"),"");if(!dialog.open)dialog.showModal();
}
window.addEventListener("hashchange",()=>{
  const code=new URLSearchParams(location.hash.slice(1)).get("pair");
  if(!code)return;
  state.code=code;history.replaceState(null,"",location.pathname);
  if(state.session?.role==="owner")openPair();
  else if(!state.session)authMode(state.register);
});
$("pair-open").addEventListener("click",openPair);
$("pair-cancel").addEventListener("click",()=>$("pair-dialog").close());
$("pair-form").addEventListener("submit",async event=>{
  event.preventDefault();const f=event.currentTarget,b=f.querySelector("button[type=submit]");b.disabled=true;
  try {
    const result=await api("/pair",{code:f.code.value.trim().toUpperCase()});
    state.selected=result.device;state.code=null;$("pair-dialog").close();
    state.session=await api("/session");await workspace();
    showNotice($("global-notice"),"Колонка привязана к аккаунту.");
  } catch(error){showNotice($("pair-error"),displayError(error),true);}
  finally{b.disabled=false;}
});
$("logout").addEventListener("click",async()=>{
  try{await api("/logout",{});showAuth();authMode(false);}
  catch(error){showNotice($("global-notice"),displayError(error),true);}
});
$("password-open").addEventListener("click",()=>{
  $("password-form").reset();showNotice($("password-error"),"");$("password-dialog").showModal();
});
$("password-cancel").addEventListener("click",()=>$("password-dialog").close());
$("password-form").addEventListener("submit",async event=>{
  event.preventDefault();const f=event.currentTarget,b=f.querySelector("button[type=submit]");
  if(f.password.value!==f.repeat.value){showNotice($("password-error"),"Новые пароли не совпадают.",true);return;}
  b.disabled=true;
  try{
    state.session=await api("/password",{current:f.current.value,password:f.password.value});
    f.reset();$("password-dialog").close();showNotice($("global-notice"),"Пароль изменён.");
  }catch(error){showNotice($("password-error"),displayError(error),true);}
  finally{b.disabled=false;}
});
$("refresh").addEventListener("click",()=>reloadDevices());
window.addEventListener("resize",()=>{const log=$("voice-journal")?.querySelector(".voice-chat");if(log)updateChatFragment(log);});
setInterval(async()=>{
  if(!state.session||!state.selected) return;
  const before=currentDevice();
  try {
    const devices=await api("/devices");
    const signature=list=>JSON.stringify(list.map(item=>[item.device_id,deviceName(item),item.online]));
    const sidebarChanged=signature(devices)!==signature(state.devices);
    state.devices=devices;if(sidebarChanged)renderSidebar();
    const after=currentDevice();
    if(!after){state.selected=devices[0]?.device_id||null;state.tab="overview";renderSidebar();await render();return;}
    if(state.tab==="firmware") {
      await refreshFirmware();
    } else if(state.tab==="voice") {
      await refreshVoice();
    } else if(before?.pending&&!after?.pending||before?.online!==after?.online) {
      if(before?.pending&&!after?.pending) showNotice($("global-notice"),after.last_result?.saved?"Настройка сохранена на колонке.":"Колонка не сохранила изменение.",!after.last_result?.saved);
      if(!document.activeElement?.matches("input,select")) await render();
    } else if(state.tab==="overview"&&before?.updated_at!==after?.updated_at) await render();
  } catch(error){if(error.message==="session_required")showAuth();}
},5000);
(async()=>{
  try{state.session=await api("/session");await workspace();}
  catch{showAuth();authMode(false);}
})();
