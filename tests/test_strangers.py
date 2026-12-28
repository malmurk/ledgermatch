"""The third security review of 2026-12-22: one stranger cannot stop the demo for everybody.

Each test does what the review did, and expects that it no longer works.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from helpers import SETTINGS, Office, invoice, line
from sqlalchemy import create_engine
from test_attacks import INVOICE_HEAD, desk, lock_november, upload  # noqa: F401  (desk)
from test_demo import HOST, Guest, demo, workbook  # noqa: F401  (demo is a fixture)
from test_hosting import differs, outcome_of, timed
from test_web import Web, web  # noqa: F401  (web is a fixture)

from ledgermatch.demo import Demo
from ledgermatch.domain.book import Book
from ledgermatch.domain.effort import Effort
from ledgermatch.domain.errors import AlreadyDecided, ImportRefused, NotFound, ServerBusy
from ledgermatch.domain.matcher import match_lines
from ledgermatch.domain.records import BankLine, Invoice
from ledgermatch.importers.invoices import read_invoices
from ledgermatch.services import matching
from ledgermatch.settings import Settings
from ledgermatch.web import pages_files
from ledgermatch.web.site import demo_settings
from ledgermatch.web.words import plain_words

# A1: long texts from outside


def test_a_long_row_of_digits_costs_nothing() -> None:
    for row in ("1" * 60_000, "1," * 30_000, "-" * 60_000, "1.23 " * 12_000, "1-" * 30_000):
        assert timed(lambda text=row: plain_words(text))[1] < 1  # digits alone took 7 seconds
    said = "Opening 1,200.00 EUR plus -45.10 EUR makes 1,154.90 EUR on 2026-11-02."
    assert plain_words(said) == "Opening €1,200.00 plus -€45.10 makes €1,154.90 on 2 Nov 2026."


def test_a_message_does_not_repeat_a_long_text(desk: Web) -> None:  # noqa: F811
    assert len(str(NotFound("x" * 100_000))) < 600
    assert str(NotFound("There is no match 7")) == "There is no match 7"
    pat = desk.browser("Pat")
    row = f"A-1,X,2026-12-01,5.00,{'1' * 30_000}\n"
    seen, _ = upload(pat, "invoices", "i.csv", INVOICE_HEAD + row)
    assert seen.status_code == 422 and "Not a currency code" in seen.text
    assert len(seen.text) < 10_000


def test_a_form_field_has_a_limit_on_every_page(web: Web) -> None:  # noqa: F811
    vic = web.browser("Vic")
    answer, seconds = timed(lambda: vic.post("/account", {"account": "1" * 30_000}))
    assert (answer.status_code, seconds < 1) == (422, True)
    assert "holds too much text" in answer.text
    assert vic.post("/account", files={"account": (None, "1" * 30_000)}).status_code == 422
    assert vic.post("/account", {"account": "Main"}).status_code == 303
    assert web.browser().enter("Ana", "1" * 30_000).status_code == 422


# A2: one matching run


def payout(sales: int, lines: int, paid: str) -> tuple[list[Invoice], list[BankLine]]:
    invoices = [invoice(i, f"S-{i}", f"Buyer {i}", "1.00", batch="PO-55") for i in range(1, sales)]
    return invoices, [line(i, paid, f"PAY {i}", "PO-55") for i in range(1, lines + 1)]


def test_the_parts_of_an_answer_count_as_work() -> None:
    invoices, lines = payout(2_000, 45, "1900.00")
    settings = demo_settings(Settings(matching=SETTINGS)).matching
    effort = Effort(settings.max_line_steps, settings.max_run_steps)
    made, seconds = timed(lambda: match_lines(Book("EUR", invoices, [], lines, effort), settings))
    assert seconds < 10  # it was 3 seconds for each line
    assert made.automatic == [] and len(made.review) + len(made.exceptions) == 45
    assert {e.reason for e in made.exceptions.values()} == {
        "The run reached its limit before it was done with this line."
    }


def test_an_honest_payout_of_200_sales_still_matches_by_itself() -> None:
    invoices = [invoice(i, f"S-{i}", f"Buyer {i}", "50.00", batch="PO-55") for i in range(1, 201)]
    settings = demo_settings(Settings(matching=SETTINGS)).matching
    effort = Effort(settings.max_line_steps, settings.max_run_steps)
    paid = line(1, "9650.00", "PAYLANE", "PAYOUT PO-55")  # 2.9 % and 0.30 for each sale
    made = match_lines(Book("EUR", invoices, [], [paid], effort), settings)
    assert [len(p.allocations) for p in made.automatic] == [201]


def test_ten_thousand_honest_lines_stay_far_below_the_limit_of_the_demo() -> None:
    from ledgermatch.bench.generator import CURRENCY, generate

    month = generate(seed=7, size=10_000)
    invoices = [
        Invoice(n, i.number, i.customer, i.issued_on, i.amount, i.amount, i.payout_batch)
        for n, i in enumerate(month.invoices, 1)
    ]
    lines = [
        BankLine(n, x.booked_on, x.amount, x.payer, x.text)
        for n, (x, _) in enumerate(month.lines, 1)
    ]
    settings = demo_settings(Settings(matching=SETTINGS)).matching
    effort = Effort(settings.max_line_steps, settings.max_run_steps)
    made = match_lines(Book(CURRENCY, invoices, [], lines, effort), settings)
    assert effort.run_steps < settings.max_run_steps / 3
    assert not any("reached its limit" in e.reason for e in made.exceptions.values())


def test_long_words_that_begin_like_many_numbers_count_as_work() -> None:
    """Found while measuring the steps: 40 microseconds for each step instead of one."""
    invoices = [invoice(n, "A" * n + "1", f"Firm {n}", "1.00") for n in range(1, 60)]
    words = " ".join("A" * 60 + f"Z{n}" for n in range(15))
    lines = [line(n, "7.77", f"NOBODY {n}", words) for n in range(1, 400)]
    made, seconds = timed(lambda: outcome_of(invoices, lines, max_run_steps=1_000_000))
    assert len(made.exceptions) == 399 and seconds < 2.5


def test_changing_the_books_during_a_run_does_not_make_it_longer_and_longer(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    office.add_invoices(*((f"INV-{100 + n}", "Fern", "9.00") for n in range(30)))
    office.add_lines(*((3, "35.00", "FERN", "") for _ in range(5)))
    real, runs = matching.match_lines, []

    def meanwhile(*args: Any) -> Any:
        runs.append(1)
        office.add_invoices((f"INV-{900 + len(runs)}", "Moss", "1.00"))
        return real(*args)

    monkeypatch.setattr(matching, "match_lines", meanwhile)
    few = replace(SETTINGS, max_run_steps=100)
    with pytest.raises(AlreadyDecided, match="again and again"):
        matching.run_matching(office.db, office.ana, "Main", few)
    assert len(runs) <= 2  # it was 5


# A3: places in the demo


def cookies_of(guest: Guest) -> Any:
    return guest.http.cookies["books"]


def test_a_home_with_many_ipv6_networks_is_one_address(demo: Demo) -> None:  # noqa: F811
    codes = [
        Guest(demo, f"2001:db8:77:{net:x}::{host}").become("Pat").status_code
        for net in (0, 1, 2, 0xFF)
        for host in (1, 2, 3)
    ]
    assert codes == [303] * 8 + [503] * 4
    assert Guest(demo, "2001:db8:77:100::1").become("Pat").status_code == 303  # the neighbour


def full_shelf(demo: Demo, networks: dict[str, int]) -> dict[str, list[Guest]]:  # noqa: F811
    demo.shelf.most = sum(networks.values())
    made: dict[str, list[Guest]] = {}
    for address, places in networks.items():
        made[address] = [Guest(demo, address) for _ in range(places)]
        for guest in made[address]:
            assert guest.become("Pat").status_code == 303
    return made


def has_books(guest: Guest) -> bool:
    return guest.http.get("/lines").status_code == 200


def test_a_full_shelf_takes_a_place_from_the_network_with_the_most(
    demo: Demo,  # noqa: F811
) -> None:
    many, few = "192.0.2.1", "192.0.2.2"
    guests = full_shelf(demo, {few: 2, many: 4})
    assert all(has_books(g) for g in (*guests[few], *guests[many][1:], guests[many][0]))
    assert Guest(demo, "192.0.2.3").become("Ana").status_code == 303
    assert [has_books(g) for g in guests[many]] == [True, False, True, True]  # the longest idle
    assert Guest(demo, "192.0.2.4").become("Ana").status_code == 303
    # Now nobody holds more than two, and everybody was here a moment ago.
    assert Guest(demo, "192.0.2.5").become("Ana").status_code == 503
    assert all(has_books(g) for g in guests[few])


def test_open_requests_do_not_hold_a_place(demo: Demo) -> None:  # noqa: F811
    guests = full_shelf(demo, {"192.0.2.1": 3})["192.0.2.1"]
    held = [demo.shelf.take(cookies_of(guest)) for guest in guests]  # never given back
    assert Guest(demo, "192.0.2.2").become("Ana").status_code == 303
    gone = [books for books in held if books and books.token not in demo.shelf._books]
    assert len(gone) == 1
    demo.shelf.give_back(gone[0])
    assert not gone[0].path.exists()


def test_only_a_page_of_a_signed_in_person_keeps_a_place(demo: Demo) -> None:  # noqa: F811
    guest = Guest(demo)
    guest.become("Pat")
    books = demo.shelf.newest()
    books.last_used -= 700
    before = books.last_used
    for path in ("/sign-in", "/healthz", "/set-password", "/no-such-page"):
        guest.http.get(path)
    guest.http.post("/sign-in", data={"name": "Pat", "password": "x"}, headers={"Origin": HOST})
    assert books.last_used == before
    assert guest.http.get("/lines").status_code == 200
    assert books.last_used > before + 600


# A4: nothing that a stranger can use up for everybody


def test_wrong_passwords_of_others_keep_nobody_out(demo: Demo) -> None:  # noqa: F811
    demo.site.sign_ins_per_hour = 2
    strangers = [Guest(demo, f"198.51.100.{n}") for n in range(1, 25)]
    wrong = {"name": "x", "password": "x"}
    codes = [
        g.http.post("/sign-in", data=wrong, headers={"Origin": HOST}).status_code
        for g in strangers
        for _ in range(3)
    ]
    assert codes == [401, 401, 429] * 24
    assert Guest(demo, "192.0.2.9").become("Vic").status_code == 303


@pytest.mark.parametrize("what", ["new books", "upload", "read a file", "match", "report", "check"])
def test_no_count_is_shared_by_all_addresses(what: str) -> None:
    from ledgermatch.web.limits import Limits

    limits = Limits()
    for n in range(500):
        limits.count(what, f"198.51.100.{n}", 1)
    limits.count(what, "192.0.2.9", 1)


# A5, A6: files


def test_a_preview_is_read_once(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    real, read = pages_files.read_file, []

    def counted(*args: Any, **more: Any) -> Any:
        read.append(args[1])
        return real(*args, **more)

    monkeypatch.setattr(pages_files, "read_file", counted)
    pat = Guest(demo)
    pat.become("Pat")

    def send(name: str, content: str) -> str:
        sent = pat.post("/import", {"file": (name, content.encode())}, kind="invoices")
        return str(sent.headers["location"])

    good = send("good.csv", INVOICE_HEAD + "INV-1,Fern,2026-11-01,33.00,EUR,\n")
    assert [pat.http.get(good).status_code for _ in range(3)] == [200] * 3
    assert pat.post(f"{good}/confirm").status_code == 303
    bad = send("bad.csv", "nothing\n")
    seen = [pat.http.get(bad) for _ in range(3)]
    assert [x.status_code for x in seen] == [422] * 3 and seen[0].text == seen[2].text
    assert read == ["good.csv", "bad.csv"]

    # Two files in turn are read again and again, so readings are counted as well.
    demo.site.uploads_per_hour = 3
    places = (send("one.csv", "a\n"), bad)
    codes = [pat.http.get(places[n % 2]).status_code for n in range(8)]
    assert 429 in codes and len(read) <= 6


def many_styles(change: Callable[[bytes], bytes]) -> bytes:
    return workbook({"xl/styles.xml": change})


def test_a_workbook_with_too_many_formats_is_refused() -> None:
    format_ = b'<numFmt numFmtId="%d" formatCode="' + b"[" * 950 + b'"/>'
    formats = b"".join(format_ % n for n in range(200, 10_000))
    use = b'<xf numFmtId="200" fontId="0" fillId="0" borderId="0"/>' * 100_000
    for change in (
        lambda x: x.replace(b'<numFmts count="1">', b"<numFmts>" + formats),
        lambda x: x.replace(b"</cellXfs>", use + b"</cellXfs>"),  # one format, used very often
    ):
        data = many_styles(change)
        start = time.perf_counter()
        with pytest.raises(ImportRefused, match="too many formats"):
            read_invoices(data, "a.xlsx", max_rows=2_000)
        assert time.perf_counter() - start < 2


@pytest.mark.parametrize("content", [b"," * 19_900 + b"\n1,2\n", b"a,b\n" + b"," * 15_000])
def test_the_page_for_columns_has_a_limit(desk: Web, content: bytes) -> None:  # noqa: F811
    pat = desk.browser("Pat")
    form = {"kind": "statement", "profile": "new"}
    place = pat.post("/import", form, {"file": ("s.csv", content)}).headers["location"]
    for answer in (pat.get(place), pat.post(f"{place}/columns", {"date": "x"})):
        assert answer.status_code == 422 and "more than 60 columns" in answer.text
        assert len(answer.text) < 10_000


# A7, A8, and many requests at once


def test_the_hosting_guide_requires_the_time_limit_of_the_proxy() -> None:
    guide = Path(__file__).parent.parent / "docs" / "HOSTING.md"
    if not guide.exists():
        pytest.skip("scripts/prove_traps.py copies only the program and the tests")
    said = " ".join(guide.read_text(encoding="utf-8").split())
    assert "End every request after 60 seconds. This one is required" in said


def test_without_a_free_connection_the_answer_is_busy_and_not_broken(
    web: Web,  # noqa: F811
) -> None:
    ana = web.browser("Ana")
    database, usual = web.office.db, web.office.db.engine
    database.engine = create_engine(database.url, pool_size=1, max_overflow=0, pool_timeout=0.1)
    try:
        with database.engine.connect():
            answer = ana.get("/lines")
    finally:
        database.engine.dispose()
        database.engine = usual
    assert answer.status_code == 503 and "The server is busy right now" in answer.text


def test_books_that_stay_locked_are_busy_and_not_broken(office: Office) -> None:
    with office.db.writing(), pytest.raises(ServerBusy, match="Others write"):
        impatient = replace_timeout(office)
        with impatient.writing():
            pass


def replace_timeout(office: Office) -> Any:
    from sqlalchemy import event

    from ledgermatch.database import Database

    made = Database(office.db.url)
    event.listen(made.engine, "connect", lambda conn, _: conn.execute("PRAGMA busy_timeout = 50"))
    return made


def test_one_visitor_has_few_requests_at_once(demo: Demo) -> None:  # noqa: F811
    guest = Guest(demo)
    guest.become("Pat")
    taken = [demo.shelf.take(cookies_of(guest)) for _ in range(10)]
    refused = guest.http.get("/lines")
    assert refused.status_code == 429 and "Too many pages at once" in refused.text
    assert refused.headers["X-Frame-Options"] == "DENY"
    assert Guest(demo, "192.0.2.2").become("Pat").status_code == 303
    for books in taken:
        assert books is not None
        demo.shelf.give_back(books)
    with ThreadPoolExecutor(6) as pool:  # as many as a browser opens
        assert {a.status_code for a in pool.map(guest.http.get, ["/lines"] * 12)} == {200}


# A9: changes past the program


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE bank_lines SET match_id = 2 WHERE match_id = 1",
        "UPDATE bank_lines SET match_id = 3 WHERE match_id IS NULL",
        "UPDATE bank_lines SET match_id = NULL WHERE match_id = 1",
        "UPDATE matches SET rule = 'by_hand' WHERE id = 1",
    ],
)
def test_a_line_given_to_another_match_is_noticed(office: Office, change: str) -> None:
    office.add_invoices(
        ("INV-1001", "Fern", "35.00"), ("INV-1002", "Moss", "35.00"), ("INV-1003", "Oak", "9.00")
    )
    office.add_lines(
        (3, "35.00", "FERN", "INV-1001"), (4, "35.00", "MOSS", "INV-1002"), (5, "8.00", "OAK", "INV-1003")
    )  # fmt: skip
    office.match()
    assert office.posted_ids() == [2, 3] or office.posted_ids() == [1, 2]
    first, second = office.posted_ids()
    other = ({1, 2, 3} - {first, second}).pop()
    assert differs(office) == []
    # The numbers in the change stand for: first posted, second posted, the one that waits.
    change = change.translate(str.maketrans({"1": str(first), "2": str(second), "3": str(other)}))
    with office.db.writing() as conn:
        assert conn.exec_driver_sql(change).rowcount == 1
    assert differs(office) != []


def test_a_changed_reason_of_a_reopening_is_noticed(desk: Web) -> None:  # noqa: F811
    assert lock_november(desk).status_code == 303
    asked = desk.browser("Ana").post("/month/2026-11/reopen", {"reason": "A late file"})
    assert asked.status_code == 303 and differs(desk.office) == []
    with desk.office.db.writing() as conn:
        conn.exec_driver_sql("UPDATE period_locks SET reason = 'Something else'")
    assert differs(desk.office) == ["The month locks differ from what the audit trail says"]
