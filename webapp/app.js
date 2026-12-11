"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const inTelegramClient = tg && tg.platform && tg.platform !== "unknown";
const app = document.getElementById("app");

const STATUS_ORDER = { overdue: 0, soon: 1, none: 2, ok: 3 };
const FILTERS = [
  { key: "all", label: "Все" },
  { key: "overdue", label: "Просрочено" },
  { key: "soon", label: "Скоро" },
  { key: "ok", label: "Оплачено" },
];

const state = {
  stack: [],          // история экранов: [{ view, params }]
  list: null,         // ответ /api/athletes
  filter: "all",      // фильтр по статусу
  group: loadPref("group", "all"),  // "all" | "none" | id группы
  sort: loadPref("sort", "name"),   // "name" — по алфавиту, "status" — сначала должники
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

// Та же логика, что на сервере: 31.01 + 1 месяц = 28.02
function addMonths(iso, months) {
  const [y, m, d] = iso.split("-").map(Number);
  const idx = m - 1 + months;
  const year = y + Math.floor(idx / 12);
  const month = ((idx % 12) + 12) % 12 + 1;
  const lastDay = new Date(year, month, 0).getDate();
  const pad = (n) => String(n).padStart(2, "0");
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

function age(birthIso, todayIso) {
  if (!birthIso) return null;
  const [by, bm, bd] = birthIso.split("-").map(Number);
  const [ty, tm, td] = todayIso.split("-").map(Number);
  return ty - by - (tm < bm || (tm === bm && td < bd) ? 1 : 0);
}

function statusText(a) {
  switch (a.status) {
    case "overdue": return `Просрочено на ${days(-a.days_left)}`;
    case "soon": return a.days_left === 0 ? "Сегодня последний день" : `Осталось ${days(a.days_left)}`;
    case "ok": return `Оплачено до ${fmtDate(a.paid_until)}`;
    default: return "Нет ни одной оплаты";
  }
}

function todayIso() {
  return state.list ? state.list.today : new Date().toISOString().slice(0, 10);
}

function groups() {
  return state.list ? state.list.groups : [];
}

function groupOptions(selected) {
  return `<option value="">Без группы</option>` + groups().map((g) =>
    `<option value="${g.id}" ${g.id === selected ? "selected" : ""}>${esc(g.name)}</option>`).join("");
}

function haptic(type) {
  try { tg && tg.HapticFeedback && tg.HapticFeedback.notificationOccurred(type); } catch (_) { /* не поддерживается */ }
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
  list: () => renderList(),
  detail: (p) => renderDetail(p.id),
  athleteForm: (p) => renderAthleteForm(p.id),
  payForm: (p) => renderPayForm(p.id),
  groups: () => renderGroups(),
  groupForm: (p) => renderGroupForm(p.id),
};

async function render() {
  updateBackButton();
  const { view, params } = state.stack[state.stack.length - 1];
  try {
    if (!state.list) await loadList();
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
    app.innerHTML = `<div class="empty">⛔ ${esc(e.message)}</div>`;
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
  const { month_income } = state.list;
  const hasUngrouped = state.list.athletes.some((a) => a.group_id == null);
  const groupTabs = groups().length ? [
    { key: "all", label: "Все группы" },
    ...groups().map((g) => ({ key: g.id, label: g.name })),
    ...(hasUngrouped ? [{ key: "none", label: "Без группы" }] : []),
  ] : [];

  app.innerHTML = `
    <div class="groups-bar">
      <div class="tabs">${groupTabs.map((t) => `
        <button class="tab ${state.group === t.key ? "active" : ""}" data-group="${t.key}">${esc(t.label)}</button>`).join("")}
      </div>
      <button class="tab manage" data-action="groups">${groups().length ? "⚙️" : "＋ Группы"}</button>
    </div>
    <div class="summary" id="summary"></div>
    ${month_income ? `<div class="income">Получено в этом месяце: <b>${fmtMoney(month_income)}</b></div>` : ""}
    <input class="search" type="search" placeholder="Поиск по имени" value="${esc(state.search)}">
    <div class="sort-bar">
      <span>Сортировка:</span>
      <div class="segmented">
        ${[["name", "А–Я"], ["group", "По группам"], ["status", "Должники"]].map(([key, label]) =>
          `<button data-sort="${key}" class="${state.sort === key ? "active" : ""}">${label}</button>`).join("")}
      </div>
    </div>
    <div id="rows"></div>
    <button class="btn fab" data-action="add">＋ Добавить спортсмена</button>
  `;

  app.querySelectorAll("[data-sort]").forEach((el) => {
    el.onclick = () => {
      state.sort = el.dataset.sort;
      savePref("sort", state.sort);
      app.querySelectorAll("[data-sort]").forEach((b) => b.classList.toggle("active", b === el));
      drawRows();
    };
  });

  app.querySelectorAll("[data-group]").forEach((el) => {
    el.onclick = () => {
      const key = el.dataset.group;
      setGroup(key === "all" || key === "none" ? key : Number(key));
      app.querySelectorAll("[data-group]").forEach((t) => t.classList.toggle("active", t === el));
      drawSummary();
      drawRows();
    };
  });
  app.querySelector("[data-action=groups]").onclick = () => go("groups");
  app.querySelector("[data-action=add]").onclick = () => go("athleteForm");
  const search = app.querySelector(".search");
  // Перерисовываем только список, чтобы поле поиска не теряло фокус
  search.oninput = () => { state.search = search.value; drawRows(); };

  const active = app.querySelector(".tab.active");
  if (active) active.scrollIntoView({ inline: "center", block: "nearest" });
  drawSummary();
  drawRows();
  window.scrollTo(0, state.listScroll);
}

function drawSummary() {
  const list = athletesInGroup();
  const count = (key) => key === "all" ? list.length : list.filter((a) => a.status === key).length;
  const el = document.getElementById("summary");
  el.innerHTML = FILTERS.map((f) => `
    <button class="chip ${f.key} ${state.filter === f.key ? "active" : ""}" data-filter="${f.key}">
      <b>${count(f.key)}</b><span>${f.label}</span>
    </button>`).join("");
  el.querySelectorAll("[data-filter]").forEach((chip) => {
    chip.onclick = () => { state.filter = chip.dataset.filter; drawSummary(); drawRows(); };
  });
}

const byName = (a, b) => a.full_name.localeCompare(b.full_name, "ru", { sensitivity: "base" });
const byStatus = (a, b) => STATUS_ORDER[a.status] - STATUS_ORDER[b.status]
  || (a.status === "overdue" ? a.days_left - b.days_left : 0)
  || byName(a, b);

function rowHtml(a, num, showGroup) {
  return `
      <button class="row" data-id="${a.id}">
        <span class="num">${num}</span>
        <span class="dot ${a.status}"></span>
        <span class="row-main">
          <div class="row-name">${esc(a.full_name)}</div>
          <div class="row-sub ${a.status}">${statusText(a)}</div>
          ${showGroup ? `<div class="row-group">👥 ${a.group_name ? esc(a.group_name) : "Без группы"}</div>` : ""}
        </span>
        <span class="chev">›</span>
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
      ? "Никого не найдено" : "Список пуст — добавьте первого спортсмена"}</div>`;
  } else if (state.sort === "group") {
    // Заголовок с названием группы, нумерация внутри каждой группы своя
    rows.innerHTML = splitByGroup(visible).map((block) => `
      <div class="group-title">${esc(block.name)} <span>${block.items.length}</span></div>
      <div class="list">${block.items.map((a, i) => rowHtml(a, i + 1, false)).join("")}</div>`).join("");
  } else {
    // Номер — позиция в текущем списке (с учётом группы, фильтра и сортировки)
    const showGroup = groups().length > 0;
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
    a.group_name ? `👥 ${esc(a.group_name)}` : null,
    a.birth_date ? `${fmtDate(a.birth_date)} · ${years} ${plural(years, "год", "года", "лет")}` : null,
  ].filter(Boolean).join(" · ") || "Дата рождения не указана";

  app.innerHTML = `
    ${backLink()}
    <h1>${esc(a.full_name)}</h1>
    <div class="meta">${meta}</div>

    <div class="status-card ${a.status}">
      <div class="status-title">${statusText(a)}</div>
      ${a.paid_until && a.status !== "ok" ? `<div class="row-sub">Оплачено до ${fmtDate(a.paid_until)}</div>` : ""}
    </div>

    <button class="btn btn-renew" data-action="renew">
      <span>✅ Оплатил</span>
      <small>продлить до ${fmtDate(a.renew_until)}${a.last_amount != null ? ` · ${fmtMoney(a.last_amount)}` : ""}</small>
    </button>
    <button class="btn secondary" data-action="pay-other">📅 Другая дата или сумма</button>

    <div class="section-title">История оплат</div>
    ${a.payments.length ? `<div class="list">${a.payments.map((p) => `
      <div class="pay-row">
        <span class="grow">
          ${fmtDate(p.period_start)} — ${fmtDate(p.period_end)}
          ${p.paid_on !== p.period_start ? `<div class="row-sub">внесено ${fmtDate(p.paid_on)}</div>` : ""}
        </span>
        ${p.amount != null ? `<span class="amount">${fmtMoney(p.amount)}</span>` : ""}
        <button class="icon-btn" data-payment="${p.id}" data-period="${p.period_start}" aria-label="Удалить оплату">✕</button>
      </div>`).join("")}</div>`
      : `<div class="empty" style="padding:16px">Оплат пока нет</div>`}

    <div class="actions">
      <button class="btn secondary" data-action="edit">✏️ Изменить</button>
      <button class="btn danger" data-action="delete">🗑 Удалить</button>
    </div>
  `;

  bindBack();
  const renewBtn = app.querySelector("[data-action=renew]");
  renewBtn.onclick = async () => {
    renewBtn.disabled = true;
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
    } catch (e) {
      renewBtn.disabled = false;
      showError(e);
    }
  };
  app.querySelector("[data-action=pay-other]").onclick = () => go("payForm", {
    id, name: a.full_name, nextStart: a.next_period_start, lastAmount: a.last_amount,
  });
  app.querySelector("[data-action=edit]").onclick = () => go("athleteForm", { id });
  app.querySelector("[data-action=delete]").onclick = async () => {
    if (!await confirmDialog(`Удалить «${a.full_name}» вместе с историей оплат? Это нельзя отменить.`)) return;
    try {
      await api("DELETE", `/api/athletes/${id}`);
      haptic("success");
      state.list = null;
      state.stack = [{ view: "list", params: {} }];
      await render();
      toast("Спортсмен удалён");
    } catch (e) { showError(e); }
  };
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
}

// ---------- экран: добавить / изменить спортсмена ----------
async function renderAthleteForm(id) {
  const editing = id != null;
  const a = editing ? await api("GET", `/api/athletes/${id}`) : null;
  const today = todayIso();
  const defaultGroup = editing ? a.group_id : (typeof state.group === "number" ? state.group : null);

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? "Изменить данные" : "Новый спортсмен"}</h1>
    <div class="meta"></div>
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
        <label class="field"><span>Дата первой оплаты (необязательно)</span>
          <input name="paid_on" type="date" min="2000-01-01" max="${today}" value="${today}"></label>
        <label class="field"><span>Сумма (необязательно)</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="0"></label>
      </div>
      <div class="hint">Очистите дату, если спортсмен ещё не платил.</div>`}
      <div class="error" hidden></div>
      <button class="btn" type="submit">${editing ? "Сохранить" : "Добавить"}</button>
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  if (!editing) form.full_name.focus();
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const body = {
      full_name: form.full_name.value,
      birth_date: form.birth_date.value || null,
      group_id: form.group_id.value ? Number(form.group_id.value) : null,
    };
    if (!editing) {
      body.paid_on = form.paid_on.value || null;
      body.amount = form.amount.value || null;
    }
    await submitForm(form, async () => {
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
  };
}

// ---------- экран: оплата с выбором периода ----------
async function renderPayForm(id) {
  const { name, nextStart, lastAmount } = currentParams();
  const maxStart = addMonths(todayIso(), 12);

  app.innerHTML = `
    ${backLink()}
    <h1>Отметить оплату</h1>
    <div class="meta">${esc(name)}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Оплаченный месяц начинается с</span>
          <input name="period_start" type="date" min="2000-01-01" max="${maxStart}" value="${nextStart}" required></label>
        <label class="field"><span>Сумма (необязательно)</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="0" value="${lastAmount ?? ""}"></label>
      </div>
      <div class="hint" id="until"></div>
      <div class="error" hidden></div>
      <button class="btn" type="submit">Сохранить оплату</button>
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  const until = document.getElementById("until");
  const updateUntil = () => {
    until.textContent = form.period_start.value
      ? `Будет оплачено до ${fmtDate(addMonths(form.period_start.value, 1))}. Измените дату, если спортсмен возвращается после перерыва.`
      : "";
  };
  form.period_start.oninput = updateUntil;
  updateUntil();

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    await submitForm(form, async () => {
      await api("POST", `/api/athletes/${id}/payments`, {
        period_start: form.period_start.value,
        amount: form.amount.value || null,
      });
      state.list = null;
      haptic("success");
      back();
      toast("Оплата сохранена");
    });
  };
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
          <div class="row-name">${esc(g.name)}</div>
          <div class="row-sub">${g.athletes} ${plural(g.athletes, "спортсмен", "спортсмена", "спортсменов")}</div>
        </span>
        <span class="chev">›</span>
      </button>`).join("")}</div>`
      : `<div class="empty">Групп пока нет. Создайте, например, «Вечерняя» и «Детская».</div>`}
    <button class="btn fab" data-action="add-group">＋ Новая группа</button>
  `;
  bindBack();
  app.querySelectorAll(".row").forEach((el) => {
    el.onclick = () => go("groupForm", { id: Number(el.dataset.id) });
  });
  app.querySelector("[data-action=add-group]").onclick = () => go("groupForm");
}

async function renderGroupForm(id) {
  const editing = id != null;
  const g = editing ? groups().find((x) => x.id === id) : null;
  if (editing && !g) { back(); return; }

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? "Группа" : "Новая группа"}</h1>
    <div class="meta">${editing ? `${g.athletes} ${plural(g.athletes, "спортсмен", "спортсмена", "спортсменов")}` : ""}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Название</span>
          <input name="name" maxlength="50" autocomplete="off" required value="${esc(g?.name)}"></label>
      </div>
      <div class="error" hidden></div>
      <button class="btn" type="submit">${editing ? "Сохранить" : "Создать"}</button>
      ${editing ? `<button class="btn danger" type="button" data-action="delete">🗑 Удалить группу</button>` : ""}
    </form>
  `;
  bindBack();
  const form = app.querySelector("form");
  if (!editing) form.name.focus();
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    await submitForm(form, async () => {
      if (editing) await api("PUT", `/api/groups/${id}`, { name: form.name.value });
      else await api("POST", "/api/groups", { name: form.name.value });
      state.list = null;
      haptic("success");
      back();
    });
  };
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

async function submitForm(form, action) {
  const btn = form.querySelector("[type=submit]");
  const err = form.querySelector(".error");
  btn.disabled = true;
  err.hidden = true;
  try {
    await action();
  } catch (e) {
    if (e instanceof AuthError) return showError(e);
    err.textContent = e.message;
    err.hidden = false;
    haptic("error");
    btn.disabled = false;
  }
}

// ---------- запуск ----------
(function init() {
  if (!tg || !tg.initData) {
    app.innerHTML = `<div class="empty">Откройте это приложение через кнопку в Telegram-боте.</div>`;
    return;
  }
  if (inTelegramClient) {
    document.documentElement.classList.add("tg");
    tg.ready();
    tg.expand();
    tg.BackButton.onClick(back);
  }
  state.stack = [{ view: "list", params: {} }];
  render();
})();
