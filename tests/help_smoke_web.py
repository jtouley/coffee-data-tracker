"""Shared test helpers, moved unchanged from test_smoke_web.py so other test modules don't import a test module."""

from http.server import SimpleHTTPRequestHandler


class QuietFiles(SimpleHTTPRequestHandler):
    """The built site's files, without a log line per request."""

    def log_message(self, *a):
        pass
