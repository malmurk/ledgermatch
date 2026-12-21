"""The database tables. docs/HOW-IT-WORKS.md draws how they relate.

Money is stored as whole cents in an integer column. SQLite has no exact decimal type, and
integers add up exactly in every database. Times are UTC text in ISO format.
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "pk": "pk_%(table_name)s",
    }
)

users = Table(
    "users",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(100), nullable=False, unique=True),
    Column("role", String(20), nullable=False),
    Column("password_hash", String(200), nullable=False, server_default=""),  # empty: no sign-in
)

# Only the hash of the cookie is stored, so a stolen copy of the database opens no session.
sessions = Table(
    "sessions",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False, index=True),
    Column("bank_account_id", ForeignKey("bank_accounts.id")),  # the account on the screen
    Column("expires_at", String(32), nullable=False),
)

# Sign-in tries and uploads of the last hour, for the rate limits.
attempts = Table(
    "attempts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("key", String(255), nullable=False),
    Column("at", String(32), nullable=False),
    Index("ix_attempts_key", "key", "at"),
)

# A link with which a person chooses a password. Only its hash is stored, and it works once.
password_links = Table(
    "password_links",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False, index=True),
    Column("expires_at", String(32), nullable=False),
)

# A file between "show me what is in it" and "import it".
uploads = Table(
    "uploads",
    metadata,
    Column("id", String(43), primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False, index=True),
    Column("kind", String(20), nullable=False),  # statement or invoices
    Column("filename", String(255), nullable=False),
    Column("content", LargeBinary, nullable=False),
    Column("options", JSON, nullable=False),
    Column("created_at", String(32), nullable=False),
)

bank_accounts = Table(
    "bank_accounts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(100), nullable=False, unique=True),
    Column("identifier", String(64), nullable=False, unique=True),  # IBAN or account number
    Column("currency", String(3), nullable=False),
)

column_profiles = Table(
    "column_profiles",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(100), nullable=False, unique=True),
    Column("settings", JSON, nullable=False),
)

statements = Table(
    "statements",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("bank_account_id", ForeignKey("bank_accounts.id"), nullable=False, index=True),
    Column("source", String(255), nullable=False),
    Column("first_day", Date, nullable=False),
    Column("last_day", Date, nullable=False),
    Column("opening_minor", BigInteger, nullable=False),
    Column("closing_minor", BigInteger, nullable=False),
    Column("new_lines", Integer, nullable=False),
    Column("imported_by", String(100), nullable=False),
    Column("imported_at", String(32), nullable=False),
)

matches = Table(
    "matches",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("bank_account_id", ForeignKey("bank_accounts.id"), nullable=False),
    Column("rule", String(40), nullable=False),
    Column("confidence", String(20), nullable=False),
    Column("evidence", JSON, nullable=False),
    Column("signature", Text, nullable=False),
    # suggested -> proposed -> posted -> undone, or rejected, or superseded
    Column("status", String(20), nullable=False),
    Column("proposed_by", String(100), nullable=False),
    Column("proposed_at", String(32), nullable=False),
    Column("decided_by", String(100)),
    Column("decided_at", String(32)),
    Index("ix_matches_status", "bank_account_id", "status"),
)

bank_lines = Table(
    "bank_lines",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("bank_account_id", ForeignKey("bank_accounts.id"), nullable=False),
    Column("statement_id", ForeignKey("statements.id"), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("booked_on", Date, nullable=False),
    Column("amount_minor", BigInteger, nullable=False),
    Column("payer", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("match_id", ForeignKey("matches.id")),  # the posted match, or empty
    Column("reason", Text, nullable=False, server_default=""),
    Column("next_step", Text, nullable=False, server_default=""),
    UniqueConstraint("bank_account_id", "fingerprint", name="uq_bank_lines_fingerprint"),
    Index("ix_bank_lines_waiting", "bank_account_id", "match_id", "booked_on"),
    Index("ix_bank_lines_by_day", "bank_account_id", "booked_on", "id"),
)

invoices = Table(
    "invoices",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("number", String(64), nullable=False, unique=True),
    Column("customer", String(255), nullable=False),
    Column("issued_on", Date, nullable=False),
    Column("currency", String(3), nullable=False),
    Column("total_minor", BigInteger, nullable=False),
    Column("open_minor", BigInteger, nullable=False),
    Column("payout_batch", String(64), nullable=False, server_default=""),
    Column("imported_by", String(100), nullable=False, server_default=""),
    # The newest bank line at the time of the import. A line up to this one was there first.
    Column("lines_before", Integer, nullable=False, server_default="0"),
    CheckConstraint("open_minor >= 0 AND open_minor <= total_minor", name="open_in_range"),
    Index("ix_invoices_by_day", "issued_on", "id"),
    Index("ix_invoices_customer", "customer", "open_minor"),
)

match_lines = Table(
    "match_lines",
    metadata,
    Column("match_id", ForeignKey("matches.id"), primary_key=True),
    Column("bank_line_id", ForeignKey("bank_lines.id"), primary_key=True, index=True),
)

match_parts = Table(
    "match_parts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("match_id", ForeignKey("matches.id"), nullable=False, index=True),
    Column("account", String(30), nullable=False),
    Column("amount_minor", BigInteger, nullable=False),
    Column("invoice_id", ForeignKey("invoices.id"), index=True),
)

journal_entries = Table(
    "journal_entries",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("kind", String(20), nullable=False),
    Column("posted_on", Date, nullable=False),
    Column("bank_account_id", ForeignKey("bank_accounts.id")),  # empty for invoices
    Column("match_id", ForeignKey("matches.id"), index=True),
    Column("reverses_id", ForeignKey("journal_entries.id"), unique=True),
    Column("created_by", String(100), nullable=False),
    Column("created_at", String(32), nullable=False),
    Index("ix_journal_entries_posted_on", "bank_account_id", "posted_on"),
)

postings = Table(
    "postings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("entry_id", ForeignKey("journal_entries.id"), nullable=False, index=True),
    Column("account", String(30), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("amount_minor", BigInteger, nullable=False),  # debit positive, credit negative
    Column("invoice_id", ForeignKey("invoices.id"), index=True),
)

# Locks, also those that were taken back. `report` holds the numbers as they were closed.
period_locks = Table(
    "period_locks",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("month", String(7), nullable=False),
    Column("last_day", Date, nullable=False),
    Column("locked_by", String(100), nullable=False),
    Column("locked_at", String(32), nullable=False),
    Column("report", JSON),
    Column("asked_by", String(100)),
    Column("reason", Text),
    Column("reopened_by", String(100)),
    Column("reopened_at", String(32)),
)

audit_records = Table(
    "audit_records",
    metadata,
    Column("seq", Integer, primary_key=True, autoincrement=False),
    Column("at", String(32), nullable=False),
    Column("actor", String(100), nullable=False),
    Column("action", String(40), nullable=False),
    Column("subject", String(100), nullable=False, index=True),
    Column("before", JSON, nullable=False),
    Column("after", JSON, nullable=False),
    Column("previous_hash", String(64), nullable=False, unique=True),
    Column("hash", String(64), nullable=False),
)

# One row. Every change locks it first, so changes happen one after the other.
audit_head = Table(
    "audit_head",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("last_seq", Integer, nullable=False),
    Column("last_hash", String(64), nullable=False),
    Column("last_entry", Integer, nullable=False, server_default="0"),  # sealed up to here
)

APPEND_ONLY = ("journal_entries", "postings", "audit_records")
