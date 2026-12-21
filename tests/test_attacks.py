"""The attacks of the security review of 2026-12-22, each one as a test that it no longer works."""

from __future__ import annotations

import io
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime
from typing import Any

import openpyxl
import pytest
from helpers import Office
from sqlalchemy import insert
from test_web import PASSWORD, Browser, Web, review_id, web  # noqa: F401  (web is a fixture)

from ledgermatch.domain.errors import ImportRefused
from ledgermatch.domain.month_end import Month
from ledgermatch.domain.text import possible_references
from ledgermatch.importers.camt053 import read_camt053
from ledgermatch.importers.csv_statement import ColumnProfile, read_csv_statement
from ledgermatch.importers.invoices import read_invoices
from ledgermatch.services import imports, matching, month_end, sign_in
from ledgermatch.tables import attempts

INVOICE_HEAD = "number,customer,issued_on,amount,currency,payout_batch\n"
STATEMENT_HEAD = "Date,Name,Text,Amount,Balance\n"
PROFILE = ColumnProfile("Date", "Name", "Text", amount="Amount", balance="Balance")
OPENING = 1000 + 120 + 145 + 2200 + 33 + 50  # where the statement of the `web` fixture closes


def upload(who: Browser, kind: str, name: str, content: str | bytes) -> tuple[Any, Any]:
    """Returns the preview and the answer to the click on Import."""
    data = content.encode() if isinstance(content, str) else content
    sent = who.post("/import", {"kind": kind, "profile": "Bank"}, {"file": (name, data)})
    assert sent.status_code == 303, sent.text
    place = sent.headers["location"]
    return who.get(place), who.post(f"{place}/confirm")


@pytest.fixture
def desk(web: Web) -> Web:  # noqa: F811
    with web.office.db.writing() as conn:
        imports.save_profile(conn, web.office.pat, "Bank", PROFILE)
    return web


def sql(office: Office, query: str) -> list[Any]:
    with office.db.reading() as conn:
        return [tuple(row) for row in conn.exec_driver_sql(query)]


def lock_november(web: Web, who: str = "Ana") -> Any:  # noqa: F811
    return web.browser(who).post("/month/2026-11/lock", {"confirm": "2026-11"})


# H1: the month lock


@pytest.mark.parametrize("month", ["2036-12", "9999-12", "0001-01", "this month", "2026-10"])
def test_only_the_next_month_that_has_ended_can_be_locked(desk: Web, month: str) -> None:
    month = f"{datetime.now(UTC):%Y-%m}" if month == "this month" else month
    ana = desk.browser("Ana")
    assert ana.get(f"/month/{month}/lock").status_code in (200, 409, 422)
    assert ana.get(f"/month?month={month}").status_code in (200, 422)
    assert ana.post(f"/month/{month}/lock", {"confirm": month}).status_code in (409, 422)
    assert desk.office.count("period_locks") == 0
    assert ana.http.get("/review", follow_redirects=True).status_code == 200


def test_the_lock_page_says_what_is_open_and_what_will_be_refused(desk: Web) -> None:
    page = " ".join(
        re.sub(r"<[^>]+>", "", desk.browser("Ana").get("/month/2026-11/lock").text).split()
    )
    assert "4 bank lines are still open" in page
    assert "Bank files with days up to 30 Nov 2026 will be refused" in page
    assert "Main has no statement up to 30 Nov 2026" in page


def test_a_locked_month_is_reopened_by_two_approvers_only(desk: Web) -> None:
    ana, bo, pat = desk.browser("Ana"), desk.browser("Bo"), desk.browser("Pat")
    assert lock_november(desk).status_code == 303
    before = ana.get("/month/2026-11/report.xlsx").content
    ask, confirm = "/month/2026-11/reopen", "/month/2026-11/reopen/confirm"

    assert pat.post(ask, {"reason": "please"}).status_code == 403
    assert bo.post(confirm).status_code in (409, 422)  # nobody asked yet
    assert ana.post(ask, {"reason": "  "}).status_code == 422
    assert ana.post(ask, {"reason": "The shop statement came late"}).status_code == 303
    assert "The shop statement came late" in bo.get("/month/2026-11/reopen").text
    assert ana.post(confirm).status_code == 403
    assert pat.post(confirm).status_code == 403
    assert "<b>Locked.</b>" in ana.get("/month?month=2026-11").text
    assert bo.post(confirm).status_code == 303
    assert "<b>Locked.</b>" not in ana.get("/month?month=2026-11").text

    trail = sql(desk.office, "SELECT actor, action FROM audit_records ORDER BY seq DESC LIMIT 2")
    assert trail == [("Bo", "reopen month"), ("Ana", "ask to reopen month")]

    # The month changes now, and the closed report from before stays what it was.
    match = review_id(desk, "LARK FILMS")
    assert ana.post(f"/matches/{match}/accept").status_code == 303
    assert cells(ana.get("/month/2026-11/report.xlsx").content) != cells(before)
    [(closed,)] = sql(desk.office, "SELECT id FROM period_locks")
    assert f"/month/2026-11/closed/{closed}/report.pdf" in ana.get("/month?month=2026-11").text
    kept = ana.get(f"/month/2026-11/closed/{closed}/report.xlsx")
    assert cells(kept.content) == cells(before)
    assert lock_november(desk).status_code == 303  # and it can be closed again
    assert "All in order" in ana.get("/history?check=1").text


