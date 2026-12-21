"""The web pages through the real app: who may do what, and every flow of the spec."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from helpers import SETTINGS, Office, eur, nov
from httpx import Response
from sqlalchemy import select, update

from ledgermatch.demo import PEOPLE, Demo
from ledgermatch.domain.records import Account, Allocation, BankLine, Invoice
from ledgermatch.domain.roles import Role
from ledgermatch.services import imports, sign_in
from ledgermatch.services.review import MatchView
from ledgermatch.settings import Settings
from ledgermatch.tables import sessions, users
from ledgermatch.web.app import create_app
from ledgermatch.web.sheet import build_sheet, find_words
from ledgermatch.web.site import PUBLIC_PATHS, Site

PASSWORD = "correct horse battery"
_STORED = sign_in.hash_password(PASSWORD)
HOST = "http://testserver"


class Browser:
    """A signed-in browser: keeps the cookie, sends the form secret and the Origin header."""

    def __init__(self, app: Any, name: str = "") -> None:
        self.http = TestClient(app, base_url=HOST, follow_redirects=False)
        self.secret = ""
        if name:
            answer = self.enter(name)
            assert answer.status_code == 303, answer.text
            found = re.search(r'name="form_token" value="(\w+)"', self.get("/people").text)
            assert found
            self.secret = found[1]

    def enter(self, name: str, password: str = PASSWORD) -> Response:
        data = {"name": name, "password": password}
        return self.http.post("/sign-in", data=data, headers={"Origin": HOST})

    def get(self, path: str) -> Response:
        return self.http.get(path)

    def post(self, path: str, data: Any = None, files: Any = None) -> Response:
        form = {"form_token": self.secret, **(data or {})}
        return self.http.post(path, data=form, files=files, headers={"Origin": HOST})


class Web:
    def __init__(self, office: Office) -> None:
        self.office = office
        with office.db.writing() as conn:
            conn.execute(update(users).values(password_hash=_STORED))
        self.site = Site(office.db, Settings(matching=SETTINGS))
        self.app = create_app(self.site)

    def browser(self, name: str = "") -> Browser:
        return Browser(self.app, name)

    def line_id(self, payer: str) -> int:
        with self.office.db.reading() as conn:
            found = conn.exec_driver_sql(f"SELECT id FROM bank_lines WHERE payer = '{payer}'")
            return int(found.scalar_one())


@pytest.fixture
def web(office: Office) -> Web:
    """Invoices and lines: one matched, one with two answers, one large, one unknown."""
    office.add_invoices(
        ("INV-1001", "Fern Books", "120.00"),
        ("INV-1002", "Moss Tiles", "145.00"),
        ("INV-1003", "Moss Tiles", "145.00"),
        ("INV-1004", "Lark Films", "1500.00"),
        ("INV-1005", "Lark Films", "700.00"),
        ("INV-1006", "Oak Studio", "80.00"),
    )
    office.add_lines(
        (2, "120.00", "FERN BOOKS", "INV-1001"),
        (3, "145.00", "MOSS TILES", ""),
        (4, "2200.00", "LARK FILMS", ""),
        (5, "33.00", "NOBODY KNOWN", "<script>alert(1)</script>"),
        (6, "50.00", "OAK STUDIO", "INV-1006"),
    )
    office.match()
    return Web(office)


def review_id(web: Web, payer: str) -> int:
    return next(m.id for m in web.office.queue() if m.lines[0].payer == payer)


def routes(web: Web) -> Iterator[tuple[str, str]]:
    """Every method and address of the app, with 1 for each part that varies."""
    found = list(web.app.routes)
    for part in web.app.routes:
        found += getattr(getattr(part, "original_router", None), "routes", [])
    for route in found:
        if isinstance(route, APIRoute) and route.path not in PUBLIC_PATHS:
            for method in route.methods - {"HEAD"}:
                yield method, re.sub(r"\{\w+\}", "1", route.path)


# Who gets in


def test_every_page_needs_a_session(web: Web) -> None:
    stranger = web.browser()
    all_routes = list(routes(web))
    assert len(all_routes) >= 28
    for method, path in all_routes:
        answer = stranger.get(path) if method == "GET" else stranger.post(path)
        assert answer.status_code == 303, (method, path)
        assert answer.headers["location"].startswith("/sign-in"), (method, path)


def test_every_form_needs_its_secret(web: Web) -> None:
    ana = web.browser("Ana")
    before = web.office.count("audit_records")
    posts = [path for method, path in routes(web) if method == "POST"]
    assert len(posts) >= 13
    ana.secret = "0" * 64
    for path in posts:
        assert ana.post(path).status_code == 403, path
    assert web.office.count("audit_records") == before
    assert ana.get("/lines").status_code == 200  # and nobody was signed out


def test_a_form_from_another_website_is_refused(web: Web) -> None:
    ana = web.browser("Ana")
    data = {"form_token": ana.secret}
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {}):
        assert ana.http.post("/match", data=data, headers=headers).status_code == 403
        assert ana.http.post("/sign-in", data=data, headers=headers).status_code == 403


def test_a_viewer_changes_nothing(web: Web) -> None:
    vic = web.browser("Vic")
    before = web.office.count("audit_records")
    moss, fern = review_id(web, "MOSS TILES"), web.office.posted_ids()[0]
    csv = {"file": ("a.csv", b"x", "text/csv")}
    tries = [
        vic.post(f"/matches/{moss}/accept"),
        vic.post(f"/matches/{moss}/reject"),
        vic.post(f"/matches/{fern}/undo"),
        vic.post("/match"),
        vic.post("/import/account", {"name": "X", "number": "1", "currency": "EUR"}),
        vic.post("/import", {"kind": "invoices"}, csv),
        vic.post("/month/2026-11/lock", {"confirm": "2026-11"}),
        vic.post("/people", {"name": "Eve", "role": "approver", "password": PASSWORD}),
        vic.post("/people/password", {"name": "Ana", "password": PASSWORD}),
    ]
    assert [t.status_code for t in tries] == [403] * len(tries)
    part = {"account": "receivables", "invoice": "INV-1006", "amount": "33"}
    refused = vic.post(f"/lines/{web.line_id('NOBODY KNOWN')}/match", part)
    assert refused.status_code == 422 and "A viewer may not" in refused.text
    assert web.office.count("audit_records") == before


def test_a_preparer_does_not_approve_undo_or_lock(web: Web) -> None:
    pat = web.browser("Pat")
    moss, fern = review_id(web, "MOSS TILES"), web.office.posted_ids()[0]
    assert pat.post(f"/matches/{moss}/accept").status_code == 303
    assert web.office.posted_ids() == [fern]  # put forward, not posted
    assert pat.post(f"/matches/{moss}/accept").status_code == 409
    assert pat.post(f"/matches/{fern}/undo").status_code == 403
    assert pat.post("/month/2026-11/lock", {"confirm": "2026-11"}).status_code == 403


def test_guessed_ids(web: Web) -> None:
    ana = web.browser("Ana")
    for path in ("/matches/999", "/review/999", "/lines/999/match", "/import/abc", "/samples/x"):
        assert ana.get(path).status_code == 404, path
    line = web.line_id("NOBODY KNOWN")
    with web.office.db.writing() as conn:
        imports.add_bank_account(conn, web.office.ana, "Other", "DE00 9", "EUR")
    ana.post("/account", {"account": "Other"})
    answer = ana.get(f"/review/{line}")
    assert answer.status_code == 404 and "is not in Other" in answer.text


def test_an_upload_belongs_to_one_person(web: Web) -> None:
    content = b"number,customer,issued_on,amount,currency\nINV-9,X,2026-11-01,5,EUR\n"
    kept = web.browser("Pat").post(
        "/import", {"kind": "invoices"}, {"file": ("i.csv", content, "text/csv")}
    )
    address = kept.headers["location"]
    ana = web.browser("Ana")
    assert ana.get(address).status_code == 404
    assert ana.post(f"{address}/confirm").status_code == 404


# Passwords and sessions


def test_wrong_passwords_are_limited(web: Web) -> None:
    stranger = web.browser()
    codes = [stranger.enter("Ana", "wrong password").status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    assert stranger.enter("Ana").status_code == 429  # even the right one has to wait
    assert stranger.enter("Bo").status_code == 303


def test_an_unknown_name_gets_the_same_answer(web: Web) -> None:
    stranger = web.browser()
    known, unknown = stranger.enter("Ana", "wrong"), stranger.enter("Nobody", "wrong")
    assert known.status_code == unknown.status_code == 401
    assert known.text.replace("Ana", "") == unknown.text.replace("Nobody", "")


def test_passwords_and_sessions_are_stored_as_hashes(web: Web) -> None:
    with web.office.db.writing() as conn:
        sign_in.set_password(conn, web.office.vic, PASSWORD)
    vic = web.browser("Vic")
    token = vic.http.cookies["session"]
    with web.office.db.reading() as conn:
        stored = conn.execute(select(users.c.password_hash)).scalars().all()
        kept = conn.execute(select(sessions.c.token_hash)).scalars().all()
    assert all(s.startswith("scrypt$") and PASSWORD not in s for s in stored)
    assert len(set(stored)) == 2  # the new one has its own salt
    assert token not in kept and len(kept) == 1


def test_the_cookie_is_protected(web: Web) -> None:
    said = web.browser().enter("Ana").headers["set-cookie"]
    assert "HttpOnly" in said and "SameSite=lax" in said and "Secure" not in said
    secure = Web(web.office)
    secure.site.secure = True
    answer = secure.browser().enter("Ana")
    assert answer.headers["set-cookie"].startswith("__Host-session=")
    assert "Secure" in answer.headers["set-cookie"]
    assert "Strict-Transport-Security" in answer.headers


def test_sign_out_and_a_new_password_end_the_session(web: Web) -> None:
    ana, vic = web.browser("Ana"), web.browser("Vic")
    old = dict(ana.http.cookies)
    assert ana.post("/sign-out").status_code == 303
    ana.http.cookies.update(old)  # a copied cookie is worth nothing any more
    assert ana.get("/lines").status_code == 303
    ana = web.browser("Ana")
    ana.post("/people/password", {"old": PASSWORD, "password": "a new password"})
    assert ana.get("/lines").status_code == 303
    vic.post("/people/password", {"old": PASSWORD, "password": "a new password"})
    assert vic.get("/lines").status_code == 303
    assert vic.enter("Vic").status_code == 401
    assert vic.enter("Vic", "a new password").status_code == 303


def test_a_session_ends_after_its_hours(web: Web) -> None:
    ana = web.browser("Ana")
    with web.office.db.writing() as conn:
        conn.execute(update(sessions).values(expires_at="2026-01-01T00:00:00+00:00"))
    assert ana.get("/lines").status_code == 303


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/\\evil.example"])
def test_sign_in_stays_on_this_site(web: Web, target: str) -> None:
    data = {"name": "Ana", "password": PASSWORD, "next": target}
    answer = web.browser().http.post("/sign-in", data=data, headers={"Origin": HOST})
    assert answer.headers["location"] == "/review"


# What the pages send


PAGES = (
    "/lines", "/lines?show=review", "/lines?show=unmatched", "/lines?show=matched&q=INV",
    "/lines?q=zzz", "/invoices", "/invoices?show=paid", "/month", "/month/2026-11/lock",
    "/history?check=1", "/import", "/people", "/review", "/nothing-here",
)  # fmt: skip


def test_security_headers_and_no_inline_code(web: Web) -> None:
    ana = web.browser("Ana")
    more = [f"/review/{web.line_id(p)}" for p in ("MOSS TILES", "LARK FILMS", "NOBODY KNOWN")]
    more += [f"/lines/{web.line_id('OAK STUDIO')}/match", f"/matches/{web.office.posted_ids()[0]}"]
    more += [f"/lines?open={web.line_id('LARK FILMS')}"]
    for path in (*PAGES, *more):
        answer = ana.get(path)
        policy = answer.headers["content-security-policy"]
        assert "script-src 'self';" in policy and "unsafe" not in policy, path
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["cache-control"] == "no-store"
        assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+=|\sstyle=|<style", answer.text), path
        assert "\u2014" not in answer.text, path
    script = ana.get("/static/app.js")
    assert script.status_code == 200 and "immutable" in script.headers["cache-control"]


def test_bank_text_is_shown_as_text(web: Web) -> None:
    ana = web.browser("Ana")
    line = web.line_id("NOBODY KNOWN")
    for path in ("/lines", f"/lines?open={line}", f"/review/{line}", f"/lines/{line}/match"):
        page = ana.get(path).text
        assert "&lt;script&gt;alert(1)" in page and "<script>alert" not in page, path


def test_a_search_cannot_reach_the_database_language(web: Web) -> None:
    ana = web.browser("Ana")
    for text in ("' OR 1=1 --", "%", "_"):
        assert "No line fits" in ana.http.get("/lines", params={"q": text}).text
    assert "FERN BOOKS" in ana.http.get("/lines", params={"q": "120.00"}).text


# Reviewing


def test_two_answers_are_shown_and_none_is_picked(web: Web) -> None:
    ana, line = web.browser("Ana"), web.line_id("MOSS TILES")
    page = ana.get(f"/review/{line}").text
    assert "Two answers fit" in page and "/accept" not in page
    second = ana.get(f"/review/{line}?answer=2").text
    assert "INV-1003" in second and "/accept" in second


def test_accept_goes_on_to_the_next_line(web: Web) -> None:
    ana, moss = web.browser("Ana"), review_id(web, "MOSS TILES")
    answer = ana.post(f"/matches/{moss}/accept")
    assert answer.headers["location"] == f"/review/{web.line_id('LARK FILMS')}?done={moss}"
    assert "Accepted." in ana.get(answer.headers["location"]).text
    assert moss in web.office.posted_ids() and web.office.problems() == []
    assert ana.post(f"/matches/{moss}/accept").status_code == 409


def test_four_eyes_on_the_page_and_behind_it(web: Web) -> None:
    ana, line = web.browser("Ana"), web.line_id("LARK FILMS")
    parts = {"account": ["receivables"] * 2, "invoice": ["INV-1004", "INV-1005"],
             "amount": ["1,500.00", "700.00"]}  # fmt: skip
    ana.post(f"/lines/{line}/match", {**parts, "then": "forward"})
    mine = next(m.id for m in web.office.queue() if m.proposed_by == "Ana")
    assert "You put this forward yourself" in ana.get(f"/review/{line}").text
    assert ana.post(f"/matches/{mine}/accept").status_code == 403
    assert web.browser("Bo").post(f"/matches/{mine}/accept").status_code == 303
    assert mine in web.office.posted_ids()


def test_reject_and_undo(web: Web) -> None:
    ana, moss = web.browser("Ana"), review_id(web, "MOSS TILES")
    ana.post(f"/matches/{moss}/reject", {"reason": "not theirs"})
    assert "Rejected" in ana.get(f"/matches/{moss}").text
    assert "not theirs" in ana.get("/history").text
    fern = web.office.posted_ids()[0]
    assert ana.post(f"/matches/{fern}/undo", {"reason": "wrong customer"}).status_code == 303
    assert web.office.open_minor("INV-1001") == 12_000 and web.office.problems() == []


def test_a_match_by_hand_that_does_not_add_up_keeps_what_was_typed(web: Web) -> None:
    ana, line = web.browser("Ana"), web.line_id("OAK STUDIO")
    parts = {"account": ["receivables", "payment_fees"], "invoice": ["INV-1006", ""],
             "amount": ["80.00", "-29.00"], "note": "a fee"}  # fmt: skip
    answer = ana.post(f"/lines/{line}/match", {**parts, "then": "accept"})
    assert answer.status_code == 422 and "Not saved." in answer.text
    assert 'value="-29.00"' in answer.text and 'value="a fee"' in answer.text
    parts["amount"] = ["80.00", "-30.00"]
    assert ana.post(f"/lines/{line}/match", parts).status_code == 303
    mine = next(m.id for m in web.office.queue() if m.proposed_by == "Ana")
    assert web.browser("Bo").post(f"/matches/{mine}/accept").status_code == 303
    assert web.office.open_minor("INV-1006") == 0 and web.office.problems() == []


# Importing


STATEMENT = (
    "Date;Who;What;In;Out;Saldo\n"
    "10.12.2026;Fern Books;INV-1;1.234,50;;{first}\n"
    "11.12.2026;Bank;fee;;4,50;{last}\n"
)


def test_a_new_bank_format_from_file_to_ledger(web: Web) -> None:
    pat = web.browser("Pat")
    file = STATEMENT.format(first="4782,50", last="4778,00").encode("cp1252")
    kept = pat.post("/import", {"kind": "statement", "profile": "new"}, {"file": ("b.csv", file)})
    address = kept.headers["location"]
    assert "Which column is which?" in pat.get(address).text
    columns = {"date": "Date", "payer": "Who", "text": "What", "money_in": "In",
               "money_out": "Out", "balance": "Saldo", "date_format": "%d.%m.%Y",
               "decimal_mark": ",", "save_as": "Their bank"}  # fmt: skip
    assert pat.post(f"{address}/columns", {**columns, "date": ""}).status_code == 422
    assert pat.post(f"{address}/columns", columns).status_code == 303
    before = web.office.count("bank_lines"), web.office.count("audit_records")
    preview = pat.get(address).text
    assert "Two new bank lines" in preview or "2 new bank lines" in preview
    assert "It adds up, to the cent" in preview
    assert (web.office.count("bank_lines"), web.office.count("audit_records")) == before
    assert pat.post(f"{address}/confirm").headers["location"].startswith("/import?new=2&known=0")
    assert pat.post(f"{address}/confirm").status_code == 404  # a second click
    assert "Their bank" in pat.get("/import").text and web.office.problems() == []
    again = pat.post(
        "/import", {"kind": "statement", "profile": "Their bank"}, {"file": ("b.csv", file)}
    )
    assert "Nothing new in this file" in pat.get(again.headers["location"]).text


def test_a_statement_that_does_not_add_up_shows_the_difference(web: Web) -> None:
    pat = web.browser("Pat")
    with web.office.db.writing() as conn:
        from ledgermatch.importers.csv_statement import ColumnProfile

        profile = ColumnProfile("D", "P", "T", amount="A", balance="B")
        imports.save_profile(conn, web.office.pat, "p", profile)
    file = b"D,P,T,A,B\n2026-12-01,x,y,10.00,3558.00\n2026-12-02,x,y,10.00,3568.10\n"
    kept = pat.post("/import", {"kind": "statement", "profile": "p"}, {"file": ("s.csv", file)})
    page = pat.get(kept.headers["location"])
    assert page.status_code == 422 and "Difference: €0.10" in page.text
    assert pat.post(f"{kept.headers['location']}/confirm").status_code == 422
    assert web.office.count("statements") == 1


def test_uploads_have_limits(web: Web) -> None:
    web.site.settings = replace(web.site.settings, max_file_bytes=1000, max_rows=2)
    web.site.uploads_per_hour = 3
    pat, kind = web.browser("Pat"), {"kind": "invoices"}
    assert pat.post("/import", kind, {"file": ("a.exe", b"x")}).status_code == 422
    assert "too large" in pat.post("/import", kind, {"file": ("a.csv", b"x" * 1001)}).text
    assert pat.post("/import", kind, {"file": ("a.csv", b"x" * 200_000)}).status_code == 413
    rows = b"number,customer,issued_on,amount,currency\n" + b"I-1,X,2026-11-01,5,EUR\n" * 3
    kept = pat.post("/import", kind, {"file": ("a.csv", rows)})
    assert "more than 2 rows" in pat.get(kept.headers["location"]).text
    codes = [pat.post("/import", kind, {"file": ("a.csv", b"x")}).status_code for _ in range(3)]
    assert codes == [303, 303, 429]


# Month-end


def test_the_lock_says_what_it_does_and_needs_the_month_typed(web: Web) -> None:
    with web.office.db.writing() as conn:
        imports.add_bank_account(conn, web.office.ana, "Second", "DE00 77", "EUR")
    ana = web.browser("Ana")
    page = ana.get("/month/2026-11/lock").text
    assert "will be refused after that" in page and "Main, Second" in page
    assert "November 2026 and every month before it" in page
    for typed in ("", "yes", "2026-10"):
        assert ana.post("/month/2026-11/lock", {"confirm": typed}).status_code == 422
    assert web.office.count("period_locks") == 0
    assert ana.post("/month/2026-11/lock", {"confirm": "2026-11"}).status_code == 303
    moss = review_id(web, "MOSS TILES")
    assert ana.post(f"/matches/{moss}/accept").status_code == 409
    shown = ana.get(f"/review/{web.line_id('MOSS TILES')}?answer=1").text
    assert "is in a locked month" in shown and 'value="2026-12-01"' in shown
    assert ana.post(f"/matches/{moss}/accept", {"posted_on": "2026-12-01"}).status_code == 303
    assert web.office.problems() == []


def test_downloads(web: Web) -> None:
    vic = web.browser("Vic")
    assert vic.get("/month/2026-11/report.pdf").content.startswith(b"%PDF")
    assert vic.get("/month/2026-11/report.xlsx").content.startswith(b"PK")
    assert vic.get("/month/2026-11/report.exe").status_code == 404
    assert vic.get("/month/2026-99/report.pdf").status_code == 422


# An empty program


def test_the_first_steps_in_an_empty_program(web: Web, tmp_path: Path) -> None:
    from ledgermatch.database import Database
    from ledgermatch.services import users as people

    database = Database(f"sqlite:///{tmp_path / 'new.db'}")
    database.upgrade()
    with database.writing() as conn:
        kim = people.add_first_administrator(conn, "Kim")
        people.add_user(conn, kim, "Ana", Role.APPROVER)
        conn.execute(update(users).values(password_hash=_STORED))
    ana = Browser(create_app(Site(database, Settings())), "Ana")
    try:
        assert "Nothing to match yet" in ana.get("/review").text
        assert ana.get("/lines").headers["location"] == "/import"
        for path in ("/invoices", "/import", "/history", "/people"):
            assert ana.get(path).status_code == 200
        ana.post("/import/account", {"name": "Main", "number": "DE1", "currency": "eur"})
        assert "No bank lines yet" in ana.get("/lines").text
        assert "no month to report" in ana.get("/month").text
        assert "Demo with made-up data" not in ana.get("/lines").text
    finally:
        database.engine.dispose()


# The demo


def test_the_demo_works_and_starts_over(tmp_path: Path) -> None:
    demo = Demo(tmp_path, minutes=60)
    app = create_app(demo.site)
    ana = Browser(app)
    try:
        assert ana.enter("Ana", PEOPLE[0].password).status_code == 303
        for path in ("/lines", "/invoices", "/month", "/history?check=1", "/import", "/people"):
            page = ana.get(path)
            assert page.status_code == 200 and "Demo with made-up data" in page.text
        assert "All in order." in ana.get("/history?check=1").text
        assert "Demo with made-up data" in ana.get("/nothing").text
        assert ana.get("/samples/invoices-december.csv").content.startswith(b"number,")
        demo.start_over()
        assert ana.get("/lines").status_code == 303  # the old session is gone with the old data
        assert ana.enter("Ana", PEOPLE[0].password).status_code == 303
    finally:
        demo.site.database.engine.dispose()


def test_the_first_page_quotes_the_benchmark(web: Web) -> None:
    """The numbers on the page are the numbers in docs/BENCHMARK.txt, from both sets."""
    page = web.browser().get("/sign-in").text
    file = Path(__file__).parent.parent / "docs" / "BENCHMARK.txt"
    text = file.read_text(encoding="utf-8")
    rates = re.findall(r"matched automatically:.*\(([\d.]+%)\)", text)
    wrong = re.findall(r"wrong automatic matches: +(\d+)", text)
    assert len(rates) == 2 and wrong == ["0", "0"]
    assert re.findall(r"matched ([\d.]+%)", page) == rates


# The highlighter


def test_find_words() -> None:
    def spans(text: str, key: str) -> list[str]:
        return [text[a:b] for a, b in find_words(text, lambda word: word == key)]

    assert spans("paid INV 20451 thanks", "INV20451") == ["INV 20451"]
    assert spans("20451/20452", "20451") == ["20451"]
    assert spans("Œuvre INV-7", "INV7") == ["INV-7"]


def test_twelve_invoices_get_four_colours_and_then_numbers() -> None:
    amounts = [eur("10.00")] * 12
    invoices = {
        n: Invoice(n, f"INV-{20000 + n}", "Fern Books", nov(1), a, a)
        for n, a in enumerate(amounts, start=1)
    }
    text = " ".join(f"{20000 + n}" for n in range(1, 13))
    line = BankLine(1, nov(2), eur("120.00"), "SOMEBODY", text)
    parts = tuple(Allocation(Account.RECEIVABLES, a, n) for n, a in enumerate(amounts, start=1))
    match = MatchView(1, 1, "Main", "many_invoices", "likely", ("The text names them",),
                      "suggested", "rule", None, None, (line,), parts, {})  # fmt: skip
    sheet = build_sheet(match, invoices, 8)
    pieces = [band.piece for band in sheet.bands]
    assert [p.tone for p in pieces if p] == ["y", "g", "p", "b"] + [""] * 8
    assert [p.marker for p in pieces if p] == [0] * 4 + list(range(5, 13))
    marked = [s for s in sheet.said[0].text if s.piece]
    assert [s.piece for s in marked] == pieces
    assert "".join(s.text for s in sheet.said[0].text) == text


# The figures at the top, and the lists


def test_the_figures_of_a_month_agree_with_its_sum(web: Web) -> None:
    """Also when a line waits over the end of a month, is matched later, and is undone again."""
    from ledgermatch.domain.month_end import Month
    from ledgermatch.services import month_end

    office = web.office
    ana = web.browser("Ana")

    def check(month: int) -> None:
        with office.db.reading() as conn:
            report = month_end.build_report(conn, office.ana, "Main", Month(2026, month))
            tabs = month_end.month_totals(conn, office.ana, "Main", report)
        shown = tabs["matched"].money + tabs["review"].money + tabs["unmatched"].money
        assert shown == report.closing - report.opening + report.unmatched_before
        assert tabs["review"].money + tabs["unmatched"].money == report.unmatched_after
        assert tabs["review"].count + tabs["unmatched"].count == len(report.unmatched_items)
        rows = dict(report.rows())
        parts = [rows[words] for words, _ in report.matched_parts()]
        assert sum(p.to_minor() for p in parts) == tabs["matched"].money.to_minor()
        assert tabs["matched"].count >= 0

    check(11)
    assert ana.post("/month/2026-11/lock", {"confirm": "2026-11"}).status_code == 303
    moss = review_id(web, "MOSS TILES")
    ana.post(f"/matches/{moss}/accept", {"posted_on": "2026-12-01"})
    check(11)
    check(12)
    ana.post(f"/matches/{moss}/undo", {"reason": "wrong", "posted_on": "2026-12-02"})
    check(11)
    check(12)


def test_the_demo_figures_agree_and_its_lists_are_varied(tmp_path: Path) -> None:
    from ledgermatch.domain.month_end import Month
    from ledgermatch.domain.roles import Actor
    from ledgermatch.services import lists, month_end
    from ledgermatch.web.words import short_reason

    demo = Demo(tmp_path, minutes=60)
    vic = Actor("Vic", Role.VIEWER)
    try:
        with demo.site.database.reading() as conn:
            report = month_end.build_report(conn, vic, "Main account", Month(2026, 11))
            tabs = month_end.month_totals(conn, vic, "Main account", report)
            open_lines = lists.list_lines(conn, vic, "Main account", "unmatched").items
        moved = report.closing - report.opening
        assert tabs["matched"].money + tabs["review"].money + tabs["unmatched"].money == moved
        assert len({short_reason(i.reason)[0] for i in open_lines[:16]}) >= 4
        bills = [i.line.payer for i in open_lines if i.line.text == "monthly bill"]
        assert bills and len(bills) == len(set(bills))
        for item in open_lines:
            reason, step = short_reason(item.reason)
            assert step and len(reason) <= 40 and len(step) <= 45
            assert item.line.payer not in reason
    finally:
        demo.site.database.engine.dispose()
