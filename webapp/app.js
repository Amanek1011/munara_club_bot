"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const inTelegramClient = tg && tg.platform && tg.platform !== "unknown";
const app = document.getElementById("app");

// ---------- язык ----------
// Ключ перевода — русский текст; словарь KY — в i18n.js. Нет перевода — показываем по-русски.
let lang = (() => {
  const code = tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.language_code;
  return (code || "").toLowerCase().startsWith("ky") ? "ky" : "ru";
})();
const ky = () => lang === "ky";

function t(text, vars) {
  let s = (ky() && window.KY && KY[text]) || text;
  if (vars) s = s.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? vars[k] : m));
  return s;
}

const STATUS = {
  overdue: { label: "Должники", order: 0 },
  soon:    { label: "Скоро", order: 2 },
  none:    { label: "Без оплаты", order: 3 },
  frozen:  { label: "Заморожены", order: 4 },
  ok:      { label: "Оплачены", order: 5 },
};
const SORTS = [
  ["name", "По алфавиту"],
  ["group", "По группам"],
  ["status", "Сначала должники"],
];
const MONTHS_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле",
  "августе", "сентябре", "октябре", "ноябре", "декабре"];
const MONTHS_KY = ["январда", "февралда", "мартта", "апрелде", "майда", "июнда", "июлда",
  "августта", "сентябрда", "октябрда", "ноябрда", "декабрда"];

const state = {
  stack: [],          // история экранов: [{ view, params }]
  me: null,           // ответ /api/me: пользователь и его зал
  list: null,         // ответ /api/athletes
  filter: "all",      // фильтр по статусу
  group: loadPref("group", "all"),  // "all" | "none" | id группы
  sort: loadPref("sort", "name"),
  search: "",
  listScroll: 0,
};

// ---------- утилиты ----------
function loadPref(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch (_) { return fallback; }
}
function savePref(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* приватный режим */ }
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function fmtDate(iso) {
  if (!iso) return "—";
  const [y, m, d] = iso.split("-");
  return `${d}.${m}.${y}`;
}

