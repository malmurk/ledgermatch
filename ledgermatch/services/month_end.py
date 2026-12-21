"""The month-end report and the lock."""

from __future__ import annotations

from sqlalchemy import Connection, Row, Select, exists, func, insert, select
from sqlalchemy.orm import aliased

from ledgermatch.domain.errors import InvalidRequest, PeriodLocked
from ledgermatch.domain.journal import EntryKind
from ledgermatch.domain.money import Money
from ledgermatch.domain.month_end import Month, MonthEndReport, ReportItem
from ledgermatch.domain.records import Account
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event, now
from ledgermatch.services.imports import find_bank_account
from ledgermatch.services.ledger import balance_minor, check_ledger, locked_through
from ledgermatch.tables import (
    bank_accounts,
    bank_lines,
    journal_entries,
    match_lines,
    match_parts,
    period_locks,
    postings,
    statements,
)


def build_report(conn: Connection, actor: Actor, account_name: str, month: Month) -> MonthEndReport:
    """All numbers of one bank account in one month, as they stood on the last day."""
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)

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


def _unmatched_items(
    conn: Connection, account: Row[tuple[object, ...]], month: Month
) -> tuple[ReportItem, ...]:
    """Lines that had no match in the ledger at the end of the month, whatever came later."""
    entry, reversal = aliased(journal_entries), aliased(journal_entries)
    reversed_by_then = exists().where(
        reversal.c.reverses_id == entry.c.id, reversal.c.posted_on <= month.last_day
    )
    matched_by_then = (
        exists()
        .where(match_lines.c.bank_line_id == bank_lines.c.id)
        .where(entry.c.match_id == match_lines.c.match_id)
        .where(entry.c.kind == EntryKind.MATCH.value)
        .where(entry.c.posted_on <= month.last_day)
        .where(~reversed_by_then)
    )
    wanted = (bank_lines.c.booked_on, bank_lines.c.amount_minor, bank_lines.c.payer)
    query = select(*wanted, bank_lines.c.text, bank_lines.c.reason.label("note")).where(
        bank_lines.c.bank_account_id == account.id,
        bank_lines.c.booked_on <= month.last_day,
        ~matched_by_then,
    )
    return _to_items(conn, query, account.currency)


def _difference_items(
    conn: Connection, account: Row[tuple[object, ...]], month: Month
) -> tuple[ReportItem, ...]:
    """The lines whose match wrote something to the differences account this month."""
    query = (
        select(
            bank_lines.c.id,
            bank_lines.c.booked_on,
            match_parts.c.amount_minor,
            bank_lines.c.payer,
            bank_lines.c.text,
            journal_entries.c.kind.label("note"),
        )
        .join(match_lines, match_lines.c.bank_line_id == bank_lines.c.id)
        .join(match_parts, match_parts.c.match_id == match_lines.c.match_id)
        .join(journal_entries, journal_entries.c.match_id == match_lines.c.match_id)
        .where(
            bank_lines.c.bank_account_id == account.id,
            match_parts.c.account == Account.DIFFERENCES.value,
            journal_entries.c.posted_on.between(month.first_day, month.last_day),
        )
    )
    return _to_items(conn, query, account.currency)


def _to_items(
    conn: Connection, query: Select[tuple[object, ...]], currency: str
) -> tuple[ReportItem, ...]:
    ordered = query.order_by(bank_lines.c.booked_on, bank_lines.c.id)
    return tuple(
        ReportItem(r.booked_on, Money.from_minor(r.amount_minor, currency), r.payer, r.text, r.note)
        for r in conn.execute(ordered)
    )


def lock_month(conn: Connection, actor: Actor, month: Month) -> None:
    """Close a month, and everything before it, for all bank accounts. There is no unlock.

    Refused if a report does not balance or if the ledger check finds a problem.
    """
    actor.must_be_allowed_to(Permission.LOCK)
    locked = locked_through(conn)
    if locked is not None and month.last_day <= locked:
        raise PeriodLocked(f"{month} is locked already")
    problems = check_ledger(conn, actor).problems
    for name in conn.execute(select(bank_accounts.c.name)).scalars().all():
        problems += [f"{name}: {p}" for p in build_report(conn, actor, name, month).problems()]
    if problems:
        raise InvalidRequest(f"{month} cannot be locked. {'. '.join(problems)}")
    conn.execute(
        insert(period_locks).values(
            month=str(month), last_day=month.last_day, locked_by=actor.name, locked_at=now()
        )
    )
    before = {"locked_through": locked.isoformat() if locked else None}
    after = {"locked_through": month.last_day.isoformat()}
    audit_log.record(conn, actor.name, [Event("lock month", f"month {month}", before, after)])
