"""Выгрузка данных зала в Excel (.xlsx). Группы не смешиваются: у каждой группы свой лист —
сначала её спортсмены, ниже оплаты этой группы. Первый лист «Сводка» — итоги по группам.

Даты записываются текстом «ДД.ММ.ГГГГ»: просмотрщик файлов на iPhone (в том числе внутри
Telegram) неправильно показывает ячейки-даты с форматом Excel, а текст выглядит одинаково везде.
"""
import re
from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import service
from i18n import tr

STATUS_NAMES = {
    "overdue": "Просрочено", "soon": "Скоро заканчивается",
    "ok": "Оплачено", "frozen": "Заморожен", "none": "Нет оплат",
}
HEADER_FONT = Font(bold=True)
TITLE_FONT = Font(bold=True, size=13)
HEADER_FILL = PatternFill("solid", fgColor="E8EEF5")
MONEY_FORMAT = "#,##0"
WIDTHS = [30, 20, 13, 13, 14, 12]
NO_GROUP = "Без группы"


def _d(value: date | None) -> str:
    return value.strftime("%d.%m.%Y") if value else ""


def _safe(ws) -> None:
    for row in ws.iter_rows():
        for cell in row:
            if cell.data_type == "f":
                # ФИО или группа вида «=HYPERLINK(…)» — это текст, а не формула: иначе любой,
                # кто вводит данные, мог бы подсунуть формулу в Excel владельца
                cell.data_type = "s"
            elif isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                cell.alignment = Alignment(horizontal="right")


def _header(ws, values: list[str]) -> None:
    ws.append(values)
    for cell in ws[ws.max_row]:
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL


def _sheet_title(name: str, used: set[str]) -> str:
    """Название листа Excel: до 31 символа, без []:*?/\\ и без повторов."""
    base = re.sub(r"[\[\]:*?/\\]", " ", name).strip()[:31] or "Группа"
    title, n = base, 2
    while title.lower() in used:
        suffix = f" ({n})"
        title, n = base[:31 - len(suffix)] + suffix, n + 1
    used.add(title.lower())
    return title


def build_workbook(*, gym_name: str, currency: str, on: date, groups, athletes, payments,
                   with_ungrouped: bool = True, lang: str = "ru") -> bytes:
    """groups — [(id, название)] групп, которые попадут в файл (тренеру — только его)."""
    t = lambda text, **kw: tr(lang, text, **kw)  # noqa: E731
    blocks = [(gid, name) for gid, name in groups]
    if with_ungrouped and any(a["group_id"] is None for a in athletes):
        blocks.append((None, t(NO_GROUP)))

    wb = Workbook()
    summary = wb.active
    summary.title = t("Сводка")
    summary.append([f"{gym_name} — {service.fmt_date(on)}"])
    summary["A1"].font = TITLE_FONT
    summary.append([])
    _header(summary, [t("Группа"), t("Спортсменов"), t("Должников"), t("Без оплат"),
                      t("Оплат в этом месяце"), t("Сумма, {currency}", currency=currency)])
    month_start = on.replace(day=1)
    used = {summary.title.lower()}

    for gid, name in blocks:
        people = [a for a in athletes if a["group_id"] == gid]
        pays = [p for p in payments if p["group_id"] == gid]
        statuses = [service.athlete_status(a, on) for a in people]
        month_pays = [p for p in pays if p["paid_on"] >= month_start]
        summary.append([
            name, len(people), sum(s.code == "overdue" for s in statuses), sum(s.code == "none" for s in statuses),
            len(month_pays), float(sum(p["amount"] or 0 for p in month_pays)),
        ])

        ws = wb.create_sheet(_sheet_title(name, used))
        ws.append([name])
        ws["A1"].font = TITLE_FONT
        ws.append([])
        _header(ws, [t("ФИО"), t("Статус"), t("Оплачено до"), t("Дней осталось"), t("Дата рождения")])
        for a, st in sorted(zip(people, statuses), key=lambda x: x[0]["full_name"].lower()):
            ws.append([a["full_name"], t(STATUS_NAMES.get(st.code, st.code)), _d(st.paid_until),
                       st.days_left if st.days_left is not None else "", _d(a["birth_date"])])
        if not people:
            ws.append([t("Спортсменов нет")])
        ws.append([])
        ws.append([t("Оплаты")])
        ws[ws.max_row][0].font = TITLE_FONT
        _header(ws, [t("ФИО"), t("Дата оплаты"), t("Месяц с"), t("Месяц по"), "", t("Сумма, {currency}", currency=currency)])
        for p in pays:
            ws.append([p["full_name"], _d(p["paid_on"]),
                       _d(p["period_start"]) if p["kind"] == "month" else t("разовое"),
                       _d(service.add_months(p["period_start"], service.PAID_MONTHS)) if p["kind"] == "month" else "",
                       "", float(p["amount"]) if p["amount"] is not None else None])
            ws.cell(ws.max_row, 6).number_format = MONEY_FORMAT
        if not pays:
            ws.append([t("Оплат нет")])
        for i, width in enumerate(WIDTHS, start=1):
            ws.column_dimensions[get_column_letter(i)].width = width
        ws.freeze_panes = "A4"
        _safe(ws)

    if not blocks:
        summary.append([t("Групп нет")])
    for i, width in enumerate([30, 14, 12, 12, 20, 14], start=1):
        summary.column_dimensions[get_column_letter(i)].width = width
    for (cell,) in summary.iter_rows(min_row=4, min_col=6, max_col=6):
        cell.number_format = MONEY_FORMAT
    _safe(summary)

    wb.properties.title = f"{gym_name} — {service.fmt_date(on)}"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
