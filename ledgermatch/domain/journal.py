"""Double-entry bookkeeping: every entry has debits and credits, and they are equal."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from ledgermatch.domain.errors import InvalidRequest, UnbalancedEntry
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.records import Account, Allocation, BankLine


class EntryKind(StrEnum):
    OPENING = "opening"
    INVOICE = "invoice"
    BANK_LINE = "bank_line"
    MATCH = "match"
    REVERSAL = "reversal"


@dataclass(frozen=True, slots=True)
class Posting:
    """One side of an entry. A debit is a positive amount, a credit is a negative one."""

    account: Account
    amount: Money
    invoice_id: int | None = None


@dataclass(frozen=True, slots=True)
class Entry:
    """Postings that belong together. An entry that does not add up to zero cannot exist."""

    kind: EntryKind
    postings: tuple[Posting, ...]

    def __post_init__(self) -> None:
        difference = total((p.amount for p in self.postings), self.postings[0].amount.currency)
        if not difference.is_zero():
            raise UnbalancedEntry(f"Debits and credits differ by {difference}")


def entry_for_opening(balance: Money) -> Entry:
    """The balance the bank account had before the first statement.

    Example: 1,000 on the account is a debit of 1,000 to bank, a credit to opening balance.
    """
    postings = (Posting(Account.BANK, balance), Posting(Account.OPENING, -balance))
    return Entry(EntryKind.OPENING, postings)


def entry_for_invoice(invoice_id: int, amount: Money) -> Entry:
    """A customer owes us money. Example: an invoice of 100 debits receivables, credits sales."""
    postings = (
        Posting(Account.RECEIVABLES, amount, invoice_id),
        Posting(Account.SALES, -amount, invoice_id),
    )
    return Entry(EntryKind.INVOICE, postings)


def entry_for_bank_line(amount: Money) -> Entry:
    """Money moved on the bank account and nobody knows yet what it is.

    Example: a line of +100 debits bank and credits unmatched. So the bank account in the
    ledger always equals the statement, even before any matching.
    """
    postings = (Posting(Account.BANK, amount), Posting(Account.UNMATCHED, -amount))
    return Entry(EntryKind.BANK_LINE, postings)


def entry_for_match(lines: Sequence[BankLine], allocations: Sequence[Allocation]) -> Entry:
    """Move the money from unmatched to where it belongs.

    Example: a payout of 97 for an invoice of 100 debits unmatched 97 and fees 3,
    and credits receivables 100.
    """
    received = total((line.amount for line in lines), lines[0].amount.currency)
    allocated = total((part.amount for part in allocations), received.currency)
    if received != allocated:
        raise InvalidRequest(f"The parts make {allocated}, but the bank money is {received}")
    postings = [Posting(Account.UNMATCHED, received)]
    postings += [Posting(part.account, -part.amount, part.invoice_id) for part in allocations]
    return Entry(EntryKind.MATCH, tuple(postings))


def reversal_of(entry: Entry) -> Entry:
    """The mirror image of an entry, which cancels it. The original stays in the ledger.

    Example: a credit of 100 to receivables becomes a debit of 100 to receivables.
    """
    postings = tuple(Posting(p.account, -p.amount, p.invoice_id) for p in entry.postings)
    return Entry(EntryKind.REVERSAL, postings)
