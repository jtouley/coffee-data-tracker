"""Shared test helpers, moved unchanged from test_app.py so other test modules don't import a test module."""

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from app.auth import User
from app.main import create_app

W = {"X-Requested-With": "test", "X-Expected-User": "owner"}


class HeaderAuth:
    """Tests only: the user named in a header, to act as two people."""

    owner = User("owner", "owner", "owner")

    def user(self, request: Request) -> User | None:
        name = request.headers.get("x-test-user", "owner")
        return User(name, name, "owner" if name == "owner" else "member")


def setup(c: TestClient, headers: dict | None = None, grinder: str = "g1") -> None:
    h = W | (headers or {})
    if headers and "x-test-user" in headers:
        h["X-Expected-User"] = headers["x-test-user"]
    for body in (
        {
            "equipment_id": grinder,
            "kind": "grinder",
            "name": "DF64 V2",
            "scale_min": 0,
            "scale_max": 90,
            "scale_step": 0.5,
            "finer_is_lower": True,
        },
        {"equipment_id": f"{grinder}-basket", "kind": "basket", "name": "Pullman 18 g", "basket_dose_g": 18},
    ):
        assert c.post("/api/equipment", json=body, headers=h).status_code == 200


def shot(i: int, **kw) -> dict:
    return {
        "shot_id": f"s{i}",
        "brewed_at": f"2026-10-2{i}T14:0{i}:00.250Z",
        "bag_id": "bag1",
        "grinder_id": "g1",
        "basket_id": "g1-basket",
        "dose_g": 18,
        "yield_g": 36.4,
        "time_s": 27 + i,
        "grinder_setting": 11,
        "rating": 4,
        "taste": "balanced",
    } | kw


@pytest.fixture
def c(lake):
    return TestClient(create_app(lake, HeaderAuth()))
