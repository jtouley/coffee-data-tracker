"""Shared test helpers, moved unchanged from test_triage.py so other test modules don't import a test module."""


class FakeGitHub:
    """The calls triage makes, kept in memory, newest issue first as the REST listing returns them."""

    def __init__(self):
        self.store: list[dict] = []
        self.comments: dict[int, list[str]] = {}
        self.labels_made: set[str] = set()
        self.calls: list[str] = []

    def issues(self):
        return [dict(i, labels=[{"name": n} for n in i["labels"]]) for i in reversed(self.store)]

    def by_hand(self, title, body):
        """An issue someone opened themselves (not the workflows' bot), labelled triage."""
        n = len(self.store) + 1
        self.store.append({"number": n, "title": title, "body": body, "labels": ["triage"], "state": "open",
                           "user": {"login": "someone"}})  # fmt: skip
        return n

    def _get(self, n):
        return next(i for i in self.store if i["number"] == n)

    def create(self, title, body, labels):
        n = len(self.store) + 1
        self.store.append(
            {
                "number": n,
                "title": title,
                "body": body,
                "labels": list(labels),
                "state": "open",
                "user": {"login": "github-actions[bot]"},
            }  # fmt: skip
        )
        self.calls.append(f"create {n}")
        return {"number": n}

    def update(self, number, **fields):
        fields.pop("state_reason", None)
        self._get(number).update(fields)
        self.calls.append(f"update {number} {sorted(fields)}")

    def comment(self, number, body):
        self.comments.setdefault(number, []).append(body)

    def add_labels(self, number, labels):
        i = self._get(number)
        i["labels"] += [lb for lb in labels if lb not in i["labels"]]

    def remove_label(self, number, label):
        self._get(number)["labels"].remove(label)

    def ensure_label(self, name, color, description):
        self.labels_made.add(name)
