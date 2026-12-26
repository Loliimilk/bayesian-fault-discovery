import { cartKey, makeAttempt, restoreCart, submit } from "./checkout.mjs";

let products = [];
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const money = (cents) => usd.format(cents / 100);
const freeShippingCents = 5000;
const shippingCents = 599;
const maxQuantity = 99;
const available = (product) => product.available_units > 0;
const countLabel = (count, label) => `${count} ${label}${count === 1 ? "" : "s"}`;
const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[character]);
const stockLabel = (product) => available(product) ? `${product.available_units} in stock` : "Out of stock";
const categoryIcons = {
  Phones: "phone", Laptops: "laptop", TVs: "tv", Headphones: "audio", Appliances: "home", Wearables: "chip",
};

function photo(product) {
  const fallback = `<span class="photo-fallback" role="img" aria-label="Photo unavailable">${icon(categoryIcons[product.category] || "bag")}</span>`;
  if (!/^photo-[0-9]+-[a-f0-9]+$/.test(product.photo_id)) return fallback;
  const src = `https://images.unsplash.com/${product.photo_id}?auto=format&fit=max&w=640&q=80`;
  return `<img src="${src}" alt="" loading="lazy" referrerpolicy="no-referrer" /><template>${fallback}</template>`;
}

document.addEventListener("error", (event) => {
  const image = event.target;
  const template = image?.nextElementSibling;
  if (image instanceof HTMLImageElement && template instanceof HTMLTemplateElement) {
    image.replaceWith(template.content);
    template.remove();
  }
}, true);

const safeRead = (key, fallback) => {
  try {
    const value = JSON.parse(localStorage.getItem(key));
    return value ?? fallback;
  } catch {
    return fallback;
  }
};
const save = (key, value) => {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* Local-only demo state. */ }
};
let productIds = new Set();
const cleanIds = (value, limit = Infinity) => Array.isArray(value) ? [...new Set(value.filter((id) => productIds.has(id)))].slice(0, limit) : [];
const cleanCart = (value) => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value).filter(([id, quantity]) => productIds.has(id) && Number.isSafeInteger(quantity) && quantity > 0 && quantity <= maxQuantity));
};

let activeCategory = "All";
let searchTerm = "";
let sortMode = "popular";
let showingFavorites = false;
const pageSize = 8;
let visibleLimit = pageSize;
let cart = {};
let cartRevision;
let pending = null;
let submitting = false;
let savingCart = 0;
let changingCity = false;
let checkoutNotice = "";
let storageIssue = "";
let receipt = null;
const checkoutButton = document.querySelector("#checkoutButton");
const receiptPanel = document.querySelector("#orderReceipt");
const frozen = () => submitting || Boolean(pending);
let favorites = new Set();
let compared = new Set();
let cities = [];
let cityStores = [];
let activeCityId = safeRead("circuit-harbor-city", "seattle");
let toastTimer;

const productGrid = document.querySelector("#productGrid");
const catalogMore = document.querySelector("#catalogMore");
const catalogProgress = document.querySelector("#catalogProgress");
const showMoreProducts = document.querySelector("#showMoreProducts");
const emptyState = document.querySelector("#emptyState");
const productCount = document.querySelector("#productCount");
const resultsSummary = document.querySelector("#resultsSummary");
const searchInput = document.querySelector("#searchInput");
const sortSelect = document.querySelector("#sortSelect");
const toast = document.querySelector("#toast");
const cartDrawer = document.querySelector("#cartDrawer");
const drawerBackdrop = document.querySelector("#drawerBackdrop");
const cartItems = document.querySelector("#cartItems");
const cartEmpty = document.querySelector("#cartEmpty");
const cartFooter = document.querySelector("#cartFooter");
const detailDialog = document.querySelector("#detailDialog");
const compareDialog = document.querySelector("#compareDialog");
const cityDialog = document.querySelector("#cityDialog");
const cityList = document.querySelector("#cityList");
const storesDialog = document.querySelector("#storesDialog");
const storeList = document.querySelector("#storeList");

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("is-visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("is-visible"), 2300);
}

