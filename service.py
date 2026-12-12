"""Бизнес-логика: статусы оплат, проверка ввода, тексты напоминаний.

Здесь нет ни Telegram, ни HTTP, ни SQL, поэтому логику легко тестировать.
"""
import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from config import config

PAID_MONTHS = 1      # оплата покрывает один календарный месяц
WARN_DAYS = 5        # за сколько дней до окончания предупреждать
MAX_NAME_LEN = 100


class ValidationError(ValueError):
    """Ошибка ввода, текст показывается пользователю."""


def today() -> date:
    return datetime.now(config.tz).date()


def add_months(d: date, months: int) -> date:
    """31.01 + 1 месяц = 28.02 (29.02), а не 02.03."""
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


@dataclass(frozen=True)
class Freeze:
    """Заморозка абонемента: с start (включительно) до end — дня возвращения.
    end = None — заморожен «до возвращения», дни идут, пока не разморозят."""
    id: int
    start: date
    end: date | None

    def days(self, on: date) -> int:
        end = self.end if self.end is not None else max(on, self.start)
        return max(0, (end - self.start).days)

    def is_active(self, on: date) -> bool:
        return self.start <= on and (self.end is None or self.end > on)


@dataclass(frozen=True)
class PaymentStatus:
    code: str              # 'none' | 'overdue' | 'used' | 'soon' | 'ok' | 'frozen'
    paid_until: date | None
    days_left: int | None  # < 0 — сколько дней просрочено
    freeze: Freeze | None = None  # текущая или запланированная заморозка
    visits_left: int | None = None  # сколько занятий осталось (None — без ограничения)


def paid_until(last_payment: date, freezes, on: date) -> date:
    """Конец оплаченного месяца + дни заморозок этого месяца.

    Учитываются заморозки, начатые не раньше начала периода и не позже его конца
    (с учётом предыдущих заморозок): заморозить уже истёкший абонемент нельзя.
    """
    until = add_months(last_payment, PAID_MONTHS)
    for f in sorted(freezes, key=lambda f: f.start):
        if last_payment <= f.start <= until:
            until += timedelta(days=f.days(on))
    return until


def current_freeze(last_payment: date | None, freezes, on: date) -> Freeze | None:
    """Идущая сейчас заморозка, а если её нет — ближайшая запланированная."""
    if last_payment is None:
        return None
    relevant = [f for f in freezes if f.start >= last_payment and (f.end is None or f.end > on)]
    return min(relevant, key=lambda f: f.start, default=None)


WARN_VISITS = 1  # «скоро заканчивается», когда осталось столько занятий или меньше


def payment_status(last_payment: date | None, on: date, freezes=(),
                   visit_limit: int | None = None, visits_used: int = 0) -> PaymentStatus:
    """Статус абонемента. visit_limit — сколько занятий в абонементе (None — без ограничения):
    абонемент заканчивается, когда кончился месяц ИЛИ израсходованы все занятия."""
    if last_payment is None:
        return PaymentStatus("none", None, None)
    until = paid_until(last_payment, freezes, on)
    freeze = current_freeze(last_payment, freezes, on)
    days_left = (until - on).days
    visits_left = None if visit_limit is None else max(0, visit_limit - visits_used)
    if freeze is not None and freeze.is_active(on):
        code = "frozen"
    elif days_left < 0:
        code = "overdue"
    elif visits_left == 0:
        code = "used"
    elif days_left <= WARN_DAYS or (visits_left is not None and visits_left <= WARN_VISITS):
        code = "soon"
    else:
        code = "ok"
    return PaymentStatus(code, until, days_left, freeze, visits_left)


def athlete_status(a, on: date) -> PaymentStatus:
    """Статус по строке спортсмена из базы (dict или asyncpg.Record)."""
    get = a.get if hasattr(a, "get") else (lambda k, d=None: a[k] if k in a.keys() else d)
    return payment_status(a["last_payment"], on, get("freezes", ()) or (),
                          get("visit_limit"), get("visits_used") or 0)


MAX_FREEZE_DAYS = 180


def check_new_freeze(start: date, end: date | None, last_payment: date | None, freezes, on: date) -> None:
    """Проверяет, можно ли добавить заморозку. Бросает ValidationError с понятным текстом."""
    if last_payment is None:
        raise ValidationError("Сначала отметьте оплату — замораживать нечего")
    if end is None and start > on:
        raise ValidationError("Заморозку без даты возвращения можно начать только сегодня или раньше")
    if end is not None:
        if end <= start:
            raise ValidationError("Дата возвращения должна быть позже начала заморозки")
        if (end - start).days > MAX_FREEZE_DAYS:
            raise ValidationError(f"Заморозка не может быть дольше {MAX_FREEZE_DAYS} дней")
    if start < last_payment:
        raise ValidationError(f"Заморозка должна начинаться не раньше начала оплаченного месяца ({fmt_date(last_payment)})")
    until = paid_until(last_payment, freezes, on)
    if start > until:
        raise ValidationError(f"Абонемент закончился {fmt_date(until)} — заморозить можно только оплаченный период")
    for f in freezes:
        if f.start < last_payment:
            continue
        f_end = f.end if f.end is not None else date.max
        new_end = end if end is not None else date.max
        if start < f_end and f.start < new_end:
            raise ValidationError("Пересекается с другой заморозкой")


