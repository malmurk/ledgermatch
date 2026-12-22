"""The demo: made-up people, invoices and bank lines, and a copy of them for every visitor.

All names are invented. Most lines come from the benchmark generator with another seed. The
hand-written ones show the cases a visitor should meet first.
"""

from __future__ import annotations

import contextlib
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import IO

from sqlalchemy import Connection

from ledgermatch.bench.generator import CURRENCY, PROCESSOR, generate
from ledgermatch.database import Database
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.month_end import Month
from ledgermatch.domain.records import MatchSettings
from ledgermatch.domain.roles import Actor, Role
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.importers.csv_statement import ColumnProfile
from ledgermatch.importers.invoices import NewInvoice
from ledgermatch.services import imports, matching, month_end, review, sign_in, users
from ledgermatch.settings import Settings
from ledgermatch.web.shelf import Shelf
from ledgermatch.web.site import DemoPerson, Site, demo_settings

PEOPLE = (
    DemoPerson("Ana", "approver", "ana-demo-2026"),
    DemoPerson("Bo", "approver", "bob-demo-2026"),
    DemoPerson("Pat", "preparer", "pat-demo-2026"),
    DemoPerson("Vic", "viewer", "vic-demo-2026"),
    DemoPerson("Kim", "administrator", "kim-demo-2026"),
)
MAIN, SHOP = "Main account", "Shop account"
_SHOP_NUMBER = "DE00 9000 0000 0000 0002 00"
_LINES = 380


def eur(amount: str) -> Money:
    return Money.of(amount, CURRENCY)


def _invoice(number: int, customer: str, issued: date, amount: str) -> NewInvoice:
    return NewInvoice(f"INV-{number}", customer, issued, eur(amount))


def _statement(first: date, last: date, opening: Money, lines: list[StatementLine]) -> Statement:
    closing = opening + total((line.amount for line in lines), CURRENCY)
    return Statement("", first, last, opening, closing, tuple(lines))


_SCHOOL = "Northgate School Trust"
_SCHOOL_AMOUNTS = (
    "118.40", "96.15", "240.00", "61.75", "187.20", "75.05",
    "132.60", "88.90", "154.35", "203.10", "49.95", "167.45",
)  # fmt: skip
_LONG_TEXT = (
    "PAYMENT ON BEHALF OF THE MERIDIAN HARBOUR FESTIVAL ASSOCIATION AND ITS SUPPORTING MEMBERS, "
    "FIRST INSTALMENT AS AGREED BY TELEPHONE WITH YOUR OFFICE, STAGE LIGHTING AND CABLE HIRE FOR "
    "THE AUTUMN PROGRAMME, INVOICE INV-204301, REMAINDER FOLLOWS AFTER THE COMMITTEE HAS MET ON "
    "THE LAST THURSDAY OF THE MONTH, PLEASE SEND THE RECEIPT TO THE TREASURER AND NOT TO THE VENUE"
)


def _hand_written_invoices() -> list[NewInvoice]:
    hartwell = (
        ("204101", 2, "1860.00"), ("204104", 9, "2214.90"), ("204112", 21, "797.50"),
        ("204118", 24, "1120.00"), ("204123", 26, "640.25"), ("204126", 28, "2980.00"),
    )  # fmt: skip
    made = [
        _invoice(int(number), "Hartwell Millwork", date(2026, 9, day), amount)
        for number, day, amount in hartwell
    ]
    made += [
        _invoice(204201 + n, _SCHOOL, date(2026, 10, n + 1), amount)
        for n, amount in enumerate(_SCHOOL_AMOUNTS)
    ]
    made += [
        _invoice(204301, "Meridian Harbour Festival Association", date(2026, 10, 6), "3400.00"),
        _invoice(204310, "Cedar Park Schools", date(2026, 10, 8), "4120.50"),
        _invoice(204311, "Cedar Park Schools", date(2026, 10, 9), "2220.00"),
        _invoice(204320, "Tamar Glass", date(2026, 10, 12), "1980.00"),
        _invoice(203001, "Juno Interiors", date(2026, 9, 3), "1500.00"),
        _invoice(203002, "Brightwater Marina", date(2026, 9, 7), "1185.00"),
        _invoice(203003, "Oriel Lighting", date(2026, 9, 11), "2053.60"),
    ]
    return made


def _october() -> list[StatementLine]:
    return [
        StatementLine(date(2026, 10, 6), eur("1500.00"), "JUNO INTERIORS", "INV-203001"),
        StatementLine(date(2026, 10, 14), eur("1184.97"), "BRIGHTWATER MARINA", "INV-203002"),
        StatementLine(date(2026, 10, 27), eur("2053.60"), "ORIEL LIGHTING", "INV-203003"),
    ]


