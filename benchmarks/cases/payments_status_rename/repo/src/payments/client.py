"""HTTP client for the Paylane Payments API."""
import json
import urllib.request

BASE_URL = "https://api.paylane.example/v1"


def _get(url: str):
    with urllib.request.urlopen(url, timeout=10) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Paylane returned HTTP {resp.status}")
        return json.load(resp)


def fetch_payment(payment_id: str) -> dict:
    return _get(f"{BASE_URL}/payments/{payment_id}")


def list_payments() -> list[dict]:
    return _get(f"{BASE_URL}/payments")
