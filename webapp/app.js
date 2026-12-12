"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const inTelegramClient = tg && tg.platform && tg.platform !== "unknown";
const app = document.getElementById("app");

const STATUS = {
  overdue: { label: "Должники", order: 0 },
  used:    { label: "Нет занятий", order: 1 },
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
const fromUtc = (ms) => { const t = new Date(ms); return `${t.getUTCFullYear()}-${pad(t.getUTCMonth() + 1)}-${pad(t.getUTCDate())}`; };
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
const days = (n) => `${n} ${plural(n, "день", "дня", "дней")}`;
const people = (n) => `${n} ${plural(n, "спортсмен", "спортсмена", "спортсменов")}`;

function age(birthIso, todayIso) {
  if (!birthIso) return null;
  const [by, bm, bd] = birthIso.split("-").map(Number);
  const [ty, tm, td] = todayIso.split("-").map(Number);
  return ty - by - (tm < bm || (tm === bm && td < bd) ? 1 : 0);
}

const visits = (n) => `${n} ${plural(n, "занятие", "занятия", "занятий")}`;

function statusText(a) {
  const left = a.visits_left != null ? ` · осталось ${visits(a.visits_left)}` : "";
  switch (a.status) {
    case "overdue": return `Просрочено на ${days(-a.days_left)}`;
    case "used": return "Занятия закончились";
    case "soon":
      if (a.days_left > 5) return `Оплачено до ${fmtDate(a.paid_until)}${left}`;  // мало занятий
      return (a.days_left === 0 ? "Сегодня последний день" : `Осталось ${days(a.days_left)}`) + left;
    case "ok": return `Оплачено до ${fmtDate(a.paid_until)}${left}`;
    case "frozen": return a.freeze.end ? `Заморожен до ${fmtDate(a.freeze.end)}` : `Заморожен с ${fmtDate(a.freeze.start)}`;
    default: return "Нет оплат";
  }
}

function freezeRange(f) {
  return `${fmtDate(f.start)} — ${f.end ? fmtDate(f.end) : "без даты"}`;
}

function todayIso() {
  return state.list ? state.list.today : new Date().toISOString().slice(0, 10);
}

function groups() {
  return state.list ? state.list.groups : [];
}

function tariffs(kind) {
  const all = state.list ? state.list.tariffs : [];
  return kind ? all.filter((t) => t.kind === kind) : all;
}

function tariffLabel(t) {
  const parts = t.kind === "single" ? [] : [t.visits ? visits(t.visits) : "без ограничений"];
  if (t.price != null) parts.push(fmtMoney(t.price));
  return parts.length ? `${t.name} · ${parts.join(", ")}` : t.name;
}

function tariffOptions(kind, selected, emptyLabel = "Без тарифа") {
  return `<option value="">${emptyLabel}</option>` + tariffs(kind).map((t) =>
    `<option value="${t.id}" ${t.id === selected ? "selected" : ""}>${esc(tariffLabel(t))}</option>`).join("");
}

// Отправить ссылку через «Поделиться» Telegram
function shareLink(link, text) {
  const url = `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(text)}`;
  if (inTelegramClient && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, "_blank");
}

// ---------- роли ----------
const ROLE_NAMES = { owner: "Владелец", admin: "Администратор", trainer: "Тренер" };
const ROLE_HINTS = {
  owner: "Всё, включая доход, настройки зала, сотрудников и журнал.",
  admin: "Спортсмены, оплаты, заморозки и группы. Не видит доход и настройки.",
  trainer: "Только спортсмены своих групп: отмечает оплаты и заморозки, добавляет новых в свои группы.",
};
const role = () => state.me.gym.role;
const isOwner = () => role() === "owner";
const canManage = () => role() === "owner" || role() === "admin";

function groupNames(ids) {
  const names = ids.map((id) => groups().find((g) => g.id === id)?.name).filter(Boolean);
  return names.length ? names.join(", ") : "группы не выбраны";
}

function groupOptions(selected) {
  // Тренер записывает спортсменов только в свои группы
  return (role() === "trainer" ? "" : `<option value="">Без группы</option>`) + groups().map((g) =>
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
class AuthError extends Error {}

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: {
      "Authorization": `tma ${tg.initData}`,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* пустой ответ */ }
  if (res.status === 401 || res.status === 403) throw new AuthError(data?.error || "Нет доступа");
  if (!res.ok) throw new Error(data?.error || `Ошибка ${res.status}`);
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
  // В Telegram есть системная кнопка «Назад», в браузере рисуем свою
  return inTelegramClient ? "" : `<button class="back" data-action="back">‹ Назад</button>`;
}

function bindBack() {
  const el = app.querySelector("[data-action=back]");
  if (el) el.onclick = back;
}

const VIEWS = {
  onboarding: () => renderOnboarding(),
  settings: () => renderSettings(),
  plan: () => renderPlan(),
  deleteGym: () => renderDeleteGym(),
  attendance: () => renderAttendance(),
  singleForm: (p) => renderSingleForm(p.id),
  clients: (p) => renderClients(p.id),
  tariffs: () => renderTariffs(),
  tariffForm: () => renderTariffForm(),
  staff: () => renderStaff(),
  staffForm: () => renderStaffForm(),
  inviteForm: () => renderInviteForm(),
  inviteLink: () => renderInviteLink(),
  audit: () => renderAudit(),
  list: () => renderList(),
  detail: (p) => renderDetail(p.id),
  athleteForm: (p) => renderAthleteForm(p.id),
  payForm: (p) => renderPayForm(p.id),
  freezeForm: (p) => renderFreezeForm(p.id),
  groups: () => renderGroups(),
  groupForm: (p) => renderGroupForm(p.id),
};

async function render() {
  updateBackButton();
  setMain(null);
  const { view, params } = state.stack[state.stack.length - 1];
  try {
    if (!state.list && state.me.gym) await loadList();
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
    app.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    setMain(null);
    if (inTelegramClient) tg.BackButton.hide();
    return;
  }
  console.error(e);
  toast(e.message || "Ошибка сети");
  haptic("error");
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
    ["all", "Все", all.length],
    ...groups().map((g) => [g.id, g.name, g.athletes]),
    ...(ungrouped ? [["none", "Без группы", ungrouped]] : []),
  ] : [];

  app.innerHTML = `
    <header class="page-head">
      <div class="head-row">
        <h1>${esc(state.me.gym.name)}</h1>
        <span class="head-links">
          <button class="link" data-action="attendance">Посещения</button>
          <button class="link" data-action="settings">Настройки</button>
        </span>
      </div>
      <div class="meta" id="subtitle"></div>
    </header>
    <div class="group-tabs">
      ${tabs.map(([key, label, n]) => `
        <button class="group-tab ${String(state.group) === String(key) ? "active" : ""}" data-group="${key}">
          ${esc(label)} <span>${n}</span></button>`).join("")}
      ${canManage() ? `<button class="group-tab edit" data-action="groups">${hasGroups ? "Изменить группы" : "+ Добавить группу"}</button>` : ""}
    </div>
    <div class="toolbar">
      <div class="search-row">
        <input class="search" type="search" placeholder="Поиск" value="${esc(state.search)}" enterkeyhint="search">
        <label class="picker sort"><select data-pick="sort" aria-label="Сортировка">${SORTS
          .filter(([key]) => key !== "group" || (hasGroups && state.group === "all")).map(([key, label]) =>
          `<option value="${key}" ${state.sort === key ? "selected" : ""}>${label}</option>`).join("")}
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
  app.querySelector("[data-action=attendance]").onclick = () => go("attendance", { day: todayIso() });
  const search = app.querySelector(".search");
  // Перерисовываем только список, чтобы поле поиска не теряло фокус
  search.oninput = () => { state.search = search.value; drawRows(); };

  const active = app.querySelector(".group-tab.active");
  if (active) active.scrollIntoView({ inline: "center", block: "nearest" });
  setMain("Добавить спортсмена", () => go("athleteForm"));
  drawSummary();
  drawRows();
  window.scrollTo(0, state.listScroll);
}

function drawSummary() {
  const list = athletesInGroup();
  const income = state.list.month_income;
  const month = MONTHS_IN[Number(todayIso().slice(5, 7)) - 1];
  document.getElementById("subtitle").textContent =
    people(list.length) + (income ? ` · в ${month} получено ${fmtMoney(income)}` : "");

  const count = (key) => key === "all" ? list.length : list.filter((a) => a.status === key).length;
  const keys = ["all", "overdue", "used", "soon", "ok", "frozen", "none"]
    .filter((key) => key === "all" || key === state.filter || count(key) > 0);
  const el = document.getElementById("filters");
  el.innerHTML = keys.map((key) => `
    <button class="filter ${key} ${state.filter === key ? "active" : ""}" data-filter="${key}">
      ${key === "all" ? "Все" : STATUS[key].label} <b>${count(key)}</b>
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
          <span class="row-name">${esc(a.full_name)}${state.list.present.includes(a.id) ? ` <span class="here" title="Был сегодня">✓</span>` : ""}</span>
          <span class="row-sub st-${a.status}">${statusText(a)}</span>
          ${showGroup ? `<span class="row-group">${a.group_name ? esc(a.group_name) : "Без группы"}</span>` : ""}
        </span>
      </button>`;
}

// Разбивает список на блоки по группам: группы по алфавиту, «Без группы» в конце
function splitByGroup(list) {
  const blocks = new Map();
  for (const a of list) {
    const key = a.group_id ?? "none";
    if (!blocks.has(key)) blocks.set(key, { name: a.group_name || "Без группы", items: [] });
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
      ? "Никого не найдено"
      : "Пока никого нет. Добавьте первого спортсмена. Группы (например, по времени тренировок) создаются в настройках."}</div>`;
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
    a.group_name ? esc(a.group_name) : "Без группы",
    a.birth_date ? `${years} ${plural(years, "год", "года", "лет")}, ${fmtDate(a.birth_date)}` : null,
  ].filter(Boolean).join(" · ");
  const frozen = a.status === "frozen";
  const upcoming = a.freeze && !a.freeze.active ? a.freeze : null;

  const info = [
    ["Статус", `<span class="st-${a.status}">${statusText(a)}</span>`],
    // Дата уже есть в статусе, если он «Оплачено до …»
    a.paid_until && a.status !== "ok" && !(a.status === "soon" && a.days_left > 5) ? ["Оплачено до", fmtDate(a.paid_until) + (frozen && !a.freeze.end
      ? `<div class="sub">сдвигается, пока заморожен</div>` : "")] : null,
    a.freeze ? [frozen ? "Заморозка" : "Заморозка с", frozen
      ? `${freezeRange(a.freeze)}<div class="sub">${days(a.freeze.days)} ${a.freeze.end ? "" : "на сегодня"}</div>`
      : freezeRange(a.freeze)] : null,
    a.visit_limit != null && a.last_payment ? ["Занятия", `${a.visits_used} из ${a.visit_limit}`] : null,
    a.membership?.tariff ? ["Тариф", esc(a.membership.tariff)] : null,
    a.last_amount != null ? ["Сумма", fmtMoney(a.last_amount)] : null,
    ["Напоминания", a.subscribers.length
      ? `${a.subscribers.length === 1 ? "1 человек" : a.subscribers.length + " чел."} в Telegram` : "не подключены"],
  ].filter(Boolean);
  const visitedToday = a.visits[0] === todayIso();

  const actions = [
    ["visit", visitedToday ? "Был сегодня ✓ — снять отметку" : "Отметить посещение сегодня"],
    ["single", "Разовое занятие"],
    ["pay-other", tariffs("month").length ? "Другой тариф или период" : "Оплата за другой период"],
    (a.status === "ok" || a.status === "soon") ? (upcoming ? ["cancel-freeze", "Отменить заморозку"] : ["freeze", "Заморозить абонемент"]) : null,
    ["clients", "Напоминания спортсмену / родителям"],
    ["edit", "Изменить данные"],
  ].filter(Boolean);

  app.innerHTML = `
    ${backLink()}
    <h1>${esc(a.full_name)}</h1>
    <div class="meta">${meta}</div>

    <div class="list info">${info.map(([k, v]) => `
      <div class="info-row"><span class="key">${k}</span><span class="val">${v}</span></div>`).join("")}
    </div>

    <div class="list">${actions.map(([key, label]) => `
      <button class="action" data-action="${key}">${label}</button>`).join("")}
    </div>

    ${a.freezes.length ? `
    <div class="section-title">Заморозки в этом месяце</div>
    <div class="list">${a.freezes.map((f) => `
      <div class="line">
        <span class="grow">${freezeRange(f)}<div class="sub">${days(f.days)}</div></span>
        <button class="remove" data-freeze="${f.id}" aria-label="Удалить заморозку">Удалить</button>
      </div>`).join("")}</div>` : ""}

    ${a.visits.length ? `
    <div class="section-title">Посещения <span class="count">${a.visits.length}${a.visits.length >= 30 ? "+" : ""}</span></div>
    <div class="visit-days">${a.visits.map((d) => `<span>${fmtDate(d).slice(0, 5)}</span>`).join("")}</div>` : ""}

    <div class="section-title">История оплат</div>
    ${a.payments.length ? `<div class="list">${a.payments.map((p) => {
      const sub = [p.kind === "month" && p.paid_on !== p.period_start ? `внесено ${fmtDate(p.paid_on)}` : null,
        p.tariff ? esc(p.tariff) : (p.kind === "month" && p.visits ? visits(p.visits) : null)].filter(Boolean);
      return `
      <div class="line">
        <span class="grow">
          ${p.kind === "single" ? `Разовое занятие ${fmtDate(p.paid_on)}` : `${fmtDate(p.period_start)} — ${fmtDate(p.period_end)}`}
          ${sub.length ? `<div class="sub">${sub.join(" · ")}</div>` : ""}
        </span>
        ${p.amount != null ? `<span class="amount">${fmtMoney(p.amount)}</span>` : ""}
        <button class="remove" data-payment="${p.id}" data-period="${p.kind === "single" ? p.paid_on : p.period_start}" aria-label="Удалить оплату">✕</button>
      </div>`; }).join("")}</div>`
      : `<div class="list"><div class="line hint-line">Оплат пока нет</div></div>`}

    ${canManage() ? `<div class="list danger-zone">
      <button class="action danger" data-action="delete">Удалить спортсмена</button>
    </div>` : ""}
  `;

  bindBack();
  if (frozen) {
    setMain("Разморозить", () => runMain(async () => {
      try {
        await api("POST", `/api/freezes/${a.freeze.id}/stop`);
        haptic("success");
        await refresh();
        toast("Абонемент разморожен");
      } catch (e) { showError(e); }
    }));
  } else {
    setMain(`Оплатил · до ${fmtDate(a.renew_until)}`, () => runMain(async () => {
      try {
        const res = await api("POST", `/api/athletes/${id}/renew`, {});
        haptic("success");
        await refresh();
        toast(`Оплачено до ${fmtDate(res.paid_until)}`, {
          label: "Отменить",
          run: async () => {
            try { await api("DELETE", `/api/payments/${res.id}`); await refresh(); toast("Отменено"); }
            catch (e) { showError(e); }
          },
        });
      } catch (e) { showError(e); }
    }));
  }

  const on = (key, fn) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = fn; };
  on("pay-other", () => go("payForm", {
    id, name: a.full_name, nextStart: a.next_period_start, lastAmount: a.last_amount,
    tariffId: a.membership?.tariff_id ?? null,
  }));
  on("single", () => go("singleForm", { id, name: a.full_name }));
  on("clients", () => go("clients", { id }));
  on("visit", async () => {
    try {
      await api("PUT", "/api/attendance", { athlete_id: id, present: !visitedToday });
      haptic("selection");
      await refresh();
    } catch (e) { showError(e); }
  });
  on("freeze", () => go("freezeForm", { id }));
  on("cancel-freeze", async () => {
    if (!await confirmDialog(`Отменить заморозку ${freezeRange(upcoming)}?`)) return;
    try { await api("DELETE", `/api/freezes/${upcoming.id}`); haptic("success"); await refresh(); }
    catch (e) { showError(e); }
  });
  on("edit", () => go("athleteForm", { id }));
  on("delete", async () => {
    if (!await confirmDialog(`Удалить «${a.full_name}» вместе с историей оплат? Это нельзя отменить.`)) return;
    try {
      await api("DELETE", `/api/athletes/${id}`);
      haptic("success");
      state.list = null;
      state.stack = [{ view: "list", params: {} }];
      await render();
      toast("Спортсмен удалён");
    } catch (e) { showError(e); }
  });
  app.querySelectorAll("[data-payment]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog(`Удалить оплату за период с ${fmtDate(el.dataset.period)}?`)) return;
      try {
        await api("DELETE", `/api/payments/${el.dataset.payment}`);
        haptic("success");
        await refresh();
      } catch (e) { showError(e); }
    };
  });
  app.querySelectorAll("[data-freeze]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog("Удалить заморозку? Дни заморозки перестанут продлевать абонемент.")) return;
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

// ---------- экран: добавить / изменить спортсмена ----------
async function renderAthleteForm(id) {
  const editing = id != null;
  const a = editing ? await api("GET", `/api/athletes/${id}`) : null;
  const today = todayIso();
  const defaultGroup = editing ? a.group_id : (typeof state.group === "number" ? state.group : null);
  if (!editing) {
    state.me = await api("GET", "/api/me");  // актуальное число спортсменов для лимита
    const plan = state.me.gym.plan;
    if (!plan.can_add) {
      app.innerHTML = `
        ${backLink()}
        <h1>Новый спортсмен</h1>
        <div class="meta">Бесплатно можно вести до ${plan.limit} спортсменов — в зале уже ${plan.athletes}.</div>
        <div class="hint">${isOwner()
          ? `Подписка снимает ограничение: ${plan.price_stars} ⭐ за ${plan.days} дней. Все данные сохраняются.`
          : "Попросите владельца зала оформить подписку (Настройки → Подписка)."}</div>`;
      bindBack();
      if (isOwner()) setMain("Оформить подписку", () => replaceWith("plan"));
      return;
    }
  }

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? "Изменить данные" : "Новый спортсмен"}</h1>
    <form novalidate>
      <div class="form">
        <label class="field"><span>ФИО</span>
          <input name="full_name" maxlength="100" autocomplete="off" required value="${esc(a?.full_name)}"></label>
        <label class="field"><span>Дата рождения</span>
          <input name="birth_date" type="date" min="1920-01-01" max="${today}" value="${esc(a?.birth_date)}"></label>
        <label class="field"><span>Группа</span>
          <select name="group_id">${groupOptions(defaultGroup)}</select></label>
      </div>
      ${editing ? "" : `
      <div class="form">
        <label class="field"><span>Первая оплата</span>
          <input name="paid_on" type="date" min="2000-01-01" max="${today}" value="${today}"></label>
        ${tariffs("month").length ? `<label class="field"><span>Тариф</span>
          <select name="tariff_id">${tariffOptions("month", tariffs("month")[0].id)}</select></label>` : ""}
        <label class="field"><span>Сумма</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="Не указана"></label>
      </div>
      <div class="hint">Если спортсмен ещё не платил, очистите дату.</div>`}
      ${formTail}
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  if (!editing) form.full_name.focus();
  if (form.tariff_id) bindTariffAmount(form, "month");
  bindForm(form, editing ? "Сохранить" : "Добавить", async () => {
    const body = {
      full_name: form.full_name.value,
      birth_date: form.birth_date.value || null,
      group_id: form.group_id.value ? Number(form.group_id.value) : null,
    };
    if (!editing) {
      body.paid_on = form.paid_on.value || null;
      body.amount = form.amount.value || null;
      body.tariff_id = form.tariff_id?.value ? Number(form.tariff_id.value) : null;
    }
    if (editing) {
      await api("PUT", `/api/athletes/${id}`, body);
      state.list = null;
      back();
    } else {
      const res = await api("POST", "/api/athletes", body);
      state.list = null;
      replaceWith("detail", { id: res.id });
    }
    haptic("success");
  });
}

