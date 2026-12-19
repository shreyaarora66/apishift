from dataclasses import dataclass


@dataclass
class Customer:
    user_id: str
    email: str

    def display(self) -> str:
        return f"{self.user_id} <{self.email}>"
