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
  filter: "all",
  search: "",
  listScroll: 0,
};

// ---------- утилиты ----------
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
  toastTimer = setTimeout(() => { el.hidden = true; }, action ? 5000 : 2500);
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

function updateBackButton() {
  if (!inTelegramClient) return;
  if (state.stack.length > 1) tg.BackButton.show(); else tg.BackButton.hide();
}

function backLink() {
  // В Telegram есть системная кнопка «Назад», в браузере рисуем свою
  return inTelegramClient ? "" : `<button class="back" data-action="back">‹ Назад</button>`;
}

async function render() {
  updateBackButton();
  const { view, params } = state.stack[state.stack.length - 1];
  try {
    if (view === "list") await renderList();
    else if (view === "detail") await renderDetail(params.id);
    else if (view === "athleteForm") await renderAthleteForm(params.id);
    else if (view === "payForm") await renderPayForm(params.id);
  } catch (e) {
    showError(e);
  }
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
async function renderList() {
  if (!state.list) await loadList();
  const { athletes, counts, month_income } = state.list;
  const chipCount = (key) => key === "all" ? athletes.length : counts[key];

  app.innerHTML = `
    <div class="summary">
      ${FILTERS.map((f) => `
        <button class="chip ${f.key} ${state.filter === f.key ? "active" : ""}" data-filter="${f.key}">
          <b>${chipCount(f.key)}</b><span>${f.label}</span>
        </button>`).join("")}
    </div>
    ${month_income ? `<div class="income">Получено в этом месяце: <b>${fmtMoney(month_income)}</b></div>` : ""}
    <input class="search" type="search" placeholder="Поиск по имени" value="${esc(state.search)}">
    <div id="rows"></div>
    <button class="btn fab" data-action="add">＋ Добавить спортсмена</button>
  `;

  app.querySelectorAll("[data-filter]").forEach((el) => {
    el.onclick = () => {
      state.filter = el.dataset.filter;
      app.querySelectorAll("[data-filter]").forEach((c) => c.classList.toggle("active", c === el));
      drawRows();
    };
  });
  app.querySelector("[data-action=add]").onclick = () => go("athleteForm");
  const search = app.querySelector(".search");
  // Перерисовываем только список, чтобы поле поиска не теряло фокус
  search.oninput = () => { state.search = search.value; drawRows(); };

  drawRows();
  window.scrollTo(0, state.listScroll);
}

function drawRows() {
  const { athletes } = state.list;
  const q = state.search.trim().toLowerCase();
  const visible = athletes
    .filter((a) => state.filter === "all" || a.status === state.filter)
    .filter((a) => !q || a.full_name.toLowerCase().includes(q))
    .sort((a, b) => STATUS_ORDER[a.status] - STATUS_ORDER[b.status]
      || (a.status === "overdue" ? a.days_left - b.days_left : 0)
      || a.full_name.localeCompare(b.full_name, "ru"));

  const rows = document.getElementById("rows");
  rows.innerHTML = visible.length ? `<div class="list">${visible.map((a) => `
      <button class="row" data-id="${a.id}">
        <span class="dot ${a.status}"></span>
        <span class="row-main">
          <div class="row-name">${esc(a.full_name)}</div>
          <div class="row-sub ${a.status}">${statusText(a)}</div>
        </span>
        <span class="chev">›</span>
      </button>`).join("")}</div>`
    : `<div class="empty">${athletes.length ? "Никого не найдено" : "Список пуст — добавьте первого спортсмена"}</div>`;

  rows.querySelectorAll(".row").forEach((el) => {
    el.onclick = () => go("detail", { id: Number(el.dataset.id) });
  });
}

// ---------- экран: спортсмен ----------
async function renderDetail(id) {
  if (!state.list) await loadList();
  const a = await api("GET", `/api/athletes/${id}`);
  const years = age(a.birth_date, todayIso());
  const lastAmount = a.payments.find((p) => p.amount != null)?.amount ?? null;
  const paidToday = a.last_payment === todayIso();

  app.innerHTML = `
    ${backLink()}
    <h1>${esc(a.full_name)}</h1>
    <div class="meta">${a.birth_date
      ? `${fmtDate(a.birth_date)} · ${years} ${plural(years, "год", "года", "лет")}`
      : "Дата рождения не указана"}</div>

    <div class="status-card ${a.status}">
      <div class="status-title">${statusText(a)}</div>
      ${a.last_payment ? `<div class="row-sub">Последняя оплата: ${fmtDate(a.last_payment)}${
        a.status !== "ok" ? ` · срок до ${fmtDate(a.paid_until)}` : ""}</div>` : ""}
    </div>

    <button class="btn" data-action="pay-today" ${paidToday ? "disabled" : ""}>
      ${paidToday ? "✓ Оплата за сегодня уже отмечена"
        : `✅ Оплатил сегодня${lastAmount != null ? ` · ${fmtMoney(lastAmount)}` : ""}`}
    </button>
    <button class="btn secondary" data-action="pay-other">📅 Другая дата или сумма</button>

    <div class="section-title">История оплат</div>
    ${a.payments.length ? `<div class="list">${a.payments.map((p) => `
      <div class="pay-row">
        <span class="grow">${fmtDate(p.paid_on)}</span>
        ${p.amount != null ? `<span class="amount">${fmtMoney(p.amount)}</span>` : ""}
        <button class="icon-btn" data-payment="${p.id}" data-date="${p.paid_on}" aria-label="Удалить оплату">✕</button>
      </div>`).join("")}</div>`
      : `<div class="empty" style="padding:16px">Оплат пока нет</div>`}

    <div class="actions">
      <button class="btn secondary" data-action="edit">✏️ Изменить</button>
      <button class="btn danger" data-action="delete">🗑 Удалить</button>
    </div>
  `;

  bindBack();
  const payToday = app.querySelector("[data-action=pay-today]");
  payToday.onclick = async () => {
    payToday.disabled = true;
    try {
      const res = await api("POST", `/api/athletes/${id}/payments`, { paid_on: todayIso(), amount: lastAmount });
      haptic("success");
      await refresh();
      toast("Оплата отмечена", {
        label: "Отменить",
        run: async () => {
          try { await api("DELETE", `/api/payments/${res.id}`); await refresh(); toast("Отменено"); }
          catch (e) { showError(e); }
        },
      });
    } catch (e) {
      payToday.disabled = false;
      showError(e);
    }
  };
  app.querySelector("[data-action=pay-other]").onclick = () => go("payForm", { id, lastAmount });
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
      if (!await confirmDialog(`Удалить оплату от ${fmtDate(el.dataset.date)}?`)) return;
      try {
        await api("DELETE", `/api/payments/${el.dataset.payment}`);
        haptic("success");
        await refresh();
      } catch (e) { showError(e); }
    };
  });
}

