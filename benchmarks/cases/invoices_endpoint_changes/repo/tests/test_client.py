from src.billing import client


def test_delete_invoice_sends_delete(monkeypatch):
    calls = []
    monkeypatch.setattr(client, "_request", lambda method, url, params=None: calls.append((method, url)))
    client.delete_invoice("inv_1")
    assert calls == [("DELETE", "https://api.ledgerly.example/v3/invoices/inv_1")]