def _november(generated: list[StatementLine]) -> list[StatementLine]:
    school = total((eur(a) for a in _SCHOOL_AMOUNTS), CURRENCY)
    named = " ".join(str(204201 + n) for n in range(11))
    first = date(2026, 11, 2)
    top = [
        StatementLine(
            first, eur("4872.40"), "HARTWELL MILLWORK", "SEPA CREDIT INV 204101 204104 AND BAL"
        ),
        StatementLine(first, school, _SCHOOL.upper(), f"INVOICES {named} AND THE LATEST ONE"),
        StatementLine(first, eur("1700.00"), "MERIDIAN HARBOUR FESTIVAL ASSOCIATION", _LONG_TEXT),
        StatementLine(first, eur("6340.50"), "CEDAR PARK SCHOOLS", ""),
    ]
    rest = [x for x in _one_bill_a_month(generated) if x.booked_on > first]
    return top + rest + _left_open()


def _one_bill_a_month(generated: list[StatementLine]) -> list[StatementLine]:
    """The generator draws bills at random. A real rent is paid once a month."""
    seen: set[str] = set()
    kept = []
    for line in generated:
        if line.text == "monthly bill":
            if line.payer in seen:
                continue
            seen.add(line.payer)
        kept.append(line)
    return kept


def _left_open() -> list[StatementLine]:
    """The last days of November: lines without an answer, each for another reason."""
    lines = (
        (28, "640.00", "BRIGHTWATER MARINA", "season 2027, first part"),
        (29, "-212.40", "CORNER STATIONERY", "card payment"),
        (29, "1310.00", "ORIEL LIGHTING", "INV-209417"),
        (30, "75.00", "T ASHGROVE", "thank you"),
        (30, "2300.00", "TAMAR GLASS", "INV-204320"),
    )
    return [StatementLine(date(2026, 11, d), eur(a), who, text) for d, a, who, text in lines]


def _december() -> tuple[list[NewInvoice], list[StatementLine]]:
    """The files a visitor can download and import: some lines match, some need a person."""
    customers = (
        "Alder Print", "Bramble Toys", "Cobalt Cycles", "Dove Ceramics", "Elm Photo",
        "Finch Joinery", "Gale Outdoor", "Holly Tailors", "Isle Wines", "Kestrel Optics",
    )  # fmt: skip
    amounts = (
        "210.00", "89.90", "1249.00", "318.40", "74.25", "2650.00", "455.10", "132.00", "96.30", "780.00",
    )  # fmt: skip
    new = [
        _invoice(205001 + n, name, date(2026, 11, 20 + n), amount)
        for n, (name, amount) in enumerate(zip(customers, amounts, strict=True))
    ]

    def paid(n: int, day: int, amount: str = "", text: str | None = None) -> StatementLine:
        i = new[n]
        words = i.number if text is None else text
        return StatementLine(
            date(2026, 12, day), eur(amount) if amount else i.amount, i.customer.upper(), words
        )

    lines = [
        paid(0, 2), paid(1, 3), paid(2, 4, text="payment inv 205003 thank you"), paid(3, 4, text=""),
        paid(4, 7, "74.22"), paid(5, 8, "1300.00"), paid(6, 9, text="INV-205070"), paid(7, 10),
        paid(7, 15), paid(8, 16),
        StatementLine(date(2026, 12, 17), eur("60.00"), "R Quillfeather", "deposit"),
        StatementLine(date(2026, 12, 18), eur("-35.00"), "Bank charges", "monthly fee"),
    ]  # fmt: skip
    return new, lines


