"""The second security review of 2026-12-22, the parts below the web pages.

Each test does what the review did, and expects that it no longer works.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
from helpers import SETTINGS, Office, book, eur, invoice, line, nov
from sqlalchemy import text
from test_attacks import INVOICE_HEAD, desk, sql, upload  # noqa: F401  (desk)
from test_web import Web, review_id, web  # noqa: F401  (web is a fixture)

from ledgermatch.domain.book import Book
from ledgermatch.domain.errors import ImportRefused, NotAllowed
from ledgermatch.domain.matcher import Outcome, match_lines
from ledgermatch.domain.money import Money
from ledgermatch.domain.records import BankLine, Invoice, MatchSettings
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.services import audit_log, matching, month_end, proof, review
from ledgermatch.services.month_end import Month
from ledgermatch.web.words import short_reason


def timed(work: Callable[[], Any]) -> tuple[Any, float]:
    start = time.perf_counter()
    return work(), time.perf_counter() - start


# N2: matching has a bounded cost


def many_number_shapes(count: int) -> list[Invoice]:
    """Every invoice number has its own letters in front."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    names = [f"{a}{b}{c}" for a in letters for b in letters for c in letters][:count]
    return [invoice(i, f"{n}-{1000 + i}", f"Firm {n}", "10.00") for i, n in enumerate(names, 1)]


def test_many_kinds_of_invoice_number_cost_nothing_extra() -> None:
    words = " ".join(f"ZZ{n:05d}X" for n in range(120))
    lines = [line(i, "77.00", f"STRANGER {i}", words) for i in range(1, 21)]
    made, seconds = timed(lambda: match_lines(book(many_number_shapes(2_000), lines), SETTINGS))
    assert len(made.exceptions) == 20
    assert seconds < 5  # it was 79 seconds for the pages of the review


def outcome_of(invoices: list[Invoice], lines: list[BankLine], **bounds: int) -> Outcome:
    from ledgermatch.domain.effort import Effort

    settings = MatchSettings(**bounds)  # type: ignore[arg-type]
    effort = Effort(settings.max_line_steps, settings.max_run_steps)
    return match_lines(Book("EUR", invoices, [], lines, effort), settings)


def test_a_line_that_needs_too_much_work_goes_to_a_person_with_the_reason() -> None:
    same_name = [invoice(i, f"INV-{1000 + i}", "Fern Books", "10.00") for i in range(1, 400)]
    lines = [line(1, "3.00", "FERN BOOKS"), line(2, "120.00", "MOSS", "INV-7001")]
    invoices = [*same_name, invoice(900, "INV-7001", "Moss", "120.00")]
    made = outcome_of(invoices, lines, max_line_steps=300)
    assert [p.line_ids for p in made.automatic] == [(2,)]  # the other line is not held up
    assert "too much to compare" in made.exceptions[1].reason
    assert short_reason(made.exceptions[1].reason) != made.exceptions[1].reason


def test_a_run_that_reaches_its_limit_still_ends_with_every_line_somewhere() -> None:
    invoices = [invoice(i, f"INV-{1000 + i}", f"Firm {i}", "10.00") for i in range(1, 300)]
    lines = [line(i, "10.00", f"FIRM {i}", f"INV-{1000 + i}") for i in range(1, 300)]
    made = outcome_of(invoices, lines, max_run_steps=2_000)
    placed = [i for p in made.automatic for i in p.line_ids]
    assert sorted([*placed, *made.review, *made.exceptions]) == [x.id for x in lines]
    cut = [e.reason for e in made.exceptions.values() if "reached its limit" in e.reason]
    assert len(cut) > 100
    assert made.automatic == []  # more lines were given up than anybody can compare


def test_giving_up_on_one_line_never_makes_another_one_certain() -> None:
    """Two people of one family pay the same amount. Only one invoice is open."""
    invoices = [invoice(1, "INV-1001", "Fern Books", "35.00")]
    invoices += [invoice(i, f"INV-{5000 + i}", f"Other {i}", "9.00") for i in range(2, 300)]
    noise = " ".join(f"INV-{5000 + i}" for i in range(2, 300))  # names 298 invoices
    lines = [line(1, "35.00", "FERN BOOKS", noise), line(2, "35.00", "FERN BOOKS")]
    made = outcome_of(invoices, lines)
    assert 1 in made.exceptions and "more than 200" in made.exceptions[1].reason
    assert made.automatic == []
    assert "may want the same invoice" in " ".join(made.review[2][0].evidence)


