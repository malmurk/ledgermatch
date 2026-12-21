"""The operations against a real SQLite database: imports, decisions, roles, month-end, audit."""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import replace

import pytest
from helpers import Office, eur, nov
from openpyxl import load_workbook
from pypdf import PdfReader
from sqlalchemy import Connection
from sqlalchemy.exc import DatabaseError

from ledgermatch.domain.errors import (
    AlreadyDecided,
    ImportRefused,
    InvalidRequest,
    LedgermatchError,
    NotAllowed,
    PeriodLocked,
    StatementRefused,
)
from ledgermatch.domain.month_end import Month, MonthEndReport
from ledgermatch.domain.roles import Actor, Role
from ledgermatch.exports.pdf import report_to_pdf
from ledgermatch.exports.xlsx import report_to_xlsx
from ledgermatch.importers.csv_statement import ColumnProfile
from ledgermatch.services import (
    audit_log,
    imports,
    ledger,
    matching,
    month_end,
    review,
    users,
)
from ledgermatch.services.review import PartRequest

NOVEMBER = Month(2026, 11)


def do(office: Office, operation: Callable[..., object], *args: object, **named: object) -> object:
    with office.db.writing() as conn:
        return operation(conn, *args, **named)


def approve_first(office: Office, actor: Actor | None = None) -> int:
    match_id = office.queue()[0].id
    do(office, review.approve, actor or office.ana, match_id)
    return match_id


def report(office: Office, month: Month = NOVEMBER) -> MonthEndReport:
    with office.db.reading() as conn:
        return month_end.build_report(conn, office.vic, "Main", month)


# Imports


def test_the_same_file_twice_adds_nothing(office: Office) -> None:
    made = office.statement((2, "3.50", "Cafe", "coffee"), (2, "3.50", "Cafe", "coffee"))
    first, second = office.store(made), office.store(made)
    assert (first.new, first.already_there) == (2, 0)
    assert (second.new, second.already_there) == (0, 2)
    assert office.count("bank_lines") == 2 and office.count("journal_entries") == 3
    assert office.problems() == []


def test_overlapping_statements_add_only_the_new_lines(office: Office) -> None:
    office.add_lines((2, "10.00", "A", "x"), (3, "5.00", "B", "y"), (3, "5.00", "B", "y"))
    overlap = replace(
        office.statement((3, "5.00", "B", "y"), (3, "5.00", "B", "y"), (4, "7.00", "C", "z")),
        opening=eur("1010.00"), closing=eur("1027.00"),
    )  # fmt: skip
    result = office.store(overlap)
    assert (result.new, result.already_there) == (1, 2)
    assert office.count("bank_lines") == 4 and office.problems() == []


def test_a_statement_that_does_not_add_up_is_refused_whole(office: Office) -> None:
    wrong = replace(office.statement((2, "10.00", "A", "x")), closing=eur("1010.01"))
    with pytest.raises(StatementRefused, match=r"Difference: 0\.01 EUR"):
        office.store(wrong)
    assert office.count("bank_lines") == 0 and office.count("journal_entries") == 0


def test_a_missing_statement_in_between_is_noticed(office: Office) -> None:
    office.add_lines((2, "10.00", "A", "x"))
    office.balance = eur("1500.00")
    with pytest.raises(StatementRefused, match="missing"):
        office.add_lines((9, "10.00", "A", "x"))


def test_a_changed_overlap_is_refused(office: Office) -> None:
    made = office.statement((2, "10.00", "A", "x"), (3, "5.00", "B", "y"))
    office.store(made)
    renamed = replace(made, lines=(replace(made.lines[0], payer="A Ltd"), made.lines[1]))
    with pytest.raises(StatementRefused, match="overlapping"):
        office.store(renamed)
    assert office.count("bank_lines") == 2


