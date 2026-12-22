"""Money: an exact Decimal amount that never forgets its currency."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from ledgermatch.domain.errors import CurrencyMismatch, InvalidRequest

# Digits after the decimal point, from ISO 4217. Every currency not listed here has two.
_WITHOUT_CENTS = (
    "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW",
    "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
)  # fmt: skip
_THREE_DIGITS = ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND")
_DIGITS = dict.fromkeys(_WITHOUT_CENTS, 0) | dict.fromkeys(_THREE_DIGITS, 3)


_MOST_DIGITS = 20  # nothing real comes near, and Decimal still counts exactly here
# Ten billion in cents. Nine million such amounts still fit into the database's sums.
_LARGEST_MINOR = 10**12


def digits_of(currency: str) -> int:
    """How many decimals a currency has. Example: EUR has 2, JPY has 0."""
    return _DIGITS.get(currency, 2)


@dataclass(frozen=True, slots=True)
class Money:
    """An amount in one currency. Example: Money(Decimal("10.50"), "EUR")."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise TypeError(f"Money needs a Decimal, not {type(self.amount).__name__}")
        if not self.amount.is_finite():
            raise ValueError("Money must be a finite number")
        if self.amount.adjusted() >= _MOST_DIGITS:
            raise ValueError("the amount is too large")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise ValueError(f"Not a currency code: {self.currency[:20]!r}")
        if self.amount != round(self.amount, digits_of(self.currency)):
            raise ValueError(f"{self.amount} has more decimals than {self.currency} allows")

    @classmethod
    def of(cls, amount: str, currency: str) -> Money:
        """Read an amount from text. Example: Money.of("10.50", "EUR")."""
        return cls(Decimal(amount), currency)

    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(Decimal(0), currency)

    @classmethod
    def from_minor(cls, minor: int, currency: str) -> Money:
        """Build from whole cents. Example: 1050 cents of EUR is 10.50 EUR."""
        return cls(Decimal(minor).scaleb(-digits_of(currency)), currency)

    def to_minor(self) -> int:
        """The amount in whole cents. Example: 10.50 EUR is 1050."""
        return int(self.amount.scaleb(digits_of(self.currency)))

    def _same_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatch(f"Cannot combine {self.currency} with {other.currency}")

    def __add__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.amount - other.amount, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __abs__(self) -> Money:
        return Money(abs(self.amount), self.currency)

    def __lt__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.amount < other.amount

    def __le__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.amount <= other.amount

    def is_zero(self) -> bool:
        return self.amount == 0

    def __str__(self) -> str:
        return f"{self.amount:,.{digits_of(self.currency)}f} {self.currency}"


def total(amounts: Iterable[Money], currency: str) -> Money:
    """Add up amounts of one currency. Example: 10 EUR and 5 EUR make 15 EUR."""
    result = Money.zero(currency)
    for amount in amounts:
        result = result + amount
    return result


def check_size(*amounts: Money) -> None:
    """Refuse an amount from outside that is absurdly large. Example: 90,000,000,000,000.00."""
    for amount in amounts:
        if abs(amount.to_minor()) > _LARGEST_MINOR:
            raise InvalidRequest(f"The amount {amount} is too large for these books")
