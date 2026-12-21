"""The benchmark: how much is matched without a person, how much of that is wrong, how fast."""

from __future__ import annotations

import json
import statistics
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from ledgermatch.bench.generator import CURRENCY, PROCESSOR, Truth, generate
from ledgermatch.database import Database
from ledgermatch.domain.book import Book
from ledgermatch.domain.matcher import Outcome, match_lines
from ledgermatch.domain.money import Money, total
from ledgermatch.domain.records import Account, BankLine, Invoice, MatchSettings, Proposal
from ledgermatch.domain.roles import Role
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.importers.invoices import NewInvoice
from ledgermatch.services import imports, ledger, matching, users

SETTINGS = MatchSettings(fee_schedules=(PROCESSOR,))
HELD_OUT = Path(__file__).parent / "heldout_cases.json"


@dataclass(slots=True)
class Score:
    """Counts per kind of line: right, WRONG, offered, other, none."""

    by_problem: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))

    def count(self, result: str) -> int:
        return sum(counter[result] for counter in self.by_problem.values())

    @property
    def lines(self) -> int:
        return sum(sum(counter.values()) for counter in self.by_problem.values())


def to_records(
    new_invoices: list[NewInvoice], new_lines: list[StatementLine]
) -> tuple[list[Invoice], list[BankLine]]:
    invoices = [
        Invoice(n, i.number, i.customer, i.issued_on, i.amount, i.amount, i.payout_batch)
        for n, i in enumerate(new_invoices, start=1)
    ]
    lines = [
        BankLine(n, x.booked_on, x.amount, x.payer, x.text) for n, x in enumerate(new_lines, 1)
    ]
    return invoices, lines


def add_to_score(
    score: Score, outcome: Outcome, invoices: list[Invoice], truths: dict[int, Truth]
) -> None:
    """Compare every line with the truth.

    right: matched by itself to exactly the invoices it paid. WRONG: matched by itself to
    anything else, or although the line does not prove it. offered: a person decides and the
    true answer is among the proposals. other: a person decides without the true answer.
    none: on the exceptions list.
    """
    numbers = {i.id: i.number for i in invoices}

    def settled(proposal: Proposal) -> frozenset[str]:
        # A second payment kept as credit pays no invoice, although it names one.
        paid = [a for a in proposal.allocations if a.account is not Account.CUSTOMER_CREDIT]
        return frozenset(numbers[a.invoice_id] for a in paid if a.invoice_id is not None)

    results: dict[int, str] = dict.fromkeys(outcome.exceptions, "none")
    for proposal in outcome.automatic:
        for line_id in proposal.line_ids:
            truth = truths[line_id]
            is_right = settled(proposal) == truth.settles and not truth.ask
            results[line_id] = "right" if is_right else "WRONG"
    for line_id, options in outcome.review.items():
        found = any(settled(option) == truths[line_id].settles for option in options)
        results[line_id] = "offered" if found else "other"
    for line_id, result in results.items():
        score.by_problem[truths[line_id].problem][result] += 1


def score_generated(seed: int, size: int) -> tuple[Score, float, float]:
    """Returns the score, the seconds of the matching alone, and of the whole run in SQLite."""
    month = generate(seed, size)
    statement_lines = [line for line, _ in month.lines]
    invoices, lines = to_records(month.invoices, statement_lines)
    start = time.perf_counter()
    outcome = match_lines(Book(CURRENCY, invoices, [], lines), SETTINGS)
    matching_seconds = time.perf_counter() - start
    score = Score()
    add_to_score(score, outcome, invoices, {n: t for n, (_, t) in enumerate(month.lines, 1)})
    automatic = score.count("right") + score.count("WRONG")
    return score, matching_seconds, _time_full_run(month.invoices, statement_lines, automatic)


