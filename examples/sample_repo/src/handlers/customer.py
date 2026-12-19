from src.api_client import fetch_customer, list_customers
from src.models.customer import Customer


def get_customer(customer_id: str) -> Customer:
    """Build customer model from API response."""
    response = fetch_customer(customer_id)
    return Customer(user_id=response["user_id"], email=response["email"])


def customer_ids() -> list[str]:
    return [c.get("user_id") for c in list_customers()]