def test_a_file_for_another_account_or_currency_is_refused(office: Office) -> None:
    made = office.statement((2, "10.00", "A", "x"))
    with pytest.raises(ImportRefused, match="account"):
        office.store(replace(made, account="DE99"))
    with office.db.writing() as conn:
        imports.add_bank_account(conn, office.ana, "Dollars", "US1", "USD")
    with pytest.raises(ImportRefused, match="EUR"):
        do(office, imports.import_statement, office.pat, "Dollars", replace(made, account=""), "f")


def test_invoices_twice_and_invoices_that_changed(office: Office) -> None:
    assert office.add_invoices(("INV-1", "Fern", "10.00")).new == 1
    assert office.add_invoices(("INV-1", "Fern", "10.00")).already_there == 1
    with pytest.raises(ImportRefused, match="other details"):
        office.add_invoices(("INV-1", "Fern", "11.00"))


def test_a_profile_is_stored_and_read_back(office: Office) -> None:
    profile = ColumnProfile(date="D", payer="P", text="T", amount="A", decimal_mark=",")
    do(office, imports.save_profile, office.pat, "My bank", profile)
    assert do(office, imports.get_profile, office.vic, "My bank") == profile


# Matching and undo


def test_a_match_posts_balanced_entries_and_an_undo_frees_both_sides(office: Office) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"))
    office.add_lines((2, "99.96", "FERN BOOKS", "INV-20519"))
    assert office.match().automatic == 1
    assert office.open_minor("INV-20519") == 0 and office.problems() == []
    entries_before = office.count("journal_entries")
    [match_id] = office.posted_ids()

    do(office, review.undo, office.ana, match_id, "wrong customer")
    assert office.open_minor("INV-20519") == 10_000
    assert office.count("journal_entries") == entries_before + 1  # added, nothing removed
    assert office.count("bank_lines WHERE match_id IS NULL") == 1
    assert office.problems() == []

    again = office.match()  # a person said no, so the program only asks
    assert (again.automatic, again.review) == (0, 0)
    line_id = int(
        str(do(office, lambda c: c.exec_driver_sql("SELECT id FROM bank_lines").scalar()))
    )
    parts = [PartRequest("receivables", "99.96", "INV-20519")]
    new_id = do(office, review.propose, office.pat, [line_id], parts, "by hand")
    do(office, review.approve, office.ana, new_id)
    assert office.open_minor("INV-20519") == 4 and office.problems() == []


def test_a_match_cannot_be_undone_twice(office: Office) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"))
    office.add_lines((2, "100.00", "FERN BOOKS", "INV-20519"))
    office.match()
    [match_id] = office.posted_ids()
    do(office, review.undo, office.ana, match_id, "x")
    with pytest.raises(AlreadyDecided):
        do(office, review.undo, office.ana, match_id, "x")


def test_a_payment_with_a_chargeback_cannot_be_undone_first(office: Office) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"))
    office.add_lines((2, "100.00", "FERN BOOKS", "INV-20519"))
    office.add_lines((5, "-100.00", "FERN BOOKS", "CHARGEBACK INV-20519"))
    office.match()
    [payment] = office.posted_ids()
    approve_first(office)
    assert office.open_minor("INV-20519") == 10_000
    with pytest.raises(InvalidRequest, match="later one first"):
        do(office, review.undo, office.ana, payment, "x")
    assert office.problems() == []


def test_a_second_run_changes_nothing(office: Office) -> None:
    office.add_invoices(("INV-1001", "Fern Books", "50.00"), ("INV-1002", "Fern Books", "50.00"))
    office.add_lines((2, "50.00", "FERN BOOKS", ""), (3, "9.00", "NOBODY", ""))
    office.match()
    before = [m.id for m in office.queue()]
    office.match()
    assert [m.id for m in office.queue()] == before and len(before) == 2


def test_approving_one_answer_closes_the_other(office: Office) -> None:
    office.add_invoices(("INV-1001", "Fern Books", "50.00"), ("INV-1002", "Fern Books", "50.00"))
    office.add_lines((2, "50.00", "FERN BOOKS", ""))
    office.match()
    first, second = office.queue()
    do(office, review.approve, office.ana, first.id)
    assert office.queue() == []
    with pytest.raises(AlreadyDecided):
        do(office, review.approve, office.ana, second.id)


