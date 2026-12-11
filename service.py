"""Бизнес-логика: статусы оплат, проверка ввода, тексты напоминаний.

Здесь нет ни Telegram, ни HTTP, ни SQL, поэтому логику легко тестировать.
"""
import calendar
from dataclasses import dataclass
from datetime import date, datetime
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
class PaymentStatus:
    code: str              # 'none' | 'overdue' | 'soon' | 'ok'
    paid_until: date | None
    days_left: int | None  # < 0 — сколько дней просрочено


def payment_status(last_payment: date | None, on: date) -> PaymentStatus:
    if last_payment is None:
        return PaymentStatus("none", None, None)
    paid_until = add_months(last_payment, PAID_MONTHS)
    days_left = (paid_until - on).days
    if days_left < 0:
        code = "overdue"
    elif days_left <= WARN_DAYS:
        code = "soon"
    else:
        code = "ok"
    return PaymentStatus(code, paid_until, days_left)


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


# ---------- форматирование ----------
def fmt_date(d: date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def build_reminder_text(athletes, on: date) -> str | None:
    """Текст напоминания для администратора или None, если всё оплачено."""
    overdue, soon, never = [], [], []
    for a in athletes:
        st = payment_status(a["last_payment"], on)
        group = a.get("group_name")  # есть и у asyncpg.Record, и у dict
        name = f"{a['full_name']} ({group})" if group else a["full_name"]
        if st.code == "overdue":
            overdue.append((name, -st.days_left))
        elif st.code == "soon":
            soon.append((name, st.days_left))
        elif st.code == "none":
            never.append(name)

    if not (overdue or soon or never):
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
    if never:
        parts.append(section("⚪ Нет ни одной оплаты", never))
    return "\n\n".join(parts)
