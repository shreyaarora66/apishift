"""Exports invoices to the finance data warehouse every hour."""
from src.billing.client import BASE_URL, _request


def fetch_for_export() -> list[dict]:
    return _request("GET", BASE_URL + "/invoices", {"currency": "EUR", "limit": 500})
