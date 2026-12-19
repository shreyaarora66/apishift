"""Shipping zone lookup from a Shiply user's address."""
from src.users.client import fetch_user


class Keys:
    ZIP = "zip"


def shipping_zone(user_id: str) -> str:
    addr = fetch_user(user_id)["address"]
    return "EU" if addr[Keys.ZIP].startswith("1") else "US"