const pad = (n) => String(n).padStart(2, "0");
const toUtc = (iso) => { const [y, m, d] = iso.split("-").map(Number); return Date.UTC(y, m - 1, d); };
const fromUtc = (ms) => { const d = new Date(ms); return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`; };
const daysBetween = (a, b) => Math.round((toUtc(b) - toUtc(a)) / 864e5);
const addDays = (iso, n) => fromUtc(toUtc(iso) + n * 864e5);

// Та же логика, что на сервере: 31.01 + 1 месяц = 28.02
function addMonths(iso, months) {
  const [y, m, d] = iso.split("-").map(Number);
  const idx = m - 1 + months;
  const year = y + Math.floor(idx / 12);
  const month = ((idx % 12) + 12) % 12 + 1;
  const lastDay = new Date(year, month, 0).getDate();
  return `${year}-${pad(month)}-${pad(Math.min(d, lastDay))}`;
}

function fmtMoney(amount) {
  if (amount == null) return "";
  const cur = state.list ? state.list.currency : "";
  return `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(amount)} ${esc(cur)}`.trim();
}

function plural(n, one, few, many) {
  const n10 = n % 10, n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return one;
  if (n10 >= 2 && n10 <= 4 && (n100 < 10 || n100 >= 20)) return few;
  return many;
}
// В кыргызском у существительного после числа одна форма: «5 күн», «3 спортсмен»
const days = (n) => ky() ? `${n} күн` : `${n} ${plural(n, "день", "дня", "дней")}`;
const people = (n) => ky() ? `${n} спортсмен` : `${n} ${plural(n, "спортсмен", "спортсмена", "спортсменов")}`;
const yearsOld = (n) => ky() ? `${n} жаш` : `${n} ${plural(n, "год", "года", "лет")}`;

function age(birthIso, todayIso) {
  if (!birthIso) return null;
  const [by, bm, bd] = birthIso.split("-").map(Number);
  const [ty, tm, td] = todayIso.split("-").map(Number);
  return ty - by - (tm < bm || (tm === bm && td < bd) ? 1 : 0);
}

function statusText(a) {
  switch (a.status) {
    case "overdue": return t("Просрочено на {days}", { days: days(-a.days_left) });
    case "soon": return a.days_left === 0 ? t("Сегодня последний день") : t("Осталось {days}", { days: days(a.days_left) });
    case "ok": return t("Оплачено до {date}", { date: fmtDate(a.paid_until) });
    case "frozen": return a.freeze.end ? t("Заморожен до {date}", { date: fmtDate(a.freeze.end) })
      : t("Заморожен с {date}", { date: fmtDate(a.freeze.start) });
    default: return t("Нет оплат");
  }
}

function freezeRange(f) {
  return `${fmtDate(f.start)} — ${f.end ? fmtDate(f.end) : t("без даты")}`;
}

function todayIso() {
  return state.list ? state.list.today : new Date().toISOString().slice(0, 10);
}

function groups() {
  return state.list ? state.list.groups : [];
}

// Отправить ссылку через «Поделиться» Telegram
function shareLink(link, text) {
  const url = `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(text)}`;
  if (inTelegramClient && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, "_blank");
}

function openUrl(url) {
  if (url.startsWith("https://t.me/") && inTelegramClient && tg.openTelegramLink) tg.openTelegramLink(url);
  else if (inTelegramClient && tg.openLink) tg.openLink(url);
  else window.open(url, "_blank");
}

// ---------- роли ----------
const ROLE_NAMES = { owner: "Владелец", admin: "Администратор", trainer: "Тренер" };
const ROLE_HINTS = {
  owner: "Всё в своём зале: доход, настройки, группы, тренеры и администраторы, журнал и Excel.",
  admin: "Только отмечает оплаты и замораживает абонементы. Не добавляет и не удаляет спортсменов, не видит доход и настройки.",
  trainer: "Спортсмены своих групп: добавляет, изменяет и удаляет, отмечает оплаты и заморозки. Напоминания, журнал и Excel своих групп. Новую группу и удаление группы подтверждает владелец.",
};
const roleName = (r) => t(ROLE_NAMES[r]);
const role = () => state.me.gym.role;
const isOwner = () => role() === "owner";
const isTrainer = () => role() === "trainer";
const isAdmin = () => role() === "admin";
const isDev = () => !!state.me.developer;
// Добавлять, изменять и удалять спортсменов, подключать напоминания родителям — владелец и тренер
const canEdit = () => isOwner() || isTrainer();

function groupNames(ids, list = groups()) {
  const names = ids.map((id) => list.find((g) => g.id === id)?.name).filter(Boolean);
  return names.length ? names.join(", ") : t("группы не выбраны");
}

function groupOptions(selected) {
  // Тренер записывает спортсменов только в свои группы
  return (isTrainer() ? "" : `<option value="">${t("Без группы")}</option>`) + groups().map((g) =>
    `<option value="${g.id}" ${g.id === selected ? "selected" : ""}>${esc(g.name)}</option>`).join("");
}

function haptic(type) {
  try {
    if (!tg || !tg.HapticFeedback) return;
    if (type === "selection") tg.HapticFeedback.selectionChanged();
    else tg.HapticFeedback.notificationOccurred(type);
  } catch (_) { /* не поддерживается */ }
}

function confirmDialog(text) {
  if (inTelegramClient && tg.isVersionAtLeast && tg.isVersionAtLeast("6.2")) {
    return new Promise((resolve) => tg.showConfirm(text, resolve));
  }
  return Promise.resolve(window.confirm(text));
}

let toastTimer = null;
function toast(text, action) {
  const el = document.getElementById("toast");
  el.innerHTML = `<span>${esc(text)}</span>`;
  if (action) {
    const btn = document.createElement("button");
    btn.textContent = action.label;
    btn.onclick = () => { el.hidden = true; action.run(); };
    el.appendChild(btn);
  }
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, action ? 6000 : 2500);
}

// ---------- главная кнопка экрана ----------
// В Telegram — нативная кнопка внизу (MainButton), в браузере — своя панель.
const bottombar = document.getElementById("bottombar");
const mainBtnEl = document.getElementById("mainbtn");
let mainAction = null;
let mainBusy = false;

function onMainClick() {
  if (mainAction && !mainBusy) mainAction();
}

function setMain(text, action) {
  mainAction = text ? action : null;
  if (inTelegramClient) {
    if (text) tg.MainButton.setParams({ text, is_visible: true, is_active: true });
    else tg.MainButton.hide();
  } else {
    mainBtnEl.textContent = text || "";
    bottombar.hidden = !text;
  }
  document.body.classList.toggle("has-main", Boolean(text));
}

function setMainBusy(busy) {
  mainBusy = busy;
  if (inTelegramClient) {
    if (busy) { tg.MainButton.showProgress(false); tg.MainButton.disable(); }
    else { tg.MainButton.hideProgress(); tg.MainButton.enable(); }
  } else {
    mainBtnEl.disabled = busy;
  }
}

async function runMain(action) {
  setMainBusy(true);
  try { await action(); } finally { setMainBusy(false); }
}

// ---------- API ----------
class AuthError extends Error {
  constructor(message, expired = false, blocked = false) { super(message); this.expired = expired; this.blocked = blocked; }
}

async function api(method, path, body) {
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: {
        "Authorization": `tma ${tg.initData}`,
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (_) {
    throw new Error(t("Нет связи с сервером — проверьте интернет"));
  }
  let data = null;
  try { data = await res.json(); } catch (_) { /* пустой ответ */ }
  if (res.status === 401 || res.status === 403 && (data?.blocked || !state.me)) {
    throw new AuthError(data?.error || t("Нет доступа"), !!data?.expired, !!data?.blocked);
  }
  if (!res.ok) {
    const err = new Error(data?.error || t("Ошибка {n}", { n: res.status }));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

async function loadList() {
  state.list = await api("GET", "/api/athletes");
  // Выбранную группу могли удалить
  if (typeof state.group === "number" && !state.list.groups.some((g) => g.id === state.group)) {
    setGroup("all");
  }
}

function setGroup(value) {
  state.group = value;
  savePref("group", value);
}

// ---------- навигация ----------
function go(view, params = {}) {
  if (currentView() === "list") state.listScroll = window.scrollY;
  state.stack.push({ view, params });
  render().then(() => window.scrollTo(0, 0));
}

function back() {
  if (state.stack.length > 1) state.stack.pop();
  render();
}

function replaceWith(view, params = {}) {
  state.stack[state.stack.length - 1] = { view, params };
  render();
}

function currentView() {
  return state.stack.length ? state.stack[state.stack.length - 1].view : null;
}

function currentParams() {
  return state.stack[state.stack.length - 1].params;
}

function updateBackButton() {
  if (!inTelegramClient) return;
  if (state.stack.length > 1) tg.BackButton.show(); else tg.BackButton.hide();
}

function backLink() {
  // Своя кнопка «Назад» на каждом экране (системная кнопка Telegram есть не везде и её плохо видно)
  return state.stack.length > 1 ? `<button class="back" data-action="back">‹ ${t("Назад")}</button>` : "";
}

function bindBack() {
  const el = app.querySelector("[data-action=back]");
  if (el) el.onclick = back;
}

const VIEWS = {
  onboarding: () => renderOnboarding(),
  settings: () => renderSettings(),
  roles: () => renderRoles(),
  plan: () => renderPlan(),
  deleteGym: () => renderDeleteGym(),
  clients: (p) => renderClients(p.id),
  staff: () => renderStaff(),
  staffForm: () => renderStaffForm(),
  inviteForm: () => renderInviteForm(),
  staffAdd: () => renderStaffAdd(),
  inviteLink: () => renderInviteLink(),
  audit: () => renderAudit(),
  list: () => renderList(),
  detail: (p) => renderDetail(p.id),
  athleteForm: (p) => renderAthleteForm(p.id),
  freezeForm: (p) => renderFreezeForm(p.id),
  groups: () => renderGroups(),
  gyms: () => renderGyms(),
  groupForm: (p) => renderGroupForm(p.id),
  dev: () => renderDev(),
  devGyms: () => renderDevGyms(),
  devGym: (p) => renderDevGym(p.id),
  devStaff: (p) => renderDevStaff(p),
  devStaffAdd: (p) => renderDevStaffAdd(p),
  devCreateGym: () => renderDevCreateGym(),
  devDeleteGym: (p) => renderDevDeleteGym(p),
  devBroadcast: () => renderDevBroadcast(),
  devAudit: (p) => renderDevAudit(p),
};

async function render() {
  updateBackButton();
  setMain(null);
  const { view, params } = state.stack[state.stack.length - 1];
  try {
    if (!state.list && state.me.gym && !view.startsWith("dev")) await loadList();
    await VIEWS[view](params);
  } catch (e) {
    showError(e);
  }
}

// После изменений обновляем кэш списка и перерисовываем текущий экран
async function refresh() {
  state.list = null;
  await render();
}

function showError(e) {
  if (e instanceof AuthError) {
    app.innerHTML = `${backLink()}<div class="empty">${esc(e.message)}</div>${e.blocked ? supportHtml() : ""}`;
    bindBack();
    bindSupport();
    setMain(null);
    // Вход действует час — дальше нужно открыть приложение заново (Telegram выдаст новый)
    if (e.expired && inTelegramClient) setMain(t("Закрыть приложение"), () => tg.close());
    return;
  }
  console.error(e);
  toast(e.message || t("Ошибка сети"));
  haptic("error");
}

// ---------- техподдержка ----------
function supportHtml() {
  const s = state.me?.support;
  if (!s || (!s.telegram && !s.whatsapp)) return "";
  return `
    <div class="section-title">${t("Техподдержка")}</div>
    <div class="list">
      ${s.telegram ? `<button class="action" data-support="https://t.me/${esc(s.telegram)}">Telegram<span class="action-hint">@${esc(s.telegram)}</span></button>` : ""}
      ${s.whatsapp ? `<button class="action" data-support="https://wa.me/${esc(s.whatsapp)}">WhatsApp<span class="action-hint">+${esc(s.whatsapp)}</span></button>` : ""}
    </div>
    <div class="hint">${t("Вопросы, ошибки, подключение зала — пишите, поможем.")}</div>`;
}

function bindSupport() {
  app.querySelectorAll("[data-support]").forEach((el) => { el.onclick = () => openUrl(el.dataset.support); });
}

// ---------- экран: список ----------
function athletesInGroup() {
  const { athletes } = state.list;
  if (state.group === "all") return athletes;
  if (state.group === "none") return athletes.filter((a) => a.group_id == null);
  return athletes.filter((a) => a.group_id === state.group);
}

async function renderList() {
  const hasGroups = groups().length > 0;
  const all = state.list.athletes;
  const ungrouped = all.filter((a) => a.group_id == null).length;
  // Вкладки групп с количеством людей: «Все 25 · Рукопашка 12 · Детская 13»
  const tabs = hasGroups ? [
    ["all", t("Все"), all.length],
    ...groups().map((g) => [g.id, g.name, g.athletes]),
    ...(ungrouped ? [["none", t("Без группы"), ungrouped]] : []),
  ] : [];
  const groupsBtn = isOwner() ? (hasGroups ? t("Изменить группы") : t("+ Добавить группу"))
    : isTrainer() ? t("+ Новая группа") : "";

  app.innerHTML = `
    <header class="page-head">
      <div class="head-row">
        <h1>${esc(state.me.gym.name)}</h1>
        <button class="link" data-action="settings">${t("Настройки")}</button>
      </div>
      <div class="meta" id="subtitle"></div>
    </header>
    <div class="group-tabs">
      ${tabs.map(([key, label, n]) => `
        <button class="group-tab ${String(state.group) === String(key) ? "active" : ""}" data-group="${key}">
          ${esc(label)} <span>${n}</span></button>`).join("")}
      ${groupsBtn ? `<button class="group-tab edit" data-action="groups">${groupsBtn}</button>` : ""}
    </div>
    <div class="toolbar">
      <div class="search-row">
        <input class="search" type="search" placeholder="${t("Поиск")}" value="${esc(state.search)}" enterkeyhint="search">
        <label class="picker sort"><select data-pick="sort" aria-label="${t("Сортировка")}">${SORTS
          .filter(([key]) => key !== "group" || (hasGroups && state.group === "all")).map(([key, label]) =>
          `<option value="${key}" ${state.sort === key ? "selected" : ""}>${t(label)}</option>`).join("")}
        </select></label>
      </div>
      <div class="filters" id="filters"></div>
    </div>
    <div id="rows"></div>
  `;

  app.querySelectorAll("[data-group]").forEach((el) => {
    el.onclick = () => {
      const key = el.dataset.group;
      setGroup(key === "all" || key === "none" ? key : Number(key));
      state.listScroll = 0;
      renderList();  // перерисовываем целиком: меняется и набор сортировок
      haptic("selection");
    };
  });
  const editGroups = app.querySelector("[data-action=groups]");
  if (editGroups) editGroups.onclick = () => go("groups");
  const sortPick = app.querySelector("[data-pick=sort]");
  if (sortPick.value !== state.sort) state.sort = sortPick.value;  // «По группам» скрыта внутри группы
  sortPick.onchange = () => {
    state.sort = sortPick.value;
    savePref("sort", state.sort);
    drawRows();
  };
  app.querySelector("[data-action=settings]").onclick = () => go("settings");
  const search = app.querySelector(".search");
  // Перерисовываем только список, чтобы поле поиска не теряло фокус
  search.oninput = () => { state.search = search.value; drawRows(); };

  const active = app.querySelector(".group-tab.active");
  if (active) active.scrollIntoView({ inline: "center", block: "nearest" });
  if (canEdit()) setMain(t("Добавить спортсмена"), () => go("athleteForm"));
  drawSummary();
  drawRows();
  window.scrollTo(0, state.listScroll);
}

function drawSummary() {
  const list = athletesInGroup();
  const income = state.list.month_income;
  const m = Number(todayIso().slice(5, 7)) - 1;
  document.getElementById("subtitle").textContent = people(list.length) + (income
    ? " · " + t("в {month} получено {sum}", { month: ky() ? MONTHS_KY[m] : MONTHS_IN[m], sum: fmtMoney(income) }) : "");

  const count = (key) => key === "all" ? list.length : list.filter((a) => a.status === key).length;
  const keys = ["all", "overdue", "soon", "ok", "frozen", "none"]
    .filter((key) => key === "all" || key === state.filter || count(key) > 0);
  const el = document.getElementById("filters");
  el.innerHTML = keys.map((key) => `
    <button class="filter ${key} ${state.filter === key ? "active" : ""}" data-filter="${key}">
      ${key === "all" ? t("Все") : t(STATUS[key].label)} <b>${count(key)}</b>
    </button>`).join("");
  el.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.onclick = () => { state.filter = btn.dataset.filter; drawSummary(); drawRows(); };
  });
}

const byName = (a, b) => a.full_name.localeCompare(b.full_name, "ru", { sensitivity: "base" });
const byStatus = (a, b) => STATUS[a.status].order - STATUS[b.status].order
  || (a.status === "overdue" ? a.days_left - b.days_left : 0)
  || byName(a, b);

function rowHtml(a, num, showGroup) {
  return `
      <button class="row" data-id="${a.id}">
        <span class="num">${num}</span>
        <span class="row-main">
          <span class="row-name">${esc(a.full_name)}</span>
          <span class="row-sub st-${a.status}">${statusText(a)}</span>
          ${showGroup ? `<span class="row-group">${a.group_name ? esc(a.group_name) : t("Без группы")}</span>` : ""}
        </span>
      </button>`;
}

// Разбивает список на блоки по группам: группы по алфавиту, «Без группы» в конце
function splitByGroup(list) {
  const blocks = new Map();
  for (const a of list) {
    const key = a.group_id ?? "none";
    if (!blocks.has(key)) blocks.set(key, { name: a.group_name || t("Без группы"), items: [] });
    blocks.get(key).items.push(a);
  }
  return [...blocks.entries()]
    .sort(([ka, a], [kb, b]) => (ka === "none") - (kb === "none") || a.name.localeCompare(b.name, "ru"))
    .map(([, block]) => block);
}

function drawRows() {
  const q = state.search.trim().toLowerCase();
  const visible = athletesInGroup()
    .filter((a) => state.filter === "all" || a.status === state.filter)
    .filter((a) => !q || a.full_name.toLowerCase().includes(q))
    .sort(state.sort === "status" ? byStatus : byName);

  const rows = document.getElementById("rows");
  if (!visible.length) {
    rows.innerHTML = `<div class="empty">${state.list.athletes.length
      ? t("Никого не найдено")
      : isTrainer() && !groups().length
        ? t("У вас пока нет групп. Нажмите «+ Новая группа» — владелец зала подтвердит её, и можно будет добавлять спортсменов.")
        : isAdmin() ? t("Пока никого нет. Спортсменов добавляют владелец и тренеры.")
        : t("Пока никого нет. Добавьте первого спортсмена. Группы (например, по времени тренировок) создаются в настройках.")}</div>`;
  } else if (state.sort === "group" && groups().length) {
    // Заголовок с названием группы, нумерация внутри каждой группы своя
    rows.innerHTML = splitByGroup(visible).map((block) => `
      <div class="section-title">${esc(block.name)} <span class="count">${block.items.length}</span></div>
      <div class="list">${block.items.map((a, i) => rowHtml(a, i + 1, false)).join("")}</div>`).join("");
  } else {
    // Группу показываем, только когда смотрим все группы сразу
    const showGroup = groups().length > 0 && state.group === "all";
    rows.innerHTML = `<div class="list">${visible.map((a, i) => rowHtml(a, i + 1, showGroup)).join("")}</div>`;
  }

  rows.querySelectorAll(".row").forEach((el) => {
    el.onclick = () => go("detail", { id: Number(el.dataset.id) });
  });
}

// ---------- экран: спортсмен ----------
async function renderDetail(id) {
  const a = await api("GET", `/api/athletes/${id}`);
  const years = age(a.birth_date, todayIso());
  const meta = [
    a.group_name ? esc(a.group_name) : t("Без группы"),
    a.birth_date ? `${yearsOld(years)}, ${fmtDate(a.birth_date)}` : null,
  ].filter(Boolean).join(" · ");
  const frozen = a.status === "frozen";
  const upcoming = a.freeze && !a.freeze.active ? a.freeze : null;
  const edit = canEdit();

  const info = [
    [t("Статус"), `<span class="st-${a.status}">${statusText(a)}</span>`],
    // Дата уже есть в статусе, если он «Оплачено до …»
    a.paid_until && a.status !== "ok" && !(a.status === "soon" && a.days_left > 5) ? [t("Оплачено до"), fmtDate(a.paid_until) + (frozen && !a.freeze.end
      ? `<div class="sub">${t("сдвигается, пока заморожен")}</div>` : "")] : null,
    a.freeze ? [frozen ? t("Заморозка") : t("Заморозка с"), frozen
      ? `${freezeRange(a.freeze)}<div class="sub">${days(a.freeze.days)} ${a.freeze.end ? "" : t("на сегодня")}</div>`
      : freezeRange(a.freeze)] : null,
    a.last_amount != null ? [t("Сумма"), fmtMoney(a.last_amount)] : null,
    [t("Напоминания"), a.subscribers.length
      ? t("{n} чел. в Telegram", { n: a.subscribers.length }) : t("не подключены")],
  ].filter(Boolean);

  const actions = [
    (a.status === "ok" || a.status === "soon") ? (upcoming ? ["cancel-freeze", t("Отменить заморозку")] : ["freeze", t("Заморозить абонемент")]) : null,
    edit ? ["clients", t("Напоминания спортсмену / родителям")] : null,
    edit ? ["edit", t("Изменить данные")] : null,
  ].filter(Boolean);

  app.innerHTML = `
    ${backLink()}
    <h1>${esc(a.full_name)}</h1>
    <div class="meta">${meta}</div>

    <div class="list info">${info.map(([k, v]) => `
      <div class="info-row"><span class="key">${k}</span><span class="val">${v}</span></div>`).join("")}
    </div>

    ${actions.length ? `<div class="list">${actions.map(([key, label]) => `
      <button class="action" data-action="${key}">${label}</button>`).join("")}
    </div>` : ""}

    ${a.freezes.length ? `
    <div class="section-title">${t("Заморозки в этом месяце")}</div>
    <div class="list">${a.freezes.map((f) => `
      <div class="line">
        <span class="grow">${freezeRange(f)}<div class="sub">${days(f.days)}</div></span>
        <button class="remove" data-freeze="${f.id}" aria-label="${t("Удалить заморозку")}">${t("Удалить")}</button>
      </div>`).join("")}</div>` : ""}

    <div class="section-title">${t("История оплат")}</div>
    ${a.payments.length ? `<div class="list">${a.payments.map((p) => {
      const sub = [p.kind === "month" && p.paid_on !== p.period_start ? t("внесено {date}", { date: fmtDate(p.paid_on) }) : null].filter(Boolean);
      return `
      <div class="line">
        <span class="grow">
          ${p.kind === "single" ? t("Разовое занятие {date}", { date: fmtDate(p.paid_on) }) : `${fmtDate(p.period_start)} — ${fmtDate(p.period_end)}`}
          ${sub.length ? `<div class="sub">${sub.join(" · ")}</div>` : ""}
        </span>
        ${p.amount != null ? `<span class="amount">${fmtMoney(p.amount)}</span>` : ""}
        <button class="remove" data-payment="${p.id}" data-period="${p.kind === "single" ? p.paid_on : p.period_start}" aria-label="${t("Удалить оплату")}">✕</button>
      </div>`; }).join("")}</div>`
      : `<div class="list"><div class="line hint-line">${t("Оплат пока нет")}</div></div>`}

    ${edit ? `<div class="list danger-zone">
      <button class="action danger" data-action="delete">${t("Удалить спортсмена")}</button>
    </div>` : ""}
  `;

  bindBack();
  if (frozen) {
    setMain(t("Разморозить"), () => runMain(async () => {
      try {
        await api("POST", `/api/freezes/${a.freeze.id}/stop`);
        haptic("success");
        await refresh();
        toast(t("Абонемент разморожен"));
      } catch (e) { showError(e); }
    }));
  } else {
    setMain(t("Оплатил · до {date}", { date: fmtDate(a.renew_until) }), () => runMain(async () => {
      try {
        let res;
        try {
          res = await api("POST", `/api/athletes/${id}/renew`, {});
        } catch (e) {
          // Оплату только что уже отметили или месяц оплачен далеко вперёд — переспрашиваем
          if (e.status !== 409 || !e.data?.confirm) throw e;
          if (!await confirmDialog(e.message)) return;
          res = await api("POST", `/api/athletes/${id}/renew`, { force: true });
        }
        haptic("success");
        await refresh();
        toast(t("Оплачено до {date}", { date: fmtDate(res.paid_until) }), {
          label: t("Отменить"),
          run: async () => {
            try { await api("DELETE", `/api/payments/${res.id}`); await refresh(); toast(t("Отменено")); }
            catch (e) { showError(e); }
          },
        });
      } catch (e) { showError(e); }
    }));
  }

  const on = (key, fn) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = fn; };
  on("clients", () => go("clients", { id }));
  on("freeze", () => go("freezeForm", { id }));
  on("cancel-freeze", async () => {
    if (!await confirmDialog(t("Отменить заморозку {range}?", { range: freezeRange(upcoming) }))) return;
    try { await api("DELETE", `/api/freezes/${upcoming.id}`); haptic("success"); await refresh(); }
    catch (e) { showError(e); }
  });
  on("edit", () => go("athleteForm", { id }));
  on("delete", async () => {
    if (!await confirmDialog(t("Удалить «{name}» вместе с историей оплат? Это нельзя отменить.", { name: a.full_name }))) return;
    try {
      await api("DELETE", `/api/athletes/${id}`);
      haptic("success");
      state.list = null;
      state.stack = [{ view: "list", params: {} }];
      await render();
      toast(t("Спортсмен удалён"));
    } catch (e) { showError(e); }
  });
  app.querySelectorAll("[data-payment]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog(t("Удалить оплату за период с {date}?", { date: fmtDate(el.dataset.period) }))) return;
      try {
        await api("DELETE", `/api/payments/${el.dataset.payment}`);
        haptic("success");
        await refresh();
      } catch (e) { showError(e); }
    };
  });
  app.querySelectorAll("[data-freeze]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog(t("Удалить заморозку? Дни заморозки перестанут продлевать абонемент."))) return;
      try {
        await api("DELETE", `/api/freezes/${el.dataset.freeze}`);
        haptic("success");
        await refresh();
      } catch (e) { showError(e); }
    };
  });
}

// ---------- формы: общее ----------
// Форма отправляется главной кнопкой; скрытая submit-кнопка нужна, чтобы работал Enter
function bindForm(form, label, action) {
  setMain(label, () => form.requestSubmit ? form.requestSubmit() : form.onsubmit(new Event("submit")));
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    if (mainBusy) return;
    const err = form.querySelector(".error");
    err.hidden = true;
    await runMain(async () => {
      try {
        await action();
      } catch (e) {
        if (e instanceof AuthError) return showError(e);
        err.textContent = e.message;
        err.hidden = false;
        haptic("error");
      }
    });
  };
}

const formTail = `<div class="error" hidden></div><button type="submit" class="visually-hidden" tabindex="-1">OK</button>`;

// Переключатель-галочка (choice multi): возвращает функцию, которая читает текущее значение
function bindToggle(key, initial) {
  let value = initial;
  const el = app.querySelector(`[data-action=${key}]`);
  if (el) el.onclick = () => { value = !value; el.classList.toggle("active", value); haptic("selection"); };
  return () => value;
}

// ---------- экран: добавить / изменить спортсмена ----------
async function renderAthleteForm(id) {
  const editing = id != null;
  const a = editing ? await api("GET", `/api/athletes/${id}`) : null;
  const today = todayIso();
  const defaultGroup = editing ? a.group_id : (typeof state.group === "number" ? state.group : null);
  if (!editing && isTrainer() && !groups().length) {
    app.innerHTML = `
      ${backLink()}
      <h1>${t("Новый спортсмен")}</h1>
      <div class="meta">${t("У вас пока нет групп. Попросите владельца зала создать вашу группу — после подтверждения можно будет добавлять спортсменов.")}</div>`;
    bindBack();
    setMain(t("Попросить новую группу"), () => replaceWith("groupForm"));
    return;
  }
  if (!editing) {
    state.me = await api("GET", "/api/me");  // актуальное число спортсменов для лимита
    const plan = state.me.gym.plan;
    if (!plan.can_add) {
      app.innerHTML = `
        ${backLink()}
        <h1>${t("Новый спортсмен")}</h1>
        <div class="meta">${t("Бесплатно можно вести до {limit} спортсменов — в зале уже {n}.", { limit: plan.limit, n: plan.athletes })}</div>
        <div class="hint">${isOwner()
          ? t("Подписка снимает ограничение: {stars} ⭐ за {days} дней. Все данные сохраняются.", { stars: plan.price_stars, days: plan.days })
          : t("Попросите владельца зала оформить подписку (Настройки → Подписка).")}</div>`;
      bindBack();
      if (isOwner()) setMain(t("Оформить подписку"), () => replaceWith("plan"));
      return;
    }
  }

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? t("Изменить данные") : t("Новый спортсмен")}</h1>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("ФИО")}</span>
          <input name="full_name" maxlength="100" autocomplete="off" required value="${esc(a?.full_name)}"></label>
        <label class="field"><span>${t("Дата рождения")}</span>
          <input name="birth_date" type="date" min="1920-01-01" max="${today}" value="${esc(a?.birth_date)}"></label>
        <label class="field"><span>${t("Группа")}</span>
          <select name="group_id">${groupOptions(defaultGroup)}</select></label>
      </div>
      ${editing ? "" : `
      <div class="form">
        <label class="field"><span>${t("Первая оплата")}</span>
          <input name="paid_on" type="date" min="2000-01-01" max="${today}" value="${today}"></label>
        <label class="field"><span>${t("Сумма")}</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="${t("Не указана")}"></label>
      </div>
      <div class="hint">${t("Если спортсмен ещё не платил, очистите дату.")}</div>`}
      ${formTail}
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  if (!editing) form.full_name.focus();
  bindForm(form, editing ? t("Сохранить") : t("Добавить"), async () => {
    const body = {
      full_name: form.full_name.value,
      birth_date: form.birth_date.value || null,
      group_id: form.group_id.value ? Number(form.group_id.value) : null,
    };
    if (!editing) {
      body.paid_on = form.paid_on.value || null;
      body.amount = form.amount.value || null;
    }
    const save = (extra) => editing
      ? api("PUT", `/api/athletes/${id}`, { ...body, ...extra })
      : api("POST", "/api/athletes", { ...body, ...extra });
    let res;
    try {
      res = await save({});
    } catch (e) {
      if (!e.data?.duplicate) throw e;
      // Такое ФИО уже есть: бывают тёзки, поэтому спрашиваем, а не запрещаем
      if (!await confirmDialog(`${e.message}\n\n${t("Нажмите OK, чтобы всё равно сохранить.")}`)) return;
      res = await save({ force: true });
    }
    state.list = null;
    if (editing) back(); else replaceWith("detail", { id: res.id });
    haptic("success");
  });
}

// ---------- экран: напоминания спортсмену и родителям ----------
async function renderClients(id) {
  const a = await api("GET", `/api/athletes/${id}`);
  const params = currentParams();
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Напоминания")}</h1>
    <div class="meta">${esc(a.full_name)}</div>
    <div class="hint">${t("Отправьте ссылку спортсмену или родителям. Они откроют её в Telegram и нажмут «Старт» — бот сам напомнит им за 3 дня до конца абонемента, в день окончания и когда закончатся занятия.")}</div>
    ${params.link ? `
    <div class="section-title">${t("Ссылка · действует 30 дней")}</div>
    <div class="list"><div class="line link-box">${esc(params.link)}</div></div>
    <div class="list" style="margin-top:12px"><button class="action" data-action="copy">${t("Скопировать ссылку")}</button></div>` : ""}
    <div class="section-title">${t("Подписаны")}</div>
    ${a.subscribers.length ? `<div class="list">${a.subscribers.map((c) => `
      <div class="line">
        <span class="grow">${esc(c.name)}</span>
        <button class="remove" data-user="${c.user_id}">${t("Отключить")}</button>
      </div>`).join("")}</div>` : `<div class="list"><div class="line hint-line">${t("Пока никто")}</div></div>`}
  `;
  bindBack();
  const text = t("Напоминания об оплате абонемента: {name}, «{gym}». Откройте ссылку и нажмите «Старт»",
    { name: a.full_name, gym: state.me.gym.name });
  if (params.link) {
    app.querySelector("[data-action=copy]").onclick = async () => {
      try { await navigator.clipboard.writeText(params.link); toast(t("Ссылка скопирована")); }
      catch (_) { toast(t("Не удалось скопировать — выделите ссылку вручную")); }
    };
    setMain(t("Отправить в Telegram"), () => shareLink(params.link, text));
  } else {
    setMain(t("Создать ссылку"), () => runMain(async () => {
      try {
        const res = await api("POST", `/api/athletes/${id}/client-link`);
        params.link = res.link;
        haptic("success");
        await render();
      } catch (e) { showError(e); }
    }));
  }
  app.querySelectorAll("[data-user]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog(t("Отключить напоминания этому человеку?"))) return;
      try {
        await api("DELETE", `/api/athletes/${id}/clients/${el.dataset.user}`);
        haptic("success");
        await render();
      } catch (e) { showError(e); }
    };
  });
}

