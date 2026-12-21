"""The hard cases again on PostgreSQL. Runs only if LEDGERMATCH_TEST_POSTGRES_URL is set.

python scripts/test_postgres.py starts a server for it and stops it again.
The database behind the URL is emptied. Example:
postgresql+psycopg://postgres@127.0.0.1:5432/ledgermatch_test
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import test_attacks
import test_cli
import test_office
import test_traps
import test_web
from helpers import Office

from ledgermatch.database import Database

URL = os.environ.get("LEDGERMATCH_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="LEDGERMATCH_TEST_POSTGRES_URL is not set")


@pytest.fixture
def pg() -> Iterator[Office]:
    database = Database(URL)
    with database.engine.begin() as conn:
        conn.exec_driver_sql("DROP SCHEMA public CASCADE")
        conn.exec_driver_sql("CREATE SCHEMA public")
    database.upgrade()
    yield Office(database)
    database.engine.dispose()


def test_two_reviewers(pg: Office) -> None:
    test_traps.test_two_reviewers_accept_the_same_line_at_once(pg)


def test_crash(pg: Office, tmp_path: Path) -> None:
    test_traps.test_a_crash_in_the_middle_of_a_run_leaves_nothing_half_posted(pg, tmp_path)


def test_undo(pg: Office) -> None:
    test_office.test_a_match_posts_balanced_entries_and_an_undo_frees_both_sides(pg)


def test_overlap(pg: Office) -> None:
    test_office.test_overlapping_statements_add_only_the_new_lines(pg)


def test_locked_month(pg: Office) -> None:
    test_office.test_a_locked_month_rejects_changes(pg)


def test_audit_trail(pg: Office) -> None:
    test_office.test_every_decision_is_in_the_audit_trail(pg)


@pytest.mark.parametrize("table", ["journal_entries", "postings"])
def test_append_only(pg: Office, table: str) -> None:
    test_office.test_the_database_refuses_to_change_the_ledger(pg, table)


def test_migrations(pg: Office) -> None:
    test_cli.test_migrations_and_table_definitions_agree(pg.db)


def test_sign_in_on_the_pages(pg: Office) -> None:
    test_web.test_wrong_passwords_are_limited(test_web.Web(pg))


def test_import_on_the_pages(pg: Office) -> None:
    pg.add_lines((2, "2548.00", "FERN BOOKS", "INV-1"))
    test_web.test_a_new_bank_format_from_file_to_ledger(test_web.Web(pg))


def test_the_demo_data(pg: Office) -> None:
    """Lists, highlighter and month-end over some hundred lines."""
    pg.add_invoices(("INV-1001", "Fern Books", "120.00"), ("INV-1002", "Moss Tiles", "145.00"))
    pg.add_lines((2, "120.00", "FERN BOOKS", "INV-1001"), (3, "145.00", "MOSS TILE", ""))
    pg.match()
    ana = test_web.Web(pg).browser("Ana")
    for path in (
        "/lines",
        "/lines?show=unmatched&q=moss",
        "/invoices",
        "/month",
        "/history?check=1",
    ):
        assert ana.get(path).status_code == 200, path


# The attacks of the security review that depend on the database


@pytest.fixture
def desk(pg: Office) -> test_web.Web:
    office_web = test_web.web.__wrapped__(pg)  # type: ignore[attr-defined]
    desk: test_web.Web = test_attacks.desk.__wrapped__(office_web)  # type: ignore[attr-defined]
    return desk


def test_reopening_a_month(desk: test_web.Web) -> None:
    test_attacks.test_a_locked_month_is_reopened_by_two_approvers_only(desk)


def test_password_links(desk: test_web.Web) -> None:
    test_attacks.test_a_reset_gives_a_link_that_works_once(desk)


def test_sign_in_while_the_rules_think(desk: test_web.Web, monkeypatch: pytest.MonkeyPatch) -> None:
    test_attacks.test_a_sign_in_works_while_the_rules_think(desk, monkeypatch)


def test_decision_while_the_rules_think(
    desk: test_web.Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_attacks.test_a_decision_during_the_thinking_is_kept(desk, monkeypatch)


@pytest.mark.parametrize("runner", ["Pat", "Ana"])
def test_invented_invoice(desk: test_web.Web, runner: str) -> None:
    test_attacks.test_an_invoice_made_for_a_payment_goes_to_an_approver(desk, runner)


def test_odd_texts(desk: test_web.Web) -> None:
    test_attacks.test_huge_amounts_are_refused(desk)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE postings SET amount_minor = amount_minor + 0, currency = 'USD' WHERE id = 1",
        "UPDATE journal_entries SET created_by = 'Bo' WHERE kind = 'match'",
        "UPDATE bank_lines SET payer = 'SOMEBODY ELSE' WHERE match_id IS NOT NULL",
        "UPDATE invoices SET customer = 'Somebody Else' WHERE number = 'INV-1001'",
        "DELETE FROM period_locks",
    ],
)
def test_edits_are_noticed(desk: test_web.Web, statement: str) -> None:
    assert test_attacks.lock_november(desk).status_code == 303
    ana = desk.browser("Ana")
    assert "All in order" in ana.get("/history?check=1").text
    with desk.office.db.engine.begin() as conn:
        conn.exec_driver_sql("SET session_replication_role = replica")  # triggers off
        conn.exec_driver_sql(statement)
        conn.exec_driver_sql("SET session_replication_role = DEFAULT")
    assert "Something is wrong" in ana.get("/history?check=1").text


def test_month_figures(desk: test_web.Web) -> None:
    test_web.test_the_figures_of_a_month_agree_with_its_sum(desk)