// ---------- экран: оплата с выбором периода ----------
async function renderPayForm(id) {
  const { name, nextStart, lastAmount, tariffId } = currentParams();
  const maxStart = addMonths(todayIso(), 12);

  app.innerHTML = `
    ${backLink()}
    <h1>Оплата</h1>
    <div class="meta">${esc(name)}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Месяц начинается с</span>
          <input name="period_start" type="date" min="2000-01-01" max="${maxStart}" value="${nextStart}" required></label>
        ${tariffs("month").length ? `<label class="field"><span>Тариф</span>
          <select name="tariff_id">${tariffOptions("month", tariffId)}</select></label>` : ""}
        <label class="field"><span>Сумма</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="Не указана" value="${lastAmount ?? ""}"></label>
      </div>
      <div class="hint" id="until"></div>
      ${formTail}
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  const until = document.getElementById("until");
  const updateUntil = () => {
    until.textContent = form.period_start.value
      ? `Будет оплачено до ${fmtDate(addMonths(form.period_start.value, 1))}. Меняйте дату, если спортсмен вернулся после перерыва.`
      : "";
  };
  form.period_start.oninput = updateUntil;
  updateUntil();
  if (form.tariff_id) bindTariffAmount(form, "month");

  bindForm(form, "Сохранить оплату", async () => {
    await api("POST", `/api/athletes/${id}/payments`, {
      period_start: form.period_start.value,
      amount: form.amount.value || null,
      tariff_id: form.tariff_id?.value ? Number(form.tariff_id.value) : null,
    });
    state.list = null;
    haptic("success");
    back();
    toast("Оплата сохранена");
  });
}

// Выбор тарифа подставляет его цену в поле «Сумма»
function bindTariffAmount(form, kind) {
  form.tariff_id.onchange = () => {
    const t = tariffs(kind).find((x) => x.id === Number(form.tariff_id.value));
    if (t && t.price != null) form.amount.value = t.price;
  };
  if (!form.amount.value) form.tariff_id.onchange();
}

// ---------- экран: разовое занятие ----------
async function renderSingleForm(id) {
  const { name } = currentParams();
  const singles = tariffs("single");
  app.innerHTML = `
    ${backLink()}
    <h1>Разовое занятие</h1>
    <div class="meta">${esc(name)} · сегодня</div>
    <form novalidate>
      <div class="form">
        ${singles.length ? `<label class="field"><span>Тариф</span>
          <select name="tariff_id">${tariffOptions("single", singles[0].id)}</select></label>` : ""}
        <label class="field"><span>Сумма</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="Не указана"></label>
      </div>
      <div class="hint">Оплата за одно занятие: абонемент не продлевается, посещение отмечается сегодня.</div>
      ${formTail}
    </form>
  `;
  bindBack();
  const form = app.querySelector("form");
  if (form.tariff_id) bindTariffAmount(form, "single");
  bindForm(form, "Оплатил занятие", async () => {
    await api("POST", `/api/athletes/${id}/single`, {
      amount: form.amount.value || null,
      tariff_id: form.tariff_id?.value ? Number(form.tariff_id.value) : null,
    });
    state.list = null;
    haptic("success");
    back();
    toast("Разовое занятие отмечено");
  });
}

// ---------- экран: посещения ----------
async function renderAttendance() {
  const params = currentParams();
  const today = todayIso();
  const day = params.day || today;
  const present = new Set(day === today
    ? state.list.present
    : (await api("GET", `/api/attendance?day=${day}`)).present);
  const list = athletesInGroup().slice().sort(byName);
  const groupLabel = state.group === "all" ? "все группы"
    : state.group === "none" ? "без группы" : groups().find((g) => g.id === state.group)?.name || "";
  const counter = () => list.filter((a) => present.has(a.id)).length;

  app.innerHTML = `
    ${backLink()}
    <h1>Посещения</h1>
    <div class="meta">${esc(groupLabel)} · отмечено <b id="present-count">${counter()}</b> из ${list.length}</div>
    <div class="form">
      <label class="field"><span>Дата</span>
        <input name="day" type="date" min="${addDays(today, -60)}" max="${today}" value="${day}"></label>
    </div>
    ${list.length ? `<div class="list">${list.map((a) => `
      <button type="button" class="choice multi ${present.has(a.id) ? "active" : ""}" data-id="${a.id}">
        <span class="grow">${esc(a.full_name)}
          <div class="sub st-${a.status}">${statusText(a)}</div></span>
      </button>`).join("")}</div>` : `<div class="empty">В этой группе никого нет</div>`}
    <div class="hint" style="margin-top:12px">Нажмите на спортсмена, чтобы отметить или снять отметку — сохраняется сразу. Группа берётся из вкладки на главном экране.</div>
  `;
  bindBack();
  app.querySelector("[name=day]").onchange = (ev) => {
    if (ev.target.value) { params.day = ev.target.value; render(); }
  };
  app.querySelectorAll("[data-id]").forEach((el) => {
    el.onclick = async () => {
      const id = Number(el.dataset.id);
      const on = !present.has(id);
      // Сразу меняем вид, при ошибке возвращаем
      const apply = (value) => {
        if (value) present.add(id); else present.delete(id);
        el.classList.toggle("active", value);
        document.getElementById("present-count").textContent = counter();
      };
      apply(on);
      haptic("selection");
      try {
        await api("PUT", "/api/attendance", { athlete_id: id, present: on, day });
        state.list = null;  // счётчики занятий в списке поменялись
        await loadList();
      } catch (e) {
        apply(!on);
        showError(e);
      }
    };
  });
}

// ---------- экран: напоминания спортсмену и родителям ----------
async function renderClients(id) {
  const a = await api("GET", `/api/athletes/${id}`);
  const params = currentParams();
  app.innerHTML = `
    ${backLink()}
    <h1>Напоминания</h1>
    <div class="meta">${esc(a.full_name)}</div>
    <div class="hint">Отправьте ссылку спортсмену или родителям. Они откроют её в Telegram и нажмут «Старт» — бот сам напомнит им за 3 дня до конца абонемента, в день окончания и когда закончатся занятия.</div>
    ${params.link ? `
    <div class="section-title">Ссылка · действует 30 дней</div>
    <div class="list"><div class="line link-box">${esc(params.link)}</div></div>
    <div class="list" style="margin-top:12px"><button class="action" data-action="copy">Скопировать ссылку</button></div>` : ""}
    <div class="section-title">Подписаны</div>
    ${a.subscribers.length ? `<div class="list">${a.subscribers.map((c) => `
      <div class="line">
        <span class="grow">${esc(c.name)}</span>
        <button class="remove" data-user="${c.user_id}">Отключить</button>
      </div>`).join("")}</div>` : `<div class="list"><div class="line hint-line">Пока никто</div></div>`}
  `;
  bindBack();
  const text = `Напоминания об оплате абонемента: ${a.full_name}, «${state.me.gym.name}». Откройте ссылку и нажмите «Старт»`;
  if (params.link) {
    app.querySelector("[data-action=copy]").onclick = async () => {
      try { await navigator.clipboard.writeText(params.link); toast("Ссылка скопирована"); }
      catch (_) { toast("Не удалось скопировать — выделите ссылку вручную"); }
    };
    setMain("Отправить в Telegram", () => shareLink(params.link, text));
  } else {
    setMain("Создать ссылку", () => runMain(async () => {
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
      if (!await confirmDialog("Отключить напоминания этому человеку?")) return;
      try {
        await api("DELETE", `/api/athletes/${id}/clients/${el.dataset.user}`);
        haptic("success");
        await render();
      } catch (e) { showError(e); }
    };
  });
}

// ---------- экран: тарифы ----------
async function renderTariffs() {
  const list = await api("GET", "/api/tariffs");
  if (state.list) state.list.tariffs = list;
  app.innerHTML = `
    ${backLink()}
    <h1>Тарифы</h1>
    <div class="meta">Подставляются при оплате вместе с ценой</div>
    ${list.length ? `<div class="list">${list.map((t) => `
      <button class="row" data-id="${t.id}">
        <span class="row-main">
          <span class="row-name">${esc(t.name)}</span>
          <span class="row-sub">${t.kind === "single" ? "Разовое занятие"
            : t.visits ? `Месяц, ${visits(t.visits)}` : "Месяц без ограничений"}${t.price != null ? ` · ${fmtMoney(t.price)}` : ""}</span>
        </span>
      </button>`).join("")}</div>`
      : `<div class="empty">Тарифов пока нет. Например: «8 занятий — 2500», «Безлимит — 3500», «Разовое — 500».</div>`}
  `;
  bindBack();
  app.querySelectorAll("[data-id]").forEach((el) => {
    el.onclick = () => go("tariffForm", { tariff: list.find((t) => t.id === Number(el.dataset.id)) });
  });
  setMain("Добавить тариф", () => go("tariffForm", {}));
}

async function renderTariffForm() {
  const t = currentParams().tariff;
  app.innerHTML = `
    ${backLink()}
    <h1>${t ? "Тариф" : "Новый тариф"}</h1>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Название</span>
          <input name="name" maxlength="60" autocomplete="off" required value="${esc(t?.name)}" placeholder="Например, 8 занятий"></label>
        <label class="field"><span>Вид</span>
          <select name="kind">
            <option value="month" ${t?.kind !== "single" ? "selected" : ""}>Абонемент на месяц</option>
            <option value="single" ${t?.kind === "single" ? "selected" : ""}>Разовое занятие</option>
          </select></label>
        <label class="field" id="visits-field"><span>Занятий</span>
          <input name="visits" type="number" min="1" max="100" inputmode="numeric" placeholder="Без ограничений" value="${t?.visits ?? ""}"></label>
        <label class="field"><span>Цена</span>
          <input name="price" type="text" inputmode="decimal" placeholder="Не указана" value="${t?.price ?? ""}"></label>
      </div>
      <div class="hint" id="kind-hint"></div>
      ${formTail}
    </form>
    ${t ? `<div class="list danger-zone"><button class="action danger" data-action="delete">Удалить тариф</button></div>` : ""}
  `;
  bindBack();
  const form = app.querySelector("form");
  const update = () => {
    const single = form.kind.value === "single";
    document.getElementById("visits-field").hidden = single;
    document.getElementById("kind-hint").textContent = single
      ? "Оплата за одно занятие, абонемент не продлевает."
      : "Абонемент на календарный месяц. Если указать число занятий, он закончится раньше — когда все занятия будут отмечены.";
  };
  form.kind.onchange = update;
  update();
  bindForm(form, "Сохранить", async () => {
    const body = {
      name: form.name.value, kind: form.kind.value,
      visits: form.visits.value || null, price: form.price.value || null,
    };
    await api(t ? "PUT" : "POST", t ? `/api/tariffs/${t.id}` : "/api/tariffs", body);
    state.list = null;
    haptic("success");
    back();
  });
  const del = app.querySelector("[data-action=delete]");
  if (del) del.onclick = async () => {
    if (!await confirmDialog(`Удалить тариф «${t.name}»? Старые оплаты сохранятся.`)) return;
    try { await api("DELETE", `/api/tariffs/${t.id}`); state.list = null; haptic("success"); back(); }
    catch (e) { showError(e); }
  };
}

// ---------- экран: заморозка ----------
async function renderFreezeForm(id) {
  const a = await api("GET", `/api/athletes/${id}`);
  const today = todayIso();
  const start = today < a.last_payment ? a.last_payment : today;
  const presets = [["7", "Неделя"], ["14", "2 недели"], ["month", "Месяц"], ["", "Без даты"]];

  app.innerHTML = `
    ${backLink()}
    <h1>Заморозка</h1>
    <div class="meta">${esc(a.full_name)} · оплачено до ${fmtDate(a.paid_until)}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Начало</span>
          <input name="start" type="date" min="${a.last_payment}" max="${a.paid_until}" value="${start}" required></label>
        <label class="field"><span>Вернётся</span>
          <input name="end" type="date" min="${addDays(start, 1)}" value="${addDays(start, 14)}"></label>
      </div>
      <div class="presets">${presets.map(([key, label]) =>
        `<button type="button" class="preset" data-preset="${key}">${label}</button>`).join("")}</div>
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
      hint.textContent = "Без даты: пока абонемент заморожен, срок оплаты сдвигается каждый день. Когда спортсмен вернётся, нажмите «Разморозить».";
      return;
    }
    const n = daysBetween(s, e);
    hint.textContent = n > 0
      ? `${days(n)} заморозки. Будет оплачено до ${fmtDate(addDays(a.paid_until, n))}.`
      : "Дата возвращения должна быть позже начала.";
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

  bindForm(form, "Заморозить", async () => {
    await api("POST", `/api/athletes/${id}/freezes`, { start: form.start.value, end: form.end.value || null });
    state.list = null;
    haptic("success");
    back();
    toast("Абонемент заморожен");
  });
}

