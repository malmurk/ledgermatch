"""Makes a month of bank lines and invoices with a known truth. The same seed gives the same month.

All names are invented by combining words. Each kind of line below plants one problem, and
the truth says which invoices the money really paid.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ledgermatch.domain.money import Money
from ledgermatch.domain.records import FeeSchedule
from ledgermatch.domain.statement import StatementLine
from ledgermatch.importers.invoices import NewInvoice

CURRENCY = "EUR"
PROCESSOR = FeeSchedule("Paylane", Decimal("2.9"), Decimal("0.30"))
_CENT = Decimal("0.01")
_FIRST = (
    "Amber Birch Cedar Copper Coral Crystal Dawn Echo Ember Falcon Fern Flint Forest Frost Garnet "
    "Golden Granite Harbour Hazel Heron Indigo Iris Ivory Jade Juniper Lark Linden Lunar Maple "
    "Meadow Mill Moss North Oak Ocean Olive Onyx Opal Orchard Pearl Pine Quartz Raven River Rowan "
    "Ruby Sable Silver Slate Solar Stone Summit Thistle Tidal Umber Velvet Violet Willow Winter Zephyr"
).split()
_SECOND = (
    "Bakery Books Carpets Ceramics Clinic Coffee Cycles Dance Dental Design Electric Events Fabrics "
    "Films Fitness Flowers Foods Furniture Games Garage Gardens Glass Hotel Interiors Joinery Kitchens "
    "Labs Lighting Logistics Marine Media Motors Music Optics Outdoor Paper Pets Photo Plumbing Print "
    "Roofing School Shoes Sports Stables Studio Supplies Tailors Tiles Tools Toys Travel Wines Works"
).split()
_FORMS = ("Ltd", "GmbH", "LLC", "")
_PRICES = ("29.00", "49.00", "99.00", "120.00", "250.00")


@dataclass(frozen=True, slots=True)
class Truth:
    """`settles`: the invoices really paid. `ask`: the line does not prove it, so ask a person."""

    problem: str
    settles: frozenset[str]
    ask: bool


@dataclass(slots=True)
class Month:
    invoices: list[NewInvoice] = field(default_factory=list)
    lines: list[tuple[StatementLine, Truth]] = field(default_factory=list)


class Generator:
    """Each method below adds one bank line, or one group of them, to the month."""

    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)
        self.month = Month()
        self.next_number = 100_001
        self.next_batch = 4_001
        self.customers = self._make_customers(3_000)

    def _make_customers(self, count: int) -> list[str]:
        names = [f"{a} {b}" for a in _FIRST for b in _SECOND]
        self.random.shuffle(names)
        return [f"{name} {self.random.choice(_FORMS)}".strip() for name in names[:count]]

    # Building blocks

    def amount(self) -> Decimal:
        """Three in ten invoices have a list price, so equal amounts happen by themselves."""
        if self.random.random() < 0.3:
            return Decimal(self.random.choice(_PRICES))
        return Decimal(self.random.randint(500, 250_000)) * _CENT

    def invoice(
        self, customer: str = "", amount: Decimal | None = None, batch: str = ""
    ) -> NewInvoice:
        made = NewInvoice(
            number=f"INV-{self.next_number}",
            customer=customer or self.random.choice(self.customers),
            issued_on=date(2026, 9, 1) + timedelta(days=self.random.randrange(60)),
            amount=Money(amount or self.amount(), CURRENCY),
            payout_batch=batch,
        )
        self.next_number += 1
        self.month.invoices.append(made)
        return made

    def line(
        self, problem: str, amount: Decimal, payer: str, text: str,
        settles: list[NewInvoice], *, ask: bool = False, day: int = 0,
    ) -> None:  # fmt: skip
        booked_on = date(2026, 11, day or self.random.randint(1, 30))
        bank_line = StatementLine(booked_on, Money(amount, CURRENCY), payer.upper(), text)
        truth = Truth(problem, frozenset(i.number for i in settles), ask)
        self.month.lines.append((bank_line, truth))

    # One method for each kind of line

    def exact(self) -> None:
        i = self.invoice()
        self.line("exact reference", i.amount.amount, i.customer, i.number, [i])

    def exact_in_noise(self) -> None:
        i = self.invoice()
        text = self.random.choice(
            [
                f"SEPA CREDIT /REMI/{i.number.replace('-', ' ')} THANK YOU",
                f"payment {i.number.lower()} order {self.random.randint(1000, 9999)}",
                f"{i.number[4:]}",
            ]
        )
        self.line("reference inside other text", i.amount.amount, i.customer, text, [i])

    def name_only(self) -> None:
        i = self.invoice()
        self.line("name and amount only", i.amount.amount, i.customer, "", [i])

    def typo(self) -> None:
        i = self.invoice()
        digits = list(i.number[4:])
        where = self.random.randrange(1, 5)
        kind = self.random.choice(["swap", "miss", "wrong"])
        if kind == "swap":
            digits[where], digits[where + 1] = digits[where + 1], digits[where]
        elif kind == "miss":
            del digits[where]
        else:
            digits[where] = str((int(digits[where]) + self.random.randint(1, 9)) % 10)
        self.line(
            "typo in the reference", i.amount.amount, i.customer, f"INV-{''.join(digits)}", [i]
        )

    def several_listed(self) -> None:
        first = self.invoice()
        group = [first] + [self.invoice(first.customer) for _ in range(self.random.randint(1, 2))]
        amount = sum((i.amount.amount for i in group), Decimal(0))
        text = ", ".join(i.number for i in group)
        self.line("several invoices, listed", amount, first.customer, text, group)

    def several_not_listed(self) -> None:
        first = self.invoice()
        group = [first] + [self.invoice(first.customer) for _ in range(self.random.randint(1, 2))]
        amount = sum((i.amount.amount for i in group), Decimal(0))
        self.line("several invoices, not listed", amount, first.customer, "", group)

    def paid_in_two(self) -> None:
        i = self.invoice()
        half = (i.amount.amount / 2).quantize(_CENT, ROUND_HALF_UP)
        for part in (half, i.amount.amount - half):
            self.line("invoice paid in two parts", part, i.customer, i.number, [i])

    def payout(self) -> None:
        batch = f"PO-{self.next_batch}"
        self.next_batch += 1
        group = [
            self.invoice(f"Web order {self.next_number}", batch=batch)
            for _ in range(self.random.randint(3, 6))
        ]
        fee = sum(
            (
                (i.amount.amount * PROCESSOR.percent / 100).quantize(_CENT, ROUND_HALF_UP)
                + PROCESSOR.fixed
                for i in group
            ),
            Decimal(0),
        )
        amount = sum((i.amount.amount for i in group), Decimal(0)) - fee
        self.line("payout net of fee", amount, PROCESSOR.company, f"PAYOUT {batch}", group)

    def few_cents_off(self) -> None:
        i = self.invoice()
        gap = Decimal(self.random.randint(1, 5)) * _CENT * self.random.choice([1, -1])
        self.line("a few cents off", i.amount.amount + gap, i.customer, i.number, [i])

    def paid_twice(self) -> None:
        i = self.invoice()
        day = self.random.randint(1, 15)
        self.line("exact reference", i.amount.amount, i.customer, i.number, [i], day=day)
        later = day + self.random.randint(1, 15)
        self.line("paid twice", i.amount.amount, i.customer, i.number, [], ask=True, day=later)

    def money_back(self) -> None:
        i = self.invoice()
        day = self.random.randint(1, 15)
        self.line("exact reference", i.amount.amount, i.customer, i.number, [i], day=day)
        word = self.random.choice(["REFUND", "CHARGEBACK"])
        later = day + self.random.randint(1, 15)
        self.line(
            "refund or chargeback", -i.amount.amount, i.customer, f"{word} {i.number}", [i],
            ask=True, day=later,
        )  # fmt: skip

    def equal_invoices(self) -> None:
        first = self.invoice()
        second = self.invoice(first.customer, first.amount.amount)
        paid = self.random.choice([first, second])
        self.line("two equal invoices", paid.amount.amount, paid.customer, "", [paid], ask=True)

    def first_part(self) -> None:
        i = self.invoice()
        part = (i.amount.amount * Decimal("0.4")).quantize(_CENT, ROUND_HALF_UP)
        self.line("part payment", part, i.customer, i.number, [i], ask=True)

    def stranger(self) -> None:
        """Somebody unknown pays exactly what a customer owes."""
        by_chance = self.random.choice(self.month.invoices).amount.amount
        payer = f"{self.random.choice('ABCDEFGHJKLM')} Quillfeather"
        self.line("unknown payer", by_chance, payer, "deposit", [], ask=True)

    def our_bill(self) -> None:
        payer = self.random.choice(["City Water Utility", "Bank charges", "Office Rent Co"])
        self.line("money out, no invoice", -self.amount(), payer, "monthly bill", [], ask=True)

    def someone_elses_number(self) -> None:
        """The customer copies the number of another customer's invoice."""
        mine, theirs = self.invoice(), self.random.choice(self.month.invoices)
        if theirs.customer == mine.customer:
            theirs = self.invoice()
        self.line(
            "number of another customer", mine.amount.amount, mine.customer, theirs.number, [mine],
            ask=True,
        )  # fmt: skip

    def not_imported(self) -> None:
        """The number is right, but that invoice is missing here. An older equal one is open."""
        old = self.invoice()
        missing = f"INV-{self.next_number}"
        self.next_number += 1
        self.line("invoice not imported", old.amount.amount, old.customer, missing, [], ask=True)

    def namesake(self) -> None:
        """Another company with the same name and another legal form pays the same amount."""
        i = self.invoice()
        base = i.customer.removesuffix(" Ltd").removesuffix(" GmbH").removesuffix(" LLC")
        other = f"{base} {'Ltd' if not i.customer.endswith('Ltd') else 'GmbH'}"
        self.line("company with a similar name", i.amount.amount, other, "", [], ask=True)


# How many times each method runs for 10,000 lines. "exact" fills up the rest.
_PLAN = (
    ("exact_in_noise", 800), ("name_only", 1000), ("typo", 500), ("several_listed", 300),
    ("several_not_listed", 200), ("paid_in_two", 200), ("payout", 100), ("few_cents_off", 250),
    ("paid_twice", 200), ("money_back", 150), ("equal_invoices", 200), ("first_part", 150),
    ("stranger", 200), ("our_bill", 600), ("someone_elses_number", 100), ("not_imported", 100),
    ("namesake", 100),
)  # fmt: skip


def generate(seed: int, size: int = 10_000) -> Month:
    """Make `size` bank lines and at least as many invoices as they need, up to `size`."""
    generator = Generator(seed)
    generator.exact()
    for name, times in _PLAN:
        for _ in range(times * size // 10_000):
            getattr(generator, name)()
    month = generator.month
    while len(month.lines) < size:
        generator.exact()
    while len(month.invoices) < size:
        generator.invoice()  # never paid
    generator.random.shuffle(month.lines)
    month.lines.sort(key=lambda pair: pair[0].booked_on)
    return month
