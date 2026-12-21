"""Alembic entry point. Database.upgrade() passes in the open connection."""

from alembic import context
from sqlalchemy import create_engine

from ledgermatch.tables import metadata


def run() -> None:
    connection = context.config.attributes.get("connection")
    if connection is None:  # called by the alembic command line, with -x url=...
        connection = create_engine(context.get_x_argument(as_dictionary=True)["url"]).connect()
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()


run()
