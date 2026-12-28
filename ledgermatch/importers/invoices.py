"""Open invoices as CSV or XLSX, with fixed column names."""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook
from openpyxl.packaging.relationship import RelationshipList
from openpyxl.xml.functions import fromstring

from ledgermatch.domain.errors import ImportRefused, InvalidRequest
from ledgermatch.domain.money import Money
from ledgermatch.domain.month_end import check_day
from ledgermatch.domain.text import reference_key
from ledgermatch.importers.csv_statement import decode, limited

REQUIRED = ("number", "customer", "issued_on", "amount", "currency")
OPTIONAL = ("payout_batch",)
_LONGEST_FORMAT = 1_000  # one tag of the styles; Excel allows 255 characters for a number format
_LONGEST_TEXT = 33_000  # one text; Excel allows 32,767 characters in a cell
_MOST_STYLES = 5_000  # tags in the styles, for each of which openpyxl may search a number format
_TAGS_PER_ROW = 120  # a cell is two tags with a start and an end, so this is 30 cells
_MAX_COLUMNS = 50


@dataclass(frozen=True, slots=True)
class NewInvoice:
    number: str
    customer: str
    issued_on: date
    amount: Money
    payout_batch: str = ""


def read_invoices(data: bytes, filename: str, *, max_rows: int) -> list[NewInvoice]:
    """Read an invoice list. The columns are number, customer, issued_on, amount, currency
    and, if wanted, payout_batch. Dates look like 2026-11-03 and amounts like 1234.50.
    """
    is_xlsx = filename.lower().endswith(".xlsx")
    rows = limited(_xlsx_rows(data, max_rows) if is_xlsx else _csv_rows(data), max_rows)
    header = [str(cell or "").strip().lower() for cell in next(rows, ())]
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        raise ImportRefused(f"The file has no column called {', '.join(missing)}")
    return _read_rows(header, rows)


def _read_rows(header: list[str], rows: Iterator[Sequence[object]]) -> list[NewInvoice]:
    result: list[NewInvoice] = []
    for number, row in enumerate(rows, start=2):
        if not any(cell not in (None, "") for cell in row):
            continue
        try:
            result.append(_read_row(dict(zip(header, row, strict=False))))
        except (ValueError, InvalidOperation, InvalidRequest) as error:
            raise ImportRefused(f"Row {number}: {error or 'the amount is not a number'}") from None
    return result


def _csv_rows(data: bytes) -> Iterator[Sequence[object]]:
    return iter(csv.reader(io.StringIO(decode(data, "utf-8-sig"))))


def _xlsx_rows(data: bytes, max_rows: int) -> Iterator[Sequence[object]]:
    """Rows of the first sheet. The size is checked first, because a small zip can unpack huge."""
    unpacked = 10_000_000 + 2_000 * max_rows
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > unpacked:
                raise ImportRefused("The workbook is too large when unpacked")
            _check_tags(archive, 100_000 + _TAGS_PER_ROW * max_rows)
            _check_chart_sheets(archive, unpacked)
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        # One row more than allowed, so that `limited` notices it. Without these limits one cell
        # in the last row makes openpyxl produce a million empty rows.
        sheet = workbook.worksheets[0]
        yield from sheet.iter_rows(values_only=True, max_row=max_rows + 2, max_col=_MAX_COLUMNS)
    except (ImportRefused, MemoryError):
        raise
    except Exception:  # noqa: BLE001  (a damaged workbook fails anywhere inside openpyxl)
        raise ImportRefused("The file is not a readable XLSX workbook") from None


def _check_tags(archive: zipfile.ZipFile, most: int) -> None:
    """Count the tags in the workbook. Reading takes as long as there are tags, used or not.

    A tag or text far longer than Excel writes them is refused too: openpyxl needs half a minute
    for one number format of 250,000 characters.
    """
    tags = 0
    for item in archive.infolist():
        is_xml = item.filename.lower().endswith(".xml")
        is_style = "style" in item.filename.lower()
        longest, styles = _LONGEST_FORMAT if is_style else _LONGEST_TEXT, 0
        open_piece = b""  # what follows the last tag so far
        with archive.open(item) as file:
            while part := file.read(1_000_000):
                tags += part.count(b"<")
                if tags > most:
                    raise ImportRefused("The workbook has too many cells. Keep one plain table")
                styles += part.count(b"<") if is_style else 0
                if styles > _MOST_STYLES:
                    raise ImportRefused("The workbook has too many formats. Keep one plain table")
                first, *others = part.split(b"<") if is_xml else [b""]
                pieces = [open_piece + first, *others]
                if any(len(piece) > longest for piece in pieces):
                    raise ImportRefused("The workbook holds a text or format that is too long")
                open_piece = pieces[-1]


def _check_chart_sheets(archive: zipfile.ZipFile, most: int) -> None:
    """Refuse a chart sheet: openpyxl opens the pictures on it with Pillow, even with read_only.

    The names of the parts say nothing. openpyxl goes by the type of the relationship, so the
    relationships are read here with its own reader, wherever they are in the file.
    """
    for item in archive.infolist():
        if not item.filename.endswith(".rels"):
            continue
        with archive.open(item) as file:
            content = file.read(most + 1)
        if len(content) > most:
            raise ImportRefused("The workbook is too large when unpacked")
        try:
            relationships = RelationshipList.from_tree(fromstring(content))
        except TypeError:  # openpyxl goes on without these relationships
            continue
        if any("chartsheet" in relationship.Type for relationship in relationships):
            raise ImportRefused(
                "The workbook has a chart sheet, which is a sheet that holds only a chart. Delete "
                "the chart sheet, or save the sheet with the invoices as its own file"
            )


def _read_row(row: dict[str, object]) -> NewInvoice:
    def text(name: str) -> str:
        value = row.get(name)
        return "" if value is None else str(value).strip()

    if not reference_key(text("number")) or not text("customer"):
        raise ValueError("the number or the customer is empty")
    if not all(text(name).isprintable() for name in ("number", "customer", "payout_batch")):
        raise ValueError("the number, customer or payout batch holds a control character")
    if len(text("number")) > 64 or len(text("customer")) > 255 or len(text("payout_batch")) > 64:
        raise ValueError("the number, customer or payout batch is too long")
    amount = Money(_exact(row.get("amount")), text("currency").upper())
    if amount.amount <= 0:
        raise ValueError("the amount must be more than zero")
    return NewInvoice(
        number=text("number"),
        customer=text("customer"),
        issued_on=check_day(_day(row.get("issued_on"))),
        amount=amount,
        payout_batch=text("payout_batch"),
    )


def _exact(value: object) -> Decimal:
    """An amount without rounding errors.

    Example: Excel stores 0.1 + 0.2 as 0.30000000000000004; six decimals give back 0.3.
    """
    if isinstance(value, float):
        return Decimal(f"{value:.6f}")
    return Decimal(str(value).strip())


def _day(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())
