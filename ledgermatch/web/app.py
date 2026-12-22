"""Puts the site together: security headers, size limit, checks, error pages, routes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import quote

from anyio.to_thread import current_default_thread_limiter
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import TimeoutError as NoConnection
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ledgermatch.domain import errors
from ledgermatch.web import pages_books, pages_files, pages_people, pages_review
from ledgermatch.web.shelf import Shelf
from ledgermatch.web.site import HERE, SignInNeeded, Site, checked_form, go, page

_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
}
_STATUS: dict[type[Exception], int] = {
    errors.NotAllowed: 403,
    errors.NotFound: 404,
    errors.AlreadyDecided: 409,
    errors.PeriodLocked: 409,
    errors.TooManyAttempts: 429,
    errors.ServerBusy: 503,
}
_TITLES = {
    403: "This is not allowed",
    404: "This is not here",
    409: "Something changed in the meantime",
    413: "This file is too large",
    422: "This does not work yet",
    429: "Too many tries",
    503: "No room right now",
}


class SecurityHeaders:
    """Adds the headers to every answer. Pages are never kept in a cache, static files are."""

    def __init__(self, app: ASGIApp, site: Site) -> None:
        self.app, self.site = app, site

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(_HEADERS)
                is_static = scope["path"].startswith("/static/") and message["status"] == 200
                headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable" if is_static else "no-store"
                )
                if self.site.secure:
                    headers["Strict-Transport-Security"] = "max-age=31536000"
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


class SizeLimit:
    """Stops reading a request that is larger than the largest allowed file."""

    def __init__(self, app: ASGIApp, site: Site) -> None:
        self.app, self.site = app, site

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        most = self.site.settings.max_file_bytes + 100_000
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > most:
                raise HTTPException(413, f"A file may have at most {most // 1_000_000} MB")
            return message

        await self.app(scope, counted if scope["type"] == "http" else receive, send)


class OwnBooks:
    """In the demo: finds the books of this visitor, and gives them back after the answer."""

    def __init__(self, app: ASGIApp, shelf: Shelf, cookie: str) -> None:
        self.app, self.shelf, self.cookie = app, shelf, cookie

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/static/"):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        try:
            request.state.books = self.shelf.take(request.cookies.get(self.cookie, ""))
        except errors.TooManyAttempts as error:  # without a thread, there may be none left
            await PlainTextResponse(str(error), status_code=429)(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            if request.state.books is not None:  # also the ones that this request started
                self.shelf.give_back(request.state.books)


# The lines for heavy work hold 86 at most, so some threads are always left for the pages.
THREADS = 120


@asynccontextmanager
async def _more_threads(app: FastAPI) -> AsyncIterator[None]:
    current_default_thread_limiter().total_tokens = THREADS
    yield


def create_app(site: Site) -> FastAPI:
    app = FastAPI(
        title="Ledgermatch", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_more_threads,
        dependencies=[Depends(checked_form)],
    )  # fmt: skip
    app.state.site = site
    if site.shelf is not None:
        app.add_middleware(OwnBooks, shelf=site.shelf, cookie=site.books_cookie)
    app.add_middleware(SizeLimit, site=site)
    app.add_middleware(SecurityHeaders, site=site)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    for pages in (pages_people, pages_review, pages_books, pages_files):
        app.include_router(pages.router)

    @app.get("/healthz")
    def health() -> Response:
        with site.database.reading() as conn:
            conn.exec_driver_sql("SELECT 1")
        return PlainTextResponse("ok")

    @app.exception_handler(SignInNeeded)
    def sign_in_needed(request: Request, error: Exception) -> Response:
        had_books = site.shelf is not None and site.books_cookie in request.cookies
        if had_books and request.state.books is None:
            return go("/sign-in?gone=1")
        if request.method != "GET" or request.url.path == "/":
            return go("/sign-in")
        query = f"?{request.url.query}" if request.url.query else ""
        return go(f"/sign-in?next={quote(request.url.path + query, safe='/')}")

    @app.exception_handler(errors.LedgermatchError)
    def refused(request: Request, error: Exception) -> Response:
        return _error_page(request, _STATUS.get(type(error), 422), str(error))

    @app.exception_handler(NoConnection)
    def busy(request: Request, error: Exception) -> Response:
        """Every connection to the database is in use. So this page must do without one."""
        request.state.visitor = None
        return _error_page(request, 503, "The server is busy right now. Try again in a moment")

    @app.exception_handler(RequestValidationError)
    def bad_address(request: Request, error: Exception) -> Response:
        return _error_page(request, 404, "There is no page at this address")

    @app.exception_handler(HTTPException)
    def http_error(request: Request, error: Exception) -> Response:
        assert isinstance(error, HTTPException)
        said = "There is no page at this address" if error.status_code == 404 else error.detail
        return _error_page(request, error.status_code, said)

    @app.exception_handler(Exception)
    def broken(request: Request, error: Exception) -> Response:
        """The details go to the log of the server, not to the visitor."""
        said = "Something broke on our side. Nothing was changed. Try again in a moment."
        answer = PlainTextResponse(said, status_code=500)
        answer.headers.update(_HEADERS)
        return answer

    return app


def _error_page(request: Request, status: int, said: str) -> Response:
    title = _TITLES.get(status, "This did not work")
    return page(request, "error.html", status, title=title, said=said, status=status)
