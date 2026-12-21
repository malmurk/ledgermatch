"""A bank statement as read from a file, the check that it adds up, and line fingerprints."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from ledgermatch.domain.errors import StatementRefused
from ledgermatch.domain.money import Money, total


@dataclass(frozen=True, slots=True)
class StatementLine:
    """One line as the bank wrote it. `bank_id` is the bank's own number for it, if any."""

    booked_on: date
    amount: Money
    payer: str
    text: str
    bank_id: str = ""


@dataclass(frozen=True, slots=True)
class Statement:
    """The content of one statement. `account` is empty if the file does not name it."""

    account: str
    first_day: date
    last_day: date
    opening: Money
    closing: Money
    lines: tuple[StatementLine, ...]


def check_adds_up(statement: Statement) -> None:
    """Opening balance plus all lines must equal the closing balance, to the cent.

    Example: 1,000.00 + 250.00 - 40.00 must close at 1,210.00. With a closing balance of
    1,210.01 the statement is refused and the difference of 0.01 is shown.
    """
    lines = total((line.amount for line in statement.lines), statement.opening.currency)
    computed = statement.opening + lines
    difference = statement.closing - computed
    if not difference.is_zero():
        raise StatementRefused(
            f"The statement does not add up. Opening {statement.opening} plus "
            f"{len(statement.lines)} lines of {lines} makes {computed}, but the statement "
            f"closes at {statement.closing}. Difference: {difference}."
        )


def fingerprints(lines: Sequence[StatementLine]) -> list[str]:
    """A stable identity for each line, so that the same line is never stored twice.

    It is a hash of everything the bank says about the line, plus a counter for identical
    lines. Example: two coffees of 3.50 on one day are "... first" and "... second". In an
    overlapping file they are again first and second, so nothing new is stored.
    """
    seen: Counter[str] = Counter()
    result = []
    for line in lines:
        content = json.dumps(
            [
                line.booked_on.isoformat(),
                line.amount.to_minor(),
                line.amount.currency,
                " ".join(line.payer.split()),
                " ".join(line.text.split()),
                line.bank_id,
            ]
        )
        seen[content] += 1
        result.append(hashlib.sha256(f"{content}#{seen[content]}".encode()).hexdigest())
    return result
