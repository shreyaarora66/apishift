"""Nightly reconciliation of Paylane payments against our ledger."""
from src.payments.client import list_payments
from src.payments.fields import AMOUNT, STATUS


def settled_total() -> int:
    return sum(p[AMOUNT] for p in list_payments() if p[STATUS] == "succeeded")
