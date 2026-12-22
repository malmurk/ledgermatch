"""What people do: look at proposals, put forward, edit, approve, reject, undo."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import Connection, func, or_, select, update

from ledgermatch.domain.errors import (
    AlreadyDecided,
    InvalidRequest,
    NotAllowed,
    NotFound,
    PeriodLocked,
)
from ledgermatch.domain.journal import entry_for_match
from ledgermatch.domain.money import Money, check_size
from ledgermatch.domain.records import Account, Allocation, BankLine, Confidence, Proposal
from ledgermatch.domain.roles import Actor, Permission, Role, check_four_eyes
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event, now
from ledgermatch.services.ledger import Seal, locked_through, reverse_match_entry
from ledgermatch.services.matching import (
    POSTED,
    PROPOSED,
    REJECTED,
    SUGGESTED,
    SUPERSEDED,
    UNDONE,
    ReadyMatch,
    change_status,
    post_matches,
    store_proposals,
    to_allocation,
    to_bank_line,
)
from ledgermatch.tables import (
    bank_accounts,
    bank_lines,
    invoices,
    journal_entries,
    match_lines,
    match_parts,
    matches,
    users,
)

# Where a person may send money. BANK, SALES and OPENING are never touched by a match.
_ALLOWED_ACCOUNTS = (
    Account.RECEIVABLES,
    Account.FEES,
    Account.DIFFERENCES,
    Account.CUSTOMER_CREDIT,
    Account.REFUNDS,
)
_NEEDS_INVOICE = (Account.RECEIVABLES, Account.REFUNDS)


@dataclass(frozen=True, slots=True)
class MatchView:
    """A match with everything a person needs to decide about it."""

    id: int
    bank_account_id: int
    account_name: str
    rule: str
    confidence: str
    evidence: tuple[str, ...]
    status: str
    proposed_by: str
    decided_by: str | None
    decided_at: str | None
    lines: tuple[BankLine, ...]
    allocations: tuple[Allocation, ...]
    invoice_numbers: dict[int, str]
    imported_by: dict[int, str] = field(default_factory=dict)  # who imported each invoice


@dataclass(frozen=True, slots=True)
class ExceptionItem:
    line: BankLine
    account_name: str
    reason: str
    next_step: str


@dataclass(frozen=True, slots=True)
class PartRequest:
    """One part as a person types it. Example: PartRequest("receivables", "100.00", "INV-7")."""

    account: str
    amount: str
    invoice_number: str = ""


# Looking


def get_match(conn: Connection, actor: Actor, match_id: int) -> MatchView:
    actor.must_be_allowed_to(Permission.READ)
    views = load_views(conn, [match_id])
    if not views:
        raise NotFound(f"There is no match {match_id}")
    return views[0]


def list_queue(
    conn: Connection, actor: Actor, account_name: str, *, limit: int = 50, offset: int = 0
) -> list[MatchView]:
    """Everything that waits for a person: rule suggestions and colleagues' proposals."""
    actor.must_be_allowed_to(Permission.READ)
    query = (
        select(matches.c.id)
        .join(bank_accounts, bank_accounts.c.id == matches.c.bank_account_id)
        .join(match_lines, match_lines.c.match_id == matches.c.id)
        .where(bank_accounts.c.name == account_name, matches.c.status.in_((SUGGESTED, PROPOSED)))
        .group_by(matches.c.id)
        .order_by(func.min(match_lines.c.bank_line_id), matches.c.id)
        .limit(limit)
        .offset(offset)
    )
    return load_views(conn, conn.execute(query).scalars().all())


def list_exceptions(
    conn: Connection, actor: Actor, account_name: str, *, limit: int = 50, offset: int = 0
) -> list[ExceptionItem]:
    """Unmatched lines without any proposal, each with a reason and a next step."""
    actor.must_be_allowed_to(Permission.READ)
    has_proposal = (
        select(match_lines.c.bank_line_id)
        .join(matches, matches.c.id == match_lines.c.match_id)
        .where(matches.c.status.in_((SUGGESTED, PROPOSED)))
    )
    query = (
        select(bank_lines, bank_accounts.c.currency, bank_accounts.c.name.label("account_name"))
        .join(bank_accounts, bank_accounts.c.id == bank_lines.c.bank_account_id)
        .where(
            bank_accounts.c.name == account_name,
            bank_lines.c.match_id.is_(None),
            bank_lines.c.id.not_in(has_proposal),
        )
        .order_by(bank_lines.c.booked_on, bank_lines.c.id)
        .limit(limit)
        .offset(offset)
    )
    return [
        ExceptionItem(to_bank_line(r, r.currency), r.account_name, r.reason, r.next_step)
        for r in conn.execute(query)
    ]


