"""Inspect the isolated Gateway image and the separate management listener."""
from http.client import HTTPConnection
from importlib.util import find_spec
import os
from pathlib import Path


def main():
    assert not any(name.startswith("PG") for name in os.environ)
    assert not list(Path("/run/secrets").glob("*"))
    for name in ("database", "service_db", "psycopg", "order", "catalog"):
        assert find_spec(name) is None
    for path, status in (("/healthz", 200), ("/readyz", 200), ("/metrics", 200), ("/api/cities", 404), ("/", 404), ("/app.js", 404), ("/checkout.mjs", 404)):
        client = HTTPConnection("127.0.0.1", 9090, timeout=4)
        try:
            client.request("GET", path)
            with client.getresponse() as response:
                assert response.status == status
                if path == "/metrics":
                    assert b'service="gateway"' in response.read()
        finally:
            client.close()
    print("No database client, owner code or secrets. Management listener verified.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    main()
