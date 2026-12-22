"""Import: choose a file, see what is in it, then store it."""

from __future__ import annotations

import csv
from collections.abc import Mapping
from dataclasses import asdict
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy import Connection
from starlette.datastructures import UploadFile
from starlette.responses import Response

from ledgermatch.domain.errors import (
    ImportRefused,
    LedgermatchError,
    NotFound,
    ServerBusy,
    TooManyAttempts,
)
from ledgermatch.domain.money import Money
from ledgermatch.domain.statement import Statement
from ledgermatch.importers.csv_statement import ColumnProfile, parse_number
from ledgermatch.importers.reader import Content, Limits, read_file
from ledgermatch.services import audit_log, imports, lists, sign_in, uploads
from ledgermatch.services.imports import ImportResult
from ledgermatch.services.uploads import Upload
from ledgermatch.web.shelf import Books
from ledgermatch.web.site import (
    CheckedForm,
    account_of,
    count_for_address,
    go,
    in_line,
    page,
    reading,
    site_of,
    text,
    visitor_of,
    writing,
)

router = APIRouter()
NEW_FORMAT = "new"
_MOST_COLUMNS = 60
DATE_FORMATS = {
    "%Y-%m-%d": "2026-12-31",
    "%d.%m.%Y": "31.12.2026",
    "%d/%m/%Y": "31/12/2026",
    "%m/%d/%Y": "12/31/2026",
    "%d %b %Y": "31 Dec 2026",
}
_GUESSES = {
    "date": ("date", "booking date", "datum", "booked"),
    "payer": ("name", "payer", "counterparty", "description"),
    "text": ("text", "reference", "details", "purpose", "memo"),
    "amount": ("amount", "betrag", "value"),
    "money_in": ("credit", "money in", "paid in"),
    "money_out": ("debit", "money out", "paid out"),
    "balance": ("balance", "saldo", "running balance"),
    "bank_id": ("bank id", "transaction id", "id"),
}


class _OnlyLooking(Exception):
    """Ends the preview, so that the database takes everything back."""


@router.get("/import")
def import_page(request: Request, new: int = -1, known: int = 0, kind: str = "") -> Response:
    visitor = visitor_of(request)
    with reading(request) as conn:
        profiles = imports.list_profiles(conn, visitor.actor)
        recent = (
            lists.recent_statements(conn, visitor.actor, visitor.account) if visitor.account else []
        )
    return page(
        request, "import.html", profiles=profiles, recent=recent, new=new, known=known, kind=kind,
        settings=site_of(request).settings,
    )  # fmt: skip


@router.post("/import/account")
def add_account(request: Request, form: CheckedForm) -> Response:
    visitor, name = visitor_of(request), text(form, "name")[:100]
    with writing(request) as conn:
        currency = text(form, "currency").upper()
        imports.add_bank_account(conn, visitor.actor, name, text(form, "number")[:64], currency)
        sign_in.choose_account(conn, visitor.token, name)
    return go("/import")


@router.post("/import")
def upload(request: Request, form: CheckedForm) -> Response:
    site, visitor = site_of(request), visitor_of(request)
    file, kind = form.get("file"), text(form, "kind")
    if not isinstance(file, UploadFile) or not file.filename:
        raise ImportRefused("Choose a file first")
    if kind not in ("statement", "invoices"):
        raise ImportRefused("Say whether this is a bank statement or a list of invoices")
    content = file.file.read(site.settings.max_file_bytes + 1)
    if len(content) > site.settings.max_file_bytes:
        most = site.settings.max_file_bytes // 1_000_000
        raise ImportRefused(f"The file is too large. The most is {most} MB")
    allowed = (".csv", ".xml") if kind == "statement" else (".csv", ".xlsx")
    if not file.filename.lower().endswith(allowed):
        raise ImportRefused(f"This needs a file that ends in {' or '.join(allowed)}")
    options: dict[str, Any] = {}
    if kind == "statement":
        options["account"] = account_of(request)
    count_for_address(request, "upload", site.uploads_per_hour)
    with writing(request) as conn:
        profile = text(form, "profile")
        if profile and profile != NEW_FORMAT:
            options["profile"] = asdict(imports.get_profile(conn, visitor.actor, profile))
        upload_id = uploads.keep(
            conn, visitor.session, kind, file.filename, content, options, site.most_waiting_bytes
        )
    return go(f"/import/{upload_id}")


