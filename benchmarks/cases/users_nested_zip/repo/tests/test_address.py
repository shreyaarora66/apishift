from src.users import address


def test_address_for(monkeypatch):
    user = {"id": "u1", "name": "Ada", "address": {"street": "1 Main St", "city": "Berlin", "zip": "10115"}}
    monkeypatch.setattr(address, "fetch_user", lambda user_id: user)
    assert address.address_for("u1").zip == "10115"
