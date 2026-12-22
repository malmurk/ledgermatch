"""The second security review of 2026-12-22, the parts a stranger meets: files, limits, the demo."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from helpers import Office, eur
from test_attacks import INVOICE_HEAD, PROFILE, desk, upload  # noqa: F401  (desk)
from test_web import HOST, PASSWORD, Browser, Web, web  # noqa: F401  (web is a fixture)

from ledgermatch.cli import main
from ledgermatch.demo import PEOPLE, Demo
from ledgermatch.domain.errors import ImportRefused
from ledgermatch.domain.month_end import Month, MonthEndReport, ReportItem
from ledgermatch.exports.pdf import report_to_pdf
from ledgermatch.importers.camt053 import read_camt053
from ledgermatch.importers.invoices import read_invoices
from ledgermatch.services import sign_in
from ledgermatch.web.app import create_app

ROOT = Path(__file__).parent.parent


# N1, N6, N12: files


def workbook(change: dict[str, Any] | None = None, rows: int = 1) -> bytes:
    """A small invoice list. `change` maps a file inside to a function on its text."""
    book, output = openpyxl.Workbook(), io.BytesIO()
    book.active.append(["number", "customer", "issued_on", "amount", "currency"])
    for n in range(rows):
        book.active.append([f"X-{n + 1}", "Fern Books", "2026-11-03", 12.5, "EUR"])
    book.active["D2"].number_format = "0.000"
    book.save(output)
    if not change:
        return output.getvalue()
    result = io.BytesIO()
    with zipfile.ZipFile(output) as old, zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as new:
        for name in old.namelist():
            text = old.read(name)
            new.writestr(name, change[name](text) if name in change else text)
    return result.getvalue()


LONG_FORMAT = {"xl/styles.xml": lambda x: x.replace(b"0.000", b"[" * 250_000)}
DAMAGED = {
    "cut": {"xl/worksheets/sheet1.xml": lambda x: x[: len(x) // 2]},
    "no row number": {"xl/worksheets/sheet1.xml": lambda x: x.replace(b'r="2"', b'r="two"')},
    "no number": {"xl/worksheets/sheet1.xml": lambda x: x.replace(b"<v>12.5</v>", b"<v>x</v>")},
    "not XML": {"xl/workbook.xml": lambda x: b"no"},
    "no sheets": {"xl/workbook.xml": lambda x: b"<workbook/>"},
}


def test_a_monster_number_format_is_refused_at_once() -> None:
    start = time.perf_counter()
    with pytest.raises(ImportRefused):
        read_invoices(workbook(LONG_FORMAT), "a.xlsx", max_rows=2_000)
    assert time.perf_counter() - start < 2  # it was 37 seconds


@pytest.mark.parametrize("damage", DAMAGED)
def test_a_damaged_workbook_gets_a_message(desk: Web, damage: str) -> None:  # noqa: F811
    seen, sent = upload(desk.browser("Pat"), "invoices", "a.xlsx", workbook(DAMAGED[damage]))
    assert (seen.status_code, sent.status_code) == (422, 422)
    assert "This file cannot be imported" in seen.text


def test_every_kind_of_file_still_arrives_the_same(web: Web) -> None:  # noqa: F811
    from ledgermatch.importers.csv_statement import read_csv_statement
    from ledgermatch.importers.reader import Limits, read_file

    limits, samples = Limits(max_rows=100, seconds=60, memory_mb=500), ROOT / "samples"
    data = workbook(rows=3)
    listed = read_invoices(data, "a.xlsx", max_rows=100)
    assert len(listed) == 3
    assert list(read_file("invoices", "a.xlsx", data, limits).invoices) == listed
    data = (samples / "statement.xml").read_bytes()
    here = read_camt053(data, max_rows=100)
    assert list(read_file("statement", "s.xml", data, limits).statements) == here
    data = b"Date,Name,Text,Amount,Balance\n2026-12-01,\xc3\x84rger,x,1.10,11.10\n"
    from dataclasses import asdict

    [made] = read_file(
        "statement", "s.csv", data, limits, profile=asdict(PROFILE), currency="EUR"
    ).statements
    assert made == read_csv_statement(data, PROFILE, "EUR", max_rows=100)


def test_a_file_that_takes_too_long_or_too_much_is_stopped() -> None:
    from ledgermatch.importers.reader import Limits, read_file

    big = workbook(rows=20_000)
    with pytest.raises(ImportRefused, match="more than 1 seconds|too much time or memory"):
        read_file("invoices", "a.xlsx", big, Limits(max_rows=50_000, seconds=1, memory_mb=500))
    padding = "<Ntry><x/></Ntry>" * 200_000
    xml = f"<Document><BkToCstmrStmt><Stmt>{padding}</Stmt></BkToCstmrStmt></Document>".encode()
    with pytest.raises(ImportRefused, match="too much time or memory"):
        read_file("statement", "a.xml", xml, Limits(max_rows=10**6, seconds=60, memory_mb=70))


def test_thousands_of_empty_statements_are_refused() -> None:
    data = b"<Document><BkToCstmrStmt>" + b"<Stmt/>" * 6_500 + b"</BkToCstmrStmt></Document>"
    with pytest.raises(ImportRefused, match="more than 50 statements"):
        read_camt053(data, max_rows=2_000)


def test_a_first_statement_from_years_ago_is_questioned(desk: Web) -> None:  # noqa: F811
    pat = desk.browser("Pat")
    pat.post("/import/account", {"name": "Old", "number": "O1", "currency": "EUR"})
    row = "Date,Name,Text,Amount,Balance\n2006-11-03,X,Y,1.00,2.00\n"
    seen, _ = upload(pat, "statement", "s.csv", row)
    assert "Is the year right?" in seen.text
    seen, _ = upload(pat, "statement", "s.csv", row.replace("2006-11-03", "2026-12-03"))
    assert "Is the year right?" not in seen.text


# N4, N7: what counts as one address


def test_a_whole_ipv6_network_counts_as_one_address() -> None:
    from ledgermatch.web.limits import network_of

    assert network_of("2001:db8:1:2::77") == network_of("2001:db8:1:2:ffff::1")
    assert network_of("2001:db8:1:2::77") == network_of("2001:db8:1:ff::77")  # one home, one /56
    assert network_of("2001:db8:1:2::77") != network_of("2001:db8:1:102::77")
    assert network_of("::ffff:192.0.2.7") == network_of("192.0.2.7") == "192.0.2.7"
    assert network_of("192.0.2.7") != network_of("192.0.2.8")
    assert network_of("not an address") == "not an address"


def test_sign_ins_from_one_ipv6_network_share_the_limit(web: Web) -> None:  # noqa: F811
    codes = []
    for n in range(40):
        browser = Browser(web.app)
        browser.http = TestClient(
            web.app, base_url=HOST, follow_redirects=False, client=(f"2001:db8:1:2::{n + 1:x}", 1)
        )
        codes.append(browser.enter(f"Somebody {n}", "wrong").status_code)
    assert codes[0] == 401 and codes[-1] == 429


def test_password_checks_at_once_are_few(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each takes 16 MB, so sixty at once took nearly a gigabyte."""
    import hashlib

    now, most, lock, real = [0], [0], threading.Lock(), hashlib.scrypt

    def counted(*args: Any, **options: Any) -> bytes:
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        try:
            time.sleep(0.02)
            return real(*args, **options)
        finally:
            with lock:
                now[0] -= 1

    stored = sign_in.hash_password(PASSWORD)
    monkeypatch.setattr(hashlib, "scrypt", counted)
    with ThreadPoolExecutor(20) as pool:
        fits = list(pool.map(lambda _: sign_in.is_password(PASSWORD, stored), range(40)))
    assert all(fits) and most[0] <= 3


