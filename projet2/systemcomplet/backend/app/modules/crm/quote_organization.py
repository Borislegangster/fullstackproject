"""Changer le client d'un devis facturé sans modifier les écritures ni transférer les signatures."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.core import audit
from app.core.access import Access
from app.core.errors import BusinessRuleError, Conflict, Forbidden, NotFound
from app.core.files import store_generated
from app.core.security import random_token
from app.core.utils import jsonable, utcnow
from app.modules.billing import service as billing
from app.modules.billing.models import ClientInvoice
from app.modules.crm import service
from app.modules.crm.models import Contact, Contract, Quote
from app.modules.documents import seals
from app.modules.documents.models import QuoteDocumentArchive
from app.modules.finance import payments
from app.modules.finance.models import FundsCall, Payment, PaymentAllocation
from app.modules.identity.models import Organization, UserToken
from app.modules.projects.models import Project
from app.modules.signatures import registry
from app.modules.signatures import service as signing
from app.modules.system.models import StoredFile

PERMISSIONS = (
    "crm:read",
    "crm:write",
    "billing:read",
    "billing:write",
    "billing:validate",
    "finance:read",
    "finance:approve",
)


def can_manage(access: Access, quote: Quote) -> bool:
    return (
        access.p.is_internal
        and access.has(*PERMISSIONS)
        and (not quote.project_id or access.can_access_project(quote.project_id))
    )


def invoices_for(quote: Quote) -> Any:
    return (
        select(ClientInvoice)
        .where(
            ClientInvoice.quote_id == quote.id, ClientInvoice.status != "cancelled", ClientInvoice.deleted_at.is_(None)
        )
        .order_by(ClientInvoice.id)
    )


def _related(db: Session, invoices: list[ClientInvoice], *, lock: bool) -> list[Payment]:
    invoice_ids = [i.id for i in invoices]
    calls = select(FundsCall.id).where(FundsCall.client_invoice_id.in_(invoice_ids))
    targets = or_(
        (PaymentAllocation.target_type == "client_invoice") & PaymentAllocation.target_id.in_(invoice_ids),
        (PaymentAllocation.target_type == "funds_call") & PaymentAllocation.target_id.in_(calls),
    )
    stmt = (
        select(Payment)
        .where(
            Payment.direction == "in",
            Payment.allocations.any(targets),
            Payment.status.not_in(("failed", "cancelled", "rejected")),
        )
        .order_by(Payment.id)
    )
    return list(db.scalars(stmt.with_for_update() if lock else stmt))


def detail(db: Session, access: Access, quote: Quote) -> dict[str, Any]:
    org = db.get(Organization, quote.organization_id) if quote.organization_id else None
    data = {
        "organization_name": org.name if org else None,
        "invoiced": bool(db.scalar(invoices_for(quote).exists().select())),
    }
    if not data["invoiced"] or not can_manage(access, quote):
        return data
    invoices = list(db.scalars(invoices_for(quote)))
    receipts = _related(db, invoices, lock=False)
    if any(d.project_id and not access.can_access_project(d.project_id) for d in [*invoices, *receipts]):
        return data
    history = db.scalars(
        select(QuoteDocumentArchive)
        .where(QuoteDocumentArchive.quote_id == quote.id)
        .order_by(QuoteDocumentArchive.created_at.desc())
    )
    data["organization_change"] = {
        "invoices": [
            {"id": i.id, "number": i.number, "kind": "proforma" if i.status == "draft" else "invoice"} for i in invoices
        ],
        "receipts": [
            {"id": p.id, "number": p.number, "kind": "receipt_ht" if p.original_receipt_file_id else "receipt"}
            for p in receipts
            if p.receipt_file_id
        ],
        "history": [
            {
                "id": a.id,
                "reference": a.verification["number"],
                "kind": a.verification["kind_label"],
                "created_at": a.created_at,
                "organization": a.proof.get("organization_name"),
            }
            for a in history
        ],
    }
    return jsonable(data)


def _store(db: Session, data: bytes, filename: str, purpose: str) -> uuid.UUID:
    return store_generated(
        db,
        data,
        filename=filename,
        mime="application/pdf",
        purpose=purpose,
        classification="confidential",
        signature_artifact=True,
    ).id


def _archive(
    db: Session, quote: Quote, kind: str, entity: Any, file_id: uuid.UUID | None, *, invoice_token: str | None = None
) -> None:
    """L'ancien QR reste vérifiable, même en cas de retour ultérieur au premier client."""
    signable = registry.get(kind)
    row = signing.seal_row(db, signable, entity.id)
    if not file_id:
        # Les devis signés sans envoi et les proformas ont historiquement un PDF rendu à la demande.
        if kind == "proforma" and not row:
            return
        pdf, row = signing.current_pdf(db, signable, entity)
        file_id = _store(db, pdf, f"{entity.number}.pdf", "quotes" if kind == "quote" else "invoices")
    file = db.get(StoredFile, file_id)
    if not row or not file or file.deleted_at:
        raise BusinessRuleError("Le PDF ou son sceau est indisponible. Aucun document n’a été modifié.")
    verification = seals.public_payload(db, row.token)
    if not verification:
        raise BusinessRuleError("Impossible de conserver la preuve du document.")
    archive = QuoteDocumentArchive(
        quote_id=quote.id,
        entity_id=entity.id,
        token=row.token,
        invoice_token=invoice_token,
        file_id=file.id,
        verification={**verification, "sha256": file.checksum_sha256},
        proof=jsonable(
            {
                "organization_id": quote.organization_id,
                "organization_name": row.party,
                "content_hash": row.content_hash,
                **(
                    {
                        "contact_id": quote.contact_id,
                        "acceptance": quote.acceptance_proof,
                        "accepted_at": quote.accepted_at,
                        "accepted_by_name": quote.accepted_by_name,
                        "sent_at": quote.sent_at,
                        "viewed_at": quote.viewed_at,
                    }
                    if kind == "quote"
                    else {}
                ),
            }
        ),
    )
    db.add(archive)
    db.flush()
    for signature in seals.signatures_of(db, kind=kind, entity_id=entity.id):
        signature.archive_id = archive.id
    row.token = random_token(24)
    db.flush()


