"""Check recovery against the exact row committed before either restart."""
from check_service import check_service, fixtures


def check_journal(verify, sql, repeat_migration):
    statement = "SELECT row_to_json(a) FROM authorizations AS a ORDER BY idempotency_key;"
    before = sql(statement)
    if len(before.splitlines()) != 1:
        raise RuntimeError("Expected one committed decision")
    repeat_migration()

    def compare(mode):
        verify(mode)
        if sql(statement) != before:
            raise RuntimeError("Authorization changed after " + mode)
        print("Original journal row preserved:", mode, flush=True)

    compare("repeated")
    return compare


if __name__ == "__main__":
    empty = fixtures.generate()[0]["payment"]["authorizations"]
    check_service("payment", fixtures.digest(empty), check_journal)
