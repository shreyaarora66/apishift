"""HTTP client for the Ledgerly Billing API."""
import json
import urllib.parse
import urllib.request

BASE_URL = "https://api.ledgerly.example/v3"


def _request(method: str, url: str, params: dict | None = None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = resp.read()
    return json.loads(body) if body else None


def list_invoices(limit: int = 50) -> list[dict]:
    return _request("GET", f"{BASE_URL}/invoices", {"limit": limit})


def get_invoice(invoice_id: str) -> dict:
    return _request("GET", f"{BASE_URL}/invoices/{invoice_id}")


def delete_invoice(invoice_id: str) -> None:
    _request("DELETE", f"{BASE_URL}/invoices/{invoice_id}")
