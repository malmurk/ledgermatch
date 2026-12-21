"""The month-end report as an Excel workbook."""

from __future__ import annotations

import io

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from ledgermatch.domain.month_end import MonthEndReport, ReportItem
from ledgermatch.domain.text import LONGEST_TEXT, clean_text

_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def safe_text(text: str) -> str:
    """Stop a spreadsheet from running text as a formula.

    Example: a payer called "=HYPERLINK(...)" is written as "'=HYPERLINK(...)".
    """
    text = clean_text(text, LONGEST_TEXT)
    return "'" + text if text.startswith(_FORMULA_STARTS) else text


def report_to_xlsx(report: MonthEndReport) -> bytes:
    workbook = Workbook()
    summary: Worksheet = workbook.create_sheet("Summary", 0)
    del workbook["Sheet"]
    summary.append([safe_text(report.account_name), str(report.month)])
    summary.append(["Status", "Locked" if report.locked else "Open"])
    summary.append([])
    for words, amount in report.rows():
        summary.append([words, amount.amount, amount.currency])
    summary.append([])
    stated = report.stated_closing
    summary.append(["Closing on the bank statement", stated.amount if stated else "no statement"])
    problems = report.problems()
    summary.append(["Check", "The report balances" if not problems else "; ".join(problems)])
    summary["A1"].font = Font(bold=True, size=14)
    summary.column_dimensions["A"].width = 34
    summary.column_dimensions["B"].width = 18
    for row in summary["B4":"B11"]:
        row[0].number_format = "#,##0.00"
    _write_items(workbook.create_sheet("Unmatched"), report.unmatched_items)
    _write_items(workbook.create_sheet("Differences"), report.difference_items)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _write_items(sheet: Worksheet, items: tuple[ReportItem, ...]) -> None:
    sheet.append(["Date", "Amount", "Currency", "Payer", "Text", "Note"])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for item in items:
        texts = [safe_text(text) for text in (item.payer, item.text, item.note)]
        sheet.append([item.booked_on, item.amount.amount, item.amount.currency, *texts])
        sheet.cell(sheet.max_row, 2).number_format = "#,##0.00"
    for column, width in zip("ABCDEF", (12, 14, 9, 34, 44, 60), strict=True):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A2"
