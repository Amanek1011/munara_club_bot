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
    """Ошибка ввода, текст показывается пользователю. Текст — шаблон с подстановками {…}: сервер
    переводит его на язык пользователя (см. i18n.tr), str(e) — готовый русский текст."""

    def __init__(self, template: str, **kw):
        super().__init__(template.format(**kw) if kw else template)
        self.template, self.kw = template, kw


def _L(text: str):
    from i18n import L
    return L(text)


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
    code: str              # 'none' | 'overdue' | 'soon' | 'ok' | 'frozen'
    paid_until: date | None
    days_left: int | None  # < 0 — сколько дней просрочено
    freeze: Freeze | None = None  # текущая или запланированная заморозка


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


def payment_status(last_payment: date | None, on: date, freezes=()) -> PaymentStatus:
    if last_payment is None:
        return PaymentStatus("none", None, None)
    until = paid_until(last_payment, freezes, on)
    freeze = current_freeze(last_payment, freezes, on)
    days_left = (until - on).days
    if freeze is not None and freeze.is_active(on):
        code = "frozen"
    elif days_left < 0:
        code = "overdue"
    elif days_left <= WARN_DAYS:
        code = "soon"
    else:
        code = "ok"
    return PaymentStatus(code, until, days_left, freeze)


def athlete_status(a, on: date) -> PaymentStatus:
    """Статус по строке спортсмена из базы (dict или asyncpg.Record)."""
    get = a.get if hasattr(a, "get") else (lambda k, d=None: a[k] if k in a.keys() else d)
    return payment_status(a["last_payment"], on, get("freezes", ()) or ())


class NeedsConfirm(ValidationError):
    """Действие допустимо, но похоже на ошибку — приложение спросит подтверждение и повторит с force."""


# «Оплатил» спрашивает подтверждение, если оплату этого спортсмена отметили меньше столько минут
# назад или уже оплачено больше чем на столько дней вперёд
RECENT_PAYMENT_MINUTES = 10
PAID_AHEAD_DAYS = 7


# Если спортсмен не платил дольше этого срока (вернулся после перерыва), новый месяц
# считается со дня оплаты, а не продолжает старый цикл
RESTART_AFTER_DAYS = 14


def renew_start(paid_until_date: date | None, on: date) -> date:
    """С какого дня начнётся месяц при нажатии «Оплатил»."""
    if paid_until_date is None or (on - paid_until_date).days > RESTART_AFTER_DAYS:
        return on
    return paid_until_date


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
            raise ValidationError("Заморозка не может быть дольше {n} дней", n=MAX_FREEZE_DAYS)
    if start < last_payment:
        raise ValidationError("Заморозка должна начинаться не раньше начала оплаченного месяца ({date})",
                              date=fmt_date(last_payment))
    until = paid_until(last_payment, freezes, on)
    if start > until:
        raise ValidationError("Абонемент закончился {date} — заморозить можно только оплаченный период",
                              date=fmt_date(until))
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
        raise ValidationError("ФИО длиннее {n} символов", n=MAX_NAME_LEN)
    return name


def parse_date(value, field: str, *, required: bool = True) -> date | None:
    """Принимает дату в формате ISO (ГГГГ-ММ-ДД), как её отдаёт <input type=date>."""
    if value in (None, ""):
        if required:
            raise ValidationError("Укажите {field}", field=_L(field))
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError("Неверная {field}", field=_L(field))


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
        raise ValidationError("Название длиннее {n} символов", n=MAX_GROUP_LEN)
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


def clean_telegram_id(value) -> int:
    """Telegram ID — положительное число (его можно узнать, например, у @userinfobot)."""
    try:
        user_id = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError("Telegram ID — это число, например 123456789")
    if not 1 <= user_id < 10 ** 15:
        raise ValidationError("Telegram ID — это число, например 123456789")
    return user_id


def clean_staff_name(value) -> str:
    name = " ".join(str(value or "").split())
    if len(name) < 2:
        raise ValidationError("Введите имя сотрудника")
    if len(name) > 100:
        raise ValidationError("Имя длиннее 100 символов")
    return name


MAX_GYM_LEN = 80
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def clean_gym_name(value) -> str:
    if not isinstance(value, str) or not " ".join(value.split()):
        raise ValidationError("Введите название зала")
    name = " ".join(value.split())
    if len(name) < 2:
        raise ValidationError("Название зала слишком короткое")
    if len(name) > MAX_GYM_LEN:
        raise ValidationError("Название длиннее {n} символов", n=MAX_GYM_LEN)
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


WEEKDAY_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def weekdays_text(days, lang: str = "ru") -> str:
    """[0, 2, 4] → «Пн, Ср, Пт»; все семь дней → «каждый день»."""
    from i18n import tr
    days = sorted(set(days))
    return tr(lang, "каждый день") if len(days) == 7 else ", ".join(tr(lang, WEEKDAY_SHORT[d]) for d in days)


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


