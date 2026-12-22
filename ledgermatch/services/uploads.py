"""Files that wait between the preview and the import. They belong to one person."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, delete, func, insert, select, update

from ledgermatch.domain.errors import NotFound
from ledgermatch.domain.roles import Permission
from ledgermatch.services.audit_log import now
from ledgermatch.services.sign_in import Session
from ledgermatch.tables import uploads

_HOURS = 2
_PER_PERSON = 5


@dataclass(frozen=True, slots=True)
class Upload:
    id: str
    kind: str
    filename: str
    content: bytes
    options: Mapping[str, Any]


def keep(
    conn: Connection,
    who: Session,
    kind: str,
    filename: str,
    content: bytes,
    options: Mapping[str, Any],
    most_bytes: int = 0,
) -> str:
    """Store a file for a while. Returns an id nobody can guess.

    With `most_bytes` all waiting files together stay below it: the oldest ones go first.
    """
    who.actor.must_be_allowed_to(Permission.IMPORT)
    too_old = (datetime.now(UTC) - timedelta(hours=_HOURS)).isoformat(timespec="seconds")
    conn.execute(delete(uploads).where(uploads.c.created_at < too_old))
    mine = select(uploads.c.id).where(uploads.c.user_id == who.user_id)
    newest_first = mine.order_by(uploads.c.created_at.desc(), uploads.c.id)
    extra = conn.execute(newest_first).scalars().all()[_PER_PERSON - 1 :]
    conn.execute(delete(uploads).where(uploads.c.id.in_(extra)))
    if most_bytes:
        size, room = func.length(uploads.c.content), most_bytes - len(content)
        for waiting in conn.execute(
            select(uploads.c.id, size.label("size")).order_by(uploads.c.created_at.desc())
        ).all():
            room -= waiting.size
            if room < 0:
                conn.execute(delete(uploads).where(uploads.c.id == waiting.id))
    upload_id = secrets.token_urlsafe(32)
    row = {
        "id": upload_id,
        "user_id": who.user_id,
        "kind": kind,
        "filename": filename[-255:],
        "content": content,
        "options": dict(options),
        "created_at": now(),
    }
    conn.execute(insert(uploads).values(row))
    return upload_id


def get(conn: Connection, who: Session, upload_id: str) -> Upload:
    who.actor.must_be_allowed_to(Permission.IMPORT)
    mine = (uploads.c.id == upload_id, uploads.c.user_id == who.user_id)
    row = conn.execute(select(uploads).where(*mine)).one_or_none()
    if row is None:
        raise NotFound("This file is not here any more. Choose it again")
    return Upload(row.id, row.kind, row.filename, row.content, row.options)


def set_options(conn: Connection, who: Session, upload_id: str, options: Mapping[str, Any]) -> None:
    get(conn, who, upload_id)
    conn.execute(update(uploads).where(uploads.c.id == upload_id).values(options=dict(options)))


def forget(conn: Connection, who: Session, upload_id: str) -> None:
    mine = (uploads.c.id == upload_id, uploads.c.user_id == who.user_id)
    conn.execute(delete(uploads).where(*mine))
