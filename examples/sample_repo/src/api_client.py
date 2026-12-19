"""Thin HTTP client for the Acme Customers API."""
import requests

BASE_URL = "https://api.acme.example/v2"


def fetch_customer(customer_id: str) -> dict:
    resp = requests.get(f"{BASE_URL}/customers/{customer_id}", timeout=10)
    resp.raise_for_status()
    return resp.json()


def list_customers(limit: int = 50) -> list[dict]:
    resp = requests.get(f"{BASE_URL}/customers", params={"limit": limit}, timeout=10)
    resp.raise_for_status()
    return resp.json()


def create_customer(email: str, name: str | None = None) -> dict:
    resp = requests.post(f"{BASE_URL}/customers", json={"email": email, "name": name}, timeout=10)
    resp.raise_for_status()
    return resp.json()