def test_exceptions_list_has_reasons(office: Office) -> None:
    office.add_lines((2, "50.00", "NOBODY", ""))
    office.match()
    with office.db.reading() as conn:
        [item] = review.list_exceptions(conn, office.vic, "Main")
    assert "NOBODY is not a customer" in item.reason and item.next_step


# Stale decisions: both people looked at the page before either of them clicked


def waiting_twins(office: Office) -> tuple[matching.ReadyMatch, matching.ReadyMatch]:
    office.add_invoices(("INV-1001", "Fern Books", "50.00"), ("INV-1002", "Fern Books", "50.00"))
    office.add_lines((2, "50.00", "FERN BOOKS", ""))
    office.match()
    first, second = (
        matching.ReadyMatch(m.id, 1, m.rule, m.status, m.lines, m.allocations, nov(2))
        for m in office.queue()
    )
    return first, second


def test_a_decision_on_an_old_page_is_refused(office: Office) -> None:
    first, _ = waiting_twins(office)
    do(office, matching.post_matches, "Ana", [first])
    with pytest.raises(AlreadyDecided, match="proposal"):
        do(office, matching.post_matches, "Bo", [first])


def test_two_answers_for_one_line_cannot_both_be_posted(office: Office) -> None:
    first, second = waiting_twins(office)
    do(office, matching.post_matches, "Ana", [first])
    with pytest.raises(AlreadyDecided, match="bank line"):
        do(office, matching.post_matches, "Bo", [second])
    assert office.problems() == []


def test_an_invoice_cannot_be_paid_beyond_its_open_amount(office: Office) -> None:
    office.add_invoices(("INV-1001", "Fern Books", "50.00"))
    office.add_lines((2, "50.00", "FERN BOOKS", ""), (2, "50.00", "FERN BOOKS", ""))
    office.match()
    first, second = office.queue()
    do(office, review.approve, office.ana, first.id)
    with pytest.raises(AlreadyDecided, match="open amount"):
        do(office, review.approve, office.ana, second.id)


# Matches by hand


def test_a_person_edits_a_proposal(office: Office) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"))
    office.add_lines((2, "60.00", "FERN BOOKS", "INV-20519"))
    office.match()
    [old] = office.queue()
    parts = [PartRequest("receivables", "61.00", "INV-20519"), PartRequest("payment_fees", "-1.00")]
    new_id = do(
        office, review.propose, office.pat, [old.lines[0].id], parts, "bank fee", replaces=old.id
    )
    assert [m.id for m in office.queue()] == [new_id]
    office.match()  # a run leaves a colleague's proposal alone
    assert [m.id for m in office.queue()] == [new_id]
    do(office, review.approve, office.ana, new_id)
    assert office.open_minor("INV-20519") == 3_900 and office.problems() == []


@pytest.mark.parametrize(
    "parts",
    [
        [], [PartRequest("receivables", "59.99", "INV-20519")], [PartRequest("bank", "60.00")],
        [PartRequest("receivables", "60.00")], [PartRequest("receivables", "ten", "INV-20519")],
        [PartRequest("receivables", "60.00", "INV-404")], [PartRequest("receivables", "60.00", "USD-1")],
    ],
)  # fmt: skip
def test_a_match_by_hand_that_makes_no_sense_is_refused(
    office: Office, parts: list[PartRequest]
) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"))
    office.add_invoices(("USD-1", "Fern Books", "100.00"), currency="USD")
    office.add_lines((2, "60.00", "FERN BOOKS", ""))
    with pytest.raises(LedgermatchError):
        do(office, review.propose, office.pat, [1], parts, "")
    assert office.count("matches") == 0


# Roles


