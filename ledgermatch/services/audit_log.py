"""Writing and checking the audit trail."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Connection, Row, desc, insert, select, update

from ledgermatch.domain.audit import AuditRecord, Facts, compute_hash, find_first_break
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.tables import audit_head, audit_records


def now() -> str:
    """The current time in UTC as text."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class Event:
    """Something worth remembering, for example Event("approve", "match 7", before, after)."""

    action: str
    subject: str
    before: Facts
    after: Facts


def record(conn: Connection, actor: str, events: Sequence[Event]) -> None:
    """Add events to the end of the chain, in the same transaction as the change itself."""
    if not events:
        return
    head = conn.execute(select(audit_head)).one()
    seq, previous_hash, at = head.last_seq, head.last_hash, now()
    rows = []
    for event in events:
        seq += 1
        fields = (seq, at, actor, event.action, event.subject, event.before, event.after)
        new_hash = compute_hash(*fields, previous_hash)
        rows.append(
            {
                "seq": seq,
                "at": at,
                "actor": actor,
                "action": event.action,
                "subject": event.subject,
                "before": dict(event.before),
                "after": dict(event.after),
                "previous_hash": previous_hash,
                "hash": new_hash,
            }
        )
        previous_hash = new_hash
    conn.execute(insert(audit_records), rows)
    conn.execute(update(audit_head).values(last_seq=seq, last_hash=previous_hash))


def _to_record(row: Row[tuple[object, ...]]) -> AuditRecord:
    return AuditRecord(**row._mapping)


def verify(conn: Connection, actor: Actor) -> str | None:
    """Check the whole chain. Returns None if it is intact, or the first problem found."""
    actor.must_be_allowed_to(Permission.READ)
    rows = conn.execute(select(audit_records).order_by(audit_records.c.seq))
    head = conn.execute(select(audit_head)).one()
    return find_first_break((_to_record(r) for r in rows), head.last_seq, head.last_hash)


def read(
    conn: Connection, actor: Actor, *, subject: str | None = None, limit: int = 100, offset: int = 0
) -> list[AuditRecord]:
    """The newest records first, for one subject (such as "match 7") or for everything."""
    actor.must_be_allowed_to(Permission.READ)
    query = select(audit_records).order_by(desc(audit_records.c.seq)).limit(limit).offset(offset)
    if subject is not None:
        query = query.where(audit_records.c.subject == subject)
    return [_to_record(r) for r in conn.execute(query)]
