"""Open one application connection. Keep credentials out of URLs and command lines."""
from pathlib import Path

import psycopg


def connect(*, host, database, user, password_file, port=5432):
    return psycopg.connect(
        host=host, port=port, dbname=database, user=user,
        password=Path(password_file).read_text(encoding="ascii").strip(),
        connect_timeout=3,
    )