def test_nobody_approves_their_own_proposal(office: Office) -> None:
    office.add_invoices(("INV-1", "Fern", "1000.00"), ("INV-2", "Fern", "1000.01"))
    office.add_lines((2, "1000.00", "F", ""), (3, "1000.01", "F", ""))
    small = do(
        office,
        review.propose,
        office.ana,
        [1],
        [PartRequest("receivables", "1000.00", "INV-1")],
        "",
    )
    large = do(
        office,
        review.propose,
        office.ana,
        [2],
        [PartRequest("receivables", "1000.01", "INV-2")],
        "",
    )
    with pytest.raises(NotAllowed, match="nother approver"):
        do(office, review.approve, office.ana, small)
    with pytest.raises(NotAllowed, match="nother approver"):
        do(office, review.approve, office.ana, large)
    do(office, review.approve, office.bo, large)


def test_a_small_line_cannot_hide_a_large_write_off(office: Office) -> None:
    office.add_invoices(("INV-1", "Fern", "5000.00"))
    office.add_lines((2, "1.00", "F", ""))
    parts = [PartRequest("receivables", "5000.00", "INV-1"), PartRequest("differences", "-4999.00")]
    match_id = do(office, review.propose, office.ana, [1], parts, "")
    with pytest.raises(NotAllowed):
        do(office, review.approve, office.ana, match_id)


def test_putting_forward_a_suggestion_makes_it_your_own(office: Office) -> None:
    office.add_invoices(("INV-1001", "Fern", "5000.00"), ("INV-1002", "Fern", "5000.00"))
    office.add_lines((2, "5000.00", "FERN", ""))
    office.match()
    match_id = office.queue()[0].id
    do(office, review.put_forward, office.ana, match_id)
    with pytest.raises(NotAllowed):
        do(office, review.approve, office.ana, match_id)
    do(office, review.approve, office.bo, match_id)


OPERATIONS: dict[str, tuple[set[str], Callable[[Connection, Actor, Office], object]]] = {
    "import invoices": ({"Pat", "Ana"}, lambda c, a, o: imports.import_invoices(c, a, [], "f")),
    "import statement": (
        {"Pat", "Ana"},
        lambda c, a, o: imports.import_statement(c, a, "Main", o.statement((9, "1.00", "", "")), "f"),
    ),
    "add account": ({"Pat", "Ana"}, lambda c, a, o: imports.add_bank_account(c, a, "B", "B1", "EUR")),
    "save profile": (
        {"Pat", "Ana"},
        lambda c, a, o: imports.save_profile(c, a, "p", ColumnProfile("d", "p", "t", "a")),
    ),
    "match": ({"Pat", "Ana"}, lambda c, a, o: matching.run_matching(o.db, a, "Main", matching.MatchSettings())),
    "propose": (
        {"Pat", "Ana"},
        lambda c, a, o: review.propose(c, a, [2], [PartRequest("customer_credit", "9.00")], ""),
    ),
    "put forward": ({"Pat", "Ana"}, lambda c, a, o: review.put_forward(c, a, 2)),
    "reject": ({"Pat", "Ana"}, lambda c, a, o: review.reject(c, a, 2, "no")),
    "approve": ({"Ana"}, lambda c, a, o: review.approve(c, a, 2)),
    "undo": ({"Ana"}, lambda c, a, o: review.undo(c, a, 1, "no")),
    "lock": ({"Ana"}, lambda c, a, o: month_end.lock_month(c, a, NOVEMBER)),
    "add user": ({"Kim"}, lambda c, a, o: users.add_user(c, a, "New", Role.VIEWER)),
    "list users": ({"Kim"}, lambda c, a, o: users.list_users(c, a)),
    "read queue": ({"Vic", "Pat", "Ana"}, lambda c, a, o: review.list_queue(c, a, "Main")),
    "read match": ({"Vic", "Pat", "Ana"}, lambda c, a, o: review.get_match(c, a, 1)),
    "read exceptions": ({"Vic", "Pat", "Ana"}, lambda c, a, o: review.list_exceptions(c, a, "Main")),
    "report": ({"Vic", "Pat", "Ana"}, lambda c, a, o: month_end.build_report(c, a, "Main", NOVEMBER)),
    "check": ({"Vic", "Pat", "Ana"}, lambda c, a, o: ledger.check_ledger(c, a)),
    "audit": ({"Vic", "Pat", "Ana"}, lambda c, a, o: audit_log.read(c, a)),
}  # fmt: skip


