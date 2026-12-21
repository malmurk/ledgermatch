"""Signing in and out, choosing a bank account, and the people."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from ledgermatch.domain.errors import InvalidRequest, NotAllowed
from ledgermatch.domain.roles import Role
from ledgermatch.services import sign_in, users
from ledgermatch.web.site import (
    CheckedForm,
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
def sign_in_form(request: Request, next: str = "/review") -> Response:
    return page(request, "sign_in.html", next=safe_path(next, "/review"))


@router.post("/sign-in")
def do_sign_in(request: Request, form: CheckedForm) -> Response:
    site = site_of(request)
    target = safe_path(text(form, "next"), "/review")
    name, password = text(form, "name")[:100], form.get("password")
    address = request.client.host if request.client else ""
    password = password if isinstance(password, str) else ""
    token = sign_in.sign_in(site.database, name, password, address)
    if token is None:
        said = "This name and password do not fit together."
        return page(request, "sign_in.html", 401, next=target, name=name, said=said)
    answer = go(target)
    answer.set_cookie(
        site.cookie, token, max_age=sign_in.SESSION_HOURS * 3600,
        httponly=True, samesite="lax", secure=site.secure, path="/",
    )  # fmt: skip
    return answer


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
    if visitor.can_approve:
        with reading(request) as conn:
            everybody = users.list_users(conn, visitor.actor)
    limit = site_of(request).settings.approval_limit
    return page(request, "people.html", everybody=everybody, done=done, limit=limit)


@router.post("/people")
def add_person(request: Request, form: CheckedForm) -> Response:
    actor = visitor_of(request).actor
    try:
        role = Role(text(form, "role"))
    except ValueError:
        raise InvalidRequest("Choose viewer, preparer or approver") from None
    with writing(request) as conn:
        added = users.add_user(conn, actor, text(form, "name"), role)
        sign_in.set_password(conn, actor, added.name, str(form.get("password", "")))
    return go("/people?done=added")


@router.post("/people/password")
def change_password(request: Request, form: CheckedForm) -> Response:
    site, actor = site_of(request), visitor_of(request).actor
    name = text(form, "name") or actor.name
    if name in {person.name for person in site.demo_people}:
        raise NotAllowed("The passwords of the four demo people stay as they are")
    with writing(request) as conn:
        sign_in.set_password(conn, actor, name, str(form.get("password", "")))
    return go("/sign-in" if name == actor.name else "/people?done=password")
