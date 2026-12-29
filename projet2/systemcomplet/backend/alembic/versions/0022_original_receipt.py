"""Conserver le reçu initial lorsqu'un rectificatif HT est émis."""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "payments",
        sa.Column("original_receipt_file_id", sa.Uuid(), sa.ForeignKey("stored_files.id", ondelete="RESTRICT")),
    )


def downgrade() -> None:
    op.drop_column("payments", "original_receipt_file_id")
