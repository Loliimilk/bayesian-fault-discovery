"""Loopback HTTP test utilities for the store services."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from unittest.mock import Mock

from http_service import handler_for


@contextmanager
def listening(routes, metrics=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(routes, metrics)) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()


def request(address, path, body=None, mime="application/json"):
    client = HTTPConnection(*address, timeout=3)
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    try:
        client.request("GET" if body is None else "POST", path, body, {"Content-Type": mime})
        response = client.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if response.headers.get_content_type() == "application/json" else raw
    finally:
        client.close()


def result(rows):
    cursor = Mock()
    cursor.fetchone.return_value = rows[0] if rows else None
    cursor.fetchall.return_value = rows
    return cursor
