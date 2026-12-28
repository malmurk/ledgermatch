"""Reading files: numbers, dates, broken files, hostile files."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import PIL.Image
import pytest
from helpers import eur, nov
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.drawing.image import Image as Picture

from ledgermatch.domain.errors import ImportRefused
from ledgermatch.domain.statement import check_adds_up
from ledgermatch.importers.camt053 import read_camt053
from ledgermatch.importers.csv_statement import (
    ColumnProfile,
    parse_number,
    read_csv_statement,
)
from ledgermatch.importers.invoices import read_invoices

SAMPLES = Path(__file__).parent.parent / "samples"
PROFILE = ColumnProfile(date="Date", payer="Name", text="Text", amount="Amount", balance="Balance")


@pytest.mark.parametrize(
    ("text", "mark", "value"),
    [
        ("1,234.50", ".", "1234.50"), ("1.234,50", ",", "1234.50"), ("-7", ".", "-7"),
        ("1 234,50", ",", "1234.50"), ("12.00-", ".", "-12.00"), ("\u22125.00", ".", "-5.00"),
    ],
)  # fmt: skip
def test_numbers_as_banks_write_them(text: str, mark: str, value: str) -> None:
    assert parse_number(text, mark) == Decimal(value)


@pytest.mark.parametrize("text", ["12,50", "1,23,456", "", "abc", "1e5", "NaN", "1.2.3", "٣"])
def test_doubtful_numbers_are_refused(text: str) -> None:
    with pytest.raises(ValueError):
        parse_number(text, ".")


def read(text: str, profile: ColumnProfile = PROFILE, **balances: Decimal):  # type: ignore[no-untyped-def]
    return read_csv_statement(text.encode(), profile, "EUR", max_rows=100, **balances)


def test_csv_with_a_running_balance() -> None:
    made = read(
        "Date,Name,Text,Amount,Balance\n"
        "2026-11-02,Fern,INV-1,100.00,1100.00\n"
        "2026-11-03,Water,bill,-40.00,1060.00\n"
    )
    assert (made.opening, made.closing) == (eur("1000.00"), eur("1060.00"))
    assert (made.first_day, made.last_day) == (nov(2), nov(3))
    check_adds_up(made)


def test_csv_newest_first_with_two_amount_columns() -> None:
    profile = ColumnProfile(
        date="Tag", payer="Wer", text="Was", money_in="Haben", money_out="Soll", balance="Saldo",
        date_format="%d.%m.%Y", decimal_mark=",", delimiter=";", newest_first=True, skip_rows=1,
    )  # fmt: skip
    made = read(
        "Konto 1\nTag;Wer;Was;Haben;Soll;Saldo\n"
        "03.11.2026;Water;bill;;40,00;1.060,00\n02.11.2026;Fern;INV-1;100,00;;1.100,00\n",
        profile,
    )
    assert [x.amount for x in made.lines] == [eur("100.00"), eur("-40.00")]
    assert (made.opening, made.closing) == (eur("1000.00"), eur("1060.00"))


def test_csv_without_balances_must_be_told_them() -> None:
    profile = ColumnProfile(date="Date", payer="Name", text="Text", amount="Amount")
    text = "Date,Name,Text,Amount\n2026-11-02,Fern,INV-1,100.00\n"
    with pytest.raises(ImportRefused, match="opening and closing"):
        read(text, profile)
    assert read(text, profile, opening=Decimal(0), closing=Decimal(100)).closing == eur("100")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("Date,Name\n", "no column called Text, Amount, Balance"),
        ("Date,Name,Text,Amount,Balance\n02/11/2026,F,x,1.00,1.00\n", "Row 2"),
        ("Date,Name,Text,Amount,Balance\n2026-11-02,F,x,1.001,1.00\n", "more decimals"),
        ("Date,Name,Text,Amount,Balance\n" + "2026-11-02,F,x,1.00,1.00\n" * 101, "more than 100"),
    ],
)
def test_broken_csv_is_refused_with_the_reason(text: str, message: str) -> None:
    with pytest.raises(ImportRefused, match=message):
        read(text)


# camt.053


def test_camt053_sample() -> None:
    [made] = read_camt053((SAMPLES / "statement.xml").read_bytes(), max_rows=100)
    check_adds_up(made)
    assert made.account == "DE00123400005678"
    assert (made.opening, made.closing) == (eur("1000.00"), eur("1285.00"))
    assert [(x.amount, x.payer, x.text) for x in made.lines] == [
        (eur("100.00"), "Fern Books Ltd", "INV-20519"),
        (eur("150.00"), "Moss Tiles", "INV-20777 SENDER-7"),
        (eur("75.00"), "Lark Films", "INV-20778"),
        (eur("-40.00"), "City Water", "November bill"),
    ]


def test_a_newer_camt_version_with_nested_party_names() -> None:
    data = (SAMPLES / "statement.xml").read_text(encoding="utf-8")
    data = data.replace("camt.053.001.02", "camt.053.001.08")
    data = data.replace("<Nm>Fern Books Ltd</Nm>", "<Pty><Nm>Fern Books Ltd</Nm></Pty>")
    data = data.replace("<Sts>BOOK</Sts>", "<Sts><Cd>BOOK</Cd></Sts>")
    [made] = read_camt053(data.encode(), max_rows=100)
    assert made.lines[0].payer == "Fern Books Ltd" and len(made.lines) == 4


@pytest.mark.parametrize(
    "document_type",
    [
        '<!DOCTYPE x [<!ENTITY a "INV-"><!ENTITY trap "&a;&a;&a;">]>',
        '<!DOCTYPE x [<!ENTITY trap SYSTEM "file:///C:/Windows/win.ini">]>',
        '<!DOCTYPE x SYSTEM "http://127.0.0.1:9/x.dtd">',
    ],
)
def test_xml_entity_attack_is_refused(document_type: str) -> None:
    data = (SAMPLES / "statement.xml").read_text(encoding="utf-8")
    head, body = data.split("?>", 1)
    if "trap" in document_type:
        body = body.replace("INV-20519", "&trap;")
    with pytest.raises(ImportRefused, match="unsafe"):
        read_camt053(f"{head}?>{document_type}{body}".encode(), max_rows=100)


# Invoices


def workbook(*rows: tuple[object, ...]) -> bytes:
    made = Workbook()
    for row in (("Number", "Customer", "Issued_on", "Amount", "Currency"), *rows):
        made.worksheets[0].append(row)
    output = io.BytesIO()
    made.save(output)
    return output.getvalue()


def test_invoices_from_xlsx_have_exact_amounts() -> None:
    data = workbook(
        ("INV-1", "Fern", date(2026, 10, 1), 0.1 + 0.2, "EUR"),
        ("INV-2", "Fern", "2026-10-02", 19.99, "eur"),
    )
    made = read_invoices(data, "list.XLSX", max_rows=10)
    assert [i.amount for i in made] == [eur("0.30"), eur("19.99")]
    assert made[0].issued_on == date(2026, 10, 1)


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ("INV-1,Fern,2026-10-01,0,EUR", "more than zero"),
        ("INV-1,Fern,2026-10-01,NaN,EUR", "finite"),
        ("INV-1,Fern,2026-10-01,ten,EUR", "Row 2"),
        (",Fern,2026-10-01,10,EUR", "empty"),
        ("INV-1,Fern,01.10.2026,10,EUR", "Row 2"),
    ],
)
def test_broken_invoices_are_refused(row: str, message: str) -> None:
    data = f"number,customer,issued_on,amount,currency\n{row}\n".encode()
    with pytest.raises(ImportRefused, match=message):
        read_invoices(data, "list.csv", max_rows=10)


def test_a_file_that_is_no_workbook_is_refused() -> None:
    with pytest.raises(ImportRefused):
        read_invoices(b"PK not really", "list.xlsx", max_rows=10)


NAMES = "http://schemas.openxmlformats.org"
WORKSHEET = f'Type="{NAMES}/officeDocument/2006/relationships/worksheet"'
CHART_SHEET = WORKSHEET.replace("worksheet", "chartsheet")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """What Pillow was asked to open."""
    asked: list[object] = []
    real = PIL.Image.open

    def watched(file: Any, *rest: Any, **named: Any) -> Any:
        asked.append(file)
        return real(file, *rest, **named)

    monkeypatch.setattr(PIL.Image, "open", watched)
    return asked


def picture() -> Picture:
    output = io.BytesIO()
    PIL.Image.new("RGB", (4, 4), "red").save(output, "PNG")
    return Picture(output)


def with_chart_sheet(
    part: str, relation: str = CHART_SHEET, book: str = "xl/workbook.xml"
) -> bytes:
    """An invoice list and a chart sheet with a picture, stored under the name `part`."""
    made, written, result = Workbook(), io.BytesIO(), io.BytesIO()
    made.active.append(["number", "customer", "issued_on", "amount", "currency"])
    made.active.append(["INV-1", "Fern", "2026-10-01", 10, "EUR"])
    made.create_sheet("Chart").add_image(picture(), "A1")
    made.save(written)

    def beside(name: str) -> str:
        folder, _, file = name.rpartition("/")
        return f"{folder}/_rels/{file}.rels"

    sheet, old_book = "xl/worksheets/sheet2.xml", "xl/workbook.xml"
    moved = {
        sheet: part,
        beside(sheet): beside(part),
        old_book: book,
        beside(old_book): beside(book),
    }
    kind = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    with zipfile.ZipFile(written) as old, zipfile.ZipFile(result, "w") as new:
        for name in old.namelist():
            data = old.read(name)
            if name == sheet:
                data = (
                    f'<chartsheet xmlns="{NAMES}/spreadsheetml/2006/main" '
                    f'xmlns:r="{NAMES}/officeDocument/2006/relationships"><sheetViews>'
                    '<sheetView workbookViewId="0"/></sheetViews><drawing r:id="rId1"/></chartsheet>'
                ).encode()
            elif name == beside(old_book):
                before = f'{WORKSHEET} Target="/{sheet}"'.encode()
                assert before in data
                data = data.replace(before, f'{relation} Target="/{part}"'.encode())
            elif name == "[Content_Types].xml":
                data = data.replace(
                    f'/{sheet}" ContentType="{kind}worksheet+xml'.encode(),
                    f'/{part}" ContentType="{kind}chartsheet+xml'.encode(),
                ).replace(f"/{old_book}".encode(), f"/{book}".encode())
            new.writestr(moved.get(name, name), data)
    return result.getvalue()


def check_refused_unopened(data: bytes, opened: list[object]) -> None:
    opened.clear()  # writing the file opened the picture
    refusal = ""
    try:
        read_invoices(data, "list.xlsx", max_rows=10)
    except ImportRefused as error:
        refusal = str(error)
    assert opened == [], "Pillow opened a picture of the visitor"
    assert "Delete the chart sheet" in refusal


def test_a_picture_on_a_chart_sheet_is_never_opened(opened: list[object]) -> None:
    check_refused_unopened(with_chart_sheet("xl/chartsheets/sheet1.xml"), opened)


@pytest.mark.parametrize(
    "place",
    [
        {"part": "xl/worksheets/sheet2.xml"},
        {"part": "notes/readme.bin"},
        {"part": "xl/worksheets/sheet2.xml", "relation": 'type="chartsheet"'},
        {"part": "xl/worksheets/sheet2.xml", "relation": CHART_SHEET.replace("chart", "&#99;hart")},
        {"part": "xl/worksheets/sheet2.xml", "book": "odd/place.xml"},
    ],
    ids=["as a worksheet", "outside xl", "short type", "escaped type", "workbook moved"],
)
def test_a_hidden_chart_sheet_is_refused_too(opened: list[object], place: dict[str, str]) -> None:
    check_refused_unopened(with_chart_sheet(**place), opened)


def test_a_chart_and_a_picture_beside_the_invoices_do_no_harm(opened: list[object]) -> None:
    book, output = Workbook(), io.BytesIO()
    sheet = book.active
    sheet.append(["number", "customer", "issued_on", "amount", "currency"])
    sheet.append(["INV-1", "Fern", "2026-10-01", 10, "EUR"])
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=4, min_row=1, max_row=2), titles_from_data=True)
    sheet.add_chart(chart, "H1")
    sheet.add_image(picture(), "H20")
    book.save(output)
    opened.clear()  # writing the file opened the picture
    [made] = read_invoices(output.getvalue(), "list.xlsx", max_rows=10)
    assert (made.number, made.amount) == ("INV-1", eur("10"))
    assert opened == []