// ---------- экран: заморозка ----------
async function renderFreezeForm(id) {
  const a = await api("GET", `/api/athletes/${id}`);
  const today = todayIso();
  const start = today < a.last_payment ? a.last_payment : today;
  const presets = [["7", "Неделя"], ["14", "2 недели"], ["month", "Месяц"], ["", "Без даты"]];

  app.innerHTML = `
    ${backLink()}
    <h1>${t("Заморозка")}</h1>
    <div class="meta">${esc(a.full_name)} · ${t("оплачено до {date}", { date: fmtDate(a.paid_until) })}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Начало")}</span>
          <input name="start" type="date" min="${a.last_payment}" max="${a.paid_until}" value="${start}" required></label>
        <label class="field"><span>${t("Вернётся")}</span>
          <input name="end" type="date" min="${addDays(start, 1)}" value="${addDays(start, 14)}"></label>
      </div>
      <div class="presets">${presets.map(([key, label]) =>
        `<button type="button" class="preset" data-preset="${key}">${t(label)}</button>`).join("")}</div>
      <div class="hint" id="freeze-hint"></div>
      ${formTail}
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  const hint = document.getElementById("freeze-hint");
  const update = () => {
    const s = form.start.value, e = form.end.value;
    form.end.min = s ? addDays(s, 1) : "";
    if (!s) { hint.textContent = ""; return; }
    if (!e) {
      hint.textContent = t("Без даты: пока абонемент заморожен, срок оплаты сдвигается каждый день. Когда спортсмен вернётся, нажмите «Разморозить».");
      return;
    }
    const n = daysBetween(s, e);
    hint.textContent = n > 0
      ? t("{days} заморозки. Будет оплачено до {date}.", { days: days(n), date: fmtDate(addDays(a.paid_until, n)) })
      : t("Дата возвращения должна быть позже начала.");
  };
  form.start.oninput = update;
  form.end.oninput = update;
  app.querySelectorAll("[data-preset]").forEach((el) => {
    el.onclick = () => {
      const s = form.start.value || today;
      const key = el.dataset.preset;
      form.end.value = key === "" ? "" : key === "month" ? addMonths(s, 1) : addDays(s, Number(key));
      update();
    };
  });
  update();

  bindForm(form, t("Заморозить"), async () => {
    await api("POST", `/api/athletes/${id}/freezes`, { start: form.start.value, end: form.end.value || null });
    state.list = null;
    haptic("success");
    back();
    toast(t("Абонемент заморожен"));
  });
}

// ---------- экран: создание зала / нет доступа ----------
function langSwitchHtml() {
  return `<div class="lang-row">
    <button type="button" class="preset ${lang === "ru" ? "active" : ""}" data-lang="ru">Русский</button>
    <button type="button" class="preset ${lang === "ky" ? "active" : ""}" data-lang="ky">Кыргызча</button>
  </div>`;
}

function bindLangSwitch() {
  app.querySelectorAll("[data-lang]").forEach((el) => {
    el.onclick = async () => {
      if (el.dataset.lang === lang) return;
      try {
        await api("PUT", "/api/me/lang", { lang: el.dataset.lang });
        lang = el.dataset.lang;
        if (state.me) state.me.lang = lang;
        document.documentElement.lang = lang;
        haptic("success");
        state.list = null;
        await render();
      } catch (e) { showError(e); }
    };
  });
}

async function renderOnboarding() {
  if (state.me.blocked_gym) {
    app.innerHTML = `
      <h1>${t("Зал отключён")}</h1>
      <div class="meta">${t("Зал «{name}» временно отключён. Обратитесь в техподдержку.", { name: esc(state.me.blocked_gym) })}</div>
      ${supportHtml()}`;
    bindSupport();
    return;
  }
  if (state.me.pending_gyms && state.me.pending_gyms.length && !state.me.gym) {
    const p = state.me.pending_gyms[0];
    app.innerHTML = `
      <h1>${t("Ждём подтверждения")}</h1>
      <div class="meta">${t("Вас добавили в зал «{gym}» ({role}). Доступ откроется после подтверждения техподдержкой — бот пришлёт сообщение.",
        { gym: esc(p.name), role: roleName(p.role).toLowerCase() })}</div>
      <div class="hint">${t(ROLE_HINTS[p.role])}</div>
      ${langSwitchHtml()}
      ${supportHtml()}`;
    bindSupport();
    bindLangSwitch();
    return;
  }
  if (!state.me.can_create_gym) {
    app.innerHTML = `
      <h1>${t("Нет доступа")}</h1>
      <div class="meta">${t("Приложение работает только по приглашению.")}</div>
      <div class="list info">
        <div class="info-row"><span class="key">${t("Ваш Telegram ID")}</span><span class="val"><b>${state.me.user.id}</b></span></div>
      </div>
      <div class="hint">${t("Отправьте этот номер владельцу зала — он добавит вас в «Настройки → Тренеры и сотрудники». Или попросите у него ссылку-приглашение. Хотите подключить свой зал — напишите в техподдержку.")}</div>
      ${langSwitchHtml()}
      ${supportHtml()}`;
    bindSupport();
    bindLangSwitch();
    return;
  }
  const another = !!state.me.gym || state.stack.length > 1;  // уже работает в зале и создаёт ещё один
  app.innerHTML = `
    ${another ? backLink() : ""}
    <h1>${another ? t("Новый зал") : t("Ваш зал")}</h1>
    <div class="meta">${t("Создайте зал, чтобы вести учёт оплат. Группы и спортсменов добавите потом.")}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Название зала")}</span>
          <input name="name" maxlength="80" autocomplete="off" placeholder="${t("Например, Кунг-фу 5 мкр")}" required></label>
      </div>
      <div class="list" style="margin-top:12px">
        <button type="button" class="choice multi" data-action="consent">
          <span class="grow">${t("Спортсмены (а за детей — родители) согласны, что их ФИО, даты рождения и оплаты хранятся в этом сервисе")}</span>
        </button>
      </div>
      <div class="hint">${t("Подробнее — в")} <a href="#" data-action="privacy">${t("политике конфиденциальности")}</a>.
        ${state.me.free_athletes > 0 ? t("Бесплатно — до {n} спортсменов.", { n: state.me.free_athletes }) : ""}</div>
      ${formTail}
    </form>
    ${another ? "" : langSwitchHtml()}
  `;
  if (another) bindBack();
  bindLangSwitch();
  const form = app.querySelector("form");
  form.name.focus();
  const consent = bindToggle("consent", false);
  app.querySelector("[data-action=privacy]").onclick = (ev) => { ev.preventDefault(); openPrivacy(); };
  bindForm(form, t("Создать зал"), async () => {
    if (!consent()) throw new Error(t("Отметьте согласие спортсменов на хранение данных"));
    await api("POST", "/api/gyms", { name: form.name.value, accept_terms: true });
    await openGym();
  });
}

function openPrivacy() {
  openUrl(`${location.origin}/privacy`);
}

function planHint(plan) {
  if (plan.kind === "paid") return t("до {date}", { date: fmtDate(plan.until) });
  if (plan.kind === "unlimited") return t("без ограничений");
  return t("бесплатно · {n} из {limit}", { n: plan.athletes, limit: plan.limit });
}

// ---------- экран: мои залы ----------
async function renderGyms() {
  state.me = await api("GET", "/api/me");
  const current = state.me.gym?.id;
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Мои залы")}</h1>
    <div class="meta">${t("Нажмите на зал, чтобы перейти в него. Данные залов не смешиваются.")}</div>
    <div class="list">${state.me.gyms.map((g) => `
      <button class="choice ${g.id === current ? "active" : ""}" data-gym="${g.id}">
        <span class="grow">${esc(g.name)}<div class="sub">${roleName(g.role)}${g.id === current ? " · " + t("открыт сейчас") : ""}</div></span>
      </button>`).join("")}
    </div>
    ${(state.me.pending_gyms || []).length ? `
    <div class="section-title">${t("Ждут подтверждения")}</div>
    <div class="list">${state.me.pending_gyms.map((g) => `
      <div class="line"><span class="grow">${esc(g.name)}<div class="sub">${roleName(g.role)}</div></span></div>`).join("")}</div>` : ""}
    <div class="hint">${t("Чтобы работать ещё в одном зале, попросите его владельца добавить вас по Telegram ID ({id}) или прислать ссылку-приглашение.", { id: state.me.user.id })}</div>
  `;
  bindBack();
  app.querySelectorAll("[data-gym]").forEach((el) => {
    el.onclick = async () => {
      const gymId = Number(el.dataset.gym);
      if (gymId === current) { back(); return; }
      try {
        await api("POST", "/api/me/gym", { gym_id: gymId });
        await openGym();
        toast(t("Открыт зал «{name}»", { name: state.me.gym.name }));
      } catch (e) { showError(e); }
    };
  });
  if (state.me.can_create_gym) setMain(t("Создать ещё зал"), () => go("onboarding"));
}

