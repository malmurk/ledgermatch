"""Every rule: one line it answers, and the nearby cases it must leave to a person."""

from __future__ import annotations

import pytest
from helpers import SETTINGS, book, eur, invoice, line

from ledgermatch.bench.run import score_generated, score_held_out
from ledgermatch.domain.errors import CurrencyMismatch
from ledgermatch.domain.matcher import Outcome, Refusals, match_lines
from ledgermatch.domain.money import Money
from ledgermatch.domain.records import Account, BankLine, Invoice


def run(invoices: list[Invoice], *lines: BankLine, refusals: Refusals = Refusals()) -> Outcome:
    outcome = match_lines(book(invoices, list(lines)), SETTINGS, refusals)
    matched = {i for p in outcome.automatic for i in p.line_ids}
    assert sorted([*matched, *outcome.review, *outcome.exceptions]) == [x.id for x in lines]
    for proposal in [*outcome.automatic, *(o for v in outcome.review.values() for o in v)]:
        assert proposal.evidence
    return outcome


def automatic_rule(outcome: Outcome) -> str:
    [proposal] = outcome.automatic
    return proposal.rule


FERN = invoice(1, "INV-20519", "Fern Books Ltd", "100.00")


def test_exact_reference() -> None:
    assert (
        automatic_rule(run([FERN], line(1, "100.00", "someone", "for inv 20519")))
        == "exact_reference"
    )


def test_exact_reference_from_another_customer_needs_a_person() -> None:
    other = invoice(2, "INV-20777", "Moss Tiles", "55.00")
    outcome = run([FERN, other], line(1, "100.00", "MOSS TILES", "INV-20519"))
    assert not outcome.automatic and outcome.review[1][0].rule == "exact_reference"


def test_amount_and_name() -> None:
    assert automatic_rule(run([FERN], line(1, "100.00", "FERN BOOKS LTD"))) == "amount_and_name"


@pytest.mark.parametrize("payer", ["FERN BOOKS GMBH", "FERN BOOKS"])
def test_a_similar_name_needs_a_person(payer: str) -> None:
    outcome = run([FERN], line(1, "100.00", payer))
    assert not outcome.automatic and len(outcome.review[1]) == 1


def test_two_answers_that_fit_equally_well_are_both_shown_and_none_is_picked() -> None:
    twin = invoice(2, "INV-20600", "Fern Books Ltd", "100.00")
    outcome = run([FERN, twin], line(1, "100.00", "FERN BOOKS LTD"))
    assert not outcome.automatic and len(outcome.review[1]) == 2


def test_one_invoice_or_a_group_with_the_same_sum_needs_a_person() -> None:
    parts = [
        invoice(2, "INV-20601", "Fern Books Ltd", "60.00"),
        invoice(3, "INV-20602", "Fern Books Ltd", "40.00"),
    ]
    assert not run([FERN, *parts], line(1, "100.00", "FERN BOOKS LTD")).automatic


def test_two_payments_for_one_invoice_without_a_number_need_a_person() -> None:
    lines = [line(1, "100.00", "FERN BOOKS LTD"), line(2, "100.00", "FERN BOOKS LTD")]
    outcome = run([FERN], *lines)
    assert not outcome.automatic and set(outcome.review) == {1, 2}


def test_reference_with_typo() -> None:
    outcome = run([FERN], line(1, "100.00", "FERN BOOKS LTD", "INV-20591"))
    assert automatic_rule(outcome) == "reference_with_typo"


def test_one_wrong_digit_may_be_an_invoice_we_do_not_have() -> None:
    outcome = run([FERN], line(1, "100.00", "FERN BOOKS LTD", "INV-20518"))
    assert not outcome.automatic and outcome.review[1][0].rule == "reference_with_typo"


def test_one_payment_for_listed_invoices() -> None:
    other = invoice(2, "INV-20600", "Fern Books Ltd", "35.60")
    outcome = run([FERN, other], line(1, "135.60", "FERN BOOKS LTD", "INV-20519 + INV-20600"))
    assert automatic_rule(outcome) == "many_invoices"


def test_one_payment_for_unlisted_invoices_is_only_proposed() -> None:
    others = [
        invoice(2, "INV-20600", "Fern Books Ltd", "35.60"),
        invoice(3, "INV-20601", "Fern Books Ltd", "7.00"),
    ]
    outcome = run([FERN, *others], line(1, "135.60", "FERN BOOKS LTD"))
    assert not outcome.automatic
    [option] = outcome.review[1]
    assert {a.invoice_id for a in option.allocations} == {1, 2}


def test_several_payments_for_one_invoice() -> None:
    lines = [
        line(1, "30.00", "FERN BOOKS LTD", "INV-20519"),
        line(2, "70.00", "J FERN", "INV-20519"),
    ]
    outcome = run([FERN], *lines)
    assert automatic_rule(outcome) == "many_payments"
    assert outcome.automatic[0].line_ids == (1, 2)


