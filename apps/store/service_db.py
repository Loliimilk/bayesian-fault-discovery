"""Read the service's own login and map database failures to the HTTP contract."""
from contextlib import contextmanager
import os

from http_service import ApiError
from store_metrics import dependency


def unavailable():
    return ApiError(503, "dependency_unavailable", "A required service is unavailable.")


@contextmanager
def application_db(owner):
    import psycopg
    from psycopg.rows import dict_row
    from database import connect

    with dependency("sql", owner) as event:
        try:
            with connect(host=os.environ["PGHOST"], database=os.environ["PGDATABASE"],
                         user=f"{owner}_app", password_file=f"/run/secrets/{owner}_app") as db:
                db.row_factory = dict_row
                yield db
        except psycopg.errors.QueryCanceled:
            event.outcome = "canceled"
            raise ApiError(504, "dependency_timeout", "A required service did not respond in time.") from None
        except (OSError, psycopg.OperationalError, psycopg.errors.UndefinedTable,
                psycopg.errors.InsufficientPrivilege):
            raise unavailable() from None
        except ApiError:
            event.outcome = "aborted"
            raise
        else:
            event.outcome = "ok"


def database_ready(open_db):
    try:
        with open_db() as db:
            return db.execute("SELECT 1 FROM schema_migrations WHERE version = 2").fetchone() is not None
    except ApiError:
        return False