def build(database: Database, settings: Settings) -> dict[str, bytes]:
    """Fill an empty database through the same operations a person uses. Returns the samples."""
    month = generate(seed=11, size=_LINES)
    new = [*_hand_written_invoices(), *month.invoices]
    generated = [line for line, _ in month.lines]
    with database.writing() as conn:
        kim = users.add_first_administrator(conn, "Kim")
        ana = users.add_user(conn, kim, "Ana", Role.APPROVER)
        bo = users.add_user(conn, kim, "Bo", Role.APPROVER)
        pat = users.add_user(conn, kim, "Pat", Role.PREPARER)
        users.add_user(conn, kim, "Vic", Role.VIEWER)
        for person in PEOPLE:
            actor = Actor(person.name, Role(person.role))
            sign_in.set_password(conn, actor, person.password)
        imports.add_bank_account(conn, ana, MAIN, "DE00 9000 0000 0000 0001 00", CURRENCY)
        imports.add_bank_account(conn, ana, SHOP, _SHOP_NUMBER, CURRENCY)
        profile = ColumnProfile("Date", "Name", "Text", amount="Amount", balance="Balance")
        imports.save_profile(conn, pat, "Demo bank", profile)
        imports.import_invoices(conn, pat, new, "invoices-autumn.csv")

        october = _statement(date(2026, 10, 1), date(2026, 10, 31), eur("48200.00"), _october())
        imports.import_statement(conn, pat, MAIN, october, "statement-2026-10.csv")
        shop_line = StatementLine(
            date(2026, 10, 20), eur("-18.00"), "Bank charges", "card terminal"
        )
        shop = _statement(date(2026, 10, 1), date(2026, 10, 31), eur("2400.00"), [shop_line])
        imports.import_statement(conn, pat, SHOP, shop, "shop-2026-10.csv")
    for name in (MAIN, SHOP):
        matching.run_matching(database, ana, name, settings.matching)
    with database.writing() as conn:
        month_end.lock_month(conn, ana, Month(2026, 10))

        lines = _november(generated)
        november = _statement(date(2026, 11, 1), date(2026, 11, 30), october.closing, lines)
        imports.import_statement(conn, pat, MAIN, november, "statement-2026-11.csv")
    matching.run_matching(database, ana, MAIN, settings.matching)
    with database.writing() as conn:
        _decide_a_little(conn, ana, bo, pat)
    return _samples(november.closing, shop.closing)


def _decide_a_little(conn: Connection, ana: Actor, bo: Actor, pat: Actor) -> None:
    """A few decisions by people, so that the queue and the history look lived in."""
    queue = review.list_queue(conn, pat, MAIN, limit=200)
    cedar = next(m for m in queue if m.lines[0].payer == "CEDAR PARK SCHOOLS")
    review.put_forward(conn, pat, cedar.id)
    by_rule = {m.rule: m for m in reversed(queue) if len(m.lines) == 1}
    typos = [m for m in queue if m.rule == "reference_with_typo"]
    small = [m for m in typos if m.lines[0].amount < eur("1000.00")]
    for match in small[:3]:
        review.approve(conn, bo, match.id)
    if small:
        review.undo(conn, bo, small[0].id, "The customer meant another invoice")
    if "duplicate_payment" in by_rule:
        review.reject(conn, ana, by_rule["duplicate_payment"].id, "The customer wants it back")
    if "small_difference" in by_rule:
        review.put_forward(conn, pat, by_rule["small_difference"].id)


def _samples(main_closing: Money, shop_closing: Money) -> dict[str, bytes]:
    """December files that continue the books of the demo."""
    new, lines = _december()
    rows = ["number,customer,issued_on,amount,currency,payout_batch"]
    rows += [f"{i.number},{i.customer},{i.issued_on},{i.amount.amount},{CURRENCY}," for i in new]
    balance, statement = main_closing, ["Date,Name,Text,Amount,Balance"]
    for x in lines:
        balance = balance + x.amount
        cells = (x.booked_on, x.payer, x.text, x.amount.amount, balance.amount)
        statement.append(",".join(str(cell) for cell in cells))
    return {
        "invoices-december.csv": "\n".join(rows).encode(),
        "statement-december.csv": "\n".join(statement).encode(),
        "shop-november.xml": _camt053(shop_closing).encode(),
    }


