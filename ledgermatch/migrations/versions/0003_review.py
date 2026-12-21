"""reopening a month, password links, who imported an invoice, stricter append-only tables"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

# The columns that INSERT OR REPLACE uses to find the row it would remove.
_KEYS = {
    "journal_entries": ("id", "reverses_id"),
    "postings": ("id",),
    "audit_records": ("seq", "previous_hash"),
}


def upgrade() -> None:
    op.create_table(
        "password_links",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.String(length=32), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_password_links_user_id"),
        sa.PrimaryKeyConstraint("token_hash", name="pk_password_links"),
    )
    op.create_index("ix_password_links_user_id", "password_links", ["user_id"])

    with op.batch_alter_table("period_locks") as batch:
        batch.drop_constraint("uq_period_locks_month", type_="unique")
        batch.add_column(sa.Column("report", sa.JSON()))
        batch.add_column(sa.Column("asked_by", sa.String(length=100)))
        batch.add_column(sa.Column("reason", sa.Text()))
        batch.add_column(sa.Column("reopened_by", sa.String(length=100)))
        batch.add_column(sa.Column("reopened_at", sa.String(length=32)))

    op.add_column(
        "audit_head", sa.Column("last_entry", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "invoices",
        sa.Column("imported_by", sa.String(length=100), nullable=False, server_default=""),
    )
    op.add_column(
        "invoices", sa.Column("lines_before", sa.Integer(), nullable=False, server_default="0")
    )
    # Invoices that are there already: the ledger knows who imported them and when.
    entry = (
        "SELECT {} FROM journal_entries e JOIN postings p ON p.entry_id = e.id "
        "WHERE p.invoice_id = invoices.id AND e.kind = 'invoice' AND p.account = 'sales'"
    )
    op.execute(f"UPDATE invoices SET imported_by = COALESCE(({entry.format('e.created_by')}), '')")
    op.execute(
        "UPDATE invoices SET lines_before = COALESCE((SELECT MAX(b.id) FROM bank_lines b "
        "JOIN statements s ON s.id = b.statement_id "
        f"WHERE s.imported_at <= ({entry.format('e.created_at')})), 0)"
    )

    if op.get_bind().dialect.name == "sqlite":
        for table, keys in _KEYS.items():
            same = " OR ".join(f"{key} = NEW.{key}" for key in keys)
            op.execute(
                f"CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table} "
                f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {same}) "
                f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
            )


def downgrade() -> None:
    raise NotImplementedError("Restore a backup instead")
