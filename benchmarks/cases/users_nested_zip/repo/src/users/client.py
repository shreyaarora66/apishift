"""HTTP client for the Shiply Users API."""
import json
import urllib.request

BASE_URL = "https://api.shiply.example/v1"


def fetch_user(user_id: str) -> dict:
    with urllib.request.urlopen(f"{BASE_URL}/users/{user_id}", timeout=10) as resp:
        return json.load(resp)
