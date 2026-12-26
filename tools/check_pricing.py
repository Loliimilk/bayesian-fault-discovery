"""Check both sides of the delivery threshold in an isolated Pricing database."""
from check_service import check_service, fixtures


def check_threshold(verify, sql, repeat_migration):
    # The pinned fixture contains $49.99 but no $50.00 product.
    sql("UPDATE prices SET price_cents = 5000 WHERE product_id = 'cadence-go' AND price_cents = 4999;")
    repeat_migration()
    verify("threshold")
    sql("UPDATE prices SET price_cents = 4999 WHERE product_id = 'cadence-go' AND price_cents = 5000;")
    verify("restored")


if __name__ == "__main__":
    prices = fixtures.generate()[0]["pricing"]["prices"]
    expected = fixtures.digest(sorted(prices, key=lambda row: row["product_id"]))
    check_service("pricing", expected, check_threshold)
