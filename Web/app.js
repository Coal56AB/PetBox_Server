"use strict";
const $ = id => document.getElementById(id);
// Тема интерфейса сохраняется в браузере.
const themeStorage = "petbox-theme";
const themeButtons = document.querySelectorAll(".theme-toggle");
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const label = theme === "dark" ? "Включить светлую тему" : "Включить тёмную тему";
  for (const button of themeButtons) {
    button.title = label;
    button.setAttribute("aria-label", label);
  }
}
let initialTheme = "light";
try { if (localStorage.getItem(themeStorage) === "dark") initialTheme = "dark"; } catch {}
applyTheme(initialTheme);
for (const button of themeButtons) button.addEventListener("click", () => {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(theme);
  try { localStorage.setItem(themeStorage, theme); } catch {}
});
const initialPair=new URLSearchParams(location.hash.slice(1));
const state = {session:null, devices:[], selected:null, tab:"overview", register:initialPair.has("pair")&&initialPair.get("register")==="1", code:initialPair.get("pair"), revision:0, firmwareRevision:0, alarmEditing:new Map(), settingWatches:new Map(), settingPanels:new Map(), settingFeedback:new Map(), settingDrafts:new Map(), interactionCleanup:null, partnerRefresh:null, partnerCancels:new Map()};
if (location.hash) history.replaceState(null,"",location.pathname);
const errors = {
  bad_account:"Логин должен содержать 3–48 латинских букв, цифр, точек или дефисов. Пароль — от 8 символов.",
  bad_credentials:"Неверный логин или пароль.", account_exists:"Этот логин уже занят.", rate_limit:"Слишком много попыток. Попробуйте позже.",
  bad_code:"Проверьте код с дисплея.", pair_code:"Код истёк или уже использован. Получите новый код на колонке.",
  already_bound:"К вашему аккаунту уже привязана колонка.", device_owned:"Эта колонка привязана к другому аккаунту.",
  pending:"Подождите, пока колонка сохранит предыдущую настройку.", no_snapshot:"Колонка ещё не передала настройки.",
  unsupported_setting:"Эта настройка пока недоступна на колонке.", bad_setting:"Проверьте значение настройки.",
  clock_automatic:"Сначала выключите автоматическое время.",
  session_required:"Войдите снова.", unavailable:"Не удалось связаться с сервером.", forbidden:"Недостаточно прав.",
  bad_firmware:"Выберите подписанный файл приложения PetBox (.bin).",
  firmware_variant:"Прошивка предназначена для другого варианта PetBox.",
  firmware_pending:"Колонка ещё обновляется. Дождитесь результата.",
  firmware_cancel_unavailable:"Обновление уже началось или сменилось.",
  bad_firmware_job:"Задание изменилось. Обновите страницу.",
  body_size:"Файл превышает допустимый размер.",
  pair_inactive:"Другая колонка ещё не подключена.",invalid_text:"Введите сообщение.",message_too_long:"Сообщение слишком длинное.",
  not_configured:"Служба ещё не настроена.",chat_unavailable:"Чат временно недоступен.",messages_unavailable:"Отправка сообщений недоступна.",
  no_speech:"Не удалось расслышать. Попробуйте ещё раз.",
  microphone_insecure:"Для микрофона откройте сайт по защищённой ссылке в Chrome или Safari.",
  microphone_unsupported:"Этот браузер не поддерживает голосовой разговор. Откройте ссылку в Chrome или Safari.",
  microphone_audio_unavailable:"Не удалось запустить звук. Обновите страницу или откройте ссылку в Chrome или Safari.",
  microphone_permission_timeout:"Браузер не включил микрофон. Проверьте настройки сайта рядом с адресом → Микрофон → Разрешить.",
  NotAllowedError:"Откройте настройки сайта рядом с адресом → Микрофон → Разрешить. Проверьте разрешение микрофона у браузера в настройках телефона. Если пункта нет, откройте ссылку в Chrome или Safari.",
  SecurityError:"Микрофон заблокирован. Разрешите его в настройках сайта или откройте ссылку в Chrome или Safari.",
  NotFoundError:"Микрофон не найден. Проверьте, доступен ли он устройству.",
  NotReadableError:"Не удалось включить микрофон. Закройте другие приложения, которые могут его использовать.",
  AbortError:"Микрофон не включился. Попробуйте ещё раз.",
  InvalidStateError:"Вернитесь на страницу и попробуйте ещё раз.",
  invalid_wav:"Не удалось передать запись. Попробуйте ещё раз.",phrase_too_long:"Запишите более короткую фразу.",chat_timeout:"Питомец пока не ответил. Попробуйте ещё раз.",stt_failed:"Не удалось распознать речь. Попробуйте ещё раз."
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
async function api(path, body, signal, keepalive=false) {
  const options={cache:"no-store",credentials:"same-origin",headers:{}};
  if(signal)options.signal=signal;
  if(keepalive)options.keepalive=true;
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
const recentStorage="petbox-recent-accounts";
const recentAccounts=el("section","recent-accounts");
let recentFallback=[],recentStorageUnavailable=false;
recentAccounts.hidden=true;
$("auth-form").before(recentAccounts);
function readRecentAccounts() {
  if(recentStorageUnavailable)return recentFallback;
  try {
    const saved=JSON.parse(localStorage.getItem(recentStorage));
    if(!Array.isArray(saved))return [];
    const accounts=[];
    for(const entry of saved) {
      if(!entry||typeof entry.login!=="string"||!/^[A-Za-z0-9._-]{3,48}$/.test(entry.login)||accounts.some(item=>item.login===entry.login))continue;
      accounts.push({login:entry.login,role:["admin","owner"].includes(entry.role)?entry.role:null});
      if(accounts.length===4)break;
    }
    return accounts;
  } catch{return recentFallback;}
}
function writeRecentAccounts(accounts) {
  recentFallback=accounts.slice(0,4);
  try{localStorage.setItem(recentStorage,JSON.stringify(recentFallback));}
  catch{recentStorageUnavailable=true;}
}
function rememberAccount(session) {
  const entry={login:session.login,role:session.role};
  writeRecentAccounts([entry,...readRecentAccounts().filter(item=>item.login!==entry.login)]);
}
function renderRecentAccounts() {
  const accounts=readRecentAccounts();recentAccounts.replaceChildren();
  recentAccounts.hidden=state.register||!accounts.length;if(recentAccounts.hidden)return;
  recentAccounts.append(el("small","recent-heading","Недавние аккаунты"));
  const list=el("div","recent-list");
  for(const entry of accounts) {
    const item=el("div","recent-account"),choose=button("","recent-choose",()=>{
      const form=$("auth-form");form.login.value=entry.login;form.password.value="";form.password.focus();showNotice($("auth-error"),"");
    });
    const name=el("strong","",entry.login);choose.append(name);
    if(entry.role)choose.append(el("small","",entry.role==="admin"?"Администратор":"Владелец"));
    const remove=button("×","recent-remove",()=>{
      writeRecentAccounts(readRecentAccounts().filter(item=>item.login!==entry.login));renderRecentAccounts();
    });
    remove.setAttribute("aria-label","Удалить сохранённый аккаунт "+entry.login);
    item.append(choose,remove);list.append(item);
  }
  recentAccounts.append(list);
}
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
  state.interactionCleanup?.();state.interactionCleanup=null;state.partnerRefresh=null;
  state.session=null; state.selected=null; state.devices=[]; state.tab="overview"; state.revision++;
  state.alarmEditing.clear();state.settingWatches.clear();state.settingPanels.clear();state.settingFeedback.clear();state.settingDrafts.clear();
  if($("link-dialog").open)$("link-dialog").close();
  try {sessionStorage.removeItem(viewStorage);} catch {}
  $("workspace").hidden=true; $("auth").hidden=false;
  $("auth-form").reset(); showNotice($("auth-error"),"");
}
function authMode(register) {
  state.register=register;
  $("auth-title").textContent=register?"Создать аккаунт":"Вход в PetBox";
  $("auth-description").textContent=state.code?(register?"Создайте аккаунт, чтобы привязать колонку.":"Войдите, чтобы завершить привязку колонки."):"Управляйте своей колонкой с любого устройства.";
  $("auth-submit").textContent=register?"Зарегистрироваться":"Войти";
  $("auth-switch").textContent=register?"Уже есть аккаунт? Войти":"Создать аккаунт";
  $("auth-form").password.autocomplete=["current-password","new-password"][Number(register)];
  renderRecentAccounts();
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
  rememberAccount(state.session);
  $("auth").hidden=true; $("workspace").hidden=false;
  $("account-name").textContent=state.session.login; $("account-avatar").textContent=state.session.login[0].toUpperCase();
  $("account-role").textContent=state.session.role==="admin"?"Администратор":"Владелец";
  $("pair-open").hidden=state.session.role!=="owner"||!!state.session.device;
  restoreView();
  await reloadDevices();
  if(state.code&&state.session.role==="owner") openPair();
  else showPortalLink();
}
function showPortalLink() {
  if(state.session?.role!=="owner"||$("pair-dialog").open||$("link-dialog").open)return;
  const key="petbox-link-saved:"+state.session.login;
  try {if(localStorage.getItem(key))return;}catch {}
  $("portal-link").value=location.origin+location.pathname;
  showNotice($("link-notice"),"");
  const dialog=$("link-dialog");dialog.showModal();
}
function rememberPortalLink() {
  if(state.session?.role==="owner")try{localStorage.setItem("petbox-link-saved:"+state.session.login,"1");}catch {}
}
$("link-dialog").addEventListener("cancel",rememberPortalLink);
$("link-close").addEventListener("click",()=>{rememberPortalLink();$("link-dialog").close();});
$("link-copy").addEventListener("click",async()=>{
  const input=$("portal-link");
  try {
    await navigator.clipboard.writeText(input.value);
    showNotice($("link-notice"),"Ссылка скопирована.");
  } catch {
    input.focus();input.select();
    showNotice($("link-notice"),"Адрес выделен. Скопируйте его.");
  }
});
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
const tabs={overview:"Обзор",settings:"Настройки",interaction:"Общение",voice:"Голосовой шлюз",music:"Музыка",firmware:"Прошивка",diagnostics:"Диагностика"};
async function render() {
  state.interactionCleanup?.();state.interactionCleanup=null;state.partnerRefresh=null;
  for(const panel of document.querySelectorAll(".settings-group"))state.settingPanels.set(panel.dataset.key,panel.open);
  const revision=++state.revision,d=currentDevice(),content=$("content"),admin=state.session.role==="admin";
  if(!Object.hasOwn(tabs,state.tab)||(!admin&&!["overview","settings","interaction"].includes(state.tab)))state.tab="overview";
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
  const visibleTabs=admin?Object.keys(tabs):["overview","interaction","settings"];
  for(const key of visibleTabs) {
    const title=tabs[key];
    nav.append(button(title,"tab"+(state.tab===key?" selected":""),()=>{state.tab=key;showNotice($("global-notice"),"");render();}));
  }
  if(state.tab==="overview") return content.replaceChildren(renderOverview(d));
  if(state.tab==="settings") {
    content.replaceChildren(renderSettings(d));
    if(d.pending&&!state.settingWatches.has(d.device_id))watchSetting(d.device_id,devicePath("settings"),d.pending.id);
    return;
  }
  content.replaceChildren(empty("Загрузка…","Загружаем данные."));
  try {
    const data=await api(devicePath(state.tab)); if(revision!==state.revision) return;
    if(state.tab==="voice") content.replaceChildren(...renderVoice(data));
    if(state.tab==="interaction") content.replaceChildren(renderInteraction(data,d));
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
  installed:"Обновление установлено", failed:"Не удалось обновить", rollback:"Восстановлена предыдущая прошивка",
  canceled:"Обновление отменено"
};
const firmwareFailures={
  offline:"Нет подключения к Wi-Fi", clock:"Не установлено время", timeout:"Истекло время загрузки",
  download:"Ошибка скачивания", variant:"Другой вариант PetBox", image:"Ошибка проверки образа",
  storage:"Ошибка записи", rollback:"Ошибка запуска", version_mismatch:"Колонка сообщила другую версию"
};
async function cancelFirmware(job,info,form,notice,control) {
  if(form.dataset.canceling==="1")return;
  const device=form.dataset.device;
  ++state.firmwareRevision;form.dataset.canceling="1";control.disabled=true;
  control.textContent="Отменяю…";showNotice(notice,"");
  const path="/devices/"+encodeURIComponent(device)+"/firmware-cancel";
  try {
    const result=await api(path,{id:job.id});
    if(info.isConnected&&state.selected===device)updateFirmwareView(result,info,form,notice);
  } catch(error) {
    if(info.isConnected&&state.selected===device) {
      showNotice(notice,displayError(error),true);
      try {
        const fresh=await api("/devices/"+encodeURIComponent(device)+"/firmware");
        if(info.isConnected&&state.selected===device)updateFirmwareView(fresh,info,form,notice);
      } catch {}
    }
  } finally {
    form.dataset.canceling="0";
    if(control.isConnected) {control.disabled=false;control.textContent="Отменить обновление";}
  }
}
function updateFirmwareView(data,info,form,cancelNotice) {
  const {current,job}=data, active=job&&["waiting","downloading","restarting"].includes(job.status);
  info.replaceChildren();
  if(job) {
    const indicator=status(firmwareStates[job.status]||"Неизвестно",
      job.status==="installed",["failed","rollback"].includes(job.status));
    indicator.classList.add("firmware-status");
    const statusRow=el("div","firmware-status-row");statusRow.append(indicator);
    if(job.status==="waiting") {
      const cancel=button("Отменить обновление","secondary",()=>cancelFirmware(job,info,form,cancelNotice,cancel));
      statusRow.append(cancel);
    }
    info.append(statusRow);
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
  if(job) info.append(row("Загруженная версия",job.version),
    row("Вариант загруженного файла",job.variant==="petbox_gift"?"Подарочная":"Обычная"),row("Отправлено",dt(job.requested_at)));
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
  info.id="firmware-info";
  const cancelNotice=el("p","notice");cancelNotice.id="firmware-cancel-notice";cancelNotice.hidden=true;
  cancelNotice.setAttribute("role","status");overview.append(info,cancelNotice);
  const upload=card("Новая прошивка"),form=el("form","firmware-form");
  form.id="firmware-form";form.dataset.device=d.device_id;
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
      showNotice(cancelNotice,"");updateFirmwareView(result,info,form,cancelNotice);
    } catch(error) {showNotice(notice,displayError(error),true);}
    finally {
      form.dataset.uploading="0";input.disabled=form.dataset.pending==="1";
      submit.disabled=input.disabled||!input.files.length;
      choose.disabled=input.disabled;
    }
  });
  updateFirmwareView(data,info,form,cancelNotice);
  return [overview,upload];
}
async function refreshFirmware() {
  const info=$("firmware-info"),form=$("firmware-form"),notice=$("firmware-cancel-notice"),revision=++state.firmwareRevision;
  if(!info||!form||!notice||form.dataset.uploading==="1"||form.dataset.canceling==="1")return;
  const data=await api(devicePath("firmware"));
  if(revision===state.firmwareRevision&&state.tab==="firmware"&&info.isConnected&&form.dataset.uploading!=="1"&&form.dataset.canceling!=="1")
    updateFirmwareView(data,info,form,notice);
}
function renderOverview(d) {
  const grid=el("div","overview"),hero=card();hero.classList.add("hero");
  const title=el("div");title.append(el("h2","",d.online?"Колонка на связи":"Колонка не на связи"),el("p","muted","Последнее обновление: "+dt(d.updated_at)));
  const face=el("div","hero-display");face.setAttribute("aria-hidden","true");
  if(d.values?.face_palette&&d.values?.pet_shape)face.append(facePreview(d.values.pet_shape,d.values.face_palette));
  else face.append(el("span","pet-icon"));
  hero.append(title,face);grid.append(hero);
  const c=card("Основные настройки"),m=el("div","metrics"),v=d.values;
  if(v) m.append(metric("Громкость",volumeLevel(v.volume)+" / 10"),metric("Яркость",v.brightness+"%"),metric("Чувствительность",v.sensitivity+"%"));
  else m.append(el("p","muted","Колонка ещё не передала настройки."));
  c.append(m,button("Открыть настройки","secondary",()=>{state.tab="settings";render();}));grid.append(c);
  const connection=card("Удалённый доступ");
  connection.append(row("Изменения",d.pending?"Ещё не сохранены":"Нет новых изменений"));
  if(state.session.role==="admin") { connection.append(row("Владелец",d.owner||"Не привязан"),row("ID устройства",d.device_id)); if(d.owner) connection.append(button("Отвязать аккаунт","secondary",()=>confirmUnbind(d))); }
  grid.append(connection);

  return grid;
}
function renderInteraction(data,d) {
  const content=el("div","content"),chat=card("Чат с питомцем"),log=el("div","interaction-log"),path="/devices/"+encodeURIComponent(d.device_id)+"/";
  const partner=renderPartnerMessages(data.messages,d,path),messages=partner.card;
  state.partnerRefresh=partner.refresh;
  const voice=new BrowserVoice();let disposed=false,mode="idle",callActive=false,callId=0,request=null,rejected=0,noise=.003,startAttempt=null;
  function message(text,user,audio) {
    const bubble=el("div","interaction-message"+(user?" user":""));
    bubble.append(el("small","",user?"Вы":deviceName(d)),el("p","",text));
    if(audio) {
      let playing=false;
      const replay=button("Прослушать ответ","secondary voice-replay",()=>playing?voice.stopPlayback():play());
      const playback=el("small","playback-status");playback.setAttribute("role","status");playback.hidden=true;
      const finished=()=>{playing=false;replay.textContent="Прослушать ответ";playback.hidden=true;};
      const play=async()=>{
        const atEnd=log.scrollHeight-log.scrollTop-log.clientHeight<8;
        replay.disabled=true;playback.hidden=true;
        try {
          playing=await voice.play(audio,finished);
          if(playing){replay.textContent="Остановить звук";playback.textContent="Питомец говорит";playback.hidden=false;}
        }catch{finished();playback.textContent="Не удалось воспроизвести. Попробуйте ещё раз.";playback.hidden=false;}
        finally{
          replay.disabled=false;
          if(atEnd&&bubble===log.lastElementChild)log.scrollTop=log.scrollHeight;
        }
      };
      bubble.append(playback,replay);
    }
    log.append(bubble);
    log.scrollTop=log.scrollHeight;
  }
  for(const item of data.history||[]){message(item.question,true);message(item.answer,false);}
  chat.append(log);
  if(data.chat_available) {
    const form=el("form","interaction-form chat-compose"),input=el("textarea"),send=el("button","primary","Отправить"),notice=el("p","notice"),actions=el("div","chat-actions");
    const talk=button("Начать разговор","primary talk-button",startConversation);
    const end=button("Завершить разговор","danger end-conversation",()=>endConversation());
    const panel=el("div","conversation-panel"),indicator=el("div","conversation-indicator"),status=el("div","conversation-status");
    indicator.setAttribute("aria-hidden","true");status.setAttribute("role","status");status.setAttribute("aria-live","polite");panel.append(indicator,status,end);
    send.className="secondary";
    input.required=true;input.maxLength=1536;input.placeholder="Напишите питомцу";input.setAttribute("aria-label","Сообщение питомцу");send.type="submit";notice.hidden=true;
    notice.setAttribute("role","status");actions.append(talk,send);form.append(input,panel,notice,actions);chat.append(form);
    function setMode(next) {
      mode=next;const busy=next!=="idle";
      input.hidden=busy;
      input.disabled=send.disabled=busy;actions.hidden=busy;
      panel.hidden=!busy;panel.dataset.mode=next;end.hidden=!callActive;indicator.hidden=!callActive;
      log.hidden=messages.hidden=callActive;chat.querySelector("h2").textContent=callActive?"Разговор с питомцем":"Чат с питомцем";
      status.textContent=({permission:"Включаю микрофон…",listening:"Слушаю",sending:"Отвечаю…",speaking:"Питомец говорит","text-sending":"Питомец отвечает…"})[next]||"";
      log.scrollTop=log.scrollHeight;
    }
    function current(id) {return !disposed&&callActive&&callId===id;}
    function clearStartAttempt(attempt=startAttempt) {
      if(!attempt)return;
      clearTimeout(attempt.hint);clearTimeout(attempt.timeout);
      if(startAttempt===attempt)startAttempt=null;
    }
    function endConversation(error="") {
      if(callActive)cancelPartner(d.device_id,path);
      callActive=false;++callId;clearStartAttempt();request?.abort();request=null;voice.cancel();voice.stopPlayback();setMode("idle");
      partner.refresh();
      if(error) {
        showNotice(notice,error,true);
        requestAnimationFrame(()=>{if(!disposed)form.scrollIntoView({block:"nearest"});});
      }
    }
    function startConversation() {
      if(callActive)return;
      for(const audio of messages.querySelectorAll("audio"))audio.pause();
      callActive=true;rejected=0;noise=.003;showNotice(notice,"");setMode("permission");listen(++callId);
      requestAnimationFrame(()=>{if(callActive)panel.scrollIntoView({block:"nearest"});});
    }
    async function listen(id) {
      if(!current(id))return;
      let detector=null;
      const attempt={hint:setTimeout(()=>{if(current(id))status.textContent="Разрешите микрофон в браузере";},5000),
        timeout:setTimeout(()=>{if(current(id))endConversation(errors.microphone_permission_timeout);},25000)};
      startAttempt=attempt;
      try {
        const recording=await voice.start((samples,rate)=>{
          if(!current(id)||mode!=="listening")return;
          detector ||= new VoiceActivity(rate,noise);
          const phrase=detector.frame(samples);
          if(phrase){noise=detector.noise;processPhrase(id,phrase,rate);}
        },()=>{if(current(id))endConversation("Микрофон отключён. Начните разговор снова.");});
        if(recording&&current(id))setMode("listening");
      } catch(error) {
        if(current(id))endConversation(errors[error.name]||displayError(error));
      } finally{clearStartAttempt(attempt);}
    }
    async function processPhrase(id,phrase,rate) {
      if(!current(id)||mode!=="listening")return;
      setMode("sending");voice.pause();
      const controller=new AbortController();request=controller;
      let timedOut=false;
      const timeout=setTimeout(()=>{timedOut=true;controller.abort();},130000);
      let result;
      try {
        if(!await waitPartnerCancel(d.device_id,path))throw new Error("chat_unavailable");
        if(!current(id))return;
        result=await api(path+"chat-voice",{audio:voiceWav(phrase,rate)},controller.signal);
      } catch(error) {
        if(!current(id))return;
        if(error.message==="no_speech"&&++rejected<3){listen(id);return;}
        endConversation(timedOut?errors.chat_timeout:displayError(error));return;
      } finally {
        clearTimeout(timeout);if(request===controller)request=null;
      }
      if(!current(id))return;
      rejected=0;message(result.question,true);message(result.answer,false,result.audio);
      if(!result.audio){endConversation(result.ended?"":"Голосовой ответ недоступен. Ответ сохранён в чате.");return;}
      setMode("speaking");
      try {
        await new Promise((resolve,reject)=>{voice.play(result.audio,resolve).then(playing=>{if(!playing)resolve();},reject);});
      } catch(error){if(current(id))endConversation("Не удалось воспроизвести ответ. Попробуйте ещё раз.");return;}
      if(current(id)){if(result.ended)endConversation();else listen(id);}
    }
    function onVisibility() {
      if(!document.hidden)return;
      if(callActive)endConversation();else voice.stopPlayback();
    }
    document.addEventListener("visibilitychange",onVisibility);
    state.interactionCleanup=()=>{if(callActive)cancelPartner(d.device_id,path);disposed=true;callActive=false;++callId;clearStartAttempt();request?.abort();voice.dispose();partner.pauseAudio();document.removeEventListener("visibilitychange",onVisibility);};
    setMode("idle");
    form.addEventListener("submit",async event=>{
      event.preventDefault();const text=input.value.trim();if(!text||mode!=="idle")return;
      voice.stopPlayback();setMode("text-sending");showNotice(notice,"");
      try {
        if(!await waitPartnerCancel(d.device_id,path))throw new Error("chat_unavailable");
        if(disposed)return;
        const result=await api(path+"chat",{text});if(!disposed){message(text,true);message(result.answer,false);input.value="";partner.refresh();requestAnimationFrame(()=>{if(!disposed)form.scrollIntoView({block:"nearest"});});}
      }
      catch(error){if(!disposed)showNotice(notice,displayError(error),true);}
      finally{if(!disposed)setMode("idle");}
    });
  } else {chat.append(el("p","muted","Чат пока недоступен."));state.interactionCleanup=partner.pauseAudio;}
  content.append(chat,messages);
  requestAnimationFrame(()=>{log.scrollTop=log.scrollHeight;partner.refresh();});return content;
}
function cancelPartner(device,path) {
  const previous=state.partnerCancels.get(device);
  if(previous&&!previous.done)return previous.promise;
  const entry={done:false};
  entry.promise=api(path+"chat-cancel",{},undefined,true).then(()=>{
    entry.done=true;if(state.partnerCancels.get(device)===entry)state.partnerCancels.delete(device);return true;
  },()=>{entry.done=true;return false;});
  state.partnerCancels.set(device,entry);return entry.promise;
}
async function waitPartnerCancel(device,path) {
  const entry=state.partnerCancels.get(device);
  if(!entry||await entry.promise)return true;
  return cancelPartner(device,path);
}
function renderPartnerMessages(data,d,path) {
  const section=card("Переписка с партнёром"),log=el("div","partner-log"),emptyMessage=el("p","muted partner-empty","Сообщений пока нет.");
  const older=button("Предыдущие сообщения","secondary partner-older",()=>load(true));
  const form=el("form","interaction-form partner-compose"),input=el("textarea"),send=el("button","primary","Отправить"),notice=el("p","notice");
  const connection=el("p","muted partner-connection");
  let paired=!!data?.paired,available=!!data?.available,loading=false,cursor=null,initialized=false,sending=false,refreshAgain=false;
  const bubbles=new Map();
  input.required=true;input.placeholder="Текст сообщения";input.setAttribute("aria-label","Сообщение партнёру");
  send.type="submit";notice.hidden=true;notice.setAttribute("role","status");older.hidden=true;
  form.append(input,send);section.append(connection,older,log,emptyMessage,form,notice);
  function setPair(connected,reachable=true) {
    paired=connected;available=reachable;form.hidden=!paired;log.hidden=!paired;older.hidden=!paired||cursor===null;
    emptyMessage.hidden=!paired||bubbles.size>0;
    connection.hidden=paired;
    connection.textContent=reachable?"Другая колонка ещё не подключена.":"Переписка пока недоступна.";
  }
  function audioPlayer(item) {
    const player=el("div","partner-audio-player"),audio=el("audio"),progress=el("progress","partner-audio-progress"),time=el("small","partner-audio-time");
    const error=el("small","partner-audio-error"),play=button("▶","partner-audio-toggle",toggle);
    audio.preload="none";audio.hidden=true;progress.setAttribute("aria-label","Ход воспроизведения");
    error.hidden=true;error.setAttribute("role","status");
    let active=false,attempt=0;
    const format=seconds=>Math.floor(seconds/60)+":"+pad(seconds%60);
    function update() {
      const duration=Number.isFinite(audio.duration)&&audio.duration>0?audio.duration:item.duration_ms/1000;
      const total=duration>0?format(Math.ceil(duration)):"—:—";
      const position=Math.floor(audio.currentTime||0),playing=active||!audio.paused;
      progress.max=duration>0?duration:1;progress.value=audio.currentTime||0;
      time.textContent=playing||(audio.currentTime>0&&!audio.ended)?format(position)+"/"+total:total;
      play.textContent=playing?"Ⅱ":"▶";play.setAttribute("aria-label",playing?"Приостановить голосовое":"Прослушать голосовое");
    }
    function failed() {
      active=false;audio.pause();error.textContent="Не удалось воспроизвести. Попробуйте ещё раз.";error.hidden=false;update();
    }
    async function toggle() {
      if(active||!audio.paused){++attempt;active=false;audio.pause();update();return;}
      for(const other of log.querySelectorAll("audio"))if(other!==audio)other.pause();
      active=true;error.hidden=true;const current=++attempt;update();
      if(!audio.hasAttribute("src"))audio.src="/web/api"+path+"message-audio/"+encodeURIComponent(item.id);
      else if(audio.error)audio.load();
      try {await audio.play();}
      catch(error){if(current===attempt&&error.name!=="AbortError")failed();}
    }
    audio.addEventListener("loadedmetadata",update);
    audio.addEventListener("timeupdate",update);
    audio.addEventListener("play",update);
    audio.addEventListener("pause",()=>{active=false;update();});
    audio.addEventListener("ended",()=>{active=false;update();});
    audio.addEventListener("error",failed);
    player.append(play,progress,time,error,audio);update();return player;
  }
  function bubbleFor(item) {
    const bubble=el("div","interaction-message partner-message"+(item.outgoing?" user":""));
    const header=el("div","partner-message-meta");header.append(el("small","",item.outgoing?"Вы":"Партнёр"),el("small","",dt(item.created_at)));
    bubble.append(header);
    const reactions={"Сердечко":"💗","Обнимаю":"🤗","Цветок для тебя":"🌷","Целую 😘":"😘"};
    const reaction=item.type==="wish"&&!item.audio_id?reactions[item.text]:null;
    if(reaction)bubble.append(el("span","partner-reaction",reaction));
    if(item.text)bubble.append(el("p","",reaction&&item.text.endsWith(reaction)?item.text.slice(0,-reaction.length).trim():item.text));
    if(item.audio_id) {
      bubble.classList.add("audio");
      if(!item.text)bubble.append(el("p","","Голосовое сообщение"));
      bubble.append(audioPlayer(item));
    }
    return bubble;
  }
  function merge(page,previous=false) {
    const atEnd=log.scrollHeight-log.scrollTop-log.clientHeight<16,anchor=log.scrollHeight-log.scrollTop;
    const incoming=page.messages||[];
    // Если между опросами пришла целая страница новых реплик, заново открывается последняя страница.
    if(!previous&&initialized&&incoming.length>=20&&bubbles.size&&!incoming.some(item=>bubbles.has(item.id))){
      bubbles.clear();log.replaceChildren();initialized=false;
    }
    for(const item of incoming) if(!bubbles.has(item.id)) {
      const bubble=bubbleFor(item);bubbles.set(item.id,{seq:item.seq,bubble});
    }
    const sorted=[...bubbles.values()].sort((a,b)=>a.seq-b.seq);
    for(let i=0;i<sorted.length;i++) {
      if(log.children[i]!==sorted[i].bubble)log.insertBefore(sorted[i].bubble,log.children[i]||null);
    }
    if(previous||!initialized)cursor=page.previous_cursor??null;
    older.hidden=cursor===null;emptyMessage.hidden=bubbles.size>0;
    if(previous)log.scrollTop=Math.max(0,log.scrollHeight-anchor);
    else if(atEnd||!initialized)log.scrollTop=log.scrollHeight;
    initialized=true;
  }
  async function load(previous=false) {
    if(section.hidden||!section.isConnected||!available)return;
    if(loading){if(!previous)refreshAgain=true;return;}
    loading=true;older.disabled=true;
    try {
      const result=await api(path+"messages?limit=20"+(previous&&cursor!==null?"&before="+cursor:""));
      if(!section.isConnected)return;
      if(!paired)setPair(true);
      merge(result,previous);
    }catch(error) {
      if(!section.isConnected)return;
      if(error.message==="pair_inactive"){bubbles.clear();log.replaceChildren();initialized=false;cursor=null;setPair(false);}
      else if(!initialized)showNotice(notice,displayError(error),true);
    }finally{loading=false;older.disabled=false;if(refreshAgain){refreshAgain=false;load(false);}}
  }
  form.addEventListener("submit",async event=>{
    event.preventDefault();const text=input.value.trim();if(!text||sending)return;
    if(new TextEncoder().encode(text).length>96){showNotice(notice,errors.message_too_long,true);return;}
    sending=true;send.disabled=input.disabled=true;
    try {await api(path+"message",{text});input.value="";showNotice(notice,"Сообщение отправлено.");log.scrollTop=log.scrollHeight;await load();log.scrollTop=log.scrollHeight;}
    catch(error){showNotice(notice,displayError(error),true);}
    finally{sending=false;send.disabled=input.disabled=false;}
  });
  setPair(paired,!!data?.available);
  if(paired&&Array.isArray(data.messages)){merge(data);requestAnimationFrame(()=>log.scrollTop=log.scrollHeight);}
  return {card:section,refresh:()=>load(false),pauseAudio:()=>{for(const audio of log.querySelectorAll("audio"))audio.pause();}};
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
  const device=state.selected,path=devicePath("settings");control.disabled=true;
  state.settingDrafts.delete(device+":"+setting);
  state.settingFeedback.set(device,{text:"Отправляем настройку…",kind:"pending"});updateSettingsStatus();
  try {
    const {pending}=await api(path,{setting,value});
    const current=state.devices.find(item=>item.device_id===device);
    if(!current)return false;
    current.pending=pending;
    state.settingFeedback.delete(device);
    if(state.selected===device) {
      if(state.tab!=="settings")showNotice($("global-notice"),"Изменение отправлено. Ждём подтверждение колонки.");
      if(state.tab==="settings")await render();
    }
    if(!state.settingWatches.has(device))watchSetting(device,path,pending.id);
    return true;
  } catch(error) {
    state.settingFeedback.set(device,{text:displayError(error),kind:"error"});
    if(state.selected===device&&state.tab==="settings")await render();
    else showNotice($("global-notice"),displayError(error),true);
    control.disabled=false;return false;
  }
}
async function watchSetting(device,path,id) {
  const watch={started:Date.now()};state.settingWatches.set(device,watch);
  while(state.session&&state.settingWatches.get(device)===watch) {
    try {
      const data=await api(path);
      if(state.settingWatches.get(device)!==watch)return;
      const index=state.devices.findIndex(item=>item.device_id===device);
      if(index===-1)break;
      const previous=state.devices[index];state.devices[index]={...previous,...data};
      if(deviceName(previous)!==deviceName(data)||previous.online!==data.online)renderSidebar();
      if(data.pending?.id!==id) {
        const saved=data.last_result?.id===id&&data.last_result.saved;
        const text=saved?"Настройка сохранена на колонке.":"Колонка не сохранила изменение.";
        state.settingFeedback.set(device,{text,kind:saved?"done":"error",until:Date.now()+6000});
        if(state.selected===device) {
          if(state.tab!=="settings")showNotice($("global-notice"),text,!saved);
          if(["overview","settings"].includes(state.tab))await render();
        }
        break;
      }
    } catch(error){if(error.message==="session_required"){showAuth();break;}}
    if(state.selected===device&&state.tab==="settings")updateSettingsStatus();
    await new Promise(resolve=>setTimeout(resolve,Date.now()-watch.started>15000?3000:750));
  }
  if(state.settingWatches.get(device)===watch)state.settingWatches.delete(device);
}
function settingRow(label,description,input,save) {
  const r=el("div","row setting-row"),caption=el("div","row-label",label),controls=el("div","setting-controls");
  if(description) caption.append(el("small","",description)); controls.append(input);if(save)controls.append(save);r.append(caption,controls);return r;
}
function markPending(row,d,key) {
  if(d.pending?.setting===key)row.classList.add("setting-pending");
  return row;
}
function volumeLevel(percent) { return percent?Math.max(1,Math.round(percent/10)):0; }
function expectedSettings(d) {
  // Снимок остаётся подтверждённым, а редактор показывает ожидаемую команду целиком.
  return d.values&&d.pending?{...d,values:{...d.values,[d.pending.setting]:d.pending.value}}:d;
}
function draftValue(d,setting,field,fallback) {
  if(d.pending?.setting===setting)return fallback;
  const draft=state.settingDrafts.get(d.device_id+":"+setting);
  return draft&&Object.hasOwn(draft,field)?draft[field]:fallback;
}
function saveDraft(d,setting,field,value) {
  const key=d.device_id+":"+setting,draft=state.settingDrafts.get(key)||{};
  draft[field]=value;state.settingDrafts.set(key,draft);
}
function draftInput(d,setting,field,input) {
  input.value=draftValue(d,setting,field,input.value);
  const remember=()=>saveDraft(d,setting,field,input.value);
  input.addEventListener("input",remember);
  input.addEventListener("change",remember);
}
function rangeSetting(d,key,label,description,min,max,step=1,scale=1,suffix="%") {
  const i=el("input","setting-range"+(key==="sleep"?" sleep-range":""));i.type="range";i.min=min;i.max=max;i.step=step;i.value=key==="volume"?volumeLevel(d.values[key]):Math.round(d.values[key]/scale);
  i.setAttribute("aria-label",label);i.disabled=!!d.pending;
  draftInput(d,key,"value",i);
  const caption=()=>key==="sleep"&&Number(i.value)===0?"Никогда":i.value+suffix;
  const output=el("span","range-value"+(key==="sleep"?" sleep-value":""),caption());i.addEventListener("input",()=>output.textContent=caption());
  const initial=i.value;i.addEventListener("change",async()=>{if(!await changeSetting(key,Number(i.value)*scale,i)){i.value=initial;output.textContent=caption();}});
  const r=settingRow(label,description,i);r.querySelector(".setting-controls").append(output);return markPending(r,d,key);
}
function selectSetting(d,key,label,choices) {
  const i=el("select");i.setAttribute("aria-label",label);
  for(const [value,name] of choices){const option=el("option","",name);option.value=value;i.append(option);}
  i.value=d.values[key];i.disabled=!!d.pending;
  i.addEventListener("change",async()=>{if(!await changeSetting(key,Number(i.value),i))i.value=d.values[key];});
  return markPending(settingRow(label,"",i),d,key);
}
const settingNames={volume:"громкость",brightness:"яркость",sensitivity:"чувствительность",sleep:"сон",sounds:"звуки питомца",dnd:"режим «Не беспокоить»",temperament:"характер",pet_name:"имя питомца",clock:"часовой пояс и режим времени",clock_time:"дату и время",face_palette:"цвета питомца",weather_place:"место прогноза"};
function updateSettingsStatus(node=null,d=currentDevice()) {
  const status=node||document.querySelector(".settings-status");if(!status||!d)return;
  const feedback=state.settingFeedback.get(d.device_id),watch=state.settingWatches.get(d.device_id);
  let text="",kind="";
  if(!d.online){text=d.pending?"Колонка не на связи. Изменение ждёт подключения.":"Колонка не на связи.";kind="offline";}
  else if(d.pending) {
    const name=settingNames[d.pending.setting]||(d.pending.setting.startsWith("alarm_")?"будильник":"настройку");
    text=watch&&Date.now()-watch.started>5000?"Ждём подтверждение колонки…":("Колонка применяет "+name+"…");kind="pending";
  } else if(feedback&&(!feedback.until||feedback.until>Date.now()||feedback.kind==="error")) {
    ({text,kind}=feedback);
  } else if(d.last_result&&!d.last_result.saved){text="Колонка не сохранила последнее изменение.";kind="error";}
  status.hidden=!text;status.textContent=text;status.dataset.state=kind;
}
function settingsGroup(section,d,key) {
  const group=el("details","card settings-group"),summary=el("summary"),title=section.querySelector("h2"),panelKey=d.device_id+":"+key;
  summary.append(title);group.append(summary,...section.children);
  const groups={sound:["volume","brightness","sensitivity","sounds","dnd"],pet:["pet_name","pet_gender","sleep","temperament"],palette:["face_palette"],weather:["weather_place"]};
  group.dataset.key=panelKey;group.open=state.settingPanels.get(panelKey)||groups[key].includes(d.pending?.setting);
  group.addEventListener("toggle",()=>{if(group.isConnected)state.settingPanels.set(panelKey,group.open);});return group;
}
function renderSettings(d) {
  d=expectedSettings(d);
  const list=el("div","content");
  const status=el("div","settings-status");status.setAttribute("role","status");status.setAttribute("aria-live","polite");list.append(status);updateSettingsStatus(status,d);
  if(!d.values) { list.append(empty("Настройки пока недоступны","Подождите, пока колонка подключится к интернету и передаст настройки."));return list;}
  if(d.values.clock) list.append(renderClock(d));
  const alarmKeys=Array.from({length:20},(_,i)=>"alarm_"+(i+1)).filter(key=>Object.hasOwn(d.values,key));
  if(alarmKeys.length) list.append(renderAlarms(d,alarmKeys));
  const sound=card("Звук и экран");
  sound.append(rangeSetting(d,"volume","Громкость","Общий уровень звука",0,10,1,10,""),
    rangeSetting(d,"brightness","Яркость","Подсветка дисплея",5,100),
    rangeSetting(d,"sensitivity","Чувствительность","Чувствительность микрофона",0,100),
    selectSetting(d,"sounds","Звуки питомца",[[1,"Включены"],[0,"Выключены"]]),
    selectSetting(d,"dnd","Не беспокоить",[[0,"Выключен"],[1,"Включён"]]));
  list.append(settingsGroup(sound,d,"sound"));
  const pet=card("Питомец");
  if("pet_name" in d.values) {
    const i=el("input");i.value=d.values.pet_name;i.maxLength=12;i.setAttribute("aria-label","Имя питомца");i.disabled=!!d.pending;draftInput(d,"pet_name","name",i);
    i.required=true;i.pattern="[А-Яа-яЁё]+(?: [А-Яа-яЁё]+)*";i.title="Русские буквы и пробелы между словами";
    const b=button("Сохранить","primary",()=>{i.value=i.value.trim();if(i.reportValidity())changeSetting("pet_name",i.value,b);});b.disabled=!!d.pending;
    pet.append(markPending(settingRow("Имя","Имя для голосового обращения",i,b),d,"pet_name"));
  }
  pet.append(rangeSetting(d,"sleep","Сон через","Минуты бездействия",0,30,1,1," мин"),
    selectSetting(d,"temperament","Характер",[[0,"Сухой"],[1,"Обычный"],[2,"Живой"]]));
  list.append(settingsGroup(pet,d,"pet"));
  if(d.values.face_palette&&d.values.pet_shape) list.append(settingsGroup(renderPalette(d),d,"palette"));
  if("weather_place" in d.values) list.append(settingsGroup(renderWeather(d),d,"weather"));
  return list;
}
function field(name,type,value) {
  const label=el("label","",name),input=el("input");input.type=type;input.value=value;label.append(input);return [label,input];
}
const weekDays=[["Пн",1],["Вт",2],["Ср",3],["Чт",4],["Пт",5],["Сб",6],["Вс",0]];
function pad(value) {return String(value).padStart(2,"0");}
function hhmm(value) {return pad(value.hour)+":"+pad(value.minute);}
function calendarInput(value) {return value.year+"-"+pad(value.month)+"-"+pad(value.day);}
function dateInput(value) {return String(value).replace(/^(\d{4})(\d{2})(\d{2})$/,"$1-$2-$3");}
function alarmRecurrence(alarm) {
  if(alarm.days===127)return "Каждый день";
  if(alarm.days===62)return "Будни";
  if(alarm.days===65)return "Выходные";
  if(alarm.days)return weekDays.filter(([,bit])=>alarm.days&(1<<bit)).map(([day])=>day).join(", ");
  if(alarm.date)return dateInput(alarm.date).split("-").reverse().join(".");
  return "Один раз";
}
function toggleSetting(label,checked,action,disabled=false) {
  const b=button("","switch",()=>action(b));b.setAttribute("role","switch");b.setAttribute("aria-label",label);
  b.setAttribute("aria-checked",String(!!checked));b.disabled=disabled;
  b.append(el("span","switch-track"));return b;
}
function renderAlarms(d,keys) {
  const modern=keys.length===20,free=keys.find(key=>d.values[key]===null),c=card();
  const header=el("div","alarm-heading"),title=el("div");title.append(el("h2","","Будильники"));
  if(modern)title.append(el("small","",keys.filter(key=>d.values[key]!==null).length+" из "+keys.length));
  header.append(title);
  const entries=el("div","alarm-list");let editing=state.alarmEditing.get(d.device_id)||null;
  if(editing&&!d.values[editing]&&editing!==free)editing=null;
  const edit=key=>{editing=key;state.alarmEditing.set(d.device_id,key);redraw();};
  const redraw=()=>{
    entries.replaceChildren();
    for(const key of keys) {
      const saved=d.values[key],active=editing===key;
      if(!saved&&!active)continue;
      const alarm=saved||{hour:7,minute:0,volume:70,days:0,enabled:1,date:0};
      const item=markPending(el("article","alarm-item"+(active?" editing":"")),d,key);
      if(saved) {
        const summary=el("div","alarm-summary"),more=button("","alarm-details",()=>edit(active?null:key));
        more.setAttribute("aria-expanded",String(active));more.setAttribute("aria-label","Изменить будильник "+hhmm(alarm));
        const caption=el("span","alarm-caption");caption.append(el("strong","alarm-time",hhmm(alarm)),el("small","",alarmRecurrence(alarm)));
        more.append(caption,el("span","alarm-arrow",active?"⌄":"›"));
        summary.append(more,toggleSetting("Будильник "+hhmm(alarm),alarm.enabled,b=>{
          const value={...alarm,enabled:alarm.enabled?0:1};if(modern&&!value.enabled)value.date=0;
          changeSetting(key,value,b);
        },!!d.pending));item.append(summary);
      }
      if(active)item.append(renderAlarmEditor(d,key,alarm,modern,!!saved,()=>{state.settingDrafts.delete(d.device_id+":"+key);edit(null);}));
      entries.append(item);
    }
    if(!entries.childElementCount)entries.append(el("p","muted alarm-empty","Нет будильников"));
  };
  if(modern) {
    const add=button("+ Добавить","primary",()=>edit(free));add.disabled=!free||!!d.pending;header.append(add);
  }
  c.append(header,entries);redraw();return c;
}
function renderAlarmEditor(d,key,alarm,modern,saved,close) {
  const form=el("form","alarm-editor"),grid=el("div","alarm-edit-fields");
  const [time,timeInput]=field("Время","time",hhmm(alarm)),[volume,volInput]=field("Громкость (0–10)","number",volumeLevel(alarm.volume));
  draftInput(d,key,"time",timeInput);draftInput(d,key,"volume",volInput);
  timeInput.required=true;volInput.required=true;volInput.min=0;volInput.max=10;volInput.step=1;grid.append(time,volume);
  const days=el("div","alarm-days"),daysGroup=el("div","alarm-day-group");daysGroup.append(el("label","","Повтор"),days);
  let dayMask=draftValue(d,key,"days",alarm.days);
  const dateArea=el("div","alarm-date");
  const [date,dateField]=field("Дата","date",alarm.date?dateInput(alarm.date):"");dateField.min="2000-01-01";dateField.max="2099-12-31";
  draftInput(d,key,"date",dateField);
  if(modern&&alarm.enabled)dateArea.append(date,el("small","","Пустая дата — ближайшее срабатывание."));
  else dateArea.append(el("small","","Сработает один раз без выбранных дней."));
  dateArea.hidden=!!dayMask;
  for(const [name,bit] of weekDays) {
    const chip=button(name,"alarm-day",()=>{
      dayMask^=1<<bit;saveDraft(d,key,"days",dayMask);chip.setAttribute("aria-pressed",String(!!(dayMask&(1<<bit))));dateArea.hidden=!!dayMask;
    });chip.setAttribute("aria-pressed",String(!!(dayMask&(1<<bit))));days.append(chip);
  }
  const actions=el("div","alarm-actions"),save=el("button","primary",saved?"Сохранить":"Добавить будильник");save.type="submit";
  actions.append(save,button("Отмена","secondary",close));
  if(modern&&saved) {
    const remove=button("Удалить","text-button alarm-delete",()=>{state.alarmEditing.delete(d.device_id);changeSetting(key,null,remove);});actions.append(remove);
  }
  form.addEventListener("submit",event=>{
    event.preventDefault();if(!form.reportValidity())return;
    const [hour,minute]=timeInput.value.split(":").map(Number),level=Number(volInput.value);
    const value={hour,minute,days:dayMask,volume:level===volumeLevel(alarm.volume)?alarm.volume:level*10,enabled:alarm.enabled};
    if(modern)value.date=!dayMask&&alarm.enabled&&dateField.value?Number(dateField.value.replaceAll("-","")):0;
    changeSetting(key,value,save);
  });
  if(!saved)form.append(el("h3","","Новый будильник"));
  form.append(grid,daysGroup,dateArea,actions);if(d.pending)for(const node of form.querySelectorAll("input,button"))node.disabled=true;
  return form;
}
function renderClock(d) {
  const c=card("Дата и время"),clock=d.values.clock,time=d.values.clock_time;
  const current=el("div","clock-current");current.append(el("strong"),el("small"));updateClock(current,time);
  const automatic=row("Автоматическое время",toggleSetting("Автоматическое время",clock.auto,b=>changeSetting("clock",{...clock,auto:clock.auto?0:1},b),!!d.pending));
  c.append(current,automatic);
  if(clock.auto) {
    const zone=el("select");zone.setAttribute("aria-label","Часовой пояс");
    const city=el("option","","По городу прогноза");city.value="city";zone.append(city);
    for(let quarters=-48;quarters<=56;quarters++) {
      const minutes=Math.abs(quarters)*15,offset=(quarters<0?"−":"+")+pad(Math.floor(minutes/60))+":"+pad(minutes%60);
      const option=el("option","","UTC"+offset);option.value=quarters;zone.append(option);
    }
    zone.value=clock.by_city?"city":String(clock.quarters);zone.disabled=!!d.pending;
    draftInput(d,"clock","zone",zone);
    const save=button("Сохранить","primary",()=>changeSetting("clock",{auto:1,by_city:zone.value==="city"?1:0,quarters:zone.value==="city"?clock.quarters:Number(zone.value)},save));save.disabled=!!d.pending;
    c.append(settingRow("Часовой пояс","",zone,save));
  } else {
    const form=el("form","clock-manual"),[day,dayInput]=field("Дата","date",time?calendarInput(time):""),[hour,hourInput]=field("Время","time",time?hhmm(time):"");
    draftInput(d,"clock_time","date",dayInput);draftInput(d,"clock_time","time",hourInput);
    dayInput.min="2000-01-01";dayInput.max="2099-12-31";dayInput.required=true;hourInput.required=true;
    const save=el("button","primary","Установить время");save.type="submit";
    form.append(day,hour,save);if(d.pending)for(const node of form.querySelectorAll("input,button"))node.disabled=true;
    form.addEventListener("submit",event=>{
      event.preventDefault();if(!form.reportValidity())return;
      const [year,month,day]=dayInput.value.split("-").map(Number),[hour,minute]=hourInput.value.split(":").map(Number);
      changeSetting("clock_time",{year,month,day,hour,minute},save);
    });c.append(form);
  }
  return c;
}
function updateClock(current,time) {
  current.querySelector("strong").textContent=time?hhmm(time):"—:—";
  current.querySelector("small").textContent=time?calendarInput(time).split("-").reverse().join("."):"Часы ещё не установлены";
}
const paletteFields=[["eyes","Глаза"],["expression","Рот"],["cheeks","Щёки"],["background","Фон"],["brows","Брови"]];
function colorHex(rgb) {return "#"+rgb.toString(16).padStart(6,"0");}
function rgbChannels(rgb) {return [rgb>>16&255,rgb>>8&255,rgb&255];}
function rgbInt(channels) {return channels.reduce((value,channel)=>(value<<8)|Math.round(channel),0);}
function displayColor(rgb) {
  const [r,g,b]=rgbChannels(rgb);
  return rgbInt([(r>>3)*255/31,(g>>2)*255/63,(b>>3)*255/31]);
}
function hsv(rgb) {
  const [r,g,b]=rgbChannels(rgb),max=Math.max(r,g,b),delta=max-Math.min(r,g,b);
  const h=!delta?0:max===r?60*((g-b)/delta):max===g?60*((b-r)/delta+2):60*((r-g)/delta+4);
  return [(h+360)%360,max?delta/max*100:0,max/255*100];
}
function fromHsv(h,s,v) {
  const c=v/100*s/100,x=c*(1-Math.abs(h/60%2-1)),m=v/100-c;
  const color=[[c,x,0],[x,c,0],[0,c,x],[0,x,c],[x,0,c],[c,0,x]][Math.floor(h/60)];
  return displayColor(rgbInt(color.map(channel=>(channel+m)*255)));
}
function luminance(rgb) {
  const channels=rgbChannels(rgb).map(channel=>{const v=channel/255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;});
  return .2126*channels[0]+.7152*channels[1]+.0722*channels[2]+.05;
}
function contrastRatio(a,b) {const x=luminance(a),y=luminance(b);return Math.max(x,y)/Math.min(x,y);}
function mixColors(a,b,weight) {
  const colors=rgbChannels(b);return displayColor(rgbInt(rgbChannels(a).map((value,index)=>(value*weight+colors[index]*(255-weight))/255)));
}
// Экран использует RGB565 и коррекцию контраста из Face_VisibleColors/Ui_ReadableColor.
function readableColor(rgb,background,minimum) {
  const base=displayColor(rgb);if(contrastRatio(base,background)>=minimum)return base;
  const [h,s]=hsv(rgb),saturation=s<8?0:Math.min(42,Math.max(22,s));
  const light=fromHsv(h,saturation,100),dark=fromHsv(h,saturation,17),lighter=luminance(light)/luminance(background),darker=luminance(background)/luminance(dark);
  let readable=lighter>=darker?light:dark;
  if(Math.max(lighter,darker)<4.5) {
    const preferLight=luminance(background)<.229,limit=preferLight?0xffffff:0,tint=preferLight?light:dark;
    readable=limit;
    for(let weight=64;weight<255;weight+=64) {
      const sample=mixColors(limit,tint,weight);if(contrastRatio(sample,background)>=4.5){readable=sample;break;}
    }
  }
  for(let weight=64;weight<=256;weight+=32) {
    const sample=mixColors(readable,base,Math.min(weight,255));if(contrastRatio(sample,background)>=minimum)return sample;
  }
  return readable;
}
function visiblePalette(palette) {
  const [h,s,v]=hsv(palette.background),background=v<=65||s<=58?displayColor(palette.background):fromHsv(h,s-(s-58)*(v-65)/35,v);
  const colors={background};for(const [key] of paletteFields)if(key!=="background")colors[key]=readableColor(palette[key],background,key==="cheeks"?1.8:3);
  return colors;
}
function facePreview(shape,palette) {
  const canvas=el("canvas","face-preview");canvas.width=360;canvas.height=360;canvas.setAttribute("role","img");canvas.setAttribute("aria-label","Мордочка питомца");
  drawFace(canvas,shape,palette);return canvas;
}
// Нейтральная поза PET_IDLE и масштаб 5/4 из face.c и pet.c.
function drawFace(canvas,shape,palette) {
  const ctx=canvas.getContext("2d"),gift=shape==="gift",colors=visiblePalette(palette),pupil=readableColor(gift?0x542a59:0x142d35,colors.eyes,3);
  ctx.resetTransform();ctx.fillStyle=colorHex(colors.background);ctx.fillRect(0,0,360,360);
  ctx.translate(180,180);ctx.scale(1.25,1.25);ctx.translate(-180,-180);
  function capsule(x,y,w,h,color) {ctx.beginPath();ctx.roundRect(x-w/2,y-h/2,w,h,Math.min(w,h)/2);ctx.fillStyle=colorHex(color);ctx.fill();}
  function oval(x,y,w,h,color,soft=false,tilt=0) {
    ctx.beginPath();for(let side of [-1,1])for(let index=0;index<=32;index++) {
      const v=side*(index/16-1),round=Math.sqrt(Math.max(0,1-v*v)),radius=w*.46*(soft?round+.28*(Math.sqrt(round)-round):round);
      ctx.lineTo(x+tilt*v+side*radius,y+v*h*.48);
    }
    ctx.closePath();ctx.fillStyle=colorHex(color);ctx.fill();
  }
  function curve(x,y,w,h,points,color,stroke,mirror=false) {
    const pad=stroke/2,scaled=points.map(([a,b])=>[x-w/2+pad+(mirror?100-a:a)*(w-stroke)/100,y-h/2+pad+b*(h-stroke)/100]);
    ctx.beginPath();ctx.moveTo(...scaled[0]);
    for(let i=1;i<scaled.length;i++)ctx.lineTo(...scaled[i]);
    ctx.strokeStyle=colorHex(color);ctx.lineWidth=stroke;ctx.lineCap="round";ctx.lineJoin="round";ctx.stroke();
  }
  for(let side=0;side<2;side++) {
    const sign=side?1:-1,x=180+sign*(gift?49:64),y=gift?158:157;
    if(gift) {
      oval(x,y,53,70,colors.eyes,true,sign*1.6);capsule(x,y,15,21,pupil);
      oval(x+sign*13,y+52,40,18,colors.cheeks);
      curve(x-sign*2,y-46,29,15,[[14,61],[26,51],[38,44],[50,41],[63,42],[75,47],[86,55]],colors.brows,4,!!side);
    }else{
      capsule(x,y,48,54,colors.eyes);capsule(x,y,32,32,pupil);capsule(x-6,y-6,9,9,colors.eyes);
      capsule(x+sign*21,200,27,6,colors.cheeks);capsule(x,y-43,29,6,colors.brows);
    }
  }
  if(gift)curve(180,234,38,21,[[10,25],[17,42],[26,53],[35,58],[43,56],[50,46],[57,56],[65,58],[74,53],[83,42],[90,25]],colors.expression,5.6);
  else {capsule(180,213,34,22,colors.expression);capsule(180,202,43,16,colors.background);}
}
function renderPalette(d) {
  const c=card("Цвета питомца"),palette={...d.values.face_palette},form=el("form","palette-editor"),preview=facePreview(d.values.pet_shape,palette),fields=el("div","palette-fields");
  for(const [key,label] of paletteFields) {
    const line=el("label","palette-field"),input=el("input");input.type="color";input.value=colorHex(palette[key]);input.setAttribute("aria-label",label);draftInput(d,"face_palette",key,input);
    palette[key]=Number.parseInt(input.value.slice(1),16);
    const value=el("small","",input.value.toUpperCase());line.append(input,el("span","",label),value);fields.append(line);
    input.addEventListener("input",()=>{palette[key]=Number.parseInt(input.value.slice(1),16);value.textContent=input.value.toUpperCase();drawFace(preview,d.values.pet_shape,palette);});
  }
  const save=el("button","primary","Сохранить цвета");save.type="submit";
  drawFace(preview,d.values.pet_shape,palette);
  form.append(preview,fields,save);if(d.pending)for(const node of form.querySelectorAll("input,button"))node.disabled=true;
  form.addEventListener("submit",event=>{event.preventDefault();changeSetting("face_palette",palette,save);});c.append(form);return c;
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
  draftInput(d,"weather_place","country",k);draftInput(d,"weather_place","name",n);
  const suggestions=el("datalist"),results=el("div","weather-results"),note=el("div","notice weather-note");
  suggestions.id="weather-countries";k.setAttribute("list",suggestions.id);k.placeholder="Любая страна";k.autocomplete="off";k.maxLength=64;
  n.maxLength=64;n.autocomplete="off";n.placeholder="Название места";
  const regions=countryOptions(),codes=new Map(regions.map(([name,code])=>[name.toLocaleLowerCase("ru"),code]));
  for(const [name] of regions){const option=el("option");option.value=name;suggestions.append(option);}
  const search=el("button","secondary","Найти");search.type="submit";
  let selected=draftValue(d,"weather_place","selected",null),revision=0;
  const save=button("Сохранить город","primary",()=>{if(selected)changeSetting("weather_place",selected,save);});
  save.disabled=!selected||!!d.pending;note.hidden=true;note.setAttribute("role","status");results.hidden=true;results.setAttribute("aria-label","Результаты поиска");
  if(selected)showNotice(note,"Выбрано: "+selected.name);
  function clearSearch(){
    revision++;selected=null;saveDraft(d,"weather_place","selected",null);save.disabled=true;results.replaceChildren();results.hidden=true;search.disabled=!!d.pending;showNotice(note,"");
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
          result.setAttribute("aria-pressed","true");selected=place;saveDraft(d,"weather_place","selected",place);save.disabled=!!d.pending;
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
  c.append(row("Последний снимок",dt(d.updated_at)),row("Изменения настроек",d.pending?"Ожидают подтверждения":d.last_result?.saved===false?"Ошибка сохранения":"Нет новых изменений"));
  return c;
}
function openPair() {
  const dialog=$("pair-dialog");$("pair-form").code.value=state.code||"";showNotice($("pair-error"),"");if(!dialog.open)dialog.showModal();
}
window.addEventListener("hashchange",()=>{
  const params=new URLSearchParams(location.hash.slice(1)),code=params.get("pair");
  if(!code)return;
  state.code=code;history.replaceState(null,"",location.pathname);
  if(state.session?.role==="owner")openPair();
  else if(!state.session)authMode(params.get("register")==="1");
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
  state.interactionCleanup?.();state.interactionCleanup=null;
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
window.addEventListener("pagehide",()=>state.interactionCleanup?.());
setInterval(async()=>{
  if(!state.session||!state.selected) return;
  const before=currentDevice(),watched=new Set(state.settingWatches.keys());
  try {
    const devices=await api("/devices");
    for(let i=0;i<devices.length;i++)if(watched.has(devices[i].device_id)||state.settingWatches.has(devices[i].device_id)) {
      const current=state.devices.find(item=>item.device_id===devices[i].device_id);
      if(current)devices[i]={...devices[i],...current};
    }
    const signature=list=>JSON.stringify(list.map(item=>[item.device_id,deviceName(item),item.online]));
    const sidebarChanged=signature(devices)!==signature(state.devices);
    state.devices=devices;if(sidebarChanged)renderSidebar();
    const after=currentDevice();
    if(!after){state.selected=devices[0]?.device_id||null;state.tab="overview";renderSidebar();await render();return;}
    if(state.tab==="firmware") {
      await refreshFirmware();
    } else if(state.tab==="voice") {
      await refreshVoice();
    } else if(state.tab==="interaction") {
      await state.partnerRefresh?.();
    } else if(before?.pending?.id!==after?.pending?.id||before?.online!==after?.online) {
      if(before?.pending&&!after?.pending) showNotice($("global-notice"),after.last_result?.saved?"Настройка сохранена на колонке.":"Колонка не сохранила изменение.",!after.last_result?.saved);
      if(state.tab==="settings") {
        if(before?.pending&&!after?.pending){
          state.settingFeedback.set(after.device_id,{text:after.last_result?.saved?"Настройка сохранена на колонке.":"Колонка не сохранила изменение.",kind:after.last_result?.saved?"done":"error",until:Date.now()+6000});
          showNotice($("global-notice"),"");
        }
        if(before?.pending?.id!==after?.pending?.id)await render();
      } else if(state.tab!=="interaction"&&!document.activeElement?.matches("input,select")) await render();
    } else if(state.tab==="overview"&&before?.updated_at!==after?.updated_at) await render();
    else if(state.tab==="settings"&&after.values?.clock) {
      const clock=document.querySelector(".clock-current");if(clock)updateClock(clock,expectedSettings(after).values.clock_time);
    }
    if(state.tab==="settings")updateSettingsStatus();
  } catch(error){if(error.message==="session_required")showAuth();}
},5000);
(async()=>{
  try{state.session=await api("/session");await workspace();}
  catch{showAuth();authMode(state.register);}
})();