// Only the storefront's initial reads may repeat. Never replay a checkout.
async function fetchJson(path, retry = false) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  let response;
  try {
    response = await fetch(path, { headers: { Accept: "application/json" }, signal: controller.signal });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const rows = await response.json();
    if (!Array.isArray(rows)) throw new Error("Expected a list");
    return rows;
  } catch (error) {
    const timeout = controller.signal.aborted;
    const transient = timeout || error instanceof TypeError || [502, 503, 504].includes(response?.status);
    const repeat = retry && transient;
    const stage = !response ? "request" : response.ok ? "body" : "status";
    console.warn("Storefront GET", path.split("?")[0], stage, response?.status,
      timeout ? "timeout" : error.name, repeat ? "retrying" : "failed");
    if (!repeat) throw error;
  } finally {
    clearTimeout(timer);
  }
  await new Promise((resolve) => setTimeout(resolve, 500));
  return fetchJson(path);
}

function updateCityHeader(city) {
  document.querySelector("#cityButton span:first-of-type").textContent = city.name;
  document.querySelector("#storeCityLabel").textContent = `Stores in ${city.name}`;
  document.querySelector("#storesDialogTitle").textContent = `Stores in ${city.name}`;
  document.querySelector("#cityButton").setAttribute("aria-label", `Shopping in ${city.name}`);
}

function renderCityOptions() {
  cityList.replaceChildren(...cities.map((city) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "city-choice";
    button.dataset.cityId = city.id;
    button.setAttribute("aria-pressed", String(city.id === activeCityId));
    const copy = document.createElement("span");
    const name = document.createElement("strong");
    name.textContent = city.name;
    const region = document.createElement("small");
    region.textContent = city.region;
    copy.append(name, region);
    const count = document.createElement("b");
    count.textContent = countLabel(city.store_count, "store");
    button.append(copy, count);
    return button;
  }));
}

function renderStores() {
  storeList.replaceChildren(...cityStores.map((store) => {
    const item = document.createElement("div");
    item.className = "store-choice";
    const copy = document.createElement("span");
    const name = document.createElement("strong");
    name.textContent = store.name;
    const address = document.createElement("small");
    address.textContent = store.address;
    const hours = document.createElement("small");
    hours.textContent = store.hours;
    copy.append(name, address, hours);
    item.append(copy);
    return item;
  }));
  if (!cityStores.length) {
    const empty = document.createElement("p");
    empty.className = "store-choice";
    empty.textContent = "No pickup locations in this city yet.";
    storeList.replaceChildren(empty);
  }
}

async function loadCityData(cityId, retry = false) {
  const query = new URLSearchParams({ city_id: cityId });
  // Finish both reads before offering a new attempt.
  const results = await Promise.allSettled([
    fetchJson(`/api/products?${query}`, retry),
    fetchJson(`/api/stores?${query}`, retry),
  ]);
  const failure = results.find((result) => result.status === "rejected");
  if (failure) throw failure.reason;
  const [nextProducts, nextStores] = results.map((result) => result.value);
  const ids = new Set(nextProducts.map((item) => item.id));
  const city = cities.find((item) => item.id === cityId);
  if (ids.size !== 80 || nextProducts.length !== ids.size ||
      nextProducts.some((item) => typeof item.id !== "string" || typeof item.rating !== "number" ||
        !Number.isSafeInteger(item.price_cents) || !Number.isSafeInteger(item.list_price_cents) ||
        !Number.isSafeInteger(item.available_units) || item.available_units < 0 ||
        item.price_cents < 1 || item.list_price_cents < item.price_cents ||
        (productIds.size && !productIds.has(item.id))) ||
      nextStores.length !== city.store_count || nextStores.some((store) => store.city_id !== cityId)) {
    throw new Error("Incomplete city data");
  }

  // Commit one coherent snapshot only after both responses are available.
  products = nextProducts;
  productIds = ids;
  cityStores = nextStores;
  activeCityId = city.id;
  updateCityHeader(city);
  const deal = products.find((item) => item.id === "summit-x");
  const showDeal = deal && available(deal) && deal.list_price_cents > deal.price_cents;
  document.querySelector(".promo-hero").hidden = !showDeal;
  if (showDeal) {
    const savings = money(deal.list_price_cents - deal.price_cents).replace(/\.00$/, "");
    document.querySelector("#dealSavings").textContent = savings;
    document.querySelector(".promo-discount span").textContent = savings;
    document.querySelector(".promo-price span").textContent = `Was ${money(deal.list_price_cents)}`;
    document.querySelector(".promo-price strong").textContent = money(deal.price_cents);
  }
  const firstStore = cityStores[0];
  document.querySelector("#storeName").textContent = firstStore?.name ?? "No local stores listed";
  document.querySelector("#storeAddress").textContent = firstStore ? `${firstStore.address} · ${firstStore.hours}` : "";
  renderStores();
  visibleLimit = pageSize;
}

