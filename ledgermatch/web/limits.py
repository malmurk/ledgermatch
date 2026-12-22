"""Limits that protect the server itself: tries for each address, and turns for heavy work.

They are kept in the memory of the program and not in the books, because in the demo every
visitor has books of their own and could get a new count with new books.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import IPv6Address, ip_address, ip_network

from ledgermatch.domain.errors import ServerBusy, TooManyAttempts


def network_of(address: str) -> str:
    """What counts as one address. A home or a server gets a whole /64 of IPv6 addresses.

    Example: 2001:db8:1:2::77 counts as 2001:db8:1:2::/64, and 192.0.2.7 as itself.
    """
    try:
        found = ip_address(address.partition("%")[0])
    except ValueError:
        return address[:64]
    if not isinstance(found, IPv6Address):
        return str(found)
    if found.ipv4_mapped:
        return str(found.ipv4_mapped)
    return str(ip_network((found, 64), strict=False))


class Limits:
    """Counts how often something was done in the last hour, for one address and for everybody."""

    def __init__(self, seconds: float = 3600) -> None:
        self.seconds = seconds
        self._times: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def count(self, what: str, who: str, most: int, most_together: int) -> None:
        """Remember one more, or refuse. A refused one is not counted."""
        with self._lock:
            self._forget_old_ones()
            if len(self._times[what, who]) >= most:
                raise TooManyAttempts("Too many tries from your address. Wait an hour at most")
            if len(self._times[what, ""]) >= most_together:
                raise ServerBusy("Too many visitors do this right now. Try again in some minutes")
            now = time.monotonic()
            self._times[what, who].append(now)
            self._times[what, ""].append(now)

    def _forget_old_ones(self) -> None:
        too_old = time.monotonic() - self.seconds
        for key, times in list(self._times.items()):
            while times and times[0] < too_old:
                times.popleft()
            if not times:
                del self._times[key]


class Turns:
    """Heavy work, a few at once. Whoever waits is served in turn, one at a time each.

    Example: with 30 files from one visitor and one from another, the one is not the 31st.
    """

    def __init__(self, at_once: int, most_waiting: int, seconds: float = 30) -> None:
        self.at_once, self.most_waiting, self.seconds = at_once, most_waiting, seconds
        self._waiting: OrderedDict[str, deque[object]] = OrderedDict()
        self._running: Counter[str] = Counter()
        self._changed = threading.Condition()

    @contextmanager
    def turn(self, who: str) -> Iterator[None]:
        self._wait_for_turn(who)
        try:
            yield
        finally:
            with self._changed:
                del self._running[who]
                self._changed.notify_all()

    def _wait_for_turn(self, who: str) -> None:
        ticket = object()
        with self._changed:
            if len(self._waiting.get(who, ())) >= 3:
                raise TooManyAttempts("Your last ones are not done yet. Wait a moment")
            if sum(map(len, self._waiting.values())) >= self.most_waiting:
                raise ServerBusy("Many visitors wait for this right now. Try again in a minute")
            self._waiting.setdefault(who, deque()).append(ticket)
            is_next = self._changed.wait_for(lambda: self._next() is ticket, self.seconds)
            self._waiting[who].remove(ticket)
            self._waiting.move_to_end(who)  # the others come first now
            if not self._waiting[who]:
                del self._waiting[who]
            if is_next:
                self._running[who] += 1
            self._changed.notify_all()
        if not is_next:
            raise ServerBusy("Many visitors wait for this right now. Try again in a minute")

    def _next(self) -> object:
        if len(self._running) < self.at_once:
            for who, tickets in self._waiting.items():
                if who not in self._running:
                    return tickets[0]
        return None
