"""What every page needs: the open database, the visitor, the checks before each request."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, Query, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import Connection
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse, Response

from ledgermatch.database import Database
from ledgermatch.domain.errors import InvalidRequest, NotAllowed, NotFound
from ledgermatch.domain.money import digits_of
from ledgermatch.domain.roles import Actor, Role
from ledgermatch.services import imports, lists, sign_in
from ledgermatch.services.sign_in import Session
from ledgermatch.settings import Settings
from ledgermatch.web import words
from ledgermatch.web.limits import Limits, Turns, network_of
from ledgermatch.web.shelf import Books, Shelf

HERE = Path(__file__).parent
PUBLIC_PATHS = ("/sign-in", "/set-password", "/healthz")
LONGEST_FIELD = 8_000  # bytes of one form field, for every form. A file is not a field


@dataclass(frozen=True, slots=True)
class DemoPerson:
    name: str
    role: str
    password: str


@dataclass(slots=True)
class Site:
    """In the demo `shelf` holds the books of the visitors, and `database` is only their pattern."""

    database: Database
    settings: Settings
    secure: bool = False  # True behind HTTPS: the cookie is sent only there
    demo_people: Sequence[DemoPerson] = ()  # filled only in the demo
    demo_minutes: int = 0
    samples: dict[str, bytes] = field(default_factory=dict)
    # How often one address may do something in an hour.
    uploads_per_hour: int = 200
    runs_per_hour: int = 200
    reports_per_hour: int = 200
    sign_ins_per_hour: int = 200
    new_books_per_hour: int = 20
    most_people: int = 0  # 0 is without a limit
    most_waiting_bytes: int = 0
    shelf: Shelf | None = None
    limits: Limits = field(default_factory=Limits)
    # One line for each kind of heavy work. Whoever waits keeps a thread, see THREADS in app.py.
    reading_turns: Turns = field(default_factory=lambda: Turns(3, 40))
    matching_turns: Turns = field(default_factory=lambda: Turns(2, 20))
    report_turns: Turns = field(default_factory=lambda: Turns(1, 20))

    @property
    def is_demo(self) -> bool:
        return bool(self.demo_people)

    @property
    def cookie(self) -> str:
        return "__Host-session" if self.secure else "session"

    @property
    def books_cookie(self) -> str:
        return "__Host-books" if self.secure else "books"


@dataclass(frozen=True, slots=True)
class Visitor:
    """The signed-in person, and the bank account on the screen."""

    session: Session
    token: str
    accounts: tuple[tuple[str, str], ...]  # name and currency
    account: str

    @property
    def actor(self) -> Actor:
        return self.session.actor

    @property
    def can_prepare(self) -> bool:
        return self.actor.role in (Role.PREPARER, Role.APPROVER)

    @property
    def can_approve(self) -> bool:
        return self.actor.role is Role.APPROVER

    @property
    def can_manage(self) -> bool:
        return self.actor.role is Role.ADMINISTRATOR

    @property
    def currency(self) -> str:
        return dict(self.accounts).get(self.account, "")

    @property
    def form_token(self) -> str:
        return sign_in.form_token(self.token)


class SignInNeeded(Exception):
    """Nobody is signed in. The answer is the sign-in page."""


def site_of(request: Request) -> Site:
    site: Site = request.app.state.site
    return site


def database_of(request: Request) -> Database:
    """The books behind this request. In the demo these are the visitor's own."""
    site = site_of(request)
    if site.shelf is None:
        return site.database
    books: Books | None = request.state.books
    if books is None:
        raise SignInNeeded
    return books.database


def address_of(request: Request) -> str:
    return network_of(request.client.host if request.client else "")


def count_for_address(request: Request, what: str, most: int) -> None:
    site_of(request).limits.count(what, address_of(request), most)


def in_line(request: Request) -> str:
    """Who stands in line for heavy work: in the demo an address, otherwise a colleague."""
    return address_of(request) if site_of(request).is_demo else visitor_of(request).actor.name


def visitor_of(request: Request) -> Visitor:
    visitor: Visitor = request.state.visitor
    return visitor


# The checks before every request. They are attached to the whole app, so a new page has them too.


def load_visitor(request: Request) -> None:
    """Refuse everybody without a session, except on the few public pages."""
    if request.url.path in PUBLIC_PATHS:
        return
    token = request.cookies.get(site_of(request).cookie, "")
    if not token:
        raise SignInNeeded
    with database_of(request).reading() as conn:
        session = sign_in.find_session(conn, token)
        if session is None:
            raise SignInNeeded
        rows = imports.list_bank_accounts(conn, session.actor)
    if site_of(request).shelf is not None:
        request.state.books.last_used = time.monotonic()  # a page of a signed-in person
    chosen = [row.name for row in rows if row.id == session.bank_account_id]
    names = chosen or [row.name for row in rows]
    request.state.visitor = Visitor(
        session,
        token,
        tuple((str(row.name), str(row.currency)) for row in rows),
        str(names[0]) if names else "",
    )