const cityButton = document.querySelector("#cityButton");
const controls = document.querySelectorAll("header :disabled, main :disabled");

async function initializeStore() {
  cities = await fetchJson("/api/cities", true);
  if (!cities.length) throw new Error("No cities configured");
  let saved = { cart: {}, pending: null };
  try {
    cartRevision = localStorage.getItem(cartKey);
    saved = restoreCart(cartRevision);
  } catch {
    storageIssue = "Cannot read the saved cart. Check browser storage and reload before checkout.";
  }
  const cityId = saved.city ?? activeCityId;
  const selected = cities.find((city) => city.id === cityId) ?? cities[0];
  await loadCityData(selected.id, true);
  cart = cleanCart(saved.cart);
  pending = saved.pending;
  if (pending && (cityId !== selected.id || Object.keys(cart).length !== Object.keys(saved.cart).length)) {
    throw new Error("Saved order no longer matches the catalog");
  }
  favorites = new Set(cleanIds(safeRead("circuit-harbor-favorites", [])));
  compared = new Set(cleanIds(safeRead("circuit-harbor-compare", []), 4));
  renderProducts();
  controls.forEach((control) => { control.disabled = false; });
  updateCart();
  if (pending) openCart();
}

async function selectCity(cityId) {
  cityDialog.close();
  const city = cities.find((item) => item.id === cityId);
  if (!city || city.id === activeCityId || cityButton.disabled) return;
  changingCity = true;
  updateCart();
  resultsSummary.textContent = `Checking availability in ${city.name}…`;
  try {
    await loadCityData(city.id);
    save("circuit-harbor-city", activeCityId);
    renderProducts();
    if (compareDialog.open) openCompare();
    if (detailDialog.open) detailDialog.close();
    showToast(`Shopping in ${city.name}`);
  } catch {
    resultsSummary.textContent = "Could not load availability. Your previous city is still selected.";
    showToast("Could not switch cities");
  } finally {
    changingCity = false;
    updateCart();
    if (document.activeElement === document.body) cityButton.focus({ preventScroll: true });
  }
}

function sortedProducts(list) {
  const copy = [...list];
  if (sortMode === "price-up") return copy.sort((a, b) => a.price_cents - b.price_cents);
  if (sortMode === "price-down") return copy.sort((a, b) => b.price_cents - a.price_cents);
  if (sortMode === "rating") return copy.sort((a, b) => b.rating - a.rating);
  return copy;
}

function getVisibleProducts() {
  const query = searchTerm.toLocaleLowerCase("en-US");
  return sortedProducts(products.filter((product) => {
    const matchesFavorites = !showingFavorites || favorites.has(product.id);
    const matchesCategory = activeCategory === "All" || product.category === activeCategory;
    const matchesQuery = !query || `${product.name} ${product.category} ${product.spec}`.toLocaleLowerCase("en-US").includes(query);
    return matchesFavorites && matchesCategory && matchesQuery;
  }));
}

function productCard(product) {
  const favorite = favorites.has(product.id);
  const comparison = compared.has(product.id);
  const badgeClass = product.badge === "Best Seller" ? "badge-hit" : product.badge === "New" ? "badge-new" : "";
  return `
    <article class="product-card" data-product-card="${escapeHtml(product.id)}">
      <div class="product-media">
        ${product.badge ? `<span class="product-badge ${badgeClass}">${escapeHtml(product.badge)}</span>` : ""}
        <div class="card-tools">
          <button class="icon-button favorite-button ${favorite ? "is-active" : ""}" type="button" data-favorite="${escapeHtml(product.id)}" aria-label="${favorite ? "Remove from favorites" : "Add to favorites"} for ${escapeHtml(product.name)}" aria-pressed="${favorite}">${icon("heart")}</button>
          <button class="icon-button compare-button ${comparison ? "is-active" : ""}" type="button" data-compare="${escapeHtml(product.id)}" aria-label="${comparison ? "Remove from comparison" : "Add to comparison"} for ${escapeHtml(product.name)}" aria-pressed="${comparison}">${icon("scale")}</button>
        </div>
        ${photo(product)}
      </div>
      <div class="product-body">
        <div class="product-rating"><span class="star">★</span><span class="rating-value">${product.rating.toFixed(1)}</span><span>·</span><span>${countLabel(product.reviews, "review")}</span></div>
        <button class="product-name" type="button" data-details="${escapeHtml(product.id)}">${escapeHtml(product.name)}</button>
        <p class="product-spec">${escapeHtml(product.spec)}</p>
        <div class="product-stock${available(product) ? "" : " unavailable"}"><span class="stock-dot"></span>${escapeHtml(stockLabel(product))}</div>
        <div class="price-row"><strong class="current-price">${money(product.price_cents)}</strong><span class="old-price">${money(product.list_price_cents)}</span></div>
        <p class="savings">You save <strong>${money(product.list_price_cents - product.price_cents)}</strong></p>
        <div class="card-actions"><button class="add-to-cart" type="button" data-add="${escapeHtml(product.id)}" ${available(product) && !frozen() ? "" : "disabled"}>Add to cart</button></div>
      </div>
    </article>`;
}

