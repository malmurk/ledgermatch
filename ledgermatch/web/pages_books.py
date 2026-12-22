"""The lists, the month-end report with its lock, and the history."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date

from fastapi import APIRouter, Request
from sqlalchemy import Connection
from starlette.responses import Response

from ledgermatch.domain.audit import AuditRecord
from ledgermatch.domain.errors import InvalidRequest, NotFound
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.month_end import Month, MonthEndReport
from ledgermatch.domain.records import Invoice
from ledgermatch.domain.roles import Actor
from ledgermatch.exports import pdf
from ledgermatch.exports.pdf import report_to_pdf
from ledgermatch.exports.xlsx import report_to_xlsx
from ledgermatch.services import audit_log, ledger, lists, month_end, proof
from ledgermatch.services.ledger import LedgerCheck
from ledgermatch.services.lists import LineItem
from ledgermatch.web.pages_review import blocked_for, day_for_locked, done_match, sheets_for
from ledgermatch.web.site import (
    CheckedForm,
    PageNumber,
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
from ledgermatch.web.words import count, plain_words, rule_title

router = APIRouter()
ROWS = 50
_LONGEST_REPORT = 200
_MOST_PAGES = 100_000


@dataclass(frozen=True, slots=True)
class Pages:
    """Numbers for "51 to 100 of 412" and the two links next to it. `page` counts from 1."""

    page: int
    total: int

    @property
    def offset(self) -> int:
        return (self.page - 1) * ROWS

    @property
    def first(self) -> int:
        return min(self.offset + 1, self.total)

    @property
    def last(self) -> int:
        return min(self.offset + ROWS, self.total)


def _offset(page_number: int) -> int:
    if not 1 <= page_number <= _MOST_PAGES:
        raise NotFound("There is no such page in this list")
    return (page_number - 1) * ROWS


@router.get("/lines")
def bank_lines(
    request: Request, show: str = "all", q: str = "", page_number: PageNumber = 1, open: int = 0,
    done: int = 0, ran: str = "",
) -> Response:  # fmt: skip
    if not visitor_of(request).account:
        return go("/import")
    actor, account, q = visitor_of(request).actor, account_of(request), q.strip()[:100]
    with reading(request) as conn:
        found = lists.list_lines(
            conn, actor, account, show, search=q, limit=ROWS, offset=_offset(page_number)
        )
        opened = next((i for i in found.items if i.line.id == open), None)
        sheets = sheets_for(request, conn, opened.matches) if opened else []
        open_day = day_for_locked(conn, sheets[0].match) if sheets else None
        blocked = blocked_for(request, conn, sheets[0].match) if sheets else ("", "")
        said = done_match(conn, actor, done)
        ids = [a.invoice_id for i in found.items for m in i.matches for a in m.allocations]
        invoices = lists.invoices_by_id(conn, actor, [i for i in ids if i is not None])
    counts = [int(n) for n in ran.split("-")] if re.fullmatch(r"\d{1,9}(-\d{1,9}){2}", ran) else []
    return page(
        request, "lines.html", show=show, q=q, items=found.items, opened=opened, sheets=sheets,
        pages=Pages(page_number, found.total), done=said, ran=counts, books={i.line.id: books_side(i, invoices) for i in found.items},
        open_day=open_day, blocked=blocked,
    )  # fmt: skip


@router.get("/invoices")
def invoices(
    request: Request, show: str = "all", q: str = "", page_number: PageNumber = 1
) -> Response:
    q = q.strip()[:100]
    with reading(request) as conn:
        found = lists.list_invoices(
            conn, visitor_of(request).actor, show, search=q, limit=ROWS, offset=_offset(page_number)
        )
    pages = Pages(page_number, found.total)
    return page(request, "invoices.html", show=show, q=q, items=found.items, pages=pages)


def books_side(item: LineItem, invoices: Mapping[int, Invoice]) -> tuple[str, str, Money | None]:
    """The right half of a row: invoice numbers, customer, amount. Empty if nothing is decided."""
    if len(item.matches) != 1:
        return "", "", None
    parts = [(p.invoice_id, p.amount) for p in item.matches[0].allocations if p.invoice_id]
    if not parts:
        return "", "", None
    amount = total((a for _, a in parts), item.line.amount.currency)
    of = [invoices[i] for i, _ in parts]
    if item.matches[0].rule == "payout_net_of_fee":
        return of[0].payout_batch, count(len(of), "sale", "sales"), amount
    more = f" and {len(of) - 1} more" if len(of) > 1 else ""
    return of[0].number + more, of[0].customer, amount


# Month-end


def _months(covered: tuple[date, date] | None) -> list[Month]:
    """Every month the statements touch, newest first."""
    if covered is None:
        return []
    first, last = Month.of(covered[0]), Month.of(covered[1])
    numbers = range(last.year * 12 + last.month - 1, first.year * 12 + first.month - 2, -1)
    return [Month(n // 12, n % 12 + 1) for n in numbers]


@router.get("/month")
def month_report(request: Request, month: str = "", locked: int = 0) -> Response:
    if not visitor_of(request).account:
        return go("/import")
    actor, account = visitor_of(request).actor, account_of(request)
    with reading(request) as conn:
        months = _months(lists.first_and_last_day(conn, actor, account))
        if not months:
            return page(request, "month.html", report=None, months=[], locked=0)
        wanted = Month.parse(month) if month else months[0]
        report = month_end.build_report(conn, actor, account, wanted)
        totals = month_end.month_totals(conn, actor, account, report)
        latest = month_end.latest_lock(conn)
        earlier = month_end.earlier_closings(conn, actor, wanted)
        refusal = month_end.why_not_lock(conn, wanted)
    can_reopen = latest is not None and latest.month == str(wanted)
    return page(
        request, "month.html", report=report, months=months, problems=report.problems(),
        rows=report.rows(), parts=report.matched_parts(), most=_LONGEST_REPORT, pdf_most=pdf.MOST_ROWS, locked=locked, refusal=refusal, earlier=earlier,
        lock=latest if can_reopen else None, totals=totals,
    )  # fmt: skip


@router.get("/month/{month}/report.{kind}")
def download(request: Request, month: str, kind: str) -> Response:
    actor, wanted = visitor_of(request).actor, Month.parse(month)

    def load(conn: Connection) -> MonthEndReport:
        return month_end.build_report(conn, actor, account_of(request), wanted)

    return _as_file(request, load, kind, f"ledgermatch-{wanted}")


@router.get("/month/{month}/closed/{lock_id}/report.{kind}")
def download_closed(request: Request, month: str, lock_id: int, kind: str) -> Response:
    """The report of a month that was closed and opened again, as it was when it was closed."""
    actor, wanted = visitor_of(request).actor, Month.parse(month)

    def load(conn: Connection) -> MonthEndReport:
        return month_end.closed_report(conn, actor, wanted, lock_id, account_of(request))

    return _as_file(request, load, kind, f"ledgermatch-{wanted}-closed-{lock_id}")


def _as_file(
    request: Request, load: Callable[[Connection], MonthEndReport], kind: str, name: str
) -> Response:
    """A report takes seconds and much memory, so they are made one after the other."""
    makers = {
        "pdf": (report_to_pdf, "application/pdf"),
        "xlsx": (
            report_to_xlsx,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    }
    if kind not in makers:
        raise NotFound("The report comes as pdf or xlsx")
    make, media_type = makers[kind]
    headers = {"Content-Disposition": f'attachment; filename="{name}.{kind}"'}
    count_for_address(request, "report", site_of(request).reports_per_hour)
    with site_of(request).report_turns.turn(in_line(request)):
        with reading(request) as conn:
            report = load(conn)
        content = make(report)
    return Response(content, media_type=media_type, headers=headers)


@router.get("/month/{month}/lock")
def lock_form(request: Request, month: str) -> Response:
    """Shows what the lock will cover before anybody can press the button."""
    visitor, wanted = visitor_of(request), Month.parse(month)
    with reading(request) as conn:
        reports = [
            month_end.build_report(conn, visitor.actor, name, wanted)
            for name, _ in visitor.accounts
        ]
        refusal = month_end.why_not_lock(conn, wanted)
        missing = month_end.missing_statements(conn, wanted)
    waiting = sum(len(report.unmatched_items) for report in reports)
    return page(
        request, "lock.html", month=wanted, reports=reports, refusal=refusal, missing=missing,
        waiting=waiting,
    )  # fmt: skip


@router.post("/month/{month}/lock")
def lock(request: Request, month: str, form: CheckedForm) -> Response:
    wanted = Month.parse(month)
    if text(form, "confirm") != str(wanted):
        raise InvalidRequest(f"Type {wanted} to confirm. Nothing was locked")
    with writing(request) as conn:
        month_end.lock_month(conn, visitor_of(request).actor, wanted)
    return go(f"/month?month={wanted}&locked=1")


@router.get("/month/{month}/reopen")
def reopen_form(request: Request, month: str) -> Response:
    wanted = Month.parse(month)
    with reading(request) as conn:
        lock = month_end.latest_lock(conn)
    if lock is None or lock.month != str(wanted):
        raise InvalidRequest("Only the latest locked month can be reopened")
    return page(request, "reopen.html", month=wanted, lock=lock)


@router.post("/month/{month}/reopen")
def ask_to_reopen(request: Request, month: str, form: CheckedForm) -> Response:
    """The first approver asks, with a reason. The month stays locked."""
    actor, wanted = visitor_of(request).actor, Month.parse(month)
    with writing(request) as conn:
        month_end.ask_to_reopen(conn, actor, wanted, text(form, "reason"))
    return go(f"/month/{wanted}/reopen")


@router.post("/month/{month}/reopen/confirm")
def confirm_reopening(request: Request, month: str) -> Response:
    """A second approver confirms. Only now the month is open again."""
    wanted = Month.parse(month)
    with writing(request) as conn:
        month_end.reopen_month(conn, visitor_of(request).actor, wanted)
    return go(f"/month?month={wanted}")


# History


@router.get("/history")
def history(request: Request, page_number: PageNumber = 1, check: int = 0) -> Response:
    actor = visitor_of(request).actor
    totals, differs = _check_everything(request, actor) if check else (None, [])
    with reading(request) as conn:
        records = audit_log.read(conn, actor, limit=ROWS, offset=_offset(page_number))
        newest = audit_log.read(conn, actor, limit=1)
    pages = Pages(page_number, newest[0].seq if newest else 0)
    return page(
        request, "history.html", records=[(r, changes(r)) for r in records], pages=pages,
        proof=totals, problems=[*totals.problems, *differs] if totals else [],
    )  # fmt: skip


def _check_everything(request: Request, actor: Actor) -> tuple[LedgerCheck, list[str]]:
    """This reads all books, so it stands in line like a report."""
    count_for_address(request, "check", site_of(request).reports_per_hour)
    with site_of(request).report_turns.turn(in_line(request)), reading(request) as conn:
        return ledger.check_ledger(conn, actor), proof.check_against_audit(conn, actor)


def changes(record: AuditRecord) -> list[tuple[str, str, str]]:
    """What a record changed: (what, before, after). Example: ("status", "suggested", "posted")."""

    def flat(facts: object, name: str = "") -> dict[str, str]:
        if isinstance(facts, dict):
            return {
                k: v
                for key, value in facts.items()
                for k, v in flat(value, f"{name} {key}".strip()).items()
            }
        if isinstance(facts, list | tuple):
            return {name: ", ".join(str(x) for x in facts)}
        return {name: "" if facts is None else str(facts)}

    after_without_seal = {k: v for k, v in record.after.items() if k != "sealed"}  # for the check
    before, after = flat(dict(record.before)), flat(after_without_seal)
    if "rule" in after:
        after["rule"] = rule_title(after["rule"])
    after = {k: v.replace("_", " ") if k == "parts" else v for k, v in after.items()}
    return [
        (
            name.replace("_", " "),
            plain_words(before.get(name, "")),
            plain_words(after.get(name, "")),
        )
        for name in {**before, **after}
        if before.get(name, "") != after.get(name, "")
    ]
