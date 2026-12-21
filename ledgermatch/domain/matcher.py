"""Runs the rules over all waiting bank lines, one rule at a time."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace

from ledgermatch.domain.book import Book
from ledgermatch.domain.explain import Explanation, explain
from ledgermatch.domain.records import BankLine, Confidence, MatchSettings, Proposal
from ledgermatch.domain.rules import RULES, Rule


@dataclass(frozen=True, slots=True)
class Refusals:
    """What people have already said no to, by rejecting a proposal or undoing a match."""

    signatures: frozenset[str] = frozenset()
    line_ids: frozenset[int] = frozenset()


@dataclass(slots=True)
class Outcome:
    """Every line ends up in exactly one of the three."""

    automatic: list[Proposal] = field(default_factory=list)
    review: dict[int, list[Proposal]] = field(default_factory=dict)
    exceptions: dict[int, Explanation] = field(default_factory=dict)


def match_lines(book: Book, settings: MatchSettings, refusals: Refusals = Refusals()) -> Outcome:
    """Try the rules in their fixed order. The first rule with an answer decides the line.

    One certain answer is matched. Any other answer, or more than one, goes to a person.
    Example: with two open invoices of 145.00 and a payment of 145.00 without a number,
    rule 2 finds two answers, so both are shown and none is picked.
    """
    outcome = Outcome()
    for rule in RULES:
        answers = _collect_answers(rule, book, settings, refusals)
        wanted_by = _count_claims(answers)
        for line_id, options in answers.items():
            if line_id not in book.waiting:
                continue  # matched a moment ago, together with another line
            if rule.first_payment_wins and not all(book.still_open(o) for o in options):
                continue  # an earlier payment took the invoice; the next rules look at this line
            if not rule.first_payment_wins:
                options = [_mark_if_contested(option, wanted_by) for option in options]
            if len(options) == 1 and options[0].confidence is Confidence.CERTAIN:
                book.settle(options[0])
                outcome.automatic.append(options[0])
            else:
                outcome.review[line_id] = options
                del book.waiting[line_id]
    for line in book.waiting.values():
        outcome.exceptions[line.id] = explain(line, book)
    return outcome


def _oldest_first(book: Book) -> list[BankLine]:
    return sorted(book.waiting.values(), key=lambda line: (line.booked_on, line.id))


def _collect_answers(
    rule: Rule, book: Book, settings: MatchSettings, refusals: Refusals
) -> dict[int, list[Proposal]]:
    """Ask one rule about every waiting line, oldest first."""
    answers: dict[int, list[Proposal]] = {}
    for line in _oldest_first(book):
        options = [
            _respect_refusals(option, refusals)
            for option in rule.find(line, book, settings)
            if option.signature() not in refusals.signatures
        ]
        if options:
            answers[line.id] = options
    return answers


def _respect_refusals(option: Proposal, refusals: Refusals) -> Proposal:
    """Once a person said no about a line, the program never matches that line by itself.

    Example: a match is undone. The next run may propose another answer, but only proposes it.
    """
    if refusals.line_ids.isdisjoint(option.line_ids):
        return option
    return _make_uncertain(option, "A person refused or undid an earlier match of this line")


def _count_claims(answers: dict[int, list[Proposal]]) -> dict[int, set[str]]:
    """For each invoice, the different proposals that want it."""
    wanted_by: dict[int, set[str]] = defaultdict(set)
    for options in answers.values():
        for option in options:
            for part in option.allocations:
                if part.invoice_id is not None:
                    wanted_by[part.invoice_id].add(option.signature())
    return wanted_by


def _mark_if_contested(option: Proposal, wanted_by: dict[int, set[str]]) -> Proposal:
    """If two different answers want one invoice, neither of them is certain.

    Example: two payments of 35.00 from the same person and one open invoice of 35.00.
    """
    invoice_ids = [a.invoice_id for a in option.allocations if a.invoice_id is not None]
    if all(len(wanted_by[invoice_id]) == 1 for invoice_id in invoice_ids):
        return option
    return _make_uncertain(option, "Another answer wants the same invoice")


def _make_uncertain(option: Proposal, note: str) -> Proposal:
    """Add a doubt to the evidence. A certain proposal becomes a likely one."""
    confidence = option.confidence
    if confidence is Confidence.CERTAIN:
        confidence = Confidence.LIKELY
    return replace(option, confidence=confidence, evidence=(*option.evidence, note))