function renderProducts() {
  const visible = getVisibleProducts();
  const shownCount = Math.min(visibleLimit, visible.length);
  productGrid.innerHTML = visible.slice(0, shownCount).map(productCard).join("");
  emptyState.hidden = visible.length > 0;
  productGrid.hidden = visible.length === 0;
  catalogMore.hidden = shownCount >= visible.length;
  catalogProgress.textContent = `Showing ${shownCount} of ${visible.length}`;
  showMoreProducts.textContent = `Show ${Math.min(pageSize, visible.length - shownCount)} more`;
  productCount.textContent = countLabel(visible.length, "product");
  const title = document.querySelector("#productsTitle");
  title.textContent = showingFavorites ? "Favorites" : searchTerm ? "Search results" : activeCategory === "All" ? "Featured products" : activeCategory;
  resultsSummary.textContent = searchTerm ? `Results for “${searchTerm}”` : showingFavorites ? "Your saved products" : activeCategory === "All" ? "Browse our full selection" : `Shop all ${activeCategory === "TVs" ? "TVs" : activeCategory.toLowerCase()}`;
  emptyState.querySelector("strong").textContent = showingFavorites ? "No favorites yet" : "No products found";
  emptyState.querySelector("p").textContent = showingFavorites ? "Select the heart on a product to save it here." : "Try a different search or category.";
  document.querySelectorAll("[data-category].filter-chip").forEach((button) => {
    const selected = !showingFavorites && button.dataset.category === activeCategory;
    button.classList.toggle("is-active", selected);
    button.setAttribute("aria-pressed", String(selected));
  });
}

function setCategory(category) {
  activeCategory = category;
  showingFavorites = false;
  visibleLimit = pageSize;
  searchInput.value = "";
  searchTerm = "";
  document.querySelector("#catalogMenu").hidden = true;
  document.querySelector("#catalogToggle").setAttribute("aria-expanded", "false");
  renderProducts();
  document.querySelector("#productsTitle").focus({ preventScroll: true });
  document.querySelector("#products").scrollIntoView({ block: "start" });
}

function updateBadges() {
  const cartCount = Object.values(cart).reduce((sum, quantity) => sum + quantity, 0);
  setBadge("#cartCount", cartCount);
  setBadge("#favoriteCount", favorites.size);
  setBadge("#compareCount", compared.size);
}

function setBadge(selector, count) {
  const badge = document.querySelector(selector);
  badge.textContent = count || "";
  badge.dataset.empty = count === 0 ? "true" : "false";
}

