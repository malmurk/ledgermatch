"""The plain rules of the domain: money, text, sums, statements, months."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from helpers import eur, nov
from hypothesis import given
from hypothesis import strategies as st

from ledgermatch.domain.errors import (
    CurrencyMismatch,
    StatementRefused,
    UnbalancedEntry,
)
from ledgermatch.domain.journal import Entry, EntryKind, Posting
from ledgermatch.domain.money import Money
from ledgermatch.domain.records import Account
from ledgermatch.domain.statement import (
    Statement,
    StatementLine,
    check_adds_up,
    fingerprints,
)
from ledgermatch.domain.subset_sum import find_subsets
from ledgermatch.domain.text import (
    NameMatch,
    Typo,
    compare_names,
    find_typo,
    possible_references,
)


def test_currencies_never_mix() -> None:
    ten_euros, ten_dollars = eur("10.00"), Money.of("10.00", "USD")
    for combine in (
        lambda: ten_euros + ten_dollars,
        lambda: ten_euros - ten_dollars,
        lambda: ten_euros < ten_dollars,
        lambda: ten_euros <= ten_dollars,
    ):
        with pytest.raises(CurrencyMismatch):
            combine()
    assert ten_euros != ten_dollars


def test_money_refuses_floats_and_fractions_of_a_cent() -> None:
    with pytest.raises(TypeError):
        Money(0.1, "EUR")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        eur("0.001")
    assert Money.of("0.001", "KWD").to_minor() == 1
    with pytest.raises(ValueError):
        Money.of("0.5", "JPY")


@given(st.integers(min_value=-(10**15), max_value=10**15), st.sampled_from(["EUR", "JPY", "KWD"]))
def test_minor_units_round_trip(minor: int, currency: str) -> None:
    assert Money.from_minor(minor, currency).to_minor() == minor


def test_an_unbalanced_entry_cannot_exist() -> None:
    with pytest.raises(UnbalancedEntry):
        Entry(
            EntryKind.MATCH,
            (Posting(Account.BANK, eur("10.00")), Posting(Account.UNMATCHED, eur("-9.99"))),
        )


# Subset-sum


def search(amounts: list[int], target: int, max_steps: int = 20_000) -> tuple[object, bool, int]:
    found = find_subsets(amounts, target, min_size=2, max_size=8, max_steps=max_steps)
    return found.answers, found.complete, found.steps


def test_subset_sum_finds_the_one_answer() -> None:
    answers, complete, _ = search([6000, 4000, 2500], 10000)
    assert answers == ((0, 1),) and complete


def test_subset_sum_on_many_equal_amounts_stays_bounded() -> None:
    # 25 invoices of 50.00 and a payment of 399.99: no answer, and over 700,000 ways to fail.
    answers, complete, steps = search([5000] * 25, 39_999, max_steps=5_000)
    assert answers == ()
    assert steps <= 5_000
    assert not complete


def test_subset_sum_stops_as_soon_as_the_answer_is_ambiguous() -> None:
    answers, _, steps = search([5000] * 25, 10000)
    assert len(answers) == 3  # type: ignore[arg-type]
    assert steps < 100


@given(st.lists(st.integers(1, 60), max_size=9), st.integers(1, 200))
def test_subset_sum_agrees_with_trying_everything(amounts: list[int], target: int) -> None:
    every_group = {
        tuple(i for i in range(len(amounts)) if mask >> i & 1) for mask in range(2 ** len(amounts))
    }
    right = {g for g in every_group if len(g) >= 2 and sum(amounts[i] for i in g) == target}
    found = find_subsets(
        amounts, target, min_size=2, max_size=9, max_steps=100_000, enough_answers=1_000
    )
    assert set(found.answers) == right
    assert len(found.answers) == len(right)


# Text


@pytest.mark.parametrize(
    ("written", "kind"),
    [
        ("INV20591", Typo.SWAPPED), ("INV2519", Typo.MISSING), ("INV205519", Typo.EXTRA),
        ("INV2O519", Typo.LOOK_ALIKE), ("INV20510", Typo.WRONG), ("INV20519", None),
        ("INV20951", None), ("INV99999", None),
    ],
)  # fmt: skip
def test_typos_have_names(written: str, kind: Typo | None) -> None:
    assert find_typo(written, "INV20519") is kind


@pytest.mark.parametrize(
    ("one", "other", "expected"),
    [
        ("VARGA TOMAS", "Tomas Varga", NameMatch.SAME),
        ("CAFE ZURICHBERG GMBH", "Café Zürichberg GmbH", NameMatch.SAME),
        ("Moss Limited", "MOSS LTD.", NameMatch.SAME),
        ("NORVANE LTD", "Norvane GmbH", NameMatch.SIMILAR),
        ("SAINT ALDHELM COMMUNITY ORCH", "Saint Aldhelm Community Orchestra", NameMatch.SIMILAR),
        ("Fern Books", "Fern Tiles", NameMatch.DIFFERENT),
        ("", "Fern Tiles", NameMatch.DIFFERENT),
    ],
)
def test_names(one: str, other: str, expected: NameMatch) -> None:
    assert compare_names(one, other) is expected


def test_references_are_found_with_any_punctuation() -> None:
    assert "INV20451" in possible_references("paid inv 20451, thanks")
    assert "20260098" in possible_references("invoice 2026/0098")


# Statements


def statement(closing: str, *lines: StatementLine) -> Statement:
    return Statement("", nov(1), nov(30), eur("1000.00"), eur(closing), lines)


def test_statement_must_add_up_to_the_cent() -> None:
    lines = (
        StatementLine(nov(2), eur("250.00"), "", ""),
        StatementLine(nov(3), eur("-40.00"), "", ""),
    )
    check_adds_up(statement("1210.00", *lines))
    with pytest.raises(StatementRefused, match=r"Difference: 0\.01 EUR"):
        check_adds_up(statement("1210.01", *lines))


def test_identical_lines_get_different_but_stable_fingerprints() -> None:
    coffee = StatementLine(nov(2), eur("-3.50"), "Cafe", "coffee")
    first, second = fingerprints([coffee, coffee])
    assert first != second
    assert fingerprints([coffee, coffee]) == [first, second]
    assert fingerprints([replace(coffee, booked_on=nov(3))])[0] not in (first, second)


def test_decimal_context_does_not_round_large_sums() -> None:
    big = Money(Decimal("9999999999999.99"), "EUR")
    assert (big + eur("0.01")).amount == Decimal("10000000000000.00")
    assert date(2026, 11, 1) == nov(1)
