"""Check the Order journal across migrations, restarts and dependency outages."""
from check_service import check_service, fixtures


def check_journal(verify, sql, repeat_migration):
    statement = """
        SELECT row_to_json(o) FROM orders AS o
        WHERE idempotency_key IN ('checkout-1', 'lost-reply') ORDER BY idempotency_key;
    """
    before = sql(statement)
    if len(before.splitlines()) != 2:
        raise RuntimeError("Expected one confirmed order and one unresolved order")
    repeat_migration()

    def compare(mode):
        verify(mode)
        if sql(statement) != before:
            raise RuntimeError("Original orders changed after " + mode)
        print("Confirmed and pending rows preserved:", mode, flush=True)

    compare("repeated")
    return compare


if __name__ == "__main__":
    empty = fixtures.generate()[0]["order"]["orders"]
    check_service("order", fixtures.digest(empty), check_journal)
