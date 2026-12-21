"""Shared test helpers, moved unchanged from test_invites.py so other test modules don't import a test module."""

import pytest
from fastapi.testclient import TestClient

from app.accounts import Accounts
from app.auth import Sessions
from app.main import create_app
from coffeedata.lake import USER_TABLES, Lake

W = {"X-Requested-With": "test", "X-Expected-User": "owner"}


SETUP = "SETUP-CODE-1234"


PW = "correct horse battery"


@pytest.fixture
def accounts(tmp_path) -> Accounts:
    users = Lake(str(tmp_path / "users"), tables=USER_TABLES)
    return Accounts(users, "pepper-" + "p" * 16, "s" * 40, SETUP)


@pytest.fixture
def app(lake, accounts):
    return create_app(lake, Sessions(accounts))


def client(app) -> TestClient:
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


@pytest.fixture
def owner(app) -> TestClient:
    c = client(app)
    r = c.post(
        "/api/signin",
        json={"agree": True, "setup_code": SETUP, "username": "jtouley", "password": PW},
        headers=W,
    )
    assert r.status_code == 200
    return c


def invite(owner: TestClient, **body) -> dict:
    r = owner.post("/api/invites", json=body, headers=W)
    assert r.status_code == 200, r.text
    return r.json()


def join(app, code: str, username: str = "maya", password: str = "kettle orbit marble") -> TestClient:
    c = client(app)
    r = c.post(
        "/api/join", json={"agree": True, "code": code, "username": username, "password": password}, headers=W
    )
    assert r.status_code == 200, r.text
    return c