function updateCart() {
  const entries = products.filter((product) => cart[product.id] > 0);
  const itemCount = entries.reduce((sum, item) => sum + cart[item.id], 0);
  const subtotal = entries.filter(available).reduce((sum, item) => sum + item.price_cents * cart[item.id], 0);
  cartItems.innerHTML = entries.map((product) => {
    const id = product.id;
    const quantity = cart[id];
    return `<div class="cart-row">
      ${photo(product)}
      <div><span class="cart-row-title">${escapeHtml(product.name)}</span><strong class="cart-row-price">${available(product) ? money(product.price_cents * quantity) : "Out of stock"}${quantity > product.available_units ? ` · ${product.available_units} available` : ""}</strong><div class="quantity-control"><button type="button" data-quantity="${escapeHtml(id)}" data-delta="-1" aria-label="Decrease quantity">−</button><span>${quantity}</span><button type="button" data-quantity="${escapeHtml(id)}" data-delta="1" aria-label="Increase quantity" ${quantity >= Math.min(maxQuantity, product.available_units) ? "disabled" : ""}>+</button></div></div>
      <button class="remove-cart-item" type="button" data-remove="${escapeHtml(id)}" aria-label="Remove item">×</button>
    </div>`;
  }).join("");
  cartEmpty.hidden = itemCount > 0 || Boolean(receipt);
  receiptPanel.hidden = !receipt;
  cartFooter.hidden = itemCount === 0;
  document.querySelector("#drawerLabel").textContent = receipt ? "Order receipt" : "Cart";
  document.querySelector("#drawerCount").textContent = receipt ? "" : `(${itemCount})`;
  document.querySelector("#shippingNote").hidden = frozen();
  const shipping = subtotal === 0 || subtotal >= freeShippingCents ? 0 : shippingCents;
  const blocked = entries.some((product) => cart[product.id] > product.available_units);
  document.querySelector("#cartSubtotal").textContent = money(subtotal);
  document.querySelector("#cartShipping").textContent = shipping ? money(shipping) : "Free";
  document.querySelector("#cartTotal").textContent = money(subtotal + shipping);
  document.querySelector("#shippingNote").textContent = blocked
    ? "Some quantities exceed local stock. Reduce them or choose another city."
    : shipping ? `Add ${money(freeShippingCents - subtotal)} for free shipping.` : "You qualify for free shipping.";
  const locked = frozen();
  cityButton.disabled = changingCity || locked;
  if (locked) cartItems.querySelectorAll("button").forEach((button) => { button.disabled = true; });
  document.querySelectorAll("[data-add], [data-detail-add]").forEach((button) => {
    const id = button.dataset.add ?? button.dataset.detailAdd;
    button.disabled = locked || !products.some((item) => item.id === id && available(item));
  });
  checkoutButton.disabled = submitting || savingCart > 0 || changingCity || Boolean(storageIssue) || !itemCount || (!pending && blocked);
  checkoutButton.textContent = submitting ? "Submitting…" : pending ? "Retry same order" : "Place demo order";
  document.querySelector("#checkoutStatus").textContent = storageIssue || checkoutNotice ||
    (pending ? "Confirmation is missing. Retry with the original order details." : "");
  document.querySelector("#checkoutReference").textContent = pending ? `Request ID: ${pending.key}` : "";
  updateBadges();
}

// Do not let a stale tab replace another tab's pending request or cleared cart.
function persist(value) {
  if (storageIssue || localStorage.getItem(cartKey) !== cartRevision) throw new Error("Stale cart");
  const raw = JSON.stringify(value);
  localStorage.setItem(cartKey, raw);
  cartRevision = raw;
}

function storageFailure() {
  storageIssue = "Cart changed or storage is unavailable. Reload before checking out.";
  showToast(storageIssue);
}

async function editCart(change) {
  if (frozen()) return;
  change();
  receipt = null;
  checkoutNotice = "";
  savingCart++;
  updateCart();
  const snapshot = { ...cart };
  try {
    if (navigator.locks) await navigator.locks.request(cartKey, () => persist(snapshot));
    else persist(snapshot);
  } catch {
    storageFailure();
  } finally {
    savingCart--;
    updateCart();
  }
}

async function addToCart(id) {
  if (frozen()) return;
  const item = products.find((product) => product.id === id);
  if (!item || !available(item)) return;
  if (cart[id] >= Math.min(maxQuantity, item.available_units)) {
    showToast(`Limit of ${Math.min(maxQuantity, item.available_units)} in this city`);
    return;
  }
  await editCart(() => {
    cart[id] = Math.min((cart[id] || 0) + 1, maxQuantity, item.available_units);
  });
  if (!storageIssue && !frozen()) showToast(`Added ${item.name} to your cart`);
}