def load_views(conn: Connection, match_ids: Sequence[int]) -> list[MatchView]:
    heads = conn.execute(
        select(matches, bank_accounts.c.currency, bank_accounts.c.name.label("account_name"))
        .join(bank_accounts, bank_accounts.c.id == matches.c.bank_account_id)
        .where(matches.c.id.in_(match_ids))
    ).all()
    currency = {head.id: head.currency for head in heads}
    lines: dict[int, list[BankLine]] = defaultdict(list)
    line_query = (
        select(bank_lines, match_lines.c.match_id.label("of_match"))
        .join(match_lines, match_lines.c.bank_line_id == bank_lines.c.id)
        .where(match_lines.c.match_id.in_(match_ids))
        .order_by(bank_lines.c.booked_on, bank_lines.c.id)
    )
    for row in conn.execute(line_query):
        lines[row.of_match].append(to_bank_line(row, currency[row.of_match]))
    parts: dict[int, list[Allocation]] = defaultdict(list)
    numbers: dict[int, dict[int, str]] = defaultdict(dict)
    importers: dict[int, dict[int, str]] = defaultdict(dict)
    part_query = (
        select(match_parts, invoices.c.number, invoices.c.imported_by)
        .join_from(match_parts, invoices, invoices.c.id == match_parts.c.invoice_id, isouter=True)
        .where(match_parts.c.match_id.in_(match_ids))
        .order_by(match_parts.c.id)
    )
    for row in conn.execute(part_query):
        parts[row.match_id].append(to_allocation(row, currency[row.match_id]))
        if row.invoice_id is not None:
            numbers[row.match_id][row.invoice_id] = row.number
            importers[row.match_id][row.invoice_id] = row.imported_by
    views = {
        head.id: MatchView(
            id=head.id,
            bank_account_id=head.bank_account_id,
            account_name=head.account_name,
            rule=head.rule,
            confidence=head.confidence,
            evidence=tuple(head.evidence),
            status=head.status,
            proposed_by=head.proposed_by,
            decided_by=head.decided_by,
            decided_at=head.decided_at,
            lines=tuple(lines[head.id]),
            allocations=tuple(parts[head.id]),
            invoice_numbers=numbers[head.id],
            imported_by=importers[head.id],
        )
        for head in heads
    }
    return [views[i] for i in match_ids if i in views]


# Deciding


def put_forward(conn: Connection, actor: Actor, match_id: int) -> None:
    """A preparer agrees with a rule's suggestion and passes it on to an approver."""
    actor.must_be_allowed_to(Permission.PROPOSE)
    match = get_match(conn, actor, match_id)
    _must_be(match, SUGGESTED)
    change_status(conn, match_id, SUGGESTED, PROPOSED, actor.name)
    conn.execute(
        update(matches)
        .where(matches.c.id == match_id)
        .values(proposed_by=actor.name, proposed_at=now(), decided_by=None, decided_at=None)
    )
    _record_status(conn, actor, "put forward", match_id, SUGGESTED, PROPOSED)


def propose(
    conn: Connection,
    actor: Actor,
    line_ids: Sequence[int],
    parts: Sequence[PartRequest],
    note: str,
    *,
    replaces: int | None = None,
) -> int:
    """Put forward a match by hand, or an edited version of the proposal `replaces`.

    Returns the id of the new match. It is not in the ledger until an approver approves it.
    """
    actor.must_be_allowed_to(Permission.PROPOSE)
    ids = sorted(set(line_ids))
    rows = conn.execute(
        select(bank_lines, bank_accounts.c.currency)
        .join(bank_accounts, bank_accounts.c.id == bank_lines.c.bank_account_id)
        .where(bank_lines.c.id.in_(ids))
    ).all()
    if not ids or len(rows) != len(ids):
        raise NotFound("One of the bank lines does not exist")
    if len({row.bank_account_id for row in rows}) != 1:
        raise InvalidRequest("The bank lines belong to different bank accounts")
    if any(row.match_id is not None for row in rows):
        raise AlreadyDecided("One of the bank lines is matched already")
    lines = [to_bank_line(row, row.currency) for row in rows]
    allocations = tuple(_read_part(conn, part, rows[0].currency) for part in parts)
    if not allocations:
        raise InvalidRequest("Say where the money goes")
    entry_for_match(lines, allocations)  # refuses parts that do not add up

    evidence = (note.strip() or "Matched by hand",)
    proposal = Proposal("by_hand", tuple(ids), allocations, Confidence.LIKELY, evidence)
    if replaces is not None:
        old = get_match(conn, actor, replaces)
        _must_be(old, SUGGESTED, PROPOSED)
        change_status(conn, replaces, old.status, SUPERSEDED, actor.name)
        _record_status(conn, actor, "edit", replaces, old.status, SUPERSEDED)
    [match_id] = store_proposals(conn, rows[0].bank_account_id, [proposal], PROPOSED, actor.name)
    after = {
        "status": PROPOSED,
        "lines": ids,
        "parts": [f"{p.account} {p.amount} {p.invoice_number}".strip() for p in parts],
        "note": evidence[0],
        "replaces": replaces,
    }
    audit_log.record(conn, actor.name, [Event("propose", f"match {match_id}", {}, after)])
    return match_id


