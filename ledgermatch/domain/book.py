"""The open invoices, past payments and waiting bank lines, arranged so a rule can look things up."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace

from ledgermatch.domain.effort import Effort, OverLimit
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
_LONGEST_NUMBER = 64  # the import refuses longer invoice numbers
# A word that this many customers share says nothing about who is paying.
_COMMON_WORD = 50
# A text of a bank line has room for about this many invoice numbers.
_MOST_CITED = 200
# With more lines given up than this, nothing in the run is certain any more.
_MOST_GIVEN_UP = 20


class Book:
    """Everything a rule may know, in one currency. Rules only read it; the matcher updates it."""

    def __init__(
        self,
        currency: str,
        invoices: Iterable[Invoice],
        payments: Iterable[Payment],
        lines: Iterable[BankLine],
        effort: Effort | None = None,
    ) -> None:
        self.currency = currency
        self.effort = effort or Effort()
        self.given_up: dict[int, tuple[BankLine, str]] = {}  # with the reason
        self.waiting: dict[int, BankLine] = {}
        self._invoices: dict[int, Invoice] = {}
        self._by_reference: dict[str, list[int]] = defaultdict(list)
        self._by_batch: dict[str, list[int]] = defaultdict(list)
        self._by_customer: dict[str, list[int]] = defaultdict(list)
        self._customers_by_words: dict[frozenset[str], list[str]] = defaultdict(list)
        self._customers_by_word: dict[str, list[str]] = defaultdict(list)
        self._number_shapes: dict[str, set[int]] = defaultdict(set)
        self._payments: dict[int, list[Payment]] = defaultdict(list)
        self._payments_by_payer: dict[frozenset[str], list[Payment]] = defaultdict(list)
        self._references: dict[int, list[str]] = {}
        self._cited: dict[int, tuple[int, ...]] = {}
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
        self._number_shapes[prefix].add(len(digits))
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
        # Once the run is over and nothing is certain any more, nobody asks for these.
        nobody_asks = self.effort.is_over and len(self.given_up) > _MOST_GIVEN_UP
        self._references[line.id] = [] if nobody_asks else possible_references(line.text)
        try:
            self.effort.next_line()
            self.effort.spend(len(line.text) // 3)  # for cutting the text into words
            self._cited[line.id] = self._find_cited(line)
        except OverLimit as limit:
            self.give_up(line, str(limit))
            return
        for invoice_id in self._cited[line.id]:
            self._lines_citing[invoice_id].append(line.id)

    def _find_cited(self, line: BankLine) -> tuple[int, ...]:
        ids: dict[int, None] = {}  # keeps the order, and looks up fast
        for reference in self.references(line):
            found = self._by_reference.get(reference, ())
            self.effort.spend(1 + len(found))
            ids |= dict.fromkeys(found)
        if len(ids) > _MOST_CITED:
            raise OverLimit(f"The text fits more than {_MOST_CITED} invoice numbers.")
        return tuple(ids)

    # Lines the rules must stop looking at

    def give_up(self, line: BankLine, reason: str) -> None:
        self.given_up[line.id] = (line, reason)
        del self.waiting[line.id]

    def may_be_wanted_by_others(self, proposal: Proposal) -> bool:
        """True if a line that was given up could pay one of these invoices.

        Example: two payments of 35.00 from one person and one invoice of 35.00. If the program
        gave up on the first payment, the second one only looks like the single answer.
        """
        if not self.given_up:
            return False
        if len(self.given_up) > _MOST_GIVEN_UP:
            return True
        ids = [part.invoice_id for part in proposal.allocations if part.invoice_id is not None]
        try:
            self.effort.next_line()
            return any(
                self._could_pay(line, self._invoices[i])
                for line, _ in self.given_up.values()
                for i in ids
            )
        except OverLimit:
            return True

    def _could_pay(self, line: BankLine, invoice: Invoice) -> bool:
        """The rules find an invoice only by a number in the text or by the name."""
        references = self.references(line)
        self.effort.spend(10 + len(references))
        numbers = (invoice.number, invoice.payout_batch)
        keys = {reference_key(number) for number in numbers if number}
        keys |= {key.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for key in keys}
        if not keys.isdisjoint(references):
            return True
        return self._compare(line.payer.strip() or line.text, invoice.customer) is not (
            NameMatch.DIFFERENT
        )

    def _compare(self, name: str, customer: str) -> NameMatch:
        """Every word of one name may meet every word of the other."""
        self.effort.spend(5 + len(name_words(name)) * len(name_words(customer)) // 10)
        return compare_names(name, customer)

    # What the text of a line says

    def invoice(self, invoice_id: int) -> Invoice:
        return self._invoices[invoice_id]

    def references(self, line: BankLine) -> list[str]:
        """Everything in the line's text that could be a number."""
        return self._references[line.id]

    def cited_invoices(self, line: BankLine) -> list[Invoice]:
        """The invoices whose number stands in the text, open or paid."""
        ids = self._cited.get(line.id, ())
        self.effort.spend(len(ids))
        return [self._invoices[i] for i in ids]

    def cited_open_invoices(self, line: BankLine) -> list[Invoice]:
        return [i for i in self.cited_invoices(line) if not i.open.is_zero()]

    def cited_batch(self, line: BankLine) -> list[Invoice]:
        """The open invoices of the payout batch the text names."""
        for reference in self.references(line):
            if reference in self._by_batch:
                self.effort.spend(len(self._by_batch[reference]))
                invoices = [self._invoices[i] for i in self._by_batch[reference]]
                return [i for i in invoices if not i.open.is_zero()]
        return []

    def names_a_number(self, line: BankLine) -> bool:
        """True if the text holds an invoice number, or something built like one."""
        self.effort.spend(len(self.references(line)))
        return any(
            reference in self._by_reference or self._is_built_like_a_number(reference)
            for reference in self.references(line)
        )

    def _is_built_like_a_number(self, reference: str) -> bool:
        """Same letters in front, about as long, and digits after them (one slip allowed).

        The letters in front are looked up, so many different invoice numbers cost nothing.
        """
        letters = len(reference) - len(reference.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
        self.effort.spend(letters // 8)
        for length in range(min(letters, _LONGEST_NUMBER) + 1):
            sizes = self._number_shapes.get(reference[:length])
            if sizes is None:
                continue
            self.effort.spend(2)
            rest, allowed = reference[length:], 1 if length else 0
            has_length = any(len(rest) + slip in sizes for slip in range(-allowed, allowed + 1))
            if has_length and sum(not c.isdigit() for c in rest) <= allowed:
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
        self.effort.spend(len(same) + len(words))
        if same:
            return [(customer, NameMatch.SAME) for customer in same]
        similar: dict[str, NameMatch] = {}
        for word in sorted(words):
            customers = self._customers_by_word.get(word, [])
            for customer in customers if len(customers) <= _COMMON_WORD else ():
                found = self._compare(name, customer)
                if found is not NameMatch.DIFFERENT:
                    similar[customer] = found
        return list(similar.items())

    def open_invoices_of_payer(self, line: BankLine) -> tuple[list[Invoice], bool]:
        """Open invoices issued by the payment date to the payer; True if the name is the same."""
        customers = self.customers_like(line)
        self.effort.spend(sum(1 + len(self._by_customer[customer]) for customer, _ in customers))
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
        self.effort.spend(len(customers))
        return bool(customers) and invoice.customer not in customers

    # What has been paid before

    def payments_on(self, invoice: Invoice) -> list[Payment]:
        payments = self._payments.get(invoice.id, [])
        self.effort.spend(len(payments))
        return payments

    def net_paid(self, invoice: Invoice) -> Money:
        return total((p.amount for p in self.payments_on(invoice)), self.currency)

    def equal_payments_by_payer(self, line: BankLine) -> list[Payment]:
        """Earlier payments by the same payer of the same size, whatever the direction now."""
        earlier = self._payments_by_payer.get(name_words(line.payer), []) if line.payer else []
        self.effort.spend(len(earlier))
        return [
            p for p in earlier if p.amount == abs(line.amount) and p.booked_on <= line.booked_on
        ]

    def looks_like_a_repeat(self, line: BankLine, days: int) -> bool:
        """True if the payer sent the same amount only a few days ago."""
        return any(
            (line.booked_on - p.booked_on).days <= days for p in self.equal_payments_by_payer(line)
        )

    def waiting_lines_citing(self, invoice: Invoice) -> list[BankLine]:
        self.effort.spend(len(self._lines_citing[invoice.id]))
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