def cells(workbook: bytes) -> list[Any]:
    book = openpyxl.load_workbook(io.BytesIO(workbook))
    return [[cell.value for cell in row] for sheet in book for row in sheet.iter_rows()]


def test_dates_far_away_get_a_message(desk: Web) -> None:
    pat, ana = desk.browser("Pat"), desk.browser("Ana")
    for day in ("0001-01-01", "9999-12-31", "0999-05-05"):
        row = f"{day},X,Y,1.00,{OPENING + 1}.00\n"
        assert upload(pat, "statement", "s.csv", STATEMENT_HEAD + row)[0].status_code == 422
        row = f"INV-7,X,{day},1.00,EUR,\n"
        assert upload(pat, "invoices", "i.csv", INVOICE_HEAD + row)[0].status_code == 422
        match = review_id(desk, "LARK FILMS")
        assert ana.post(f"/matches/{match}/accept", {"posted_on": day}).status_code == 422


# H2: people


def test_an_approver_cannot_become_somebody_else(desk: Web) -> None:
    ana = desk.browser("Ana")
    new = "chosen by ana 1"
    assert ana.post("/people/password", {"name": "Bo", "password": new}).status_code == 403
    assert ana.post("/people/reset", {"name": "Bo"}).status_code == 403
    add = {"name": "Ana.F", "role": "approver", "password": new}
    assert ana.post("/people", add).status_code == 403
    assert desk.browser().enter("Bo", new).status_code == 401


def test_a_small_own_proposal_needs_another_approver_too(desk: Web) -> None:
    ana, bo = desk.browser("Ana"), desk.browser("Bo")
    line = desk.line_id("NOBODY KNOWN")
    form = {"account": "customer_credit", "invoice": "", "amount": "33.00", "note": "credit"}
    ana.post(f"/lines/{line}/match", {**form, "then": "accept"})
    assert sql(desk.office, f"SELECT match_id FROM bank_lines WHERE id = {line}") == [(None,)]
    ana.post(f"/lines/{line}/match", {**form, "then": "forward"})
    match = review_id(desk, "NOBODY KNOWN")
    assert ana.post(f"/matches/{match}/accept").status_code == 403
    assert bo.post(f"/matches/{match}/accept").status_code == 303


def test_an_administrator_manages_people_and_nothing_else(desk: Web) -> None:
    kim = desk.browser("Kim")
    match, line = review_id(desk, "LARK FILMS"), desk.line_id("NOBODY KNOWN")
    form = {"account": "customer_credit", "invoice": "", "amount": "33.00"}
    for path in (
        f"/matches/{match}/accept", f"/matches/{match}/reject", "/match", "/import/account",
        "/month/2026-11/reopen", "/month/2026-11/reopen/confirm",
    ):  # fmt: skip
        assert kim.post(path, {"reason": "x"}).status_code == 403, path
    assert kim.post("/month/2026-11/lock", {"confirm": "2026-11"}).status_code == 403
    kim.post(f"/lines/{line}/match", form)
    assert "NOBODY KNOWN" not in [m.lines[0].payer for m in desk.office.queue()]


