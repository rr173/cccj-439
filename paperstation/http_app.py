"""Small stdlib HTTP server exposing the station ledger.

Run with::

    python -m paperstation          # serves on 127.0.0.1:8080
    python -m paperstation --port 9000 --precision 6

Quantities are accepted as decimal strings or integers.  JSON numbers with
a decimal point are parsed as ``Decimal`` (never binary float) so precision
is preserved; response quantities carry both an exact rational string
(``"exact": "5/3"``) and a rounded display string.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import traceback
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .model import StationError
from .rational import DEFAULT_PRECISION, encode
from .service import Station

ROUTE_RE = re.compile(r"^/([a-zA-Z0-9_-]+)(?:/([a-zA-Z0-9_-]+))?(?:/([a-zA-Z0-9_-]+))?/?$")


class Api:
    def __init__(self, station: Station):
        self.station = station
        self.routes: list = []
        self._register()

    # ------------------------------------------------------------------
    def _add(self, method: str, pattern: str, handler: Callable, write: bool = True):
        self.routes.append((method, re.compile(pattern), handler, write))

    def _register(self) -> None:
        self._add("POST", r"/workshops$", lambda b, q, m: self.station.create_workshop(b))
        self._add(
            "GET",
            r"/workshops/([^/]+)$",
            lambda b, q, m: self.station.workshop_report(m.group(1), q.get("month")),
            write=False,
        )
        self._add(
            "PUT",
            r"/workshops/([^/]+)/quota$",
            lambda b, q, m: self.station.set_quota(m.group(1), b),
        )
        self._add("POST", r"/cycles$", lambda b, q, m: self.station.create_cycle(b))
        self._add(
            "GET", r"/cycles/([^/]+)$", lambda b, q, m: self.station.cycle_report(m.group(1)),
            write=False,
        )
        self._add(
            "PATCH", r"/cycles/([^/]+)$", lambda b, q, m: self.station.resize_cycle(m.group(1), b)
        )
        self._add(
            "POST", r"/cycles/([^/]+)/open$", lambda b, q, m: self.station.open_cycle(m.group(1), b)
        )
        self._add(
            "POST", r"/cycles/([^/]+)/close$", lambda b, q, m: self.station.close_cycle(m.group(1), b)
        )
        self._add(
            "GET",
            r"/cycles/([^/]+)/eligibility$",
            lambda b, q, m: self.station.reservation_precheck(m.group(1)),
            write=False,
        )
        self._add(
            "POST",
            r"/cycles/([^/]+)/preview$",
            lambda b, q, m: self.station.preview_plan(m.group(1), b),
            write=False,
        )
        self._add(
            "POST",
            r"/cycles/([^/]+)/reservations$",
            lambda b, q, m: self.station.create_reservation(m.group(1), b),
        )
        self._add("GET", r"/slots/([^/]+)$", lambda b, q, m: self.station.slot_report(m.group(1)), write=False)
        self._add(
            "POST", r"/withdrawals$", lambda b, q, m: self.station.withdraw_slot(b)
        )
        self._add("POST", r"/intakes$", lambda b, q, m: self.station.create_intake(b))
        self._add(
            "GET", r"/intakes/([^/]+)$", lambda b, q, m: self.station.get_intake(m.group(1)),
            write=False,
        )
        self._add(
            "POST",
            r"/intakes/([^/]+)/verify$",
            lambda b, q, m: self.station.verify_intake(m.group(1), b),
        )
        self._add(
            "POST",
            r"/intakes/([^/]+)/correct$",
            lambda b, q, m: self.station.correct_intake(m.group(1), b),
        )
        self._add(
            "POST",
            r"/intakes/([^/]+)/stage$",
            lambda b, q, m: self.station.stage_intake(m.group(1), b),
        )
        self._add(
            "POST",
            r"/intakes/([^/]+)/feed$",
            lambda b, q, m: self.station.feed_intake(m.group(1), b),
        )
        self._add(
            "POST",
            r"/reservations/([^/]+)/release$",
            lambda b, q, m: self.station.release_reservation(m.group(1), b),
        )
        self._add(
            "POST",
            r"/reservations/([^/]+)/feed$",
            lambda b, q, m: self.station.feed_reservation(m.group(1), b),
        )
        self._add(
            "GET",
            r"/reservations/([^/]+)$",
            lambda b, q, m: self.station.get_reservation(m.group(1)),
            write=False,
        )
        self._add(
            "GET", r"/entries/([^/]+)$", lambda b, q, m: self.station.get_entry(m.group(1)),
            write=False,
        )
        self._add(
            "GET",
            r"/compliance$",
            lambda b, q, m: self.station.compliance_report(q.get("month")),
            write=False,
        )
        self._add(
            "GET",
            r"/reviews$",
            lambda b, q, m: self.station.list_reviews(q.get("status")),
            write=False,
        )
        self._add(
            "POST",
            r"/reviews/([^/]+)/resolve$",
            lambda b, q, m: self.station.resolve_review(m.group(1), b),
        )
        self._add(
            "GET",
            r"/over-limits$",
            lambda b, q, m: self.station.list_over_limits(q.get("cycle_id")),
            write=False,
        )

    # ------------------------------------------------------------------
    def dispatch(self, method: str, path: str, body: dict, query: dict) -> Tuple[int, dict, bool]:
        cleaned = path.rstrip("/") or "/"
        for route_method, pattern, handler, _write in self.routes:
            match = pattern.match(cleaned)
            if not match:
                continue
            if route_method != method:
                continue
            receipt = body.get("receipt")
            preexisting = isinstance(receipt, str) and receipt in self.station.receipts
            try:
                with self.station.lock:
                    result = handler(body, query, match)
            except StationError:
                raise
            return 200, result, preexisting
        raise StationError("not_found", f"no route for {method} {path}", 404)


class Handler(BaseHTTPRequestHandler):
    api: Api = None  # type: ignore
    precision: int = DEFAULT_PRECISION

    server_version = "PaperStation/1.0"

    def log_message(self, fmt, *args):  # quieter default
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ------------------------------------------------------------------
    def _read_body(self) -> dict:
        length = self.headers.get("Content-Length")
        if not length:
            return {}
        try:
            size = int(length)
        except ValueError:
            raise StationError("invalid_request", "bad Content-Length", 400)
        raw = self.rfile.read(size)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_float=Decimal)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StationError("invalid_json", f"request body is not valid JSON: {exc}", 400)
        if not isinstance(parsed, dict):
            raise StationError("invalid_json", "request body must be a JSON object", 400)
        return parsed

    def _request_precision(self, query: dict) -> int:
        raw = query.get("precision")
        if raw is None:
            return self.precision
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise StationError("invalid_request", "precision must be an integer", 422)
        if not 0 <= value <= 18:
            raise StationError("invalid_request", "precision must be between 0 and 18", 422)
        return value

    def _send(self, status: int, payload: dict, precision: int, extra_headers=None) -> None:
        body = json.dumps(encode(payload, precision), ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            precision = self._request_precision(query)
        except StationError as exc:
            self._send(exc.status, error_payload(exc), self.precision)
            return
        try:
            body = self._read_body() if method in ("POST", "PUT", "PATCH") else {}
            status, payload, replayed = self.api.dispatch(method, path, body, query)
            headers = {"Idempotent-Replay": "true"} if replayed else None
            self._send(status, payload, precision, headers)
        except StationError as exc:
            self._send(exc.status, error_payload(exc), precision)
        except Exception as exc:  # pragma: no cover - defensive
            traceback.print_exc()
            self._send(
                500,
                {
                    "error": {
                        "code": "internal_error",
                        "message": "unexpected server error",
                        "details": {},
                    }
                },
                self.precision,
            )

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")


def error_payload(exc: StationError) -> dict:
    return {
        "error": {
            "code": exc.code,
            "message": exc.message,
            "details": encode(exc.details) if exc.details else {},
        }
    }


def build_server(host: str = "127.0.0.1", port: int = 8080, precision: int = DEFAULT_PRECISION):
    api = Api(Station(precision=precision))
    handler = type("BoundHandler", (Handler,), {"api": api, "precision": precision})
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd, api


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="regional paper-workshop wastewater station API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--precision", type=int, default=DEFAULT_PRECISION)
    args = parser.parse_args(argv)
    httpd, _api = build_server(args.host, args.port, args.precision)
    print(f"paperstation listening on http://{args.host}:{args.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
