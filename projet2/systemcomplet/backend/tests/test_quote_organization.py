"""Changement de client sur devis déjà facturé et partiellement encaissé."""

import uuid
from decimal import Decimal
from typing import Any

import pytest

from app.modules.billing.models import ClientInvoice
from app.modules.finance import payments
from app.modules.finance.models import Payment
from tests.conftest import as_role
from tests.test_offline_receipts import API, _receipt
from tests.test_signatures import _client_org, _drawing, _party, _pdf_text, _sign


def _setup(client: Any, db: Any) -> tuple[Any, ...]:
    _, h = as_role(client, db, "ADMIN")
    old, contact = _client_org(db)
    new, replacement = _client_org(db)
    new.name = "SCI Horizon"
    db.commit()
    body = {
        "organization_id": str(old.id),
        "contact_id": str(contact.id),
        "title": "Villa",
        "tax_rate": 0,
        "lines": [{"designation": "Fondations", "unit_price": 20000000, "quantity": 1}],
    }
    quote = client.post(f"{API}/crm/quotes", headers=h, json=body).json()
    q = quote["id"]
    assert _sign(client, h, "quote", q, "company").status_code == 200
    inv = client.post(f"{API}/client-invoices/from-quote/{q}", headers=h).json()
    change = {
        "organization_id": str(new.id),
        "previous_organization_id": str(old.id),
        "contact_id": str(replacement.id),
    }
    return h, q, inv["id"], change, body


@pytest.mark.parametrize("ht", [True, False])
def test_change_preserves_signed_editions_and_balance(client: Any, db: Any, ht: bool) -> None:
    h, q, i, change, body = _setup(client, db)
    quote = f"{API}/crm/quotes/{q}"
    invoice = f"/client-invoices/{i}"
    assert client.post(API + invoice + "/validate", headers=h).status_code == 200
    assert _sign(client, h, "invoice", i, "company").status_code == 200
    first = _receipt(client, h, invoice + "/payments", method="cash", amount=5000000).json()
    p = first["id"]
    pay = f"{API}/payments/{p}"
    assert client.post(pay + "/approve", headers=h).status_code == 200
    if ht:
        # Un reçu initial avant la prise en charge HT, puis une réédition HT déjà signée.
        row = db.get(Payment, uuid.UUID(p))
        row.receipt_balance = {k: v for k, v in row.receipt_balance.items() if k != "basis"}
        payments._receipt(db, row)
        db.commit()
        assert _sign(client, h, "receipt", p, "company").status_code == 200
        initial = client.get(pay + "/receipt", headers=h).content
        assert client.post(pay + "/receipt/rectify-ht", headers=h).status_code == 200
    kind = "receipt_ht" if ht else "receipt"
    assert _sign(client, h, kind, p, "company").status_code == 200
    docs = [("quote", q, quote + "/pdf"), ("invoice", i, API + invoice + "/pdf"), (kind, p, pay + "/receipt")]
    tokens = []
    previous = []
    for doc, key, path in docs:
        state = client.get(f"{API}/signatures/{doc}/{key}", headers=h).json()
        tokens.append(state["verify_url"].split("/")[-1])
        previous.append(client.get(path, headers=h).content)
        assert "Signé par" in _pdf_text(previous[-1])
    tokens.append(db.get(ClientInvoice, uuid.UUID(i)).authenticity_token)
    otp = client.post(f"{API}/signatures/quote/{q}/otp", headers=h, json={"party": "company"}).json()

    result = client.patch(quote + "/organization", headers=h, json=change)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["organization_name"] == "SCI Horizon" and data["status"] == "draft"
    assert data["contact_id"] == change["contact_id"]
    assert data["invoiced"] and data["organization_change"]["receipts"][0]["kind"] == kind
    assert client.patch(quote + "/organization", headers=h, json=change).status_code == 409
    assert client.put(quote, headers=h, json=body).status_code == 422
    assert client.post(f"{API}/client-invoices/from-quote/{q}", headers=h).status_code == 422
    invalid = client.post(
        f"{API}/signatures/quote/{q}/sign",
        headers=h,
        json={
            "otp_token": otp["otp_token"],
            "code": otp["test_code"],
            "image": _drawing(7),
            "party": "company",
            "consent": True,
        },
    )
    assert invalid.json()["error"]["code"] == "OTP_EXPIRED"
    archives = data["organization_change"]["history"]
    assert len(archives) == 3
    archived = [client.get(quote + f"/archives/{a['id']}/pdf", headers=h).content for a in archives]
    for pdf in previous[1:]:
        assert pdf in archived
    assert all("Signé par" in _pdf_text(pdf) and "SCI Horizon" not in _pdf_text(pdf) for pdf in archived)
    for token in tokens:
        check = client.get(f"{API}/public/verify/{token}").json()
        assert check["revoked"] and check["status"] == "superseded" and check["signatures"][0]["valid"]
        assert "Horizon" not in str(check)
    for doc, key, path in docs:
        text = _pdf_text(client.get(path, headers=h).content)
        assert "SCI Horizon" in text and "Signé par" not in text and "Mballa" not in text.replace("Jean Mballa", "")
        state = client.get(f"{API}/signatures/{doc}/{key}", headers=h).json()
        assert not _party(state, "company")["signed"]
        assert state["verify_url"].split("/")[-1] not in tokens
        result = _sign(client, h, doc, key, "company")
        assert result.status_code == 200, result.text
        assert "Signé par" in _pdf_text(client.get(path, headers=h).content)
    current = client.get(API + invoice, headers=h).json()
    assert current["organization_id"] == change["organization_id"] and current["status"] == "partially_paid"
    assert len(current["payments"]) == 1 and Decimal(current["balance_due"]) == 15000000
    text = " ".join(_pdf_text(client.get(pay + "/receipt", headers=h).content).split())
    assert "Total HT 20 000 000 FCFA" in text and "Reste à payer 15 000 000 FCFA" in text
    if ht:
        assert client.get(pay + "/receipt?original=true", headers=h).content == initial
    remaining = _receipt(client, h, invoice + "/payments", method="cash").json()
    assert Decimal(remaining["amount"]) == 15000000
    assert str(db.get(Payment, uuid.UUID(remaining["id"])).counterparty_id) == change["organization_id"]


