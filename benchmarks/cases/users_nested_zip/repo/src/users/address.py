"""Mailing addresses, built from Shiply user records."""
from dataclasses import dataclass

from src.users.client import fetch_user


@dataclass
class Address:
    street: str
    city: str
    zip: str

    def label(self) -> str:
        return f"{self.street}, {self.zip} {self.city}"


def address_for(user_id: str) -> Address:
    addr = fetch_user(user_id)["address"]
    return Address(street=addr["street"], city=addr["city"], zip=addr["zip"])