def test_a_reset_gives_a_link_that_works_once(desk: Web) -> None:
    bo, kim, visitor = desk.browser("Bo"), desk.browser("Kim"), desk.browser()
    answer = kim.post("/people/reset", {"name": "Bo"})
    found = re.search(r"/set-password\?link=[\w-]{40,}", answer.text)
    assert answer.status_code == 200 and found
    assert bo.get("/lines").status_code == 303  # signed out at once
    assert desk.browser().enter("Bo").status_code == 401  # and the old password is gone

    link, new = found[0], "only bo knows this"
    data, own = {"link": link.partition("=")[2], "password": new}, {"Origin": "http://testserver"}
    assert visitor.get(link).status_code == 200
    assert visitor.http.post("/set-password", data=data, headers=own).status_code == 303
    assert visitor.http.post("/set-password", data=data, headers=own).status_code == 404
    assert visitor.get(link).status_code == 404
    assert desk.browser().enter("Bo", new).status_code == 303
    trail = sql(desk.office, "SELECT actor, action, subject FROM audit_records ORDER BY seq DESC")
    assert ("Kim", "reset password", "user Bo") in trail
    assert ("Bo", "set password", "user Bo") in trail
    assert ("Bo", "sign in", "user Bo") in trail
    assert link.partition("=")[2] not in str(sql(desk.office, "SELECT * FROM password_links"))


def test_a_new_password_needs_the_old_one(desk: Web) -> None:
    vic, new = desk.browser("Vic"), "a brand new one"
    assert vic.post("/people/password", {"password": new, "old": "wrong"}).status_code == 403
    assert vic.post("/people/password", {"password": new, "old": PASSWORD}).status_code == 303
    assert desk.browser().enter("Vic", new).status_code == 303


# H3, H4: files that keep the server busy


def workbook(*cells_to_fill: tuple[int, int, str]) -> bytes:
    book = openpyxl.Workbook()
    for column, name in enumerate(INVOICE_HEAD.strip().split(","), start=1):
        book.active.cell(1, column, name)
    for row, column, value in cells_to_fill:
        book.active.cell(row, column, value)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def test_empty_rows_and_cells_count_too() -> None:
    far_down = workbook((3_000, 16_384, "x"))
    started = time.perf_counter()
    with pytest.raises(ImportRefused, match="more than 2,000 rows"):
        read_invoices(far_down, "a.xlsx", max_rows=2_000)
    wide = workbook(*[(row, column, "x") for row in range(2, 300) for column in range(1, 200)])
    with pytest.raises(ImportRefused, match="too many cells"):
        read_invoices(wide, "a.xlsx", max_rows=300)
    assert time.perf_counter() - started < 5

    for blank in ("\n" * 3_000, ",\n" * 3_000):
        with pytest.raises(ImportRefused, match="more than 2,000 rows"):
            read_invoices((INVOICE_HEAD + blank).encode(), "a.csv", max_rows=2_000)
        data = (STATEMENT_HEAD + "2026-11-02,X,Y,1.00,1.00\n" + "\n" * 3_000).encode()
        with pytest.raises(ImportRefused, match="more than 2,000 rows"):
            read_csv_statement(data, PROFILE, "EUR", max_rows=2_000)


def test_payments_inside_a_batch_count_too() -> None:
    part = '<TxDtls><Amt Ccy="EUR">1.00</Amt></TxDtls>'
    data = f"""<Document xmlns="urn:x"><BkToCstmrStmt><Stmt>
      <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">0.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-11-01</Dt></Dt></Bal>
      <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">50.00</Amt>
        <CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-11-30</Dt></Dt></Bal>
      <Ntry><Amt Ccy="EUR">50.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Sts>BOOK</Sts>
        <BookgDt><Dt>2026-11-02</Dt></BookgDt><NtryDtls>{part * 50}</NtryDtls></Ntry>
      </Stmt></BkToCstmrStmt></Document>""".encode()
    assert len(read_camt053(data, max_rows=60)[0].lines) == 50
    with pytest.raises(ImportRefused, match="more than 40"):
        read_camt053(data, max_rows=40)


def test_a_long_text_costs_little(desk: Web) -> None:
    long = " ".join(f"A{n}" for n in range(20_000))
    started = time.perf_counter()
    assert len(possible_references(long)) > 20_000
    assert time.perf_counter() - started < 2
    row = f"2026-11-20,{'P' * 900},{long},1.00,{OPENING + 1}.00\n"
    assert (
        upload(desk.browser("Pat"), "statement", "s.csv", STATEMENT_HEAD + row)[1].status_code
        == 303
    )
    [(payer, text)] = sql(
        desk.office, "SELECT payer, text FROM bank_lines ORDER BY id DESC LIMIT 1"
    )
    assert len(payer) <= 255 and len(text) <= 1_000 and text.endswith("[...]")


