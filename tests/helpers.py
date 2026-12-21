"""A small office for the tests: five people, one bank account, short ways to add data."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from ledgermatch.database import Database
from ledgermatch.domain.book import Book
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.records import BankLine, FeeSchedule, Invoice, MatchSettings
from ledgermatch.domain.roles import Role
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.importers.invoices import NewInvoice
from ledgermatch.services import imports, ledger, matching, review, users
from ledgermatch.services.imports import ImportResult
from ledgermatch.services.matching import RunResult
from ledgermatch.services.review import MatchView

SETTINGS = MatchSettings(fee_schedules=(FeeSchedule("Paylane", Decimal("2.9"), Decimal("0.30")),))


def eur(amount: str) -> Money:
    return Money.of(amount, "EUR")


def nov(day: int) -> date:
    return date(2026, 11, day)


def line(id: int, amount: str, payer: str = "", text: str = "", day: int = 10) -> BankLine:
    return BankLine(id, nov(day), eur(amount), payer, text)


def invoice(
    id: int, number: str, customer: str, amount: str, open: str = "", batch: str = "",
    issued: date = date(2026, 10, 1),
) -> Invoice:  # fmt: skip
    return Invoice(id, number, customer, issued, eur(amount), eur(open or amount), batch)


def book(invoices: list[Invoice], lines: list[BankLine]) -> Book:
    return Book("EUR", invoices, [], lines)


class Office:
    """Kim manages people, Ana and Bo approve, Pat prepares, Vic only looks."""

    def __init__(self, database: Database) -> None:
        self.db = database
        with database.writing() as conn:
            self.kim = users.add_first_administrator(conn, "Kim")
            self.ana = users.add_user(conn, self.kim, "Ana", Role.APPROVER)
            self.bo = users.add_user(conn, self.kim, "Bo", Role.APPROVER)
            self.pat = users.add_user(conn, self.kim, "Pat", Role.PREPARER)
            self.vic = users.add_user(conn, self.kim, "Vic", Role.VIEWER)
            imports.add_bank_account(conn, self.ana, "Main", "DE00 1234", "EUR")
        self.balance = eur("1000.00")
        self.day = 1

    def add_invoices(self, *rows: tuple[str, str, str], currency: str = "EUR") -> ImportResult:
        new = [NewInvoice(n, c, date(2026, 10, 1), Money.of(a, currency)) for n, c, a in rows]
        with self.db.writing() as conn:
            return imports.import_invoices(conn, self.pat, new, "test.csv")

    def statement(self, *rows: tuple[int, str, str, str]) -> Statement:
        """Rows are (day in November, amount, payer, text), following the last statement."""
        lines = tuple(StatementLine(nov(d), eur(a), p, t) for d, a, p, t in rows)
        closing = self.balance + total((x.amount for x in lines), "EUR")
        days = [x.booked_on for x in lines]
        return Statement("DE001234", min(days), max(days), self.balance, closing, lines)

    def add_lines(self, *rows: tuple[int, str, str, str]) -> ImportResult:
        made = self.statement(*rows)
        result = self.store(made)
        self.balance = made.closing
        return result

    def store(self, statement: Statement) -> ImportResult:
        with self.db.writing() as conn:
            return imports.import_statement(conn, self.pat, "Main", statement, "test")

    def match(self) -> RunResult:
        return matching.run_matching(self.db, self.ana, "Main", SETTINGS)

    def queue(self) -> list[MatchView]:
        with self.db.reading() as conn:
            return review.list_queue(conn, self.vic, "Main", limit=1000)

    def posted_ids(self) -> list[int]:
        with self.db.reading() as conn:
            rows = conn.exec_driver_sql(
                "SELECT id FROM matches WHERE status = 'posted' ORDER BY id"
            )
            return [row[0] for row in rows]

    def open_minor(self, number: str) -> int:
        with self.db.reading() as conn:
            query = f"SELECT open_minor FROM invoices WHERE number = '{number}'"
            return int(conn.exec_driver_sql(query).scalar_one())

    def problems(self) -> list[str]:
        with self.db.reading() as conn:
            return ledger.check_ledger(conn, self.vic).problems

    def count(self, table: str) -> int:
        with self.db.reading() as conn:
            return int(conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one())
