# Circuit Harbor fixtures

The [generator](fixtures.py) builds the initial state for `store-11-v1`
using Python 3.10+ and the standard library. The products, reviews and
store addresses are fictional. Generation needs no network or database.

## Reproduce the snapshot

Run these commands from the repository root.

```sh
python -B apps/store/fixtures.py
python -B tests/test_fixtures.py -v
```

The first command verifies the result against the [pinned manifest](seed/manifest.json)
and prints it without writing files. To export the same verified snapshot,
choose a new directory. The repository ignores local exports under `data/`.

```sh
python -B apps/store/fixtures.py --output-dir data/store-11-v1
```

The exporter refuses to overwrite a path. Each owner gets one JSON file
containing its own tables. The exporter publishes `manifest.json` last.
Before using an export, require a complete manifest matching the pinned
version and verify the SHA-256 of every owner file. Leave an interrupted
export untouched and use a new directory for the next attempt.

## Ownership and ordering

| Output | Initial rows | Source |
|---|---|---|
| `catalog.json` | 80 products across six categories | [Models and specifications](seed/catalog.json) |
| `inventory.json` | 8 cities, 16 stores and 1,280 stock rows | [Locations](seed/inventory.json) and product IDs |
| `pricing.json` | 80 current and list price pairs in US cents | [Prices](seed/pricing.json) |
| `order.json` | 0 orders | Empty journal |
| `payment.json` | 0 simulated authorizations | Empty journal |

Catalog interleaves categories so the first eight products cover all six.
Use `sort_order` for display and the stable product ID for joins. Pricing
uses a different row order. Catalog keeps product descriptions and photo
identifiers. The storefront can compute discounts from the current quote.

For zero-based product position `i` and store position `j`, Inventory uses
`s = (5i + 3j + length(product_id)) mod 10`. A row has zero units if
`s < 2` and `1 + ((2s) mod 7)` units otherwise. Source order matters.
The snapshot contains 255 zero-quantity rows. Every product still has
stock in at least one store per city. Use a separate test case for a
citywide shortage.

The benchmark requests one `summit-x` in Seattle. Ballard has three units
and Northgate has zero. The price is $699.99 and the list price is
$849.99. The [API examples](../../contracts/http.json) show two
products from this snapshot. No order or authorization is preloaded.

## Verify the hashes

The generator encodes JSON as UTF-8 with sorted object keys, compact
separators and one trailing LF. It preserves array order. Each owner hash
covers the exact exported bytes. The two other hashes cover different inputs.

- `inputs_sha256` covers the parsed source files keyed by `catalog`,
  `inventory` and `pricing`. Reformatting the JSON leaves the hash unchanged.
- `snapshot_sha256` covers the manifest with that field omitted, including
  the profile, fixture version, checkout request, input hash, row counts
  and owner hashes.

The generator never updates the pinned manifest. Review changes to the
source records, generation rules and checkout input together before
publishing another fixture version.
