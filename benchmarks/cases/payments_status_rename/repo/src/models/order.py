"""Orders in our own database."""
from dataclasses import dataclass


@dataclass
class Order:
    id: int
    status: str  # "open", "shipped" or "cancelled"

    def is_open(self) -> bool:
        return self.status == "open"
