"""How amounts, dates and engine words look on a page. One style everywhere: €1,860.00, 2 Nov 2026."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date

from markupsafe import Markup, escape

from ledgermatch.domain.money import Money, digits_of
from ledgermatch.domain.records import Account
from ledgermatch.services.review import MatchView

_SIGNS = {"EUR": "€", "USD": "$", "GBP": "£"}
# It starts only where a number starts. Otherwise a long row of digits is searched from each digit.
_MONEY = re.compile(r"(?<![\d,])(-?)([\d,]+\.\d{2,3}) ([A-Z]{3})\b")
_DAY = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_NUMBERS = ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine")

ACCOUNT_WORDS = {
    Account.RECEIVABLES: "Payment of an invoice",
    Account.FEES: "Fee kept by a payment company",
    Account.DIFFERENCES: "Small difference, written off",
    Account.CUSTOMER_CREDIT: "Kept as customer credit",
    Account.REFUNDS: "Refund of an invoice",
}

STATUS_WORDS = {
    "suggested": "Found by a rule, waits for a person",
    "proposed": "Put forward, waits for an approver",
    "posted": "Matched, in the ledger",
    "rejected": "Rejected",
    "undone": "Undone with a reversal",
    "superseded": "Closed, another answer was chosen",
}


def money(amount: Money) -> str:
    """Example: -345 EUR is "-€345.00", 1200 CHF is "CHF 1,200.00"."""
    return _sign(
        "-" if amount.amount < 0 else "",
        f"{abs(amount.amount):,.{digits_of(amount.currency)}f}",
        amount.currency,
    )


def figure(amount: Money) -> str:
    """The number alone, for table columns. Example: "1,860.00"."""
    return f"{amount.amount:,.{digits_of(amount.currency)}f}"


def narrow_marks(amount: str) -> Markup:
    """Digits get equal widths in a column, commas and points should not. CSS does it for <i>."""
    marked = (
        str(escape(amount))
        .replace("-", "\N{MINUS SIGN}")
        .replace(",", "<i>,</i>")
        .replace(".", "<i>.</i>")
    )
    return Markup(marked)


def money_html(amount: Money) -> Markup:
    return narrow_marks(money(amount))


def figure_html(amount: Money) -> Markup:
    return narrow_marks(figure(amount))


def minor_html(minor: int, currency: str) -> Markup:
    """An amount straight from the database. Example: 100000 of JPY is "100,000"."""
    return figure_html(Money.from_minor(minor, currency))


def _sign(minus: str, digits: str, currency: str) -> str:
    return f"{minus}{_SIGNS.get(currency, currency + ' ')}{digits}"


def day(value: date, year: bool = True) -> str:
    """Example: "2 Nov 2026"."""
    return f"{value.day} {value:%b %Y}" if year else f"{value.day} {value:%b}"


def moment(utc: str) -> str:
    """Example: "2026-12-21T09:30:11+00:00" becomes "21 Dec 2026, 09:30:11 UTC"."""
    return f"{day(date.fromisoformat(utc[:10]))}, {utc[11:19]} UTC"


def plain_words(text: str) -> str:
    """Engine messages write 100.00 EUR and 2026-11-02. Pages show them like everything else."""
    text = _MONEY.sub(lambda m: _sign(m[1], m[2], m[3]), text)
    return _DAY.sub(_day_or_same, text)


# The first words of each reason of domain/explain.py, and what fits into one row of a list.
_SHORT = (
    ("Money out", "Money out, nothing to reverse", "Supplier bill, bank charge or refund?"),
    ("The proposal was rejected", "The proposal was rejected", "Match it by hand"),
    ("An earlier match was undone", "An earlier match was undone", "Match it by hand"),
    ("Names an invoice number", "Invoice number not in the list", "Import the invoice, then match again"),
    ("Names", "Pays another amount than named", "Ask about the gap, then match by hand"),
    ("There is too much to compare", "Too much to compare it with", "Match it by hand"),
    ("The run reached its limit", "The run ended before this line", "Match it by hand"),
    ("More than", "Too many answers fit", "Match it by hand"),
    ("The text fits more than", "Names too many invoice numbers", "Match it by hand"),
    ("No reference", "Unknown payer, no reference", "Find out who paid"),
    ("No invoice of", "No invoices make this amount", "Ask which invoices it covers"),
)  # fmt: skip


def short_reason(reason: str) -> tuple[str, str]:
    """Reason and next step for a closed row. The open row has the full sentences."""
    if reason.endswith("which is already paid."):
        return "Invoice is already paid", "Another invoice, or paid too much?"
    if reason.endswith("has no invoice open on this date."):
        return "No invoice open on this date", "Paid in advance? Import new invoices"
    for start, short, step in _SHORT:
        if reason.startswith(start):
            return short, step
    return plain_words(reason), ""


def _day_or_same(found: re.Match[str]) -> str:
    try:
        return day(date.fromisoformat(found[1]))
    except ValueError:
        return found[1]


def count(number: int, one: str, many: str) -> str:
    """Example: "Three invoices", "12 invoices"."""
    word = _NUMBERS[number] if number < len(_NUMBERS) else f"{number:,}"
    return f"{word} {one if number == 1 else many}"


_RULE_WORDS = {
    "exact_reference": "Number and amount",
    "amount_and_name": "Same amount and name",
    "reference_with_typo": "Typo in the invoice number",
    "many_invoices": "One payment, several invoices",
    "many_payments": "Several payments, one invoice",
    "payout_net_of_fee": "Payout after a fee",
    "small_difference": "Small difference",
    "duplicate_payment": "Possible duplicate payment",
    "refund": "Refund",
    "chargeback": "Chargeback",
    "by_hand": "Matched by hand",
}


def rule_title(rule: str) -> str:
    return _RULE_WORDS.get(rule, rule)


def rule_words(match: MatchView) -> str:
    """The rule in a few words. Example: "One payment, three invoices"."""
    invoices = len({a.invoice_id for a in match.allocations if a.invoice_id is not None})
    if match.rule == "many_invoices":
        return f"One payment, {count(invoices, 'invoice', 'invoices').lower()}"
    if match.rule == "many_payments":
        if len(match.lines) == 1:
            return "Part payment"
        return f"{count(len(match.lines), 'payment', 'payments')}, one invoice"
    if match.rule in ("payout_net_of_fee", "small_difference"):
        account = Account.FEES if match.rule == "payout_net_of_fee" else Account.DIFFERENCES
        gap = [a.amount for a in match.allocations if a.account is account]
        if not gap:
            return "Payout without a fee"
        if account is Account.FEES:
            return f"Payout after {money(abs(gap[0]))} fee"
        return f"{money(abs(gap[0]))} {'short' if gap[0].amount < 0 else 'too much'}"
    return rule_title(match.rule)


def answers_words(matches: Sequence[MatchView]) -> str:
    """One proposal by its rule, several as a choice."""
    if len(matches) == 1:
        return rule_words(matches[0])
    return f"{count(len(matches), 'answer fits', 'answers fit')}"
