"""Shared smoke web test setup."""

from http.server import SimpleHTTPRequestHandler


class QuietFiles(SimpleHTTPRequestHandler):
    """The built site's files, without a log line per request."""

    def log_message(self, *a):
        pass