def change(
    db: Session,
    access: Access,
    quote: Quote,
    *,
    organization_id: uuid.UUID,
    previous_organization_id: uuid.UUID | None,
    contact_id: uuid.UUID | None,
) -> None:
    db.refresh(quote, with_for_update=True)
    if not can_manage(access, quote):
        raise Forbidden("Droits de modification du devis et de ses pièces financières requis.")
    if quote.organization_id != previous_organization_id:
        raise Conflict("L’organisation a déjà changé. Rechargez le devis.")
    if organization_id == quote.organization_id:
        raise BusinessRuleError("Sélectionnez une autre organisation cliente.")
    org = db.get(Organization, organization_id)
    if not org or org.deleted_at or not org.is_active or org.kind != "client":
        raise NotFound("Organisation cliente active introuvable.")
    if contact_id:
        contact = db.get(Contact, contact_id)
        if not contact or contact.deleted_at or contact.organization_id != org.id:
            raise BusinessRuleError("Choisissez un contact de la nouvelle organisation.")
    invoices = list(db.scalars(invoices_for(quote).with_for_update()))
    if not invoices or quote.status not in ("draft", "signed", "sent", "viewed", "accepted"):
        raise BusinessRuleError("Cette action concerne uniquement un devis actif déjà facturé.")
    if db.scalar(
        select(Contract.id).where(
            Contract.quote_id == quote.id, Contract.deleted_at.is_(None), Contract.status != "cancelled"
        )
    ):
        raise BusinessRuleError(
            "Un contrat est rattaché à ce devis. Vérifiez le titulaire du contrat avant de changer de client."
        )
    receipts = _related(db, invoices, lock=True)
    for project_id in {d.project_id for d in [quote, *invoices, *receipts] if d.project_id}:
        access.require_project(project_id)
        project = db.get(Project, project_id)
        if project and project.client_organization_id not in (None, org.id):
            raise BusinessRuleError(
                "L’espace client du projet appartient à une autre organisation. Vérifiez le client du projet."
            )
    for p in receipts:
        if (
            len(p.allocations) != 1
            or p.counterparty_type != "client"
            or p.counterparty_id not in (None, quote.organization_id, *(i.organization_id for i in invoices))
        ):
            raise BusinessRuleError(
                f"Vérifiez le payeur et les affectations du règlement {p.number} avant de changer de client."
            )
    # Les codes et les liens déjà envoyés n'autorisent aucune signature sur les nouvelles éditions.
    ids = [str(d.id) for d in [quote, *invoices, *receipts]]
    db.execute(
        update(UserToken)
        .where(
            UserToken.used_at.is_(None),
            UserToken.expires_at > utcnow(),
            or_(
                (UserToken.purpose == signing.OTP_PURPOSE) & UserToken.payload["entity_id"].as_string().in_(ids),
                (UserToken.purpose == "otp_quote") & (UserToken.payload["quote_id"].as_string() == str(quote.id)),
            ),
        )
        .values(used_at=utcnow())
        .execution_options(synchronize_session=False)
    )

    _archive(db, quote, "quote", quote, quote.pdf_file_id)
    for invoice in invoices:
        if invoice.status == "draft":
            _archive(db, quote, "proforma", invoice, None)
        else:
            _archive(db, quote, "invoice", invoice, invoice.pdf_file_id, invoice_token=invoice.authenticity_token)
    for p in receipts:
        if p.receipt_file_id:
            _archive(db, quote, "receipt_ht" if p.original_receipt_file_id else "receipt", p, p.receipt_file_id)

    # La nouvelle partie doit donner son propre accord. Les preuves précédentes restent dans l'archive.
    quote.organization_id, quote.contact_id = org.id, contact_id
    quote.public_token_hash = quote.accepted_by_name = None
    quote.sent_at = quote.viewed_at = quote.accepted_at = None
    quote.acceptance_proof = {}
    quote.status = "draft"
    quote.pdf_file_id = _store(db, service.quote_pdf(db, quote), f"{quote.number}-r{quote.revision}.pdf", "quotes")
    for invoice in invoices:
        invoice.organization_id = org.id
        if invoice.status == "draft":
            billing.proforma_pdf(db, invoice)
        else:
            invoice.authenticity_token = random_token(24)
            billing.invoice_pdf(db, invoice)
    for p in receipts:
        p.counterparty_id, p.counterparty_label = org.id, org.name
        if p.receipt_file_id:
            payments._receipt(db, p)

    audit.record(
        db,
        family="business",
        module="crm",
        action="CHANGE_ORGANIZATION",
        resource_type="quote",
        resource_id=quote.id,
        project_id=quote.project_id,
        diff={
            "organization_id": [str(previous_organization_id) if previous_organization_id else None, str(org.id)],
            "invoices": [str(i.id) for i in invoices],
            "payments": [str(p.id) for p in receipts],
        },
    )
