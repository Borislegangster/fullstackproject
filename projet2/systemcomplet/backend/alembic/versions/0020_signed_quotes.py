"""Distinguer les devis signés par GLOBUS des brouillons avant leur premier envoi."""

from __future__ import annotations

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ne pas réactiver une signature antérieure à la dernière modification du devis.
    op.execute("""
        UPDATE quotes AS q SET status = 'signed'
        WHERE q.status = 'draft' AND q.sent_at IS NULL AND q.deleted_at IS NULL
          AND EXISTS (
              SELECT 1 FROM signatures AS s
              JOIN document_seals AS d ON d.entity_id = s.entity_id AND d.content_hash = s.signed_hash
              JOIN stored_files AS f ON f.id = s.signature_image_file_id AND f.deleted_at IS NULL
              WHERE s.entity_id = q.id AND s.entity_type = 'quote' AND s.party = 'company'
                AND d.kind = 'quote' AND d.entity_type = 'quote' AND d.revoked_at IS NULL
                AND s.signed_at >= q.updated_at
          )
    """)


def downgrade() -> None:
    op.execute("UPDATE quotes SET status = 'draft' WHERE status = 'signed' AND sent_at IS NULL")