def test_organization_permissions_previous_link_and_proforma(client: Any, db: Any) -> None:
    h, q, i, change, body = _setup(client, db)
    quote = f"{API}/crm/quotes/{q}"
    invoice = f"{API}/client-invoices/{i}"
    url = quote + "/organization"
    _, engineer = as_role(client, db, "INGENIEUR")
    assert client.patch(url, headers=engineer, json=change).status_code == 403
    assert client.patch(url, headers=h, json={**change, "total": 1}).status_code == 422
    assert client.patch(url, headers=h, json={**change, "contact_id": body["contact_id"]}).status_code == 422
    assert client.patch(url, headers=h, json={**change, "organization_id": str(uuid.uuid4())}).status_code == 404
    sent = client.post(quote + "/send", headers=h).json()
    token = sent["public_url"].rsplit("/", 1)[-1]
    public = f"{API}/public/quotes/{token}"
    assert client.get(public).status_code == 200
    assert _sign(client, h, "proforma", i, "company").status_code == 200
    before = client.get(quote + "/pdf", headers=h).content
    result = client.patch(url, headers=h, json={**change, "contact_id": None})
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["contact_id"] is None and not data["has_contact_email"]
    assert client.get(public + "/pdf").status_code == 404
    assert client.post(public + "/otp").status_code == 404
    history = data["organization_change"]["history"]
    assert len(history) == 2
    archived = [quote + f"/archives/{a['id']}/pdf" for a in history]
    assert before in [client.get(path, headers=h).content for path in archived]
    assert client.get(archived[0], headers=engineer).status_code == 404
    new = _pdf_text(client.get(invoice + "/pdf", headers=h).content)
    assert "SCI Horizon" in new and "Signé par" not in new and "PROFORMA" in new
    # Revenir à la première organisation ne doit jamais réactiver sa signature.
    back = client.patch(
        url,
        headers=h,
        json={
            "organization_id": body["organization_id"],
            "previous_organization_id": change["organization_id"],
            "contact_id": body["contact_id"],
        },
    )
    assert back.status_code == 200, back.text
    assert "Signé par" not in _pdf_text(client.get(quote + "/pdf", headers=h).content)
    assert "Signé par" not in _pdf_text(client.get(invoice + "/pdf", headers=h).content)
    assert _sign(client, h, "quote", q, "company").status_code == 200
