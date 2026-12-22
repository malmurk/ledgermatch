"""Opening the database, and the two kinds of transaction the program uses."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, event, select
from sqlalchemy.exc import OperationalError

from ledgermatch.domain.errors import InvalidRequest, ServerBusy
from ledgermatch.tables import audit_head

MIGRATIONS = Path(__file__).parent / "migrations"


class Database:
    """A connection pool. Example: Database("sqlite:///ledgermatch.db")."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.engine = create_engine(url)
        self.is_sqlite = self.engine.dialect.name == "sqlite"
        if self.is_sqlite:
            event.listen(self.engine, "connect", _prepare_sqlite)
            event.listen(self.engine, "begin", _begin_sqlite)

    def upgrade(self) -> None:
        """Create the tables, or bring them to the newest version."""
        config = Config()
        config.set_main_option("script_location", str(MIGRATIONS))
        with self.engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.commit()

    @contextmanager
    def reading(self) -> Iterator[Connection]:
        """A transaction for looking things up. It sees one consistent state."""
        options: dict[str, Any] = {"reading": True}
        if not self.is_sqlite:
            options["isolation_level"] = "REPEATABLE READ"  # SQLite works like this anyway
        with (
            self.engine.connect().execution_options(**options) as connection,
            connection.begin(),
        ):
            yield connection

    @contextmanager
    def writing(self) -> Iterator[Connection]:
        """A transaction for changes: all of them are stored, or none.

        Only one runs at a time. The next one waits here until this one is finished, and
        then sees everything it did. If an exception or a crash ends the block early, the
        database takes back every change made in it.
        """
        try:
            with self.engine.begin() as connection:
                connection.execute(select(audit_head.c.id).with_for_update())
                yield connection
        except OperationalError as error:
            if "database is locked" in str(error.orig):  # waited a minute for the others
                raise ServerBusy("Others write in these books. Try again in a moment") from error
            if "disk is full" not in str(error.orig):
                raise
            raise InvalidRequest("There is no room left in these books. Nothing was stored") from (
                error
            )


def _prepare_sqlite(connection: Any, _record: Any) -> None:
    connection.isolation_level = None  # the program says BEGIN itself, see _begin_sqlite
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute("PRAGMA journal_mode = WAL")  # readers do not wait for the writer
    cursor.execute("PRAGMA busy_timeout = 60000")
    cursor.close()


def _begin_sqlite(connection: Connection) -> None:
    """IMMEDIATE takes the write lock at the start, so two writers never read the same state."""
    reading = connection.get_execution_options().get("reading", False)
    connection.exec_driver_sql("BEGIN" if reading else "BEGIN IMMEDIATE")
