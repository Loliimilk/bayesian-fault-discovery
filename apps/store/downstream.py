"""Make a single JSON request to a configured service without redirects or retries."""
from http.client import HTTPConnection, HTTPException
import json

from http_service import ApiError, unique_fields


def unavailable(service):
    return ApiError(503, "dependency_unavailable", f"{service} is unavailable.")


def exchange(service, address, path, body=None, key=None):
    connection = HTTPConnection(*address, timeout=2)
    try:
        if body is None:
            connection.request("GET", path)
        else:
            headers = {"Content-Type": "application/json"}
            if key is not None:
                headers["Idempotency-Key"] = key
            connection.request("POST", path, json.dumps(body), headers)
        with connection.getresponse() as response:
            status = response.status
            if response.headers.get_content_type() != "application/json":
                raise ValueError
            data = json.loads(response.read().decode("utf-8"), object_pairs_hook=unique_fields)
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
