"""Выгрузка данных зала в Excel (.xlsx): спортсмены, оплаты, посещения."""
from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

import service

STATUS_NAMES = {
    "overdue": "Просрочено", "used": "Занятия закончились", "soon": "Скоро заканчивается",
    "ok": "Оплачено", "frozen": "Заморожен", "none": "Нет оплат",
}
HEADER_FONT = Font(bold=True)
HEADER_FILL = PatternFill("solid", fgColor="E8EEF5")
DATE_FORMAT = "DD.MM.YYYY"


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
    for col in ws.iter_cols(min_row=2):
        for cell in col:
            if isinstance(cell.value, date):
                cell.number_format = DATE_FORMAT
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


def build_workbook(*, gym_name: str, currency: str, on: date, athletes, payments, attendance) -> bytes:
    wb = Workbook()
    athlete_rows = []
    for a in athletes:
        st = service.athlete_status(a, on)
        athlete_rows.append([
            a["full_name"], a["group_name"] or "", STATUS_NAMES.get(st.code, st.code),
            st.paid_until, st.days_left,
            st.visits_left if st.visits_left is not None else "",
            a["birth_date"],
        ])
    _sheet(wb, "Спортсмены",
           ["ФИО", "Группа", "Статус", "Оплачено до", "Дней осталось", "Занятий осталось", "Дата рождения"],
           athlete_rows, [32, 24, 22, 14, 14, 16, 14], first=True)

    _sheet(wb, "Оплаты",
           ["Дата оплаты", "ФИО", "Группа", "Вид", "Тариф", "Месяц с", "Месяц по", "Занятий", f"Сумма, {currency}"],
           [[p["paid_on"], p["full_name"], p["group_name"] or "",
             "разовое" if p["kind"] == "single" else "абонемент", p["tariff_name"] or "",
             p["period_start"] if p["kind"] == "month" else None,
             service.add_months(p["period_start"], service.PAID_MONTHS) if p["kind"] == "month" else None,
             p["visits"] if p["visits"] is not None else "",
             float(p["amount"]) if p["amount"] is not None else None]
            for p in payments],
           [14, 32, 24, 12, 22, 12, 12, 10, 14])

    _sheet(wb, "Посещения (90 дней)", ["Дата", "ФИО", "Группа"],
           [[v["day"], v["full_name"], v["group_name"] or ""] for v in attendance], [14, 32, 24])

    wb.properties.title = f"{gym_name} — {service.fmt_date(on)}"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
