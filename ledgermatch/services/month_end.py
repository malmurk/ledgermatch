"""The month-end report, the lock, and reopening the latest locked month."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Connection,
    Row,
    Select,
    and_,
    case,
    exists,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.orm import aliased

from ledgermatch.domain.errors import AlreadyDecided, InvalidRequest, NotFound, PeriodLocked
from ledgermatch.domain.journal import EntryKind
from ledgermatch.domain.money import Money
from ledgermatch.domain.month_end import Month, MonthEndReport, ReportItem
from ledgermatch.domain.records import Account
from ledgermatch.domain.roles import Actor, Permission, check_four_eyes
from ledgermatch.services import audit_log, proof
from ledgermatch.services.audit_log import Event, now
from ledgermatch.services.imports import find_bank_account
from ledgermatch.services.ledger import balance_minor, check_ledger, locked_through
from ledgermatch.services.lists import (
    MATCHED,
    REVIEW,
    UNMATCHED,
    Total,
    out_of,
    to_total,
    waiting_ids,
)
from ledgermatch.tables import (
    bank_accounts,
    bank_lines,
    journal_entries,
    match_lines,
    period_locks,
    postings,
    statements,
)


def build_report(conn: Connection, actor: Actor, account_name: str, month: Month) -> MonthEndReport:
    """All numbers of one bank account in one month, as they stood on the last day.

    A locked month gives the report that was stored when it was locked.
    """
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    closed = conn.execute(
        select(period_locks.c.report).where(
            period_locks.c.month == str(month), period_locks.c.reopened_at.is_(None)
        )
    ).scalar_one_or_none()
    if closed and account.name in closed:
        return MonthEndReport.from_facts(account.name, month, closed[account.name])

    def money(minor: int) -> Money:
        return Money.from_minor(minor, account.currency)

    movements = _movements(conn, account.id, month)
    first_balance = -movements.pop(Account.OPENING, 0)
    closing = balance_minor(conn, account.id, Account.BANK, month.last_day)
    received = movements.pop(Account.BANK, 0) - first_balance
    unmatched_after = -balance_minor(conn, account.id, Account.UNMATCHED, month.last_day)
    unmatched_before = unmatched_after + movements.pop(Account.UNMATCHED, 0)
    locked = locked_through(conn)
    return MonthEndReport(
        account_name=account.name,
        month=month,
        locked=locked is not None and month.last_day <= locked,
        opening=money(closing - received),
        closing=money(closing),
        movements={acc: money(-minor) for acc, minor in movements.items()},
        unmatched_before=money(unmatched_before),
        unmatched_after=money(unmatched_after),
        stated_closing=_stated_closing(conn, account, month),
        unmatched_items=_unmatched_items(conn, account, month),
        difference_items=_difference_items(conn, account, month),
    )


def _movements(conn: Connection, account_id: int, month: Month) -> dict[Account, int]:
    """What the entries of the month did to each ledger account, in cents."""
    rows = conn.execute(
        select(postings.c.account, func.sum(postings.c.amount_minor).label("minor"))
        .join(journal_entries, journal_entries.c.id == postings.c.entry_id)
        .where(
            journal_entries.c.bank_account_id == account_id,
            journal_entries.c.posted_on.between(month.first_day, month.last_day),
        )
        .group_by(postings.c.account)
    )
    return {Account(row.account): int(row.minor) for row in rows}


def _stated_closing(
    conn: Connection, account: Row[tuple[object, ...]], month: Month
) -> Money | None:
    """The closing balance printed on the bank statement that ends on the last day, if any."""
    minor = conn.execute(
        select(statements.c.closing_minor)
        .where(statements.c.bank_account_id == account.id, statements.c.last_day == month.last_day)
        .order_by(statements.c.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return None if minor is None else Money.from_minor(minor, account.currency)


def month_totals(
    conn: Connection, actor: Actor, account_name: str, report: MonthEndReport
) -> dict[str, Total]:
    """The three tabs for one month, so that they agree with its report to the cent.

    Matched + to review + unmatched = closing - opening + what was unmatched before.
    """
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    month, line = report.month, bank_lines.c
    waits = and_(line.match_id.is_(None), line.id.in_(waiting_ids(account.id)))
    minor = line.amount_minor
    amounts = func.count(), func.sum(minor), func.sum(out_of(minor))

    def add_up(rows: Iterable[Sequence[Any]]) -> Total:
        found = [[int(x) for x in row] for row in rows]
        count, both, out = (sum(column) for column in zip((0, 0, 0), *found, strict=True))
        return to_total(count, both, out, account.currency)

    def select_total(*wanted: ColumnElement[bool]) -> Total:
        query = select(*amounts).where(*wanted).group_by(line.bank_account_id)
        return add_up(conn.execute(query))

    is_waiting = case((waits, 1), else_=0).label("waiting")
    by_status = select(is_waiting, *amounts).where(*_open_on(account, month.last_day))
    after = conn.execute(by_status.group_by(is_waiting)).all()
    review, unmatched = (add_up(row[1:] for row in after if row[0] == n) for n in (1, 0))
    before = select_total(*_open_on(account, month.first_day - timedelta(days=1)))
    booked = line.booked_on.between(month.first_day, month.last_day)
    new = select_total(line.bank_account_id == account.id, booked)
    matched = Total(
        before.count + new.count - review.count - unmatched.count,
        report.matched,
        before.out + new.out - review.out - unmatched.out,
    )
    return {MATCHED: matched, REVIEW: review, UNMATCHED: unmatched}


def _open_on(account: Row[tuple[object, ...]], day: date) -> list[ColumnElement[bool]]:
    """Picks the lines that had no match in the ledger at the end of a day, whatever came later."""
    entry, reversal = aliased(journal_entries), aliased(journal_entries)
    reversed_by_then = exists().where(
        reversal.c.reverses_id == entry.c.id, reversal.c.posted_on <= day
    )
    matched_by_then = (
        exists()
        .where(match_lines.c.bank_line_id == bank_lines.c.id)
        .where(entry.c.match_id == match_lines.c.match_id)
        .where(entry.c.kind == EntryKind.MATCH.value)
        .where(entry.c.posted_on <= day)
        .where(~reversed_by_then)
    )
    return [
        bank_lines.c.bank_account_id == account.id,
        bank_lines.c.booked_on <= day,
        ~matched_by_then,
    ]


def _unmatched_items(
    conn: Connection, account: Row[tuple[object, ...]], month: Month
) -> tuple[ReportItem, ...]:
    wanted = (bank_lines.c.booked_on, bank_lines.c.amount_minor, bank_lines.c.payer)
    query = select(*wanted, bank_lines.c.text, bank_lines.c.reason.label("note"))
    return _to_items(conn, query.where(*_open_on(account, month.last_day)), account.currency)


def _difference_items(
    conn: Connection, account: Row[tuple[object, ...]], month: Month
) -> tuple[ReportItem, ...]:
    """One row for each entry that wrote to the differences account this month, undone or not."""
    written = (
        select(
            journal_entries.c.match_id,
            journal_entries.c.kind.label("note"),
            func.sum(-postings.c.amount_minor).label("amount_minor"),
        )
        .join(postings, postings.c.entry_id == journal_entries.c.id)
        .where(
            journal_entries.c.bank_account_id == account.id,
            postings.c.account == Account.DIFFERENCES.value,
            journal_entries.c.posted_on.between(month.first_day, month.last_day),
        )
        .group_by(journal_entries.c.id, journal_entries.c.match_id, journal_entries.c.kind)
        .subquery()
    )
    first_line = (
        select(match_lines.c.match_id, func.min(match_lines.c.bank_line_id).label("line_id"))
        .group_by(match_lines.c.match_id)
        .subquery()
    )
    query = (
        select(
            bank_lines.c.booked_on,
            written.c.amount_minor,
            bank_lines.c.payer,
            bank_lines.c.text,
            written.c.note,
        )
        .join_from(written, first_line, first_line.c.match_id == written.c.match_id)
        .join(bank_lines, bank_lines.c.id == first_line.c.line_id)
    )
    return _to_items(conn, query, account.currency)


def _to_items(
    conn: Connection, query: Select[tuple[object, ...]], currency: str
) -> tuple[ReportItem, ...]:
    ordered = query.order_by(bank_lines.c.booked_on, bank_lines.c.id)
    return tuple(
        ReportItem(
            r.booked_on, Money.from_minor(int(r.amount_minor), currency), r.payer, r.text, r.note
        )
        for r in conn.execute(ordered)
    )


# The lock


def next_to_lock(conn: Connection) -> Month | None:
    """Months are locked in order. The first one is the month of the earliest bank statement."""
    locked = locked_through(conn)
    if locked is not None:
        return Month.of(locked).next
    first_day = conn.execute(select(func.min(statements.c.first_day))).scalar_one()
    return None if first_day is None else Month.of(first_day)


def why_not_lock(conn: Connection, month: Month) -> str:
    """Empty if the month can be locked now, otherwise the reason."""
    locked, wanted = locked_through(conn), next_to_lock(conn)
    if locked is not None and month.last_day <= locked:
        return f"{month} is locked already"
    if wanted is None:
        return "There is no bank statement yet, so there is nothing to lock"
    if month.last_day >= audit_log.today():
        return f"{month} has not ended yet. A month can be locked from the day after its last day"
    if month != wanted:
        return f"Months are locked in order. The next one is {wanted}"
    return ""


def missing_statements(conn: Connection, month: Month) -> list[str]:
    """The bank accounts without a statement up to the last day of the month."""
    last = func.max(statements.c.last_day)
    query = (
        select(bank_accounts.c.name, last.label("last"))
        .join_from(bank_accounts, statements, isouter=True)
        .group_by(bank_accounts.c.id, bank_accounts.c.name)
        .order_by(bank_accounts.c.name)
    )
    rows = conn.execute(query)
    return [row.name for row in rows if row.last is None or row.last < month.last_day]


def lock_month(conn: Connection, actor: Actor, month: Month) -> None:
    """Close a month, and everything before it, for all bank accounts.

    Refused if the month has not ended, if it is not the next one, if a report does not balance
    or if a check finds a problem. The reports are stored with the lock.
    """
    actor.must_be_allowed_to(Permission.LOCK)
    refusal = why_not_lock(conn, month)
    if refusal:
        is_locked = refusal.endswith("already")
        raise PeriodLocked(refusal) if is_locked else InvalidRequest(refusal)
    problems = check_ledger(conn, actor).problems + proof.check_against_audit(conn, actor)
    reports = {}
    for name in conn.execute(select(bank_accounts.c.name)).scalars().all():
        report = build_report(conn, actor, name, month)
        problems += [f"{name}: {p}" for p in report.problems()]
        reports[name] = report.to_facts()
    if problems:
        raise InvalidRequest(f"{month} cannot be locked. {'. '.join(problems)}")
    locked = locked_through(conn)
    # A request to reopen the month before ends here, because only the latest month can reopen.
    before = update(period_locks).where(period_locks.c.reopened_at.is_(None))
    conn.execute(before.values(asked_by=None, reason=None))
    conn.execute(
        insert(period_locks).values(
            month=str(month), last_day=month.last_day, locked_by=actor.name, locked_at=now(),
            report=reports,
        )
    )  # fmt: skip
    old = {"locked_through": locked.isoformat() if locked else None}
    new = {"locked_through": month.last_day.isoformat(), "report": proof.report_hash(reports)}
    audit_log.record(conn, actor.name, [Event("lock month", f"month {month}", old, new)])


# Reopening


def latest_lock(conn: Connection) -> Row[tuple[object, ...]] | None:
    """The lock that can be taken back, with who asked for it and why."""
    query = select(period_locks).where(period_locks.c.reopened_at.is_(None))
    return conn.execute(query.order_by(period_locks.c.last_day.desc()).limit(1)).one_or_none()


def _lock_to_reopen(conn: Connection, month: Month) -> Row[tuple[object, ...]]:
    lock = latest_lock(conn)
    if lock is None or lock.month != str(month):
        raise InvalidRequest("Only the latest locked month can be reopened")
    return lock


def ask_to_reopen(conn: Connection, actor: Actor, month: Month, reason: str) -> None:
    """The first of two steps. The month stays locked until another approver confirms."""
    actor.must_be_allowed_to(Permission.LOCK)
    reason = reason.strip()[:500]
    if not reason:
        raise InvalidRequest("Write down why the month must be reopened")
    lock = _lock_to_reopen(conn, month)
    if lock.asked_by:
        raise AlreadyDecided(f"{lock.asked_by} asked for this already")
    asked = update(period_locks).where(period_locks.c.id == lock.id)
    conn.execute(asked.values(asked_by=actor.name, reason=reason))
    event = Event("ask to reopen month", f"month {month}", {}, {"reason": reason})
    audit_log.record(conn, actor.name, [event])


def reopen_month(conn: Connection, actor: Actor, month: Month) -> None:
    """The second step, by a different approver. The closed report is kept as it was."""
    actor.must_be_allowed_to(Permission.LOCK)
    lock = _lock_to_reopen(conn, month)
    if not lock.asked_by:
        raise InvalidRequest("Another approver must ask for this first, with a reason")
    check_four_eyes(lock.asked_by, actor.name, "asked to reopen this month")
    changed = update(period_locks).where(period_locks.c.id == lock.id)
    conn.execute(changed.values(reopened_by=actor.name, reopened_at=now()))
    locked = locked_through(conn)
    old = {"locked_through": lock.last_day.isoformat()}
    new = {
        "locked_through": locked.isoformat() if locked else None,
        "asked_by": lock.asked_by,
        "reason": lock.reason,
    }
    audit_log.record(conn, actor.name, [Event("reopen month", f"month {month}", old, new)])


def earlier_closings(
    conn: Connection, actor: Actor, month: Month
) -> Sequence[Row[tuple[object, ...]]]:
    """The times this month was closed and opened again, newest first."""
    actor.must_be_allowed_to(Permission.READ)
    query = select(period_locks).where(
        period_locks.c.month == str(month), period_locks.c.reopened_at.is_not(None)
    )
    return conn.execute(query.order_by(period_locks.c.id.desc())).all()


def closed_report(
    conn: Connection, actor: Actor, month: Month, lock_id: int, account_name: str
) -> MonthEndReport:
    """The report as it was when the month was closed, also after a reopening."""
    actor.must_be_allowed_to(Permission.READ)
    query = select(period_locks.c.report).where(
        period_locks.c.id == lock_id, period_locks.c.month == str(month)
    )
    stored = conn.execute(query).scalar_one_or_none()
    if not stored or account_name not in stored:
        raise NotFound("There is no closed report for this account")
    return MonthEndReport.from_facts(account_name, month, stored[account_name])
