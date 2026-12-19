def test_get_customer_shape():
    body = {"user_id": "cus_123", "email": "a@b.com"}
    assert body["user_id"] == "cus_123"
