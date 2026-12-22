"""Storing proposals, posting matches, and the matching run over everything that waits."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import BigInteger, Connection, Row, Update, bindparam, func, insert, select, update

from ledgermatch.database import Database
from ledgermatch.domain.book import Book
from ledgermatch.domain.effort import Effort
from ledgermatch.domain.errors import AlreadyDecided
from ledgermatch.domain.journal import entry_for_match
from ledgermatch.domain.matcher import Outcome, Refusals, match_lines
from ledgermatch.domain.money import Money
from ledgermatch.domain.records import (
    Account,
    Allocation,
    BankLine,
    Confidence,
    Invoice,
    MatchSettings,
    Payment,
    Proposal,
    payments_from,
)
from ledgermatch.domain.roles import Actor, Permission, Role
from ledgermatch.services import audit_log, sign_in
from ledgermatch.services.audit_log import Event, now
from ledgermatch.services.imports import find_bank_account
from ledgermatch.services.ledger import NewEntry, add_entries, first_open_day, locked_through
from ledgermatch.tables import (
    audit_records,
    bank_accounts,
    bank_lines,
    invoices,
    match_parts,
    matches,
    users,
)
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


_TRIES = 5


def run_matching(
    database: Database, actor: Actor, account_name: str, settings: MatchSettings
) -> RunResult:
    """Look at every waiting line of a bank account again. Safe to repeat at any time.

    The rules think between two transactions, so nobody waits for them. If anything changed in
    the meantime their answer is thrown away and they start again. Storing the answer is one
    transaction: after a crash in the middle nothing of the run is stored. Proposals that
    people already put forward are left alone. All tries together may take twice the steps of one
    run at most, so changing the books again and again does not make a run endless.
    """
    actor.must_be_allowed_to(Permission.RUN_MATCHING)
    steps = 0
    for _ in range(_TRIES):
        with database.reading() as conn:
            seen = _newest_change(conn)
            account = find_bank_account(conn, account_name)
            lines = {line.id: line for line in _load_waiting_lines(conn, account)}
            book = Book(
                account.currency,
                _load_invoices(conn, account.currency),
                _load_payments(conn, account.currency),
                lines.values(),
                effort := Effort(settings.max_line_steps, settings.max_run_steps),
            )
            refusals = _load_refusals(conn, account.id)
            origins = _load_origins(conn, actor)
        outcome = match_lines(book, settings, refusals)
        automatic, held = _hold_back(outcome.automatic, origins)
        with database.writing() as conn:
            if _newest_change(conn) == seen:
                return _store_outcome(conn, actor, account, lines, outcome, automatic, held)
        steps += effort.run_steps
        if steps > settings.max_run_steps:
            break
    raise AlreadyDecided("The books changed again and again meanwhile. Run the matching once more")


def _newest_change(conn: Connection) -> int | None:
    """The number of the last audit record. Every change writes one. Signing in changes nothing."""
    changes_nothing = audit_records.c.action.in_(sign_in.CHANGES_NOTHING)
    newest = select(audit_records.c.seq).where(~changes_nothing)
    found: int | None = conn.execute(
        newest.order_by(audit_records.c.seq.desc()).limit(1)
    ).scalar_one_or_none()
    return found


# Who may let an invoice take money. An invented invoice looks like a real one to the rules, so
# a preparer who imports one must not be able to post money with it alone.


@dataclass(frozen=True, slots=True)
class _Origins:
    runner: Actor
    approvers: frozenset[str]
    invoices: Mapping[int, tuple[str, str, int]]  # number, imported by, newest line before it


def _load_origins(conn: Connection, runner: Actor) -> _Origins:
    of = invoices.c
    rows = conn.execute(select(of.id, of.number, of.imported_by, of.lines_before))
    approvers = select(users.c.name).where(users.c.role == Role.APPROVER.value)
    return _Origins(
        runner,
        frozenset(conn.execute(approvers).scalars()),
        {row.id: (row.number, row.imported_by, row.lines_before) for row in rows},
    )


def _hold_back(
    certain: Sequence[Proposal], origins: _Origins
) -> tuple[list[Proposal], list[Proposal]]:
    """Split certain matches into those that post by themselves and those an approver must see."""
    automatic, held = [], []
    for proposal in certain:
        doubt = _doubt_about_invoice(proposal, origins)
        if not doubt:
            automatic.append(proposal)
            continue
        first, *rest = proposal.evidence
        evidence = (first, doubt, *rest)
        held.append(replace(proposal, confidence=Confidence.LIKELY, evidence=evidence))
    return automatic, held


def _doubt_about_invoice(proposal: Proposal, origins: _Origins) -> str:
    """Empty if the invoices are beyond doubt, otherwise a sentence for the approver."""
    for part in proposal.allocations:
        if part.invoice_id is None:
            continue
        number, importer, lines_before = origins.invoices[part.invoice_id]
        if importer == origins.runner.name:
            return f"But {number} was imported by {importer}, who also ran the matching"
        if importer in origins.approvers:
            continue
        if min(proposal.line_ids) <= lines_before:
            return f"But {number} was imported by {importer} after this payment was in the books"
        if origins.runner.role is not Role.APPROVER:
            return f"But {number} was imported by {importer} and no approver ran the matching"
    return ""


def _store_outcome(
    conn: Connection,
    actor: Actor,
    account: Row[tuple[object, ...]],
    lines: Mapping[int, BankLine],
    outcome: Outcome,
    automatic: Sequence[Proposal],
    held: Sequence[Proposal],
) -> RunResult:
    suggested = [*outcome.review.values(), held]
    _replace_suggestions(conn, account.id, suggested)
    match_ids = store_proposals(conn, account.id, automatic, SUGGESTED, BY_RULE)
    locked = locked_through(conn)
    ready = []
    for match_id, proposal in zip(match_ids, automatic, strict=True):
        its_lines = [lines[i] for i in proposal.line_ids]
        day = first_open_day(locked, max(line.booked_on for line in its_lines))
        ready.append(
            ReadyMatch(
                match_id, account.id, proposal.rule, SUGGESTED, its_lines, proposal.allocations, day
            )
        )
    post_matches(conn, BY_RULE, ready)
    held_lines = [i for proposal in held for i in proposal.line_ids]
    reasons = [(i, "A proposal is waiting.", "Review it.") for i in (*outcome.review, *held_lines)]
    reasons += [(i, e.reason, e.next_step) for i, e in outcome.exceptions.items()]
    _store_reasons(conn, reasons)

    result = RunResult(
        automatic=sum(len(p.line_ids) for p in automatic),
        review=len(outcome.review) + len(held_lines),
        exceptions=len(outcome.exceptions),
    )
    facts = {
        "automatic": result.automatic,
        "review": result.review,
        "exceptions": result.exceptions,
    }
    event = Event("run matching", f"account {account.name}", {}, facts)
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
)


def post_matches(conn: Connection, actor: str, ready: Sequence[ReadyMatch]) -> None:
    """Take the lines, take the invoice amounts, and write the ledger entries.

    Every "take" step changes a row only if it is still free. If somebody was faster, fewer
    rows change than asked for, AlreadyDecided is raised and the whole transaction is rolled
    back. Each step is one statement for all matches, because a run posts thousands of them.
    """
    if not ready:
        return
    time = now()
    changes = [
        {"wanted_id": m.id, "old_status": m.status, "new": POSTED, "who": actor, "time": time}
        for m in ready
    ]
    _change_all(conn, _CHANGE_STATUS, changes, "Somebody else decided this proposal a moment ago")
    taken = [{"wanted_id": line.id, "new_match": m.id} for m in ready for line in m.lines]
    _change_all(conn, _TAKE_LINE, taken, "This bank line was matched a moment ago")
    opens = _take_invoice_amounts(conn, ready)

    entries, events = [], []
    for match, (before, after) in zip(ready, opens, strict=True):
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
    seal = add_entries(conn, actor, entries)
    events[-1] = replace(events[-1], after={**events[-1].after, "sealed": seal})
    audit_log.record(conn, actor, events)


def _change_all(
    conn: Connection, guarded: Update, rows: Sequence[Mapping[str, object]], refusal: str
) -> None:
    """Run a guarded change for every row. If one of them was not free any more, refuse."""
    if rows and conn.execute(guarded, rows).rowcount != len(rows):
        raise AlreadyDecided(refusal)


def change_status(conn: Connection, match_id: int, old: str, new: str, actor: str) -> None:
    """Move a match to its next status, but only if it still has the old one."""
    row = {"wanted_id": match_id, "old_status": old, "new": new, "who": actor, "time": now()}
    _change_all(conn, _CHANGE_STATUS, [row], "Somebody else decided this proposal a moment ago")


type OpenAmounts = tuple[dict[str, str], dict[str, str]]  # before and after, by invoice number


def _take_invoice_amounts(conn: Connection, ready: Sequence[ReadyMatch]) -> list[OpenAmounts]:
    """Lower the open amounts, but only if there is still enough open.

    Returns the open amounts before and after for each match, for the audit trail.
    """
    parts = [
        (part.invoice_id, part.amount)
        for match in ready
        for part in match.allocations
        if part.account is Account.RECEIVABLES and part.invoice_id is not None
    ]
    stored = _load_open_amounts(conn, sorted({invoice_id for invoice_id, _ in parts}))
    taken = [{"wanted_id": i, "taken": amount.to_minor()} for i, amount in parts]
    refusal = "The open amount of the invoice has changed. Look at it again"
    _change_all(conn, _TAKE_AMOUNT, taken, refusal)

    result: list[OpenAmounts] = []
    for match in ready:
        before: dict[str, str] = {}
        after: dict[str, str] = {}
        for part in match.allocations:
            if part.account is not Account.RECEIVABLES or part.invoice_id is None:
                continue
            number, open_minor = stored[part.invoice_id]
            left = open_minor - part.amount.to_minor()
            stored[part.invoice_id] = (number, left)
            before[number] = str(Money.from_minor(open_minor, part.amount.currency))
            after[number] = str(Money.from_minor(left, part.amount.currency))
        result.append((before, after))
    return result


def _load_open_amounts(conn: Connection, ids: Sequence[int]) -> dict[int, tuple[str, int]]:
    """Invoice number and open amount by id. Asks in portions: databases limit a list's length."""
    found: dict[int, tuple[str, int]] = {}
    for start in range(0, len(ids), 5_000):
        portion = invoices.c.id.in_(ids[start : start + 5_000])
        for row in conn.execute(
            select(invoices.c.id, invoices.c.number, invoices.c.open_minor).where(portion)
        ):
            found[row.id] = (row.number, row.open_minor)
    return found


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