def test_every_address_has_a_limit_of_its_own() -> None:
    from ledgermatch.domain.errors import TooManyAttempts
    from ledgermatch.web.limits import Limits

    limits = Limits(seconds=0.3)
    limits.count("upload", "a", 2)
    limits.count("upload", "a", 2)
    with pytest.raises(TooManyAttempts):
        limits.count("upload", "a", 2)
    for other in "bcdefgh":  # what one address used up keeps nobody else out
        limits.count("upload", other, 2)
    limits.count("report", "a", 2)
    time.sleep(0.35)
    limits.count("upload", "a", 2)


def test_visitors_take_turns_with_heavy_work() -> None:
    from ledgermatch.web.limits import Turns

    turns, order, first = Turns(1, 10), [], threading.Event()

    def work(who: str) -> None:
        with turns.turn(who):
            order.append(who)
            first.wait(5)

    threads = []
    for who in ("greedy", "greedy", "greedy", "greedy", "late"):
        threads.append(threading.Thread(target=work, args=(who,)))
        threads[-1].start()
        time.sleep(0.05)
    first.set()
    for thread in threads:
        thread.join(10)
    assert len(order) == 5
    assert order.index("late") <= 2  # the fifth to come is not the fifth to be served


def test_a_report_has_a_limit_for_each_address(web: Web) -> None:  # noqa: F811
    web.site.reports_per_hour = 2
    ana = web.browser("Ana")
    codes = [ana.get("/month/2026-11/report.pdf").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_the_pdf_holds_some_hundred_rows_and_says_where_the_rest_is() -> None:
    from ledgermatch.domain.money import Money

    zero = Money.zero("EUR")
    items = tuple(ReportItem(date(2026, 11, 3), eur("1.00"), f"P{n}", "", "") for n in range(2_500))
    fields = {name: zero for name in MonthEndReport.__dataclass_fields__}
    fields |= {
        "account_name": "Main", "month": Month(2026, 11), "locked": False,
        "stated_closing": None, "movements": {}, "unmatched_items": items, "difference_items": (),
    }  # fmt: skip
    start = time.perf_counter()
    made = report_to_pdf(MonthEndReport(**fields))
    assert time.perf_counter() - start < 8 and made.count(b"/Type /Page\n") < 20


@pytest.mark.parametrize("option", [[], ["--proxy", "10.0.0.7"]])
def test_a_start_without_the_proxy_setting_warns(
    office: Office, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    option: list[str],
) -> None:  # fmt: skip
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **options: None)
    assert main(["--database", office.db.url, "serve", *option]) == 0
    assert ("--proxy is not set" in capsys.readouterr().err) is (option == [])


