"""A limit on the work of one matching run, counted in steps and not in seconds.

Counting makes the answer repeatable: the same books give the same result on a slow machine.
One step is about one comparison.
"""

from __future__ import annotations

LINE_IS_TOO_MUCH = "There is too much to compare this line with, so the program stopped looking."
RUN_IS_OVER = "The run reached its limit before it was done with this line."


class OverLimit(Exception):
    """The rules must stop looking at this line. The message is for the person who takes over."""


class Effort:
    """Counts steps for one question about one line, and for the whole run."""

    def __init__(self, per_line: int = 500_000, per_run: int = 100_000_000) -> None:
        self.per_line, self.per_run = per_line, per_run
        self.line_steps = self.run_steps = 0

    @property
    def is_over(self) -> bool:
        return self.run_steps > self.per_run

    def next_line(self) -> None:
        self.line_steps = 0
        self.spend(0)

    def spend(self, steps: int) -> None:
        """Call it before or right after the work, with about as many steps as it takes."""
        self.line_steps += steps
        self.run_steps += steps
        if self.is_over:
            raise OverLimit(RUN_IS_OVER)
        if self.line_steps > self.per_line:
            raise OverLimit(LINE_IS_TOO_MUCH)