@pytest.mark.parametrize("name", OPERATIONS)
def test_every_operation_checks_the_role(office: Office, name: str) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"), ("INV-20600", "Fern", "30.00"))
    office.add_lines(
        (2, "10.00", "F", "INV-20519"), (3, "9.00", "F", ""), (4, "30.00", "F", "INV-20600")
    )
    office.match()  # match 1 is posted or suggested, see below
    [posted] = office.posted_ids()
    [suggested] = [m.id for m in office.queue()]
    allowed, operation = OPERATIONS[name]
    if allowed >= {"Vic"}:
        allowed = allowed | {"Kim"}  # an administrator reads like a viewer
    for actor in (office.vic, office.pat, office.ana, office.kim):
        conn = office.db.engine.connect()
        try:
            text = {1: posted, 2: suggested}
            run = _with_ids(name, operation, text)
            if actor.name in allowed:
                run(conn, actor, office)
            else:
                with pytest.raises(NotAllowed):
                    run(conn, actor, office)
        finally:
            conn.rollback()
            conn.close()


def _with_ids(
    name: str, operation: Callable[[Connection, Actor, Office], object], ids: dict[int, int]
) -> Callable[[Connection, Actor, Office], object]:
    """Decisions need real ids, which depend on the order in which the run stored things."""
    real: dict[str, Callable[[Connection, Actor, Office], object]] = {
        "put forward": lambda c, a, o: review.put_forward(c, a, ids[2]),
        "reject": lambda c, a, o: review.reject(c, a, ids[2], "no"),
        "approve": lambda c, a, o: review.approve(c, a, ids[2]),
        "undo": lambda c, a, o: review.undo(c, a, ids[1], "no"),
    }
    return real.get(name, operation)


# Month-end


def busy_month(office: Office) -> None:
    office.add_invoices(("INV-1001", "Fern Ștefan", "100.00"), ("INV-1002", "Moss", "80.00"))
    office.add_lines(
        (2, "99.96", "Fern Ștefan", "INV-1001"), (5, "80.00", "MOSS", "INV-1002"),
        (9, "-12.00", "=cmd|calc", "<b>water</b> & more"), (30, "20.00", "NOBODY", ""),
    )  # fmt: skip
    office.match()


def test_the_report_balances(office: Office) -> None:
    busy_month(office)
    made = report(office)
    assert made.problems() == []
    assert made.rows() == [
        ("Opening balance", eur("1000.00")),
        ("Matched to invoices", eur("180.00")),
        ("Fees kept by payment companies", eur("0.00")),
        ("Small differences", eur("-0.04")),
        ("Kept as customer credit", eur("0.00")),
        ("Refunds", eur("0.00")),
        ("Change in unmatched money", eur("8.00")),
        ("Closing balance", eur("1187.96")),
    ]
    assert made.stated_closing == eur("1187.96")
    assert [i.amount for i in made.unmatched_items] == [eur("-12.00"), eur("20.00")]
    assert [i.amount for i in made.difference_items] == [eur("-0.04")]


def test_the_report_notices_a_wrong_closing_balance(office: Office) -> None:
    busy_month(office)
    assert replace(report(office), stated_closing=eur("1.00")).problems()
    assert replace(report(office), unmatched_items=()).problems()