def _read_part(conn: Connection, part: PartRequest, currency: str) -> Allocation:
    """Turn typed text into an allocation, or say what is wrong with it."""
    try:
        account = Account(part.account)
        amount = Money(Decimal(part.amount), currency)
        check_size(amount)
    except (ValueError, ArithmeticError):
        raise InvalidRequest(f"{part.account} {part.amount!r} is not a valid part") from None
    if account not in _ALLOWED_ACCOUNTS or amount.is_zero():
        raise InvalidRequest(f"A match cannot put {amount} on {account.value}")
    if not part.invoice_number:
        if account in _NEEDS_INVOICE:
            raise InvalidRequest(f"A part on {account.value} needs an invoice")
        return Allocation(account, amount)
    invoice = conn.execute(
        select(invoices).where(invoices.c.number == part.invoice_number)
    ).one_or_none()
    if invoice is None:
        raise NotFound(f"There is no invoice {part.invoice_number}")
    if invoice.currency != currency:
        raise InvalidRequest(
            f"{invoice.number} is in {invoice.currency}, the bank line in {currency}"
        )
    return Allocation(account, amount, invoice.id)


def why_not_approve(conn: Connection, actor: Actor, match: MatchView) -> tuple[str, str]:
    """Why this approver must leave the match to somebody else, and who can accept it.

    Both are empty if nothing stands in the way. An invented invoice looks like a real one to
    the rules, so whoever imported an invoice must not be the one who lets it take money.
    """
    own = [match.invoice_numbers[i] for i, who in match.imported_by.items() if who == actor.name]
    if match.proposed_by == actor.name:
        why = "You put this forward yourself."
    elif own:
        why = f"You imported {own[0]} yourself."
    else:
        return "", ""
    barred = {actor.name, match.proposed_by, *match.imported_by.values()}
    approvers = select(users.c.name).where(users.c.role == Role.APPROVER.value)
    names = conn.execute(approvers.order_by(users.c.name)).scalars()
    can = [name for name in names if name not in barred]
    if not can:
        return why, "Another approver must accept it. There is none yet who can, so add one."
    return why, f"Another approver must accept it: {' or '.join(can[:4])}."


def approve(conn: Connection, actor: Actor, match_id: int, posted_on: date | None = None) -> None:
    """Post a proposal to the ledger. Nobody approves what they put forward themselves, and
    nobody approves a match on an invoice that they imported themselves.

    The entry gets the date of the bank line. If that month is locked, give a day in an open
    month, not later than today.
    """
    actor.must_be_allowed_to(Permission.APPROVE)
    match = get_match(conn, actor, match_id)
    _must_be(match, SUGGESTED, PROPOSED)
    check_four_eyes(match.proposed_by, actor.name, "put this match forward")
    why, who_can = why_not_approve(conn, actor, match)
    if why:
        raise NotAllowed(f"{why} {who_can}")
    day = _entry_day(conn, max(line.booked_on for line in match.lines), posted_on)
    ready = ReadyMatch(
        match.id,
        match.bank_account_id,
        match.rule,
        match.status,
        match.lines,
        match.allocations,
        day,
    )
    post_matches(conn, actor.name, [ready])
    _close_other_answers(conn, actor, match)


def _close_other_answers(conn: Connection, actor: Actor, match: MatchView) -> None:
    """The lines are matched now, so other proposals for them are closed."""
    others = conn.execute(
        select(matches.c.id, matches.c.status)
        .join(match_lines, match_lines.c.match_id == matches.c.id)
        .where(
            match_lines.c.bank_line_id.in_([line.id for line in match.lines]),
            or_(matches.c.status == SUGGESTED, matches.c.status == PROPOSED),
        )
        .distinct()
    ).all()
    for other in others:
        change_status(conn, other.id, other.status, SUPERSEDED, actor.name)
        _record_status(conn, actor, "close", other.id, other.status, SUPERSEDED)


