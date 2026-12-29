"""Encaissements clients hors ligne (virement, espèces, chèque, Mobile Money direct) : saisie avec preuve, double
regard (refus d'auto-approbation), appel de fonds partiellement payé puis payé, reçu PDF, visibilité client,
notification, refus d'une saisie et rapprochement bancaire par référence."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from tests.conftest import as_role, drain_outbox
from tests.test_client_portal import _png, _setup
from tests.test_payment_providers import _funds_call

API = "/api/v1"


def _receipt(client: Any, headers: dict[str, str], path: str, *, proof: bool = True, **fields: Any) -> Any:
    data = {"method": "bank_transfer", "value_date": (date.today() - timedelta(days=1)).isoformat(), **fields}
    files = {"proof": ("avis-de-credit.png", _png(), "image/png")} if proof else None
    return client.post(f"{API}{path}", headers=headers, data={k: str(v) for k, v in data.items()}, files=files)


def test_offline_receipt_double_check_to_paid_funds_call(client: Any, db: Any) -> None:
    from app.modules.notifications.models import Notification

    env = _setup(client, db)
    fh = env["fh"]
    _second, fh2 = as_role(client, db, "FINANCE", first_name="Awa", last_name="Ngono")
    call = _funds_call(client, env, amount=1000000)
    path = f"/funds-calls/{call['id']}/payments"

    # Saisie : preuve, référence (hors espèces) et montant ≤ reste dû obligatoires
    assert _receipt(client, fh, path, proof=False, reference="VIR-1", amount=400000).status_code == 422
    no_ref = _receipt(client, fh, path, amount=400000)
    assert no_ref.status_code == 422 and no_ref.json()["error"]["code"] == "REFERENCE_REQUIRED"
    too_much = _receipt(client, fh, path, reference="VIR-1", amount=1500000)
    assert too_much.status_code == 422 and too_much.json()["error"]["code"] == "INVALID_AMOUNT"
    future = _receipt(client, fh, path, reference="VIR-1", value_date=(date.today() + timedelta(days=2)).isoformat())
    assert future.status_code == 422 and future.json()["error"]["code"] == "INVALID_VALUE_DATE"
    assert _receipt(client, env["custh"], path, reference="VIR-1").status_code == 403

    first = _receipt(client, fh, path, reference="VIR-2026-0042", amount=400000, notes="Virement BICEC")
    assert first.status_code == 201, first.text
    first = first.json()
    assert first["status"] == "awaiting_approval" and first["direction"] == "in" and first["provider"] == "manual"
    assert first["value_date"] == (date.today() - timedelta(days=1)).isoformat() and first["proof_file_id"]
    assert first["counterparty_label"] == "Famille Mbappe"
    assert first["allocations"][0]["target_type"] == "funds_call"

    # Le montant en attente d'approbation est réservé ; une même référence n'est pas saisie deux fois
    over = _receipt(client, fh, path, reference="VIR-2026-0050", amount=700000)
    assert over.status_code == 422 and "en attente d'approbation" in over.json()["error"]["message"]
    twin = _receipt(client, fh, path, reference="vir-2026-0042", amount=100000)
    assert twin.status_code == 409 and twin.json()["error"]["code"] == "DUPLICATE_REFERENCE"

    detail = client.get(f"{API}/funds-calls/{call['id']}", headers=fh).json()
    assert Decimal(detail["pending_receipts"]) == Decimal("400000.00") and detail["payments"][0]["number"]
    waiting = client.get(f"{API}/payments", headers=fh2, params={"direction": "in", "status": "awaiting_approval"})
    assert [p["id"] for p in waiting.json()["items"]] == [first["id"]]

    # Non approuvé : invisible pour le client, rien n'est payé
    finances = client.get(f"{API}/client/projects/{env['project']['id']}/finances", headers=env["custh"]).json()
    assert finances["payments"] == [] and Decimal(finances["summary"]["paid"]) == 0

    # Double regard : l'auteur de la saisie ne peut pas approuver ; une seconde personne le peut
    own = client.post(f"{API}/payments/{first['id']}/approve", headers=fh)
    assert own.status_code == 422 and own.json()["error"]["code"] == "SEGREGATION_OF_DUTIES"
    approved = client.post(f"{API}/payments/{first['id']}/approve", headers=fh2)
    assert approved.status_code == 200, approved.text
    approved = approved.json()
    assert approved["status"] == "succeeded" and approved["confirmed_by"] == "manual" and approved["receipt_file_id"]
    assert approved["provider_reference"] == "VIR-2026-0042"
    again = client.post(f"{API}/payments/{first['id']}/approve", headers=fh2)
    assert again.status_code == 422, "approbation unique"
    payment = client.get(f"{API}/payments/{first['id']}", headers=fh).json()
    assert payment["initiated_by_label"] and payment["approved_by_label"] == "Awa Ngono"

    detail = client.get(f"{API}/funds-calls/{call['id']}", headers=fh).json()
    assert detail["status"] == "partially_paid" and Decimal(detail["amount_paid"]) == Decimal("400000.00")
    invoice = client.get(f"{API}/client-invoices/{detail['client_invoice_id']}", headers=fh).json()
    assert invoice["status"] == "partially_paid" and Decimal(invoice["balance_due"]) == Decimal("600000.00")
    assert [p["number"] for p in invoice["payments"]] == [approved["number"]]

    # Le client voit le paiement approuvé et télécharge son reçu
    finances = client.get(f"{API}/client/projects/{env['project']['id']}/finances", headers=env["custh"]).json()
    assert [p["status"] for p in finances["payments"]] == ["succeeded"] and finances["payments"][0]["receipt_url"]
    assert Decimal(finances["summary"]["paid"]) == Decimal("400000.00")
    pdf = client.get(f"{API}/payments/{first['id']}/receipt", headers=env["custh"])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert client.get(f"{API}/payments/{first['id']}/receipt", headers=env["strh"]).status_code in (403, 404)

    # Saisie erronée sur la facture de l'appel : refusée par l'approbateur, la pièce reste due
    via_invoice = f"/client-invoices/{detail['client_invoice_id']}/payments"
    wrong = _receipt(client, fh, via_invoice, method="cheque", reference="CHQ-778812", amount=600000)
    assert wrong.status_code == 201, wrong.text
    wrong = wrong.json()
    assert wrong["allocations"][0]["target_type"] == "funds_call", "imputé sur l'appel de fonds (qui solde la facture)"
    assert client.post(f"{API}/payments/{wrong['id']}/reject", headers=fh2, json={"reason": "x"}).status_code == 422
    rejected = client.post(
        f"{API}/payments/{wrong['id']}/reject", headers=fh2, json={"reason": "Chèque non reçu à la banque"}
    )
    assert rejected.status_code == 200 and rejected.json()["status"] == "cancelled"
    assert client.post(f"{API}/payments/{wrong['id']}/approve", headers=fh2).status_code == 422

    # Solde en espèces (montant omis = reste dû), approuvé par la seconde personne : appel et facture payés
    cash = _receipt(client, fh, via_invoice, method="cash")
    assert cash.status_code == 201, cash.text
    cash = cash.json()
    assert Decimal(cash["amount"]) == Decimal("600000.00") and cash["provider_reference"] is None
    assert client.post(f"{API}/payments/{cash['id']}/approve", headers=fh2).json()["status"] == "succeeded"
    detail = client.get(f"{API}/funds-calls/{call['id']}", headers=fh).json()
    assert detail["status"] == "paid" and Decimal(detail["balance_due"]) == 0
    invoice = client.get(f"{API}/client-invoices/{detail['client_invoice_id']}", headers=fh).json()
    assert invoice["status"] == "paid"
    closed = _receipt(client, fh, path, reference="VIR-2026-0099", amount=1000)
    assert closed.status_code == 422 and closed.json()["error"]["code"] == "NOT_RECEIVABLE"

    finances = client.get(f"{API}/client/projects/{env['project']['id']}/finances", headers=env["custh"]).json()
    assert finances["funds_calls"][0]["status"] == "paid"
    assert Decimal(finances["summary"]["paid"]) == Decimal("1000000.00")
    assert sorted(p["number"] for p in finances["payments"]) == sorted([approved["number"], cash["number"]])
    assert all(p["receipt_url"] for p in finances["payments"])

    # Notification « Paiement reçu » au client pour chaque encaissement approuvé
    drain_outbox()
    received = (
        db.execute(
            select(Notification).where(
                Notification.user_id == env["customer"].id, Notification.event_type == "client_payment.received"
            )
        )
        .scalars()
        .all()
    )
    assert len(received) == 2

    # Rapprochement bancaire : la ligne de relevé est reliée à l'encaissement par sa référence
    account = client.post(f"{API}/bank-accounts", headers=fh, json={"name": "BICEC Douala", "bank_name": "BICEC"})
    assert account.status_code == 201, account.text
    statement = (
        "date;libelle;reference;montant\n"
        f"{(date.today() - timedelta(days=1)).strftime('%d/%m/%Y')};VIR RECU FAMILLE MBAPPE;VIR-2026-0042;400000\n"
    )
    imported = client.post(
        f"{API}/bank-accounts/{account.json()['id']}/import",
        headers=fh,
        files={"file": ("releve.csv", statement.encode(), "text/csv")},
    )
    assert imported.status_code == 200 and imported.json()["matched"] == 1, imported.text
    payment = client.get(f"{API}/payments/{first['id']}", headers=fh).json()
    assert [b["reference"] for b in payment["bank_matches"]] == ["VIR-2026-0042"]


def test_admin_invoices_and_approves_own_offline_receipt(client: Any, db: Any) -> None:
    """Le super administrateur fait tout le circuit seul : facture, validation, saisie du règlement, approbation
    (chaque auto-validation est tracée)."""
    from app.modules.system.models import AuditEvent
    from tests.test_billing import _invoice, _project_and_client

    project, ah, org = _project_and_client(client, db)
    invoice = _invoice(client, ah, project, org)
    validated = client.post(f"{API}/client-invoices/{invoice['id']}/validate", headers=ah)
    assert validated.status_code == 200, validated.text

    receipt = _receipt(client, ah, f"/client-invoices/{invoice['id']}/payments", reference="VIR-ADM-0001")
    assert receipt.status_code == 201, receipt.text
    approved = client.post(f"{API}/payments/{receipt.json()['id']}/approve", headers=ah)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "succeeded"
    assert approved.json()["receipt_balance"]["basis"] == "TTC"
    assert Decimal(approved.json()["amount"]) == Decimal(invoice["total"]) == 1192500
    assert client.get(f"{API}/client-invoices/{invoice['id']}", headers=ah).json()["status"] == "paid"

    traced = {
        e.resource_id
        for e in db.execute(select(AuditEvent).where(AuditEvent.action == "ADMIN_SELF_APPROVAL")).scalars()
    }
    assert {invoice["id"], receipt.json()["id"]} <= traced


@pytest.mark.parametrize("scenario", ["signed", "signed_then_revised", "sent_then_revised"])
def test_quote_invoice_advance_and_balance_s3_failure(client: Any, db: Any, monkeypatch: Any, scenario: str) -> None:
    from unittest.mock import Mock

    from botocore.exceptions import ClientError

    from app.core import storage
    from app.core.config import settings
    from tests.test_signatures import _client_org, _pdf_text, _sign

    _, headers = as_role(client, db, "ADMIN")
    org, contact = _client_org(db)
    s3 = Mock(spec=storage.S3Storage)
    s3.name = "s3"
    s3.put.side_effect = ClientError({"Error": {"Code": "InvalidAccessKeyId"}}, "PutObject")
    monkeypatch.setattr(storage, "_private", s3)
    monkeypatch.setattr(settings, "PRIVATE_STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "SIGNATURE_LOCAL_FALLBACK", True)
    monkeypatch.setattr(settings, "PRIVATE_LOCAL_FALLBACK", True)
    data = {
        "organization_id": str(org.id),
        "contact_id": str(contact.id),
        "title": "Fondations",
        "valid_until": (date.today() - timedelta(days=1)).isoformat(),
        "nature": "travaux",
        "tax_rate": 0,
        "lines": [{"designation": "Fondations", "unit": "u", "quantity": 1, "unit_price": 20000000}],
    }
    q = client.post(f"{API}/crm/quotes", headers=headers, json=data).json()
    path = f"{API}/client-invoices/from-quote/{q['id']}"
    assert client.post(path, headers=headers).status_code == 422
    assert _sign(client, headers, "quote", q["id"], "company").status_code == 200
    quote_path = f"{API}/crm/quotes/{q['id']}"
    options = f"{API}/client-invoices/billable-quotes"
    if scenario == "sent_then_revised":
        assert client.post(quote_path + "/send", headers=headers).status_code == 200
    if scenario != "signed":
        draft = client.post(quote_path + "/revise", headers=headers).json()
        assert draft["status"] == "draft"
        rejected = client.post(f"{API}/client-invoices/from-quote/{draft['id']}", headers=headers)
        assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "QUOTE_SIGNATURE_REQUIRED"
    choices = client.get(options, headers=headers, params={"q": q["number"]}).json()["items"]
    assert [row["id"] for row in choices] == [q["id"]]
    before = client.get(quote_path, headers=headers).json()
    response = client.post(path, headers=headers)
    assert response.status_code == 201, response.text
    inv = response.json()
    assert inv["quote_id"] == q["id"] and Decimal(inv["total"]) == 20000000
    assert inv["collection_basis"] == "HT" and Decimal(inv["collection_total"]) == Decimal(inv["subtotal"])
    assert inv["lines"][0]["designation"] == "Fondations"
    after = client.get(quote_path, headers=headers).json()
    assert after["status"] == before["status"] and after["sent_at"] == before["sent_at"]
    assert not after["accepted_at"]
    assert not client.get(options, headers=headers, params={"q": q["number"]}).json()["items"]
    assert (
        client.patch(f"{API}/client-invoices/{inv['id']}", headers=headers, json={"title": "Autre"}).status_code == 422
    )
    assert client.post(path, headers=headers).status_code == 422
    assert client.put(f"{API}/crm/quotes/{q['id']}", headers=headers, json=data).status_code == 422
    invoice = f"/client-invoices/{inv['id']}"
    assert "PROFORMA" in _pdf_text(client.get(f"{API}{invoice}/pdf", headers=headers).content)
    result = client.post(f"{API}{invoice}/validate", headers=headers)
    assert result.status_code == 200, result.text
    assert q["number"] in _pdf_text(client.get(f"{API}{invoice}/pdf", headers=headers).content)
    first = ""
    original = b""
    for amount, due in [(5000000, 15000000), (15000000, 0)]:
        res = _receipt(client, headers, invoice + "/payments", reference=f"VIR-{amount}", amount=amount)
        assert res.status_code == 201, res.text
        pay = f"{API}/payments/{res.json()['id']}"
        assert client.get(pay + "/receipt", headers=headers).status_code == 404
        approved = client.post(pay + "/approve", headers=headers)
        assert approved.status_code == 200, approved.text
        receipt = client.get(pay + "/receipt", headers=headers)
        text = " ".join(_pdf_text(receipt.content).split())
        assert q["number"] in text and "Reste à payer" in text and "Cumul des paiements" in text, text
        assert "(rév. 1)" in text
        assert "Total HT 20 000 000 FCFA" in text and "TTC" not in text and "TVA" not in text
        assert client.post(pay + "/receipt/rectify-ht", headers=headers).status_code == 422
        assert ("15 000 000 FCFA" if due else "Soldé") in text, text
        detail = client.get(f"{API}{invoice}", headers=headers).json()
        assert Decimal(detail["balance_due"]) == due and detail["payments"][-1]["receipt_available"]
        if due:
            first = pay
            original = receipt.content
        else:
            assert client.get(first + "/receipt", headers=headers).content == original


def test_billing_uses_latest_signed_revision_and_rechecks_signature(client: Any, db: Any) -> None:
    from tests.test_signatures import _client_org, _quote, _sign

    _, headers = as_role(client, db, "ADMIN")
    org, contact = _client_org(db)
    original = _quote(client, headers, org, contact)
    assert _sign(client, headers, "quote", original["id"], "company").status_code == 200
    newer = client.post(f"{API}/crm/quotes/{original['id']}/revise", headers=headers).json()
    assert _sign(client, headers, "quote", newer["id"], "company").status_code == 200
    path = f"{API}/client-invoices/from-quote"
    options = client.get(f"{API}/client-invoices/billable-quotes", headers=headers, params={"q": original["number"]})
    assert [row["id"] for row in options.json()["items"]] == [newer["id"]]
    assert client.post(f"{path}/{original['id']}", headers=headers).status_code == 422
    contact.last_name = "Autre"
    db.commit()
    stale = client.post(f"{path}/{newer['id']}", headers=headers)
    assert stale.status_code == 422 and stale.json()["error"]["code"] == "QUOTE_SIGNATURE_STALE"


def test_engineer_with_signing_rights_can_sign_for_billing_without_sending(client: Any, db: Any) -> None:
    from app.modules.identity.models import Role, RolePermission
    from tests.test_signatures import _client_org, _quote, _sign

    _, admin = as_role(client, db, "ADMIN")
    quote = _quote(client, admin, *_client_org(db))
    engineer = db.scalar(select(Role).where(Role.code == "INGENIEUR"))
    for code in ("crm:read", "signatures:company"):
        if code not in engineer.permission_codes:
            engineer.permissions.append(RolePermission(permission_code=code))
    db.commit()
    _, signer = as_role(client, db, "INGENIEUR")
    assert _sign(client, signer, "quote", quote["id"], "company").status_code == 200
    path = f"{API}/client-invoices/from-quote/{quote['id']}"
    assert client.post(path, headers=signer).status_code == 403
    result = client.post(path, headers=admin)
    assert result.status_code == 201, result.text
    assert result.json()["quote_id"] == quote["id"]
    current = client.get(f"{API}/crm/quotes/{quote['id']}", headers=admin).json()
    assert current["status"] == "signed" and not current["sent_at"] and not current["accepted_at"]


@pytest.mark.parametrize(("discount", "pct"), [(200000, 0), (0, 20)])
def test_discounted_quote_uses_net_amount_only_once(client: Any, db: Any, discount: int, pct: int) -> None:
    from tests.test_signatures import _client_org, _pdf_text, _sign

    _, headers = as_role(client, db, "ADMIN")
    org, _ = _client_org(db)
    data = {
        "organization_id": str(org.id),
        "title": "Gros œuvre",
        "tax_rate": 0,
        "discount_amount": discount,
        "lines": [{"designation": "Travaux", "quantity": 1, "unit_price": 1000000, "discount_pct": pct}],
    }
    quote = client.post(f"{API}/crm/quotes", headers=headers, json=data).json()
    assert _sign(client, headers, "quote", quote["id"], "company").status_code == 200
    invoice = client.post(f"{API}/client-invoices/from-quote/{quote['id']}", headers=headers).json()
    assert invoice["collection_basis"] == "TTC" and Decimal(invoice["collection_total"]) == 800000
    path = f"/client-invoices/{invoice['id']}"
    assert client.post(API + path + "/validate", headers=headers).status_code == 200
    payment = _receipt(client, headers, path + "/payments", method="cash").json()
    assert Decimal(payment["amount"]) == 800000
    pay = f"{API}/payments/{payment['id']}"
    assert client.post(pay + "/approve", headers=headers).status_code == 200
    text = " ".join(_pdf_text(client.get(pay + "/receipt", headers=headers).content).split())
    assert "Montant TTC 800 000 FCFA" in text and "Total HT" not in text
    assert client.post(pay + "/receipt/rectify-ht", headers=headers).status_code == 422


def test_receipt_ht_correction_keeps_original_signature_and_historic_balance(client: Any, db: Any) -> None:
    import uuid

    from app.modules.finance import payments
    from app.modules.finance.models import Payment
    from tests.test_billing import _invoice, _project_and_client
    from tests.test_signatures import _pdf_text, _sign

    project, headers, org = _project_and_client(client, db)
    inv = _invoice(client, headers, project, org, tax_rate=0)
    path = f"/client-invoices/{inv['id']}"
    assert client.post(API + path + "/validate", headers=headers).status_code == 200
    first = _receipt(client, headers, path + "/payments", method="cash", amount=250000).json()
    pay = f"{API}/payments/{first['id']}"
    assert client.post(pay + "/approve", headers=headers).status_code == 200
    initial = client.get(pay + "/receipt", headers=headers).content
    assert "Total HT" in _pdf_text(initial) and "TTC" not in _pdf_text(initial)

    # Reconstituer une édition antérieure, créée avant l'enregistrement de la base HT/TTC.
    payment = db.get(Payment, uuid.UUID(first["id"]))
    payment.receipt_balance = {k: v for k, v in payment.receipt_balance.items() if k != "basis"}
    payments._receipt(db, payment)
    db.commit()
    assert _sign(client, headers, "receipt", first["id"], "company").status_code == 200
    old = client.get(pay + "/receipt", headers=headers).content
    assert "Montant TTC" in _pdf_text(old) and "Signé par" in _pdf_text(old)
    assert client.get(pay, headers=headers).json()["can_rectify_ht"]

    # Un paiement ultérieur ne modifie pas la situation imprimée sur le rectificatif.
    final = _receipt(client, headers, path + "/payments", method="cash").json()
    assert Decimal(final["amount"]) == 750000
    assert client.post(f"{API}/payments/{final['id']}/approve", headers=headers).status_code == 200
    url = pay + "/receipt/rectify-ht"
    _, unauthorized = as_role(client, db, "INGENIEUR")
    assert client.post(url, headers=unauthorized).status_code == 403
    corrected = client.post(url, headers=headers)
    assert corrected.status_code == 200, corrected.text
    assert client.post(url, headers=headers).json() == corrected.json()
    assert not client.get(pay, headers=headers).json()["can_rectify_ht"]
    rectified = client.get(pay + "/receipt", headers=headers).content
    text = " ".join(_pdf_text(rectified).split())
    assert "REÇU DE PAIEMENT" in text and "Total HT 1 000 000 FCFA" in text and "TTC" not in text
    assert "rectific" not in text.casefold() and "Reçu initial" not in text
    assert "Reste à payer 750 000 FCFA" in text and "Signé par" not in text
    assert _sign(client, headers, "receipt_ht", first["id"], "company").status_code == 200
    signed_pdf = client.get(pay + "/receipt", headers=headers).content
    signed_text = " ".join(_pdf_text(signed_pdf).split())
    assert "Signé par" in signed_text and "REÇU DE PAIEMENT" in signed_text
    assert "rectific" not in signed_text.casefold() and "Reçu initial" not in signed_text
    state = client.get(f"{API}/signatures/receipt_ht/{first['id']}", headers=headers).json()
    token = state["verify_url"].rsplit("/", 1)[-1]
    verification = client.get(f"{API}/public/verify/{token}").json()
    assert state["kind_label"] == verification["kind_label"] == verification["title"] == "Reçu de paiement"
    assert client.get(pay + "/receipt?original=true", headers=headers).content == old
    assert client.get(f"{API}/signatures/receipt/{first['id']}/pdf", headers=headers).content == old
    detail = client.get(API + path, headers=headers).json()
    assert len(detail["payments"]) == 2 and Decimal(detail["balance_due"]) == 0
