"""Выгрузка данных зала в Excel (.xlsx): спортсмены и оплаты.

Даты записываются текстом «ДД.ММ.ГГГГ»: просмотрщик файлов на iPhone (в том числе внутри
Telegram) неправильно показывает ячейки-даты с форматом Excel, а текст выглядит одинаково везде.
"""
from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import service

STATUS_NAMES = {
    "overdue": "Просрочено", "soon": "Скоро заканчивается",
    "ok": "Оплачено", "frozen": "Заморожен", "none": "Нет оплат",
}
HEADER_FONT = Font(bold=True)
HEADER_FILL = PatternFill("solid", fgColor="E8EEF5")
MONEY_FORMAT = "#,##0"


def _d(value: date | None) -> str:
    return value.strftime("%d.%m.%Y") if value else ""


def _sheet(wb: Workbook, title: str, headers: list[str], rows, widths: list[int], first: bool = False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title
    ws.append(headers)
    for cell in ws[1]:
        cell.font, cell.fill = HEADER_FONT, HEADER_FILL
    for row in rows:
        ws.append(row)
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                cell.alignment = Alignment(horizontal="right")
            elif cell.data_type == "f":
                # ФИО или группа вида «=HYPERLINK(…)» — это текст, а не формула: иначе любой,
                # кто вводит данные, мог бы подсунуть формулу в Excel владельца
                cell.data_type = "s"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


def build_workbook(*, gym_name: str, currency: str, on: date, athletes, payments) -> bytes:
    wb = Workbook()
    athlete_rows = []
    for a in athletes:
        st = service.athlete_status(a, on)
        athlete_rows.append([
            a["full_name"], a["group_name"] or "", STATUS_NAMES.get(st.code, st.code),
            _d(st.paid_until), st.days_left if st.days_left is not None else "", _d(a["birth_date"]),
        ])
    _sheet(wb, "Спортсмены", ["ФИО", "Группа", "Статус", "Оплачено до", "Дней осталось", "Дата рождения"],
           athlete_rows, [30, 22, 20, 13, 13, 14], first=True)

    ws = _sheet(
        wb, "Оплаты", ["Дата оплаты", "ФИО", "Группа", "Месяц с", "Месяц по", f"Сумма, {currency}"],
        [[_d(p["paid_on"]), p["full_name"], p["group_name"] or "",
          _d(p["period_start"]) if p["kind"] == "month" else "разовое",
          _d(service.add_months(p["period_start"], service.PAID_MONTHS)) if p["kind"] == "month" else "",
          float(p["amount"]) if p["amount"] is not None else None]
         for p in payments],
        [13, 30, 22, 13, 13, 12],
    )
    for (cell,) in ws.iter_rows(min_row=2, min_col=6, max_col=6):
        cell.number_format = MONEY_FORMAT

    wb.properties.title = f"{gym_name} — {service.fmt_date(on)}"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
