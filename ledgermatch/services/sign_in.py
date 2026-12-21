"""Passwords, sessions and rate limits."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection, delete, func, insert, select, update

from ledgermatch.database import Database
from ledgermatch.domain.errors import InvalidRequest, NotFound, TooManyAttempts
from ledgermatch.domain.roles import Actor, Permission, Role
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event
from ledgermatch.tables import attempts, bank_accounts, sessions, users

SESSION_HOURS = 12
SHORTEST_PASSWORD = 10
_LONGEST_PASSWORD = 200
# scrypt needs 16 MB and about a tenth of a second for each guess.
_COST, _BLOCK, _PARALLEL = 2**14, 8, 5


def _time(delta: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + delta).isoformat(timespec="seconds")


# Passwords


def hash_password(password: str) -> str:
    """Example: "scrypt$16384$8$5$<salt>$<hash>". The numbers are kept so they can be raised."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _COST, _BLOCK, _PARALLEL)
    return f"scrypt${_COST}${_BLOCK}${_PARALLEL}${salt.hex()}${digest.hex()}"


def is_password(password: str, stored: str) -> bool:
    """Compare in constant time. An empty stored hash fits no password."""
    if not stored:
        return False
    _, cost, block, parallel, salt, digest = stored.split("$")
    found = _scrypt(password, bytes.fromhex(salt), int(cost), int(block), int(parallel))
    return hmac.compare_digest(found, bytes.fromhex(digest))


def _scrypt(password: str, salt: bytes, cost: int, block: int, parallel: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=cost, r=block, p=parallel)


# Checked when the name does not exist, so that the answer takes as long as for a real name.
_NOBODY = hash_password(secrets.token_hex())


def set_password(conn: Connection, actor: Actor, name: str, password: str) -> None:
    """Approvers set anybody's password, everybody else only their own. Ends all its sessions."""
    if actor.name != name:
        actor.must_be_allowed_to(Permission.MANAGE_USERS)
    if not SHORTEST_PASSWORD <= len(password) <= _LONGEST_PASSWORD:
        raise InvalidRequest(f"A password has at least {SHORTEST_PASSWORD} characters")
    user_id = conn.execute(select(users.c.id).where(users.c.name == name)).scalar_one_or_none()
    if user_id is None:
        raise NotFound(f"There is no user called {name!r}")
    changed = update(users).where(users.c.id == user_id)
    conn.execute(changed.values(password_hash=hash_password(password)))
    conn.execute(delete(sessions).where(sessions.c.user_id == user_id))
    audit_log.record(conn, actor.name, [Event("set password", f"user {name}", {}, {})])


# Rate limits


def count_attempt(conn: Connection, key: str, most: int, minutes: int) -> None:
    """Remember one try, and refuse if there were too many. Example: 5 passwords in 15 minutes."""
    key = key[:255]
    conn.execute(delete(attempts).where(attempts.c.at < _time(timedelta(hours=-1))))
    recent = conn.execute(
        select(func.count())
        .select_from(attempts)
        .where(attempts.c.key == key, attempts.c.at >= _time(timedelta(minutes=-minutes)))
    ).scalar_one()
    if recent >= most:
        raise TooManyAttempts(f"Too many tries. Wait {minutes} minutes and try again")
    conn.execute(insert(attempts).values(key=key, at=_time()))


# Sessions


@dataclass(frozen=True, slots=True)
class Session:
    """Who is behind a request, and which bank account is on the screen."""

    actor: Actor
    user_id: int
    bank_account_id: int | None


def sign_in(database: Database, name: str, password: str, address: str) -> str | None:
    """Returns the secret for the cookie, or None if name and password do not fit.

    The try is counted first and in its own transaction, so many tries at once count too. The
    slow password check runs without holding the database.
    """
    own_key = f"sign-in {address} {name}"
    with database.writing() as conn:
        count_attempt(conn, own_key, most=5, minutes=15)
        count_attempt(conn, f"sign-in from {address}", most=30, minutes=15)
        count_attempt(conn, f"sign-in as {name}", most=100, minutes=15)
    with database.reading() as conn:
        user = conn.execute(select(users).where(users.c.name == name)).one_or_none()
    stored = user.password_hash if user is not None and user.password_hash else _NOBODY
    fits = is_password(password[:_LONGEST_PASSWORD], stored)
    if user is None or not fits:
        return None
    token = secrets.token_urlsafe(32)
    with database.writing() as conn:
        conn.execute(delete(sessions).where(sessions.c.expires_at < _time()))
        conn.execute(delete(attempts).where(attempts.c.key == own_key[:255]))
        expires = _time(timedelta(hours=SESSION_HOURS))
        row = {"token_hash": _token_hash(token), "user_id": user.id, "expires_at": expires}
        conn.execute(insert(sessions).values(row))
    return token


def find_session(conn: Connection, token: str) -> Session | None:
    query = (
        select(users.c.id, users.c.name, users.c.role, sessions.c.bank_account_id)
        .join(sessions, sessions.c.user_id == users.c.id)
        .where(sessions.c.token_hash == _token_hash(token), sessions.c.expires_at >= _time())
    )
    row = conn.execute(query).one_or_none()
    if row is None:
        return None
    return Session(Actor(row.name, Role(row.role)), row.id, row.bank_account_id)


def sign_out(conn: Connection, token: str) -> None:
    conn.execute(delete(sessions).where(sessions.c.token_hash == _token_hash(token)))


def choose_account(conn: Connection, token: str, account_name: str) -> None:
    """Remember which bank account this session looks at."""
    account_id = conn.execute(
        select(bank_accounts.c.id).where(bank_accounts.c.name == account_name)
    ).scalar_one_or_none()
    if account_id is None:
        raise NotFound(f"There is no bank account called {account_name!r}")
    changed = update(sessions).where(sessions.c.token_hash == _token_hash(token))
    conn.execute(changed.values(bank_account_id=account_id))


def form_token(token: str) -> str:
    """The secret every form carries. Another website cannot read it, so it cannot send it."""
    return hmac.new(token.encode(), b"form", hashlib.sha256).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
