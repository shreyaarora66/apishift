"""Login sessions for the admin dashboard."""
from dataclasses import dataclass


@dataclass
class Session:
    user_id: int
    token: str


def is_admin(session: Session) -> bool:
    return session.user_id in {1, 2}
