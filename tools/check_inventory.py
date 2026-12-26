"""Check Inventory and a controlled stock shortage on disposable data."""
from check_service import check_service, fixtures


def check_stock(verify, sql, repeat_migration):
    # A controlled zero and an incomplete row are absent from the pinned snapshot.
    sql("""UPDATE stock SET quantity = 0 WHERE product_id = 'summit-x'
           AND store_id IN ('sea-ballard', 'sea-northgate');""")
    repeat_migration()
    verify("zero")
    sql("DELETE FROM stock WHERE product_id = 'summit-x' AND store_id = 'sea-ballard';")
    verify("incomplete")
    sql("INSERT INTO stock (product_id,store_id,quantity) VALUES ('summit-x','sea-ballard',3);")
    verify("restored")


if __name__ == "__main__":
    tables = fixtures.generate()[0]["inventory"]
    expected = fixtures.digest({
        "cities": sorted(tables["cities"], key=lambda c: c["id"]),
        "stores": sorted(tables["stores"], key=lambda s: s["id"]),
        "stock": sorted(tables["stock"], key=lambda s: (s["product_id"], s["store_id"])),
    })
    check_service("inventory", expected, check_stock)