// Перейти в другой зал: заново загружаем всё и начинаем с главного экрана
async function openGym() {
  state.me = await api("GET", "/api/me");
  state.list = null;
  setGroup("all");
  state.stack = [{ view: state.me.gym ? "list" : "onboarding", params: {} }];
  haptic("success");
  await render();
}

// ---------- экран: подписка ----------
async function renderPlan() {
  state.me = await api("GET", "/api/me");
  const plan = state.me.gym.plan;
  const status = plan.kind === "paid"
    ? t("Оплачено до {date} включительно. Спортсменов — без ограничений.", { date: fmtDate(plan.until) })
    : plan.kind === "unlimited" ? t("Ваш зал работает без ограничений.")
    : t("Бесплатный тариф: до {limit} спортсменов. Сейчас {n}.", { limit: plan.limit, n: plan.athletes });
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Подписка")}</h1>
    <div class="meta">${status}</div>
    ${plan.kind !== "unlimited" ? `
    <div class="list info">
      <div class="info-row"><span class="key">${t("Бесплатно")}</span><span class="val">${t("до {n} спортсменов", { n: plan.free_athletes })}</span></div>
      <div class="info-row"><span class="key">${t("Подписка")}</span><span class="val">${t("{stars} ⭐ за {days} дней", { stars: plan.price_stars, days: plan.days })}</span></div>
      <div class="info-row"><span class="key">${t("Что даёт")}</span><span class="val">${t("сколько угодно спортсменов")}</span></div>
    </div>
    <div class="hint">${t("Оплата звёздами Telegram — прямо здесь, без карты в приложении. Звёзды покупаются в Telegram. Если подписка закончится, данные останутся: просто нельзя будет добавлять новых спортсменов сверх {n}. Вопросы по оплате — команда /paysupport у бота.", { n: plan.free_athletes })}</div>` : ""}
  `;
  bindBack();
  if (plan.kind === "unlimited") return;
  setMain(t(plan.kind === "paid" ? "Продлить на {days} дней · {stars} ⭐" : "Оплатить {days} дней · {stars} ⭐", { days: plan.days, stars: plan.price_stars }),
    () => runMain(async () => {
      try {
        const { link } = await api("POST", "/api/plan/invoice");
        if (!(inTelegramClient && tg.openInvoice)) { window.open(link, "_blank"); return; }
        tg.openInvoice(link, async (status) => {
          if (status === "paid") {
            haptic("success");
            toast(t("Оплачено, спасибо!"));
            // Бот получает подтверждение оплаты чуть позже — обновляем через пару секунд
            setTimeout(() => { if (currentView() === "plan") render(); }, 2500);
          } else if (status === "failed") {
            toast(t("Оплата не прошла"));
          }
        });
      } catch (e) { showError(e); }
    }));
}

// ---------- экран: удалить зал ----------
async function renderDeleteGym() {
  const name = state.me.gym.name;
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Удалить зал")}</h1>
    <div class="meta">${t("Будут удалены все спортсмены, оплаты, группы, сотрудники и журнал зала «{name}». Восстановить их будет нельзя.", { name: esc(name) })}</div>
    <div class="hint">${t("Сначала можно сохранить данные: Настройки → Выгрузить в Excel.")}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Введите название зала")}</span>
          <input name="confirm" autocomplete="off" placeholder="${esc(name)}" required></label>
      </div>
      ${formTail}
    </form>
  `;
  bindBack();
  const form = app.querySelector("form");
  bindForm(form, t("Удалить навсегда"), async () => {
    if (!await confirmDialog(t("Точно удалить «{name}» со всеми данными?", { name }))) return;
    await api("DELETE", "/api/gym", { confirm: form.confirm.value });
    haptic("success");
    location.reload();
  });
}

