"""People, their roles, and the check at the start of every operation."""

from __future__ import annotations

from sqlalchemy import Connection, func, insert, select

from ledgermatch.domain.errors import InvalidRequest, NotAllowed, NotFound
from ledgermatch.domain.roles import Actor, Permission, Role
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event
from ledgermatch.tables import users


def get_actor(conn: Connection, name: str) -> Actor:
    row = conn.execute(select(users).where(users.c.name == name)).one_or_none()
    if row is None:
        raise NotFound(f"There is no user called {name!r}")
    return Actor(row.name, Role(row.role))


def list_users(conn: Connection, actor: Actor) -> list[Actor]:
    actor.must_be_allowed_to(Permission.MANAGE_USERS)
    rows = conn.execute(select(users).order_by(users.c.name))
    return [Actor(row.name, Role(row.role)) for row in rows]


def add_first_administrator(conn: Connection, name: str) -> Actor:
    """Create the first administrator, who adds everybody else. Works only once.

    A database from before this role existed has approvers but no administrator. It gets one here.
    """
    is_one = users.c.role == Role.ADMINISTRATOR.value
    if conn.execute(select(func.count()).select_from(users).where(is_one)).scalar_one() > 0:
        raise NotAllowed("There is an administrator already, who can add more people")
    return _insert(conn, name, name, Role.ADMINISTRATOR)


def add_user(conn: Connection, actor: Actor, name: str, role: Role) -> Actor:
    actor.must_be_allowed_to(Permission.MANAGE_USERS)
    return _insert(conn, actor.name, name, role)


def _insert(conn: Connection, by: str, name: str, role: Role) -> Actor:
    name = name.strip()
    if not 1 <= len(name) <= 100 or name.lower() == "rule":
        raise InvalidRequest("A user name has 1 to 100 characters and is not the word rule")
    if not name.isprintable():
        raise InvalidRequest("The name holds a control character")
    if conn.execute(select(users.c.id).where(users.c.name == name)).first():
        raise InvalidRequest(f"There is a user called {name!r} already")
    conn.execute(insert(users).values(name=name, role=role.value))
    audit_log.record(conn, by, [Event("add user", f"user {name}", {}, {"role": role.value})])
    return Actor(name, role)
