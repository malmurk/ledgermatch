"""Times the main pages on 10,000 bank lines and prints the plan of every query they run.

    python scripts/measure_pages.py > docs/PAGES.txt

Each page is asked for 150 times, after one request that does not count. The time is that of the
whole request on the server side: session check, queries, page. The target is 200 ms.
"""

from __future__ import annotations

import platform
import statistics
import sys
import tempfile
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import event

from ledgermatch.bench.generator import CURRENCY, generate
from ledgermatch.bench.run import SETTINGS
from ledgermatch.database import Database
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.roles import Role
from ledgermatch.domain.statement import Statement
from ledgermatch.services import imports, lists, matching, sign_in, users
from ledgermatch.settings import Settings
from ledgermatch.web.app import create_app
from ledgermatch.web.site import Site

TARGET_MS = 200
ROUNDS = 150
HOST = "http://testserver"
PASSWORD = "only-for-this-run"


def fill(database: Database) -> dict[str, str]:
    """The data of the benchmark. Returns the pages to measure."""
    month = generate(7, 10_000)
    lines = tuple(line for line, _ in month.lines)
    opening = Money(Decimal(10_000), CURRENCY)
    closing = opening + total((line.amount for line in lines), CURRENCY)
    days = (lines[0].booked_on, lines[-1].booked_on)
    with database.writing() as conn:
        kim = users.add_first_administrator(conn, "Kim")
        actor = users.add_user(conn, kim, "Ana", Role.APPROVER)
        pat = users.add_user(conn, kim, "Pat", Role.PREPARER)
        sign_in.set_password(conn, actor, PASSWORD)
        imports.add_bank_account(conn, actor, "Main", "BENCH1", CURRENCY)
        imports.import_invoices(conn, pat, month.invoices, "generated")
        statement = Statement("", *days, opening, closing, lines)
        imports.import_statement(conn, actor, "Main", statement, "generated")
    matching.run_matching(database, actor, "Main", SETTINGS)
    with database.reading() as conn:
        middle = lists.list_lines(conn, actor, "Main", lists.REVIEW, limit=1, offset=700).items[0]
    return {
        "review, middle of the queue": f"/review/{middle.line.id}",
        "bank lines": "/lines",
        "bank lines, last page": "/lines?page=200",
        "bank lines, to review": "/lines?show=review",
        "bank lines, unmatched": "/lines?show=unmatched",
        "bank lines, search": "/lines?q=INV-1",
        "bank lines, one open": f"/lines?open={middle.line.id}",
        "match by hand": f"/lines/{middle.line.id}/match",
        "invoices": "/invoices",
        "month-end": f"/month?month={days[1]:%Y-%m}",
        "history": "/history",
        "import": "/import",
    }


def plans_of(database: Database, seen: list[tuple[str, Any]]) -> list[str]:
    result = []
    with database.reading() as conn:
        for statement, parameters in seen:
            words = " ".join(statement.split())
            result.append(f"  {words[:150]}{'...' if len(words) > 150 else ''}")
            plan = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
            result += [f"      {row[-1]}" for row in plan]
    return result


def main() -> int:
    seen: list[tuple[str, Any]] = []
    slow, plans = False, []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        database = Database(f"sqlite:///{Path(folder) / 'pages.db'}")
        database.upgrade()
        try:
            pages = fill(database)
            client = TestClient(create_app(Site(database, Settings(matching=SETTINGS))), HOST)
            form = {"name": "Ana", "password": PASSWORD}
            client.post("/sign-in", data=form, headers={"Origin": HOST}).raise_for_status()

            def remember(_c: Any, _u: Any, statement: str, values: Any, _x: Any, _m: bool) -> None:
                if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                    seen.append((statement, values))

            print("Command: python scripts/measure_pages.py")
            print(f"Date: {date.today()}. Machine: {platform.system()} {platform.release()}, "
                  f"Python {platform.python_version()}, SQLite file on a local disk.")  # fmt: skip
            print(f"10,000 bank lines, 10,000 invoices. {ROUNDS} requests a page.\n")
            print(f"{'page':32}{'median':>10}{'95 of 100':>12}{'worst':>10}{'queries':>10}")
            for name, path in pages.items():
                seen.clear()
                event.listen(database.engine, "before_cursor_execute", remember)
                client.get(path).raise_for_status()
                event.remove(database.engine, "before_cursor_execute", remember)
                asked = list(seen)
                times = []
                for _ in range(ROUNDS):
                    start = time.perf_counter()
                    answer = client.get(path)
                    times.append((time.perf_counter() - start) * 1000)
                    answer.raise_for_status()
                p95 = statistics.quantiles(times, n=20)[-1]
                slow |= p95 > TARGET_MS
                print(f"{name:32}{statistics.median(times):7.0f} ms{p95:9.0f} ms"
                      f"{max(times):7.0f} ms{len(asked):10}")  # fmt: skip
                plans += ["", f"{name}: {path}", *plans_of(database, asked)]
        finally:
            database.engine.dispose()
    print(f"\nTarget: 95 of 100 requests under {TARGET_MS} ms. {'MISSED' if slow else 'Met'}.")
    print("\nQUERY PLANS. SEARCH uses an index, SCAN reads a whole table or index.")
    print("\n".join(plans))
    return 1 if slow else 0


if __name__ == "__main__":
    sys.exit(main())