// ---------- экран: создание зала ----------
async function renderOnboarding() {
  if (!state.me.can_create_gym) {
    app.innerHTML = `<div class="empty">Регистрация новых залов пока закрыта. Напишите владельцу бота.<br>
      Ваш Telegram ID: ${state.me.user.id}</div>`;
    return;
  }
  app.innerHTML = `
    <h1>Ваш зал</h1>
    <div class="meta">Создайте зал, чтобы вести учёт оплат. Группы и спортсменов добавите потом.</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Название зала</span>
          <input name="name" maxlength="80" autocomplete="off" placeholder="Например, Кунг-фу 5 мкр" required></label>
      </div>
      <div class="list" style="margin-top:12px">
        <button type="button" class="choice multi" data-action="consent">
          <span class="grow">Спортсмены (а за детей — родители) согласны, что их ФИО, даты рождения и оплаты хранятся в этом сервисе</span>
        </button>
      </div>
      <div class="hint">Подробнее — в <a href="#" data-action="privacy">политике конфиденциальности</a>.
        ${state.me.free_athletes > 0 ? `Бесплатно — до ${state.me.free_athletes} спортсменов.` : ""}</div>
      ${formTail}
    </form>
  `;
  const form = app.querySelector("form");
  form.name.focus();
  let consent = false;
  const consentBtn = app.querySelector("[data-action=consent]");
  consentBtn.onclick = () => { consent = !consent; consentBtn.classList.toggle("active", consent); };
  app.querySelector("[data-action=privacy]").onclick = (ev) => { ev.preventDefault(); openPrivacy(); };
  bindForm(form, "Создать зал", async () => {
    if (!consent) throw new Error("Отметьте согласие спортсменов на хранение данных");
    await api("POST", "/api/gyms", { name: form.name.value, accept_terms: true });
    state.me = await api("GET", "/api/me");
    state.list = null;
    state.stack = [{ view: "list", params: {} }];
    haptic("success");
    await render();
  });
}

