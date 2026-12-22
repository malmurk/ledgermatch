"""Signing in and out, choosing a bank account, and the people."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.datastructures import FormData
from starlette.responses import Response

from ledgermatch.domain.errors import InvalidRequest, NotAllowed, NotFound
from ledgermatch.domain.roles import Role
from ledgermatch.services import sign_in, users
from ledgermatch.web.site import (
    CheckedForm,
    address_of,
    count_for_address,
    database_of,
    go,
    page,
    reading,
    safe_path,
    site_of,
    text,
    visitor_of,
    writing,
)

router = APIRouter()


@router.get("/")
def start(request: Request) -> Response:
    return go("/review")


@router.get("/sign-in")
def sign_in_form(request: Request, next: str = "/review", gone: str = "") -> Response:
    return page(request, "sign_in.html", next=safe_path(next, "/review"), gone=gone)


@router.post("/sign-in")
def do_sign_in(request: Request, form: CheckedForm) -> Response:
    site = site_of(request)
    target = safe_path(text(form, "next"), "/review")
    name, password = text(form, "name")[:100], form.get("password")
    password = password if isinstance(password, str) else ""
    count_for_address(request, "sign in", site.sign_ins_per_hour)
    token = None
    if _has_books(request, name, password):
        token = sign_in.sign_in(database_of(request), name, password, address_of(request))
    if token is None:
        said = "This name and password do not fit together."
        return page(request, "sign_in.html", 401, next=target, name=name, said=said)
    answer = go(target)
    answer.set_cookie(
        site.cookie, token, max_age=sign_in.SESSION_HOURS * 3600,
        httponly=True, samesite="lax", secure=site.secure, path="/",
    )  # fmt: skip
    if site.shelf is not None:
        # This one stays when a person signs out, so that the next one works in the same books.
        answer.set_cookie(
            site.books_cookie, request.state.books.token, max_age=sign_in.SESSION_HOURS * 3600,
            httponly=True, samesite="lax", secure=site.secure, path="/",
        )  # fmt: skip
    return answer


def _has_books(request: Request, name: str, password: str) -> bool:
    """In the demo the first sign-in of a visitor starts their books. Only the demo people can
    be in fresh books, so nobody else gets any.
    """
    site = site_of(request)
    if site.shelf is None or request.state.books is not None:
        return True
    if not any((p.name, p.password) == (name, password) for p in site.demo_people):
        return False
    count_for_address(request, "new books", site.new_books_per_hour)
    request.state.books = site.shelf.start(address_of(request))
    return True


@router.post("/sign-out")
def do_sign_out(request: Request) -> Response:
    with writing(request) as conn:
        sign_in.sign_out(conn, visitor_of(request).token)
    answer = go("/sign-in")
    answer.delete_cookie(site_of(request).cookie, path="/", secure=site_of(request).secure)
    return answer


@router.post("/account")
def choose_account(request: Request, form: CheckedForm) -> Response:
    with writing(request) as conn:
        sign_in.choose_account(conn, visitor_of(request).token, text(form, "account"))
    return go(safe_path(text(form, "back"), "/review"))


@router.get("/people")
def people(request: Request, done: str = "") -> Response:
    visitor = visitor_of(request)
    everybody = []
    if visitor.can_manage:
        with reading(request) as conn:
            everybody = users.list_users(conn, visitor.actor)
    return page(request, "people.html", everybody=everybody, done=done)


@router.post("/people")
def add_person(request: Request, form: CheckedForm) -> Response:
    actor = visitor_of(request).actor
    try:
        role = Role(text(form, "role"))
    except ValueError:
        raise InvalidRequest("Choose viewer, preparer, approver or administrator") from None
    most = site_of(request).most_people
    with writing(request) as conn:
        if most and len(users.list_users(conn, actor)) >= most:
            raise InvalidRequest(f"The demo has room for {most} people")
        added = users.add_user(conn, actor, text(form, "name"), role)
        link = sign_in.reset_password(conn, actor, added.name)
    return _link_page(request, added.name, link)


@router.post("/people/reset")
def reset_password(request: Request, form: CheckedForm) -> Response:
    name = text(form, "name")
    _not_a_demo_person(request, name)
    with writing(request) as conn:
        link = sign_in.reset_password(conn, visitor_of(request).actor, name)
    return _link_page(request, name, link)


def _link_page(request: Request, name: str, link: str) -> Response:
    """The only time the link is shown. The database keeps its hash."""
    scheme = "https" if site_of(request).secure else request.url.scheme
    address = f"{scheme}://{request.headers.get('host', '')}/set-password?link={link}"
    hours = sign_in.LINK_HOURS
    return page(request, "link.html", name=name, address=address, hours=hours)


def _not_a_demo_person(request: Request, name: str) -> None:
    if name in {person.name for person in site_of(request).demo_people}:
        raise NotAllowed("The passwords of the demo people stay as they are")


def _check_same_browser(request: Request) -> None:
    if site_of(request).shelf is not None and request.state.books is None:
        raise NotFound("In the demo this link works only in the browser where it was made")


@router.get("/set-password")
def choose_password_form(request: Request, link: str = "") -> Response:
    _check_same_browser(request)
    with reading(request) as conn:
        name = sign_in.owner_of_link(conn, link)
    return page(request, "set_password.html", link=link, name=name)


@router.post("/set-password")
def choose_password(request: Request, form: CheckedForm) -> Response:
    _check_same_browser(request)
    count_for_address(request, "sign in", site_of(request).sign_ins_per_hour)
    sign_in.use_link(database_of(request), text(form, "link"), _password(form, "password"))
    return go("/sign-in")


@router.post("/people/password")
def change_password(request: Request, form: CheckedForm) -> Response:
    """One's own password, and nobody else's."""
    actor = visitor_of(request).actor
    if text(form, "name") not in ("", actor.name):
        raise NotAllowed("Nobody can set the password of somebody else")
    _not_a_demo_person(request, actor.name)
    old, new = _password(form, "old"), _password(form, "password")
    count_for_address(request, "sign in", site_of(request).sign_ins_per_hour)
    sign_in.change_password(database_of(request), actor, old, new)
    return go("/sign-in")


def _password(form: FormData, name: str) -> str:
    value = form.get(name, "")
    return value if isinstance(value, str) else ""
