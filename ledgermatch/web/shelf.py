"""The books of the demo: every visitor gets a copy of their own, and nobody sees another's.

A cookie with a secret says which copy belongs to a browser. Copies that nobody used for a while
are removed. When the shelf is full, somebody who has been away for some minutes gives up the place,
or else the network that holds the most places. If there is neither, a new visitor is told so.
"""

from __future__ import annotations

import secrets
import shutil
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import event

from ledgermatch.database import Database
from ledgermatch.domain.errors import ServerBusy, TooManyAttempts
from ledgermatch.importers.reader import Content

MOST_COPIES = 60
MOST_EACH = 8  # for one address, behind which a whole office may sit
MOST_BYTES = 20_000_000  # for one copy
MOST_AT_ONCE = 10  # requests in one copy. Each holds a thread, and a connection of the pool of 15
_KEPT = 2  # places of one network that nobody takes away while they are in use
_PAGE_BYTES = 4096
_AWAY_SECONDS = 600  # who was away this long gives up the place when others need it
_LONGEST_SECONDS = 12 * 3600


@dataclass(slots=True)
class Books:
    path: Path
    database: Database
    network: str
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    started: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)  # the last page of a signed-in person
    requests: int = 1  # how many read or write in them right now
    # The last file that was read for a preview, or why it was refused, so it is read only once.
    reading: tuple[object, Content | str] | None = None


class Shelf:
    def __init__(
        self, template: Path, folder: Path, minutes: int,
        most: int = MOST_COPIES, most_each: int = MOST_EACH,
    ) -> None:  # fmt: skip
        self.template, self.folder, self.minutes = template, folder, minutes
        self.most, self.most_each = most, most_each
        self.away_seconds: float = min(_AWAY_SECONDS, minutes * 60)
        self._books: dict[str, Books] = {}
        self._made = 0
        self._to_delete: set[Path] = set()
        self._lock = threading.Lock()

    def take(self, token: str) -> Books | None:
        """The books of a visitor for one request. Give them back afterwards."""
        with self._lock:
            books = self._books.get(token)
            if books is not None and self._is_over(books):
                self._remove(books)
                return None
            if books is not None:
                if books.requests >= MOST_AT_ONCE:
                    raise TooManyAttempts(
                        "Too many pages at once. Wait a moment and load it again."
                    )
                books.requests += 1
            return books

    def give_back(self, books: Books) -> None:
        with self._lock:
            books.requests -= 1
            if books.requests == 0 and books.token not in self._books:  # taken away meanwhile
                books.database.engine.dispose()
                self._delete(books.path)

    def start(self, network: str) -> Books:
        """A fresh copy for a new visitor, or a refusal if there is no place."""
        with self._lock:
            self._remove_old()
            theirs = [b for b in self._books.values() if b.network == network]
            if len(theirs) >= self.most_each and not self._make_room(theirs):
                raise ServerBusy(
                    f"There are {self.most_each} demos from your address already. "
                    "There is room again when one of them is not used for some minutes"
                )
            everybody = list(self._books.values())
            if len(everybody) >= self.most and not (
                self._make_room(everybody) or self._take_from_the_largest(everybody)
            ):
                raise ServerBusy(
                    "The demo is full: every place is in use. There is room again when somebody "
                    "leaves, which usually takes some minutes. Then try again"
                )
            self._made += 1
            path = self.folder / f"visitor-{self._made}.db"
            shutil.copy(self.template, path)
            database = Database(f"sqlite:///{path}")
            event.listen(database.engine, "connect", _limit_size)
            books = Books(path, database, network)
            self._books[books.token] = books
            return books

    def clear_out(self) -> None:
        """Remove the copies that nobody used for a while. Runs once a minute."""
        with self._lock:
            self._remove_old()

    def start_over(self) -> None:
        """Remove every copy. All visitors begin again with fresh books."""
        with self._lock:
            for books in list(self._books.values()):
                self._remove(books)

    def newest(self) -> Books:
        """The books of the last visitor who came, for tests and scripts."""
        with self._lock:
            return list(self._books.values())[-1]

    def __len__(self) -> int:
        with self._lock:
            return len(self._books)

    # All of these run with the lock held

    def _is_over(self, books: Books) -> bool:
        now = time.monotonic()
        idle, age = now - books.last_used, now - books.started
        return books.requests == 0 and (idle > self.minutes * 60 or age > _LONGEST_SECONDS)

    def _remove_old(self) -> None:
        for books in list(self._books.values()):
            if self._is_over(books):
                self._remove(books)
        for path in list(self._to_delete):  # still open somewhere the last time
            self._delete(path)

    def _make_room(self, among: list[Books]) -> bool:
        """Remove the books of whoever has been away the longest, if that is long enough."""
        idle = [b for b in among if b.requests == 0]
        longest = min(idle, key=lambda b: b.last_used, default=None)
        if longest is None or time.monotonic() - longest.last_used < self.away_seconds:
            return False
        self._remove(longest)
        return True

    def _take_from_the_largest(self, everybody: list[Books]) -> bool:
        """The network with the most places gives up the one that was idle the longest.

        Otherwise a few networks could hold every place for hours with a click now and then. An
        open request does not protect a place here, because it costs nothing to keep one open.
        """
        places = Counter(b.network for b in everybody)
        largest = max(places.values())
        if largest <= _KEPT:
            return False
        theirs = [b for b in everybody if places[b.network] == largest]
        self._remove(min(theirs, key=lambda b: (b.requests > 0, b.last_used)))
        return True

    def _remove(self, books: Books) -> None:
        del self._books[books.token]
        books.database.engine.dispose()
        self._delete(books.path)

    def _delete(self, path: Path) -> None:
        self._to_delete.discard(path)
        for ending in ("-wal", "-shm", ""):
            try:
                path.with_name(path.name + ending).unlink(missing_ok=True)
            except OSError:
                self._to_delete.add(path)


def _limit_size(connection: Any, _record: Any) -> None:
    connection.execute(f"PRAGMA max_page_count = {MOST_BYTES // _PAGE_BYTES}")