async def checked_form(request: Request, _: None = Depends(load_visitor)) -> FormData:
    """Read a form only if this site sent it. Runs after the session check, so strangers
    cannot make the server read large files.
    """
    if request.method in ("GET", "HEAD"):
        return FormData()
    if not _from_this_site(request):
        raise NotAllowed("This form came from another website")
    try:
        form = await request.form(max_files=1, max_fields=600, max_part_size=LONGEST_FIELD)
    except HTTPException as error:
        if error.status_code != 400:
            raise
        raise InvalidRequest("This form holds too much text, or too many fields") from None
    if request.url.path not in PUBLIC_PATHS:
        sent = form.get("form_token")
        expected = visitor_of(request).form_token
        if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), expected.encode()):
            raise NotAllowed("This form is out of date. Load the page again")
    return form


def _from_this_site(request: Request) -> bool:
    """Browsers say where a form was sent from. Example: Origin: https://books.example."""
    origin = request.headers.get("origin")
    if origin is not None:
        return urlsplit(origin).netloc == request.headers.get("host")
    return request.headers.get("sec-fetch-site") == "same-origin"


type CheckedForm = Annotated[FormData, Depends(checked_form)]
type PageNumber = Annotated[int, Query(alias="page")]


# Helpers for the pages


@contextmanager
def reading(request: Request) -> Iterator[Connection]:
    with database_of(request).reading() as conn:
        yield conn


@contextmanager
def writing(request: Request) -> Iterator[Connection]:
    with database_of(request).writing() as conn:
        yield conn


def text(form: FormData, name: str) -> str:
    value = form.get(name, "")
    return value.strip() if isinstance(value, str) else ""


def texts(form: FormData, name: str) -> list[str]:
    return [value.strip() for value in form.getlist(name) if isinstance(value, str)]


def account_of(request: Request) -> str:
    """The bank account on the screen, or a helpful refusal if there is none yet."""
    account = visitor_of(request).account
    if not account:
        raise NotFound("There is no bank account yet. Add one under Import")
    return account


def safe_path(path: str, otherwise: str) -> str:
    """Only paths on this site. Example: "//evil.example" is replaced."""
    is_ours = path.startswith("/") and not path.startswith(("//", "/\\")) and path.isprintable()
    return path if is_ours else otherwise


def go(path: str) -> Response:
    return RedirectResponse(path, status_code=303)


def _static_version() -> str:
    digest = hashlib.sha256()
    for file in sorted((HERE / "static").glob("*.*")):
        digest.update(file.read_bytes())
    return digest.hexdigest()[:12]


templates = Jinja2Templates(HERE / "templates")
templates.env.trim_blocks = templates.env.lstrip_blocks = True
templates.env.globals.update(
    version=_static_version(),
    rule_words=words.rule_words,
    answers_words=words.answers_words,
    count=words.count,
    status_words=words.STATUS_WORDS,
    short_reason=words.short_reason,
)
templates.env.filters.update(
    money=words.money_html, figure=words.figure_html, day=words.day, moment=words.moment,
    plain=words.plain_words, digits=digits_of, minor=words.minor_html,
)  # fmt: skip


def page(request: Request, template: str, status: int = 200, /, **context: Any) -> Response:
    """Fill a template. Signed-in pages also get the totals for the three tabs."""
    site = site_of(request)
    visitor: Visitor | None = getattr(request.state, "visitor", None)
    context.update(site=site, visitor=visitor, path=request.url.path)
    if visitor is not None and visitor.account:
        with database_of(request).reading() as conn:
            if "totals" not in context:  # the month page brings the figures of its month
                context["totals"] = lists.status_totals(conn, visitor.actor, visitor.account)
            context["covered"] = lists.first_and_last_day(conn, visitor.actor, visitor.account)
    return templates.TemplateResponse(request, template, context, status_code=status)


def demo_settings(settings: Settings) -> Settings:
    """The caps for strangers: 2 MB and 2,000 rows for one file, and less time for everything."""
    return replace(
        settings, max_file_bytes=2_000_000, max_rows=2_000,
        max_read_seconds=15, max_read_memory_mb=300,
        matching=replace(settings.matching, max_run_steps=3_000_000),
    )  # fmt: skip