// ---------- экран: настройки ----------
const WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

// «Пн, Ср, Пт в 18:00» / «каждый день в 18:00» / «выключены»
function reminderLine(time, days) {
  if (!days.length) return t("напоминания выключены");
  const sorted = [...days].sort((a, b) => a - b);
  return t("{days} в {time}", {
    days: sorted.length === 7 ? t("каждый день") : sorted.map((d) => t(WEEKDAYS[d])).join(", "), time,
  });
}

// Поля «Время» и «Дни» напоминаний (зал и группы)
function reminderFields(time, days) {
  const chosen = new Set(days);
  return `
    <div class="form">
      <label class="field"><span>${t("Время")}</span>
        <input name="reminder_time" type="time" required value="${time}"></label>
      <div class="field"><span>${t("Дни")}</span>
        <div class="days">${WEEKDAYS.map((d, i) =>
          `<button type="button" class="day ${chosen.has(i) ? "active" : ""}" data-day="${i}">${t(d)}</button>`).join("")}
        </div>
      </div>
    </div>`;
}

function bindReminderFields(days) {
  const chosen = new Set(days);
  app.querySelectorAll("[data-day]").forEach((el) => {
    el.onclick = () => {
      const d = Number(el.dataset.day);
      if (chosen.has(d)) chosen.delete(d); else chosen.add(d);
      el.classList.toggle("active", chosen.has(d));
      haptic("selection");
    };
  });
  return chosen;
}

function clientToggleHtml(active, sub) {
  return `
    <div class="list" style="margin-top:12px">
      <button type="button" class="choice multi ${active ? "active" : ""}" data-action="client-reminders">
        <span class="grow">${t("Напоминать спортсменам и родителям")}
          <div class="sub">${sub}</div></span>
      </button>
    </div>`;
}

async function renderSettings() {
  const gym = state.me.gym;
  const owner = isOwner();
  const myGyms = state.me.gyms || [];
  const links = [
    isDev() ? ["dev", t("Кабинет разработчика"), ""] : null,
    myGyms.length > 1 || state.me.can_create_gym ? ["gyms", t("Мои залы"), myGyms.length > 1 ? myGyms.length : ""] : null,
    owner || isTrainer() ? ["groups", isTrainer() ? t("Мои группы") : t("Группы"), groups().length] : null,
    owner ? ["staff", t("Тренеры и сотрудники"), ""] : null,
    owner || isTrainer() ? ["audit", t("Журнал действий"), isTrainer() ? t("мои группы") : ""] : null,
    owner || isTrainer() ? ["export", t("Выгрузить в Excel"), t("в чат с ботом")] : null,
    owner && gym.plan.kind !== "unlimited" ? ["plan", t("Подписка"), planHint(gym.plan)] : null,
    ["roles", t("Роли и права"), ""],
  ].filter(Boolean);

  app.innerHTML = `
    ${backLink()}
    <h1>${t("Настройки")}</h1>
    <div class="meta">${t("Вы: {role}", { role: (isDev() ? t("разработчик") : roleName(role()).toLowerCase()) })}${isTrainer()
      ? " · " + t("ваши группы: {names}", { names: esc(groupNames(gym.group_ids)) }) : ""}</div>
    ${!owner ? `<div class="hint">${t(ROLE_HINTS[role()])}</div>` : ""}
    <div class="list">${links.map(([key, label, hint]) => `
      <button class="action" data-action="${key}">${label}<span class="action-hint">${hint}</span></button>`).join("")}
    </div>
    ${owner ? `
    <div class="section-title">${t("Зал")}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Название")}</span>
          <input name="name" maxlength="80" autocomplete="off" required value="${esc(gym.name)}"></label>
      </div>
      <div class="section-title">${t("Напоминания: спортсмены без группы")}</div>
      ${reminderFields(gym.reminder_time, gym.reminder_days)}
      <div class="hint">${t("У каждой группы свои время и дни напоминаний: «Группы» → нажмите на группу. Здесь — для спортсменов без группы; эти же настройки получают новые группы.")}</div>
      ${clientToggleHtml(gym.client_reminders, t("Спортсменам без группы — тем, кто подписался по ссылке из карточки спортсмена. Для групп включается в настройках группы."))}
      ${formTail}
    </form>
    <div class="list danger-zone">
      <button class="action danger" data-action="delete-gym">${t("Удалить зал и все данные")}</button>
    </div>` : ""}
    <div class="section-title">${t("Язык")}</div>
    ${langSwitchHtml()}
    ${supportHtml()}
    <div class="hint" style="margin-top:16px"><a href="#" data-action="privacy">${t("Политика конфиденциальности")}</a></div>
  `;

  bindBack();
  bindSupport();
  bindLangSwitch();
  const on = (key, view) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = () => go(view); };
  on("dev", "dev");
  on("groups", "groups");
  on("gyms", "gyms");
  on("staff", "staff");
  on("audit", "audit");
  on("plan", "plan");
  on("roles", "roles");
  on("delete-gym", "deleteGym");
  app.querySelector("[data-action=privacy]").onclick = (ev) => { ev.preventDefault(); openPrivacy(); };
  const exportBtn = app.querySelector("[data-action=export]");
  if (exportBtn) exportBtn.onclick = async () => {
    exportBtn.disabled = true;
    try {
      await api("POST", "/api/export");
      haptic("success");
      toast(t("Файл отправлен в чат с ботом"));
    } catch (e) { showError(e); }
    exportBtn.disabled = false;
  };
  if (!owner) return;
  const clientReminders = bindToggle("client-reminders", gym.client_reminders);
  const chosen = bindReminderFields(gym.reminder_days);
  const form = app.querySelector("form");
  bindForm(form, t("Сохранить"), async () => {
    await api("PUT", "/api/gym", {
      name: form.name.value,
      reminder_time: form.reminder_time.value,
      reminder_days: [...chosen],
      client_reminders: clientReminders(),
    });
    state.me = await api("GET", "/api/me");
    state.list = null;
    haptic("success");
    back();
    toast(t("Настройки сохранены"));
  });
}

// ---------- экран: роли и права ----------
async function renderRoles() {
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Роли и права")}</h1>
    <div class="meta">${t("Кто что может делать в зале")}</div>
    <div class="form">${["owner", "trainer", "admin"].map((r) => `
      <div class="role-card"><b>${roleName(r)}</b><span class="sub">${t(ROLE_HINTS[r])}</span></div>`).join("")}
    </div>
    <div class="hint">${t("Новых тренеров и администраторов добавляет владелец — доступ открывается после подтверждения техподдержкой. Спортсмены и родители получают напоминания об оплате по ссылке из карточки спортсмена.")}</div>
    ${supportHtml()}
  `;
  bindBack();
  bindSupport();
}

// ---------- сотрудники ----------
function roleLine(roleKey, groupIds, list) {
  return roleName(roleKey) + (roleKey === "trainer" ? ` · ${esc(groupNames(groupIds, list))}` : "");
}

// ---------- заявки тренеров на группы ----------
function pendingHtml(list) {
  if (!list.length) return "";
  const trainer = isTrainer();
  return `
    <div class="section-title">${trainer ? t("Ждут подтверждения") : t("Заявки тренеров на группы")} <span class="count">${list.length}</span></div>
    <div class="list">${list.map((g) => `
      <div class="line">
        <span class="grow">${esc(g.name)}${g.kind === "delete" ? ` <span class="tag bad">${t("удаление")}</span>` : ""}
          ${trainer ? "" : `<div class="sub">${t(g.kind === "delete" ? "просит удалить {name}" : "просит {name}", { name: esc(g.trainer) })}</div>`}</span>
        ${isOwner() ? `<button class="remove ok" data-approve="${g.id}" data-kind="${g.kind}">${t("Подтвердить")}</button>` : ""}
        <button class="remove" data-reject="${g.id}" data-name="${esc(g.name)}">${trainer ? t("Отозвать") : t("Отклонить")}</button>
      </div>`).join("")}</div>`;
}

function bindPending(prefix = "/api/groups") {
  app.querySelectorAll("[data-approve]").forEach((el) => {
    el.onclick = async () => {
      if (el.dataset.kind === "delete" && !await confirmDialog(t("Удалить группу по просьбе тренера? Спортсмены останутся без группы."))) return;
      try {
        await api("POST", `${prefix}/${el.dataset.approve}/approve`);
        haptic("success");
        state.list = null;
        toast(el.dataset.kind === "delete" ? t("Группа удалена") : t("Группа подтверждена и закреплена за тренером"));
        await render();
      } catch (e) { showError(e); }
    };
  });
  app.querySelectorAll("[data-reject]").forEach((el) => {
    el.onclick = async () => {
      const text = isTrainer() && prefix === "/api/groups"
        ? t("Отозвать заявку на группу «{name}»?", { name: el.dataset.name })
        : t("Отклонить заявку на группу «{name}»?", { name: el.dataset.name });
      if (!await confirmDialog(text)) return;
      try {
        await api("POST", `${prefix}/${el.dataset.reject}/reject`);
        haptic("success");
        state.list = null;
        await render();
      } catch (e) { showError(e); }
    };
  });
}

// ---------- экран: тренеры и сотрудники ----------
function staffRows(list, groupList) {
  return `<div class="list">${list.map((m) => `
    <button class="row" data-user="${m.user_id}">
      <span class="row-main">
        <span class="row-name">${esc(m.name)}${m.me ? " " + t("(вы)") : ""}${m.status === "pending"
          ? ` <span class="tag warn">${t("ждёт подтверждения")}</span>` : ""}</span>
        <span class="row-sub">${m.role === "trainer"
          ? (m.group_ids.length ? esc(groupNames(m.group_ids, groupList)) : t("групп пока нет"))
          : roleName(m.role)}</span>
      </span>
    </button>`).join("")}</div>`;
}

async function renderStaff() {
  const [data, pending] = await Promise.all([api("GET", "/api/staff"), api("GET", "/api/groups/pending")]);
  const trainers = data.staff.filter((m) => m.role === "trainer");
  const others = data.staff.filter((m) => m.role !== "trainer");
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Тренеры и сотрудники")}</h1>
    <div class="meta">${t("Тренер видит только своих спортсменов, администратор — только отмечает оплаты и заморозки. Нажмите на человека, чтобы изменить роль, группы, имя или удалить.")}</div>
    ${pendingHtml(pending)}
    <div class="section-title">${t("Тренеры")} <span class="count">${trainers.length}</span></div>
    ${trainers.length ? staffRows(trainers) : `<div class="list"><div class="line hint-line">${t("Тренеров пока нет")}</div></div>`}
    <div class="section-title">${t("Вы и администраторы")}</div>
    ${staffRows(others)}
    <div class="list" style="margin-top:12px">
      <button class="action" data-action="add-by-id">${t("Добавить по Telegram ID")}</button>
    </div>
    ${data.invites.length ? `
    <div class="section-title">${t("Неиспользованные приглашения")}</div>
    <div class="list">${data.invites.map((i) => `
      <div class="line">
        <span class="grow">${roleLine(i.role, i.group_ids)}
          <div class="sub">${t("действует до {date}", { date: fmtDate(i.expires_at.slice(0, 10)) })}</div></span>
        <button class="remove" data-share="${esc(i.link)}">${t("Отправить")}</button>
        <button class="remove" data-revoke="${esc(i.token)}">${t("Отозвать")}</button>
      </div>`).join("")}</div>` : ""}
    <div class="hint" style="margin-top:12px">${data.needs_approval
      ? t("Новый сотрудник получает доступ после подтверждения техподдержкой — обычно в течение дня. Бот сообщит ему и вам.")
      : t("В бот попадают только те, кого вы добавили по ID или пригласили по ссылке.")}</div>
  `;
  bindBack();
  bindPending();
  app.querySelectorAll("[data-user]").forEach((el) => {
    const m = data.staff.find((x) => x.user_id === Number(el.dataset.user));
    el.onclick = () => go("staffForm", { member: m });
  });
  app.querySelector("[data-action=add-by-id]").onclick = () => go("staffAdd", { needsApproval: data.needs_approval });
  app.querySelectorAll("[data-share]").forEach((el) => { el.onclick = () => shareInvite(el.dataset.share); });
  app.querySelectorAll("[data-revoke]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog(t("Отозвать приглашение? Ссылка перестанет работать."))) return;
      try { await api("DELETE", `/api/invites/${el.dataset.revoke}`); haptic("success"); await render(); }
      catch (e) { showError(e); }
    };
  });
  setMain(t("Пригласить по ссылке"), () => go("inviteForm"));
}