@router.get("/import/{upload_id}")
def preview(request: Request, upload_id: str, columns: int = 0) -> Response:
    """Shows what the import would do. It runs the real import and then takes it back."""
    with reading(request) as conn:
        file = uploads.get(conn, visitor_of(request).session, upload_id)
    needs_columns = file.kind == "statement" and file.filename.lower().endswith(".csv")
    if needs_columns and ("profile" not in file.options or columns):
        return _columns_page(request, file)
    content, said, results, old_start = Content(), "", [], None
    try:
        content = _read(request, file)
        with writing(request) as conn:
            old_start = _far_back(conn, request, file, content)
            results = _store(request, conn, file, content)
            raise _OnlyLooking
    except _OnlyLooking:
        pass
    except (ServerBusy, TooManyAttempts):
        raise  # nothing is wrong with the file
    except LedgermatchError as error:
        said = str(error)
    return page(
        request, "preview.html", 422 if said else 200, file=file, content=content, said=said,
        results=results, new=sum(r.new for r in results), known=sum(r.already_there for r in results),
        moved=[_moved(s) for s in content.statements], can_change_columns=needs_columns,
        old_start=old_start,
    )  # fmt: skip


def _far_back(conn: Connection, request: Request, file: Upload, content: Content) -> date | None:
    """The first day of a first statement that is years old, which is often a slip in the year."""
    if not content.statements:
        return None
    actor, account = visitor_of(request).actor, file.options["account"]
    first = min(s.first_day for s in content.statements)
    is_old = first < audit_log.today() - timedelta(days=730)
    return first if is_old and not lists.recent_statements(conn, actor, account) else None


def _moved(statement: Statement) -> Money:
    result = Money.zero(statement.opening.currency)
    for line in statement.lines:
        result = result + line.amount
    return result


def _read(request: Request, file: Upload) -> Content:
    """In the demo the last reading stays with the books, so that loading a preview again is cheap."""
    settings, options = site_of(request).settings, file.options
    more = {name: options.get(name) for name in ("profile", "opening", "closing")}
    if file.kind == "statement":
        more["currency"] = dict(visitor_of(request).accounts)[options["account"]]
    limits = Limits(settings.max_rows, settings.max_read_seconds, settings.max_read_memory_mb)
    books: Books | None = getattr(request.state, "books", None)
    if books is not None and books.reading is not None and books.reading[0] == (file.id, options):
        found = books.reading[1]
    else:
        # A preview and the import after it are two readings where nothing is kept.
        count_for_address(request, "read a file", 2 * site_of(request).uploads_per_hour)
        try:
            with site_of(request).reading_turns.turn(in_line(request)):
                found = read_file(file.kind, file.filename, file.content, limits, **more)
        except ImportRefused as error:
            found = str(error)
        if books is not None:
            books.reading = ((file.id, options), found)
    if isinstance(found, str):
        raise ImportRefused(found)
    return found


def _store(
    request: Request, conn: Connection, file: Upload, content: Content
) -> list[ImportResult]:
    actor = visitor_of(request).actor
    if file.kind == "invoices":
        return [imports.import_invoices(conn, actor, content.invoices, file.filename)]
    return [
        imports.import_statement(conn, actor, file.options["account"], statement, file.filename)
        for statement in content.statements
    ]


