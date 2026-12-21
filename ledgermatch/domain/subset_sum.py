"""Which of these invoices add up to the payment? A search with a hard limit."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SubsetSearch:
    """`answers` holds positions in the input. `complete` is False if the limit was hit first."""

    answers: tuple[tuple[int, ...], ...]
    complete: bool
    steps: int


def find_subsets(
    amounts: Sequence[int],
    target: int,
    *,
    min_size: int,
    max_size: int,
    max_steps: int,
    enough_answers: int = 3,
) -> SubsetSearch:
    """Find groups of amounts (in cents) that add up exactly to the target.

    Example: amounts 60, 40, 25 and target 100 give one answer, positions (0, 1).

    How it works: go through the amounts from largest to smallest and for each one
    try "take it", then "leave it". A branch stops early when what is left to find is
    more than everything that remains. The number of branches can double with every
    amount, so the search also counts its steps and gives up at `max_steps`. It stops
    as well after `enough_answers`: two answers already mean that a person must choose.
    """
    order = sorted(range(len(amounts)), key=lambda position: -amounts[position])
    remaining_sum = [0] * (len(order) + 1)
    for index in range(len(order) - 1, -1, -1):
        remaining_sum[index] = remaining_sum[index + 1] + amounts[order[index]]

    answers: list[tuple[int, ...]] = []
    steps = 0
    # Each item on the stack is (next index to look at, amount left to find, positions taken).
    stack: list[tuple[int, int, tuple[int, ...]]] = [(0, target, ())]
    while stack and len(answers) < enough_answers:
        if steps >= max_steps:
            return SubsetSearch(tuple(answers), complete=False, steps=steps)
        steps += 1
        index, left, taken = stack.pop()
        if left == 0:
            if len(taken) >= min_size:
                answers.append(tuple(sorted(taken)))
            continue
        if index == len(order) or len(taken) == max_size or left > remaining_sum[index]:
            continue
        amount = amounts[order[index]]
        stack.append((index + 1, left, taken))  # leave it
        if amount <= left:
            stack.append((index + 1, left - amount, (*taken, order[index])))  # take it
    return SubsetSearch(tuple(answers), complete=True, steps=steps)
