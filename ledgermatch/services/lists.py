"""What the screens show: totals, pages of bank lines, invoices and statements."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from sqlalchemy import ColumnElement, Connection, Row, Select, and_, case, func, or_, select

from ledgermatch.domain.errors import InvalidRequest, NotFound
from ledgermatch.domain.money import Money, digits_of
from ledgermatch.domain.records import BankLine, Invoice
from ledgermatch.domain.roles import Actor, Permission
from ledgermatch.services.imports import find_bank_account
from ledgermatch.services.matching import PROPOSED, SUGGESTED, to_bank_line
from ledgermatch.services.review import MatchView, load_views
from ledgermatch.tables import bank_lines, invoices, match_lines, matches, statements

MATCHED, REVIEW, UNMATCHED, ALL = "matched", "review", "unmatched", "all"


@dataclass(frozen=True, slots=True)
class Total:
    """Bank lines and their money. `out` is the part that left the account, zero or less."""

    count: int
    money: Money
    out: Money

    @property
    def into(self) -> Money:
        return self.money - self.out


def to_total(count: int, minor: int, out_minor: int, currency: str) -> Total:
    return Total(count, Money.from_minor(minor, currency), Money.from_minor(out_minor, currency))


def out_of(amount: ColumnElement[int]) -> ColumnElement[int]:
    return case((amount < 0, amount), else_=0)


@dataclass(frozen=True, slots=True)
class LineItem:
    """A bank line with its status, and the match or the proposals that explain it."""

    line: BankLine
    status: str
    matches: tuple[MatchView, ...]
    reason: str
    next_step: str


@dataclass(frozen=True, slots=True)
class Page[T]:
    items: list[T]
    total: int


def waiting_ids(account_id: int) -> Select[tuple[int]]:
    """The bank lines with a proposal that somebody must decide about."""
    return (
        select(match_lines.c.bank_line_id)
        .join(matches, matches.c.id == match_lines.c.match_id)
        .where(matches.c.bank_account_id == account_id, matches.c.status.in_((SUGGESTED, PROPOSED)))
    )


def _with_status(account_id: int, show: str) -> list[ColumnElement[bool]]:
    mine: list[ColumnElement[bool]] = [bank_lines.c.bank_account_id == account_id]
    if show == ALL:
        return mine
    if show == MATCHED:
        return [*mine, bank_lines.c.match_id.is_not(None)]
    waits = bank_lines.c.id.in_(waiting_ids(account_id))
    if show == REVIEW:
        return [*mine, bank_lines.c.match_id.is_(None), waits]
    if show == UNMATCHED:
        return [*mine, bank_lines.c.match_id.is_(None), ~waits]
    raise InvalidRequest(f"There is no list called {show!r}")


def status_totals(conn: Connection, actor: Actor, account_name: str) -> dict[str, Total]:
    """How many lines are matched, to review and unmatched, and how much money that is."""
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    minor = bank_lines.c.amount_minor
    amount = func.coalesce(func.sum(minor), 0), func.coalesce(func.sum(out_of(minor)), 0)
    result = {}
    for show in (ALL, REVIEW, UNMATCHED):
        query = select(func.count(), *amount).where(*_with_status(account.id, show))
        count, both, out = conn.execute(query).one()
        result[show] = to_total(count, int(both), int(out), account.currency)
    rest = result[REVIEW], result[UNMATCHED]
    result[MATCHED] = Total(
        result[ALL].count - rest[0].count - rest[1].count,
        result[ALL].money - rest[0].money - rest[1].money,
        result[ALL].out - rest[0].out - rest[1].out,
    )
    return result


def list_lines(
    conn: Connection, actor: Actor, account_name: str, show: str = ALL, *,
    search: str = "", oldest_first: bool = False, limit: int = 50, offset: int = 0,
) -> Page[LineItem]:  # fmt: skip
    """One page of bank lines. The search looks at payer, text and amount."""
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    wanted = _with_status(account.id, show)
    if search:
        wanted.append(_line_contains(search, account.currency))
    total = conn.execute(select(func.count()).select_from(bank_lines).where(*wanted)).scalar_one()
    day, number = bank_lines.c.booked_on, bank_lines.c.id
    order = (day, number) if oldest_first else (day.desc(), number.desc())
    query = select(bank_lines).where(*wanted).order_by(*order).limit(limit).offset(offset)
    return Page(_to_items(conn, conn.execute(query).all(), account.currency), total)


def _line_contains(search: str, currency: str) -> ColumnElement[bool]:
    found: list[ColumnElement[bool]] = [
        bank_lines.c.payer.icontains(search, autoescape=True),
        bank_lines.c.text.icontains(search, autoescape=True),
    ]
    minor = _as_minor(search, currency)
    if minor is not None:
        found.append(func.abs(bank_lines.c.amount_minor) == minor)
    return or_(*found)


def _as_minor(search: str, currency: str) -> int | None:
    """An amount somebody typed into the search. Example: "1,860.00" is 186000 cents."""
    try:
        value = abs(Decimal(search.replace(",", "").strip()))
        minor = value.scaleb(digits_of(currency))
    except InvalidOperation:
        return None
    is_usable = minor.is_finite() and minor == minor.to_integral_value() and minor < 10**15
    return int(minor) if is_usable else None


def _to_items(
    conn: Connection, rows: Sequence[Row[tuple[object, ...]]], currency: str
) -> list[LineItem]:
    waiting = [row.id for row in rows if row.match_id is None]
    pairs = conn.execute(
        select(match_lines.c.bank_line_id, match_lines.c.match_id)
        .join(matches, matches.c.id == match_lines.c.match_id)
        .where(match_lines.c.bank_line_id.in_(waiting), matches.c.status.in_((SUGGESTED, PROPOSED)))
        .order_by(match_lines.c.match_id)
    ).all()
    options: dict[int, list[int]] = defaultdict(list)
    for pair in pairs:
        options[pair.bank_line_id].append(pair.match_id)
    for row in rows:
        if row.match_id is not None:
            options[row.id] = [row.match_id]
    needed = sorted({match_id for ids in options.values() for match_id in ids})
    views = {view.id: view for view in load_views(conn, needed)}
    items = []
    for row in rows:
        its = tuple(views[i] for i in options[row.id])
        status = MATCHED if row.match_id is not None else REVIEW if its else UNMATCHED
        line = to_bank_line(row, currency)
        items.append(LineItem(line, status, its, row.reason, row.next_step))
    return items


def get_line(conn: Connection, actor: Actor, account_name: str, line_id: int) -> LineItem:
    """One bank line of the account on the screen."""
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    row = conn.execute(select(bank_lines).where(bank_lines.c.id == line_id)).one_or_none()
    if row is None:
        raise NotFound(f"There is no bank line {line_id}")
    if row.bank_account_id != account.id:
        raise NotFound(f"Bank line {line_id} is not in {account.name}. Choose its account first")
    return _to_items(conn, [row], account.currency)[0]


@dataclass(frozen=True, slots=True)
class Place:
    """Where a line stands in the review queue, oldest first. `position` counts from 0."""

    position: int
    total: int
    previous_id: int | None
    next_id: int | None


def place_in_queue(conn: Connection, actor: Actor, account_name: str, line: BankLine) -> Place:
    """Works for a line that was just decided too: the next one is still the next one."""
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    waits = _with_status(account.id, REVIEW)
    day, number = bank_lines.c.booked_on, bank_lines.c.id
    before = or_(day < line.booked_on, and_(day == line.booked_on, number < line.id))
    after = or_(day > line.booked_on, and_(day == line.booked_on, number > line.id))
    count = select(func.count()).select_from(bank_lines).where(*waits)
    return Place(
        position=conn.execute(count.where(before)).scalar_one(),
        total=conn.execute(count).scalar_one(),
        previous_id=conn.execute(
            select(number).where(*waits, before).order_by(day.desc(), number.desc()).limit(1)
        ).scalar_one_or_none(),
        next_id=conn.execute(
            select(number).where(*waits, after).order_by(day, number).limit(1)
        ).scalar_one_or_none(),
    )


# Invoices


def _to_invoice(row: Row[tuple[object, ...]]) -> Invoice:
    return Invoice(
        id=row.id,
        number=row.number,
        customer=row.customer,
        issued_on=row.issued_on,
        total=Money.from_minor(row.total_minor, row.currency),
        open=Money.from_minor(row.open_minor, row.currency),
        payout_batch=row.payout_batch,
    )


def list_invoices(
    conn: Connection, actor: Actor, show: str = ALL, *,
    search: str = "", limit: int = 50, offset: int = 0,
) -> Page[Invoice]:  # fmt: skip
    """One page of invoices, newest first. `show` is all, open or paid."""
    actor.must_be_allowed_to(Permission.READ)
    wanted: list[ColumnElement[bool]] = []
    if show == "open":
        wanted.append(invoices.c.open_minor > 0)
    elif show == "paid":
        wanted.append(invoices.c.open_minor == 0)
    elif show != ALL:
        raise InvalidRequest(f"There is no list called {show!r}")
    if search:
        wanted.append(
            or_(
                invoices.c.number.icontains(search, autoescape=True),
                invoices.c.customer.icontains(search, autoescape=True),
            )
        )
    total = conn.execute(select(func.count()).select_from(invoices).where(*wanted)).scalar_one()
    newest = (invoices.c.issued_on.desc(), invoices.c.id.desc())
    query = select(invoices).where(*wanted).order_by(*newest).limit(limit).offset(offset)
    return Page([_to_invoice(row) for row in conn.execute(query)], total)


def invoices_by_id(conn: Connection, actor: Actor, ids: Iterable[int]) -> dict[int, Invoice]:
    actor.must_be_allowed_to(Permission.READ)
    query = select(invoices).where(invoices.c.id.in_(sorted(set(ids))))
    return {row.id: _to_invoice(row) for row in conn.execute(query)}


def open_invoices_of(
    conn: Connection, actor: Actor, customers: Iterable[str], currency: str, limit: int = 30
) -> list[Invoice]:
    """What these customers still owe, oldest first."""
    actor.must_be_allowed_to(Permission.READ)
    query = (
        select(invoices)
        .where(invoices.c.customer.in_(sorted(set(customers))))
        .where(invoices.c.open_minor > 0, invoices.c.currency == currency)
        .order_by(invoices.c.issued_on, invoices.c.id)
        .limit(limit)
    )
    return [_to_invoice(row) for row in conn.execute(query)]


def open_invoices_for_payer(
    conn: Connection, actor: Actor, line: BankLine, limit: int = 30
) -> list[Invoice]:
    """Open invoices that may help a person: same name first, then the same amount."""
    actor.must_be_allowed_to(Permission.READ)
    is_open = (invoices.c.open_minor > 0, invoices.c.currency == line.amount.currency)
    name = line.payer.strip().lower()
    same_name = func.lower(invoices.c.customer) == name
    same_amount = invoices.c.open_minor == abs(line.amount).to_minor()
    query = (
        select(invoices)
        .where(*is_open, or_(same_name, same_amount) if name else same_amount)
        .order_by(same_name.desc(), invoices.c.issued_on, invoices.c.id)
        .limit(limit)
    )
    return [_to_invoice(row) for row in conn.execute(query)]


# Statements


def first_and_last_day(
    conn: Connection, actor: Actor, account_name: str
) -> tuple[date, date] | None:
    """The days the stored statements of an account cover, or None without any."""
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    first, last = conn.execute(
        select(func.min(statements.c.first_day), func.max(statements.c.last_day)).where(
            statements.c.bank_account_id == account.id
        )
    ).one()
    return None if first is None else (first, last)


def recent_statements(
    conn: Connection, actor: Actor, account_name: str, limit: int = 8
) -> Sequence[Row[tuple[object, ...]]]:
    actor.must_be_allowed_to(Permission.READ)
    account = find_bank_account(conn, account_name)
    query = select(statements).where(statements.c.bank_account_id == account.id)
    return conn.execute(query.order_by(statements.c.id.desc()).limit(limit)).all()
