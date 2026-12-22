"""Runs the rules over all waiting bank lines, one rule at a time."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace

from ledgermatch.domain.book import Book
from ledgermatch.domain.effort import OverLimit
from ledgermatch.domain.explain import Explanation, explain
from ledgermatch.domain.records import BankLine, Confidence, MatchSettings, Proposal
from ledgermatch.domain.rules import RULES, Rule

# A part of an answer is built, added up, compared and stored. Together this takes as long as
# about so many comparisons. A payout has one part for each sale.
_STEPS_PER_PART = 40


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

    A line that needs too much work is given up. It goes to the exceptions with the reason, and
    nothing it might have wanted is matched by itself any more.
    """
    outcome = Outcome()
    for rule in RULES:
        answers = _collect_answers(rule, book, settings, refusals)
        wanted_by = _count_claims(answers)
        for line_id, options in answers.items():
            if line_id not in book.waiting:
                continue  # matched a moment ago, together with another line
            if any(i in book.given_up for option in options for i in option.line_ids):
                continue  # a part of this answer was given up
            if rule.first_payment_wins and not all(book.still_open(o) for o in options):
                continue  # an earlier payment took the invoice; the next rules look at this line
            if not rule.first_payment_wins:
                options = [_mark_if_contested(option, wanted_by) for option in options]
            if len(options) == 1 and book.may_be_wanted_by_others(options[0]):
                note = "A line that nobody could look at fully may want the same invoice"
                options = [_make_uncertain(options[0], note)]
            if len(options) == 1 and options[0].confidence is Confidence.CERTAIN:
                book.settle(options[0])
                outcome.automatic.append(options[0])
            else:
                outcome.review[line_id] = options
                del book.waiting[line_id]
    for line in _oldest_first(book):
        try:
            book.effort.next_line()
            outcome.exceptions[line.id] = explain(line, book)
        except OverLimit as limit:
            book.give_up(line, str(limit))
    for line_id, (_, reason) in book.given_up.items():
        outcome.exceptions[line_id] = Explanation(reason, "Match it by hand.")
    return outcome


def _oldest_first(book: Book) -> list[BankLine]:
    return sorted(book.waiting.values(), key=lambda line: (line.booked_on, line.id))


def _collect_answers(
    rule: Rule, book: Book, settings: MatchSettings, refusals: Refusals
) -> dict[int, list[Proposal]]:
    """Ask one rule about every waiting line, oldest first."""
    answers: dict[int, list[Proposal]] = {}
    for line in _oldest_first(book):
        try:
            book.effort.next_line()
            found = rule.find(line, book, settings)
            book.effort.spend(sum(10 + _STEPS_PER_PART * len(o.allocations) for o in found))
            if len(found) > settings.max_answers:
                raise OverLimit(f"More than {settings.max_answers} answers fit this line.")
        except OverLimit as limit:
            book.give_up(line, str(limit))
            continue
        options = [
            _respect_refusals(option, refusals)
            for option in found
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
            signature = option.signature()  # it names every part, so it is made only once
            for part in option.allocations:
                if part.invoice_id is not None:
                    wanted_by[part.invoice_id].add(signature)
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
