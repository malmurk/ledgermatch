"""Storing proposals, posting matches, and the matching run over everything that waits."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import BigInteger, Connection, Row, bindparam, func, insert, select, update

from ledgermatch.domain.book import Book
from ledgermatch.domain.errors import AlreadyDecided
from ledgermatch.domain.journal import entry_for_match
from ledgermatch.domain.matcher import Refusals, match_lines
from ledgermatch.domain.money import Money
from ledgermatch.domain.records import (
    Account,
    Allocation,
    BankLine,
    Invoice,
    MatchSettings,
    Payment,
    Proposal,
    payments_from,
)
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event, now
from ledgermatch.services.imports import find_bank_account
from ledgermatch.services.ledger import NewEntry, add_entries, first_open_day, locked_through
from ledgermatch.tables import bank_accounts, bank_lines, invoices, match_parts, matches
from ledgermatch.tables import match_lines as lines_of_match

# The life of a match
SUGGESTED = "suggested"  # found by a rule, waiting for a person
PROPOSED = "proposed"  # put forward by a person, waiting for an approver
POSTED = "posted"  # in the ledger
REJECTED = "rejected"
UNDONE = "undone"  # was posted, then cancelled by a reversal
SUPERSEDED = "superseded"  # replaced by another answer

BY_RULE = "rule"  # stands where a person's name would stand


@dataclass(frozen=True, slots=True)
class RunResult:
    automatic: int  # bank lines matched without a person
    review: int  # bank lines with one or more proposals
    exceptions: int  # bank lines without any


@dataclass(frozen=True, slots=True)
class ReadyMatch:
    """A stored match that is about to be posted."""

    id: int
    bank_account_id: int
    rule: str
    status: str
    lines: Sequence[BankLine]
    allocations: Sequence[Allocation]
    posted_on: date


def run_matching(
    conn: Connection, actor: Actor, account_name: str, settings: MatchSettings
) -> RunResult:
    """Look at every waiting line of a bank account again. Safe to repeat at any time.

    Everything happens in the caller's transaction: after a crash in the middle nothing of
    the run is stored. Proposals that people already put forward are left alone.
    """
    actor.must_be_allowed_to(Permission.RUN_MATCHING)
    account = find_bank_account(conn, account_name)
    lines = {line.id: line for line in _load_waiting_lines(conn, account)}
    book = Book(
        account.currency,
        _load_invoices(conn, account.currency),
        _load_payments(conn, account.currency),
        lines.values(),
    )
    outcome = match_lines(book, settings, _load_refusals(conn, account.id))

    _replace_suggestions(conn, account.id, outcome.review.values())
    match_ids = store_proposals(conn, account.id, outcome.automatic, SUGGESTED, BY_RULE)
    locked = locked_through(conn)
    ready = []
    for match_id, proposal in zip(match_ids, outcome.automatic, strict=True):
        its_lines = [lines[i] for i in proposal.line_ids]
        day = first_open_day(locked, max(line.booked_on for line in its_lines))
        ready.append(
            ReadyMatch(
                match_id, account.id, proposal.rule, SUGGESTED, its_lines, proposal.allocations, day
            )
        )
    post_matches(conn, BY_RULE, ready)
    reasons = [(i, "A proposal is waiting.", "Review it.") for i in outcome.review]
    reasons += [(i, e.reason, e.next_step) for i, e in outcome.exceptions.items()]
    _store_reasons(conn, reasons)

    result = RunResult(
        automatic=sum(len(p.line_ids) for p in outcome.automatic),
        review=len(outcome.review),
        exceptions=len(outcome.exceptions),
    )
    facts = {
        "automatic": result.automatic,
        "review": result.review,
        "exceptions": result.exceptions,
    }
    event = Event("run matching", f"account {account_name}", {}, facts)
    audit_log.record(conn, actor.name, [event])
    return result


# Posting

# The three guarded changes. Each WHERE says what must still be true for the change to happen.
# They are built once, because a run executes them thousands of times.
_CHANGE_STATUS = (
    update(matches)
    .where(matches.c.id == bindparam("wanted_id"))
    .where(matches.c.status == bindparam("old_status"))
    .values(status=bindparam("new"), decided_by=bindparam("who"), decided_at=bindparam("time"))
)
_TAKE_LINE = (
    update(bank_lines)
    .where(bank_lines.c.id == bindparam("wanted_id"))
    .where(bank_lines.c.match_id.is_(None))
    .values(match_id=bindparam("new_match"), reason="", next_step="")
)
_OPEN_AFTERWARDS = invoices.c.open_minor - bindparam("taken", type_=BigInteger)
_TAKE_AMOUNT = (
    update(invoices)
    .where(invoices.c.id == bindparam("wanted_id"))
    .where(_OPEN_AFTERWARDS >= 0, _OPEN_AFTERWARDS <= invoices.c.total_minor)
    .values(open_minor=_OPEN_AFTERWARDS)
    .returning(invoices.c.number, invoices.c.open_minor)
)


def post_matches(conn: Connection, actor: str, ready: Sequence[ReadyMatch]) -> None:
    """Take the lines, take the invoice amounts, and write the ledger entries.

    Every "take" step changes a row only if it is still free. If somebody was faster, no
    row changes, AlreadyDecided is raised and the whole transaction is rolled back.
    """
    entries, events = [], []
    for match in ready:
        change_status(conn, match.id, match.status, POSTED, actor)
        _take_lines(conn, match)
        before, after = _take_invoice_amounts(conn, match.allocations)
        entry = entry_for_match(match.lines, match.allocations)
        entries.append(NewEntry(entry, match.posted_on, match.bank_account_id, match.id))
        old = {"status": match.status, "open": before}
        new = {
            "status": POSTED,
            "open": after,
            "rule": match.rule,
            "lines": [line.id for line in match.lines],
            "parts": [f"{part.account.value} {part.amount}" for part in match.allocations],
            "posted_on": match.posted_on.isoformat(),
        }
        action = "match automatically" if actor == BY_RULE else "approve"
        events.append(Event(action, f"match {match.id}", old, new))
    add_entries(conn, actor, entries)
    audit_log.record(conn, actor, events)


def change_status(conn: Connection, match_id: int, old: str, new: str, actor: str) -> None:
    """Move a match to its next status, but only if it still has the old one."""
    changed = conn.execute(
        _CHANGE_STATUS,
        {"wanted_id": match_id, "old_status": old, "new": new, "who": actor, "time": now()},
    )
    if changed.rowcount != 1:
        raise AlreadyDecided("Somebody else decided this proposal a moment ago")


def _take_lines(conn: Connection, match: ReadyMatch) -> None:
    """Mark the bank lines as matched, but only if no other match has them."""
    for line in match.lines:
        changed = conn.execute(_TAKE_LINE, {"wanted_id": line.id, "new_match": match.id})
        if changed.rowcount != 1:
            raise AlreadyDecided("This bank line was matched a moment ago")


def _take_invoice_amounts(
    conn: Connection, allocations: Iterable[Allocation]
) -> tuple[dict[str, str], dict[str, str]]:
    """Lower the open amounts, but only if there is still enough open.

    Returns the open amounts before and after, by invoice number.
    """
    before, after = {}, {}
    for part in allocations:
        if part.account is not Account.RECEIVABLES or part.invoice_id is None:
            continue
        wanted = {"wanted_id": part.invoice_id, "taken": part.amount.to_minor()}
        row = conn.execute(_TAKE_AMOUNT, wanted).one_or_none()
        if row is None:
            raise AlreadyDecided("The open amount of the invoice has changed. Look at it again")
        now_open = Money.from_minor(row.open_minor, part.amount.currency)
        before[row.number] = str(now_open + part.amount)
        after[row.number] = str(now_open)
    return before, after


# Storing proposals


def store_proposals(
    conn: Connection, account_id: int, proposals: Sequence[Proposal], status: str, actor: str
) -> list[int]:
    """Store proposals with their lines and parts. Returns the ids in the same order."""
    if not proposals:
        return []
    at = now()
    rows = [
        {
            "bank_account_id": account_id,
            "rule": p.rule,
            "confidence": p.confidence.value,
            "evidence": list(p.evidence),
            "signature": p.signature(),
            "status": status,
            "proposed_by": actor,
            "proposed_at": at,
        }
        for p in proposals
    ]
    returning_ids = insert(matches).returning(matches.c.id, sort_by_parameter_order=True)
    ids = list(conn.execute(returning_ids, rows).scalars())
    line_rows = [
        {"match_id": match_id, "bank_line_id": line_id}
        for match_id, p in zip(ids, proposals, strict=True)
        for line_id in p.line_ids
    ]
    part_rows = [
        {
            "match_id": match_id,
            "account": part.account.value,
            "amount_minor": part.amount.to_minor(),
            "invoice_id": part.invoice_id,
        }
        for match_id, p in zip(ids, proposals, strict=True)
        for part in p.allocations
    ]
    conn.execute(insert(lines_of_match), line_rows)
    conn.execute(insert(match_parts), part_rows)
    return ids


def _replace_suggestions(
    conn: Connection, account_id: int, options_by_line: Iterable[Sequence[Proposal]]
) -> None:
    """Keep suggestions that still hold, close the others, add the new ones."""

    def key(rule: str, confidence: str, evidence: Sequence[str], signature: str) -> str:
        return "\n".join([rule, confidence, *evidence, signature])

    wanted = {
        key(p.rule, p.confidence.value, p.evidence, p.signature()): p
        for options in options_by_line
        for p in options
    }
    waiting = select(matches).where(
        matches.c.bank_account_id == account_id, matches.c.status == SUGGESTED
    )
    for row in conn.execute(waiting).all():
        if wanted.pop(key(row.rule, row.confidence, row.evidence, row.signature), None) is None:
            change_status(conn, row.id, SUGGESTED, SUPERSEDED, BY_RULE)
    store_proposals(conn, account_id, list(wanted.values()), SUGGESTED, BY_RULE)


def _store_reasons(conn: Connection, reasons: Sequence[tuple[int, str, str]]) -> None:
    if reasons:
        statement = (
            update(bank_lines)
            .where(bank_lines.c.id == bindparam("line_id"))
            .values(reason=bindparam("why"), next_step=bindparam("then"))
        )
        rows = [{"line_id": i, "why": reason, "then": step} for i, reason, step in reasons]
        conn.execute(statement, rows)


# Loading


def to_bank_line(row: Row[tuple[object, ...]], currency: str) -> BankLine:
    amount = Money.from_minor(row.amount_minor, currency)
    return BankLine(row.id, row.booked_on, amount, row.payer, row.text)


def _load_waiting_lines(conn: Connection, account: Row[tuple[object, ...]]) -> list[BankLine]:
    """Lines without a posted match and without a person's proposal."""
    put_forward = (
        select(lines_of_match.c.bank_line_id)
        .join(matches, matches.c.id == lines_of_match.c.match_id)
        .where(matches.c.status == PROPOSED)
    )
    query = select(bank_lines).where(
        bank_lines.c.bank_account_id == account.id,
        bank_lines.c.match_id.is_(None),
        bank_lines.c.id.not_in(put_forward),
    )
    return [to_bank_line(row, account.currency) for row in conn.execute(query)]


