"""Conserver les éditions antérieures lors d'un changement d'organisation sur un devis."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quote_document_archives",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("quote_id", sa.Uuid(), sa.ForeignKey("quotes.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("file_id", sa.Uuid(), sa.ForeignKey("stored_files.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("token", sa.String(64), nullable=False, unique=True),
        sa.Column("invoice_token", sa.String(64), unique=True),
        sa.Column("verification", postgresql.JSONB(), nullable=False),
        sa.Column("proof", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.add_column(
        "signatures",
        sa.Column("archive_id", sa.Uuid(), sa.ForeignKey("quote_document_archives.id", ondelete="RESTRICT")),
    )


def downgrade() -> None:
    op.drop_column("signatures", "archive_id")
    op.drop_table("quote_document_archives")
