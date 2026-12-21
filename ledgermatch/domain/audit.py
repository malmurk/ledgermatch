"""The audit trail: a list where every record carries a hash of itself and of the one before."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

FIRST_HASH = "0" * 64

type Facts = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """Who did what, when, and how things looked before and after."""

    seq: int
    at: str
    actor: str
    action: str
    subject: str
    before: Facts
    after: Facts
    previous_hash: str
    hash: str


def compute_hash(
    seq: int,
    at: str,
    actor: str,
    action: str,
    subject: str,
    before: Facts,
    after: Facts,
    previous_hash: str,
) -> str:
    """Hash everything in a record together with the hash of the record before it.

    Example: change one letter in record 5 and its hash no longer fits. Repair the hash of
    record 5 and record 6 no longer fits, because it holds the old hash of record 5.
    """
    content = [seq, at, actor, action, subject, dict(before), dict(after), previous_hash]
    text = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def find_first_break(
    records: Iterable[AuditRecord], last_seq: int, last_hash: str
) -> str | None:
    """Walk the chain from the start and describe the first problem, or return None.

    `last_seq` and `last_hash` are stored apart from the records, so that cutting off the
    end of the list is noticed too. Example: "Record 5 was changed".
    """
    expected_seq = 1
    previous_hash = FIRST_HASH
    for record in records:
        if record.seq != expected_seq:
            return f"Record {expected_seq} is missing"
        if record.previous_hash != previous_hash:
            return f"Record {record.seq} does not follow record {record.seq - 1}"
        computed = compute_hash(
            record.seq,
            record.at,
            record.actor,
            record.action,
            record.subject,
            record.before,
            record.after,
            record.previous_hash,
        )
        if record.hash != computed:
            return f"Record {record.seq} was changed"
        previous_hash = record.hash
        expected_seq += 1
    if (expected_seq - 1, previous_hash) != (last_seq, last_hash):
        return f"The list ends at record {expected_seq - 1}, but record {last_seq} was written"
    return None
