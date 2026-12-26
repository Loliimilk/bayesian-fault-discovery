"""Check the entire browse path in a temporary Compose project."""
from check_service import check_service, fixtures


def check_migration(verify, sql, repeat_migration):
    repeat_migration()
    verify("repeated")


if __name__ == "__main__":
    products = fixtures.generate()[0]["catalog"]["products"]
    check_service("catalog", fixtures.digest(products), check_migration)