def test_a_sign_in_works_while_the_rules_think(desk: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    thinking, may_go_on, real = threading.Event(), threading.Event(), matching.match_lines

    def slow(*args: Any) -> Any:
        thinking.set()
        may_go_on.wait(20)
        return real(*args)

    pat, answers = desk.browser("Pat"), []
    monkeypatch.setattr(matching, "match_lines", slow)
    run = threading.Thread(target=lambda: answers.append(pat.post("/match")))
    run.start()
    try:
        assert thinking.wait(10)
        started = time.perf_counter()
        assert desk.browser().enter("Bo").status_code == 303
        assert time.perf_counter() - started < 3
    finally:
        may_go_on.set()
        run.join()
    assert answers[0].status_code == 303


def test_a_decision_during_the_thinking_is_kept(desk: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bo accepts while the rules work on the old state. The run must look again."""
    real, seen = matching.match_lines, []
    match = review_id(desk, "LARK FILMS")
    bo = desk.browser("Bo")

    def interrupted(*args: Any) -> Any:
        seen.append(1)
        if len(seen) == 1:
            assert bo.post(f"/matches/{match}/accept").status_code == 303
        return real(*args)

    monkeypatch.setattr(matching, "match_lines", interrupted)
    assert desk.browser("Ana").post("/match").status_code == 303
    assert len(seen) == 2 and desk.office.problems() == []
    assert sql(desk.office, f"SELECT status FROM matches WHERE id = {match}") == [("posted",)]


# M1: the sign-in limits


def test_right_passwords_do_not_use_up_the_limit(desk: Web) -> None:
    for _ in range(32):
        assert sign_in.sign_in(desk.office.db, "Bo", PASSWORD, "10.0.0.1")


def test_nobody_can_shut_out_a_name(desk: Web) -> None:
    at = datetime.now(UTC).isoformat(timespec="seconds")
    with desk.office.db.writing() as conn:
        conn.execute(insert(attempts), [{"key": "sign-in as Ana", "at": at}] * 200)
    assert sign_in.sign_in(desk.office.db, "Ana", PASSWORD, "10.0.0.1")


@pytest.mark.parametrize(("option", "trusted"), [([], None), (["--proxy", "10.0.0.7"], "10.0.0.7")])
def test_a_forwarded_address_counts_only_from_a_named_proxy(
    desk: Web, monkeypatch: pytest.MonkeyPatch, option: list[str], trusted: str | None
) -> None:
    import uvicorn

    from ledgermatch.cli import main

    used: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: used.update(options))
    assert main(["--database", desk.office.db.url, "serve", *option]) == 0
    assert used["proxy_headers"] is (trusted is not None)
    assert used.get("forwarded_allow_ips") == trusted


# M2: a preparer alone


@pytest.mark.parametrize("runner", ["Pat", "Ana"])
def test_an_invoice_made_for_a_payment_goes_to_an_approver(desk: Web, runner: str) -> None:
    pat = desk.browser("Pat")
    row = "INV-2999,Nobody Known,2026-11-01,33.00,EUR,\n"
    assert upload(pat, "invoices", "late.csv", INVOICE_HEAD + row)[1].status_code == 303
    assert desk.browser(runner).post("/match").status_code == 303
    line = desk.line_id("NOBODY KNOWN")
    assert sql(desk.office, f"SELECT match_id FROM bank_lines WHERE id = {line}") == [(None,)]
    match = review_id(desk, "NOBODY KNOWN")
    assert "imported by Pat" in desk.browser("Ana").get(f"/review/{line}").text
    assert desk.browser("Ana").post(f"/matches/{match}/accept").status_code == 303


def test_a_preparers_own_invoice_never_posts_in_their_own_run(desk: Web) -> None:
    pat = desk.browser("Pat")
    row = "INV-3000,Early Bird,2026-11-01,77.00,EUR,\n"
    assert upload(pat, "invoices", "i.csv", INVOICE_HEAD + row)[1].status_code == 303
    row = f"2026-11-20,EARLY BIRD,INV-3000,77.00,{OPENING + 77}.00\n"
    assert upload(pat, "statement", "s.csv", STATEMENT_HEAD + row)[1].status_code == 303
    pat.post("/match")
    query = "SELECT match_id IS NULL FROM bank_lines WHERE payer = 'EARLY BIRD'"
    assert sql(desk.office, query) == [(1,)]
    desk.browser("Ana").post("/match")  # the invoice was there first, and somebody else runs it
    assert sql(desk.office, query) == [(0,)]


# M3, M4: odd content


def test_huge_amounts_are_refused(desk: Web) -> None:
    pat, ana = desk.browser("Pat"), desk.browser("Ana")
    for amount in ("90000000000000000.00", "1e20", "1" * 40):
        rows = "".join(f"INV-{n},Big,2026-11-01,{amount},EUR,\n" for n in (8001, 8002))
        assert upload(pat, "invoices", "i.csv", INVOICE_HEAD + rows)[0].status_code == 422
        row = f"2026-11-20,X,Y,{amount},{amount}\n"
        assert upload(pat, "statement", "s.csv", STATEMENT_HEAD + row)[0].status_code == 422
        form = {"account": "customer_credit", "invoice": "", "amount": amount}
        path = f"/lines/{desk.line_id('NOBODY KNOWN')}/match"
        assert ana.post(path, form).status_code == 422
    huge_cell = STATEMENT_HEAD + f"2026-11-20,X,{'y' * 140_000},1.00,1.00\n"
    assert upload(pat, "statement", "s.csv", huge_cell)[0].status_code == 422
    assert "All in order" in ana.get("/history?check=1").text


def test_odd_bank_texts_do_not_break_the_report(desk: Web) -> None:
    pat = desk.browser("Pat")
    row = f"2026-11-20,BAD\x07NAME,{'W' * 6_000},1.00,{OPENING + 1}.00\n"
    assert upload(pat, "statement", "s.csv", STATEMENT_HEAD + row)[1].status_code == 303
    # Lines stored by an older version still hold such texts.
    with desk.office.db.engine.connect() as conn:
        conn.exec_driver_sql(
            "UPDATE bank_lines SET text = ? WHERE payer LIKE 'BAD%'", ("W\x07" * 6_000,)
        )
        conn.commit()
    for kind in ("pdf", "xlsx"):
        assert pat.get(f"/month/2026-11/report.{kind}").status_code == 200


# M5 to M7: dates and lists


def test_a_late_invoice_is_stored_after_the_lock(desk: Web) -> None:
    assert lock_november(desk).status_code == 303
    rows = "INV-5001,Late Customer,2026-11-29,50.00,EUR,\nINV-5002,New Customer,2026-12-05,60.00,EUR,\n"
    done = upload(desk.browser("Pat"), "invoices", "i.csv", INVOICE_HEAD + rows)[1]
    assert done.status_code == 303
    query = """SELECT i.issued_on, e.posted_on FROM invoices i JOIN postings p ON p.invoice_id = i.id
               JOIN journal_entries e ON e.id = p.entry_id WHERE i.number = 'INV-5001'"""
    assert sql(desk.office, query)[0] == ("2026-11-29", "2026-12-01")
    assert desk.office.problems() == []


def test_the_list_of_differences_adds_up_to_its_row(desk: Web) -> None:
    pat, bo = desk.browser("Pat"), desk.browser("Bo")
    first, second = desk.line_id("NOBODY KNOWN"), desk.line_id("OAK STUDIO")
    form = [("form_token", pat.secret), ("line", str(second)), ("then", "forward")]
    for account, invoice, amount in (
        ("receivables", "INV-1006", "80.00"), ("customer_credit", "", "13.00"), ("differences", "", "-10.00"),
    ):  # fmt: skip
        form += [("account", account), ("invoice", invoice), ("amount", amount)]
    from urllib.parse import urlencode

    kind = {"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"}
    sent = pat.http.post(f"/lines/{first}/match", content=urlencode(form), headers=kind)
    assert sent.status_code == 303, sent.text
    match = review_id(desk, "NOBODY KNOWN")
    assert bo.post(f"/matches/{match}/accept").status_code == 303
    assert _differences(desk) == ("-10.00", ["-10.00"])
    assert bo.post(f"/matches/{match}/undo", {"reason": "wrong"}).status_code == 303
    assert _differences(desk) == ("0.00", ["-10.00", "10.00"])


def _differences(web: Web) -> tuple[str, list[str]]:  # noqa: F811
    with web.office.db.reading() as conn:
        report = month_end.build_report(conn, web.office.vic, "Main", Month(2026, 11))
    assert report.problems() == []
    row = dict(report.rows())["Small differences"]
    return f"{row.amount:.2f}", sorted(f"{i.amount.amount:.2f}" for i in report.difference_items)


def test_a_match_cannot_be_dated_in_the_future(desk: Web) -> None:
    ana = desk.browser("Ana")
    match = review_id(desk, "LARK FILMS")
    for day in ("2999-01-01", "2026-12-01"):  # the month is open, so the entry gets the line's day
        assert ana.post(f"/matches/{match}/accept", {"posted_on": day}).status_code == 422
    assert ana.post(f"/matches/{match}/accept").status_code == 303
    assert ana.post(f"/matches/{match}/undo", {"reason": ""}).status_code == 422
    for day in ("2999-01-01", "2026-12-01"):
        answer = ana.post(f"/matches/{match}/undo", {"reason": "x", "posted_on": day})
        assert answer.status_code == 422
    assert lock_november(desk).status_code == 303
    late = {"reason": "x", "posted_on": "2099-01-01"}
    assert ana.post(f"/matches/{match}/undo", late).status_code == 422
    assert (
        ana.post(f"/matches/{match}/undo", {**late, "posted_on": "2026-12-01"}).status_code == 303
    )


# M8: somebody edits the database file

REPLACE_ENTRY = """INSERT OR REPLACE INTO journal_entries SELECT id, kind, '2026-12-15', bank_account_id,
    match_id, reverses_id, 'Bo', created_at FROM journal_entries WHERE kind = 'match'"""
REPLACE_POSTING = """INSERT OR REPLACE INTO postings SELECT id, entry_id, 'refunds', currency,
    amount_minor, invoice_id FROM postings WHERE account = 'receivables' AND amount_minor < 0"""


def edit(web: Web, statement: str, *, without_triggers: bool) -> None:  # noqa: F811
    path = web.office.db.url.removeprefix("sqlite:///")
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        if without_triggers:
            names = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
            for (name,) in names:
                conn.execute(f"DROP TRIGGER {name}")
        conn.execute(statement)
    finally:
        conn.close()


@pytest.mark.parametrize("statement", [REPLACE_ENTRY, REPLACE_POSTING])
def test_insert_or_replace_cannot_rewrite_the_ledger(desk: Web, statement: str) -> None:
    with pytest.raises(sqlite3.Error, match="append-only"):
        edit(desk, statement, without_triggers=False)


@pytest.mark.parametrize(
    "statement",
    [
        REPLACE_ENTRY,
        REPLACE_POSTING,
        "UPDATE journal_entries SET created_by = 'Bo' WHERE kind = 'match'",
        "INSERT INTO journal_entries (kind, posted_on, created_by, created_at) "
        "VALUES ('match', '2026-11-02', 'Bo', 'x')",
        "DELETE FROM period_locks",
        "UPDATE period_locks SET last_day = '2026-10-31'",
        "UPDATE period_locks SET report = '{}'",
        "UPDATE bank_lines SET payer = 'SOMEBODY ELSE' WHERE match_id IS NOT NULL",
        "UPDATE bank_lines SET amount_minor = amount_minor + 1 WHERE payer = 'FERN BOOKS'",
        "UPDATE invoices SET customer = 'Somebody Else' WHERE number = 'INV-1001'",
        "UPDATE matches SET proposed_by = 'Pat' WHERE status = 'posted'",
        "UPDATE matches SET decided_by = 'Bo' WHERE status = 'posted'",
    ],
)
def test_an_edited_database_is_noticed(desk: Web, statement: str) -> None:
    ana = desk.browser("Ana")
    assert lock_november(desk).status_code == 303
    assert "All in order" in ana.get("/history?check=1").text
    edit(desk, statement, without_triggers=True)
    assert "Something is wrong" in ana.get("/history?check=1").text


# The low findings


def test_one_invoice_in_two_spellings_is_one_invoice(desk: Web) -> None:
    row = "INV 1001,Fern Books,2026-10-01,120.00,EUR,\n"
    preview, _ = upload(desk.browser("Pat"), "invoices", "i.csv", INVOICE_HEAD + row)
    assert preview.status_code == 422 and "INV-1001" in preview.text


def test_a_known_statement_must_still_close_like_the_books(desk: Web) -> None:
    """The books hold two lines of 20 November. A file with one of them closes too low."""
    first = f"2026-11-20,ONE,x,10.00,{OPENING + 10}.00\n"
    both = first + f"2026-11-20,TWO,y,5.00,{OPENING + 15}.00\n"
    pat = desk.browser("Pat")
    assert upload(pat, "statement", "s.csv", STATEMENT_HEAD + both)[1].status_code == 303
    known = upload(pat, "statement", "s.csv", STATEMENT_HEAD + both)[0]
    assert "Nothing new in this file" in known.text
    assert upload(pat, "statement", "s.csv", STATEMENT_HEAD + first)[0].status_code == 422
