"""Shared test helpers, moved unchanged from test_admin_browser.py so other test modules don't import a test module."""

import socket
import threading
import time
from pathlib import Path

import uvicorn

from admin.config import Settings
from admin.store import FileStore

BROWSER = Path(__file__).parent / "browser"


TOKEN = "enroll-token-for-the-browser-test-0123456789"


SECRET = "session-secret-for-the-browser-test-0123456789"


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(app, port: int):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    return server, thread


def _settings(root: Path, origin: str, lake: Path, secret: str = SECRET) -> Settings:
    return Settings(origin=origin, session_secret=secret, enroll_token=TOKEN, lake_url=str(lake),
                    cache_dir=root / "cache", store=FileStore(root / "state")).check()  # fmt: skip
