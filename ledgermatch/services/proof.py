"""Compares the stored data with the audit trail, to notice changes made past the program.

Every import, posting and lock puts a hash of what it stored into its audit record, and the
audit records are a chain. docs/HOW-IT-WORKS.md says what this notices and what it does not.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from itertools import groupby

from sqlalchemy import Connection, func, select

from ledgermatch.domain.audit import AuditRecord
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.services import audit_log, ledger
from ledgermatch.tables import bank_lines, invoices, matches, period_locks, statements


def check_against_audit(conn: Connection, actor: Actor) -> list[str]:
    """Everything that does not agree with the audit trail. An empty list means all is well."""
    actor.must_be_allowed_to(Permission.READ)
    records, broken = audit_log.read_all(conn)
    if broken:
        return [f"Audit trail: {broken}"]
    return [
        *_check_entries(conn, records),
        *_check_statements(conn, records),
        *_check_invoices(conn, records),
        *_check_locks(conn, records),
        *_check_matches(conn, records),
    ]


def _seals(records: Sequence[AuditRecord], key: str) -> Iterator[tuple[AuditRecord, int, str]]:
    for record in records:
        sealed = record.after.get("sealed")
        if isinstance(sealed, dict) and key in sealed:
            yield record, int(sealed[key]), str(sealed["hash"])


def _check_entries(conn: Connection, records: Sequence[AuditRecord]) -> list[str]:
    entries = ledger.entry_texts(conn)
    waiting = next(entries, None)
    problems = []
    for record, through, expected in _seals(records, "entries_through"):
        texts = []
        while waiting is not None and waiting[0] <= through:
            texts.append(waiting[1])
            waiting = next(entries, None)
        if ledger.hash_of(iter(texts)) != expected:
            problems.append(f"Ledger entries of record {record.seq} ({record.action}) were changed")
    if waiting is not None and problems == [] and any(_seals(records, "entries_through")):
        problems.append(f"Ledger entry {waiting[0]} was added past the program")
    return problems


# Statements with their lines, and invoices


def statement_seal(conn: Connection, statement_id: int) -> ledger.Seal:
    found = {i: text for i, text in _statement_texts(conn, statement_id)}
    return {"statement": statement_id, "hash": found[statement_id]}


def _statement_texts(conn: Connection, only: int | None = None) -> Iterator[tuple[int, str]]:
    """The hash of each statement with its lines. The match of a line may change, so it is out."""
    head = select(statements).order_by(statements.c.id)
    of = bank_lines.c
    line = select(
        of.statement_id, of.id, of.bank_account_id, of.fingerprint, of.booked_on,
        of.amount_minor, of.payer, of.text,
    ).order_by(of.statement_id, of.id)  # fmt: skip
    if only is not None:
        head, line = head.where(statements.c.id == only), line.where(of.statement_id == only)
    lines = {
        key: [str(tuple(map(str, row))) for row in rows]
        for key, rows in groupby(conn.execute(line), lambda row: row.statement_id)
    }
    for row in conn.execute(head):
        yield row.id, ledger.hash_of(iter([str(tuple(map(str, row))), *lines.get(row.id, [])]))


def _check_statements(conn: Connection, records: Sequence[AuditRecord]) -> list[str]:
    found = dict(_statement_texts(conn))
    expected = {i: text for _, i, text in _seals(records, "statement")}
    return [
        f"Statement {i} or one of its bank lines was changed"
        for i, text in expected.items()
        if found.get(i) != text
    ]


def invoice_seal(conn: Connection, first: int, last: int) -> ledger.Seal:
    texts = (text for _, text in _invoice_texts(conn, first, last))
    return {"invoices_from": first, "through": last, "hash": ledger.hash_of(texts)}


def _invoice_texts(
    conn: Connection, first: int = 0, last: int | None = None
) -> Iterator[tuple[int, str]]:
    """Everything about an invoice except its open amount, which check_ledger compares."""
    columns = [c for c in invoices.c if c.name != "open_minor"]
    query = select(*columns).where(invoices.c.id >= first).order_by(invoices.c.id)
    if last is not None:
        query = query.where(invoices.c.id <= last)
    for row in conn.execute(query):
        yield row.id, str(tuple(map(str, row)))


def _check_invoices(conn: Connection, records: Sequence[AuditRecord]) -> list[str]:
    stored = dict(_invoice_texts(conn))
    problems = []
    for record, first, expected in _seals(records, "invoices_from"):
        sealed = record.after["sealed"]
        assert isinstance(sealed, dict)
        texts = (stored[i] for i in range(first, int(sealed["through"]) + 1) if i in stored)
        if ledger.hash_of(texts) != expected:
            problems.append(f"Invoices of record {record.seq} were changed")
    return problems


# Locks and matches: what the trail says must be what the tables say


def report_hash(report: object) -> str | None:
    if report is None:
        return None
    return hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()


def _check_locks(conn: Connection, records: Sequence[AuditRecord]) -> list[str]:
    expected: list[list[object]] = []
    for r in records:
        month = r.subject.removeprefix("month ")
        if r.action == "lock month":
            if expected and expected[-1][5] is None:
                expected[-1][4] = None  # an open request ends with the next lock
            day = r.after["locked_through"]
            expected.append([month, day, r.actor, r.after.get("report"), None, None])
        elif r.action == "ask to reopen month" and expected:
            next(x for x in reversed(expected) if x[0] == month and x[5] is None)[4] = r.actor
        elif r.action == "reopen month" and expected:
            next(x for x in reversed(expected) if x[0] == month and x[5] is None)[5] = r.actor
    rows = conn.execute(select(period_locks).order_by(period_locks.c.id))
    stored = [
        [
            r.month,
            r.last_day.isoformat(),
            r.locked_by,
            report_hash(r.report),
            r.asked_by,
            r.reopened_by,
        ]
        for r in rows
    ]
    return [] if stored == expected else ["The month locks differ from what the audit trail says"]


def _check_matches(conn: Connection, records: Sequence[AuditRecord]) -> list[str]:
    status: dict[int, str] = {}
    proposed: dict[int, str] = {}
    decided: dict[int, str] = {}
    for record in records:
        if not record.subject.startswith("match ") or "status" not in record.after:
            continue
        match_id = int(record.subject.removeprefix("match "))
        status[match_id] = str(record.after["status"])
        who = proposed if status[match_id] == "proposed" else decided
        who[match_id] = record.actor
    problems = []
    for row in conn.execute(select(matches).order_by(matches.c.id)):
        says = status.pop(row.id, "")
        # The rules may close their own suggestions without a record. Nothing else may happen.
        right_status = row.status == says or (
            says == "" and row.status in ("suggested", "superseded")
        )
        right_people = row.proposed_by == proposed.get(row.id, "rule") and (
            row.status in ("suggested", "proposed", "superseded")
            or row.decided_by == decided.get(row.id)
        )
        if not (right_status and right_people):
            problems.append(f"Match {row.id} differs from what the audit trail says")
    problems += [f"Match {i} is missing" for i in status]
    return problems


def newest_line_id(conn: Connection) -> int:
    return int(conn.execute(select(func.coalesce(func.max(bank_lines.c.id), 0))).scalar_one())
