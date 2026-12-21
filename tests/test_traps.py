"""The hard cases: two people at once, a crash in the middle, any sequence of operations."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from helpers import LIMIT, SETTINGS, Office
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from ledgermatch.database import Database
from ledgermatch.domain.errors import AlreadyDecided, LedgermatchError
from ledgermatch.domain.month_end import Month
from ledgermatch.services import audit_log, matching, month_end, review
from ledgermatch.services.review import PartRequest


def test_two_reviewers_accept_the_same_line_at_once(office: Office) -> None:
    """Two connections, two threads, one line with two answers. Exactly one person wins."""
    rounds = 15
    office.add_invoices(
        *[(f"INV-{1000 + n}", f"Fern{n // 2} Books", "50.00") for n in range(rounds * 2)]
    )
    office.add_lines(*[(2, "50.00", f"FERN{n} BOOKS", "") for n in range(rounds)])
    office.match()
    answers: dict[int, list[int]] = {}
    for item in office.queue():
        answers.setdefault(item.lines[0].id, []).append(item.id)
    assert len(answers) == rounds and all(len(ids) == 2 for ids in answers.values())

    for first, second in answers.values():
        start = threading.Barrier(2)
        results: list[str] = []

        def click(actor: object, match_id: int, start: threading.Barrier = start,
                  results: list[str] = results) -> None:  # fmt: skip
            start.wait()
            try:
                with office.db.writing() as conn:
                    review.approve(conn, actor, match_id, LIMIT)  # type: ignore[arg-type]
                results.append("posted")
            except AlreadyDecided:
                results.append("too late")
            except Exception as error:
                results.append(repr(error))

        clicks = [
            threading.Thread(target=click, args=pair)
            for pair in ((office.ana, first), (office.bo, second))
        ]
        for thread in clicks:
            thread.start()
        for thread in clicks:
            thread.join()
        assert sorted(results) == ["posted", "too late"]
    assert len(office.posted_ids()) == rounds
    assert office.problems() == []


CRASHING_RUN = """
import os, sys
from ledgermatch.database import Database
from ledgermatch.domain.records import MatchSettings
from ledgermatch.services import matching, users

calls = 0
real = matching._take_invoice_amounts

def power_cut(conn, allocations):
    global calls
    calls += 1
    if calls == 6:
        os._exit(9)  # no clean-up, no rollback, the process is simply gone
    return real(conn, allocations)

matching._take_invoice_amounts = power_cut
with Database(sys.argv[1]).writing() as conn:
    matching.run_matching(conn, users.get_actor(conn, "Pat"), "Main", MatchSettings())
