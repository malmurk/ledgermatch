"""Bank statements as CSV. A column profile says how one bank writes its files."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from ledgermatch.domain.errors import ImportRefused, InvalidRequest
from ledgermatch.domain.money import Money
from ledgermatch.domain.month_end import check_day
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.domain.text import LONGEST_NAME, LONGEST_TEXT, clean_text


@dataclass(frozen=True, slots=True)
class ColumnProfile:
    """The column names and habits of one bank.

    Use either `amount`, or `money_in` and `money_out`. `balance` is the running balance
    after each line; with it the opening and closing balance come from the file.
    """

    date: str
    payer: str
    text: str
    amount: str = ""
    money_in: str = ""
    money_out: str = ""
    balance: str = ""
    bank_id: str = ""
    date_format: str = "%Y-%m-%d"
    decimal_mark: str = "."
    delimiter: str = ","
    encoding: str = "utf-8-sig"
    skip_rows: int = 0
    newest_first: bool = False

    def __post_init__(self) -> None:
        if bool(self.amount) == bool(self.money_in and self.money_out):
            raise ImportRefused("A profile needs either amount, or money_in and money_out")
        if self.decimal_mark not in (".", ","):
            raise ImportRefused("The decimal mark is a point or a comma")


def parse_number(text: str, decimal_mark: str) -> Decimal:
    """Read a number as banks write it, and refuse anything doubtful.

    Example: "1.234,50" with a comma as decimal mark is 1234.50. "12,50" with a point as
    decimal mark is refused, because the comma is not where a thousands mark belongs.
    """
    compact = re.sub(r"[\s\u00a0\u202f']", "", text).replace("\u2212", "-")
    if compact.endswith("-"):
        compact = "-" + compact[:-1]
    thousands = "," if decimal_mark == "." else "."
    t, d = re.escape(thousands), re.escape(decimal_mark)
    if not re.fullmatch(rf"[+-]?(\d+|\d{{1,3}}({t}\d{{3}})+)({d}\d+)?", compact, re.ASCII):
        raise ValueError(f"{text[:50]!r} is not a number")
    return Decimal(compact.replace(thousands, "").replace(decimal_mark, "."))


def decode(data: bytes, encoding: str) -> str:
    try:
        return data.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        raise ImportRefused(f"The file is not written in {encoding}") from None


_CELLS_PER_ROW = 60


def limited(rows: Iterable[Sequence[object]], max_rows: int) -> Iterator[Sequence[object]]:
    """Pass rows on, and stop when the file is larger than allowed.

    Every row and cell counts, empty ones too, because reading them takes time as well.
    The header is not counted.
    """
    cells, most = 0, _CELLS_PER_ROW * (max_rows + 1)
    try:
        for number, row in enumerate(rows):
            cells += len(row)
            if number > max_rows:
                raise ImportRefused(
                    f"The file has more than {max_rows:,} rows, empty ones included"
                )
            if cells > most:
                raise ImportRefused(f"The file has too many cells. The most is {most:,}")
            yield row
    except csv.Error as error:
        raise ImportRefused(f"The file is not readable as CSV: {error}") from None


def read_csv_statement(
    data: bytes,
    profile: ColumnProfile,
    currency: str,
    *,
    max_rows: int,
    opening: Decimal | None = None,
    closing: Decimal | None = None,
) -> Statement:
    """Turn a CSV file into a statement. Give the balances if the file has no balance column."""
    text = decode(data, profile.encoding)
    body = "\n".join(text.splitlines()[profile.skip_rows :])
    rows = limited(csv.reader(io.StringIO(body), delimiter=profile.delimiter), max_rows)
    header = [str(name) for name in next(rows, ())]
    wanted = [profile.date, profile.payer, profile.text, profile.amount, profile.money_in]
    wanted += [profile.money_out, profile.balance, profile.bank_id]
    missing = [name for name in wanted if name and name not in header]
    if missing:
        raise ImportRefused(f"The file has no column called {', '.join(missing)}")

    lines: list[StatementLine] = []
    balances: list[Money] = []
    for number, cells in enumerate(rows, start=profile.skip_rows + 2):
        if not cells:
            continue
        row = {name: str(cell) for name, cell in zip(header, cells, strict=False)}
        try:
            lines.append(_read_line(row, profile, currency))
            if profile.balance:
                value = parse_number(row.get(profile.balance, ""), profile.decimal_mark)
                balances.append(Money(value, currency))
        except (ValueError, TypeError, InvalidRequest) as error:
            raise ImportRefused(f"Row {number}: {error}") from None
    if not lines:
        raise ImportRefused("The file has no lines")
    if profile.newest_first:
        lines.reverse()
        balances.reverse()

    if opening is not None and closing is not None:
        first, last = Money(opening, currency), Money(closing, currency)
    elif balances:
        first, last = balances[0] - lines[0].amount, balances[-1]
    else:
        raise ImportRefused("The file has no balance column. Give the opening and closing balance")
    days = [line.booked_on for line in lines]
    return Statement("", min(days), max(days), first, last, tuple(lines))


def _read_line(row: Mapping[str, str], profile: ColumnProfile, currency: str) -> StatementLine:
    def cell(name: str) -> str:
        return row.get(name, "").strip() if name else ""

    if profile.amount:
        value = parse_number(cell(profile.amount), profile.decimal_mark)
    else:
        received, paid = cell(profile.money_in), cell(profile.money_out)
        if bool(received) == bool(paid):
            raise ValueError("fill in either the money in or the money out column")
        value = parse_number(received or paid, profile.decimal_mark)
        value = value if received else -abs(value)
    return StatementLine(
        booked_on=_read_date(cell(profile.date), profile.date_format),
        amount=Money(value, currency),
        payer=clean_text(cell(profile.payer), LONGEST_NAME),
        text=clean_text(cell(profile.text), LONGEST_TEXT),
        bank_id=clean_text(cell(profile.bank_id), LONGEST_NAME),
    )


def _read_date(text: str, date_format: str) -> date:
    return check_day(datetime.strptime(text[:50], date_format).date())