def test_a_proxy_setting_for_everybody_is_refused(
    office: Office, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **options: None)
    assert main(["--database", office.db.url, "serve", "--proxy", "*"]) == 1
    assert "believe everybody" in capsys.readouterr().err


# N3: books of one's own


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[Demo]:
    made = Demo(tmp_path, minutes=60)
    yield made
    made.site.database.engine.dispose()
    if hasattr(made, "close"):
        made.close()


class Guest:
    """A browser in the demo, at an address of its own. It changes person without losing cookies."""

    def __init__(self, demo: Demo, address: str = "192.0.2.1") -> None:
        self.app = create_app(demo.site)
        self.http = TestClient(self.app, base_url=HOST, follow_redirects=False, client=(address, 1))

    def become(self, name: str) -> Any:
        person = next(p for p in PEOPLE if p.name == name)
        data = {"name": name, "password": person.password}
        return self.http.post("/sign-in", data=data, headers={"Origin": HOST})

    def post(self, path: str, files: Any = None, **data: Any) -> Any:
        page = self.http.get("/people").text
        secret = page.split('name="form_token" value="')[1].split('"')[0]
        form = {"form_token": secret, **data}
        return self.http.post(path, data=form, files=files, headers={"Origin": HOST})


def test_nobody_sees_what_another_visitor_writes(demo: Demo) -> None:
    one, two = Guest(demo), Guest(demo, "192.0.2.2")
    one.become("Pat")
    two.become("Pat")
    one.post("/import/account", name="RUDE WORDS", number="1", currency="EUR")
    assert "RUDE WORDS" in one.http.get("/import").text
    assert "RUDE WORDS" not in two.http.get("/import").text
    assert "RUDE WORDS" not in two.http.get("/history").text

    row = "INV-1,RUDE WORDS,2026-11-01,33.00,EUR,\n"
    kept = one.post(
        "/import", {"file": ("a.csv", (INVOICE_HEAD + row).encode())}, kind="invoices"
    ).headers["location"]
    assert one.http.get(kept).status_code == 200
    assert two.http.get(kept).status_code == 404