// ---------- экран: добавить сотрудника по Telegram ID ----------
function staffAddFormHtml(roles, groupList) {
  return `
    <form novalidate>
      <div class="form">
        <label class="field"><span>Telegram ID</span>
          <input name="user_id" inputmode="numeric" autocomplete="off" placeholder="${t("Например, 123456789")}" required></label>
        <label class="field"><span>${t("Имя")}</span>
          <input name="name" maxlength="100" autocomplete="off" placeholder="${t("Например, Тренер Азамат")}" required></label>
      </div>
      <div class="hint">${t("Свой ID человек увидит, если откроет бота и нажмёт «Старт».")}</div>
      ${roleFields(roles, "trainer", [], groupList)}
      ${formTail}
    </form>`;
}

async function renderStaffAdd() {
  const { needsApproval } = currentParams();
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Добавить по ID")}</h1>
    <div class="meta">${needsApproval
      ? t("Доступ откроется после подтверждения техподдержкой — бот сообщит сотруднику.")
      : t("Создайте кабинет тренера заранее — он сразу попадёт в зал, когда откроет бота.")}</div>
    ${staffAddFormHtml(isDev() ? ["trainer", "admin", "owner"] : ["trainer", "admin"])}
  `;
  bindBack();
  const form = app.querySelector("form");
  form.user_id.focus();
  const st = bindRoleFields("trainer", []);
  bindForm(form, t("Добавить"), async () => {
    const res = await api("POST", "/api/staff", {
      user_id: form.user_id.value.trim(), name: form.name.value, role: st.role, group_ids: [...st.groups],
    });
    haptic("success");
    back();
    toast(res.pending ? t("Отправлено на подтверждение") : t("Сотрудник добавлен"));
  });
}

// Выбор роли и групп тренера — общий для приглашения и карточки сотрудника
function roleFields(roles, current, groupIds, groupList = groups()) {
  const selected = new Set(groupIds);
  return `
    <div class="section-title">${t("Роль")}</div>
    <div class="list">${roles.map((r) => `
      <button type="button" class="choice ${r === current ? "active" : ""}" data-role="${r}">
        <span class="grow">${roleName(r)}<div class="sub">${t(ROLE_HINTS[r])}</div></span>
      </button>`).join("")}
    </div>
    <div id="trainer-groups" ${current === "trainer" ? "" : "hidden"}>
      <div class="section-title">${t("Группы тренера")}</div>
      ${groupList.length ? `<div class="list">${groupList.map((g) => `
        <button type="button" class="choice multi ${selected.has(g.id) ? "active" : ""}" data-gid="${g.id}">
          <span class="grow">${esc(g.name)}</span>
        </button>`).join("")}</div>`
        : `<div class="hint">${t("Групп пока нет. Тренер сможет сам попросить создать свою группу — вы её подтвердите.")}</div>`}
    </div>`;
}

function bindRoleFields(initialRole, initialGroups) {
  const st = { role: initialRole, groups: new Set(initialGroups) };
  app.querySelectorAll("[data-role]").forEach((el) => {
    el.onclick = () => {
      st.role = el.dataset.role;
      app.querySelectorAll("[data-role]").forEach((b) => b.classList.toggle("active", b === el));
      document.getElementById("trainer-groups").hidden = st.role !== "trainer";
    };
  });
  app.querySelectorAll("[data-gid]").forEach((el) => {
    el.onclick = () => {
      const id = Number(el.dataset.gid);
      if (st.groups.has(id)) st.groups.delete(id); else st.groups.add(id);
      el.classList.toggle("active", st.groups.has(id));
    };
  });
  return st;
}

function shareInvite(link) {
  shareLink(link, t("Приглашение в зал «{gym}» — откройте ссылку и нажмите «Старт»", { gym: state.me.gym.name }));
}

async function renderInviteForm() {
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Приглашение")}</h1>
    <div class="meta">${t("Кого пригласить в зал?")}</div>
    <form novalidate>
      ${roleFields(["trainer", "admin"], "trainer", [])}
      ${formTail}
    </form>
  `;
  bindBack();
  const st = bindRoleFields("trainer", []);
  bindForm(app.querySelector("form"), t("Создать ссылку"), async () => {
    const res = await api("POST", "/api/invites", { role: st.role, group_ids: [...st.groups] });
    haptic("success");
    replaceWith("inviteLink", { link: res.link, role: st.role, needsApproval: res.needs_approval });
  });
}

async function renderInviteLink() {
  const { link, role: r, needsApproval } = currentParams();
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Ссылка готова")}</h1>
    <div class="meta">${roleName(r)} · ${t("одноразовая, действует 7 дней")}</div>
    <div class="list"><div class="line link-box">${esc(link)}</div></div>
    <div class="list" style="margin-top:12px">
      <button class="action" data-action="copy">${t("Скопировать ссылку")}</button>
    </div>
    <div class="hint" style="margin-top:12px">${needsApproval
      ? t("Сотрудник открывает ссылку и нажимает «Старт» в боте. Доступ откроется после подтверждения техподдержкой — бот сообщит вам обоим.")
      : t("Сотрудник открывает ссылку, нажимает «Старт» в боте — и сразу попадает в ваш зал. Вам придёт уведомление.")}</div>
  `;
  bindBack();
  app.querySelector("[data-action=copy]").onclick = async () => {
    try { await navigator.clipboard.writeText(link); toast(t("Ссылка скопирована")); }
    catch (_) { toast(t("Не удалось скопировать — выделите ссылку вручную")); }
  };
  setMain(t("Отправить в Telegram"), () => shareInvite(link));
}

async function renderStaffForm() {
  const { member: m } = currentParams();
  // Себе владелец меняет только имя; назначать владельцев может только разработчик
  const roles = isDev() ? ["owner", "admin", "trainer"] : ["admin", "trainer"];
  const roleEditable = !m.me || isDev();
  app.innerHTML = `
    ${backLink()}
    <h1>${esc(m.name)}</h1>
    <div class="meta">${m.me ? t("Это вы") : `Telegram ID ${m.user_id}`}${m.status === "pending"
      ? " · " + t("ждёт подтверждения техподдержкой") : ""}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Имя")}</span>
          <input name="name" maxlength="100" autocomplete="off" value="${esc(m.name)}"></label>
      </div>
      ${roleEditable ? roleFields(roles, m.role, m.group_ids) : `<div class="hint">${t(ROLE_HINTS[m.role])}</div>`}
      ${formTail}
    </form>
    ${m.me && !isDev() ? "" : `<div class="list danger-zone">
      <button class="action danger" data-action="remove">${m.me ? t("Выйти из зала") : t("Удалить из зала")}</button>
    </div>`}
  `;
  bindBack();
  const st = roleEditable ? bindRoleFields(m.role, m.group_ids) : { role: m.role, groups: new Set(m.group_ids) };
  bindForm(app.querySelector("form"), t("Сохранить"), async () => {
    const form = app.querySelector("form");
    await api("PUT", `/api/staff/${m.user_id}`, { role: st.role, group_ids: [...st.groups], name: form.name.value });
    haptic("success");
    if (m.me) { state.me = await api("GET", "/api/me"); state.list = null; }
    back();
    toast(t("Сохранено"));
  });
  const removeBtn = app.querySelector("[data-action=remove]");
  if (removeBtn) removeBtn.onclick = async () => {
    const text = m.me ? t("Выйти из зала? Вы потеряете доступ к его данным.")
      : t("Удалить «{name}» из зала? Он потеряет доступ.", { name: m.name });
    if (!await confirmDialog(text)) return;
    try {
      await api("DELETE", `/api/staff/${m.user_id}`);
      haptic("success");
      if (m.me) { location.reload(); return; }
      back();
      toast(t("Сотрудник удалён"));
    } catch (e) { showError(e); }
  };
}

// ---------- экран: журнал ----------
function auditHtml(rows, withGym) {
  return rows.length ? `<div class="list">${rows.map((r) => `
      <div class="line audit">
        <span class="grow">${esc(r.action)}<div class="sub">${esc(r.at)} · ${esc(r.actor)}${withGym && r.gym ? ` · ${esc(r.gym)}` : ""}</div></span>
      </div>`).join("")}</div>` : `<div class="empty">${t("Пока пусто")}</div>`;
}

async function renderAudit() {
  const rows = await api("GET", "/api/audit");
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Журнал действий")}</h1>
    <div class="meta">${isTrainer() ? t("Действия по вашим группам и ваши собственные") : t("Последние 200 действий сотрудников")}</div>
    ${auditHtml(rows, false)}
  `;
  bindBack();
}

