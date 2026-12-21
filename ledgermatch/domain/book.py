"""The open invoices, past payments and waiting bank lines, arranged so a rule can look things up."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace

from ledgermatch.domain.errors import CurrencyMismatch
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.records import (
    Account,
    BankLine,
    Invoice,
    Payment,
    Proposal,
    payments_from,
)
from ledgermatch.domain.text import (
    NameMatch,
    compare_names,
    name_words,
    possible_references,
    reference_key,
)

# The digits alone ("20451" for INV-20451) count as a reference from this length on.
_SHORTEST_BARE_NUMBER = 5
# A word that this many customers share says nothing about who is paying.
_COMMON_WORD = 50


class Book:
    """Everything a rule may know, in one currency. Rules only read it; the matcher updates it."""

    def __init__(
        self,
        currency: str,
        invoices: Iterable[Invoice],
        payments: Iterable[Payment],
        lines: Iterable[BankLine],
    ) -> None:
        self.currency = currency
        self.waiting: dict[int, BankLine] = {}
        self._invoices: dict[int, Invoice] = {}
        self._by_reference: dict[str, list[int]] = defaultdict(list)
        self._by_batch: dict[str, list[int]] = defaultdict(list)
        self._by_customer: dict[str, list[int]] = defaultdict(list)
        self._customers_by_words: dict[frozenset[str], list[str]] = defaultdict(list)
        self._customers_by_word: dict[str, list[str]] = defaultdict(list)
        self._number_shapes: set[tuple[str, int]] = set()
        self._payments: dict[int, list[Payment]] = defaultdict(list)
        self._payments_by_payer: dict[frozenset[str], list[Payment]] = defaultdict(list)
        self._references: dict[int, list[str]] = {}
        self._lines_citing: dict[int, list[int]] = defaultdict(list)
        self._similar: dict[str, list[tuple[str, NameMatch]]] = {}
        for invoice in invoices:
            self._add_invoice(invoice)
        for payment in payments:
            self._add_payment(payment)
        for line in lines:
            self._add_line(line)

    def _check_currency(self, amount: Money) -> None:
        if amount.currency != self.currency:
            raise CurrencyMismatch(f"This book is in {self.currency}, not {amount.currency}")

    def _add_invoice(self, invoice: Invoice) -> None:
        self._check_currency(invoice.total)
        key = reference_key(invoice.number)
        digits = key.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        prefix = key[: len(key) - len(digits)]
        self._invoices[invoice.id] = invoice
        self._number_shapes.add((prefix, len(digits)))
        for reference in {key, digits if len(digits) >= _SHORTEST_BARE_NUMBER else key}:
            self._by_reference[reference].append(invoice.id)
        if invoice.payout_batch:
            self._by_batch[reference_key(invoice.payout_batch)].append(invoice.id)
        if invoice.customer not in self._by_customer:
            words = name_words(invoice.customer)
            self._customers_by_words[words].append(invoice.customer)
            for word in words:
                self._customers_by_word[word].append(invoice.customer)
        self._by_customer[invoice.customer].append(invoice.id)

    def _add_payment(self, payment: Payment) -> None:
        self._check_currency(payment.amount)
        self._payments[payment.invoice_id].append(payment)
        self._payments_by_payer[name_words(payment.payer)].append(payment)

    def _add_line(self, line: BankLine) -> None:
        self._check_currency(line.amount)
        self.waiting[line.id] = line
        self._references[line.id] = possible_references(line.text)
        for invoice in self.cited_invoices(line):
            self._lines_citing[invoice.id].append(line.id)

    # What the text of a line says

    def invoice(self, invoice_id: int) -> Invoice:
        return self._invoices[invoice_id]

    def references(self, line: BankLine) -> list[str]:
        """Everything in the line's text that could be a number."""
        return self._references[line.id]

    def cited_invoices(self, line: BankLine) -> list[Invoice]:
        """The invoices whose number stands in the text, open or paid."""
        ids: list[int] = []
        for reference in self.references(line):
            for invoice_id in self._by_reference.get(reference, ()):
                if invoice_id not in ids:
                    ids.append(invoice_id)
        return [self._invoices[i] for i in ids]

    def cited_open_invoices(self, line: BankLine) -> list[Invoice]:
        return [i for i in self.cited_invoices(line) if not i.open.is_zero()]

    def cited_batch(self, line: BankLine) -> list[Invoice]:
        """The open invoices of the payout batch the text names."""
        for reference in self.references(line):
            if reference in self._by_batch:
                invoices = [self._invoices[i] for i in self._by_batch[reference]]
                return [i for i in invoices if not i.open.is_zero()]
        return []

    def names_a_number(self, line: BankLine) -> bool:
        """True if the text holds an invoice number, or something built like one."""
        return any(
            reference in self._by_reference or self._is_built_like_a_number(reference)
            for reference in self.references(line)
        )

    def _is_built_like_a_number(self, reference: str) -> bool:
        """Same letters in front, about as long, and digits after them (one slip allowed)."""
        for prefix, digits in self._number_shapes:
            rest = reference[len(prefix) :]
            slips = sum(not c.isdigit() for c in rest)
            allowed = 1 if prefix else 0
            if reference.startswith(prefix) and abs(len(rest) - digits) <= allowed >= slips:
                return True
        return False

    # Who is paying

    def customers_like(self, line: BankLine) -> list[tuple[str, NameMatch]]:
        """Customers with the payer's name. If the bank gives no payer, the text is used."""
        name = line.payer.strip() or line.text
        if name not in self._similar:
            self._similar[name] = self._find_customers(name)
        return self._similar[name]

    def _find_customers(self, name: str) -> list[tuple[str, NameMatch]]:
        words = name_words(name)
        same = self._customers_by_words.get(words, [])
        if same:
            return [(customer, NameMatch.SAME) for customer in same]
        similar: list[tuple[str, NameMatch]] = []
        for word in sorted(words):
            customers = self._customers_by_word.get(word, [])
            for customer in customers if len(customers) <= _COMMON_WORD else ():
                found = (customer, compare_names(name, customer))
                if found[1] is not NameMatch.DIFFERENT and found not in similar:
                    similar.append(found)
        return similar

    def open_invoices_of_payer(self, line: BankLine) -> tuple[list[Invoice], bool]:
        """Open invoices issued by the payment date to the payer; True if the name is the same."""
        customers = self.customers_like(line)
        invoices = [
            self._invoices[i] for customer, _ in customers for i in self._by_customer[customer]
        ]
        usable = [i for i in invoices if not i.open.is_zero() and i.issued_on <= line.booked_on]
        same_name = bool(customers) and all(m is NameMatch.SAME for _, m in customers)
        return usable, same_name

    def is_another_customer(self, line: BankLine, invoice: Invoice) -> bool:
        """True if the payer is a customer of ours, but not the one on this invoice."""
        if not line.payer.strip():
            return False
        customers = [customer for customer, _ in self.customers_like(line)]
        return bool(customers) and invoice.customer not in customers

    # What has been paid before

    def payments_on(self, invoice: Invoice) -> list[Payment]:
        return self._payments.get(invoice.id, [])

    def net_paid(self, invoice: Invoice) -> Money:
        return total((p.amount for p in self.payments_on(invoice)), self.currency)

    def equal_payments_by_payer(self, line: BankLine) -> list[Payment]:
        """Earlier payments by the same payer of the same size, whatever the direction now."""
        earlier = self._payments_by_payer.get(name_words(line.payer), []) if line.payer else []
        return [
            p for p in earlier if p.amount == abs(line.amount) and p.booked_on <= line.booked_on
        ]

    def looks_like_a_repeat(self, line: BankLine, days: int) -> bool:
        """True if the payer sent the same amount only a few days ago."""
        return any(
            (line.booked_on - p.booked_on).days <= days for p in self.equal_payments_by_payer(line)
        )

    def waiting_lines_citing(self, invoice: Invoice) -> list[BankLine]:
        return [self.waiting[i] for i in self._lines_citing[invoice.id] if i in self.waiting]

    # Changes, made only by the matcher

    def still_open(self, proposal: Proposal) -> bool:
        """True if every invoice in the proposal still has that much open."""
        return all(
            a.amount <= self._invoices[a.invoice_id].open
            for a in proposal.allocations
            if a.account is Account.RECEIVABLES and a.invoice_id is not None
        )

    def settle(self, proposal: Proposal) -> None:
        """Record a certain match, so that the next line sees the invoice as paid."""
        lines = [self.waiting[line_id] for line_id in proposal.line_ids]
        for part in proposal.allocations:
            if part.account is Account.RECEIVABLES and part.invoice_id is not None:
                invoice = self._invoices[part.invoice_id]
                self._invoices[invoice.id] = replace(invoice, open=invoice.open - part.amount)
        for payment in payments_from(proposal.allocations, lines):
            self._add_payment(payment)
        for line_id in proposal.line_ids:
            del self.waiting[line_id]