# ---------- проверка ввода ----------
def clean_name(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("Введите ФИО")
    name = " ".join(value.split())
    if len(name) < 2:
        raise ValidationError("ФИО слишком короткое")
    if len(name) > MAX_NAME_LEN:
        raise ValidationError(f"ФИО длиннее {MAX_NAME_LEN} символов")
    return name


def parse_date(value, field: str, *, required: bool = True) -> date | None:
    """Принимает дату в формате ISO (ГГГГ-ММ-ДД), как её отдаёт <input type=date>."""
    if value in (None, ""):
        if required:
            raise ValidationError(f"Укажите {field}")
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError(f"Неверная {field}")


def clean_birth_date(value) -> date | None:
    d = parse_date(value, "дату рождения", required=False)
    if d is not None and not (date(1920, 1, 1) <= d <= today()):
        raise ValidationError("Дата рождения вне допустимого диапазона")
    return d


def clean_paid_on(value) -> date:
    d = parse_date(value, "дату оплаты")
    if d > today():
        raise ValidationError("Дата оплаты не может быть в будущем")
    if d < date(2000, 1, 1):
        raise ValidationError("Слишком старая дата оплаты")
    return d


def clean_period_start(value) -> date:
    """Начало оплаченного месяца: можно и наперёд (предоплата), но не дальше года."""
    d = parse_date(value, "дату начала периода")
    if d < date(2000, 1, 1) or d > add_months(today(), 12):
        raise ValidationError("Дата начала периода вне допустимого диапазона")
    return d


MAX_GROUP_LEN = 50


def clean_group_name(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("Введите название группы")
    name = " ".join(value.split())
    if not name:
        raise ValidationError("Введите название группы")
    if len(name) > MAX_GROUP_LEN:
        raise ValidationError(f"Название длиннее {MAX_GROUP_LEN} символов")
    return name


def clean_group_id(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError("Некорректная группа")


def clean_amount(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value).replace(",", ".").replace(" ", ""))
    except InvalidOperation:
        raise ValidationError("Сумма должна быть числом")
    if not amount.is_finite() or amount < 0 or amount > Decimal("10000000"):
        raise ValidationError("Недопустимая сумма")
    return amount.quantize(Decimal("0.01"))


ROLE_NAMES = {"owner": "владелец", "admin": "администратор", "trainer": "тренер"}


def clean_role(value, allowed=("owner", "admin", "trainer")) -> str:
    if value not in allowed:
        raise ValidationError("Выберите роль")
    return value


def clean_id_list(value) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError("Некорректный список групп")
    try:
        return sorted({int(v) for v in value})
    except (TypeError, ValueError):
        raise ValidationError("Некорректный список групп")


MAX_GYM_LEN = 80
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def clean_gym_name(value) -> str:
    if not isinstance(value, str) or not " ".join(value.split()):
        raise ValidationError("Введите название зала")
    name = " ".join(value.split())
    if len(name) < 2:
        raise ValidationError("Название зала слишком короткое")
    if len(name) > MAX_GYM_LEN:
        raise ValidationError(f"Название длиннее {MAX_GYM_LEN} символов")
    return name


def clean_currency(value) -> str:
    cur = " ".join(str(value or "").split())
    if not cur or len(cur) > 10:
        raise ValidationError("Валюта — до 10 символов, например «сом»")
    return cur


def clean_time(value) -> time:
    try:
        hours, minutes = str(value).split(":")[:2]
        return time(int(hours), int(minutes))
    except (TypeError, ValueError):
        raise ValidationError("Время напоминания — в формате ЧЧ:ММ")


def clean_weekdays(value) -> list[int]:
    if not isinstance(value, list):
        raise ValidationError("Выберите дни напоминаний")
    try:
        days = sorted({int(d) for d in value})
    except (TypeError, ValueError):
        raise ValidationError("Некорректные дни напоминаний")
    if any(not 0 <= d <= 6 for d in days):
        raise ValidationError("Некорректные дни напоминаний")
    return days  # пустой список — напоминания выключены


# ---------- форматирование ----------
def fmt_date(d: date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def build_reminder_text(athletes, on: date) -> str | None:
    """Текст напоминания для администратора или None, если всё оплачено."""
    overdue, soon, never, used = [], [], [], []
    for a in athletes:
        # Замороженные (code 'frozen') в напоминание не попадают
        st = athlete_status(a, on)
        group = a.get("group_name")  # есть и у asyncpg.Record, и у dict
        name = f"{a['full_name']} ({group})" if group else a["full_name"]
        if st.code == "overdue":
            overdue.append((name, -st.days_left))
        elif st.code == "used":
            used.append(name)
        elif st.code == "soon":
            soon.append((name, st.days_left))
        elif st.code == "none":
            never.append(name)

    if not (overdue or soon or never or used):
        return None

    def section(title: str, lines: list[str], limit: int = 25) -> str:
        shown = lines[:limit]
        rest = len(lines) - len(shown)
        text = f"{title} ({len(lines)}):\n" + "\n".join(f"• {line}" for line in shown)
        if rest:
            text += f"\n… и ещё {rest}"
        return text

    parts = [f"🔔 Проверка оплат на {fmt_date(on)}"]
    if overdue:
        overdue.sort(key=lambda x: -x[1])
        parts.append(section("🔴 Просрочено", [f"{n} — {d} дн." for n, d in overdue]))
    if soon:
        soon.sort(key=lambda x: x[1])
        parts.append(section("🟡 Скоро заканчивается",
                             [f"{n} — {'сегодня' if d == 0 else f'через {d} дн.'}" for n, d in soon]))
    if used:
        parts.append(section("🔴 Занятия по абонементу закончились", used))
    if never:
        parts.append(section("⚪ Нет ни одной оплаты", never))
    return "\n\n".join(parts)


# ---------- напоминания спортсменам и родителям ----------
CLIENT_WARN_DAYS = 3


def client_notice(a, on: date) -> tuple[str, str] | None:
    """Какое напоминание отправить спортсмену (или родителям): (ключ, текст) или None.

    Ключ привязан к текущему периоду, поэтому каждое напоминание уходит один раз:
    за 3 дня до конца, в день окончания/после него и когда закончились занятия."""
    st = athlete_status(a, on)
    name = a["full_name"]
    gym = a.get("gym_name") or "зале"
    if st.code in ("none", "frozen", "ok"):
        return None
    if st.code == "used":
        return (f"used:{a['last_payment']}",
                f"{name}: занятия по абонементу в «{gym}» закончились. "
                "Чтобы продолжить тренировки, оплатите новый абонемент.")
    if st.code == "overdue":
        return (f"over:{st.paid_until}",
                f"{name}: абонемент в «{gym}» закончился {fmt_date(st.paid_until)}. "
                "Пожалуйста, оплатите следующий месяц.")
    # soon
    if st.days_left is not None and st.days_left <= CLIENT_WARN_DAYS:
        when = "сегодня последний день" if st.days_left == 0 else f"осталось дней: {st.days_left}"
        return (f"soon:{st.paid_until}",
                f"{name}: абонемент в «{gym}» оплачен до {fmt_date(st.paid_until)} — {when}. "
                "Не забудьте продлить.")
    if st.visits_left is not None and st.visits_left <= WARN_VISITS:
        return (f"visits:{a['last_payment']}",
                f"{name}: в абонементе «{gym}» осталось занятий: {st.visits_left}.")
    return None


# ---------- тарифы ----------
TARIFF_KINDS = {"month": "абонемент на месяц", "single": "разовое занятие"}


def clean_tariff(body) -> tuple[str, str, int | None, Decimal | None]:
    name = " ".join(str(body.get("name") or "").split())
    if not name:
        raise ValidationError("Введите название тарифа")
    if len(name) > 60:
        raise ValidationError("Название длиннее 60 символов")
    kind = body.get("kind")
    if kind not in TARIFF_KINDS:
        raise ValidationError("Выберите вид тарифа")
    visits = clean_visits(body.get("visits")) if kind == "month" else None
    price = clean_amount(body.get("price"))
    return name, kind, visits, price


def clean_visits(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        visits = int(value)
    except (TypeError, ValueError):
        raise ValidationError("Число занятий должно быть целым")
    if not 1 <= visits <= 100:
        raise ValidationError("Число занятий — от 1 до 100")
    return visits


# ---------- подписка зала ----------
@dataclass(frozen=True)
class Plan:
    kind: str              # 'unlimited' — без ограничений, 'paid' — оплачено, 'free' — бесплатный
    until: date | None     # для 'paid' — последний оплаченный день
    limit: int | None      # сколько спортсменов можно в бесплатном тарифе
    athletes: int

    @property
    def can_add(self) -> bool:
        return self.kind != "free" or self.athletes < self.limit


def gym_plan(gym, on: date) -> Plan:
    """Тариф зала. Бесплатно — до config.free_athletes спортсменов; больше — по подписке.
    Если подписка закончилась, данные остаются, нельзя только добавлять новых сверх лимита."""
    athletes = gym["athletes_count"]
    if gym["free_forever"] or config.free_athletes <= 0:
        return Plan("unlimited", None, None, athletes)
    if gym["plan_until"] is not None and gym["plan_until"] >= on:
        return Plan("paid", gym["plan_until"], None, athletes)
    return Plan("free", gym["plan_until"], config.free_athletes, athletes)