def _days(n: int, lang: str = "ru") -> str:
    """1 день, 2 дня, 5 дней (по-кыргызски — «5 күн»)."""
    n = abs(n)
    if lang == "ky":
        return f"{n} күн"
    if n % 10 == 1 and n % 100 != 11:
        word = "день"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "дня"
    else:
        word = "дней"
    return f"{n} {word}"


NO_GROUP = "Без группы"
REMINDER_MAX_CHARS = 3800  # лимит сообщения Telegram — 4096


def build_reminder_text(athletes, on: date, lang: str = "ru", gym: str | None = None) -> str | None:
    """Текст напоминания для сотрудников (HTML для Telegram) или None, если всё оплачено.

    Короткие строки, чтобы на телефоне каждая помещалась в одну строку:
        🔔 Зал · 18.12
        🔴 24 должника · 🟡 2 скоро

        Группа          (жирным)
        🔴 Фамилия Имя — 77 дн
        🟡 Фамилия Имя — ещё 2 дн
    В группе сначала самые большие долги."""
    from html import escape
    from i18n import tr
    groups: dict[str, list[tuple[int, int, str]]] = {}
    counts = {"overdue": 0, "soon": 0, "none": 0}
    for a in athletes:
        # Замороженные (code 'frozen') в напоминание не попадают
        st = athlete_status(a, on)
        name = escape(a["full_name"])
        if st.code == "overdue":
            line = (0, st.days_left, f"🔴 {name} — {tr(lang, '{n} дн', n=-st.days_left)}")
        elif st.code == "soon":
            left = tr(lang, "сегодня") if st.days_left == 0 else tr(lang, "ещё {n} дн", n=st.days_left)
            line = (1, st.days_left, f"🟡 {name} — {left}")
        elif st.code == "none":
            line = (2, 0, f"⚪ {name} — {tr(lang, 'нет оплат')}")
        else:
            continue
        counts[st.code] += 1
        groups.setdefault(a.get("group_name") or NO_GROUP, []).append(line)  # .get есть и у Record

    if not groups:
        return None

    summary = []
    if counts["overdue"]:
        summary.append(tr(lang, "🔴 {n} должн.", n=counts["overdue"]))
    if counts["soon"]:
        summary.append(tr(lang, "🟡 {n} скоро", n=counts["soon"]))
    if counts["none"]:
        summary.append(tr(lang, "⚪ {n} без оплат", n=counts["none"]))
    title = f"<b>{escape(gym)}</b> · " if gym else tr(lang, "Оплаты") + " · "
    text = f"🔔 {title}{on.strftime('%d.%m')}\n" + " · ".join(summary)

    # Группы по алфавиту, «Без группы» — в конце
    order = sorted(groups, key=lambda g: (g == NO_GROUP, g.lower()))
    left_out = 0
    for name in order:
        lines = [line for _, _, line in sorted(groups[name])]
        group_title = tr(lang, NO_GROUP) if name == NO_GROUP else escape(name)
        block = f"\n\n<b>{group_title}</b>\n" + "\n".join(lines)
        if left_out or len(text) + len(block) > REMINDER_MAX_CHARS:
            left_out += len(lines)
            continue
        text += block
    if left_out:
        text += "\n\n" + tr(lang, "… и ещё {n} — полный список в приложении", n=left_out)
    return text


# ---------- напоминания спортсменам и родителям ----------
CLIENT_WARN_DAYS = 3


def client_notice(a, on: date, lang: str = "ru") -> tuple[str, str] | None:
    """Какое напоминание отправить спортсмену (или родителям): (ключ, текст) или None.

    Ключ привязан к текущему периоду, поэтому каждое напоминание уходит один раз:
    за 3 дня до конца и в день окончания/после него."""
    from i18n import tr
    st = athlete_status(a, on)
    name = a["full_name"]
    gym = a.get("gym_name") or ""
    if st.code in ("none", "frozen", "ok"):
        return None
    if st.code == "overdue":
        return (f"over:{st.paid_until}",
                tr(lang, "{name}: абонемент в «{gym}» закончился {date}. Пожалуйста, оплатите следующий месяц.",
                   name=name, gym=gym, date=fmt_date(st.paid_until)))
    # soon
    if st.days_left is not None and st.days_left <= CLIENT_WARN_DAYS:
        when = (tr(lang, "сегодня последний день") if st.days_left == 0
                else tr(lang, "осталось дней: {n}", n=st.days_left))
        return (f"soon:{st.paid_until}",
                tr(lang, "{name}: абонемент в «{gym}» оплачен до {date} — {when}. Не забудьте продлить.",
                   name=name, gym=gym, date=fmt_date(st.paid_until), when=when))
    return None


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
