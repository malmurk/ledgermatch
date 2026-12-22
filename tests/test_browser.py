"""One path through the real pages in a real browser, with the keyboard only.

Needs Chromium: python -m playwright install chromium. Without it the test is skipped, except
in CI, where it must run.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from ledgermatch.demo import Demo, running_demo

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def page_and_demo() -> Iterator[tuple[object, Demo, str]]:
    with running_demo() as (demo, base), sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except sync_api.Error as error:
            if os.environ.get("CI"):
                raise
            pytest.skip(f"No browser: {str(error).splitlines()[0]}")
        try:
            yield browser.new_page(viewport={"width": 1280, "height": 900}), demo, base
        finally:
            browser.close()


def test_a_whole_review_with_the_keyboard_only(page_and_demo) -> None:  # type: ignore[no-untyped-def]
    page, demo, base = page_and_demo
    expect = sync_api.expect
    troubles: list[str] = []
    page.on("pageerror", lambda error: troubles.append(str(error)))
    page.on("console", lambda m: troubles.append(m.text) if m.type == "error" else None)
    heading, keys = page.locator("h1"), page.keyboard

    page.goto(f"{base}/sign-in")
    for _ in range(3):  # the skip link, the name of the program, the first person
        keys.press("Tab")
    keys.press("Enter")
    expect(heading).to_contain_text("HARTWELL MILLWORK paid €4,872.40")

    keys.press("a")
    expect(page.locator(".done")).to_contain_text("Accepted.")
    expect(heading).to_contain_text("NORTHGATE SCHOOL TRUST")
    keys.press("ArrowDown")
    expect(heading).to_contain_text("MERIDIAN HARBOUR")
    keys.press("ArrowUp")
    expect(heading).to_contain_text("NORTHGATE")

    keys.press("r")
    expect(page.locator("input[name=reason]")).to_be_focused()
    keys.type("a and r are letters here")
    keys.press("Enter")
    expect(page.locator(".done")).to_contain_text("Rejected.")
    expect(heading).to_contain_text("MERIDIAN")

    keys.press("c")
    expect(heading).to_have_text("Match by hand")
    expect(page.locator("[data-sum]")).to_have_text("The parts add up, to the cent.")

    page.goto(f"{base}/lines?show=review")
    keys.press("ArrowDown")
    keys.press("ArrowDown")
    name = page.evaluate("document.activeElement.textContent")
    keys.press("Enter")
    expect(page.locator(".open h2 a")).to_have_text(name)
    expect(page.locator(".open h2 a")).to_be_focused()
    keys.press("/")
    expect(page.locator("#q")).to_be_focused()
    assert troubles == []


def test_import_match_and_download(page_and_demo, tmp_path) -> None:  # type: ignore[no-untyped-def]
    page, demo, base = page_and_demo
    expect = sync_api.expect
    page.goto(f"{base}/import")
    if "/sign-in" in page.url:
        page.get_by_role("button", name="Ana,").click()
    for name, button in (
        ("invoices-december.csv", "Look at the invoices"),
        ("statement-december.csv", "Look at the statement"),
    ):
        page.goto(f"{base}/import")
        file = tmp_path / name
        file.write_bytes(demo.site.samples[name])
        form = page.locator("form", has=page.get_by_role("button", name=button))
        form.locator("input[type=file]").set_input_files(file)
        form.get_by_role("button", name=button).click()
        page.get_by_role("button", name="Import them").click()
        expect(page.locator(".done")).to_contain_text("Imported.")
    page.get_by_role("button", name="Run the matching now").click()
    expect(page.locator(".done")).to_contain_text("The rules looked at")
    page.goto(f"{base}/month?month=2026-11")
    with page.expect_download() as download:
        page.get_by_role("link", name="PDF").click()
    assert download.value.suggested_filename == "ledgermatch-2026-11.pdf"


def test_two_people_change_undo_and_lock(page_and_demo) -> None:  # type: ignore[no-untyped-def]
    page, demo, base = page_and_demo
    expect = sync_api.expect
    demo.start_over()
    heading, done = page.locator("h1"), page.locator(".done")

    def become(name: str, first: str = "HARTWELL MILLWORK") -> None:
        page.context.clear_cookies(name="session")  # the books stay, they are the visitor's
        page.goto(f"{base}/sign-in")
        page.get_by_role("button", name=f"{name},").click()
        expect(heading).to_contain_text(first)

    become("Vic")
    assert page.get_by_role("button", name="Accept match").count() == 0
    become("Pat")
    line = page.url
    page.get_by_role("button", name="Put forward").click()
    expect(heading).to_contain_text("NORTHGATE")

    become("Ana")
    expect(page.locator(".needs")).to_contain_text("Put forward by Pat")
    page.get_by_role("link", name="Change invoices").click()
    amounts = page.locator("input[name=amount]")
    total = page.locator("[data-sum]")
    expect(total).to_have_text("The parts add up, to the cent.")
    amounts.nth(0).fill("1860.01")
    expect(total).to_contain_text("The parts make 4,872.41, the bank amount is 4,872.40.")
    page.get_by_role("button", name="Put forward").click()
    expect(page.locator(".wrong")).to_contain_text("Not saved.")
    page.locator("input[name=amount]").nth(0).fill("1860.00")
    page.get_by_role("button", name="Put forward").click()
    expect(heading).to_contain_text("NORTHGATE")
    page.goto(line)
    expect(page.locator(".stay")).to_contain_text("You put this forward yourself.")

    become("Bo")
    page.get_by_role("button", name="Accept match").click()
    expect(done).to_contain_text("Accepted.")
    done.get_by_role("link").first.click()
    page.locator("input[name=reason]").fill("wrong customer")
    page.get_by_role("button", name="Undo").click()
    expect(page.locator(".lead").first).to_contain_text("Undone")

    page.locator("summary").first.click()
    page.locator("#account").select_option("Shop account")
    expect(page.locator(".who summary")).to_contain_text("Shop account")

    page.goto(f"{base}/month?month=2026-11")
    page.get_by_role("link", name="Lock this month").click()
    expect(page.locator("main")).to_contain_text("still open")
    page.locator("input[name=confirm]").fill("2026-11")
    page.get_by_role("button", name="Lock November 2026").click()
    expect(done).to_contain_text("November 2026 is locked")
    page.get_by_role("link", name="Reopen this month").click()
    page.locator("input[name=reason]").fill("the shop statement is missing")
    page.get_by_role("button", name="Ask another approver").click()
    expect(page.locator("main")).to_contain_text("It stays locked")
    become("Ana", "NORTHGATE")
    page.goto(f"{base}/month?month=2026-11")
    page.get_by_role("link", name="Confirm the reopening").click()
    page.get_by_role("button", name="Reopen November 2026").click()
    expect(page.locator("main")).to_contain_text("Closed before")
    page.goto(f"{base}/history?check=1")
    expect(page.locator("main")).to_contain_text("All in order.")
