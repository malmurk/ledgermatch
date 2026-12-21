"""The month-end report: from the opening to the closing bank balance, with nothing left over."""

from __future__ import annotations

import calendar
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from ledgermatch.domain.errors import InvalidRequest
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.records import Account

# Books have no business outside these years, and dates at the ends of the calendar break sums.
_FIRST_YEAR, _LAST_YEAR = 2000, 2099


def check_day(day: date) -> date:
    """Refuse a day that can only be a mistake. Example: 0001-01-01."""
    if not _FIRST_YEAR <= day.year <= _LAST_YEAR:
        raise InvalidRequest(
            f"The date {day.isoformat()} is not between {_FIRST_YEAR} and {_LAST_YEAR}"
        )
    return day


@dataclass(frozen=True, slots=True, order=True)
class Month:
    """A calendar month. Example: Month.parse("2026-11")."""

    year: int
    month: int

    @classmethod
    def parse(cls, text: str) -> Month:
        try:
            first = date.fromisoformat(f"{text}-01")
        except ValueError:
            raise InvalidRequest(f"Write the month like 2026-11, not {text!r}") from None
        check_day(first)
        return cls(first.year, first.month)

    @classmethod
    def of(cls, day: date) -> Month:
        return cls(day.year, day.month)

    @property
    def first_day(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def last_day(self) -> date:
        return date(self.year, self.month, calendar.monthrange(self.year, self.month)[1])

    @property
    def next(self) -> Month:
        return Month.of(self.last_day + timedelta(days=1))

    def __str__(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"


@dataclass(frozen=True, slots=True)
class ReportItem:
    """One row of a list in the report: a bank line, or an entry about it, and why it is there."""

    booked_on: date
    amount: Money
    payer: str
    text: str
    note: str


# Where matched money can go, with the words used in the report.
_DESTINATIONS = (
    (Account.RECEIVABLES, "Matched to invoices"),
    (Account.FEES, "Fees kept by payment companies"),
    (Account.DIFFERENCES, "Small differences"),
    (Account.CUSTOMER_CREDIT, "Kept as customer credit"),
    (Account.REFUNDS, "Refunds"),
)


@dataclass(frozen=True, slots=True)
class MonthEndReport:
    """The numbers of one bank account in one month.

    `movements` is what the ledger entries of the month did to each account, as an effect
    on the bank balance. `stated_closing` comes from the bank statement, not from the
    ledger, so comparing the two proves something.
    """

    account_name: str
    month: Month
    locked: bool
    opening: Money
    closing: Money
    movements: Mapping[Account, Money]
    unmatched_before: Money
    unmatched_after: Money
    stated_closing: Money | None
    unmatched_items: tuple[ReportItem, ...]
    difference_items: tuple[ReportItem, ...]

    def rows(self) -> list[tuple[str, Money]]:
        """Opening, matched, differences, unmatched, closing.

        Example: opening 1,000 + matched 500 - fees 3 + change in unmatched 40 = closing 1,537.
        """
        zero = Money.zero(self.opening.currency)
        middle = [(words, self.movements.get(acc, zero)) for acc, words in _DESTINATIONS]
        change = self.unmatched_after - self.unmatched_before
        return [
            ("Opening balance", self.opening),
            *middle,
            ("Change in unmatched money", change),
            ("Closing balance", self.closing),
        ]

    def matched_parts(self) -> list[tuple[str, Money]]:
        """The rows that make up the matched money, without the empty ones."""
        found = [(words, self.movements.get(acc)) for acc, words in _DESTINATIONS]
        return [(words, amount) for words, amount in found if amount and not amount.is_zero()]

    @property
    def matched(self) -> Money:
        """What left the unmatched money: invoices, fees, differences, credit and refunds."""
        return total(self.movements.values(), self.opening.currency)

    def problems(self) -> list[str]:
        """Everything that does not add up. An empty list means the report balances."""
        found = []
        amounts = [amount for _, amount in self.rows()]
        computed = total(amounts[:-1], self.opening.currency)
        if computed != self.closing:
            found.append(f"The rows make {computed}, but the ledger closes at {self.closing}")
        listed = total((i.amount for i in self.unmatched_items), self.opening.currency)
        if listed != self.unmatched_after:
            found.append(f"Unmatched lines make {listed}, the ledger holds {self.unmatched_after}")
        written_off = total((i.amount for i in self.difference_items), self.opening.currency)
        row = self.movements.get(Account.DIFFERENCES, Money.zero(self.opening.currency))
        if written_off != row:
            found.append(f"The listed differences make {written_off}, the ledger holds {row}")
        if self.stated_closing is not None and self.stated_closing != self.closing:
            found.append(f"The bank says {self.stated_closing}, the ledger says {self.closing}")
        return found

    # A closed report is stored as plain facts, so that it stays what it was.

    def to_facts(self) -> dict[str, Any]:
        def items(of: tuple[ReportItem, ...]) -> list[list[Any]]:
            return [
                [i.booked_on.isoformat(), i.amount.to_minor(), i.payer, i.text, i.note] for i in of
            ]

        stated = self.stated_closing
        return {
            "currency": self.opening.currency,
            "opening": self.opening.to_minor(),
            "closing": self.closing.to_minor(),
            "movements": {acc.value: money.to_minor() for acc, money in self.movements.items()},
            "unmatched_before": self.unmatched_before.to_minor(),
            "unmatched_after": self.unmatched_after.to_minor(),
            "stated_closing": None if stated is None else stated.to_minor(),
            "unmatched_items": items(self.unmatched_items),
            "difference_items": items(self.difference_items),
        }

    @classmethod
    def from_facts(
        cls, account_name: str, month: Month, facts: Mapping[str, Any]
    ) -> MonthEndReport:
        def money(minor: int) -> Money:
            return Money.from_minor(minor, facts["currency"])

        def items(name: str) -> tuple[ReportItem, ...]:
            return tuple(
                ReportItem(date.fromisoformat(day), money(minor), payer, text, note)
                for day, minor, payer, text, note in facts[name]
            )

        stated = facts["stated_closing"]
        return cls(
            account_name=account_name,
            month=month,
            locked=True,
            opening=money(facts["opening"]),
            closing=money(facts["closing"]),
            movements={Account(acc): money(m) for acc, m in facts["movements"].items()},
            unmatched_before=money(facts["unmatched_before"]),
            unmatched_after=money(facts["unmatched_after"]),
            stated_closing=None if stated is None else money(stated),
            unmatched_items=items("unmatched_items"),
            difference_items=items("difference_items"),
        )
