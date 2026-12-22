"""Passwords, sessions and rate limits."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection, delete, func, insert, select, update

from ledgermatch.database import Database
from ledgermatch.domain.errors import InvalidRequest, NotAllowed, NotFound, TooManyAttempts
from ledgermatch.domain.roles import Actor, Permission, Role
from ledgermatch.services import audit_log
from ledgermatch.services.audit_log import Event
from ledgermatch.tables import attempts, bank_accounts, password_links, sessions, users

SESSION_HOURS = 12
LINK_HOURS = 48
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


# Each check takes 16 MB for a moment, so many sign-ins at once must stand in line.
_FEW_AT_ONCE = threading.BoundedSemaphore(3)


def _scrypt(password: str, salt: bytes, cost: int, block: int, parallel: int) -> bytes:
    with _FEW_AT_ONCE:
        return hashlib.scrypt(password.encode(), salt=salt, n=cost, r=block, p=parallel)


# Checked when the name does not exist, so that the answer takes as long as for a real name.
_NOBODY = hash_password(secrets.token_hex())


def set_password(conn: Connection, actor: Actor, password: str) -> None:
    """Set one's own password. Nobody can set the password of somebody else. Ends all sessions.

    The pages use change_password or use_link, which first check who is asking.
    """
    check_password(password)
    _store_password(conn, actor.name, hash_password(password))


def check_password(password: str) -> None:
    if not SHORTEST_PASSWORD <= len(password) <= _LONGEST_PASSWORD:
        raise InvalidRequest(f"A password has at least {SHORTEST_PASSWORD} characters")


def _store_password(conn: Connection, name: str, password_hash: str) -> None:
    user_id = _user_id(conn, name)
    conn.execute(update(users).where(users.c.id == user_id).values(password_hash=password_hash))
    conn.execute(delete(sessions).where(sessions.c.user_id == user_id))
    conn.execute(delete(password_links).where(password_links.c.user_id == user_id))
    audit_log.record(conn, name, [Event("set password", f"user {name}", {}, {})])


def _user_id(conn: Connection, name: str) -> int:
    found = conn.execute(select(users.c.id).where(users.c.name == name)).scalar_one_or_none()
    if found is None:
        raise NotFound(f"There is no user called {name!r}")
    return int(found)


def change_password(database: Database, actor: Actor, old: str, new: str) -> None:
    """A signed-in person must know the old password: an open browser alone is not enough."""
    check_password(new)
    with database.writing() as conn:
        count_attempt(conn, f"old password of {actor.name}", most=10, minutes=15)
        stored = conn.execute(
            select(users.c.password_hash).where(users.c.name == actor.name)
        ).scalar_one()
    if not is_password(old[:_LONGEST_PASSWORD], stored):
        raise NotAllowed("The old password is not right")
    password_hash = hash_password(new)
    with database.writing() as conn:
        _store_password(conn, actor.name, password_hash)


def reset_password(conn: Connection, actor: Actor, name: str) -> str:
    """Returns the secret of a link with which the person chooses a new password, once.

    The old password and all sessions end now. The administrator passes the link on and never
    learns the new password.
    """
    actor.must_be_allowed_to(Permission.MANAGE_USERS)
    user_id = _user_id(conn, name)
    conn.execute(update(users).where(users.c.id == user_id).values(password_hash=""))
    conn.execute(delete(sessions).where(sessions.c.user_id == user_id))
    conn.execute(delete(password_links).where(password_links.c.user_id == user_id))
    link = secrets.token_urlsafe(32)
    row = {
        "token_hash": _token_hash(link),
        "user_id": user_id,
        "expires_at": _time(timedelta(hours=LINK_HOURS)),
    }
    conn.execute(insert(password_links).values(row))
    audit_log.record(conn, actor.name, [Event("reset password", f"user {name}", {}, {})])
    return link


def owner_of_link(conn: Connection, link: str) -> str:
    query = (
        select(users.c.name)
        .join(password_links, password_links.c.user_id == users.c.id)
        .where(password_links.c.token_hash == _token_hash(link))
        .where(password_links.c.expires_at >= _time())
    )
    name = conn.execute(query).scalar_one_or_none()
    if name is None:
        raise NotFound("This link was used already or is too old. Ask the administrator for one")
    return str(name)


def use_link(database: Database, link: str, password: str) -> None:
    check_password(password)
    with database.reading() as conn:
        owner_of_link(conn, link)
    password_hash = hash_password(password)
    with database.writing() as conn:
        _store_password(conn, owner_of_link(conn, link), password_hash)  # takes the link away


# Rate limits


def count_attempt(conn: Connection, key: str, most: int, minutes: int) -> int:
    """Remember one try, and refuse if there were too many. Example: 5 passwords in 15 minutes.

    Returns the id of the try, so that a good one can be taken off the count.
    """
    key = key[:255]
    conn.execute(delete(attempts).where(attempts.c.at < _time(timedelta(hours=-1))))
    recent = conn.execute(
        select(func.count())
        .select_from(attempts)
        .where(attempts.c.key == key, attempts.c.at >= _time(timedelta(minutes=-minutes)))
    ).scalar_one()
    if recent >= most:
        raise TooManyAttempts(f"Too many tries. Wait {minutes} minutes and try again")
    counted = insert(attempts).values(key=key, at=_time()).returning(attempts.c.id)
    return int(conn.execute(counted).scalar_one())


# Sessions


@dataclass(frozen=True, slots=True)
class Session:
    """Who is behind a request, and which bank account is on the screen."""

    actor: Actor
    user_id: int
    bank_account_id: int | None


# Audit actions that leave the books as they are, so a matching run need not start again for them.
CHANGES_NOTHING = ("sign in", "failed sign in")


def sign_in(database: Database, name: str, password: str, address: str) -> str | None:
    """Returns the secret for the cookie, or None if name and password do not fit.

    The try is counted first and in its own transaction, so many tries at once count too. The
    slow password check runs without holding the database. Only wrong passwords stay counted.
    There is no limit on a name alone: it would let anybody shut a person out.
    """
    own_key = f"sign-in {address} {name}"
    with database.writing() as conn:
        count_attempt(conn, own_key, most=5, minutes=15)
        try_id = count_attempt(conn, f"sign-in from {address}", most=30, minutes=15)
    with database.reading() as conn:
        user = conn.execute(select(users).where(users.c.name == name)).one_or_none()
    stored = user.password_hash if user is not None and user.password_hash else _NOBODY
    fits = is_password(password[:_LONGEST_PASSWORD], stored)
    if user is None:
        return None
    if not fits:
        with database.writing() as conn:
            event = Event("failed sign in", f"user {user.name}", {}, {"address": address[:64]})
            audit_log.record(conn, "nobody", [event])
        return None
    token = secrets.token_urlsafe(32)
    with database.writing() as conn:
        conn.execute(delete(sessions).where(sessions.c.expires_at < _time()))
        good = (attempts.c.key == own_key[:255]) | (attempts.c.id == try_id)
        conn.execute(delete(attempts).where(good))
        expires = _time(timedelta(hours=SESSION_HOURS))
        row = {"token_hash": _token_hash(token), "user_id": user.id, "expires_at": expires}
        conn.execute(insert(sessions).values(row))
        audit_log.record(conn, user.name, [Event("sign in", f"user {user.name}", {}, {})])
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
