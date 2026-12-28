"""Small JSON transport for the local store services."""
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import signal
import sys
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from store_metrics import Metrics, ROUTE_HEADER


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.body = {"error": {"code": code, "message": message}}


def invalid():
    return ApiError(400, "invalid_request", "Invalid request.")


def identifier(value):
    if not isinstance(value, str) or len(value) > 64 or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", value):
        raise invalid()
    return value


def product_ids(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 80:
        raise invalid()
    if len({identifier(value) for value in values}) != len(values):
        raise invalid()
    return values


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise invalid()
    return fields


MAX_BODY = 16 * 1024


@dataclass(frozen=True)
class StaticAsset:
    payload: bytes
    mime: str


class JsonPayload(bytes):
    """Validated JSON to relay without changing its encoding or formatting."""


def parse_body(headers, stream, *, keep_json=False):
    lengths = headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
        raise invalid()
    try:
        size = int(lengths[0])
        if size <= 0:
            raise invalid()
        if (size > MAX_BODY or len(headers.get_all("Content-Type", [])) != 1
                or headers.get_content_type() != "application/json" or "Content-Encoding" in headers):
            # Closing with unread bytes can reset the connection before the
            # client receives 400. Drain small rejected bodies without
            # parsing them or allowing unbounded reads.
            if size <= 2 * MAX_BODY:
                stream.read(size)
            raise invalid()
        raw = stream.read(size)
        if len(raw) != size:
            raise invalid()
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        return JsonPayload(raw) if keep_json else value
    except (ValueError, RecursionError, TimeoutError):
        raise invalid() from None


def request_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
        raise invalid()
    return value


class KeyedRoute:
    """Pass one validated, case-sensitive request key only to routes that need it."""

    def __init__(self, handle, *, keep_json=False):
        self.handle = handle
        self.keep_json = keep_json

    def dispatch(self, query, body, headers):
        keys = headers.get_all("Idempotency-Key", [])
        if len(keys) != 1:
            raise invalid()
        return self.handle(query, body, request_key(keys[0]))


def handler_for(routes, metrics=None):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            # The default logger includes raw request lines.
            pass

        def dispatch(self):
            try:
                url = urlsplit(self.path)
                query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
            except ValueError:
                raise invalid() from None
            if url.scheme or url.netloc or url.fragment or "Transfer-Encoding" in self.headers:
                raise invalid()
            route = routes.get((self.command, url.path))
            if route is None:
                # Reject wrong-method storefront POSTs without a reset from
                # closing a socket with an unread, bounded request body.
                lengths = self.headers.get_all("Content-Length", [])
                if (self.command == "POST" and len(lengths) == 1
                        and re.fullmatch(r"[0-9]{1,5}", lengths[0]) and int(lengths[0]) <= MAX_BODY):
                    self.rfile.read(int(lengths[0]))
                raise ApiError(404, "route_not_found", "Route not found.")
            body = None
            if self.command == "POST":
                keep_json = isinstance(route, KeyedRoute) and route.keep_json
                body = parse_body(self.headers, self.rfile, keep_json=keep_json)
            elif self.headers.get_all("Content-Length", []) not in ([], ["0"]):
                raise invalid()
            if isinstance(route, KeyedRoute):
                return route.dispatch(query, body, self.headers)
            return route(query, body)

        def respond(self):
            if metrics is None:
                self.reply()
                return
            with metrics.request(self.command, self.path, self.headers.get_all(ROUTE_HEADER, [])) as event:
                status = self.reply()
                if status is None:
                    event.outcome = "write_error"
                else:
                    event.response(status)

        def reply(self):
            try:
                status, result = self.dispatch()
            except ApiError as exc:
                status, result = exc.status, exc.body
            except Exception as exc:
                print("Handler failure:", type(exc).__name__, file=sys.stderr)
                status = 500
                result = {"error": {"code": "internal_error", "message": "The request could not be completed."}}
            if isinstance(result, StaticAsset):
                payload, mime = result.payload, result.mime + "; charset=utf-8"
            elif isinstance(result, JsonPayload):
                payload, mime = result, "application/json; charset=utf-8"
            elif isinstance(result, bytes):
                payload, mime = result, "text/plain; version=0.0.4; charset=utf-8"
            else:
                payload = json.dumps(result, separators=(",", ":")).encode("utf-8")
                mime = "application/json; charset=utf-8"
            try:
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if isinstance(result, StaticAsset):
                    self.send_header("Content-Security-Policy", (
                        "default-src 'self'; img-src 'self' https://images.unsplash.com; "
                        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                    ))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return None
            return status

        do_GET = do_POST = respond

    return Handler


def management_routes(service, ready, metrics=None):
    def readiness(query, body):
        try:
            available = ready()
        except Exception:
            metrics.record_readiness(False)
            raise
        metrics.record_readiness(available)
        if not available:
            return 503, {"status": "unavailable"}
        return 200, {"status": "ready"}

    metrics = metrics or Metrics(service)
    return {
        ("GET", "/healthz"): lambda q, b: (200, {"status": "alive"}),
        ("GET", "/readyz"): readiness,
        ("GET", "/metrics"): lambda q, b: (200, metrics.render()),
    }


class DrainingServer(ThreadingHTTPServer):
    # server_close joins accepted API requests, including slow downstream calls.
    daemon_threads = False

    def __init__(self, *args, **kwargs):
        self.activity_lock = Lock()
        self.accepted = self.in_flight = 0
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        with self.activity_lock:
            self.accepted += 1
            self.in_flight += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.finished()
            raise

    def finished(self):
        with self.activity_lock:
            self.in_flight -= 1

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.finished()

    def activity(self, query, body):
        with self.activity_lock:
            return 200, {"accepted": self.accepted, "in_flight": self.in_flight}


def serve(service, routes, ready):
    metrics = Metrics(service)
    probes = management_routes(service, ready, metrics)
    with DrainingServer(("", 8080), handler_for(routes, metrics)) as api, \
            ThreadingHTTPServer(("", 9090), handler_for(probes)) as admin:
        probes["GET", "/activity"] = api.activity
        # shutdown must run on a different thread from serve_forever.
        def stop(signum, frame):
            Thread(target=api.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, stop)
        Thread(target=admin.serve_forever, daemon=True).start()
        try:
            api.serve_forever()
        finally:
            admin.shutdown()
