# Circuit Harbor storefront

[Start the local stack](gateway.md) and open `http://127.0.0.1:8787/`
in a browser with JavaScript enabled. Use a fresh browser profile for the
default Seattle listing. The [HTML](../apps/store/storefront/index.html),
[CSS](../apps/store/storefront/styles.css) and [JavaScript](../apps/store/storefront/app.js)
ship in the Gateway image. Rebuild Gateway after editing these files.
There is no separate front-end server or build step.

## Data flow

The page reads cities, then requests products and stores for the selected
city in parallel. Each attempt has a five-second timeout, including reading
the response body. The UI applies
both responses together after checking the product IDs, prices, unit counts
and store membership. The first load keeps the controls disabled until the
catalog is ready. A failed initial load leaves saved selections untouched.
A failed city change keeps the previous city, stores and listing visible.

The catalog contains 80 fictional products across six departments. The
page shows eight at a time in Catalog order. Search, filters, sorting
and showing more products operate on this snapshot. Prices are integer
USD cents formatted for US English. Availability counts units across all
stores in the selected city. It does not reserve stock.

Favorites, comparison IDs, city and cart quantities use browser storage
when available. The cart estimates shipping at $5.99 below $50 and zero
otherwise. The browser does not submit an order or issue a receipt.
The [checkout API](gateway.md) is available separately.

Only the browser requests optional photos from `images.unsplash.com`.
It sends no referrer and uses a local category icon if a photo fails.
The promotional phone uses local styles. For k6, request the
[JSON API](../contracts/README.md) directly. Exclude HTML, scripts,
stylesheets and external photos from the measured request sequence.

## Recovering from a failed start

A 200 response header alone does not mean the browser received the entire
list. During startup the browser retries a failed GET once after 500 ms
for a network interruption, timeout or HTTP 502, 503 or 504. Successful
reads are kept. Invalid JSON, incomplete product lists and 4xx responses
do not trigger automatic retries. If both city-specific requests are in
flight, the page waits for both to finish before offering another attempt.

If loading still fails, select **Retry loading products** after the
dependency recovers. This starts a new load in the same tab. The browser
console identifies the endpoint, failure stage and retry decision without
printing response bodies. Changing cities is a single attempt. The
Gateway and the load generator do not inherit browser retries.

## Browser checks

| Action | Expected result |
|---|---|
| Open the default listing and select **Show 8 more** | Eight of 80 cards become 16. Summit X costs $699.99 and has three units in Seattle. |
| Search for `summit x`, then clear the field | Both Summit X and Summit XL match. The full catalog returns. |
| Choose Phones, then sort by ascending price | Only phones appear, cheapest first. |
| Save a favorite and compare five products | Favorites shows the saved item. Compare keeps the first four products. |
| Add two Summit X phones in Seattle and reload | The cart subtotal stays at $1,399.98. No checkout request is sent. |
| Select Boston and open **All stores** | The city label changes to Boston, MA and the list shows two stores. |
| Throttle the network and reload | The cart stays disabled during initialization and retains its items. |
| Block the Seattle stores request in browser developer tools and switch back to Seattle | Boston, its stores and the previous listing remain selected. Repeat with the products request blocked instead. |
| Block the photo host and reload | The product cards show local category icons and the phone banner still renders when available. |
| Use Tab, Enter and Escape on desktop and a narrow viewport | The menu, product details and cart open from the keyboard. Escape returns focus to the opener. |

To check recovery on a dedicated local stack, add a phone to the cart,
stop only Pricing and reload the page. In the Network panel, expect the
cities and stores requests to succeed and two product requests to return
503. Restart Pricing and wait for readiness. Select **Retry loading
products** in the same tab. Verify that the products request succeeds,
eight cards appear and the cart still contains the phone.

Remove browser request blocking and throttling after testing. The
[automated Gateway checks](../tools/check_gateway.py) verify the bundled
files and the API over HTTP. They do not execute JavaScript.