def test_a_first_part_is_only_proposed() -> None:
    outcome = run([FERN], line(1, "30.00", "FERN BOOKS LTD", "INV-20519"))
    assert outcome.review[1][0].allocated() == eur("30.00")


SALES = [
    invoice(1, "W-1", "Web order 1", "100.00", batch="PO-5510"),
    invoice(2, "W-2", "Web order 2", "50.00", batch="PO-5510"),
]


def test_payout_net_of_the_agreed_fee() -> None:
    # 2.9 % of 150.00 is 4.35, plus 0.30 for each of two sales
    outcome = run(SALES, line(1, "145.05", "PAYLANE", "PAYOUT PO-5510"))
    assert automatic_rule(outcome) == "payout_net_of_fee"
    fee = [a.amount for a in outcome.automatic[0].allocations if a.account is Account.FEES]
    assert fee == [eur("-4.95")]


def test_payout_with_another_fee_needs_a_person() -> None:
    assert not run(SALES, line(1, "143.00", "PAYLANE", "PAYOUT PO-5510")).automatic


def test_small_difference_goes_to_the_differences_account() -> None:
    outcome = run([FERN], line(1, "99.96", "FERN BOOKS LTD", "INV-20519"))
    assert automatic_rule(outcome) == "small_difference"
    assert outcome.automatic[0].allocations[1].account is Account.DIFFERENCES
    assert outcome.automatic[0].allocations[1].amount == eur("-0.04")


def test_a_difference_that_is_large_for_the_invoice_needs_a_person() -> None:
    tiny = invoice(1, "INV-20519", "Fern Books Ltd", "0.60")
    assert not run([tiny], line(1, "0.20", "FERN BOOKS LTD", "INV-20519")).automatic


def test_the_second_payment_is_a_duplicate() -> None:
    lines = [
        line(1, "100.00", "FERN BOOKS LTD", "INV-20519", day=2),
        line(2, "100.00", "FERN BOOKS LTD", "INV-20519", day=16),
    ]
    outcome = run([FERN], *lines)
    assert outcome.automatic[0].line_ids == (1,)
    assert outcome.review[2][0].rule == "duplicate_payment"


@pytest.mark.parametrize(
    ("text", "rule", "account"),
    [
        ("REFUND INV-20519", "refund", Account.REFUNDS),
        ("CHARGEBACK INV-20519", "chargeback", Account.RECEIVABLES),
        ("", "refund", Account.REFUNDS),
    ],
)
def test_money_back(text: str, rule: str, account: Account) -> None:
    lines = [
        line(1, "100.00", "FERN BOOKS LTD", "INV-20519", day=2),
        line(2, "-100.00", "FERN BOOKS LTD", text, day=9),
    ]
    [option] = run([FERN], *lines).review[2]
    assert (option.rule, option.allocations[0].account) == (rule, account)


def test_after_a_refusal_the_program_only_proposes() -> None:
    payment = line(1, "100.00", "FERN BOOKS LTD", "INV-20519")
    first = run([FERN], payment).automatic[0]
    same_again = run(
        [FERN], payment, refusals=Refusals(frozenset({first.signature()}), frozenset({1}))
    )
    assert not same_again.automatic
    other_answer = run([FERN], payment, refusals=Refusals(frozenset(), frozenset({1})))
    assert not other_answer.automatic and 1 in other_answer.review


@pytest.mark.parametrize(
    ("bank_line", "reason"),
    [
        (line(1, "-9.00", "CITY WATER"), "Money out to CITY WATER"),
        (line(1, "55.00", "FERN BOOKS LTD", "INV-29999"), "not in the list"),
        (line(1, "555.00", "FERN BOOKS LTD", "INV-20519"), "but pays 555.00 EUR"),
        (line(1, "55.00", "FERN BOOKS LTD"), "No invoice of FERN BOOKS LTD"),
        (line(1, "55.00", "STRANGER"), "not a customer"),
    ],
)
def test_every_exception_has_a_reason_and_a_next_step(bank_line: BankLine, reason: str) -> None:
    explanation = run([FERN], bank_line).exceptions[1]
    assert reason in explanation.reason and explanation.next_step


def test_a_book_holds_one_currency() -> None:
    dollars = BankLine(1, line(1, "1.00").booked_on, Money.of("100.00", "USD"), "", "INV-20519")
    with pytest.raises(CurrencyMismatch):
        book([FERN], [dollars])


def test_benchmark_has_no_wrong_automatic_match() -> None:
    for seed in (1, 2, 3):
        score, _, _ = score_generated(seed, 1_000)
        assert score.count("WRONG") == 0 and score.count("right") > 600
    held_out = score_held_out()
    assert held_out.count("WRONG") == 0 and held_out.lines == 54
