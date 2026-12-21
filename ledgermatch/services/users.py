"""People, their roles, and the check at the start of every operation."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Connection, func, insert, select

from ledgermatch.domain.errors import InvalidRequest, NotAllowed, NotFound
from ledgermatch.domain.roles import Permission, Role, check_permission
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event
from ledgermatch.tables import users


@dataclass(frozen=True, slots=True)
class Actor:
    """The person who calls an operation. Always load it with get_actor, never from input."""

    name: str
    role: Role

    def must_be_allowed_to(self, permission: Permission) -> None:
        check_permission(self.role, permission)


def get_actor(conn: Connection, name: str) -> Actor:
    row = conn.execute(select(users).where(users.c.name == name)).one_or_none()
    if row is None:
        raise NotFound(f"There is no user called {name!r}")
    return Actor(row.name, Role(row.role))


def list_users(conn: Connection, actor: Actor) -> list[Actor]:
    actor.must_be_allowed_to(Permission.MANAGE_USERS)
    rows = conn.execute(select(users).order_by(users.c.name))
    return [Actor(row.name, Role(row.role)) for row in rows]


def add_first_approver(conn: Connection, name: str) -> Actor:
    """Create the first user of an empty database. Refused as soon as any user exists."""
    if conn.execute(select(func.count()).select_from(users)).scalar_one() > 0:
        raise NotAllowed("There are users already. An approver can add more")
    return _insert(conn, name, name, Role.APPROVER)


def add_user(conn: Connection, actor: Actor, name: str, role: Role) -> Actor:
    actor.must_be_allowed_to(Permission.MANAGE_USERS)
    return _insert(conn, actor.name, name, role)


def _insert(conn: Connection, by: str, name: str, role: Role) -> Actor:
    name = name.strip()
    if not 1 <= len(name) <= 100 or name.startswith("rule:"):
        raise InvalidRequest("A user name has 1 to 100 characters and does not start with rule:")
    if conn.execute(select(users.c.id).where(users.c.name == name)).first():
        raise InvalidRequest(f"There is a user called {name!r} already")
    conn.execute(insert(users).values(name=name, role=role.value))
    audit_log.record(conn, by, [Event("add user", f"user {name}", {}, {"role": role.value})])
    return Actor(name, role)
