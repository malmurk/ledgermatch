"""The review queue, one match, and matching by hand."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Request
from sqlalchemy import Connection
from starlette.datastructures import FormData
from starlette.responses import Response

from ledgermatch.domain.errors import InvalidRequest, LedgermatchError
from ledgermatch.domain.records import Account
from ledgermatch.domain.roles import Actor
from ledgermatch.services import audit_log, ledger, lists, matching, review
from ledgermatch.services.lists import REVIEW, LineItem
from ledgermatch.services.review import MatchView, PartRequest
from ledgermatch.web.sheet import Sheet, build_sheet
from ledgermatch.web.site import (
    CheckedForm,
    account_of,
    go,
    page,
    reading,
    safe_path,
    site_of,
    text,
    texts,
    visitor_of,
    writing,
)
from ledgermatch.web.words import ACCOUNT_WORDS

router = APIRouter()
QUEUE_PAGE = 40
_EMPTY_ROWS = 2


def sheets_for(
    request: Request, conn: Connection, matches: list[MatchView] | tuple[MatchView, ...]
) -> list[Sheet]:
    ids = [a.invoice_id for m in matches for a in m.allocations if a.invoice_id is not None]
    known = lists.invoices_by_id(conn, visitor_of(request).actor, ids)
    largest = site_of(request).settings.matching.max_invoices
    return [build_sheet(match, known, largest) for match in matches]


def own_above_limit(request: Request, match: MatchView) -> bool:
    """True if the four-eyes rule will refuse this person. The service checks it again."""
    limit = site_of(request).settings.approval_limit
    size = review.size_of(match.lines, match.allocations)
    return match.proposed_by == visitor_of(request).actor.name and size.amount > limit


def day_for_locked(conn: Connection, match: MatchView) -> date | None:
    """If the month of the bank line is locked, the first day that is still open."""
    locked = ledger.locked_through(conn)
    last = max(line.booked_on for line in match.lines)
    return locked + timedelta(days=1) if locked is not None and last <= locked else None


def done_match(conn: Connection, actor: Actor, done: int) -> MatchView | None:
    return review.get_match(conn, actor, done) if done else None


@router.get("/review")
def first_in_queue(request: Request, done: int = 0) -> Response:
    actor, account = visitor_of(request).actor, visitor_of(request).account
    if not account:
        return page(request, "review_empty.html", done=None, nothing=True)
    with reading(request) as conn:
        first = lists.list_lines(conn, actor, account, REVIEW, oldest_first=True, limit=1)
        said = done_match(conn, actor, done)
    if first.items:
        after = f"?done={done}" if done else ""
        return go(f"/review/{first.items[0].line.id}{after}")
    return page(request, "review_empty.html", done=said, nothing=False)


@router.get("/review/{line_id}")
def review_line(request: Request, line_id: int, answer: int = 0, done: int = 0) -> Response:
    actor, account = visitor_of(request).actor, account_of(request)
    with reading(request) as conn:
        item = lists.get_line(conn, actor, account, line_id)
        place = lists.place_in_queue(conn, actor, account, item.line)
        start = place.position // QUEUE_PAGE * QUEUE_PAGE
        queue = lists.list_lines(
            conn, actor, account, REVIEW, oldest_first=True, limit=QUEUE_PAGE, offset=start
        )
        jumps = _queue_jumps(conn, actor, account, start, queue.total)
        sheets = sheets_for(request, conn, item.matches)
        # What a person put forward comes first. Between suggestions of the rules nothing is picked.
        by_people = [sheet for sheet in sheets if sheet.match.status == "proposed"]
        only = by_people or sheets
        chosen = only[0] if len(only) == 1 else None
        if chosen is not None and not answer:
            answer = sheets.index(chosen) + 1
        if 1 <= answer <= len(sheets):
            chosen = sheets[answer - 1]
        unused = []
        if chosen is not None:
            used = {a.invoice_id for a in chosen.match.allocations}
            ids = [i for i in used if i is not None]
            customers = {i.customer for i in lists.invoices_by_id(conn, actor, ids).values()}
            owed = lists.open_invoices_of(conn, actor, customers, item.line.amount.currency)
            unused = [i for i in owed if i.id not in used]
        said = done_match(conn, actor, done)
        open_day = day_for_locked(conn, chosen.match) if chosen else None
    return page(
        request, "review.html", item=item, sheets=sheets, chosen=chosen, answer=answer,
        place=place, queue=queue, queue_start=start, jumps=jumps, unused=unused, done=said,
        open_day=open_day, blocked=chosen is not None and own_above_limit(request, chosen.match),
    )  # fmt: skip


def _queue_jumps(
    conn: Connection, actor: Actor, account: str, start: int, total: int
) -> tuple[int | None, int | None]:
    """The first line of the page before and of the page after."""

    def line_at(offset: int) -> int | None:
        if not 0 <= offset < total:
            return None
        found = lists.list_lines(
            conn, actor, account, REVIEW, oldest_first=True, limit=1, offset=offset
        )
        return found.items[0].line.id if found.items else None

    return line_at(start - QUEUE_PAGE), line_at(start + QUEUE_PAGE)


# One match


@router.get("/matches/{match_id}")
def one_match(request: Request, match_id: int) -> Response:
    actor = visitor_of(request).actor
    with reading(request) as conn:
        match = review.get_match(conn, actor, match_id)
        [sheet] = sheets_for(request, conn, [match])
        records = audit_log.read(conn, actor, subject=f"match {match_id}")
        open_day = day_for_locked(conn, match)
    return page(request, "match.html", sheet=sheet, match=match, records=records, open_day=open_day)


def _after_decision(request: Request, form: FormData, conn: Connection, match_id: int) -> str:
    """Back to where the person was, or on to the next line in the queue."""
    back = text(form, "back")
    if back:
        path = safe_path(back, "/review")
        return f"{path}{'&' if '?' in path else '?'}done={match_id}"
    actor, account = visitor_of(request).actor, account_of(request)
    match = review.get_match(conn, actor, match_id)
    place = lists.place_in_queue(conn, actor, account, match.lines[0])
    return (
        f"/review/{place.next_id}?done={match_id}" if place.next_id else f"/review?done={match_id}"
    )


def _day(form: FormData) -> date | None:
    value = text(form, "posted_on")
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise InvalidRequest("Write the day like 2026-12-01") from None


@router.post("/matches/{match_id}/accept")
def accept(request: Request, match_id: int, form: CheckedForm) -> Response:
    """An approver posts to the ledger, a preparer passes the suggestion on to an approver."""
    visitor = visitor_of(request)
    with writing(request) as conn:
        if visitor.can_approve:
            limit = site_of(request).settings.approval_limit
            review.approve(conn, visitor.actor, match_id, limit, _day(form))
        else:
            review.put_forward(conn, visitor.actor, match_id)
        target = _after_decision(request, form, conn, match_id)
    return go(target)


@router.post("/matches/{match_id}/reject")
def reject(request: Request, match_id: int, form: CheckedForm) -> Response:
    with writing(request) as conn:
        review.reject(conn, visitor_of(request).actor, match_id, text(form, "reason")[:500])
        target = _after_decision(request, form, conn, match_id)
    return go(target)


@router.post("/matches/{match_id}/undo")
def undo(request: Request, match_id: int, form: CheckedForm) -> Response:
    with writing(request) as conn:
        reason = text(form, "reason")[:500]
        review.undo(conn, visitor_of(request).actor, match_id, reason, _day(form))
    return go(f"/matches/{match_id}")


# Matching by hand


@router.get("/lines/{line_id}/match")
def change_form(request: Request, line_id: int, replaces: int = 0) -> Response:
    with reading(request) as conn:
        item = lists.get_line(conn, visitor_of(request).actor, account_of(request), line_id)
        old = next((m for m in item.matches if m.id == replaces), None)
    parts = []
    if old is not None:
        parts = [
            PartRequest(
                a.account.value,
                str(a.amount.amount),
                old.invoice_numbers.get(a.invoice_id or 0, ""),
            )
            for a in old.allocations
        ]
    also = {line.id for line in old.lines} if old is not None else set()
    return _change_page(request, item, parts, replaces if old else 0, also | {line_id}, "")


def _change_page(
    request: Request, item: LineItem, parts: list[PartRequest], replaces: int, chosen: set[int],
    note: str, said: str = "",
) -> Response:  # fmt: skip
    actor, account = visitor_of(request).actor, account_of(request)
    with reading(request) as conn:
        helpful = lists.open_invoices_for_payer(conn, actor, item.line)
        others: list[LineItem] = []
        if item.line.payer.strip():
            same = lists.list_lines(conn, actor, account, search=item.line.payer, limit=30)
            others = [
                other for other in same.items
                if other.status != lists.MATCHED and other.line.id != item.line.id
            ]  # fmt: skip
    empty = [PartRequest(Account.RECEIVABLES.value, "", "")] * (_EMPTY_ROWS if parts else 1)
    return page(
        request, "change.html", 422 if said else 200, item=item, parts=[*parts, *empty],
        helpful=helpful, others=others, chosen=chosen, replaces=replaces, note=note, said=said,
        accounts=ACCOUNT_WORDS,
    )  # fmt: skip


@router.post("/lines/{line_id}/match")
def save_change(request: Request, line_id: int, form: CheckedForm) -> Response:
    """Put a match by hand forward. An approver may accept it in the same step."""
    visitor = visitor_of(request)
    typed = zip(texts(form, "account"), texts(form, "invoice"), texts(form, "amount"), strict=False)
    parts = [
        PartRequest(account, amount.replace(",", ""), invoice)
        for account, invoice, amount in typed
        if invoice or amount
    ]
    chosen = {int(i) for i in texts(form, "line") if i.isdecimal()} | {line_id}
    replaces = int(text(form, "replaces")) if text(form, "replaces").isdecimal() else 0
    note = text(form, "note")[:500]
    try:
        with writing(request) as conn:
            match_id = review.propose(
                conn, visitor.actor, sorted(chosen), parts, note, replaces=replaces or None
            )
            if text(form, "then") == "accept" and visitor.can_approve:
                limit: Decimal = site_of(request).settings.approval_limit
                review.approve(conn, visitor.actor, match_id, limit, _day(form))
            target = _after_decision(request, FormData(), conn, match_id)
        return go(target)
    except LedgermatchError as error:
        with reading(request) as conn:
            item = lists.get_line(conn, visitor.actor, account_of(request), line_id)
        return _change_page(request, item, parts, replaces, chosen, note, str(error))


@router.post("/match")
def run_matching(request: Request) -> Response:
    settings = site_of(request).settings.matching
    with writing(request) as conn:
        done = matching.run_matching(conn, visitor_of(request).actor, account_of(request), settings)
    return go(f"/lines?ran={done.automatic}-{done.review}-{done.exceptions}")
