ID_FIELD = "user_id"


def to_csv_row(customer: dict) -> str:
    return f'{customer[ID_FIELD]},{customer["email"]}'
