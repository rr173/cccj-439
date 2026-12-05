"""Append-only write-ahead journal for process-restart durability.

Every successful mutating HTTP request is appended to one JSON line and
``fsync``'d before the response is sent.  On startup the lines are replayed
through the normal :class:`~paperstation.http_app.Api` dispatch.  Replay is
deterministic because every entity id comes from monotonic counters and every
side effect happens in journal order; idempotent receipts and bank serials
guard against duplicates just like live traffic.

Read-only routes are never journaled.  The journal is intentionally simple
(single process, single file) which matches the local single-station
deployment of the service.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from typing import Optional, Tuple


class Journal:
    def __init__(self, path: Optional[str]):
        self.path = path
        self._fh = None
        if path:
            directory = os.path.dirname(os.path.abspath(path))
            os.makedirs(directory, exist_ok=True)
            # Opened for appending only after any existing journal has been
            # fully read and validated; see :meth:`open_for_append`.
            self._fh = None

    def open_for_append(self) -> None:
        if self.path and self._fh is None:
            self._fh = open(self.path, "a", encoding="utf-8", buffering=1)

    @property
    def enabled(self) -> bool:
        return self._fh is not None

    @staticmethod
    def _jsonable(value):
        """Make a request body safe to store (Decimal floats are not JSON)."""
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, dict):
            return {k: Journal._jsonable(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [Journal._jsonable(v) for v in value]
        return value

    def append(self, method: str, path: str, body: dict) -> None:
        if self._fh is None:
            return
        record = json.dumps(
            {"method": method, "path": path, "body": self._jsonable(body)},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self._fh.write(record + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def read_all(self):
        if not self.path or not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    yield record["method"], record["path"], record.get("body", {})
                except (KeyError, json.JSONDecodeError) as exc:
                    raise JournalReplayError(
                        f"corrupt journal line {line_no} in {self.path}: {exc}"
                    ) from exc

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class JournalReplayError(RuntimeError):
    """Raised when the journal cannot be replayed at startup."""


def replay_journal(journal: Journal, api) -> Tuple[int, int]:
    """Replay journaled requests through the API in order.

    Returns ``(replayed, replayed_receipts)``.  Mutations without receipts are
    still safe: identical operation order regenerates identical ids.
    """
    replayed = 0
    replayed_receipts = 0
    if not journal.path:
        return replayed, replayed_receipts
    for method, path, body in journal.read_all():
        if isinstance(body.get("receipt"), str) and body["receipt"] in api.station.receipts:
            replayed_receipts += 1
        api.dispatch(method, path, body, {})
        replayed += 1
    return replayed, replayed_receipts