// ---------- экран: группы ----------
async function renderGroups() {
  const list = groups();
  const pending = await api("GET", "/api/groups/pending");
  const trainer = isTrainer();
  app.innerHTML = `
    ${backLink()}
    <h1>${trainer ? t("Мои группы") : t("Группы")}</h1>
    <div class="meta">${trainer
      ? t("Нажмите на группу, чтобы настроить напоминания. Новую группу или удаление подтверждает владелец зала.")
      : t("Нажмите на группу, чтобы переименовать, настроить напоминания или удалить её.")}</div>
    ${pendingHtml(pending.filter((g) => g.kind === "create" || !trainer))}
    ${pending.length ? `<div class="section-title">${trainer ? t("Мои группы") : t("Все группы")}</div>` : ""}
    ${list.length ? `<div class="list">${list.map((g) => `
      <button class="row" data-id="${g.id}">
        <span class="row-main">
          <span class="row-name">${esc(g.name)}${g.delete_requested ? ` <span class="tag bad">${t("удаление ждёт подтверждения")}</span>` : ""}</span>
          <span class="row-sub">${people(g.athletes)} · ${reminderLine(g.reminder_time, g.reminder_days)}${g.client_reminders ? "" : " · " + t("родителям — нет")}</span>
        </span>
      </button>`).join("")}</div>`
      : `<div class="empty">${trainer ? t("У вас пока нет групп.") : t("Групп пока нет. Например, «Вечерняя» и «Детская».")}</div>`}
  `;
  bindBack();
  bindPending();
  app.querySelectorAll(".row").forEach((el) => {
    el.onclick = () => go("groupForm", { id: Number(el.dataset.id) });
  });
  setMain(trainer ? t("Попросить новую группу") : t("Новая группа"), () => go("groupForm"));
}

async function renderGroupForm(id) {
  const editing = id != null;
  const g = editing ? groups().find((x) => x.id === id) : null;
  if (editing && !g) { back(); return; }
  const owner = isOwner();
  const trainer = isTrainer();
  // Напоминания настраивают владелец (любой группы) и тренер (своей); новая заявка тренера — только название
  const reminders = owner || (trainer && editing);
  const gym = state.me.gym;
  const rTime = g?.reminder_time || gym.reminder_time;
  const rDays = g?.reminder_days || gym.reminder_days;
  const rClients = g ? g.client_reminders : gym.client_reminders;

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? (trainer ? esc(g.name) : t("Группа")) : t("Новая группа")}</h1>
    <div class="meta">${editing ? people(g.athletes)
      : trainer ? t("Группа появится после подтверждения владельцем зала и сразу станет вашей.") : ""}</div>
    <form novalidate>
      ${trainer && editing ? "" : `
      <div class="form">
        <label class="field"><span>${t("Название")}</span>
          <input name="name" maxlength="50" autocomplete="off" required value="${esc(g?.name)}"></label>
      </div>`}
      ${reminders ? `
      <div class="section-title">${t("Напоминания о должниках")}</div>
      ${reminderFields(rTime, rDays)}
      <div class="hint">${t("В эти дни бот пришлёт список должников этой группы владельцу, администраторам и тренеру группы. Не выбрано ни одного дня — напоминаний о должниках не будет.")}</div>
      ${clientToggleHtml(rClients, t("Тем, кто подписался по ссылке из карточки спортсмена: за 3 дня до конца абонемента и когда он закончился. Во время напоминаний группы."))}` : ""}
      ${formTail}
    </form>
    ${editing && owner ? `<div class="list danger-zone"><button class="action danger" data-action="delete">${t("Удалить группу")}</button></div>` : ""}
    ${editing && trainer ? `<div class="list danger-zone">${g.delete_requested
      ? `<button class="action" data-action="cancel-delete">${t("Отозвать просьбу об удалении")}</button>`
      : `<button class="action danger" data-action="request-delete">${t("Попросить удалить группу")}</button>`}</div>
      <div class="hint">${t("Удаление группы подтверждает владелец зала.")}</div>` : ""}
  `;
  bindBack();
  const form = app.querySelector("form");
  if (!editing) form.name.focus();
  const chosen = reminders ? bindReminderFields(rDays) : null;
  const clients = reminders ? bindToggle("client-reminders", rClients) : null;
  bindForm(form, editing ? t("Сохранить") : trainer ? t("Отправить на подтверждение") : t("Создать"), async () => {
    let pending = false;
    const body = {};
    if (form.name) body.name = form.name.value;
    if (reminders) {
      body.reminder_time = form.reminder_time.value;
      body.reminder_days = [...chosen];
      body.client_reminders = clients();
    }
    if (editing && trainer) await api("PUT", `/api/groups/${id}/reminders`, body);
    else if (editing) await api("PUT", `/api/groups/${id}`, body);
    else pending = (await api("POST", "/api/groups", body)).pending;
    state.list = null;
    haptic("success");
    back();
    toast(pending ? t("Заявка отправлена владельцу на подтверждение") : t("Сохранено"));
  });
  const on = (key, fn) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = fn; };
  on("delete", async () => {
    const text = g.athletes
      ? t("Удалить группу «{name}»? Спортсмены ({n}) останутся без группы.", { name: g.name, n: g.athletes })
      : t("Удалить группу «{name}»?", { name: g.name });
    if (!await confirmDialog(text)) return;
    try {
      await api("DELETE", `/api/groups/${id}`);
      haptic("success");
      state.list = null;
      back();
      toast(t("Группа удалена"));
    } catch (e) { showError(e); }
  });
  on("request-delete", async () => {
    if (!await confirmDialog(t("Попросить владельца удалить группу «{name}»?", { name: g.name }))) return;
    try {
      await api("DELETE", `/api/groups/${id}`);
      haptic("success");
      state.list = null;
      back();
      toast(t("Просьба отправлена владельцу"));
    } catch (e) { showError(e); }
  });
  on("cancel-delete", async () => {
    try {
      await api("POST", `/api/groups/${id}/reject`);
      haptic("success");
      state.list = null;
      back();
      toast(t("Просьба отозвана"));
    } catch (e) { showError(e); }
  });
}

// =====================================================================
// ---------- кабинет разработчика ----------
// =====================================================================
async function renderDev() {
  const ov = await api("GET", "/api/dev/overview");
  const s = ov.stats;
  const stats = [
    [s.gyms, t("залов")], [s.athletes, t("спортсменов")], [s.staff, t("сотрудников")],
    [s.clients, t("родителей")], [s.payments, t("оплат за месяц")],
    [s.income != null ? new Intl.NumberFormat("ru-RU").format(s.income) : "—", t("доход за месяц")],
  ];
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Кабинет разработчика")}</h1>
    <div class="meta">${t("Все залы, подтверждения и рассылки")}${s.blocked ? " · " + t("отключено залов: {n}", { n: s.blocked }) : ""}</div>
    <div class="stats">${stats.map(([n, label]) => `<div class="stat"><b>${esc(n)}</b><span>${label}</span></div>`).join("")}</div>

    <div class="section-title">${t("Сотрудники ждут подтверждения")} <span class="count">${ov.pending_staff.length}</span></div>
    ${ov.pending_staff.length ? `<div class="list">${ov.pending_staff.map((p) => `
      <div class="line">
        <span class="grow">${esc(p.name)} · ${roleName(p.role)}
          <div class="sub">${esc(p.gym_name)}${p.groups ? " · " + esc(p.groups) : ""} · ID ${p.user_id}${p.added_by ? " · " + t("добавил {name}", { name: esc(p.added_by) }) : ""} · ${esc(p.at)}</div></span>
        <button class="remove ok" data-staff-ok="${p.gym_id}/${p.user_id}">${t("Подтвердить")}</button>
        <button class="remove" data-staff-no="${p.gym_id}/${p.user_id}" data-name="${esc(p.name)}">${t("Отклонить")}</button>
      </div>`).join("")}</div>` : `<div class="list"><div class="line hint-line">${t("Заявок нет")}</div></div>`}

    <div class="section-title">${t("Заявки на группы")} <span class="count">${ov.pending_groups.length}</span></div>
    ${ov.pending_groups.length ? `<div class="list">${ov.pending_groups.map((g) => `
      <div class="line">
        <span class="grow">${esc(g.name)}${g.kind === "delete" ? ` <span class="tag bad">${t("удаление")}</span>` : ""}
          <div class="sub">${esc(g.gym_name)} · ${esc(g.trainer)}</div></span>
        <button class="remove ok" data-group-ok="${g.gym_id}/${g.id}">${t("Подтвердить")}</button>
        <button class="remove" data-group-no="${g.gym_id}/${g.id}">${t("Отклонить")}</button>
      </div>`).join("")}</div>` : `<div class="list"><div class="line hint-line">${t("Заявок нет")}</div></div>`}

    <div class="section-title">${t("Управление")}</div>
    <div class="list">
      <button class="action" data-go="devGyms">${t("Все залы")}<span class="action-hint">${s.gyms}</span></button>
      <button class="action" data-go="devCreateGym">${t("Создать зал для владельца")}</button>
      <button class="action" data-go="devBroadcast">${t("Оповещение всем")}</button>
      <button class="action" data-go="devAudit">${t("Журнал всех залов")}</button>
      <button class="action" data-action="backup">${t("Резервная копия базы")}<span class="action-hint">${t("в чат с ботом")}</span></button>
      ${state.me.gym ? "" : `<button class="action" data-action="new-gym">${t("Создать свой зал")}</button>`}
    </div>
  `;
  bindBack();
  app.querySelectorAll("[data-go]").forEach((el) => { el.onclick = () => go(el.dataset.go); });
  const decide = (attr, path, okText, confirmText) => app.querySelectorAll(`[${attr}]`).forEach((el) => {
    el.onclick = async () => {
      if (confirmText && !await confirmDialog(confirmText)) return;
      el.disabled = true;
      try {
        await api("POST", path(el.getAttribute(attr)));
        haptic("success");
        toast(okText);
        await render();
      } catch (e) { el.disabled = false; showError(e); }
    };
  });
  decide("data-staff-ok", (v) => `/api/dev/gyms/${v.split("/")[0]}/staff/${v.split("/")[1]}/approve`, t("Доступ открыт"));
  decide("data-staff-no", (v) => `/api/dev/gyms/${v.split("/")[0]}/staff/${v.split("/")[1]}/reject`, t("Заявка отклонена"),
    t("Отклонить заявку? Человек не получит доступ."));
  decide("data-group-ok", (v) => `/api/dev/gyms/${v.split("/")[0]}/groups/${v.split("/")[1]}/approve`, t("Подтверждено"));
  decide("data-group-no", (v) => `/api/dev/gyms/${v.split("/")[0]}/groups/${v.split("/")[1]}/reject`, t("Отклонено"));
  const backupBtn = app.querySelector("[data-action=backup]");
  backupBtn.onclick = async () => {
    backupBtn.disabled = true;
    try { await api("POST", "/api/dev/backup"); haptic("success"); toast(t("Копия отправлена в чат с ботом")); }
    catch (e) { showError(e); }
    backupBtn.disabled = false;
  };
  const newGym = app.querySelector("[data-action=new-gym]");
  if (newGym) newGym.onclick = () => go("onboarding");
}