def test_many_payments_for_one_invoice_end_soon() -> None:
    invoices = [invoice(1, "INV-1001", "Fern Books", "90000.00")]
    lines = [line(i, f"{i}.00", "FERN BOOKS", "INV-1001") for i in range(1, 1_500)]
    made, seconds = timed(lambda: match_lines(book(invoices, lines), SETTINGS))
    assert seconds < 10
    assert len(made.review) + len(made.exceptions) + sum(
        len(p.line_ids) for p in made.automatic
    ) == len(lines)


# N8: no false alarm


def in_the_books(office: Office, *steps: Callable[[Any], object]) -> None:
    for step in steps:
        with office.db.writing() as conn:
            step(conn)


def differs(office: Office) -> list[str]:
    with office.db.reading() as conn:
        return proof.check_against_audit(conn, office.vic)


def reopen(office: Office, month: Month, asks: Any, confirms: Any) -> None:
    in_the_books(
        office,
        lambda conn: month_end.ask_to_reopen(conn, asks, month, "a late file"),
        lambda conn: month_end.reopen_month(conn, confirms, month),
    )


@pytest.fixture
def two_months(office: Office) -> tuple[Office, Month, Month]:
    """October and November, both locked."""
    october = Statement(
        "DE001234", date(2026, 10, 1), date(2026, 10, 31), office.balance, eur("1100.00"),
        (StatementLine(date(2026, 10, 5), eur("100.00"), "OAK", ""),),
    )  # fmt: skip
    office.store(october)
    office.balance = october.closing
    office.add_lines((3, "35.00", "FERN BOOKS", ""), (30, "1.00", "MOSS", ""))
    first, second = Month(2026, 10), Month(2026, 11)
    in_the_books(
        office,
        lambda conn: month_end.lock_month(conn, office.ana, first),
        lambda conn: month_end.lock_month(conn, office.ana, second),
    )
    return office, first, second


def test_a_question_to_reopen_an_earlier_month_ends_without_a_false_alarm(
    two_months: tuple[Office, Month, Month],
) -> None:
    office, october, november = two_months
    reopen(office, november, office.ana, office.bo)
    in_the_books(
        office,
        lambda conn: month_end.ask_to_reopen(conn, office.ana, october, "one more thing"),
        lambda conn: month_end.lock_month(conn, office.bo, november),
    )
    assert differs(office) == []
    reopen(office, november, office.bo, office.ana)
    reopen(office, october, office.ana, office.bo)
    in_the_books(
        office,
        lambda conn: month_end.lock_month(conn, office.ana, october),
        lambda conn: month_end.lock_month(conn, office.bo, november),
    )
    assert differs(office) == []


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE period_locks SET locked_by = 'Eve' WHERE month = '2026-10'",
        "UPDATE period_locks SET asked_by = 'Eve' WHERE month = '2026-10'",
        "UPDATE period_locks SET report = '{}' WHERE month = '2026-11'",
        "DELETE FROM period_locks WHERE month = '2026-11'",
    ],
)
def test_a_real_change_to_a_locked_month_is_still_noticed(
    two_months: tuple[Office, Month, Month], change: str
) -> None:
    office, _, november = two_months
    reopen(office, november, office.ana, office.bo)
    in_the_books(office, lambda conn: month_end.lock_month(conn, office.bo, november))
    assert differs(office) == []
    with office.db.writing() as conn:
        conn.exec_driver_sql(change)
    assert differs(office) == ["The month locks differ from what the audit trail says"]


# N9: nobody lets their own invoice take money


