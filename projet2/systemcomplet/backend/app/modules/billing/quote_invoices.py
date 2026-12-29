"""Devis facturables, y compris la dernière version signée avant une révision en brouillon."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.access import Access
from app.core.errors import BusinessRuleError, NotFound
from app.modules.billing.models import ClientInvoice
from app.modules.crm.models import Quote
from app.modules.crm.service import quote_document
from app.modules.documents.models import DocumentSeal, Signature
from app.modules.system.models import StoredFile

ISSUED = ("sent", "viewed", "accepted")


def _invoice_for(number: Any) -> Select[Any]:
    source = aliased(Quote)
    return (
        select(ClientInvoice.number)
        .join(source, source.id == ClientInvoice.quote_id)
        .where(source.number == number, ClientInvoice.status != "cancelled", ClientInvoice.deleted_at.is_(None))
    )


def _company_signature() -> Select[Any]:
    return (
        select(Signature.signed_hash)
        .join(DocumentSeal, DocumentSeal.entity_id == Signature.entity_id)
        .join(StoredFile, StoredFile.id == Signature.signature_image_file_id)
        .where(
            Signature.entity_type == "quote",
            Signature.entity_id == Quote.id,
            Signature.archive_id.is_(None),
            Signature.party == "company",
            DocumentSeal.kind == "quote",
            DocumentSeal.entity_type == "quote",
            DocumentSeal.revoked_at.is_(None),
            DocumentSeal.content_hash == Signature.signed_hash,
            StoredFile.deleted_at.is_(None),
        )
        .correlate(Quote)
    )


def billable_quotes() -> Select[tuple[Quote]]:
    # Le CRM classe immédiatement la version précédente comme remplacée, même si sa
    # remplaçante n'est qu'un brouillon. Une révision déjà engagée prime toujours.
    newer = aliased(Quote)
    later = select(newer.id).where(
        newer.number == Quote.number, newer.revision > Quote.revision, newer.deleted_at.is_(None)
    )
    pending_revision = and_(
        Quote.status == "superseded",
        later.where(newer.status == "draft").exists(),
        ~later.where(newer.status != "draft").exists(),
    )
    return select(Quote).where(
        Quote.deleted_at.is_(None),
        Quote.total > 0,
        Quote.rejected_at.is_(None),
        or_(Quote.organization_id.is_not(None), Quote.project_id.is_not(None)),
        ~_invoice_for(Quote.number).exists(),
        or_(
            Quote.status.in_(ISSUED),
            and_(or_(Quote.status.in_(("signed", "draft")), pending_revision), _company_signature().exists()),
        ),
    )


def for_invoice(db: Session, access: Access, quote_id: uuid.UUID) -> Quote:
    # Deux demandes portant sur des versions différentes ne doivent pas facturer deux fois le même devis.
    number = select(Quote.number).where(Quote.id == quote_id, Quote.deleted_at.is_(None)).scalar_subquery()
    versions = db.scalars(select(Quote).where(Quote.number == number).order_by(Quote.id).with_for_update()).all()
    quote = next((q for q in versions if q.id == quote_id and q.deleted_at is None), None)
    if quote is None:
        raise NotFound("Devis introuvable")
    if quote.project_id:
        access.require_project(quote.project_id)
    existing = db.scalar(_invoice_for(quote.number))
    if existing:
        raise BusinessRuleError(f"Ce devis a déjà une facture ({existing}). Ouvrez-la pour enregistrer le règlement.")
    if quote.total <= 0:
        raise BusinessRuleError("Le montant TTC du devis doit être positif.")
    if not quote.organization_id and not quote.project_id:
        raise BusinessRuleError("Associez le devis à un client ou à un projet avant de facturer.")
    eligible = billable_quotes().where(Quote.id == quote.id)
    if not db.scalar(eligible.exists().select()):
        if quote.status == "draft":
            raise BusinessRuleError(
                "Cette révision est en brouillon. Sélectionnez la version signée ou faites signer celle-ci par GLOBUS.",
                code="QUOTE_SIGNATURE_REQUIRED",
            )
        raise BusinessRuleError(
            "Cette version du devis ne peut plus être facturée. Vérifiez la révision et sa signature dans le CRM.",
            code="QUOTE_NOT_BILLABLE",
        )
    if quote.status not in ISSUED:
        # Contrôler le contenu actuel sans toucher à la signature, au PDF ou à la date d’envoi.
        doc, _ = quote_document(db, quote)
        signature = _company_signature().where(Quote.id == quote.id, Signature.signed_hash == doc.fingerprint())
        if not db.scalar(signature.exists().select()):
            raise BusinessRuleError(
                "Le contenu du devis a changé. Faites signer la version à jour avant de la facturer.",
                code="QUOTE_SIGNATURE_STALE",
            )
    return quote