@router.post("/import/{upload_id}/confirm")
def confirm(request: Request, upload_id: str) -> Response:
    visitor = visitor_of(request)
    with reading(request) as conn:
        file = uploads.get(conn, visitor.session, upload_id)
    content = _read(request, file)
    with writing(request) as conn:
        uploads.get(conn, visitor.session, upload_id)  # a second click finds nothing to import
        results = _store(request, conn, file, content)
        save_as = file.options.get("save_as")
        if save_as:
            profile = ColumnProfile(**file.options["profile"])
            imports.save_profile(conn, visitor.actor, save_as, profile)
        uploads.forget(conn, visitor.session, upload_id)
    new, known = sum(r.new for r in results), sum(r.already_there for r in results)
    return go(f"/import?new={new}&known={known}&kind={file.kind}")


# Which column is which


def _sniff(content: bytes) -> tuple[str, str, list[list[str]]]:
    """Guess encoding and delimiter, and return the first rows."""
    encoding = "utf-8-sig"
    try:
        start = content[:20_000].decode(encoding)
    except UnicodeDecodeError as error:
        is_cut = error.start > len(content[:20_000]) - 4 and len(content) > 20_000
        encoding = "utf-8-sig" if is_cut else "cp1252"
        start = content[:20_000].decode(encoding, errors="replace")
    lines = start.splitlines()[:6]
    first = lines[0] if lines else ""
    delimiter = max(",;\t|", key=first.count)
    rows = list(csv.reader(lines, delimiter=delimiter))
    if any(len(row) > _MOST_COLUMNS for row in rows):
        raise ImportRefused(f"The file has more than {_MOST_COLUMNS} columns")
    return encoding, delimiter, rows


def _columns_page(
    request: Request, file: Upload, said: str = "", typed: Mapping[str, str] | None = None
) -> Response:
    _, _, rows = _sniff(file.content)
    header = rows[0] if rows else []
    guess: dict[str, str] = {}
    for part, names in _GUESSES.items():
        guess[part] = next((h for n in names for h in header if h.strip().lower() == n), "")
    if guess["amount"]:
        guess["money_in"] = guess["money_out"] = ""
    guess |= {k: str(v) for k, v in file.options.get("profile", {}).items()}
    return page(
        request, "columns.html", 422 if said else 200, file=file, header=header, rows=rows[1:],
        guess=guess | dict(typed or {}), formats=DATE_FORMATS, said=said,
    )  # fmt: skip


@router.post("/import/{upload_id}/columns")
def set_columns(request: Request, upload_id: str, form: CheckedForm) -> Response:
    session = visitor_of(request).session
    with reading(request) as conn:
        file = uploads.get(conn, session, upload_id)
    if file.kind != "statement":
        raise NotFound("Only bank statements have columns to choose")
    encoding, delimiter, _ = _sniff(file.content)
    typed = {name: text(form, name) for name in (*_GUESSES, "date_format", "decimal_mark")}
    typed |= {name: text(form, name) for name in ("save_as", "opening", "closing")}
    try:
        if not (typed["date"] and typed["payer"] and typed["text"]):
            raise ImportRefused("Choose the columns for date, payer and text")
        if typed["date_format"] not in DATE_FORMATS:
            raise ImportRefused("Choose how the dates are written")
        columns: dict[str, Any] = {n: typed[n] for n in (*_GUESSES, "date_format", "decimal_mark")}
        profile = ColumnProfile(
            **columns,
            delimiter=delimiter,
            encoding=encoding,
            newest_first=text(form, "newest_first") == "yes",
        )
        options = dict(file.options) | {
            "profile": asdict(profile),
            "save_as": typed["save_as"][:100],
        }
        for name in ("opening", "closing"):
            value = typed[name]
            options[name] = str(parse_number(value, ".")) if value else ""
    except (LedgermatchError, ValueError) as error:
        return _columns_page(request, file, str(error), typed)
    with writing(request) as conn:
        uploads.set_options(conn, session, upload_id, options)
    return go(f"/import/{upload_id}")


@router.get("/samples/{name}")
def sample(request: Request, name: str) -> Response:
    """Made-up files to try the import with. Only the demo has them."""
    content = site_of(request).samples.get(name)
    if content is None:
        raise NotFound("There is no sample with this name")
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    kind = "application/xml" if name.endswith(".xml") else "text/csv"
    return Response(content, media_type=kind, headers=headers)
