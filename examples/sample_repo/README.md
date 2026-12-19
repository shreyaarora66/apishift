# Sample repo (fake)

A small, made-up codebase that calls the Acme Customers API (v2.3.0).
APIShift scans it to find code affected by the v2.4.0 change (`user_id` -> `customer_id`).

Planted cases:

| File | Case | Really affected? |
|---|---|---|
| `src/handlers/customer.py` | reads `response["user_id"]`, `.get("user_id")` | Yes |
| `src/models/customer.py` | `Customer.user_id` model field | Yes |
| `tests/test_customer_api.py` | test fixture and assertion use `"user_id"` | Yes |
| `src/reports/export.py` | reads via a constant `ID_FIELD = "user_id"` | Yes (hidden) |
| `src/auth/session.py` | `Session.user_id`: our own login system | **No** (false alarm) |
| `src/api_client.py` | calls the endpoints | Only if an endpoint changes |