def test_a_locked_month_rejects_changes(office: Office) -> None:
    busy_month(office)
    do(office, month_end.lock_month, office.ana, NOVEMBER)
    before = report(office)
    assert before.locked
    [first, *_] = office.posted_ids()
    parts = [PartRequest("customer_credit", "20.00")]
    by_hand = do(office, review.propose, office.pat, [4], parts, "")
    late = office.statement((30, "5.00", "LATE", ""))
    late = replace(late, opening=eur("1167.96"), closing=eur("1192.96"),
                   lines=(*office.statement((30, "20.00", "NOBODY", "")).lines, *late.lines))  # fmt: skip
    for change in (
        lambda: do(office, review.undo, office.ana, first, "x"),
        lambda: do(office, review.approve, office.ana, by_hand),
        lambda: office.store(late),
        lambda: do(office, month_end.lock_month, office.ana, NOVEMBER),
    ):
        with pytest.raises(PeriodLocked):
            change()
    december = nov(30).replace(month=12, day=1)
    do(office, review.approve, office.ana, by_hand, posted_on=december)
    do(office, review.undo, office.ana, first, "x", posted_on=december)
    after = report(office)
    assert after.rows() == before.rows()
    assert [i.amount for i in after.unmatched_items] == [i.amount for i in before.unmatched_items]
    assert report(office, Month(2026, 12)).problems() == [] and office.problems() == []


def test_exports_hold_the_numbers_and_no_formulas(office: Office) -> None:
    busy_month(office)
    made = report(office)
    workbook = load_workbook(io.BytesIO(report_to_xlsx(made)))
    cells = [cell for sheet in workbook for row in sheet for cell in row if cell.value is not None]
    assert all(cell.data_type != "f" for cell in cells)
    assert "'=cmd|calc" in [cell.value for cell in cells]
    assert workbook["Summary"]["B11"].value == 1187.96
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(report_to_pdf(made))).pages)
    for wanted in ("1,187.96 EUR", "Fern Ștefan", "<b>water</b> & more", "The report balances"):
        assert wanted in text


# Audit trail


def test_every_decision_is_in_the_audit_trail(office: Office) -> None:
    office.add_invoices(("INV-20519", "Fern Books", "100.00"))
    office.add_lines((2, "100.00", "FERN BOOKS", "INV-20519"))
    office.match()
    [match_id] = office.posted_ids()
    do(office, review.undo, office.ana, match_id, "wrong customer")
    with office.db.reading() as conn:
        undone, matched = audit_log.read(conn, office.vic, subject=f"match {match_id}")
        assert audit_log.verify(conn, office.vic) is None
    assert (matched.actor, matched.after["rule"]) == ("rule", "exact_reference")
    assert matched.before["open"] == {"INV-20519": "100.00 EUR"}
    assert matched.after["open"] == {"INV-20519": "0.00 EUR"}
    assert (undone.actor, undone.after["note"]) == ("Ana", "wrong customer")


@pytest.mark.parametrize(
    ("tampering", "found"),
    [
        ("UPDATE audit_records SET actor = 'Bo' WHERE seq = 3", "Record 3 was changed"),
        ("DELETE FROM audit_records WHERE seq = 3", "Record 3 is missing"),
        ("DELETE FROM audit_records WHERE seq = (SELECT max(seq) FROM audit_records)", "ends at"),
    ],
)
def test_tampering_with_the_audit_trail_is_noticed(
    office: Office, tampering: str, found: str
) -> None:
    with pytest.raises(DatabaseError, match="append-only"):
        do(office, lambda conn: conn.exec_driver_sql(tampering))
    with office.db.writing() as conn:  # somebody with full access removes the triggers first
        for action in ("update", "delete"):
            conn.exec_driver_sql(f"DROP TRIGGER audit_records_no_{action}")
        conn.exec_driver_sql(tampering)
    with office.db.reading() as conn:
        assert found in str(audit_log.verify(conn, office.vic))


@pytest.mark.parametrize("table", ["journal_entries", "postings"])
def test_the_database_refuses_to_change_the_ledger(office: Office, table: str) -> None:
    office.add_invoices(("INV-1", "Fern", "10.00"))
    for statement in (f"UPDATE {table} SET id = id + 100", f"DELETE FROM {table}"):
        with pytest.raises(DatabaseError, match="append-only"):
            do(office, lambda conn, sql=statement: conn.exec_driver_sql(sql))