function toggleSet(set, storageKey, id, label) {
  if (set.has(id)) {
    set.delete(id);
    showToast(`Removed from ${label}`);
  } else {
    set.add(id);
    showToast(`Added to ${label}`);
  }
  save(storageKey, [...set]);
  if (showingFavorites && set === favorites) {
    const index = [...productGrid.querySelectorAll("[data-favorite]")].indexOf(document.activeElement);
    renderProducts();
    const remaining = productGrid.querySelectorAll("[data-favorite]");
    (remaining[index] ?? remaining[remaining.length - 1] ?? document.querySelector("#resetFilters")).focus();
  } else {
    const selector = set === favorites ? "[data-favorite]" : "[data-compare]";
    const button = [...productGrid.querySelectorAll(selector)].find((node) =>
      (node.dataset.favorite || node.dataset.compare) === id);
    if (button) {
      const selected = set.has(id);
      button.classList.toggle("is-active", selected);
      button.setAttribute("aria-pressed", String(selected));
      const name = products.find((item) => item.id === id).name;
      button.setAttribute("aria-label", `${selected ? "Remove from" : "Add to"} ${label} for ${name}`);
    }
  }
  updateBadges();
}

function showReceipt(data) {
  receipt = data;
  document.querySelector("#receiptId").textContent = data.order_id;
  document.querySelector("#receiptSubtotal").textContent = money(data.subtotal_cents);
  document.querySelector("#receiptShipping").textContent = money(data.shipping_cents);
  document.querySelector("#receiptTotal").textContent = money(data.total_cents);
}

async function placeOrder() {
  if (checkoutButton.disabled || submitting) return;
  if (!navigator.locks || !crypto.randomUUID) {
    storageIssue = "Checkout needs a current browser on localhost or HTTPS.";
    updateCart();
    return;
  }
  submitting = true;
  checkoutNotice = "Waiting for order confirmation…";
  updateCart();
  try {
    await navigator.locks.request(cartKey, async () => {
      if (!pending) {
        const attempt = makeAttempt(activeCityId, cart, `web-${crypto.randomUUID()}`);
        persist(attempt);
        pending = attempt;
      } else if (localStorage.getItem(cartKey) !== cartRevision) {
        throw new Error("Stale request");
      }
      const result = await submit(pending);
      if (result.kind === "unknown") {
        checkoutNotice = result.code === "in_progress" ? "Order still processing. Retry this same order later."
          : result.code === "idempotency_conflict" ? "Order details conflict. Ask the operator to check the request ID."
          : "Confirmation is missing. Retry this same order to avoid a duplicate.";
      } else if (result.kind === "rejected") {
        persist(cart);
        pending = null;
        checkoutNotice = result.code === "insufficient_stock"
          ? "Not enough stock. Reduce the quantity or choose another city."
          : "Order rejected before payment. Your cart is saved. Review it and try again.";
      } else {
        persist({});
        cart = {};
        pending = null;
        checkoutNotice = "";
        showReceipt(result.receipt);
      }
    });
  } catch {
    storageFailure();
  } finally {
    submitting = false;
    updateCart();
    if (cartDrawer.inert) showToast(receipt ? "Demo order confirmed" : "Open your cart to review the order");
    else if (receipt) receiptPanel.querySelector("button").focus();
    else if (!checkoutButton.disabled) checkoutButton.focus();
  }
}

checkoutButton.addEventListener("click", placeOrder);
window.addEventListener("storage", (event) => {
  if ((event.key === cartKey || event.key === null) && event.newValue !== cartRevision) {
    storageFailure();
    checkoutButton.disabled = true;
  }
});

function openCart() {
  updateCart();
  cartDrawer.inert = false;
  document.querySelectorAll("body > header, body > main, body > footer").forEach((node) => { node.inert = true; });
  cartDrawer.classList.add("is-open");
  cartDrawer.setAttribute("aria-hidden", "false");
  drawerBackdrop.hidden = false;
  document.body.classList.add("has-drawer");
  cartDrawer.querySelector(".close-drawer").focus();
}

function closeCart() {
  if (cartDrawer.inert) return;
  document.querySelectorAll("body > header, body > main, body > footer").forEach((node) => { node.inert = false; });
  document.querySelector("#cartOpen").focus();
  cartDrawer.inert = true;
  cartDrawer.classList.remove("is-open");
  cartDrawer.setAttribute("aria-hidden", "true");
  drawerBackdrop.hidden = true;
  document.body.classList.remove("has-drawer");
}

