"""Storing ledger entries, and proving that the ledger is right."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import Connection, case, func, insert, select, update

from ledgermatch.domain.errors import PeriodLocked
from ledgermatch.domain.journal import Entry, Posting, reversal_of
from ledgermatch.domain.money import Money
from ledgermatch.domain.records import Account
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.services.audit_log import now
from ledgermatch.tables import (
    audit_head,
    bank_accounts,
    bank_lines,
    invoices,
    journal_entries,
    period_locks,
    postings,
)


@dataclass(frozen=True, slots=True)
class NewEntry:
    """An entry with everything the database wants to know about it."""

    entry: Entry
    posted_on: date
    bank_account_id: int | None = None
    match_id: int | None = None
    reverses_id: int | None = None


def locked_through(conn: Connection) -> date | None:
    """The last locked day, or None. Locking a month also locks everything before it."""
    in_force = select(func.max(period_locks.c.last_day)).where(period_locks.c.reopened_at.is_(None))
    last: date | None = conn.execute(in_force).scalar_one()
    return last


def first_open_day(locked: date | None, wished: date) -> date:
    """The wished day, or the first day after the lock if that day is locked.

    Example: with November locked, 14 November becomes 1 December.
    """
    if locked is None or wished > locked:
        return wished
    return locked + timedelta(days=1)


type Seal = dict[str, object]


def add_entries(conn: Connection, actor: str, new: Sequence[NewEntry]) -> Seal:
    """The only place that writes to the ledger. It never changes what is there already.

    Returns the seal of the new entries: a hash over them. The caller puts it into its audit
    record as "sealed", and services/proof.py compares the two later.
    """
    if not new:
        return {}
    locked = locked_through(conn)
    for item in new:
        if locked is not None and item.posted_on <= locked:
            raise PeriodLocked(
                f"{item.posted_on} is in a locked month. Everything up to {locked} is locked"
            )
    at = now()
    header_rows = [
        {
            "kind": item.entry.kind.value,
            "posted_on": item.posted_on,
            "bank_account_id": item.bank_account_id,
            "match_id": item.match_id,
            "reverses_id": item.reverses_id,
            "created_by": actor,
            "created_at": at,
        }
        for item in new
    ]
    returning_ids = insert(journal_entries).returning(
        journal_entries.c.id, sort_by_parameter_order=True
    )
    entry_ids = conn.execute(returning_ids, header_rows).scalars().all()
    posting_rows = [
        {
            "entry_id": entry_id,
            "account": posting.account.value,
            "currency": posting.amount.currency,
            "amount_minor": posting.amount.to_minor(),
            "invoice_id": posting.invoice_id,
        }
        for entry_id, item in zip(entry_ids, new, strict=True)
        for posting in item.entry.postings
    ]
    conn.execute(insert(postings), posting_rows)
    after = conn.execute(select(audit_head.c.last_entry)).scalar_one()
    through = max(entry_ids)
    conn.execute(update(audit_head).values(last_entry=through))
    texts = (text for _, text in entry_texts(conn, after, through))
    return {"entries_through": through, "hash": hash_of(texts)}


def hash_of(texts: Iterator[str]) -> str:
    digest = hashlib.sha256()
    for text in texts:
        digest.update(text.encode() + b"\n")
    return digest.hexdigest()


def entry_texts(
    conn: Connection, after: int = 0, through: int | None = None
) -> Iterator[tuple[int, str]]:
    """Entries with their postings as text, in the order of their ids. Input for the seal."""
    head, side = select(journal_entries), select(postings)
    if after:
        head = head.where(journal_entries.c.id > after)
        side = side.where(postings.c.entry_id > after)
    if through is not None:
        head = head.where(journal_entries.c.id <= through)
        side = side.where(postings.c.entry_id <= through)
    sides: dict[int, list[str]] = defaultdict(list)
    for row in conn.execute(side.order_by(postings.c.entry_id, postings.c.id)):
        sides[row.entry_id].append("|".join(map(str, row)))
    for row in conn.execute(head.order_by(journal_entries.c.id)):
        yield row.id, " ".join(["|".join(map(str, row)), *sides.pop(row.id, [])])


def reverse_match_entry(conn: Connection, actor: str, match_id: int, posted_on: date) -> Seal:
    """Cancel the entry of a match with its mirror image."""
    header = conn.execute(
        select(journal_entries).where(
            journal_entries.c.match_id == match_id, journal_entries.c.reverses_id.is_(None)
        )
    ).one()
    rows = conn.execute(select(postings).where(postings.c.entry_id == header.id)).all()
    original = Entry(
        header.kind,
        tuple(
            Posting(Account(r.account), Money.from_minor(r.amount_minor, r.currency), r.invoice_id)
            for r in rows
        ),
    )
    new = NewEntry(reversal_of(original), posted_on, header.bank_account_id, match_id, header.id)
    return add_entries(conn, actor, [new])


@dataclass(frozen=True, slots=True)
class LedgerCheck:
    """The proof: total debits and credits per currency, and every problem found."""

    totals: dict[str, tuple[Money, Money]]
    problems: list[str]


def check_ledger(conn: Connection, actor: Actor) -> LedgerCheck:
    """Prove that debits equal credits and that the ledger agrees with lines and invoices."""
    actor.must_be_allowed_to(Permission.READ)
    totals: dict[str, tuple[Money, Money]] = {}
    problems: list[str] = []
    amount = postings.c.amount_minor
    by_currency = select(
        postings.c.currency,
        func.sum(case((amount > 0, amount), else_=0)).label("debits"),
        func.sum(case((amount < 0, -amount), else_=0)).label("credits"),
    ).group_by(postings.c.currency)
    for row in conn.execute(by_currency):
        debits = Money.from_minor(int(row.debits), row.currency)
        credits = Money.from_minor(int(row.credits), row.currency)
        totals[row.currency] = (debits, credits)
        if debits != credits:
            problems.append(f"Debits are {debits}, credits are {credits}")

    uneven = select(postings.c.entry_id).group_by(postings.c.entry_id).having(func.sum(amount) != 0)
    problems += [f"Entry {i} does not balance" for i in conn.execute(uneven).scalars()]
    problems += _compare_invoices(conn)
    problems += _compare_bank_accounts(conn)
    return LedgerCheck(totals, problems)


def _compare_invoices(conn: Connection) -> list[str]:
    """What an invoice says is open must be what the receivables account says."""
    owed = (
        select(postings.c.invoice_id, func.sum(postings.c.amount_minor).label("owed"))
        .where(postings.c.account == Account.RECEIVABLES.value)
        .group_by(postings.c.invoice_id)
        .subquery()
    )
    wrong = (
        select(invoices.c.number)
        .join_from(invoices, owed, owed.c.invoice_id == invoices.c.id, isouter=True)
        .where(func.coalesce(owed.c.owed, 0) != invoices.c.open_minor)
    )
    return [
        f"The open amount of {n} differs from the ledger" for n in conn.execute(wrong).scalars()
    ]


def _compare_bank_accounts(conn: Connection) -> list[str]:
    """The unmatched account must hold exactly the bank lines that have no match."""
    problems = []
    for account in conn.execute(select(bank_accounts)):
        held = -balance_minor(conn, account.id, Account.UNMATCHED)
        waiting = conn.execute(
            select(func.coalesce(func.sum(bank_lines.c.amount_minor), 0)).where(
                bank_lines.c.bank_account_id == account.id, bank_lines.c.match_id.is_(None)
            )
        ).scalar_one()
        if held != waiting:
            problems.append(f"{account.name}: unmatched lines and the unmatched account differ")
    return problems


def balance_minor(
    conn: Connection, bank_account_id: int, account: Account, through: date | None = None
) -> int:
    """The balance of a ledger account for one bank account, up to and including a day."""
    query = (
        select(func.coalesce(func.sum(postings.c.amount_minor), 0))
        .join(journal_entries, journal_entries.c.id == postings.c.entry_id)
        .where(
            journal_entries.c.bank_account_id == bank_account_id,
            postings.c.account == account.value,
        )
    )
    if through is not None:
        query = query.where(journal_entries.c.posted_on <= through)
    return int(conn.execute(query).scalar_one())
