"""Storing bank accounts, column profiles, statements and invoices."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import timedelta

from sqlalchemy import Connection, Row, func, insert, select, update

from ledgermatch.domain.errors import ImportRefused, InvalidRequest, NotFound, StatementRefused
from ledgermatch.domain.journal import (
    entry_for_bank_line,
    entry_for_invoice,
    entry_for_opening,
)
from ledgermatch.domain.money import Money, check_size
from ledgermatch.domain.month_end import check_day
from ledgermatch.domain.records import Account
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.domain.statement import Statement, check_adds_up, fingerprints
from ledgermatch.domain.text import reference_key
from ledgermatch.importers.csv_statement import ColumnProfile
from ledgermatch.importers.invoices import NewInvoice
from ledgermatch.services import audit_log, proof
from ledgermatch.services.audit_log import Event, now
from ledgermatch.services.ledger import (
    NewEntry,
    add_entries,
    balance_minor,
    first_open_day,
    locked_through,
)
from ledgermatch.tables import bank_accounts, bank_lines, column_profiles, invoices, statements


@dataclass(frozen=True, slots=True)
class ImportResult:
    new: int
    already_there: int


# Bank accounts and column profiles


def add_bank_account(
    conn: Connection, actor: Actor, name: str, identifier: str, currency: str
) -> int:
    actor.must_be_allowed_to(Permission.IMPORT)
    identifier = identifier.replace(" ", "").upper()
    if not name.strip() or not identifier:
        raise InvalidRequest("A bank account needs a name and an IBAN or number")
    if not (name + identifier).isprintable():
        raise InvalidRequest("The name or the number holds a control character")
    try:
        Money.zero(currency)
    except ValueError as error:
        raise InvalidRequest(str(error)) from None
    taken = select(bank_accounts.c.id).where(
        (bank_accounts.c.name == name) | (bank_accounts.c.identifier == identifier)
    )
    if conn.execute(taken).first():
        raise InvalidRequest("There is a bank account with this name or number already")
    values = {"name": name, "identifier": identifier, "currency": currency}
    account_id: int = conn.execute(
        insert(bank_accounts).values(values).returning(bank_accounts.c.id)
    ).scalar_one()
    audit_log.record(conn, actor.name, [Event("add bank account", f"account {name}", {}, values)])
    return account_id


def find_bank_account(conn: Connection, name: str) -> Row[tuple[object, ...]]:
    row = conn.execute(select(bank_accounts).where(bank_accounts.c.name == name)).one_or_none()
    if row is None:
        raise NotFound(f"There is no bank account called {name!r}")
    return row


def list_bank_accounts(conn: Connection, actor: Actor) -> Sequence[Row[tuple[object, ...]]]:
    actor.must_be_allowed_to(Permission.READ)
    return conn.execute(select(bank_accounts).order_by(bank_accounts.c.name)).all()


def save_profile(conn: Connection, actor: Actor, name: str, profile: ColumnProfile) -> None:
    """Keep a column profile under a name. The same name replaces the old settings."""
    actor.must_be_allowed_to(Permission.IMPORT)
    old = conn.execute(
        select(column_profiles.c.settings).where(column_profiles.c.name == name)
    ).scalar_one_or_none()
    new = asdict(profile)
    if old is None:
        conn.execute(insert(column_profiles).values(name=name, settings=new))
    else:
        changed = update(column_profiles).where(column_profiles.c.name == name)
        conn.execute(changed.values(settings=new))
    audit_log.record(conn, actor.name, [Event("save profile", f"profile {name}", old or {}, new)])


def get_profile(conn: Connection, actor: Actor, name: str) -> ColumnProfile:
    actor.must_be_allowed_to(Permission.READ)
    settings = conn.execute(
        select(column_profiles.c.settings).where(column_profiles.c.name == name)
    ).scalar_one_or_none()
    if settings is None:
        raise NotFound(f"There is no column profile called {name!r}")
    return ColumnProfile(**settings)


def list_profiles(conn: Connection, actor: Actor) -> list[str]:
    actor.must_be_allowed_to(Permission.READ)
    return list(
        conn.execute(select(column_profiles.c.name).order_by(column_profiles.c.name)).scalars()
    )


# Statements


def import_statement(
    conn: Connection, actor: Actor, account_name: str, statement: Statement, source: str
) -> ImportResult:
    """Store the lines of a statement that are not stored yet, and post them to the ledger.

    The statement must add up by itself and must continue what is stored. If anything is
    wrong the whole statement is refused.
    """
    actor.must_be_allowed_to(Permission.IMPORT)
    account = find_bank_account(conn, account_name)
    _check_belongs_to(statement, account)
    check_size(statement.opening, statement.closing, *(line.amount for line in statement.lines))
    for day in (statement.first_day, statement.last_day, *(x.booked_on for x in statement.lines)):
        check_day(day)
    if statement.last_day > audit_log.today():
        raise ImportRefused(
            f"The statement goes to {statement.last_day}, which is in the future. "
            "A bank only books days that have come"
        )
    check_adds_up(statement)
    is_first = _check_opening(conn, account, statement)

    marks = fingerprints(statement.lines)
    known = set(
        conn.execute(
            select(bank_lines.c.fingerprint).where(
                bank_lines.c.bank_account_id == account.id,
                bank_lines.c.booked_on.between(statement.first_day, statement.last_day),
            )
        ).scalars()
    )
    new = [(m, line) for m, line in zip(marks, statement.lines, strict=True) if m not in known]
    result = ImportResult(new=len(new), already_there=len(marks) - len(new))
    if not new and not is_first:
        _check_closing(conn, account, statement)
        return result

    statement_id = conn.execute(
        insert(statements)
        .values(
            bank_account_id=account.id,
            source=source[:255],
            first_day=statement.first_day,
            last_day=statement.last_day,
            opening_minor=statement.opening.to_minor(),
            closing_minor=statement.closing.to_minor(),
            new_lines=len(new),
            imported_by=actor.name,
            imported_at=now(),
        )
        .returning(statements.c.id)
    ).scalar_one()
    entries = []
    if is_first:
        opening = entry_for_opening(statement.opening)
        entries.append(NewEntry(opening, statement.first_day, account.id))
    if new:
        rows = [
            {
                "bank_account_id": account.id,
                "statement_id": statement_id,
                "fingerprint": mark,
                "booked_on": line.booked_on,
                "amount_minor": line.amount.to_minor(),
                "payer": line.payer,
                "text": line.text,
                "reason": "New, not looked at yet.",
                "next_step": "Run the matching.",
            }
            for mark, line in new
        ]
        conn.execute(insert(bank_lines), rows)
        entries += [
            NewEntry(entry_for_bank_line(line.amount), line.booked_on, account.id)
            for _, line in new
        ]
    ledger_seal = add_entries(conn, actor.name, entries)
    _check_closing(conn, account, statement)
    facts = {
        "file": source,
        "first_day": statement.first_day.isoformat(),
        "last_day": statement.last_day.isoformat(),
        "opening": str(statement.opening),
        "closing": str(statement.closing),
        "new_lines": result.new,
        "already_there": result.already_there,
        "sealed": {**ledger_seal},
    }
    subject = f"statement {statement_id}"
    lines_seal = {"sealed": proof.statement_seal(conn, statement_id)}
    events = [Event("import statement", subject, {}, facts), Event("seal", subject, {}, lines_seal)]
    audit_log.record(conn, actor.name, events)
    return result


def _check_belongs_to(statement: Statement, account: Row[tuple[object, ...]]) -> None:
    named = statement.account.replace(" ", "").upper()
    if named and named != account.identifier:
        raise ImportRefused(f"The file is for account {named}, not for {account.name}")
    if statement.opening.currency != account.currency:
        raise ImportRefused(
            f"The file is in {statement.opening.currency}, but {account.name} is in "
            f"{account.currency}"
        )


def _check_opening(
    conn: Connection, account: Row[tuple[object, ...]], statement: Statement
) -> bool:
    """The statement must open where the stored lines end. Returns True for the first one."""
    first_day = conn.execute(
        select(func.min(statements.c.first_day)).where(statements.c.bank_account_id == account.id)
    ).scalar_one()
    if first_day is None:
        return True
    if statement.first_day < first_day:
        raise StatementRefused(
            f"The first stored statement starts on {first_day}. Import statements in date order"
        )
    if statement.first_day == first_day:
        opening_minor = conn.execute(
            select(statements.c.opening_minor)
            .where(statements.c.bank_account_id == account.id)
            .order_by(statements.c.id)
            .limit(1)
        ).scalar_one()
    else:
        day_before = statement.first_day - timedelta(days=1)
        opening_minor = balance_minor(conn, account.id, Account.BANK, day_before)
    expected = Money.from_minor(opening_minor, account.currency)
    if expected != statement.opening:
        raise StatementRefused(
            f"The statement opens at {statement.opening}, but the stored lines end at "
            f"{expected} on that day. Difference: {statement.opening - expected}. "
            "Is a statement in between missing?"
        )
    return False


def _check_closing(
    conn: Connection, account: Row[tuple[object, ...]], statement: Statement
) -> None:
    """After the import the ledger must show the closing balance of the statement."""
    minor = balance_minor(conn, account.id, Account.BANK, statement.last_day)
    stored = Money.from_minor(minor, account.currency)
    if stored != statement.closing:
        raise StatementRefused(
            f"With this statement the stored lines would close at {stored}, but the statement "
            f"closes at {statement.closing}. Difference: {statement.closing - stored}. "
            "The overlapping days differ from what was imported before"
        )


# Invoices


def import_invoices(
    conn: Connection, actor: Actor, new: Sequence[NewInvoice], source: str
) -> ImportResult:
    """Store invoices that are not stored yet. The same number with other content is refused."""
    actor.must_be_allowed_to(Permission.IMPORT)
    stored = {reference_key(row.number): row for row in conn.execute(select(invoices))}
    fresh: dict[str, NewInvoice] = {}
    for invoice in new:
        check_size(invoice.amount)
        check_day(invoice.issued_on)
        key = reference_key(invoice.number)
        old = stored.get(key)
        if old is not None and old.number != invoice.number:
            raise ImportRefused(f"{invoice.number} is stored already, written as {old.number}")
        same_as_old = old is not None and (
            (old.customer, old.issued_on, old.currency, old.total_minor)
            == (
                invoice.customer,
                invoice.issued_on,
                invoice.amount.currency,
                invoice.amount.to_minor(),
            )
        )
        if old is not None and not same_as_old:
            raise ImportRefused(f"{invoice.number} is stored already with other details")
        if fresh.get(key, invoice) != invoice:
            raise ImportRefused(f"{invoice.number} is in the file twice with different details")
        if old is None:
            fresh[key] = invoice
    result = ImportResult(new=len(fresh), already_there=len(new) - len(fresh))
    if not fresh:
        return result
    before = proof.newest_line_id(conn)
    rows = [
        {
            "imported_by": actor.name,
            "lines_before": before,
            "number": i.number,
            "customer": i.customer,
            "issued_on": i.issued_on,
            "currency": i.amount.currency,
            "total_minor": i.amount.to_minor(),
            "open_minor": i.amount.to_minor(),
            "payout_batch": i.payout_batch,
        }
        for i in fresh.values()
    ]
    returning_ids = insert(invoices).returning(invoices.c.id, sort_by_parameter_order=True)
    ids = conn.execute(returning_ids, rows).scalars().all()
    # An invoice that arrives after the lock keeps its date and is booked on the first open day.
    locked = locked_through(conn)
    entries = [
        NewEntry(
            entry_for_invoice(invoice_id, invoice.amount), first_open_day(locked, invoice.issued_on)
        )
        for invoice_id, invoice in zip(ids, fresh.values(), strict=True)
    ]
    seal = add_entries(conn, actor.name, entries)
    facts = {
        "file": source,
        "new": result.new,
        "already_there": result.already_there,
        "sealed": seal,
    }
    subject = f"file {source}"[:100]
    own_seal = {"sealed": proof.invoice_seal(conn, min(ids), max(ids))}
    events = [Event("import invoices", subject, {}, facts), Event("seal", subject, {}, own_seal)]
    audit_log.record(conn, actor.name, events)
    return result
