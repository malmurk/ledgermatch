"""The month-end report as a PDF."""

from __future__ import annotations

import io
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Flowable, LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from ledgermatch.domain.month_end import MonthEndReport, ReportItem
from ledgermatch.domain.text import clean_text

_LONGEST_CELL = 500  # a row must fit on one page
MOST_ROWS = 300  # for each list; two thousand rows would take half a minute
_FONTS = Path(__file__).parent / "fonts"
_BODY = ParagraphStyle("body", fontName="Report", fontSize=8.5, leading=11)
_NUMBER = ParagraphStyle("number", parent=_BODY, alignment=2)
_TITLE = ParagraphStyle("title", parent=_BODY, fontName="Report-Bold", fontSize=16, leading=22)
_HEADING = ParagraphStyle("heading", parent=_BODY, fontName="Report-Bold", fontSize=11, leading=18)


def report_to_pdf(report: MonthEndReport) -> bytes:
    pdfmetrics.registerFont(TTFont("Report", _FONTS / "DejaVuSans.ttf"))
    pdfmetrics.registerFont(TTFont("Report-Bold", _FONTS / "DejaVuSans-Bold.ttf"))
    title = f"{report.account_name}, {report.month}"
    status = "This month is locked." if report.locked else "This month is still open."
    stated = report.stated_closing
    statement = (
        f"The bank statement closes at {stated}."
        if stated
        else "No bank statement ends on the last day of this month."
    )
    result = " ".join(report.problems()) or "The report balances."
    rows = [[_text(words), _number(str(amount))] for words, amount in report.rows()]
    parts: list[Flowable] = [
        Paragraph(escape(title), _TITLE),
        Paragraph(escape(f"{status} {statement} {result}"), _BODY),
        Spacer(1, 6 * mm),
        LongTable(rows, colWidths=[110 * mm, 64 * mm], style=_lines()),
        *_items("Unmatched bank lines", report.unmatched_items),
        *_items("Small differences", report.difference_items),
    ]
    output = io.BytesIO()
    margin = 18 * mm
    SimpleDocTemplate(
        output, pagesize=A4, title=title, author="Ledgermatch",
        leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
    ).build(parts)  # fmt: skip
    return output.getvalue()


def _text(text: str) -> Paragraph:
    return Paragraph(escape(clean_text(text, _LONGEST_CELL)), _BODY)


def _number(text: str) -> Paragraph:
    return Paragraph(escape(text), _NUMBER)


def _lines() -> TableStyle:
    return TableStyle(
        [
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#c8c8c8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]
    )


def _items(title: str, items: tuple[ReportItem, ...]) -> list[Flowable]:
    heading = [Spacer(1, 6 * mm), Paragraph(f"{title} ({len(items)})", _HEADING)]
    if not items:
        return [*heading, _text("None.")]
    rows = [[_text("Date"), _text("Payer and text"), _text("Note"), _number("Amount")]]
    for item in items[:MOST_ROWS]:
        who = " / ".join(filter(None, (item.payer, item.text)))
        rows.append(
            [_text(str(item.booked_on)), _text(who), _text(item.note), _number(str(item.amount))]
        )
    widths = [22 * mm, 62 * mm, 58 * mm, 32 * mm]
    table = LongTable(rows, colWidths=widths, repeatRows=1, style=_lines())
    if len(items) <= MOST_ROWS:
        return [*heading, table]
    rest = f"These are the first {MOST_ROWS} of {len(items):,}. The XLSX holds all of them."
    return [*heading, table, Spacer(1, 3 * mm), _text(rest)]