function openDetails(id) {
  const product = products.find((item) => item.id === id);
  if (!product) return;
  const details = Object.entries(product.details).map(([label, value]) => `<div><small>${escapeHtml(label)}</small><strong>${escapeHtml(value)}</strong></div>`).join("");
  document.querySelector("#detailContent").innerHTML = `<button class="icon-button dialog-close detail-dialog-close" type="button" aria-label="Close"><svg class="icon"><use href="#i-close"></use></svg></button>
    <div class="detail-layout"><div class="detail-photo">${photo(product)}</div>
    <div class="detail-copy"><h2 id="detailTitle">${escapeHtml(product.name)}</h2><div class="product-rating"><span class="star">★</span><span class="rating-value">${product.rating.toFixed(1)}</span><span>·</span><span>${countLabel(product.reviews, "review")}</span></div><p>${escapeHtml(product.description)}</p><div class="detail-specs">${details}</div><div class="product-stock${available(product) ? "" : " unavailable"}"><span class="stock-dot"></span>${escapeHtml(stockLabel(product))}</div><div class="detail-price">${money(product.price_cents)}</div><button class="button button-primary button-wide" type="button" data-detail-add="${escapeHtml(product.id)}" ${available(product) && !frozen() ? "" : "disabled"}>Add to cart</button></div></div>`;
  detailDialog.showModal();
}