async function renderDevGyms() {
  const gyms = await api("GET", "/api/dev/gyms");
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Все залы")}</h1>
    <div class="meta">${t("Нажмите на зал: сотрудники, группы, журнал, отключение и удаление")}</div>
    <input class="search" type="search" placeholder="${t("Поиск")}" style="margin-bottom:12px">
    <div id="gym-rows"></div>
  `;
  bindBack();
  const draw = (q) => {
    const list = gyms.filter((g) => !q || (g.name + " " + g.owners).toLowerCase().includes(q));
    document.getElementById("gym-rows").innerHTML = list.length ? `<div class="list">${list.map((g) => `
      <button class="row" data-gym="${g.id}">
        <span class="row-main">
          <span class="row-name">${esc(g.name)}${g.blocked ? ` <span class="tag bad">${t("отключён")}</span>` : ""}</span>
          <span class="row-sub">${g.owners ? esc(g.owners) : t("нет владельца")}</span>
          <span class="row-group">${people(g.athletes)} · ${t("сотрудников: {n}", { n: g.staff })} · ${t("групп: {n}", { n: g.groups })} · ${esc(g.created)}</span>
        </span>
      </button>`).join("")}</div>` : `<div class="empty">${t("Никого не найдено")}</div>`;
    app.querySelectorAll("[data-gym]").forEach((el) => { el.onclick = () => go("devGym", { id: Number(el.dataset.gym) }); });
  };
  const search = app.querySelector(".search");
  search.oninput = () => draw(search.value.trim().toLowerCase());
  draw("");
}

async function renderDevGym(id) {
  const g = await api("GET", `/api/dev/gyms/${id}`);
  const staff = g.staff;
  app.innerHTML = `
    ${backLink()}
    <h1>${esc(g.name)}${g.blocked ? ` <span class="tag bad">${t("отключён")}</span>` : ""}</h1>
    <div class="meta">${people(g.athletes)} · ${t("групп: {n}", { n: g.groups.length })}</div>
    <div class="list">
      <button class="action" data-action="open">${t("Открыть зал и работать в нём")}</button>
      <button class="action" data-action="add-staff">${t("Добавить сотрудника")}</button>
      <button class="action" data-action="audit">${t("Журнал зала")}</button>
      <button class="action" data-action="block">${g.blocked ? t("Включить зал") : t("Отключить зал")}</button>
    </div>
    <div class="section-title">${t("Сотрудники")} <span class="count">${staff.length}</span></div>
    ${staff.length ? staffRows(staff, g.groups) : `<div class="list"><div class="line hint-line">${t("Никого")}</div></div>`}
    <div class="section-title">${t("Группы")} <span class="count">${g.groups.length}</span></div>
    ${g.groups.length ? `<div class="list">${g.groups.map((x) => `
      <div class="line"><span class="grow">${esc(x.name)}<div class="sub">${people(x.athletes)} · ${reminderLine(x.reminder_time, x.reminder_days)}</div></span></div>`).join("")}</div>`
      : `<div class="list"><div class="line hint-line">${t("Групп пока нет")}</div></div>`}
    <div class="section-title">${t("Последние действия")}</div>
    ${auditHtml(g.audit, false)}
    <div class="list danger-zone">
      <button class="action danger" data-action="delete">${t("Удалить зал и все данные")}</button>
    </div>
  `;
  bindBack();
  app.querySelectorAll("[data-user]").forEach((el) => {
    const m = staff.find((x) => x.user_id === Number(el.dataset.user));
    el.onclick = () => go("devStaff", { gymId: id, member: m, groups: g.groups });
  });
  const on = (key, fn) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = fn; };
  on("open", async () => {
    try { await api("POST", `/api/dev/gyms/${id}/open`); await openGym(); toast(t("Открыт зал «{name}»", { name: g.name })); }
    catch (e) { showError(e); }
  });
  on("add-staff", () => go("devStaffAdd", { gymId: id, groups: g.groups }));
  on("audit", () => go("devAudit", { gymId: id, name: g.name }));
  on("delete", () => go("devDeleteGym", { gymId: id, name: g.name }));
  on("block", async () => {
    const text = g.blocked ? t("Включить зал «{name}»?", { name: g.name })
      : t("Отключить зал «{name}»? Сотрудники не смогут открыть приложение, напоминания остановятся. Данные сохранятся.", { name: g.name });
    if (!await confirmDialog(text)) return;
    try { await api("POST", `/api/dev/gyms/${id}/block`, { blocked: !g.blocked }); haptic("success"); await render(); }
    catch (e) { showError(e); }
  });
}

async function renderDevStaff(p) {
  const m = p.member;
  app.innerHTML = `
    ${backLink()}
    <h1>${esc(m.name)}</h1>
    <div class="meta">Telegram ID ${m.user_id}${m.status === "pending" ? " · " + t("ждёт подтверждения") : ""}</div>
    ${m.status === "pending" ? `<div class="list">
      <button class="action" data-action="approve">${t("Подтвердить доступ")}</button>
      <button class="action danger" data-action="reject">${t("Отклонить")}</button>
    </div>` : ""}
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Имя")}</span>
          <input name="name" maxlength="100" autocomplete="off" value="${esc(m.name)}"></label>
      </div>
      ${roleFields(["owner", "admin", "trainer"], m.role, m.group_ids, p.groups)}
      ${formTail}
    </form>
    <div class="list danger-zone">
      <button class="action danger" data-action="remove">${t("Удалить из зала")}</button>
    </div>
  `;
  bindBack();
  const st = bindRoleFields(m.role, m.group_ids);
  const base = `/api/dev/gyms/${p.gymId}/staff/${m.user_id}`;
  bindForm(app.querySelector("form"), t("Сохранить"), async () => {
    const form = app.querySelector("form");
    await api("PUT", base, { role: st.role, group_ids: [...st.groups], name: form.name.value });
    haptic("success");
    back();
    toast(t("Сохранено"));
  });
  const on = (key, fn) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = fn; };
  on("approve", async () => {
    try { await api("POST", `${base}/approve`); haptic("success"); back(); toast(t("Доступ открыт")); }
    catch (e) { showError(e); }
  });
  on("reject", async () => {
    if (!await confirmDialog(t("Отклонить заявку? Человек не получит доступ."))) return;
    try { await api("POST", `${base}/reject`); haptic("success"); back(); toast(t("Заявка отклонена")); }
    catch (e) { showError(e); }
  });
  on("remove", async () => {
    if (!await confirmDialog(t("Удалить «{name}» из зала? Он потеряет доступ.", { name: m.name }))) return;
    try { await api("DELETE", base); haptic("success"); back(); toast(t("Сотрудник удалён")); }
    catch (e) { showError(e); }
  });
}

async function renderDevStaffAdd(p) {
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Добавить сотрудника")}</h1>
    <div class="meta">${t("Доступ откроется сразу — без подтверждения.")}</div>
    ${staffAddFormHtml(["trainer", "admin", "owner"], p.groups)}
  `;
  bindBack();
  const form = app.querySelector("form");
  form.user_id.focus();
  const st = bindRoleFields("trainer", []);
  bindForm(form, t("Добавить"), async () => {
    await api("POST", `/api/dev/gyms/${p.gymId}/staff`, {
      user_id: form.user_id.value.trim(), name: form.name.value, role: st.role, group_ids: [...st.groups],
    });
    haptic("success");
    back();
    toast(t("Сотрудник добавлен"));
  });
}

async function renderDevCreateGym() {
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Новый зал")}</h1>
    <div class="meta">${t("Зал сразу появится у владельца — бот пришлёт ему сообщение.")}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Название зала")}</span>
          <input name="name" maxlength="80" autocomplete="off" required></label>
        <label class="field"><span>${t("Telegram ID владельца")}</span>
          <input name="owner_id" inputmode="numeric" autocomplete="off" placeholder="${t("Например, 123456789")}" required></label>
        <label class="field"><span>${t("Имя владельца")}</span>
          <input name="owner_name" maxlength="100" autocomplete="off" required></label>
      </div>
      ${formTail}
    </form>
  `;
  bindBack();
  const form = app.querySelector("form");
  form.name.focus();
  bindForm(form, t("Создать зал"), async () => {
    const res = await api("POST", "/api/dev/gyms", {
      name: form.name.value, owner_id: form.owner_id.value.trim(), owner_name: form.owner_name.value,
    });
    haptic("success");
    replaceWith("devGym", { id: res.id });
    toast(t("Зал создан"));
  });
}

async function renderDevDeleteGym(p) {
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Удалить зал")}</h1>
    <div class="meta">${t("Будут удалены все спортсмены, оплаты, группы, сотрудники и журнал зала «{name}». Восстановить их будет нельзя.", { name: esc(p.name) })}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Введите название зала")}</span>
          <input name="confirm" autocomplete="off" placeholder="${esc(p.name)}" required></label>
      </div>
      ${formTail}
    </form>
  `;
  bindBack();
  const form = app.querySelector("form");
  bindForm(form, t("Удалить навсегда"), async () => {
    if (!await confirmDialog(t("Точно удалить «{name}» со всеми данными?", { name: p.name }))) return;
    await api("DELETE", `/api/dev/gyms/${p.gymId}`, { confirm: form.confirm.value });
    haptic("success");
    state.me = await api("GET", "/api/me");
    state.list = null;
    state.stack = state.stack.filter((s) => !(s.view === "devGym" && s.params.id === p.gymId) && s.view !== "devDeleteGym");
    await render();
    toast(t("Зал удалён"));
  });
}

async function renderDevBroadcast() {
  const targets = [["owner", t("Владельцам")], ["trainer", t("Тренерам")], ["admin", t("Администраторам")], ["clients", t("Спортсменам и родителям (подписчикам)")]];
  const chosen = new Set(["owner", "trainer", "admin"]);
  app.innerHTML = `
    ${backLink()}
    <h1>${t("Оповещение всем")}</h1>
    <div class="meta">${t("Сообщение придёт в Telegram от бота. Отправка займёт немного времени — итог придёт вам в чат.")}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>${t("Текст")}</span>
          <textarea name="text" maxlength="3500" required placeholder="${t("Например: завтра с 02:00 до 03:00 технические работы")}"></textarea></label>
      </div>
      <div class="section-title">${t("Кому")}</div>
      <div class="list">${targets.map(([key, label]) => `
        <button type="button" class="choice multi ${chosen.has(key) ? "active" : ""}" data-target="${key}">
          <span class="grow">${label}</span>
        </button>`).join("")}
      </div>
      ${formTail}
    </form>
  `;
  bindBack();
  app.querySelectorAll("[data-target]").forEach((el) => {
    el.onclick = () => {
      const k = el.dataset.target;
      if (chosen.has(k)) chosen.delete(k); else chosen.add(k);
      el.classList.toggle("active", chosen.has(k));
      haptic("selection");
    };
  });
  const form = app.querySelector("form");
  form.text.focus();
  bindForm(form, t("Отправить"), async () => {
    const text = form.text.value.trim();
    if (!text) throw new Error(t("Введите текст оповещения"));
    if (!await confirmDialog(t("Отправить оповещение выбранным получателям?"))) return;
    const res = await api("POST", "/api/dev/broadcast", {
      text, roles: [...chosen].filter((k) => k !== "clients"), clients: chosen.has("clients"),
    });
    haptic("success");
    back();
    toast(t("Отправляется: {n} получателей", { n: res.recipients }));
  });
}

async function renderDevAudit(p) {
  const rows = await api("GET", `/api/dev/audit${p.gymId ? `?gym_id=${p.gymId}` : ""}`);
  app.innerHTML = `
    ${backLink()}
    <h1>${p.gymId ? t("Журнал зала") : t("Журнал всех залов")}</h1>
    <div class="meta">${p.gymId ? esc(p.name) : t("Последние 300 действий во всех залах")}</div>
    ${auditHtml(rows, !p.gymId)}
  `;
  bindBack();
}

// ---------- запуск ----------
(async function init() {
  if (!tg || !tg.initData) {
    app.innerHTML = `<div class="empty">${t("Откройте это приложение через кнопку в Telegram-боте.")}</div>`;
    return;
  }
  if (inTelegramClient) {
    document.documentElement.classList.add("tg");
    tg.ready();
    tg.expand();
    tg.BackButton.onClick(back);
    tg.MainButton.onClick(onMainClick);
  } else {
    mainBtnEl.onclick = onMainClick;
  }
  try {
    state.me = await api("GET", "/api/me");
  } catch (e) {
    if (e instanceof AuthError) return showError(e);
    app.innerHTML = `<div class="empty">${t("Не удалось загрузить данные. Проверьте интернет и откройте приложение заново.")}</div>`;
    return;
  }
  lang = state.me.lang || lang;
  document.documentElement.lang = lang;
  const first = state.me.gym ? "list" : state.me.developer ? "dev" : "onboarding";
  state.stack = [{ view: first, params: {} }];
  render();
})();