def reject(conn: Connection, actor: Actor, match_id: int, reason: str) -> None:
    """Say no to a proposal. The same answer is not offered again for these lines."""
    actor.must_be_allowed_to(Permission.PROPOSE)
    match = get_match(conn, actor, match_id)
    _must_be(match, SUGGESTED, PROPOSED)
    change_status(conn, match_id, match.status, REJECTED, actor.name)
    _set_reason(conn, match, "The proposal was rejected.", "Match it by hand.")
    _record_status(conn, actor, "reject", match_id, match.status, REJECTED, reason)


def undo(
    conn: Connection, actor: Actor, match_id: int, reason: str, posted_on: date | None = None
) -> None:
    """Cancel a posted match with a reversal. The bank lines and the invoices are free again.

    The reversal gets the date of the original entry. If that month is locked, give a day
    in an open month: the locked month keeps its numbers.
    """
    actor.must_be_allowed_to(Permission.UNDO)
    match = get_match(conn, actor, match_id)
    _must_be(match, POSTED)
    if not reason.strip():
        raise InvalidRequest("Say why the match is undone")
    day = _entry_day(conn, _posting_day(conn, match_id), posted_on)
    change_status(conn, match_id, POSTED, UNDONE, actor.name)
    conn.execute(update(bank_lines).where(bank_lines.c.match_id == match_id).values(match_id=None))
    _set_reason(conn, match, "An earlier match was undone.", "Match it by hand, or run again.")
    for part in match.allocations:
        if part.account is Account.RECEIVABLES and part.invoice_id is not None:
            _give_back(conn, part.invoice_id, part.amount.to_minor())
    seal = reverse_match_entry(conn, actor.name, match_id, day)
    _record_status(conn, actor, "undo", match_id, POSTED, UNDONE, reason, seal)


def _entry_day(conn: Connection, natural: date, wished: date | None) -> date:
    """The day of an entry. Another day than the natural one is allowed only after a lock.

    Example: a line of 14 November is posted on 14 November. With November locked, the person
    gives a day from 1 December to today.
    """
    locked = locked_through(conn)
    if locked is None or natural > locked:
        if wished not in (None, natural):
            raise InvalidRequest(f"The month is open, so the entry gets the date {natural}")
        return natural
    if wished is None or wished <= locked:
        raise PeriodLocked(f"{wished or natural} is in a locked month. Give a day after {locked}")
    if wished > audit_log.today():
        raise InvalidRequest(f"{wished} is in the future. The latest day is today")
    return wished


def _posting_day(conn: Connection, match_id: int) -> date:
    day: date = conn.execute(
        select(journal_entries.c.posted_on).where(
            journal_entries.c.match_id == match_id, journal_entries.c.reverses_id.is_(None)
        )
    ).scalar_one()
    return day


def _give_back(conn: Connection, invoice_id: int, minor: int) -> None:
    """Raise the open amount of an invoice again, within what the invoice allows."""
    again_open = invoices.c.open_minor + minor
    changed = conn.execute(
        update(invoices)
        .where(invoices.c.id == invoice_id, again_open >= 0, again_open <= invoices.c.total_minor)
        .values(open_minor=again_open)
    )
    if changed.rowcount != 1:
        raise InvalidRequest("A later match builds on this one. Undo the later one first")


# Small helpers


def _must_be(match: MatchView, *statuses: str) -> None:
    if match.status not in statuses:
        who = f" by {match.decided_by}" if match.decided_by else ""
        raise AlreadyDecided(f"This match is {match.status}{who}")


def _set_reason(conn: Connection, match: MatchView, reason: str, next_step: str) -> None:
    ids = [line.id for line in match.lines]
    changed = update(bank_lines).where(bank_lines.c.id.in_(ids), bank_lines.c.match_id.is_(None))
    conn.execute(changed.values(reason=reason, next_step=next_step))


def _record_status(
    conn: Connection, actor: Actor, action: str, match_id: int, old: str, new: str, note: str = "",
    seal: Seal | None = None,
) -> None:  # fmt: skip
    after: dict[str, object] = {"status": new}
    if note:
        after["note"] = note
    if seal:
        after["sealed"] = seal
    event = Event(action, f"match {match_id}", {"status": old}, after)
    audit_log.record(conn, actor.name, [event])