// После изменений обновляем кэш списка и перерисовываем текущий экран
async function refresh() {
  state.list = null;
  await render();
}

// ---------- экран: добавить / изменить спортсмена ----------
async function renderAthleteForm(id) {
  if (!state.list) await loadList();
  const editing = id != null;
  const a = editing ? await api("GET", `/api/athletes/${id}`) : null;
  const today = todayIso();

  app.innerHTML = `
    ${backLink()}
    <h1>${editing ? "Изменить данные" : "Новый спортсмен"}</h1>
    <div class="meta"></div>
    <form class="form-wrap" novalidate>
      <div class="form">
        <label class="field"><span>ФИО</span>
          <input name="full_name" maxlength="100" autocomplete="off" required value="${esc(a?.full_name)}"></label>
        <label class="field"><span>Дата рождения</span>
          <input name="birth_date" type="date" min="1920-01-01" max="${today}" value="${esc(a?.birth_date)}"></label>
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

// ---------- экран: оплата на другую дату ----------
async function renderPayForm(id) {
  if (!state.list) await loadList();
  const a = state.list.athletes.find((x) => x.id === id);
  const { lastAmount } = state.stack[state.stack.length - 1].params;
  const today = todayIso();

  app.innerHTML = `
    ${backLink()}
    <h1>Отметить оплату</h1>
    <div class="meta">${esc(a ? a.full_name : "")}</div>
    <form novalidate>
      <div class="form">
        <label class="field"><span>Дата оплаты</span>
          <input name="paid_on" type="date" min="2000-01-01" max="${today}" value="${today}" required></label>
        <label class="field"><span>Сумма (необязательно)</span>
          <input name="amount" type="text" inputmode="decimal" placeholder="0" value="${lastAmount ?? ""}"></label>
      </div>
      <div class="hint">Оплата действует один календарный месяц с этой даты.</div>
      <div class="error" hidden></div>
      <button class="btn" type="submit">Сохранить оплату</button>
    </form>
  `;

  bindBack();
  const form = app.querySelector("form");
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    await submitForm(form, async () => {
      await api("POST", `/api/athletes/${id}/payments`, {
        paid_on: form.paid_on.value,
        amount: form.amount.value || null,
      });
      state.list = null;
      haptic("success");
      back();
      toast("Оплата сохранена");
    });
  };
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

function bindBack() {
  const el = app.querySelector("[data-action=back]");
  if (el) el.onclick = back;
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
