"""Takes a picture of every screen at two widths into docs/screens.

The site runs in a thread of this program and ends with it, so nothing is left running.

    python scripts/take_screens.py                    390 and 1280 px, all screens
    python scripts/take_screens.py 768,1920 review    other widths, only names with "review"
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from playwright.sync_api import Browser, Page, sync_playwright

from ledgermatch.demo import PEOPLE, Demo, running_demo
from ledgermatch.services import lists

OUT = Path(__file__).parent.parent / "docs" / "screens"


def sign_in(page: Page, base: str, name: str) -> None:
    page.goto(f"{base}/sign-in")
    page.get_by_role("button", name=f"{name},").click()
    page.wait_for_url("**/review/**")


def line_of(demo: Demo, words: str, show: str = "all") -> int:
    from ledgermatch.domain.roles import Actor, Role

    with demo.site.database.reading() as conn:
        found = lists.list_lines(
            conn, Actor("Vic", Role.VIEWER), "Main account", show, search=words
        )
    return found.items[0].line.id


def screens(demo: Demo) -> list[tuple[str, str]]:
    """The name of each picture and its address."""
    hartwell = line_of(demo, "HARTWELL")
    with demo.site.database.reading() as conn:

        def one(query: str) -> int:
            return int(conn.exec_driver_sql(query).scalar_one())

        two = one(
            "SELECT bank_line_id FROM match_lines JOIN matches m ON m.id = match_id "
            "WHERE m.status = 'suggested' GROUP BY bank_line_id HAVING count(*) > 1 LIMIT 1"
        )
        payout = one("SELECT min(id) FROM matches WHERE rule = 'payout_net_of_fee'")
    unmatched = line_of(demo, "", "unmatched")
    return [
        ("review", f"/review/{hartwell}"),
        ("review-12-invoices", f"/review/{line_of(demo, 'NORTHGATE')}"),
        ("review-long-text", f"/review/{line_of(demo, 'MERIDIAN')}"),
        ("review-two-answers", f"/review/{two}"),
        ("review-four-eyes", f"/review/{line_of(demo, 'CEDAR PARK')}"),
        ("match-payout", f"/matches/{payout}"),
        ("match-by-hand", f"/lines/{unmatched}/match"),
        ("lines", "/lines"),
        ("lines-open", f"/lines?show=review&q=HARTWELL&open={hartwell}#line-{hartwell}"),
        ("lines-unmatched", "/lines?show=unmatched"),
        ("lines-nothing-found", "/lines?q=zzz"),
        ("invoices", "/invoices"),
        ("month", "/month?month=2026-11"),
        ("month-locked", "/month?month=2026-10"),
        ("month-lock", "/month/2026-11/lock"),
        ("history", "/history?check=1"),
        ("import", "/import"),
        ("people", "/people"),
        ("error", "/review/999999"),
    ]


def shoot(page: Page, name: str, width: int) -> None:
    page.evaluate("document.fonts.ready")
    wide = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    if wide > 0:
        print(f"TOO WIDE by {wide} px: {name} at {width}")
    page.screenshot(path=OUT / f"{name}-{width}.png")


def upload(page: Page, base: str, folder: Path, name: str, content: bytes, button: str) -> None:
    file = folder / name
    file.write_bytes(content)
    page.goto(f"{base}/import")
    form = page.locator("form", has=page.get_by_role("button", name=button))
    form.locator("input[type=file]").set_input_files(file)
    form.get_by_role("button", name=button).click()


def shoot_import(page: Page, demo: Demo, base: str, folder: Path, width: int) -> None:
    """Preview, choosing columns, and a refused file."""
    statement = demo.site.samples["statement-december.csv"]
    upload(page, base, folder, "statement-december.csv", statement, "Look at the statement")
    page.wait_for_selector("text=It adds up, to the cent")
    shoot(page, "import-preview", width)
    page.get_by_role("link", name="Change the columns").click()
    page.wait_for_selector("text=Which column is which?")
    shoot(page, "import-columns", width)
    broken = statement.replace(b",89.90,", b",89.00,")
    upload(page, base, folder, "broken.csv", broken, "Look at the statement")
    page.wait_for_selector("text=This file cannot be imported")
    shoot(page, "import-refused", width)


def take(browser: Browser, demo: Demo, base: str, width: int, word: str, folder: Path) -> None:
    height = 844 if width < 700 else 900
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    page.on("console", lambda m: print(f"CONSOLE {m.type}: {m.text} at {page.url}"))
    page.on("pageerror", lambda e: print(f"SCRIPT ERROR: {e} at {page.url}"))
    page.goto(f"{base}/sign-in")
    if word in "sign-in":
        shoot(page, "sign-in", width)
    sign_in(page, base, PEOPLE[0].name)
    for name, address in screens(demo):
        if word in name:
            page.goto(base + address)
            shoot(page, name, width)
    if word in "import-preview":
        shoot_import(page, demo, base, folder, width)
    context.close()


def main() -> None:
    widths = [int(w) for w in (sys.argv[1] if len(sys.argv) > 1 else "390,1280").split(",")]
    word = sys.argv[2] if len(sys.argv) > 2 else ""
    OUT.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder,
        running_demo() as (demo, base),
        sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch()
        try:
            for width in widths:
                take(browser, demo, base, width, word, Path(folder))
        finally:
            browser.close()
    print(f"Pictures are in {OUT}")


if __name__ == "__main__":
    main()
