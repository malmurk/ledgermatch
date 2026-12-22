"""Why no rule found an answer, and what to do next, in plain words."""

from __future__ import annotations

from dataclasses import dataclass

from ledgermatch.domain.book import Book
from ledgermatch.domain.money import total
from ledgermatch.domain.records import BankLine, Invoice


@dataclass(frozen=True, slots=True)
class Explanation:
    reason: str
    next_step: str


def _listed(invoices: list[Invoice], most: int = 12) -> str:
    """Example: "INV-1, INV-2". A long list ends with "and 30 more"."""
    more = f" and {len(invoices) - most} more" if len(invoices) > most else ""
    return ", ".join(i.number for i in invoices[:most]) + more


def explain(line: BankLine, book: Book) -> Explanation:
    """Give the most specific reason that is true for an unmatched line.

    Example: "Names INV-20572 with 2,400.00 EUR open, but pays 2,388.00 EUR."
    """
    payer = line.payer.strip() or "an unnamed payer"
    if line.amount.amount < 0:
        return Explanation(
            f"Money out to {payer} that does not fit any earlier payment.",
            "If it is a supplier bill or a bank charge, record it in the accounting system. "
            "If it is a refund, find the invoice and match it by hand.",
        )
    cited = book.cited_invoices(line)
    still_open = [i for i in cited if not i.open.is_zero()]
    if still_open:
        numbers = _listed(still_open)
        due = total((i.open for i in still_open), book.currency)
        return Explanation(
            f"Names {numbers} with {due} open, but pays {line.amount}.",
            "Ask the customer about the gap, then match by hand and put the rest to fees, "
            "differences or customer credit.",
        )
    if cited:
        numbers = _listed(cited)
        return Explanation(
            f"Names {numbers}, which is already paid.",
            "Check whether the customer meant another invoice or paid too much.",
        )
    if book.names_a_number(line):
        return Explanation(
            "Names an invoice number that is not in the list.",
            "Check whether the invoice was imported, then run the matching again.",
        )
    if book.customers_like(line):
        open_invoices, _ = book.open_invoices_of_payer(line)
        if not open_invoices:
            return Explanation(
                f"{payer} has no invoice open on this date.",
                "It may be a payment in advance. Import the newest invoices or keep it as "
                "customer credit.",
            )
        return Explanation(
            f"No invoice of {payer}, alone or with others, makes {line.amount} "
            f"({len(open_invoices)} open).",
            "Ask the customer which invoices the payment covers.",
        )
    return Explanation(
        f"No reference, and {payer} is not a customer on any invoice.",
        "Find out who paid. If it is not for an invoice, record it in the accounting system.",
    )
