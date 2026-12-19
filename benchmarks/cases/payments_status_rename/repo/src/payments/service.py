"""Business rules for Paylane payments."""
from src.payments.client import fetch_payment, list_payments


def is_paid(payment: dict) -> bool:
    return payment["status"] == "succeeded"


def payment_status(payment_id: str) -> str:
    return fetch_payment(payment_id).get("status", "unknown")


def failed_payments() -> list[dict]:
    return [p for p in list_payments() if not is_paid(p)]
