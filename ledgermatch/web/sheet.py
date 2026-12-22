"""Sets a match out as a sum on paper, with the bank's words and the invoices in one colour.

A piece is something the bank wrote that points to invoices: a number, a payout number or a
name. Every piece gets the next highlighter colour. From the fifth piece on it gets a number.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache

from ledgermatch.domain.money import Money, total
from ledgermatch.domain.records import Account, Allocation, BankLine, Invoice
from ledgermatch.domain.text import NameMatch, compare_names, find_typo, reference_key
from ledgermatch.services.review import MatchView
from ledgermatch.web.words import ACCOUNT_WORDS, count, day, money, plain_words

_WORD = re.compile(r"[^\W_]+")
_TONES = ("y", "g", "p", "b")
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

type Span = tuple[int, int]

NAMED = "Number is in the payment text"


@dataclass(slots=True)
class Piece:
    """`spans` says where it stands: (line id, "payer" or "text") to positions."""

    spans: dict[tuple[int, str], list[Span]]
    tone: str = ""
    marker: int = 0


@dataclass(frozen=True, slots=True)
class Segment:
    text: str
    piece: Piece | None = None


@dataclass(frozen=True, slots=True)
class Said:
    """One bank line, cut into segments."""

    line: BankLine
    payer: list[Segment]
    text: list[Segment]


@dataclass(slots=True)
class Band:
    """One addend of the sum. Without a piece it is a plain row."""

    title: str
    who: str
    detail: str
    why: str
    amount: Money
    piece: Piece | None = None
    inside: list[tuple[str, str, Money]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Sheet:
    match: MatchView
    said: list[Said]
    bands: list[Band]
    total: Money
    equal: str
    note: str
    needs_you: list[str]


def find_words(text: str, accept: Callable[[str], bool]) -> list[Span]:
    """Where up to three neighbouring words together are what we look for.

    Example: in "paid INV 20451 thanks" the key INV20451 stands at "INV 20451".
    """
    words = _words_of(text)
    found: list[Span] = []
    taken: set[int] = set()  # positions of words that belong to a find already
    for length in (1, 2, 3):
        for first in range(len(words) - length + 1):
            group = words[first : first + length]
            if accept("".join(word[2] for word in group)):
                positions = range(first, first + length)
                if taken.isdisjoint(positions):
                    found.append((group[0][0], group[-1][1]))
                    taken.update(positions)
    return found


@lru_cache(maxsize=1_000)
def _words_of(text: str) -> list[tuple[int, int, str]]:
    """Start, end and key of every word. A match may look for 200 numbers in the same text."""
    return [(m.start(), m.end(), reference_key(m.group())) for m in _WORD.finditer(text)]


def _where(
    lines: tuple[BankLine, ...], accept: Callable[[str], bool]
) -> dict[tuple[int, str], list[Span]]:
    spans = {(line.id, "text"): find_words(line.text, accept) for line in lines}
    return {place: found for place, found in spans.items() if found}


def _find_number(lines: tuple[BankLine, ...], number: str) -> dict[tuple[int, str], list[Span]]:
    """The whole number if the bank wrote it whole, otherwise its digits."""
    key = reference_key(number)
    digits = key.lstrip(_LETTERS)
    return _where(lines, lambda word: word == key) or _where(
        lines, lambda word: word == digits and len(digits) >= 5
    )


def build_sheet(match: MatchView, invoices: Mapping[int, Invoice], largest_group: int) -> Sheet:
    """`invoices` holds the invoices of the match, `largest_group` is MatchSettings.max_invoices."""
    pieces: list[Piece] = []
    if match.rule == "payout_net_of_fee":
        bands = _payout_bands(match, invoices, pieces)
    else:
        bands = _bands(match, invoices, pieces)
    for position, piece in enumerate(pieces):
        piece.tone = _TONES[position] if position < len(_TONES) else ""
        piece.marker = 0 if piece.tone else position + 1
    currency = match.lines[0].amount.currency
    equal, note = _sum_words(match, invoices, bands, largest_group)
    return Sheet(
        match=match,
        said=[
            Said(
                line,
                _cut(line.id, "payer", line.payer, pieces),
                _cut(line.id, "text", line.text, pieces),
            )
            for line in match.lines
        ],
        bands=bands,
        total=total((line.amount for line in match.lines), currency),
        equal=equal,
        note=note,
        needs_you=_doubts(match),
    )


def _bands(match: MatchView, invoices: Mapping[int, Invoice], pieces: list[Piece]) -> list[Band]:
    bands = []
    name: Piece | None = None  # the payer's name can point to several invoices
    in_text = 0
    for part in match.allocations:
        if part.invoice_id is None:
            bands.append(_plain_band(part))
            continue
        invoice = invoices[part.invoice_id]
        band = Band(
            title=invoice.number,
            who=invoice.customer,
            detail=f"Invoice of {day(invoice.issued_on)}",
            why="Chosen by hand" if match.rule == "by_hand" else "Fits by its amount",
            amount=part.amount,
        )
        if part.account is not Account.RECEIVABLES:
            band.detail = ACCOUNT_WORDS[part.account]
        elif part.amount != invoice.total:
            band.detail += f", {money(invoice.total)} in total"
        spans = _find_number(match.lines, invoice.number)
        if spans:
            band.piece, band.why = Piece(spans), NAMED
            in_text += 1
            pieces.append(band.piece)
        elif match.rule == "reference_with_typo":
            band.piece = _typo_piece(match, invoice)
            band.why = plain_words(match.evidence[0]).partition(", close to")[0]
            band.why += f": {match.evidence[0].rpartition(': ')[2]}"
            if band.piece is not None:
                pieces.append(band.piece)
        elif _is_payer(match.lines, invoice.customer):
            if name is None:
                name = Piece(_name_spans(match.lines))
                pieces.append(name)
            band.piece = name
            band.why = (
                "Same name and amount"
                if len(match.allocations) == 1
                else "Same name, not in the text"
            )
        bands.append(band)
    unnamed = [b for b in bands if b.piece is name and name is not None]
    if in_text and len(unnamed) == 1:
        unnamed[0].why = "Equals the amount left over"
    return bands


def _payout_bands(
    match: MatchView, invoices: Mapping[int, Invoice], pieces: list[Piece]
) -> list[Band]:
    """The payout number points to all its sales, so they share one band."""
    sales = [p for p in match.allocations if p.invoice_id is not None]
    batch = invoices[sales[0].invoice_id or 0].payout_batch
    piece = Piece(_find_number(match.lines, batch))
    pieces.append(piece)
    band = Band(
        title=batch,
        who=count(len(sales), "sale", "sales"),
        detail="All sales of this payout",
        why="Payout number is in the payment text",
        amount=total((p.amount for p in sales), sales[0].amount.currency),
        piece=piece,
        inside=[
            (invoices[p.invoice_id].number, invoices[p.invoice_id].customer, p.amount)
            for p in sales
            if p.invoice_id is not None
        ],
    )
    return [band, *(_plain_band(p) for p in match.allocations if p.invoice_id is None)]


def _plain_band(part: Allocation) -> Band:
    return Band("", ACCOUNT_WORDS[part.account], "", "", part.amount)


def _typo_piece(match: MatchView, invoice: Invoice) -> Piece | None:
    key = reference_key(invoice.number)
    spans = _where(match.lines, lambda word: find_typo(word, key) is not None)
    return Piece(spans) if spans else None


def _is_payer(lines: tuple[BankLine, ...], customer: str) -> bool:
    names = [line.payer.strip() or line.text for line in lines]
    return any(compare_names(name, customer) is not NameMatch.DIFFERENT for name in names)


def _name_spans(lines: tuple[BankLine, ...]) -> dict[tuple[int, str], list[Span]]:
    return {
        (line.id, "payer" if line.payer.strip() else "text"): [(0, len(line.payer or line.text))]
        for line in lines
    }


def _cut(line_id: int, part: str, text: str, pieces: list[Piece]) -> list[Segment]:
    """Cut a text at the pieces, in reading order. Overlapping pieces: the first one wins."""
    marks = sorted(
        (start, end, position)
        for position, piece in enumerate(pieces)
        for start, end in piece.spans.get((line_id, part), ())
    )
    segments, at = [], 0
    for start, end, position in marks:
        if start < at:
            continue
        if start > at:
            segments.append(Segment(text[at:start]))
        segments.append(Segment(text[start:end], pieces[position]))
        at = end
    if at < len(text):
        segments.append(Segment(text[at:]))
    return segments


def _sum_words(
    match: MatchView, invoices: Mapping[int, Invoice], bands: list[Band], largest_group: int
) -> tuple[str, str]:
    """The line under the sum: what adds up, and what that proves."""
    paid = [p for p in match.allocations if p.invoice_id is not None]
    how_many = count(len(paid), "invoice", "invoices")
    if match.rule == "payout_net_of_fee":
        has_fee = len(bands) > 1
        words = count(len(paid), "sale", "sales") + (" minus the fee" if has_fee else "")
        return f"{words}, equal to the cent", plain_words(match.evidence[-1]).removeprefix(
            "But "
        ).capitalize()
    if match.rule == "small_difference":
        return (
            f"{how_many} and a small difference",
            "The difference goes to the differences account.",
        )
    if match.rule == "many_payments":
        invoice = invoices[paid[0].invoice_id or 0]
        if len(match.lines) == 1:
            left = invoice.open - (
                paid[0].amount if match.status != "posted" else Money.zero(invoice.open.currency)
            )
            return "Part of one invoice", f"{money(left)} of {invoice.number} stays open."
        return (
            f"{count(len(match.lines), 'payment', 'payments')}, one invoice",
            "Together equal to the cent.",
        )
    if match.rule in ("duplicate_payment", "refund", "chargeback"):
        return plain_words(match.evidence[0]), plain_words(match.evidence[1])
    note = ""
    if (
        match.rule == "many_invoices"
        and match.confidence == "likely"
        and match.evidence[0].startswith("The payer")
    ):
        named = sum(band.why == NAMED for band in bands)
        rest = f"{named} named in the text, the rest found by its amount."
        note = (
            rest
            if named
            else f"Found by trying groups of up to {largest_group} open invoices of this customer."
        )
    return f"{how_many or 'The parts'}, equal to the cent", note


_WHY_A_PERSON = {
    "exact_reference": "This needs a person because of a doubt in the payment.",
    "amount_and_name": "No invoice number is in the text, and the name is close but not the same.",
    "reference_with_typo": "The number differs from the invoice. It may be an invoice that is not imported yet.",
    "many_invoices": "Not every invoice is named in the payment.",
    "many_payments": "The payment is smaller than the invoice.",
    "payout_net_of_fee": "The fee is not the agreed one.",
    "small_difference": "The amount is not exact and no invoice number is in the text.",
    "duplicate_payment": "The customer may want the money back.",
    "refund": "Money out is never matched without a person.",
    "chargeback": "Money out is never matched without a person. The invoice opens again.",
}


def _doubts(match: MatchView) -> list[str]:
    """Why a person must look, in the engine's own words where it gave them."""
    starts = ("But ", "Another answer", "A person refused", "The search reached")
    doubts = [e.removeprefix("But ") for e in match.evidence if e.startswith(starts)]
    doubts = [plain_words(d[0].upper() + d[1:]) + "." for d in doubts]
    if match.rule == "by_hand":
        return [plain_words(e) for e in match.evidence]
    return doubts or [_WHY_A_PERSON.get(match.rule, "")]