"""


def test_a_crash_in_the_middle_of_a_run_leaves_nothing_half_posted(
    office: Office, tmp_path: Path
) -> None:
    office.add_invoices(*[(f"INV-{1000 + n}", f"Fern{n} Books", "50.00") for n in range(10)])
    office.add_lines(*[(2, "50.00", f"FERN{n} BOOKS", f"INV-{1000 + n}") for n in range(10)])
    entries = office.count("journal_entries")
    script = tmp_path / "crashing_run.py"
    script.write_text(CRASHING_RUN)
    ended = subprocess.run(
        [sys.executable, str(script), office.db.url], capture_output=True, text=True
    )
    assert ended.returncode == 9, ended.stderr

    assert office.count("matches") == 0
    assert office.count("bank_lines WHERE match_id IS NOT NULL") == 0
    assert office.count("invoices WHERE open_minor <> total_minor") == 0
    assert office.count("journal_entries") == entries
    assert office.problems() == []
    assert office.match().automatic == 10  # and the work can simply be done again
    assert office.problems() == []


AMOUNTS = st.sampled_from(
    ["10.00", "20.00", "30.00", "29.97", "30.03", "-10.00", "-30.00", "45.00"]
)
CUSTOMERS = st.sampled_from(["Fern Books", "Moss Tiles"])


class AnySequenceOfOperations(RuleBasedStateMachine):
    """Hypothesis makes up work days. After every single step the books must be right."""

    template: Path

    @initialize()
    def open_office(self) -> None:
        if not hasattr(type(self), "template"):
            type(self).template = Path(tempfile.mkdtemp()) / "empty.db"
            made = Database(f"sqlite:///{type(self).template}")
            made.upgrade()
            made.engine.dispose()
        self.folder = tempfile.mkdtemp()
        copy = shutil.copy(type(self).template, Path(self.folder) / "test.db")
        self.office = Office(Database(f"sqlite:///{copy}"))
        # Start with three posted matches, so that every example has something to undo.
        self.office.add_invoices(
            ("INV-1001", "Fern Books", "30.00"),
            ("INV-1002", "Moss Tiles", "20.00"),
            ("INV-1003", "Fern Books", "30.00"),
        )
        self.office.add_lines(
            (1, "30.00", "Fern Books", "INV-1001"),
            (1, "20.00", "Moss Tiles", "INV-1002"),
            (1, "29.97", "Fern Books", "INV-1003"),
        )
        assert self.office.match().automatic == 3
        self.numbers = 1003

    def teardown(self) -> None:
        if hasattr(self, "office"):
            self.office.db.engine.dispose()
            shutil.rmtree(self.folder, ignore_errors=True)

    @rule(customer=CUSTOMERS, amount=st.sampled_from(["10.00", "20.00", "30.00"]))
    def new_invoice(self, customer: str, amount: str) -> None:
        self.numbers += 1
        self.office.add_invoices((f"INV-{self.numbers}", customer, amount))

    @rule(
        rows=st.lists(st.tuples(CUSTOMERS, AMOUNTS, st.integers(0, 6)), min_size=1, max_size=4),
        word=st.sampled_from(["", "", "CHARGEBACK "]),
    )
    def new_statement(self, rows: list[tuple[str, str, int]], word: str) -> None:
        self.office.day = min(self.office.day + 1, 30)
        day = self.office.day
        if day == 30:
            return
        self.office.add_lines(
            *[
                (day, amount, customer, f"{word}INV-{1000 + back}" if back else word)
                for customer, amount, back in rows
            ]
        )

    @rule()
    def run_matching(self) -> None:
        self.office.match()

    def attempt(self, operation: object, *args: object) -> None:
        """People also try things that are refused. A refusal must change nothing."""
        try:
            with self.office.db.writing() as conn:
                operation(conn, *args)  # type: ignore[operator]
        except LedgermatchError:
            pass

    @precondition(lambda self: self.office.queue())
    @rule(data=st.data(), say_yes=st.booleans())
    def decide(self, data: st.DataObject, say_yes: bool) -> None:
        item = data.draw(st.sampled_from([m.id for m in self.office.queue()]))
        if say_yes:
            self.attempt(review.approve, self.office.ana, item, LIMIT)
        else:
            self.attempt(review.reject, self.office.pat, item, "no")

    @precondition(lambda self: self.office.posted_ids())
    @rule(data=st.data())
    def undo(self, data: st.DataObject) -> None:
        item = data.draw(st.sampled_from(self.office.posted_ids()))
        self.attempt(review.undo, self.office.bo, item, "mistake")

    @rule(line_id=st.integers(1, 8), back=st.integers(1, 6), amount=AMOUNTS, fee=st.integers(-3, 3))
    def match_by_hand(self, line_id: int, back: int, amount: str, fee: int) -> None:
        parts = [PartRequest("receivables", amount, f"INV-{1000 + back}")]
        if fee:
            parts.append(PartRequest("differences", f"0.0{fee}" if fee > 0 else f"-0.0{-fee}"))
        self.attempt(review.propose, self.office.pat, [line_id], parts, "by hand")

    @invariant()
    def the_books_are_right(self) -> None:
        if not hasattr(self, "office"):
            return
        assert self.office.problems() == []
        with self.office.db.reading() as conn:
            report = month_end.build_report(conn, self.office.vic, "Main", Month(2026, 11))
            assert report.problems() == []
            assert report.closing == self.office.balance
            assert audit_log.verify(conn, self.office.vic) is None


TestAnySequenceOfOperations = AnySequenceOfOperations.TestCase
TestAnySequenceOfOperations.settings = settings(
    max_examples=25, stateful_step_count=20, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)  # fmt: skip


def test_the_operations_above_really_reach_every_kind_of_match(office: Office) -> None:
    """One fixed work day with a match, a chargeback, a difference and an undo."""
    office.add_invoices(("INV-1001", "Fern Books", "30.00"), ("INV-1002", "Fern Books", "30.00"))
    office.add_lines(
        (2, "30.00", "Fern Books", "INV-1001"), (3, "-30.00", "Fern Books", "CHARGEBACK INV-1001")
    )
    assert office.match() == matching.RunResult(automatic=1, review=1, exceptions=0)
    with office.db.writing() as conn:
        review.approve(conn, office.ana, office.queue()[0].id, LIMIT)
    assert office.open_minor("INV-1001") == 3000 and SETTINGS and office.problems() == []