def test_the_sample_files_work_for_every_visitor(demo: Demo) -> None:
    for address in ("192.0.2.1", "192.0.2.2"):
        pat = Guest(demo, address)
        pat.become("Pat")
        for name, kind in (
            ("invoices-december.csv", "invoices"),
            ("statement-december.csv", "statement"),
        ):
            file = pat.http.get(f"/samples/{name}").content
            kept = pat.post(
                "/import", {"file": (name, file)}, kind=kind, profile="Demo bank"
            ).headers["location"]
            assert pat.http.get(kept).status_code == 200
            assert pat.post(f"{kept}/confirm").status_code == 303


def test_one_visitor_plays_all_the_people_in_the_same_books(demo: Demo) -> None:
    guest = Guest(demo)
    guest.become("Pat")
    guest.post("/import/account", name="Mine", number="1", currency="EUR")
    assert guest.post("/sign-out").status_code == 303
    assert guest.http.get("/lines").status_code == 303
    for name in ("Ana", "Kim", "Vic"):
        assert guest.become(name).status_code == 303
        assert "Mine" in guest.http.get("/import").text


def test_the_cookie_of_the_books_is_protected(tmp_path: Path) -> None:
    safe = Demo(tmp_path, minutes=60, secure=True)
    try:
        sent = Guest(safe).become("Ana").headers.get_list("set-cookie")
        [books] = [cookie for cookie in sent if "books" in cookie]
        assert books.startswith("__Host-books=")
        assert all(word in books for word in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"))
    finally:
        safe.close()


def test_books_nobody_uses_go_and_the_visitor_is_told(demo: Demo) -> None:
    guest = Guest(demo)
    guest.become("Pat")
    guest.post("/import/account", name="Mine", number="1", currency="EUR")
    path = demo.shelf.newest().path
    assert path.exists()
    demo.shelf.newest().last_used -= 3_601
    answer = guest.http.get("/lines")
    assert answer.headers["location"] == "/sign-in?gone=1"
    assert "Your demo books are gone" in guest.http.get("/sign-in?gone=1").text
    assert not path.exists() and len(demo.shelf) == 0
    guest.become("Pat")
    assert "Mine" not in guest.http.get("/import").text


def test_a_full_demo_says_so_and_recovers_by_itself(demo: Demo) -> None:
    demo.shelf.most = 2
    first, second, third = (Guest(demo, f"192.0.2.{n}") for n in (1, 2, 3))
    assert first.become("Ana").status_code == second.become("Ana").status_code == 303
    refused = third.become("Ana")
    assert refused.status_code == 503 and "The demo is full" in refused.text
    assert first.http.get("/lines").status_code == 200  # nobody is thrown out for it
    with demo.shelf._lock:
        demo.shelf._books[first.http.cookies["books"]].last_used -= 601
    assert third.become("Ana").status_code == 303
    assert second.http.get("/lines").status_code == 200
    assert first.http.get("/lines").headers["location"] == "/sign-in?gone=1"


def test_one_address_cannot_take_all_places(demo: Demo) -> None:
    codes = [Guest(demo, f"2001:db8::{n + 1:x}").become("Ana").status_code for n in range(10)]
    assert codes == [303] * 8 + [503] * 2
    assert Guest(demo, "192.0.2.9").become("Ana").status_code == 303


def test_pages_and_wrong_passwords_start_no_books(demo: Demo) -> None:
    guest = Guest(demo)
    for path in ("/", "/sign-in", "/healthz", "/set-password", "/lines"):
        guest.http.get(path)
    data = {"name": "Ana", "password": "wrong"}
    answer = guest.http.post("/sign-in", data=data, headers={"Origin": HOST})
    assert answer.status_code == 401 and len(demo.shelf) == 0


def test_the_disk_does_not_fill_up(demo: Demo) -> None:
    kim = Guest(demo)
    kim.become("Kim")
    codes = [kim.post("/people", name=f"P{n}", role="preparer").status_code for n in range(10)]
    assert codes == [200] * 7 + [422] * 3
    kim.become("Pat")
    big = INVOICE_HEAD.encode() + b"\n" * 1_900_000
    for _ in range(5):
        kim.post("/import", {"file": ("a.csv", big)}, kind="invoices")
    with demo.shelf.newest().database.reading() as conn:
        held = conn.exec_driver_sql("SELECT sum(length(content)) FROM uploads").scalar_one()
        assert 0 < held <= 6_000_000
        assert conn.exec_driver_sql("PRAGMA max_page_count").scalar_one() * 4096 <= 20_000_000


def test_full_books_get_a_message(demo: Demo) -> None:
    pat = Guest(demo)
    pat.become("Pat")
    with demo.shelf.newest().database.engine.connect() as conn:
        pages = conn.exec_driver_sql("PRAGMA page_count").scalar_one()
        conn.exec_driver_sql(f"PRAGMA max_page_count = {pages + 5}")
    big = INVOICE_HEAD.encode() + b"\n" * 1_900_000
    answer = pat.post("/import", {"file": ("a.csv", big)}, kind="invoices")
    assert answer.status_code in (303, 422)  # another connection of the pool may still have room
    assert "Something broke" not in answer.text


def test_two_runs_in_the_same_books_wait_for_each_other(demo: Demo) -> None:
    ana = Guest(demo)
    ana.become("Ana")
    with ThreadPoolExecutor(6) as pool:
        codes = [
            job.result().status_code for job in [pool.submit(ana.post, "/match") for _ in range(6)]
        ]
    assert set(codes) <= {303, 429} and 303 in codes
    assert "All in order." in ana.http.get("/history?check=1").text


# N11: what a killed demo leaves behind


def start_demo(temp: Path, port: int) -> subprocess.Popen[bytes]:
    names = {"TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    command = [sys.executable, "-m", "ledgermatch", "demo", "--port", str(port)]
    process = subprocess.Popen(command, env={**os.environ, **names}, cwd=ROOT)
    for _ in range(600):
        if list(temp.glob("ledgermatch-*/template.db")) and answers(port):
            return process
        assert process.poll() is None, "the demo did not start"
        time.sleep(0.1)
    process.kill()
    raise AssertionError("the demo did not start in a minute")


def answers(port: int) -> bool:
    import httpx

    try:
        return httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def kill_hard(process: subprocess.Popen[bytes]) -> None:
    """Our own process and what it started: on Windows the program runs below a launcher."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=False)
    process.kill()
    process.wait(20)


def test_a_new_start_removes_what_a_killed_demo_left(tmp_path: Path) -> None:
    others = tmp_path / "ledgermatch-something-else"  # nothing says that this was a demo
    others.mkdir()
    first = start_demo(tmp_path, 4361)
    [folder] = [p.parent for p in tmp_path.glob("ledgermatch-*/template.db")]
    second = start_demo_next_to(first, tmp_path)
    try:
        assert folder.exists()  # it is in use
        kill_hard(first)
        assert folder.exists()
    finally:
        kill_hard(second)
    third = start_demo(tmp_path, 4363)
    try:
        assert not folder.exists()
        assert len(list(tmp_path.glob("ledgermatch-*/template.db"))) == 1
        assert others.exists()
    finally:
        kill_hard(third)


def start_demo_next_to(first: subprocess.Popen[bytes], temp: Path) -> subprocess.Popen[bytes]:
    try:
        return start_demo(temp, 4362)
    except BaseException:
        kill_hard(first)
        raise


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no signal to stop a program")
def test_a_stop_by_the_host_leaves_nothing_behind(tmp_path: Path) -> None:
    process = start_demo(tmp_path, 4364)
    process.terminate()
    process.wait(30)
    assert list(tmp_path.glob("ledgermatch-*")) == []
