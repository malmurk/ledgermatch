"""The matching rules, in the order they are tried.

Every rule is a function with the same shape: it takes one bank line, the book of open
invoices and the settings, and returns every answer that fits. No answer is an empty list.
Two answers mean that a person chooses. A rule never changes anything.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from ledgermatch.domain.book import Book
from ledgermatch.domain.money import Money, digits_of, total
from ledgermatch.domain.records import (
    Account,
    Allocation,
    BankLine,
    Confidence,
    FeeSchedule,
    Invoice,
    MatchSettings,
    Payment,
    Proposal,
)
from ledgermatch.domain.subset_sum import find_subsets
from ledgermatch.domain.text import Typo, find_typo, plain, reference_key

_CHARGEBACK_WORDS = ("CHARGEBACK", "DISPUTE", "RETURNED", "REVERSAL")


# Small helpers


def _settle(invoice: Invoice) -> Allocation:
    """The part that pays everything still open on an invoice."""
    return Allocation(Account.RECEIVABLES, invoice.open, invoice.id)


def _certain_if(condition: bool) -> Confidence:
    return Confidence.CERTAIN if condition else Confidence.LIKELY


def _payer_note(line: BankLine, same_name: bool) -> str:
    how = "is the customer's name" if same_name else "is close to the customer's name"
    return f'The payer "{line.payer or line.text}" {how}'


# 1


def exact_reference(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """The text names an open invoice and the payment is exactly what is open on it.

    Example: 318.40 with the text "INV-20451" pays INV-20451, which has 318.40 open.
    A person decides if the text names other open invoices too, or if the payer is a
    different customer of ours.
    """
    cited = book.cited_open_invoices(line)
    answers = []
    for invoice in cited:
        if invoice.open != line.amount:
            continue
        evidence = [f"The text names {invoice.number}", f"{invoice.number} has {invoice.open} open"]
        another = book.is_another_customer(line, invoice)
        if another:
            evidence.append(f'But "{line.payer}" is a different customer than {invoice.customer}')
        if len(cited) > 1:
            evidence.append("But the text names other open invoices too")
        confidence = _certain_if(not another and len(cited) == 1)
        answers.append(
            Proposal(
                "exact_reference", (line.id,), (_settle(invoice),), confidence, tuple(evidence)
            )
        )
    return answers


# 2


def amount_and_name(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """No number in the text, but the payer has an open invoice of exactly this amount.

    Example: 432.15 from "GRETA OLSEN CERAMICS", who has one open invoice of 432.15.
    It is certain only if the name is the same, no other group of the payer's invoices
    adds up to the amount, and the payment does not look like a repeat of a recent one.
    """
    if book.names_a_number(line):
        return []
    invoices, same_name = book.open_invoices_of_payer(line)
    fits = [invoice for invoice in invoices if invoice.open == line.amount]
    if not fits:
        return []
    doubts = []
    groups = _search_groups(invoices, line.amount, book, settings, smallest=2)
    if groups.found or not groups.complete:
        doubts.append("But several invoices together may also make this amount")
    if book.looks_like_a_repeat(line, settings.repeat_days):
        doubts.append("But the payer sent the same amount a few days ago")
    confidence = _certain_if(same_name and not doubts)
    return [
        Proposal(
            "amount_and_name",
            (line.id,),
            (_settle(invoice),),
            confidence,
            (_payer_note(line, same_name), f"{invoice.number} has {invoice.open} open", *doubts),
        )
        for invoice in fits
    ]


# 3


def reference_with_typo(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """The text holds a number one slip away from an open invoice of the payer, same amount.

    Example: 515.25 with "INV-20591" from the customer of INV-20519, open 515.25.
    One wrong digit is never certain: INV-20481 may simply be a newer invoice than
    INV-20480 that nobody has imported yet.
    """
    invoices, same_name = book.open_invoices_of_payer(line)
    names_known_invoice = bool(book.cited_invoices(line))
    answers = []
    for invoice in invoices:
        if invoice.open != line.amount:
            continue
        book.effort.spend(2 * len(book.references(line)))
        typo = _typo_in(book.references(line), invoice)
        if typo is None:
            continue
        written, kind = typo
        sure = same_name and kind is not Typo.WRONG and not names_known_invoice
        evidence = (
            f"The text says {written}, close to {invoice.number}: {kind.value}",
            f"{invoice.number} has {invoice.open} open",
            _payer_note(line, same_name),
        )
        answers.append(
            Proposal(
                "reference_with_typo", (line.id,), (_settle(invoice),), _certain_if(sure), evidence
            )
        )
    return answers


def _typo_in(references: list[str], invoice: Invoice) -> tuple[str, Typo] | None:
    """The first number in the text that is one slip away from the invoice number."""
    real = reference_key(invoice.number)
    for written in references:
        kind = find_typo(written, real)
        if kind is not None:
            return written, kind
    return None


# 4


def one_payment_many_invoices(
    line: BankLine, book: Book, settings: MatchSettings
) -> list[Proposal]:
    """One payment is the exact sum of several open invoices.

    Example: 365.65 with "INV-20540, INV-20541, INV-20542", open 120.00, 35.60 and 210.05.
    It is certain only if the text names every invoice. Without numbers the payer's open
    invoices are searched for a group with this sum, and a person confirms the group.
    """
    cited = book.cited_open_invoices(line)
    cited_sum = total((i.open for i in cited), book.currency)
    if len(cited) >= 2 and cited_sum == line.amount:
        sure = not any(book.is_another_customer(line, i) for i in cited)
        names = ", ".join(i.number for i in cited)
        evidence = (f"The text names {names}", f"Together they have {cited_sum} open")
        parts = tuple(_settle(i) for i in cited)
        return [Proposal("many_invoices", (line.id,), parts, _certain_if(sure), evidence)]

    missing = line.amount - cited_sum
    if missing.amount <= 0 or (not cited and book.names_a_number(line)):
        return []
    invoices, same_name = book.open_invoices_of_payer(line)
    cited_ids = {i.id for i in cited}
    others = [i for i in invoices if i.id not in cited_ids]
    search = _search_groups(others, missing, book, settings, smallest=1 if cited else 2)
    answers = []
    for found in search.found:
        group = cited + found
        notes = [
            _payer_note(line, same_name),
            f"{len(group)} open invoices add up to {line.amount}",
        ]
        if not search.complete:
            notes.append("The search reached its limit, so other groups may fit too")
        confidence = Confidence.LIKELY if search.complete else Confidence.POSSIBLE
        parts = tuple(_settle(i) for i in group)
        answers.append(Proposal("many_invoices", (line.id,), parts, confidence, tuple(notes)))
    return answers


@dataclass(frozen=True, slots=True)
class GroupSearch:
    """Groups of invoices with the right sum. `complete` is False if a limit was reached."""

    found: list[list[Invoice]]
    complete: bool


def _search_groups(
    invoices: list[Invoice], target: Money, book: Book, settings: MatchSettings, smallest: int
) -> GroupSearch:
    """Look for groups with this sum among the oldest open invoices, within the stated limits.

    Example: open 310.00, 95.20 and 41.00, target 405.20: one group, the first two.
    """
    oldest = sorted(invoices, key=lambda i: (i.issued_on, i.id))[: settings.max_candidates]
    search = find_subsets(
        [i.open.to_minor() for i in oldest],
        target.to_minor(),
        min_size=smallest,
        max_size=settings.max_invoices,
        max_steps=settings.max_steps,
    )
    book.effort.spend(search.steps)
    groups = [[oldest[position] for position in answer] for answer in search.answers]
    return GroupSearch(groups, complete=search.complete and len(oldest) == len(invoices))


# 5


def many_payments_one_invoice(
    line: BankLine, book: Book, settings: MatchSettings
) -> list[Proposal]:
    """Several payments name the same invoice and together pay exactly what is open.

    Example: three payments of 500.00 with "INV-20560", which has 1,500.00 open.
    A single payment that is too small is offered to a person as a part payment.
    """
    cited = book.cited_open_invoices(line)
    if len(cited) != 1 or line.amount.amount <= 0 or not line.amount < cited[0].open:
        return []
    invoice = cited[0]
    if _within_tolerance(invoice, line.amount, settings):
        return []
    group = [
        other
        for other in book.waiting_lines_citing(invoice)
        if other.amount.amount > 0 and book.cited_open_invoices(other) == [invoice]
    ]
    paid = total((other.amount for other in group), book.currency)
    if len(group) >= 2 and paid == invoice.open:
        another = any(book.is_another_customer(other, invoice) for other in group)
        evidence = (
            f"{len(group)} payments name {invoice.number}",
            f"Together they pay the {invoice.open} open on it",
        )
        ids = tuple(other.id for other in group)
        return [
            Proposal("many_payments", ids, (_settle(invoice),), _certain_if(not another), evidence)
        ]
    evidence = (
        f"The text names {invoice.number}",
        f"The payment covers {line.amount} of the {invoice.open} open",
    )
    part = Allocation(Account.RECEIVABLES, line.amount, invoice.id)
    return [Proposal("many_payments", (line.id,), (part,), Confidence.LIKELY, evidence)]


# 6


def payout_net_of_fee(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """A payment company pays out a batch of sales and keeps its fee.

    Example: 97 with "PAYOUT PO-55" for sales of 100 in batch PO-55; 3 is the fee.
    It is certain only if the fee is what the company's price list says.
    """
    invoices = book.cited_batch(line)
    if not invoices or line.amount.amount <= 0:
        return []
    gross = total((i.open for i in invoices), book.currency)
    fee = gross - line.amount
    if fee.amount < 0 or fee.amount > gross.amount * settings.max_fee_share:
        return []
    schedule = next(
        (s for s in settings.fee_schedules if plain(s.company) in plain(line.payer)), None
    )
    agreed = schedule is not None and _is_agreed_fee(fee, gross, len(invoices), schedule)
    evidence = (
        f"The text names payout {invoices[0].payout_batch} with {len(invoices)} sales",
        f"Sales of {gross} minus a fee of {fee} make {line.amount}",
        "The fee is the agreed one" if agreed else "But the fee is not the agreed one",
    )
    parts = [_settle(i) for i in invoices]
    if not fee.is_zero():
        parts.append(Allocation(Account.FEES, -fee))
    return [Proposal("payout_net_of_fee", (line.id,), tuple(parts), _certain_if(agreed), evidence)]


def _is_agreed_fee(fee: Money, gross: Money, sales: int, schedule: FeeSchedule) -> bool:
    """The fee is the agreed percentage of the sales plus the agreed amount per sale.

    Example: 2.9 % plus 0.30 on two sales of 50 is 3.50. Payment companies round every sale
    by itself, so the total may be off by half a cent for each sale.
    """
    expected = gross.amount * schedule.percent / 100 + schedule.fixed * sales
    half_a_cent = Decimal("0.5").scaleb(-digits_of(fee.currency))
    return abs(fee.amount - expected) <= half_a_cent * sales


# 7


def small_difference(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """The payment misses the invoice by a few cents, which go to the differences account.

    Example: 999.95 with "INV-20570", which has 999.99 open; the difference is -0.04.
    It is certain only if the text names the invoice.
    """
    cited = book.cited_open_invoices(line)
    if cited:
        invoices, same_name = cited, False
    elif book.names_a_number(line):
        return []
    else:
        invoices, same_name = book.open_invoices_of_payer(line)
    answers = []
    for invoice in invoices:
        difference = line.amount - invoice.open
        if difference.is_zero() or not _within_tolerance(invoice, line.amount, settings):
            continue
        sure = len(cited) == 1 and not book.is_another_customer(line, invoice)
        evidence = (
            f"The text names {invoice.number}" if cited else _payer_note(line, same_name),
            f"{invoice.number} has {invoice.open} open, the difference is {difference}",
        )
        parts = (_settle(invoice), Allocation(Account.DIFFERENCES, difference))
        answers.append(Proposal("small_difference", (line.id,), parts, _certain_if(sure), evidence))
    return answers


def _within_tolerance(invoice: Invoice, paid: Money, settings: MatchSettings) -> bool:
    """The gap is small in money and small compared with the invoice.

    Example: 0.04 on 999.99 is small. 0.40 on an invoice of 0.60 is not.
    """
    gap = abs(paid - invoice.open).amount
    one_cent = Decimal(1).scaleb(-digits_of(paid.currency))
    share = (invoice.open.amount * settings.tolerance_share).quantize(one_cent, ROUND_HALF_UP)
    return gap <= settings.tolerance and gap <= share


# 8


def duplicate_payment(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """The same money came twice, so the second payment is kept as credit for the customer.

    Example: 410.00 with "INV-20580" on 16 November, already paid with 410.00 on 2 November.
    Always for a person: the customer may want the money back.
    """
    if line.amount.amount <= 0:
        return []
    paid_before = [
        (invoice, payment)
        for invoice in book.cited_invoices(line)
        for payment in book.payments_on(invoice)
        if payment.amount == line.amount and invoice.open.is_zero()
    ]
    confidence = Confidence.LIKELY
    if not paid_before and not book.names_a_number(line):
        confidence = Confidence.POSSIBLE
        paid_before = [
            (book.invoice(payment.invoice_id), payment)
            for payment in book.equal_payments_by_payer(line)
            if (line.booked_on - payment.booked_on).days <= settings.repeat_days
        ]
    return _one_answer_per_invoice(
        "duplicate_payment", line, Account.CUSTOMER_CREDIT, confidence, paid_before
    )


# 9


def refund_or_chargeback(line: BankLine, book: Book, settings: MatchSettings) -> list[Proposal]:
    """Money went out that belongs to an invoice the customer paid before.

    Example: -185.00 with "REFUND INV-20590", paid with 185.00 earlier. A refund closes the
    matter. A chargeback opens the invoice again, because the customer still owes the money.
    Always for a person.
    """
    if line.amount.amount >= 0:
        return []
    text = plain(line.text)
    is_chargeback = any(word in text for word in _CHARGEBACK_WORDS)
    account = Account.RECEIVABLES if is_chargeback else Account.REFUNDS
    given_back = abs(line.amount)
    paid_before = [
        (invoice, payment)
        for invoice in book.cited_invoices(line)
        for payment in book.payments_on(invoice)
        if given_back <= payment.amount and given_back <= book.net_paid(invoice)
    ]
    confidence = Confidence.LIKELY
    if not paid_before and not book.names_a_number(line):
        confidence = Confidence.POSSIBLE
        paid_before = [
            (book.invoice(payment.invoice_id), payment)
            for payment in book.equal_payments_by_payer(line)
            if given_back <= book.net_paid(book.invoice(payment.invoice_id))
        ]
    rule = "chargeback" if is_chargeback else "refund"
    return _one_answer_per_invoice(rule, line, account, confidence, paid_before)


def _one_answer_per_invoice(
    rule: str,
    line: BankLine,
    account: Account,
    confidence: Confidence,
    paid_before: list[tuple[Invoice, Payment]],
) -> list[Proposal]:
    """Turn earlier payments into proposals, one for each invoice they paid."""
    how = "The text names it" if confidence is Confidence.LIKELY else "Same payer, same amount"
    answers: dict[int, Proposal] = {}
    for invoice, payment in paid_before:
        note = f"{invoice.number} was paid with {payment.amount} on {payment.booked_on}"
        part = Allocation(account, line.amount, invoice.id)
        answers[invoice.id] = Proposal(rule, (line.id,), (part,), confidence, (note, how))
    return list(answers.values())


# The order


@dataclass(frozen=True, slots=True)
class Rule:
    """A rule and the title a person sees.

    `first_payment_wins`: if two lines name the same invoice, the earlier one pays it and
    the later one goes on to the next rules, where it is recognised as a duplicate.
    """

    title: str
    find: Callable[[BankLine, Book, MatchSettings], list[Proposal]]
    first_payment_wins: bool = False


RULES: tuple[Rule, ...] = (
    Rule("Exact reference and amount", exact_reference, first_payment_wins=True),
    Rule("Amount and customer name", amount_and_name),
    Rule("Reference with a typo", reference_with_typo),
    Rule("One payment for several invoices", one_payment_many_invoices),
    Rule("Several payments for one invoice", many_payments_one_invoice),
    Rule("Payout net of fee", payout_net_of_fee),
    Rule("Small difference within tolerance", small_difference),
    Rule("Duplicate payment", duplicate_payment),
    Rule("Refund or chargeback", refund_or_chargeback),
)
