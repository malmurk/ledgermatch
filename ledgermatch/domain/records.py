"""The facts the matching rules look at, and the answer they give."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from ledgermatch.domain.money import Money, total


@dataclass(frozen=True, slots=True)
class BankLine:
    """One line of a bank statement. Money in is positive, money out is negative."""

    id: int
    booked_on: date
    amount: Money
    payer: str
    text: str


@dataclass(frozen=True, slots=True)
class Invoice:
    """An invoice we sent. `open` is what the customer still owes on it."""

    id: int
    number: str
    customer: str
    issued_on: date
    total: Money
    open: Money
    payout_batch: str = ""


@dataclass(frozen=True, slots=True)
class Payment:
    """Money already matched to an invoice. A refund or chargeback is negative."""

    invoice_id: int
    booked_on: date
    amount: Money
    payer: str


class Account(StrEnum):
    """The ledger accounts. UNMATCHED holds bank money nobody has explained yet."""

    BANK = "bank"
    UNMATCHED = "unmatched"
    RECEIVABLES = "receivables"
    SALES = "sales"
    FEES = "payment_fees"
    DIFFERENCES = "differences"
    CUSTOMER_CREDIT = "customer_credit"
    REFUNDS = "refunds"
    OPENING = "opening_balance"


class Confidence(StrEnum):
    """CERTAIN matches by itself. LIKELY and POSSIBLE always wait for a person."""

    CERTAIN = "certain"
    LIKELY = "likely"
    POSSIBLE = "possible"


@dataclass(frozen=True, slots=True)
class Allocation:
    """One part of the bank money and where it goes.

    Example: a payout of 97 for an invoice of 100 is two parts:
    +100 to receivables and -3 to payment fees.
    """

    account: Account
    amount: Money
    invoice_id: int | None = None


@dataclass(frozen=True, slots=True)
class Proposal:
    """One answer to "what is this money?": which lines, split into which parts, and why."""

    rule: str
    line_ids: tuple[int, ...]
    allocations: tuple[Allocation, ...]
    confidence: Confidence
    evidence: tuple[str, ...]

    def signature(self) -> str:
        """The same lines split the same way have the same signature, whatever rule found them."""
        parts = sorted(
            f"{a.account}:{a.invoice_id}:{a.amount.to_minor()}" for a in self.allocations
        )
        return ",".join(str(i) for i in sorted(self.line_ids)) + "|" + ";".join(parts)

    def allocated(self) -> Money:
        """What the parts add up to. It must equal the bank money."""
        return total((a.amount for a in self.allocations), self.allocations[0].amount.currency)


def payments_from(allocations: Sequence[Allocation], lines: Sequence[BankLine]) -> list[Payment]:
    """What a match means for the payment history of its invoices.

    Example: three bank lines of 500 for one invoice of 1,500 are three payments of 500.
    One line for three invoices is one payment on each invoice.
    """
    parts = [
        (part.invoice_id, part.amount)
        for part in allocations
        if part.invoice_id is not None and part.account in (Account.RECEIVABLES, Account.REFUNDS)
    ]
    if len(lines) > 1 and len(parts) == 1:
        invoice_id = parts[0][0]
        return [Payment(invoice_id, line.booked_on, line.amount, line.payer) for line in lines]
    last = max(lines, key=lambda line: line.booked_on)
    return [Payment(invoice_id, last.booked_on, amount, last.payer) for invoice_id, amount in parts]


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    """What a payment company keeps per sale. Example: 2.9 % plus 0.30."""

    company: str
    percent: Decimal
    fixed: Decimal


@dataclass(frozen=True, slots=True)
class MatchSettings:
    """The limits the rules work within. All of them are visible to the user."""

    tolerance: Decimal = Decimal("0.50")  # largest difference written off ...
    tolerance_share: Decimal = Decimal("0.01")  # ... and never more than 1 % of the invoice
    repeat_days: int = 10  # an equal payment this soon after another looks like a repeat
    max_fee_share: Decimal = Decimal("0.10")  # a larger "fee" is not a fee
    max_candidates: int = 25  # invoices looked at when searching for a sum
    max_invoices: int = 8  # invoices one payment may cover in that search
    max_steps: int = 20_000  # the search gives up after this many steps
    max_answers: int = 20  # with more answers than this a person starts from the line itself
    max_line_steps: int = 500_000  # work for one rule and one line, about half a second at most
    max_run_steps: int = 100_000_000  # work for a whole run, about two minutes at most
    fee_schedules: tuple[FeeSchedule, ...] = ()