function openCompare() {
  const selected = products.filter((product) => compared.has(product.id));
  const content = document.querySelector("#compareContent");
  if (!selected.length) {
    content.innerHTML = `<div class="compare-empty">Use the compare icon on a product to add it here.<br />Compare up to four products at a time.</div>`;
  } else {
    const rows = [
      ["Price", (product) => money(product.price_cents)],
      ["Category", (product) => product.category],
      ["Specifications", (product) => product.spec],
      ["Rating", (product) => `★ ${product.rating.toFixed(1)} · ${countLabel(product.reviews, "review")}`],
      ["Availability", (product) => stockLabel(product)],
    ];
    content.innerHTML = `<div class="compare-table-wrap"><table class="compare-table"><thead><tr><th></th>${selected.map((product) => `<td><div class="compare-product">${photo(product)}<strong>${escapeHtml(product.name)}</strong><button type="button" class="compare-remove" data-compare="${escapeHtml(product.id)}">Remove</button></div></td>`).join("")}</tr></thead><tbody>${rows.map(([label, value]) => `<tr><th>${escapeHtml(label)}</th>${selected.map((product) => `<td>${escapeHtml(value(product))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  }
  if (!compareDialog.open) compareDialog.showModal();
}

document.addEventListener("click", async (event) => {
  if (!event.target.closest("#catalogToggle, #catalogMenu")) {
    document.querySelector("#catalogMenu").hidden = true;
    document.querySelector("#catalogToggle").setAttribute("aria-expanded", "false");
  }
  const categoryButton = event.target.closest("[data-category]");
  if (categoryButton) {
    setCategory(categoryButton.dataset.category);
    return;
  }
  const addButton = event.target.closest("[data-add]");
  if (addButton) { addToCart(addButton.dataset.add); return; }
  const detailAdd = event.target.closest("[data-detail-add]");
  if (detailAdd) { addToCart(detailAdd.dataset.detailAdd); detailDialog.close(); return; }
  const favoriteButton = event.target.closest("[data-favorite]");
  if (favoriteButton) { toggleSet(favorites, "circuit-harbor-favorites", favoriteButton.dataset.favorite, "favorites"); return; }
  const compareButton = event.target.closest("[data-compare]");
  if (compareButton) {
    const id = compareButton.dataset.compare;
    if (!compared.has(id) && compared.size >= 4) { showToast("Compare up to four products at a time"); return; }
    toggleSet(compared, "circuit-harbor-compare", id, "comparison");
    if (compareDialog.open) {
      openCompare();
      compareDialog.querySelector(".compare-remove, .dialog-close").focus();
    }
    return;
  }
  const detailsButton = event.target.closest("[data-details]");
  if (detailsButton) { openDetails(detailsButton.dataset.details); return; }
  const quantityButton = event.target.closest("[data-quantity]");
  if (quantityButton) {
    const id = quantityButton.dataset.quantity;
    await editCart(() => {
      const next = cart[id] + Number(quantityButton.dataset.delta);
      if (next <= 0) delete cart[id];
      else if (next < cart[id] || next <= Math.min(maxQuantity, products.find((item) => item.id === id).available_units)) {
        cart[id] = next;
      }
    });
    const next = [...cartItems.querySelectorAll("[data-quantity]")].filter((button) => button.dataset.quantity === id);
    (next.find((button) => button.dataset.delta === quantityButton.dataset.delta && !button.disabled)
      ?? next[0] ?? cartDrawer.querySelector(".close-drawer")).focus();
    return;
  }
  const removeButton = event.target.closest("[data-remove]");
  if (removeButton) {
    await editCart(() => { delete cart[removeButton.dataset.remove]; });
    (cartItems.querySelector("[data-remove]") ?? cartDrawer.querySelector(".close-drawer")).focus();
    return;
  }
  if (event.target.closest(".close-drawer") || event.target === drawerBackdrop) { closeCart(); return; }
  if (event.target.closest(".dialog-close")) {
    const dialog = event.target.closest("dialog");
    if (dialog?.open) dialog.close();
  }
});

document.querySelector("#searchForm").addEventListener("submit", (event) => {
  event.preventDefault();
  showingFavorites = false;
  visibleLimit = pageSize;
  searchTerm = searchInput.value.trim();
  activeCategory = "All";
  renderProducts();
  document.querySelector("#productsTitle").focus({ preventScroll: true });
  document.querySelector("#products").scrollIntoView({ block: "start" });
});
searchInput.addEventListener("input", () => {
  showingFavorites = false;
  visibleLimit = pageSize;
  searchTerm = searchInput.value.trim();
  activeCategory = "All";
  renderProducts();
});
sortSelect.addEventListener("change", () => { sortMode = sortSelect.value; visibleLimit = pageSize; renderProducts(); });
showMoreProducts.addEventListener("click", () => {
  const firstNew = visibleLimit;
  visibleLimit += pageSize;
  renderProducts();
  productGrid.children[firstNew]?.querySelector(".product-name").focus();
});
document.querySelector("#resetFilters").addEventListener("click", () => { showingFavorites = false; searchInput.value = ""; searchTerm = ""; activeCategory = "All"; visibleLimit = pageSize; renderProducts(); });
document.querySelector("#catalogToggle").addEventListener("click", (event) => {
  const menu = document.querySelector("#catalogMenu");
  const isOpen = !menu.hidden;
  menu.hidden = isOpen;
  event.currentTarget.setAttribute("aria-expanded", String(!isOpen));
  if (!isOpen) menu.querySelector("button").focus();
});
document.querySelector("#cartOpen").addEventListener("click", openCart);
document.querySelector("#compareOpen").addEventListener("click", openCompare);
document.querySelector("#favoritesOpen").addEventListener("click", () => {
  activeCategory = "All";
  visibleLimit = pageSize;
  searchInput.value = "";
  searchTerm = "";
  showingFavorites = true;
  renderProducts();
  document.querySelector("#productsTitle").focus({ preventScroll: true });
  document.querySelector("#products").scrollIntoView({ block: "start" });
});
document.querySelector("#cityButton").addEventListener("click", () => { renderCityOptions(); cityDialog.showModal(); });
cityList.addEventListener("click", (event) => {
  const choice = event.target.closest("[data-city-id]");
  if (choice) selectCity(choice.dataset.cityId);
});
document.querySelector("#storesButton").addEventListener("click", () => { renderStores(); storesDialog.showModal(); });
document.querySelector("#detailDialog").addEventListener("click", (event) => {
  if (event.target === detailDialog) detailDialog.close();
});
document.querySelector("#compareDialog").addEventListener("click", (event) => {
  if (event.target === compareDialog) compareDialog.close();
});
cityDialog.addEventListener("click", (event) => { if (event.target === cityDialog) cityDialog.close(); });
storesDialog.addEventListener("click", (event) => { if (event.target === storesDialog) storesDialog.close(); });
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  closeCart();
  const menu = document.querySelector("#catalogMenu");
  if (!menu.hidden) {
    menu.hidden = true;
    const toggle = document.querySelector("#catalogToggle");
    toggle.setAttribute("aria-expanded", "false");
    toggle.focus();
  }
});

const retryCatalog = document.querySelector("#retryCatalog");

async function startStore() {
  const manual = !retryCatalog.hidden;
  retryCatalog.hidden = true;
  resultsSummary.textContent = "Loading products…";
  try {
    await initializeStore();
    if (manual) document.querySelector("#productsTitle").focus();
  } catch (error) {
    console.warn("Storefront initialization failed", error.name);
    resultsSummary.textContent = "Products are temporarily unavailable. Try loading the catalog again.";
    productGrid.hidden = true;
    retryCatalog.hidden = false;
    if (manual) retryCatalog.focus();
  }
}

retryCatalog.addEventListener("click", () => {
  if (!retryCatalog.hidden) startStore();
});
startStore();