function openPrivacy() {
  const url = `${location.origin}/privacy`;
  if (inTelegramClient && tg.openLink) tg.openLink(url); else window.open(url, "_blank");
}

function planHint(plan) {
  if (plan.kind === "paid") return `до ${fmtDate(plan.until)}`;
  if (plan.kind === "unlimited") return "без ограничений";
  return `бесплатно · ${plan.athletes} из ${plan.limit}`;
}

// ---------- экран: подписка ----------
async function renderPlan() {
  state.me = await api("GET", "/api/me");
  const plan = state.me.gym.plan;
  const status = plan.kind === "paid"
    ? `Оплачено до ${fmtDate(plan.until)} включительно. Спортсменов — без ограничений.`
    : plan.kind === "unlimited" ? "Ваш зал работает без ограничений."
    : `Бесплатный тариф: до ${plan.limit} спортсменов. Сейчас ${plan.athletes}.`;
  app.innerHTML = `
    ${backLink()}
    <h1>Подписка</h1>
    <div class="meta">${status}</div>
    ${plan.kind !== "unlimited" ? `
    <div class="list info">
      <div class="info-row"><span class="key">Бесплатно</span><span class="val">до ${plan.free_athletes} спортсменов</span></div>
      <div class="info-row"><span class="key">Подписка</span><span class="val">${plan.price_stars} ⭐ за ${plan.days} дней</span></div>
      <div class="info-row"><span class="key">Что даёт</span><span class="val">сколько угодно спортсменов</span></div>
    </div>
    <div class="hint">Оплата звёздами Telegram — прямо здесь, без карты в приложении. Звёзды покупаются в Telegram.
      Если подписка закончится, данные останутся: просто нельзя будет добавлять новых спортсменов сверх ${plan.free_athletes}.
      Вопросы по оплате — команда /paysupport у бота.</div>` : ""}
  `;
  bindBack();
  if (plan.kind === "unlimited") return;
  setMain(plan.kind === "paid" ? `Продлить на ${plan.days} дней · ${plan.price_stars} ⭐` : `Оплатить ${plan.days} дней · ${plan.price_stars} ⭐`,
    () => runMain(async () => {
      try {
        const { link } = await api("POST", "/api/plan/invoice");
        if (!(inTelegramClient && tg.openInvoice)) { window.open(link, "_blank"); return; }
        tg.openInvoice(link, async (status) => {
          if (status === "paid") {
            haptic("success");
            toast("Оплачено, спасибо!");
            // Бот получает подтверждение оплаты чуть позже — обновляем через пару секунд
            setTimeout(() => { if (currentView() === "plan") render(); }, 2500);
          } else if (status === "failed") {
            toast("Оплата не прошла");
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
    <h1>Удалить зал</h1>
    <div class="meta">Будут удалены все спортсмены, оплаты, посещения, группы, сотрудники и журнал зала «${esc(name)}». Восстановить их будет нельзя.</div>
    <div class="hint">Сначала можно сохранить данные: Настройки → Выгрузить в Excel.</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Введите название зала</span>
          <input name="confirm" autocomplete="off" placeholder="${esc(name)}" required></label>
      </div>
      ${formTail}
    </form>
  `;
  bindBack();
  const form = app.querySelector("form");
  bindForm(form, "Удалить навсегда", async () => {
    if (!await confirmDialog(`Точно удалить «${name}» со всеми данными?`)) return;
    await api("DELETE", "/api/gym", { confirm: form.confirm.value });
    haptic("success");
    location.reload();
  });
}

// ---------- экран: настройки зала ----------
const WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

async function renderSettings() {
  const gym = state.me.gym;
  const owner = isOwner();
  const chosen = new Set(gym.reminder_days);
  const links = [
    canManage() ? ["groups", "Группы", groups().length] : null,
    canManage() ? ["tariffs", "Тарифы", tariffs().length || ""] : null,
    owner ? ["staff", "Сотрудники", ""] : null,
    owner ? ["audit", "Журнал действий", ""] : null,
    owner ? ["export", "Выгрузить в Excel", "в чат с ботом"] : null,
    owner && gym.plan.kind !== "unlimited" ? ["plan", "Подписка", planHint(gym.plan)] : null,
  ].filter(Boolean);

  app.innerHTML = `
    ${backLink()}
    <h1>Настройки</h1>
    <div class="meta">Вы: ${ROLE_NAMES[role()].toLowerCase()}${role() === "trainer"
      ? ` · ваши группы: ${esc(groupNames(gym.group_ids))}` : ""}</div>
    ${links.length ? `<div class="list">${links.map(([key, label, hint]) => `
      <button class="action" data-action="${key}">${label}<span class="action-hint">${hint}</span></button>`).join("")}
    </div>` : ""}
    ${owner ? `
    <div class="section-title">Зал</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Название</span>
          <input name="name" maxlength="80" autocomplete="off" required value="${esc(gym.name)}"></label>
        <label class="field"><span>Валюта</span>
          <input name="currency" maxlength="10" autocomplete="off" required value="${esc(gym.currency)}"></label>
      </div>
      <div class="section-title">Напоминания о должниках</div>
      <div class="form">
        <label class="field"><span>Время</span>
          <input name="reminder_time" type="time" required value="${gym.reminder_time}"></label>
        <div class="field"><span>Дни</span>
          <div class="days">${WEEKDAYS.map((d, i) =>
            `<button type="button" class="day ${chosen.has(i) ? "active" : ""}" data-day="${i}">${d}</button>`).join("")}
          </div>
        </div>
      </div>
      <div class="hint">В эти дни бот пришлёт список должников всем сотрудникам зала (тренерам — только по их группам). Не выбрано ни одного дня — напоминаний не будет.</div>
      <div class="list" style="margin-top:12px">
        <button type="button" class="choice multi ${gym.client_reminders ? "active" : ""}" data-action="client-reminders">
          <span class="grow">Напоминать спортсменам и родителям
            <div class="sub">Тем, кто подписался по ссылке из карточки спортсмена. Каждый день в это время.</div></span>
        </button>
      </div>
      ${formTail}
    </form>
    <div class="list danger-zone">
      <button class="action danger" data-action="delete-gym">Удалить зал и все данные</button>
    </div>` : `<div class="hint" style="margin-top:12px">${ROLE_HINTS[role()]} Настройки зала меняет владелец.</div>`}
    <div class="hint" style="margin-top:16px"><a href="#" data-action="privacy">Политика конфиденциальности</a></div>
  `;

  bindBack();
  const on = (key, view) => { const el = app.querySelector(`[data-action=${key}]`); if (el) el.onclick = () => go(view); };
  on("groups", "groups");
  on("staff", "staff");
  on("audit", "audit");
  on("tariffs", "tariffs");
  on("plan", "plan");
  on("delete-gym", "deleteGym");
  app.querySelector("[data-action=privacy]").onclick = (ev) => { ev.preventDefault(); openPrivacy(); };
  const exportBtn = app.querySelector("[data-action=export]");
  if (exportBtn) exportBtn.onclick = async () => {
    exportBtn.disabled = true;
    try {
      await api("POST", "/api/export");
      haptic("success");
      toast("Файл отправлен в чат с ботом");
    } catch (e) { showError(e); }
    exportBtn.disabled = false;
  };
  if (!owner) return;
  let clientReminders = gym.client_reminders;
  const cr = app.querySelector("[data-action=client-reminders]");
  cr.onclick = () => { clientReminders = !clientReminders; cr.classList.toggle("active", clientReminders); };
  app.querySelectorAll("[data-day]").forEach((el) => {
    el.onclick = () => {
      const d = Number(el.dataset.day);
      if (chosen.has(d)) chosen.delete(d); else chosen.add(d);
      el.classList.toggle("active", chosen.has(d));
    };
  });
  const form = app.querySelector("form");
  bindForm(form, "Сохранить", async () => {
    await api("PUT", "/api/gym", {
      name: form.name.value,
      currency: form.currency.value,
      reminder_time: form.reminder_time.value,
      reminder_days: [...chosen],
      client_reminders: clientReminders,
    });
    state.me = await api("GET", "/api/me");
    state.list = null;
    haptic("success");
    back();
    toast("Настройки сохранены");
  });
}

// ---------- экран: сотрудники ----------
function roleLine(roleKey, groupIds) {
  return ROLE_NAMES[roleKey] + (roleKey === "trainer" ? ` · ${esc(groupNames(groupIds))}` : "");
}

async function renderStaff() {
  const data = await api("GET", "/api/staff");
  app.innerHTML = `
    ${backLink()}
    <h1>Сотрудники</h1>
    <div class="meta">Нажмите на сотрудника, чтобы изменить роль или удалить из зала.</div>
    <div class="list">${data.staff.map((m) => `
      <button class="row" data-user="${m.user_id}">
        <span class="row-main">
          <span class="row-name">${esc(m.name)}${m.me ? " (вы)" : ""}</span>
          <span class="row-sub">${roleLine(m.role, m.group_ids)}</span>
        </span>
      </button>`).join("")}
    </div>
    ${data.invites.length ? `
    <div class="section-title">Неиспользованные приглашения</div>
    <div class="list">${data.invites.map((i) => `
      <div class="line">
        <span class="grow">${roleLine(i.role, i.group_ids)}
          <div class="sub">действует до ${fmtDate(i.expires_at.slice(0, 10))}</div></span>
        <button class="remove" data-share="${esc(i.link)}">Отправить</button>
        <button class="remove" data-revoke="${esc(i.token)}">Отозвать</button>
      </div>`).join("")}</div>` : ""}
    <div class="hint" style="margin-top:12px">Пригласите администратора или тренера: бот создаст ссылку, отправьте её сотруднику в Telegram.</div>
  `;
  bindBack();
  app.querySelectorAll("[data-user]").forEach((el) => {
    const m = data.staff.find((x) => x.user_id === Number(el.dataset.user));
    el.onclick = () => go("staffForm", { member: m });
  });
  app.querySelectorAll("[data-share]").forEach((el) => { el.onclick = () => shareInvite(el.dataset.share); });
  app.querySelectorAll("[data-revoke]").forEach((el) => {
    el.onclick = async () => {
      if (!await confirmDialog("Отозвать приглашение? Ссылка перестанет работать.")) return;
      try { await api("DELETE", `/api/invites/${el.dataset.revoke}`); haptic("success"); await render(); }
      catch (e) { showError(e); }
    };
  });
  setMain("Пригласить сотрудника", () => go("inviteForm"));
}

// Выбор роли и групп тренера — общий для приглашения и карточки сотрудника
function roleFields(roles, current, groupIds) {
  const selected = new Set(groupIds);
  return `
    <div class="section-title">Роль</div>
    <div class="list">${roles.map((r) => `
      <button type="button" class="choice ${r === current ? "active" : ""}" data-role="${r}">
        <span class="grow">${ROLE_NAMES[r]}<div class="sub">${ROLE_HINTS[r]}</div></span>
      </button>`).join("")}
    </div>
    <div id="trainer-groups" ${current === "trainer" ? "" : "hidden"}>
      <div class="section-title">Группы тренера</div>
      ${groups().length ? `<div class="list">${groups().map((g) => `
        <button type="button" class="choice multi ${selected.has(g.id) ? "active" : ""}" data-gid="${g.id}">
          <span class="grow">${esc(g.name)}</span>
        </button>`).join("")}</div>`
        : `<div class="hint">Сначала создайте группы в «Настройки → Группы».</div>`}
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
  shareLink(link, `Приглашение в зал «${state.me.gym.name}» — откройте ссылку и нажмите «Старт»`);
}

async function renderInviteForm() {
  app.innerHTML = `
    ${backLink()}
    <h1>Приглашение</h1>
    <div class="meta">Кого пригласить в зал?</div>
    <form novalidate>
      ${roleFields(["admin", "trainer"], "admin", [])}
      ${formTail}
    </form>
  `;
  bindBack();
  const st = bindRoleFields("admin", []);
  bindForm(app.querySelector("form"), "Создать ссылку", async () => {
    const res = await api("POST", "/api/invites", { role: st.role, group_ids: [...st.groups] });
    haptic("success");
    replaceWith("inviteLink", { link: res.link, role: st.role });
  });
}

async function renderInviteLink() {
  const { link, role: r } = currentParams();
  app.innerHTML = `
    ${backLink()}
    <h1>Ссылка готова</h1>
    <div class="meta">${ROLE_NAMES[r]} · одноразовая, действует 7 дней</div>
    <div class="list"><div class="line link-box">${esc(link)}</div></div>
    <div class="list" style="margin-top:12px">
      <button class="action" data-action="copy">Скопировать ссылку</button>
    </div>
    <div class="hint" style="margin-top:12px">Сотрудник открывает ссылку, нажимает «Старт» в боте — и сразу попадает в ваш зал. Вам придёт уведомление.</div>
  `;
  bindBack();
  app.querySelector("[data-action=copy]").onclick = async () => {
    try { await navigator.clipboard.writeText(link); toast("Ссылка скопирована"); }
    catch (_) { toast("Не удалось скопировать — выделите ссылку вручную"); }
  };
  setMain("Отправить в Telegram", () => shareInvite(link));
}

async function renderStaffForm() {
  const { member: m } = currentParams();
  app.innerHTML = `
    ${backLink()}
    <h1>${esc(m.name)}</h1>
    <div class="meta">${m.me ? "Это вы" : "Сотрудник"}</div>
    <form novalidate>
      ${roleFields(["owner", "admin", "trainer"], m.role, m.group_ids)}
      ${formTail}
    </form>
    <div class="list danger-zone">
      <button class="action danger" data-action="remove">${m.me ? "Выйти из зала" : "Удалить из зала"}</button>
    </div>
  `;
  bindBack();
  const st = bindRoleFields(m.role, m.group_ids);
  bindForm(app.querySelector("form"), "Сохранить", async () => {
    await api("PUT", `/api/staff/${m.user_id}`, { role: st.role, group_ids: [...st.groups] });
    haptic("success");
    if (m.me) { state.me = await api("GET", "/api/me"); state.list = null; }
    back();
    toast("Сохранено");
  });
  app.querySelector("[data-action=remove]").onclick = async () => {
    const text = m.me ? "Выйти из зала? Вы потеряете доступ к его данным." : `Удалить «${m.name}» из зала? Он потеряет доступ.`;
    if (!await confirmDialog(text)) return;
    try {
      await api("DELETE", `/api/staff/${m.user_id}`);
      haptic("success");
      if (m.me) { location.reload(); return; }
      back();
      toast("Сотрудник удалён");
    } catch (e) { showError(e); }
  };
}

// ---------- экран: журнал ----------
async function renderAudit() {
  const rows = await api("GET", "/api/audit");
  app.innerHTML = `
    ${backLink()}
    <h1>Журнал действий</h1>
    <div class="meta">Последние 200 действий сотрудников</div>
    ${rows.length ? `<div class="list">${rows.map((r) => `
      <div class="line audit">
        <span class="grow">${esc(r.action)}<div class="sub">${esc(r.at)} · ${esc(r.actor)}</div></span>
      </div>`).join("")}</div>` : `<div class="empty">Пока пусто</div>`}
  `;
  bindBack();
}

// ---------- экран: группы ----------
async function renderGroups() {
  const list = groups();
  app.innerHTML = `
    ${backLink()}
    <h1>Группы</h1>
    <div class="meta">Нажмите на группу, чтобы переименовать или удалить её.</div>
    ${list.length ? `<div class="list">${list.map((g) => `
      <button class="row" data-id="${g.id}">
        <span class="row-main">
          <span class="row-name">${esc(g.name)}</span>
          <span class="row-sub">${people(g.athletes)}</span>
        </span>
      </button>`).join("")}</div>`
      : `<div class="empty">Групп пока нет. Например, «Вечерняя» и «Детская».</div>`}
  `;
  bindBack();
  app.querySelectorAll(".row").forEach((el) => {
    el.onclick = () => go("groupForm", { id: Number(el.dataset.id) });
  });
  setMain("Новая группа", () => go("groupForm"));
}

async function renderGroupForm(id) {
  const editing = id != null;
  const g = editing ? groups().find((x) => x.id === id) : null;
  if (editing && !g) { back(); return; }

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? "Группа" : "Новая группа"}</h1>
    <div class="meta">${editing ? people(g.athletes) : ""}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Название</span>
          <input name="name" maxlength="50" autocomplete="off" required value="${esc(g?.name)}"></label>
      </div>
      ${formTail}
    </form>
    ${editing ? `<div class="list danger-zone"><button class="action danger" data-action="delete">Удалить группу</button></div>` : ""}
  `;
  bindBack();
  const form = app.querySelector("form");
  if (!editing) form.name.focus();
  bindForm(form, editing ? "Сохранить" : "Создать", async () => {
    if (editing) await api("PUT", `/api/groups/${id}`, { name: form.name.value });
    else await api("POST", "/api/groups", { name: form.name.value });
    state.list = null;
    haptic("success");
    back();
  });
  if (editing) {
    app.querySelector("[data-action=delete]").onclick = async () => {
      const text = g.athletes
        ? `Удалить группу «${g.name}»? ${g.athletes} ${plural(g.athletes, "спортсмен останется", "спортсмена останутся", "спортсменов останутся")} без группы.`
        : `Удалить группу «${g.name}»?`;
      if (!await confirmDialog(text)) return;
      try {
        await api("DELETE", `/api/groups/${id}`);
        haptic("success");
        state.list = null;
        back();
        toast("Группа удалена");
      } catch (e) { showError(e); }
    };
  }
}

// ---------- запуск ----------
(async function init() {
  if (!tg || !tg.initData) {
    app.innerHTML = `<div class="empty">Откройте это приложение через кнопку в Telegram-боте.</div>`;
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
    app.innerHTML = `<div class="empty">Не удалось загрузить данные. Проверьте интернет и откройте приложение заново.</div>`;
    return;
  }
  state.stack = [{ view: state.me.gym ? "list" : "onboarding", params: {} }];
  render();
})();
