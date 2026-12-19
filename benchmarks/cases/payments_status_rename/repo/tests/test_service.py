from src.payments.service import is_paid


def test_is_paid():
    payment = {"id": "pay_1", "amount": 500, "status": "succeeded"}
    assert is_paid(payment)