def _load_invoices(conn: Connection, currency: str) -> list[Invoice]:
    """All invoices of one currency. What a person's proposal wants counts as no longer open."""
    wanted: dict[int, int] = {}
    reserved = (
        select(match_parts.c.invoice_id, func.sum(match_parts.c.amount_minor).label("minor"))
        .join(matches, matches.c.id == match_parts.c.match_id)
        .where(matches.c.status == PROPOSED, match_parts.c.account == Account.RECEIVABLES.value)
        .group_by(match_parts.c.invoice_id)
    )
    for row in conn.execute(reserved):
        wanted[row.invoice_id] = max(0, int(row.minor))
    return [
        Invoice(
            id=row.id,
            number=row.number,
            customer=row.customer,
            issued_on=row.issued_on,
            total=Money.from_minor(row.total_minor, currency),
            open=Money.from_minor(max(0, row.open_minor - wanted.get(row.id, 0)), currency),
            payout_batch=row.payout_batch,
        )
        for row in conn.execute(select(invoices).where(invoices.c.currency == currency))
    ]


def _load_payments(conn: Connection, currency: str) -> list[Payment]:
    """The payment history, from every match that is in the ledger."""
    is_posted = (matches.c.status == POSTED, bank_accounts.c.currency == currency)
    lines: dict[int, list[BankLine]] = defaultdict(list)
    line_query = (
        select(bank_lines)
        .join(matches, matches.c.id == bank_lines.c.match_id)
        .join(bank_accounts, bank_accounts.c.id == matches.c.bank_account_id)
        .where(*is_posted)
    )
    for row in conn.execute(line_query):
        lines[row.match_id].append(to_bank_line(row, currency))
    parts: dict[int, list[Allocation]] = defaultdict(list)
    part_query = (
        select(match_parts)
        .join(matches, matches.c.id == match_parts.c.match_id)
        .join(bank_accounts, bank_accounts.c.id == matches.c.bank_account_id)
        .where(*is_posted)
        .order_by(match_parts.c.id)
    )
    for row in conn.execute(part_query):
        parts[row.match_id].append(to_allocation(row, currency))
    return [p for match_id, its in parts.items() for p in payments_from(its, lines[match_id])]


def to_allocation(row: Row[tuple[object, ...]], currency: str) -> Allocation:
    amount = Money.from_minor(row.amount_minor, currency)
    return Allocation(Account(row.account), amount, row.invoice_id)


def _load_refusals(conn: Connection, account_id: int) -> Refusals:
    refused = matches.c.status.in_((REJECTED, UNDONE))
    signatures = conn.execute(
        select(matches.c.signature).where(matches.c.bank_account_id == account_id, refused)
    ).scalars()
    line_ids = conn.execute(
        select(lines_of_match.c.bank_line_id)
        .join(matches, matches.c.id == lines_of_match.c.match_id)
        .where(matches.c.bank_account_id == account_id, refused)
    ).scalars()
    return Refusals(frozenset(signatures), frozenset(line_ids))