def test_an_approver_does_not_accept_a_match_on_an_invoice_they_imported(
    desk: Web,  # noqa: F811
) -> None:
    ana, bo, pat = desk.browser("Ana"), desk.browser("Bo"), desk.browser("Pat")
    row = "INV-9999,Nobody Known,2026-11-01,33.00,EUR,\n"
    assert upload(ana, "invoices", "late.csv", INVOICE_HEAD + row)[1].status_code == 303
    assert ana.post("/match").status_code == 303
    match, line_id = review_id(desk, "NOBODY KNOWN"), desk.line_id("NOBODY KNOWN")

    page = ana.get(f"/review/{line_id}").text
    assert "You imported INV-9999 yourself." in page
    assert "Another approver must accept it: Bo." in page
    assert f'action="/matches/{match}/accept"' not in page
    refused = ana.post(f"/matches/{match}/accept")
    assert refused.status_code == 403 and "You imported INV-9999 yourself" in refused.text

    # Going through a preparer changes nothing, and neither does the same match by hand.
    assert pat.post(f"/matches/{match}/accept").status_code == 303
    assert ana.post(f"/matches/{match}/accept").status_code == 403
    assert bo.post(f"/matches/{match}/accept").status_code == 303


def test_without_a_second_approver_the_page_says_that_one_is_needed(office: Office) -> None:
    with office.db.writing() as conn:
        conn.execute(text("UPDATE users SET role = 'viewer' WHERE name = 'Bo'"))
    office.add_invoices(("INV-1", "Oak", "145.00"), ("INV-2", "Oak", "145.00"))
    office.add_lines((3, "145.00", "OAK", ""))
    with office.db.writing() as conn:
        conn.execute(text("UPDATE invoices SET imported_by = 'Ana'"))
    office.match()
    with office.db.writing() as conn, pytest.raises(NotAllowed, match="There is none yet"):
        review.approve(conn, office.ana, office.queue()[0].id)


# N10: days of a statement


def test_a_statement_with_days_to_come_is_refused(office: Office) -> None:
    tomorrow = audit_log.today() + timedelta(days=1)
    line_then = (StatementLine(tomorrow, eur("5.00"), "OAK", ""),)
    made = Statement("DE001234", nov(1), tomorrow, eur("1000.00"), eur("1005.00"), line_then)
    with pytest.raises(ImportRefused, match="in the future"):
        office.store(made)
    assert office.count("statements") == 0


# N12: a change in the parts of a posted match


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE match_parts SET amount_minor = amount_minor + 1",
        "UPDATE match_parts SET invoice_id = 2",
        "UPDATE match_parts SET account = 'differences'",
        "DELETE FROM match_parts",
        "UPDATE match_lines SET bank_line_id = 2",
    ],
)
def test_a_changed_part_of_a_posted_match_is_noticed(office: Office, change: str) -> None:
    office.add_invoices(("INV-1001", "Fern", "35.00"), ("INV-1002", "Moss", "77.00"))
    office.add_lines((3, "35.00", "FERN", "INV-1001"), (4, "5.00", "NOBODY", ""))
    office.match()
    assert len(office.posted_ids()) == 1 and differs(office) == []
    with office.db.writing() as conn:
        conn.exec_driver_sql(change)
    assert any("match 1 were changed" in problem for problem in differs(office))


# L6: failed sign-ins are in the trail


def test_a_wrong_password_is_in_the_history(web: Web) -> None:  # noqa: F811
    before = web.office.count("audit_records")
    stranger = web.browser()
    assert stranger.enter("Ana", "not the password").status_code == 401
    assert stranger.enter("No such person", "x").status_code == 401  # nobody's trail
    rows = sql(web.office, "SELECT actor, action, subject FROM audit_records ORDER BY seq DESC")
    assert len(rows) == before + 1 and rows[0] == ("nobody", "failed sign in", "user Ana")
    assert "failed sign in" in re.sub("<[^>]+>", " ", web.browser("Ana").get("/history").text)


def test_wrong_passwords_do_not_hold_up_a_matching_run(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run starts again when the books change. A stranger at the door changes nothing."""
    office.add_lines((3, "35.00", "FERN", ""))
    real, runs = matching.match_lines, []

    def slow(*args: Any) -> Any:
        runs.append(1)
        from ledgermatch.services import sign_in

        assert sign_in.sign_in(office.db, "Ana", "wrong", f"192.0.2.{len(runs)}") is None
        return real(*args)

    monkeypatch.setattr(matching, "match_lines", slow)
    office.match()
    assert len(runs) == 1


def test_currencies_without_cents() -> None:
    assert Money.of("1000", "CLP").to_minor() == 1000
    with pytest.raises(ValueError, match="more decimals"):
        Money.of("10.50", "XOF")