def _time_full_run(
    new_invoices: list[NewInvoice], lines: list[StatementLine], expected_automatic: int
) -> float:
    """Import, match and post everything in a new SQLite file, then prove the ledger."""
    opening = Money(Decimal(10_000), CURRENCY)
    closing = opening + total((line.amount for line in lines), CURRENCY)
    days = (lines[0].booked_on, lines[-1].booked_on)
    statement = Statement("", *days, opening, closing, tuple(lines))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        database = Database(f"sqlite:///{Path(folder) / 'bench.db'}")
        database.upgrade()
        start = time.perf_counter()
        with database.writing() as conn:
            boss = users.add_first_administrator(conn, "administrator")
            actor = users.add_user(conn, boss, "preparer", Role.PREPARER)
            approver = users.add_user(conn, boss, "approver", Role.APPROVER)
            imports.add_bank_account(conn, actor, "Main", "BENCH1", CURRENCY)
            imports.import_invoices(conn, actor, new_invoices, "generated")
            imports.import_statement(conn, actor, "Main", statement, "generated")
        result = matching.run_matching(database, approver, "Main", SETTINGS)
        seconds = time.perf_counter() - start
        with database.reading() as conn:
            problems = ledger.check_ledger(conn, actor).problems
        database.engine.dispose()
    if problems or result.automatic != expected_automatic:
        raise RuntimeError(f"The stored run differs from the matching: {result}, {problems}")
    return seconds


def score_held_out() -> Score:
    """Run every held-out case in a small book of its own."""
    score = Score()
    for case in json.loads(HELD_OUT.read_text(encoding="utf-8"))["cases"]:
        new_invoices = [
            NewInvoice(i[0], i[1], date.fromisoformat(i[3]), Money.of(i[2], CURRENCY), *i[4:])
            for i in case["invoices"]
        ]
        new_lines = [
            StatementLine(
                date.fromisoformat(x["date"]),
                Money.of(x["amount"], CURRENCY),
                x["payer"],
                x["text"],
            )
            for x in case["lines"]
        ]
        invoices, lines = to_records(new_invoices, new_lines)
        truths = {
            n: Truth(case["name"], frozenset(x["settles"]), x.get("ask", False))
            for n, x in enumerate(case["lines"], start=1)
        }
        outcome = match_lines(Book(CURRENCY, invoices, [], lines), SETTINGS)
        add_to_score(score, outcome, invoices, truths)
    return score


def print_benchmark(seed: int, size: int) -> int:
    """Print both sets separately. Returns 1 if anything was matched wrongly by itself.

    The machine may be busy, so the full run is timed five times.
    """
    score, matching_seconds, first = score_generated(seed, size)
    month = generate(seed, size)
    lines = [line for line, _ in month.lines]
    automatic = score.count("right") + score.count("WRONG")
    times = [first] + [_time_full_run(month.invoices, lines, automatic) for _ in range(4)]
    print(f"GENERATED SET: seed {seed}, {score.lines:,} bank lines, {size:,} invoices")
    _print_table(score)
    _print_summary(score)
    print(f"  time, matching only:                       {matching_seconds:6.2f} s")
    print("  time, import + match + post in SQLite, five runs  (target under 10 s):")
    print(f"      median {statistics.median(times):.2f} s, worst {max(times):.2f} s")
    held_out = score_held_out()
    print(f"\nHELD-OUT SET: {held_out.lines} bank lines, written before the rules, never tuned on")
    _print_summary(held_out)
    for problem, counter in held_out.by_problem.items():
        if counter["WRONG"] or counter["other"]:
            print(f"  look at: {problem}: {dict(counter)}")
    return 1 if score.count("WRONG") or held_out.count("WRONG") else 0


def _print_table(score: Score) -> None:
    columns = ("right", "WRONG", "offered", "other", "none")
    print(f"  {'kind of line':32}" + "".join(f"{c:>9}" for c in columns))
    for problem in sorted(score.by_problem):
        counts = "".join(f"{score.by_problem[problem][c]:>9,}" for c in columns)
        print(f"  {problem:32}{counts}")


def _print_summary(score: Score) -> None:
    automatic = score.count("right") + score.count("WRONG")
    print(
        f"  matched automatically:       {automatic:6,} of {score.lines:,} ({automatic / score.lines:.1%})"
    )
    print(f"  wrong automatic matches:     {score.count('WRONG'):6,}  (target 0)")
    asked = score.count("offered") + score.count("other")
    print(
        f"  sent to a person:            {asked:6,}  (true answer offered: {score.count('offered'):,})"
    )
    print(f"  exceptions with a reason:    {score.count('none'):6,}")
