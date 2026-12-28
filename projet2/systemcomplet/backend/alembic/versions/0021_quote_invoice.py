"""Facturation du devis et situation figée à chaque encaissement."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("client_invoices", sa.Column("quote_id", sa.Uuid(), sa.ForeignKey("quotes.id", ondelete="RESTRICT")))
    op.create_index("ix_client_invoices_quote_id", "client_invoices", ["quote_id"])
    op.add_column("payments", sa.Column("receipt_balance", sa.JSON().with_variant(JSONB(), "postgresql")))


def downgrade() -> None:
    op.drop_column("payments", "receipt_balance")
    op.drop_index("ix_client_invoices_quote_id", table_name="client_invoices")
    op.drop_column("client_invoices", "quote_id")
