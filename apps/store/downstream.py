"""Make a single JSON request to a configured service without redirects or retries."""
from http.client import HTTPConnection, HTTPException
import json

from http_service import ApiError, JsonPayload, unique_fields
from store_metrics import dependency, route_headers


def unavailable(service):
    return ApiError(503, "dependency_unavailable", f"{service} is unavailable.")


def exchange(service, address, path, body=None, key=None, *, timeout=2, relay_limit=None):
    with dependency("http", service) as event:
        try:
            status, data = _exchange(service, address, path, body, key, timeout, relay_limit)
        except ApiError as exc:
            if exc.status == 504:
                event.outcome = "timeout"
            raise
        event.response(status)
        return status, data


def _exchange(service, address, path, body, key, timeout, relay_limit):
    connection = HTTPConnection(*address, timeout=timeout)
    try:
        headers = route_headers()
        if key is not None:
            headers["Idempotency-Key"] = key
        if body is None:
            connection.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            payload = body if isinstance(body, JsonPayload) else json.dumps(body)
            connection.request("POST", path, payload, headers)
        with connection.getresponse() as response:
            status = response.status
            if response.headers.get_content_type() != "application/json":
                raise ValueError
            if relay_limit is None:
                raw = response.read()
            else:
                size = response.length
                if size is not None and size > relay_limit:
                    raise ValueError
                raw = response.read(relay_limit + 1)
                if len(raw) > relay_limit or (size is not None and len(raw) != size):
                    raise ValueError
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
            if relay_limit is not None:
                data = JsonPayload(raw)
    except TimeoutError:
        raise ApiError(504, "dependency_timeout", f"{service} timed out.") from None
    except (OSError, HTTPException, ApiError, ValueError, RecursionError):
        raise unavailable(service) from None
    finally:
        connection.close()
    return status, data


def index_batch(service, rows, ids, fields):
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"product_id", *fields}:
            raise unavailable(service)
        sku = row["product_id"]
        if not isinstance(sku, str) or sku in indexed or any(type(row[k]) is not int for k in fields):
            raise unavailable(service)
        indexed[sku] = {k: row[k] for k in fields}
    if set(indexed) != set(ids):
        raise unavailable(service)
    return indexed
