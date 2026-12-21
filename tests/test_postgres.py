"""The hard cases again on PostgreSQL. Runs only if LEDGERMATCH_TEST_POSTGRES_URL is set.

The database behind the URL is emptied. Example:
postgresql+psycopg://postgres@127.0.0.1:5432/ledgermatch_test
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import test_cli
import test_office
import test_traps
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