def _camt053(opening: Money) -> str:
    """A small camt.053 statement for the shop account."""
    entries = (("2026-11-05", "185.00", "CRDT", "MOSS OUTDOOR", "till 5 Nov"),
               ("2026-11-19", "92.50", "CRDT", "WALK-IN SALE", "till 19 Nov"),
               ("2026-11-28", "18.00", "DBIT", "Bank charges", "card terminal"))  # fmt: skip
    closing = opening + eur("259.50")

    def balance(code: str, amount: Money, on: str) -> str:
        return (
            f"<Bal><Tp><CdOrPrtry><Cd>{code}</Cd></CdOrPrtry></Tp>"
            f'<Amt Ccy="{CURRENCY}">{amount.amount}</Amt><CdtDbtInd>CRDT</CdtDbtInd>'
            f"<Dt><Dt>{on}</Dt></Dt></Bal>"
        )

    booked = "".join(
        f'<Ntry><Amt Ccy="{CURRENCY}">{amount}</Amt><CdtDbtInd>{sign}</CdtDbtInd><Sts>BOOK</Sts>'
        f"<BookgDt><Dt>{on}</Dt></BookgDt><AcctSvcrRef>S-{n}</AcctSvcrRef><NtryDtls><TxDtls>"
        f"<RltdPties><{who}><Nm>{name}</Nm></{who}></RltdPties>"
        f"<RmtInf><Ustrd>{text}</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>"
        for n, (on, amount, sign, name, text) in enumerate(entries, start=1)
        for who in ("Dbtr" if sign == "CRDT" else "Cdtr",)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt>'
        "<GrpHdr><MsgId>DEMO-1</MsgId><CreDtTm>2026-11-30T20:00:00</CreDtTm></GrpHdr><Stmt>"
        "<Id>2026-11</Id><CreDtTm>2026-11-30T20:00:00</CreDtTm><FrToDt>"
        "<FrDtTm>2026-11-01T00:00:00</FrDtTm><ToDtTm>2026-11-30T23:59:59</ToDtTm></FrToDt>"
        f"<Acct><Id><IBAN>{_SHOP_NUMBER.replace(' ', '')}</IBAN></Id><Ccy>{CURRENCY}</Ccy></Acct>"
        f"{balance('OPBD', opening, '2026-11-01')}{balance('CLBD', closing, '2026-11-30')}"
        f"{booked}</Stmt></BkToCstmrStmt></Document>\n"
    )


class Demo:
    """Builds the demo once. Every visitor then gets a copy, see web/shelf.py."""

    def __init__(self, folder: Path, minutes: int, *, secure: bool = False) -> None:
        template = folder / "template.db"
        matching_settings = MatchSettings(fee_schedules=(PROCESSOR,))
        settings = demo_settings(Settings(matching=matching_settings))
        pattern = Database(f"sqlite:///{template}")
        pattern.upgrade()
        samples = build(pattern, settings)
        with pattern.engine.connect() as conn:  # put everything into the one file
            conn.exec_driver_sql("COMMIT")
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.exec_driver_sql("BEGIN")
        pattern.engine.dispose()
        self.shelf = Shelf(template, folder, minutes)
        self.site = Site(
            pattern, settings, secure=secure, demo_people=PEOPLE, demo_minutes=minutes,
            samples=samples, shelf=self.shelf, uploads_per_hour=30, runs_per_hour=60,
            reports_per_hour=40, sign_ins_per_hour=60, most_people=12,
            most_waiting_bytes=6_000_000,
        )  # fmt: skip

    def start_over(self) -> None:
        """Take all copies away, so that everybody begins with fresh books."""
        self.shelf.start_over()

    def keep_fresh(self, stop: threading.Event) -> None:
        """Runs in its own thread until `stop` is set."""
        while not stop.wait(min(60, self.site.demo_minutes * 60)):
            self.shelf.clear_out()

    def close(self) -> None:
        self.shelf.start_over()
        self.site.database.engine.dispose()


# The folder of a running demo. The operating system lets go of the lock when the program ends,
# however it ends, so a folder whose lock is free was left behind.
_LOCK = "ledgermatch-demo.lock"
FOLDER_PREFIX = "ledgermatch-"


@contextmanager
def demo_folder(parent: Path | None = None) -> Iterator[Path]:
    """A new folder that goes at the end. First it removes the folders of demos that were killed."""
    parent = parent or Path(tempfile.gettempdir())
    for lock in parent.glob(f"{FOLDER_PREFIX}*/{_LOCK}"):
        with contextlib.suppress(OSError):
            with lock.open("r+b") as file:
                _lock_or_fail(file)
            shutil.rmtree(lock.parent)
    with (
        tempfile.TemporaryDirectory(
            prefix=FOLDER_PREFIX, dir=parent, ignore_cleanup_errors=True
        ) as name,
        (Path(name) / _LOCK).open("wb") as file,
    ):
        _lock_or_fail(file)
        yield Path(name)


def _lock_or_fail(file: IO[bytes]) -> None:
    """Raises OSError if another program holds the lock."""
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def running_demo() -> Iterator[tuple[Demo, str]]:
    """The demo on a free port in a thread of this program, for tests and scripts.

    It is stopped at the end, also after an error, and it cannot outlive the program.
    """
    import uvicorn

    from ledgermatch.web.app import create_app

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        demo = Demo(Path(folder), minutes=60)
        server = uvicorn.Server(uvicorn.Config(create_app(demo.site), port=0, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            while not server.started:
                if not thread.is_alive():
                    raise RuntimeError("The demo server did not start")
                time.sleep(0.05)
            port = server.servers[0].sockets[0].getsockname()[1]
            yield demo, f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            demo.close()
