/*
 * CENTRA dashboard pages for product stores (state.kind === "product"). Loaded by management.html after its own
 * script, so it uses that page's globals: state, render, reload, call, modal, close, toast, head, stat, esc, $.
 * It changes the side menu (storeNav), adds pages (StorePages) and handles store buttons (storeAct).
 * Data: /api/dashboard/store/* (products, pickups) is fetched here and kept in `S`; the general dashboard state
 * (/api/dashboard/state) carries storeStats, pickupPayment, timers.
 */
(function () {
  const SERVICE_NAV = navItems;
  const STORE_NAV = [["home", "⌂", "Dashboard"], ["pickups", "🛍", "Pickup orders"], ["products", "▦", "Products"], ["scan", "⌁", "Scan"],
    ["storepay", "₹", "Payments"], ["profile", "◇", "Store profile"], ["subscription", "♕", "Subscription"], ["notifications", "♧", "Notifications"]];
  const S = { products: [], productsAt: 0, orders: [], ordersAt: 0, loading: {}, pf: "all", pq: "", of: "active", shown: 150,
    scanMode: "stock", scanLog: [], pick: new Set(), catQ: "", catCat: "", catItems: [], catCats: [] };
  const rs = (n) => "₹" + Number(n || 0).toLocaleString("en-IN", { minimumFractionDigits: Number(n) % 1 ? 2 : 0, maximumFractionDigits: 2 });
  const isStore = () => state.kind === "product";
  const API = "/api/dashboard/store";
  const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
  const ago = (iso) => { if (!iso) return ""; const m = Math.round((Date.now() - new Date(iso)) / 60000); return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} h ago` : new Date(iso).toLocaleDateString("en-IN", { day: "numeric", month: "short" }); };
  const left = (iso) => { if (!iso) return ""; const m = Math.ceil((new Date(iso) - Date.now()) / 60000); return m <= 0 ? "time's up" : m < 60 ? `${m} min left` : `${Math.floor(m / 60)} h ${m % 60} min left`; };

  // ------------------------------------------------------------------ menu
  window.storeNav = function () {
    navItems = isStore() ? STORE_NAV : SERVICE_NAV;
    const nb = document.querySelector(".newbk");
    if (nb) nb.style.display = isStore() ? "none" : "";
    if (isStore() && !STORE_NAV.some((x) => x[0] === state.page)) state.page = "home";
    if (isStore()) Scanner.stop();
    document.body.classList.toggle("store-mode", isStore());
    const biz = document.querySelector(".side .biz");
    if (biz && isStore() && biz.firstChild && biz.firstChild.nodeType === 3) biz.firstChild.textContent = ((state.storeType || {}).icon || "🛍") + " ";
  };
  const css = document.createElement("style");
  css.textContent = "body.store-mode .itemmain>strong{display:block}body.store-mode .itemmain>span.muted{display:block;margin-top:2px}" +
    "body.store-mode .tablewrap input[type=number]{padding:8px 10px}@media(max-width:700px){body.store-mode .ptable{min-width:0!important;width:100%}body.store-mode .tablewrap{overflow:visible}body.store-mode .ptable thead{display:none}body.store-mode .ptable,body.store-mode .ptable tbody{display:block}body.store-mode .ptable tr{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px 10px;padding:12px 0;border-bottom:1px solid var(--line)}body.store-mode .ptable td{display:block;border:0;padding:0}body.store-mode .ptable td:first-child,body.store-mode .ptable td:last-child{grid-column:1/-1}body.store-mode .ptable td[data-l]:before{content:attr(data-l);display:block;font-size:11px;color:var(--muted);font-weight:700}body.store-mode .ptable td:nth-child(4){display:none}body.store-mode .ptable input[type=number]{width:100%!important}}";
  document.head.appendChild(css);

  // ------------------------------------------------------------------ data
  async function fetchList(kind, force) {
    const at = kind + "At";
    if (S.loading[kind] || (!force && Date.now() - S[at] < 4000)) return;
    S.loading[kind] = true;
    try {
      const r = await Centra.get(`${API}/${kind === "products" ? "products" : "pickups"}`);
      if (kind === "products") { S.products = r.products; S.packAvailable = r.packAvailable; } else S.orders = r.orders;
      S[at] = Date.now();
      if (isStore() && ((kind === "products" && ["products", "home"].includes(state.page)) || (kind === "orders" && ["pickups", "home", "storepay"].includes(state.page)))) render();
    } catch (e) { toast(e.message); } finally { S.loading[kind] = false; }
  }
  const need = (kind) => { if (Date.now() - S[kind + "At"] > 4000) fetchList(kind); };
  function refreshAll() { fetchList("orders", true); fetchList("products", true); reload(); }

  // ------------------------------------------------------------------ dashboard
  function storeHome() {
    need("orders");
    const st = state.storeStats || {}, hr = new Date().getHours(), greet = hr < 12 ? "Good morning" : hr < 17 ? "Good afternoon" : "Good evening";
    const fresh = S.orders.filter((o) => o.status === "requested");
    const t = state.storeType || {};
    return `${head(`${greet}${state.owner && state.owner.name ? ", " + esc(state.owner.name.split(" ")[0]) : ""}`, `${esc(t.icon || "")} ${esc(state.business.name)} · ${esc(t.name || "Store")} · ${esc(state.business.city)}`)}
      ${st.needPrice ? `<div class="alert"><span>₹</span><div style="flex:1"><b>${st.needPrice} product${st.needPrice > 1 ? "s" : ""} need a price</b><br>Customers only see items with a price. Add prices in Products.</div><button class="btn primary small" data-act="st-goto" data-value="products" data-f="price">Add prices</button></div>` : ""}
      ${!st.products ? `<div class="alert"><span>▦</span><div style="flex:1"><b>Add your products to start taking orders</b><br>Pick from the CENTRA list, add your store pack, scan packets or upload a sheet.</div><button class="btn primary small" data-act="st-add">Add products</button></div>` : ""}
      <div class="grid stats">
        ${stat("New orders", st.requested || 0, `Accept within ${state.pickupTimers ? state.pickupTimers.accept : 15} min`, "🛍")}
        ${stat("To hand over", (st.accepted || 0) + (st.ready || 0), "Accepted, waiting for the customer", "⇄")}
        ${stat("Payments to check", st.claimed || 0, "Customers who say they paid by UPI", "₹")}
        ${stat("Collected today", st.collectedToday || 0, rs(st.collectedValueToday) + " handed over", "✓")}
      </div>
      <div class="grid cols">
        <section class="panel"><div class="panelhead"><div><h2>New orders</h2><p>Check the shelf, then accept or lower quantities.</p></div><button class="btn secondary small" data-page="pickups">All orders</button></div>
          ${fresh.length ? fresh.slice(0, 5).map(orderRowCompact).join("") : `<p class="muted">No new orders right now. New orders ring and show here.</p>`}</section>
        <section class="panel"><div class="panelhead"><div><h2>Your store page</h2><p>Share it so customers can order for pickup.</p></div><span class="status ${state.planActive ? "confirmed" : "cancelled"}">${state.planActive ? "Live" : "Plan expired"}</span></div>
          <div class="linkbox"><span>↗</span><span class="linkurl">${esc(state.bookingUrl)}</span><button class="btn secondary small" data-act="copy">Copy</button><button class="btn secondary small" data-act="share">Share</button></div>
          <div class="divider"></div>
          <div class="itemrow"><div class="itemmain"><strong>${st.listed || 0} of ${st.products || 0} products shown to customers</strong><span class="muted">${st.outOfStock || 0} sold out online · ${st.reservedUnits || 0} units reserved for pickups</span></div><button class="btn secondary small" data-page="products">Products</button></div>
          <div class="itemrow"><div class="itemmain"><strong>Customers pay: ${esc(payName(state.pickupPayMode))}</strong><span class="muted">Change it in Payments.</span></div><button class="btn secondary small" data-page="storepay">Payments</button></div>
          <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap"><button class="btn primary" data-act="st-scanmode" data-value="handover">⌁ Scan pickup QR</button><button class="btn secondary" data-act="st-scanmode" data-value="stock">Scan to add stock</button></div></section>
      </div>`;
  }
  const payName = (m) => ({ shop: "at the store", upi: "UPI to your account", centra: "online via CENTRA" })[m] || "at the store";
  function orderRowCompact(o) {
    return `<div class="itemrow"><div class="itemmain"><strong>${esc(o.customer)} · ${esc(o.code)}</strong><span class="muted">${o.items.length} item${o.items.length > 1 ? "s" : ""} · ${rs(o.requestedTotal)} · ${esc(ago(o.created))} · <b style="color:var(--red)">${esc(left(o.acceptBy))}</b></span></div>
      <button class="btn primary small" data-act="st-accept" data-id="${o.id}">Review</button></div>`;
  }

  // ------------------------------------------------------------------ pickups
  const PAY_CLASS = { paid: "confirmed", claimed: "requested", pending: "awaiting-payment", refund_due: "cancelled", refunded: "completed", none: "" };
  const ST_CLASS = { requested: "requested", accepted: "confirmed", ready: "confirmed", collected: "completed", declined: "rejected", cancelled: "cancelled", expired: "cancelled" };
  function pickups() {
    need("orders");
    const groups = { active: ["requested", "accepted", "ready"], new: ["requested"], collect: ["accepted", "ready"], done: ["collected", "declined", "cancelled", "expired"] };
    const q = (state.query || "").toLowerCase();
    let rows = S.orders.filter((o) => groups[S.of].includes(o.status) || (S.of === "active" && o.payStatus === "refund_due"));
    if (q) rows = rows.filter((o) => [o.code, o.customer, o.phone].some((x) => String(x || "").toLowerCase().includes(q)));
    const n = (k) => S.orders.filter((o) => groups[k].includes(o.status)).length;
    return `${head("Pickup orders", "Accept orders from your real stock, then hand them over by scanning the customer's pickup QR.", `<button class="btn primary" data-act="st-scanmode" data-value="handover">⌁ Scan pickup QR</button>`)}
      <div class="toolbar"><div class="tabs">${[["active", "Active"], ["new", "New"], ["collect", "To hand over"], ["done", "Done (30 days)"]].map(([k, l]) => `<button class="${S.of === k ? "active" : ""}" data-act="st-of" data-value="${k}">${l}${k !== "done" ? ` (${n(k)})` : ""}</button>`).join("")}</div>
        <input data-search placeholder="Search code, name or phone" value="${esc(state.query || "")}" aria-label="Search orders"></div>
      ${S.loading.orders && !S.ordersAt ? `<div class="panel"><p class="muted">Loading orders…</p></div>` : rows.length ? rows.map(orderCard).join("") : `<div class="panel"><p class="muted">${S.of === "done" ? "No finished orders in the last 30 days." : "Nothing here right now."}</p></div>`}`;
  }
  function orderCard(o) {
    const qtyOf = (i) => o.status === "collected" ? i.collected : (o.status === "requested" ? i.requested : i.accepted);
    let timer = "";
    if (o.status === "requested") timer = `Accept: ${left(o.acceptBy)}`;
    else if (o.payStatus === "pending") timer = `Customer pays: ${left(o.payBy)}`;
    else if (["accepted", "ready"].includes(o.status)) timer = `Collect: ${left(o.collectBy)}`;
    const btns = [];
    if (o.status === "requested") btns.push(`<button class="btn primary small" data-act="st-accept" data-id="${o.id}">Accept…</button>`, `<button class="btn secondary small" data-act="st-decline" data-id="${o.id}">Decline</button>`);
    if (["accepted", "ready"].includes(o.status)) {
      btns.push(`<button class="btn primary small" data-act="st-collect" data-id="${o.id}">Hand over…</button>`);
      if (o.status === "accepted") btns.push(`<button class="btn secondary small" data-act="st-ready" data-id="${o.id}">Mark packed</button>`);
      if (o.payMode === "upi" && ["pending", "claimed"].includes(o.payStatus)) btns.push(`<button class="btn secondary small" data-act="st-pay" data-value="received" data-id="${o.id}">Payment received</button>`);
      if (o.payMode === "upi" && o.payStatus === "claimed") btns.push(`<button class="btn secondary small" data-act="st-pay" data-value="not_received" data-id="${o.id}">Not received</button>`);
      btns.push(`<button class="btn secondary small" data-act="st-cancel" data-id="${o.id}">Cancel</button>`);
    }
    if (o.payStatus === "refund_due") btns.push(`<button class="btn secondary small" data-act="st-pay" data-value="refunded" data-id="${o.id}">Refund sent</button>`);
    return `<div class="panel" style="margin-bottom:12px">
      <div class="panelhead"><div><h2 style="font-size:17px">${esc(o.customer)} <span class="muted" style="font-weight:600">· ${esc(o.code)}</span></h2>
        <p>${o.phone ? `<a href="tel:${esc(o.phone)}">${esc(o.phone)}</a> · ` : ""}${esc(o.when)}${timer ? ` · <b>${esc(timer)}</b>` : ""}</p></div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end"><span class="status ${ST_CLASS[o.status] || ""}">${esc(o.statusLabel)}</span>${o.payMode !== "shop" || o.payStatus === "refund_due" ? `<span class="status ${PAY_CLASS[o.payStatus] || ""}">${esc(o.payLabel)}${o.upiRef ? " · ref " + esc(o.upiRef) : ""}</span>` : ""}</div></div>
      ${o.items.map((i) => `<div class="itemrow"><div class="itemmain"><strong>${esc(i.name)}</strong><span class="muted">${rs(i.price)} each</span></div>
        <span>${qtyOf(i) !== i.requested ? `<s class="muted">${i.requested}</s> ` : ""}<b>× ${qtyOf(i)}</b></span></div>`).join("")}
      ${o.note ? `<p class="notice">Note: ${esc(o.note)}</p>` : ""}
      ${o.payStatus === "refund_due" ? `<p class="notice">Send ${rs(o.refund)} back to the customer by UPI, then tap “Refund sent”.</p>` : ""}
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-top:10px"><b>Total ${rs(o.total)}</b><div style="display:flex;gap:6px;flex-wrap:wrap">${btns.join("")}</div></div>
      ${o.codeLocked ? `<p class="notice" style="color:var(--red)">Too many wrong pickup codes: hand-over is locked for this order.</p>` : ""}</div>`;
  }
  const orderById = (id) => S.orders.find((o) => o.id === Number(id));
  function acceptModal(o) {
    modal(`Accept ${esc(o.code)}`, `<form id="stAcceptForm" data-id="${o.id}"><p class="muted">Check your shelf. Lower a quantity if you have less. The customer is told, and pays only for what you accept.</p>
      ${o.items.map((i) => `<div class="itemrow"><div class="itemmain"><strong>${esc(i.name)}</strong><span class="muted">Asked for ${i.requested} · ${rs(i.price)} each</span></div>
        <input type="number" name="q${i.id}" min="0" max="${i.requested}" value="${i.requested}" data-price="${i.price}" style="width:76px" aria-label="Quantity to give"></div>`).join("")}
      <div class="itemrow"><div class="itemmain"><strong>New total</strong></div><b id="stAccTot">${rs(o.requestedTotal)}</b></div>
      <div style="display:flex;gap:8px;margin-top:14px"><button class="btn primary" type="submit">Accept order</button><button class="btn secondary" type="button" data-act="close">Not now</button></div></form>`);
  }
  function collectModal(o, code) {
    modal(`Hand over ${esc(o.code)}`, `<form id="stCollectForm" data-id="${o.id}">
      <div class="field"><label>Customer's pickup code</label><input name="code" inputmode="numeric" autocomplete="off" maxlength="40" placeholder="6 digits, or scan the QR" value="${esc(code || "")}" required></div>
      ${code ? `<p class="notice">Code checked ✓ · ${esc(o.customer)}</p>` : `<p class="muted small">Ask the customer to show the QR from their order page. <a href="#" data-act="st-scanmode" data-value="handover">Scan it instead</a></p>`}
      <p class="muted">Anything missing? Enter how many you're <b>not</b> handing over. The total drops${o.payMode === "centra" ? " and the customer is refunded" : o.payMode === "upi" ? " and you owe the difference back" : ""}.</p>
      ${o.items.filter((i) => i.accepted).map((i) => `<div class="itemrow"><div class="itemmain"><strong>${esc(i.name)}</strong><span class="muted">Giving ${i.accepted} · ${rs(i.price)} each</span></div>
        <label class="muted small">Missing <input type="number" name="m${i.id}" min="0" max="${i.accepted}" value="0" data-price="${i.price}" data-acc="${i.accepted}" style="width:64px"></label></div>`).join("")}
      <div class="itemrow"><div class="itemmain"><strong>${o.payMode === "shop" ? "Collect from customer" : "Order total"}</strong></div><b id="stColTot">${rs(o.total)}</b></div>
      <div style="display:flex;gap:8px;margin-top:14px"><button class="btn primary" type="submit">Hand over · stock goes down</button><button class="btn secondary" type="button" data-act="close">Cancel</button></div></form>`);
    setTimeout(() => { const i = document.querySelector('#stCollectForm [name="code"]'); if (i && !code) i.focus(); }, 50);
  }

  // ------------------------------------------------------------------ products
  function products() {
    need("products");
    const q = S.pq.toLowerCase().split(/\s+/).filter(Boolean);
    const all = S.products;
    const F = { all: (p) => p.active, price: (p) => p.active && !p.price, sold: (p) => p.active && p.price && p.available <= 0, hidden: (p) => !p.active };
    const rows = all.filter(F[S.pf]).filter((p) => q.every((w) => (p.label + " " + p.category + " " + p.barcode).toLowerCase().includes(w)));
    const count = (k) => all.filter(F[k]).length;
    return `${head("Products", "Set prices and exact stock. “Online” is what customers can order: stock minus units reserved for accepted pickups.",
      `<button class="btn primary" data-act="st-add">＋ Add products</button> <button class="btn secondary" data-act="st-scanmode" data-value="stock">⌁ Scan</button>`)}
      <div class="toolbar"><div class="tabs">${[["all", "All"], ["price", "Needs price"], ["sold", "Sold out"], ["hidden", "Hidden"]].map(([k, l]) => `<button class="${S.pf === k ? "active" : ""}" data-act="st-pf" data-value="${k}">${l} (${count(k)})</button>`).join("")}</div>
        <input id="stPq" placeholder="Search name, brand or barcode" value="${esc(S.pq)}" aria-label="Search products"></div>
      ${S.loading.products && !S.productsAt ? `<div class="panel"><p class="muted">Loading products…</p></div>` : !all.length ? `<div class="panel"><h2>No products yet</h2><p class="muted">Start with the CENTRA list: tick what you sell, or add your whole store pack in one tap.</p><button class="btn primary" data-act="st-add">Add products</button></div>` :
      `<div class="panel tablewrap"><table class="table ptable"><thead><tr><th>Product</th><th style="width:110px">Price ₹</th><th style="width:96px">In stock</th><th style="width:80px">Reserved</th><th style="width:80px">Online</th><th style="width:120px"></th></tr></thead><tbody>
        ${rows.slice(0, S.shown).map((p) => `<tr data-pid="${p.id}"><td><strong>${esc(p.name)}</strong><div class="muted small">${esc([p.brand, p.size, p.category].filter(Boolean).join(" · "))}${p.barcode ? ` · <span title="Barcode">▌▌${esc(p.barcode)}</span>` : ""}</div></td>
          <td data-l="Price ₹"><input type="number" min="0" step="0.5" value="${p.price || ""}" placeholder="Set" data-pf="price" data-id="${p.id}" style="width:96px${p.price ? "" : ";border-color:var(--red)"}" aria-label="Price"></td>
          <td data-l="In stock"><input type="number" min="0" step="1" value="${p.stock}" data-pf="stock" data-id="${p.id}" style="width:80px" aria-label="Stock"></td>
          <td data-l="Reserved">${p.reserved || "–"}</td><td data-l="Online"><b style="color:${p.available > 0 && p.price ? "var(--green)" : "var(--muted)"}">${p.price ? p.available : "–"}</b></td>
          <td style="white-space:nowrap"><button class="btn secondary small" data-act="st-edit" data-id="${p.id}">Edit</button> ${p.active ? `<button class="btn secondary small" data-act="st-hide" data-id="${p.id}" title="Hide from customers">Hide</button>` : `<button class="btn secondary small" data-act="st-show" data-id="${p.id}">Show</button>`}</td></tr>`).join("")}
      </tbody></table>${rows.length > S.shown ? `<button class="btn secondary" style="margin-top:10px" data-act="st-more">Show more (${rows.length - S.shown} left)</button>` : ""}
      ${!rows.length ? `<p class="muted">Nothing matches.</p>` : ""}</div>`}`;
  }
  async function saveField(id, field, value) {
    const p = S.products.find((x) => x.id === Number(id));
    try {
      const r = await Centra.put(`${API}/products/${id}`, { [field]: value === "" ? 0 : value });
      Object.assign(p, r.product);
      toast(`${p.name}: ${field === "price" ? "price " + rs(p.price) : "stock " + p.stock}`);
      const row = document.querySelector(`tr[data-pid="${id}"]`);
      if (row) { row.children[3].textContent = p.reserved || "–"; row.children[4].innerHTML = `<b style="color:${p.available > 0 && p.price ? "var(--green)" : "var(--muted)"}">${p.price ? p.available : "–"}</b>`; const pi = row.querySelector('[data-pf="price"]'); pi.style.borderColor = p.price ? "" : "var(--red)"; }
      reload();
    } catch (e) { toast(e.message); }
  }
  function productForm(p, prefill) {
    const v = p || prefill || {};
    return `<form id="stProductForm" data-id="${p ? p.id : ""}" data-catalog="${v.catalogId || ""}"><div class="formgrid">
      <div class="field full"><label>Name</label><input name="name" required maxlength="120" value="${esc(v.name || "")}" ${v.catalogId && !p ? "readonly" : ""}></div>
      <div class="field"><label>Brand</label><input name="brand" maxlength="60" value="${esc(v.brand || "")}" ${v.catalogId && !p ? "readonly" : ""}></div>
      <div class="field"><label>Size / pack</label><input name="size" maxlength="30" placeholder="1 kg, 500 ml, pack of 10" value="${esc(v.size || "")}" ${v.catalogId && !p ? "readonly" : ""}></div>
      <div class="field"><label>Category</label><input name="category" maxlength="40" list="stCats" value="${esc(v.category || "")}"><datalist id="stCats">${[...new Set(S.products.map((x) => x.category).filter(Boolean))].map((c) => `<option value="${esc(c)}">`).join("")}</datalist></div>
      <div class="field"><label>Barcode (optional)</label><input name="barcode" inputmode="numeric" maxlength="14" value="${esc(v.barcode || "")}"></div>
      <div class="field"><label>Price ₹</label><input name="price" type="number" min="0" step="0.5" value="${v.price || ""}" required></div>
      <div class="field"><label>MRP ₹ (optional)</label><input name="mrp" type="number" min="0" step="0.5" value="${v.mrp || ""}"></div>
      <div class="field"><label>In stock</label><input name="stock" type="number" min="0" step="1" value="${v.stock != null ? v.stock : ""}" required></div>
      </div><div style="display:flex;gap:8px;margin-top:14px"><button class="btn primary" type="submit">${p ? "Save" : "Add product"}</button><button class="btn secondary" type="button" data-act="close">Cancel</button></div></form>`;
  }
  function addModal(tab) {
    tab = tab || "list";
    const tabs = [["list", "From the CENTRA list"], ["pack", "Store pack"], ["type", "Type it"], ["csv", "Excel / CSV"]];
    let body = "";
    if (tab === "list") body = `<p class="muted">Search and tick what you sell. Set prices and stock afterwards in Products.</p>
      <div style="display:flex;gap:8px"><input id="stCatQ" placeholder="Search e.g. atta, parle, notebook" value="${esc(S.catQ)}" style="flex:1"><select id="stCatCat"><option value="">All categories</option>${S.catCats.map((c) => `<option ${S.catCat === c ? "selected" : ""}>${esc(c)}</option>`).join("")}</select></div>
      <div id="stCatList" style="max-height:46vh;overflow:auto;margin-top:10px"></div>
      <div style="display:flex;gap:8px;margin-top:12px;align-items:center"><button class="btn primary" data-act="st-bulk" id="stBulkBtn" disabled>Add ticked</button><span class="muted small">Can't find it? Use “Type it”.</span></div>`;
    else if (tab === "pack") body = S.packAvailable ? `<p>Adds the common items a <b>${esc((state.storeType || {}).name || "store")}</b> usually sells, in one tap. Items you already have are skipped.</p><p class="muted">They start without a price and hidden from customers until you set a price. Remove anything you don't stock with “Hide”.</p><button class="btn primary" data-act="st-pack">Add store pack</button>` : `<p class="muted">There's no store pack for this store type yet. Use the list instead.</p>`;
    else if (tab === "type") body = productForm(null, { stock: 0 });
    else body = `<p>Upload a sheet saved as <b>CSV</b> (in Excel: File → Save as → CSV UTF-8). Columns: <code>name, barcode, price, stock, mrp, brand, size, category</code>. Only <b>name</b> is required.</p>
      <p class="muted">Rows that match a product you already have (same barcode, or same name) update its price and stock. Bad rows are listed and skipped.</p>
      <a class="btn secondary" href="${API}/import-template" download>Download template</a>
      <div class="field" style="margin-top:12px"><label>Your CSV file</label><input type="file" id="stCsv" accept=".csv,text/csv"></div><div id="stCsvOut"></div>`;
    modal("Add products", `<div class="tabs" style="margin-bottom:12px">${tabs.map(([k, l]) => `<button class="${tab === k ? "active" : ""}" data-act="st-addtab" data-value="${k}">${l}</button>`).join("")}</div>${body}`);
    if (tab === "list") { catSearch(); const qi = $("#stCatQ"); qi.focus(); qi.addEventListener("input", debounce((e) => { S.catQ = e.target.value; catSearch(); }, 250)); $("#stCatCat").addEventListener("change", (e) => { S.catCat = e.target.value; catSearch(); }); }
    if (tab === "csv") $("#stCsv").addEventListener("change", uploadCsv);
  }
  async function catSearch() {
    const box = $("#stCatList");
    if (!box) return;
    try {
      const r = await Centra.get(`${API}/catalog?${new URLSearchParams({ q: S.catQ, category: S.catCat })}`);
      S.catItems = r.items;
      if (!S.catCats.length && r.categories.length) { S.catCats = r.categories; const sel = $("#stCatCat"); if (sel) sel.innerHTML = `<option value="">All categories</option>` + r.categories.map((c) => `<option>${esc(c)}</option>`).join(""); }
      drawCat();
    } catch (e) { box.innerHTML = `<p class="muted">${esc(e.message)}</p>`; }
  }
  function drawCat() {
    const box = $("#stCatList");
    if (!box) return;
    box.innerHTML = S.catItems.length ? S.catItems.map((c) => `<label class="itemrow" style="cursor:${c.inStore ? "default" : "pointer"}"><input type="checkbox" data-pick="${c.id}" ${c.inStore ? "checked disabled" : S.pick.has(c.id) ? "checked" : ""}>
      <div class="itemmain" style="margin-left:8px"><strong>${esc(c.label)}</strong><span class="muted">${esc(c.category)}${c.inStore ? " · already in your store" : ""}</span></div></label>`).join("") : `<p class="muted">Nothing found. Try another word, or add it with “Type it”.</p>`;
    const b = $("#stBulkBtn"); if (b) { b.disabled = !S.pick.size; b.textContent = S.pick.size ? `Add ${S.pick.size} ticked` : "Add ticked"; }
  }
  async function uploadCsv(e) {
    const f = e.target.files[0], out = $("#stCsvOut");
    if (!f) return;
    out.innerHTML = `<p class="muted">Reading ${esc(f.name)}…</p>`;
    try {
      const r = await Centra.upload(`${API}/import`, f);
      out.innerHTML = `<p class="notice">${r.added} added · ${r.updated} updated${r.errors.length ? ` · ${r.errors.length} skipped` : ""}</p>${r.errors.length ? `<div style="max-height:30vh;overflow:auto">${r.errors.map((x) => `<div class="muted small">Row ${x.row}: ${esc(x.error)}</div>`).join("")}</div>` : ""}`;
      fetchList("products", true); reload();
    } catch (err) { out.innerHTML = `<p class="notice" style="color:var(--red)">${esc(err.message)}</p>`; }
    e.target.value = "";
  }

  // ------------------------------------------------------------------ scan
  function scanPage() {
    const ok = Scanner.supported(), hand = S.scanMode === "handover";
    setTimeout(startCam, 0);
    return `${head("Scan", hand ? "Scan the customer's pickup QR to hand over their order." : "Scan many: every scan of a product you have adds 1 to its stock. New barcodes open a quick add form.")}
      <div class="tabs" style="margin-bottom:12px"><button class="${hand ? "" : "active"}" data-act="st-scanmode" data-value="stock">Add stock</button><button class="${hand ? "active" : ""}" data-act="st-scanmode" data-value="handover">Hand over pickup</button></div>
      <div class="grid cols"><section class="panel">
        ${ok ? `<video id="stCam" style="width:100%;max-height:52vh;border-radius:14px;background:#111;object-fit:cover" muted playsinline></video><p class="muted small" id="stCamMsg">Point the camera at the ${hand ? "QR code" : "barcode"}. Hold steady.</p>`
             : `<p class="notice">This browser can't scan with the camera (iPhone Safari can't yet). Type the code below, or use Chrome on Android. A USB / Bluetooth barcode scanner also works here.</p>`}
        <form id="stScanForm" style="display:flex;gap:8px;margin-top:10px"><input name="code" ${hand ? 'placeholder="PK-ABC234 123456"' : 'inputmode="numeric" placeholder="Barcode number"'} autocomplete="off" style="flex:1" ${ok ? "" : "autofocus"} aria-label="Code"><button class="btn primary" type="submit">${hand ? "Check" : "Add"}</button></form>
      </section><section class="panel"><h2>${hand ? "How hand-over works" : "This session"}</h2>
        ${hand ? `<ol class="muted"><li>Customer shows the QR on their order page.</li><li>You scan it (or type the order code and 6-digit pickup code).</li><li>Tick anything missing, hand over. Stock goes down by what you gave.</li></ol>`
               : (S.scanLog.length ? S.scanLog.slice(0, 30).map((l) => `<div class="itemrow"><div class="itemmain"><strong>${esc(l.name)}</strong><span class="muted">${esc(l.code)}</span></div><span class="status ${l.ok ? "confirmed" : "cancelled"}">${esc(l.msg)}</span></div>`).join("") : `<p class="muted">Scanned items show here.</p>`)}
      </section></div>`;
  }
  async function startCam() {
    const v = $("#stCam");
    if (!v || state.page !== "scan") return;
    try { await Scanner.start(v, { formats: S.scanMode === "handover" ? Scanner.QR : Scanner.PRODUCT, onCode: onScan }); }
    catch (e) { const m = $("#stCamMsg"); if (m) m.textContent = e.message; }
  }
  let scanBusy = false;
  async function onScan(code) {
    if (scanBusy) return;
    scanBusy = true;
    try {
      if (S.scanMode === "handover") {
        const r = await Centra.post(`${API}/pickups/verify`, { code });
        Scanner.stop();
        const o = r.order;
        S.orders = S.orders.filter((x) => x.id !== o.id).concat([o]);
        const pin = (code.match(/\b(\d{6})\b/) || [])[1] || "";
        collectModal(o, pin);
      } else {
        const digits = code.replace(/\D/g, "");
        const r = await Centra.post(`${API}/scan`, { barcode: digits });
        if (r.match === "product") {
          const a = await Centra.post(`${API}/scan-add`, { barcode: digits });
          S.scanLog.unshift({ code: digits, name: a.product.label, msg: `stock ${a.product.stock}`, ok: true });
          const i = S.products.findIndex((p) => p.id === a.product.id); if (i >= 0) S.products[i] = a.product;
          toast(`+1 ${a.product.name} · stock ${a.product.stock}`);
          if (state.page === "scan") { const keep = $("#stCam") && $("#stCam").srcObject; if (!keep) render(); else redrawLog(); }
        } else {
          Scanner.stop();
          const item = r.item || {};
          modal(r.match === "catalog" ? "Add this product" : "New barcode", `${r.match === "catalog" ? `<p class="muted">Found in the CENTRA list. Set your price and stock.</p>` : `<p class="muted">This barcode isn't known yet. Type what it is: next time any CENTRA store scans it, it's recognised.</p>`}
            ${productForm(null, { catalogId: item.id, name: item.name, brand: item.brand, size: item.size, category: item.category, barcode: r.barcode, stock: 1 })}`);
        }
      }
    } catch (e) {
      toast(e.message);
      if (S.scanMode === "stock") { S.scanLog.unshift({ code, name: "Not added", msg: e.message.slice(0, 40), ok: false }); redrawLog(); }
    } finally { setTimeout(() => { scanBusy = false; }, 600); }
  }
  function redrawLog() { if (state.page !== "scan") return; const p = document.querySelectorAll("#view .panel")[1]; if (p) p.innerHTML = `<h2>This session</h2>` + S.scanLog.slice(0, 30).map((l) => `<div class="itemrow"><div class="itemmain"><strong>${esc(l.name)}</strong><span class="muted">${esc(l.code)}</span></div><span class="status ${l.ok ? "confirmed" : "cancelled"}">${esc(l.msg)}</span></div>`).join(""); }

  // ------------------------------------------------------------------ payments + subscription
  function storePay() {
    need("orders");
    const cur = state.pickupPayment || "shop", eff = state.pickupPayMode || "shop";
    const opt = (k, t, d, dis) => `<label class="plan ${cur === k ? "selected" : ""}" style="display:block;cursor:${dis ? "not-allowed" : "pointer"};opacity:${dis ? .55 : 1}"><input type="radio" name="pp" value="${k}" ${cur === k ? "checked" : ""} ${dis ? "disabled" : ""}> <b>${t}</b><p class="muted" style="margin:4px 0 0">${d}</p></label>`;
    const owed = S.orders.filter((o) => o.payStatus === "refund_due"), check = S.orders.filter((o) => o.payStatus === "claimed");
    return `${head("Payments", "Choose how pickup customers pay you. Pickups are always the full bill.")}
      ${cur !== eff ? `<div class="alert"><span>!</span><div>New orders currently use <b>${esc(payName(eff))}</b> because ${cur === "upi" ? "your UPI ID is missing" : "online payment isn't switched on"}.</div></div>` : ""}
      <div class="grid cols"><section class="panel"><h2>How customers pay</h2><form id="stPayForm" style="display:grid;gap:10px;margin-top:10px">
        ${opt("shop", "Pay at the store", "Customer pays you at the counter when collecting. Simplest.")}
        ${opt("upi", "UPI straight to you", `After you accept, the customer has ${state.pickupTimers ? state.pickupTimers.pay : 30} min to pay your UPI ID and tap “I've paid”. You confirm in your UPI app. CENTRA never touches this money.`)}
        ${opt("centra", "Online via CENTRA", state.pickupOnline ? "Card / UPI / netbanking through CENTRA. Held until you scan the pickup QR, then paid to your bank." : "Not switched on yet for your store.", !state.pickupOnline)}
        <div class="formgrid"><div class="field"><label>Your UPI ID</label><input name="upiId" value="${esc(state.upiId || "")}" placeholder="name@okaxis"></div><div class="field"><label>Name on the UPI account</label><input name="upiName" value="${esc(state.upiName || "")}"></div></div>
        <button class="btn primary" type="submit">Save</button></form></section>
      <section class="panel"><h2>To do</h2>
        ${check.length ? check.map((o) => `<div class="itemrow"><div class="itemmain"><strong>Check ${rs(o.total)} from ${esc(o.customer)}</strong><span class="muted">${esc(o.code)}${o.upiRef ? " · UPI ref " + esc(o.upiRef) : ""}</span></div><button class="btn primary small" data-act="st-pay" data-value="received" data-id="${o.id}">Received</button></div>`).join("") : ""}
        ${owed.length ? owed.map((o) => `<div class="itemrow"><div class="itemmain"><strong>Send back ${rs(o.refund)} to ${esc(o.customer)}</strong><span class="muted">${esc(o.code)} · ${o.phone ? esc(o.phone) : ""}</span></div><button class="btn secondary small" data-act="st-pay" data-value="refunded" data-id="${o.id}">Refund sent</button></div>`).join("") : ""}
        ${!check.length && !owed.length ? `<p class="muted">Nothing to check or send back.</p>` : ""}</section></div>`;
  }
  function storeSubscription() {
    return `${head("Subscription", "Your CENTRA Store plan.")}<div class="grid cols"><section class="panel"><h2>Current plan</h2><div class="plan selected" style="margin-top:14px"><span class="status ${state.planActive ? "confirmed" : "cancelled"}">${state.planActive ? "ACTIVE" : "EXPIRED"}</span><div class="price">Store plan</div><p class="muted">Product listing, pickup orders, scanning and stock.</p><div class="divider"></div><p class="muted">Active until: <b>${esc(state.renewal)}</b></p><p class="muted">Billing: monthly</p><button class="btn primary" data-act="renew" data-value="monthly">Renew plan</button></div></section></div>`;
  }

  window.StorePages = { pickups, products, scan: scanPage, storepay: storePay };
  const baseHome = window.dashboard, baseSub = window.subscription;
  window.storePage = function (page) {           // called by render() for every page
    if (!isStore()) return null;
    if (page === "home") return storeHome();
    if (page === "subscription") return storeSubscription();
    return window.StorePages[page] ? window.StorePages[page]() : null;
  };
  void baseHome; void baseSub;

  // ------------------------------------------------------------------ actions
  window.storeAct = function (el) {
    const a = el.dataset.act, id = el.dataset.id, v = el.dataset.value;
    const o = id ? orderById(id) : null;
    const done = (p, msg) => call(p, msg).then(() => { close(); fetchList("orders", true); fetchList("products", true); }, () => {});
    switch (a) {
      case "st-goto": state.page = v; if (el.dataset.f) S.pf = el.dataset.f; render(); break;
      case "st-of": S.of = v; render(); break;
      case "st-pf": S.pf = v; S.shown = 150; render(); break;
      case "st-more": S.shown += 300; render(); break;
      case "st-add": S.pick.clear(); addModal("list"); break;
      case "st-addtab": addModal(v); break;
      case "st-bulk": if (S.pick.size) call(Centra.post(`${API}/products/bulk`, { catalog_ids: [...S.pick] }), "Added. Now set prices and stock.").then((r) => { S.pick.clear(); close(); state.page = "products"; S.pf = "price"; fetchList("products", true); void r; }, () => {}); break;
      case "st-pack": el.disabled = true; call(Centra.post(`${API}/products/pack`), null).then((r) => { toast(`${r.added} products added. Set prices to show them to customers.`); close(); state.page = "products"; S.pf = "price"; fetchList("products", true); }, () => { el.disabled = false; }); break;
      case "st-edit": { const p = S.products.find((x) => x.id === Number(id)); if (p) modal("Edit product", productForm(p)); break; }
      case "st-hide": call(Centra.del(`${API}/products/${id}`), "Hidden from customers").then(() => fetchList("products", true), () => {}); break;
      case "st-show": call(Centra.put(`${API}/products/${id}`, { active: true }), "Shown to customers").then(() => fetchList("products", true), () => {}); break;
      case "st-accept": if (o) acceptModal(o); else { state.page = "pickups"; render(); } break;
      case "st-decline": if (o) modal(`Decline ${esc(o.code)}`, `<form id="stDeclineForm" data-id="${o.id}"><p class="muted">The customer is told straight away. Nothing is charged.</p><div class="field"><label>Reason</label><select name="reason"><option>Out of stock</option><option>Closing soon</option><option>Can't prepare in time</option><option>Other</option></select></div><div style="display:flex;gap:8px;margin-top:12px"><button class="btn primary" type="submit">Decline order</button><button class="btn secondary" type="button" data-act="close">Back</button></div></form>`); break;
      case "st-ready": done(Centra.post(`${API}/pickups/${id}/ready`), "Marked packed. Customer told."); break;
      case "st-collect": if (o) collectModal(o, ""); break;
      case "st-cancel": if (o && confirm(`Cancel ${o.code}? Reserved items go back on the shelf${o.payMode === "centra" && o.payStatus === "paid" ? " and the customer is refunded" : ""}.`)) done(Centra.post(`${API}/pickups/${id}/cancel`), "Order cancelled"); break;
      case "st-pay": if (v !== "not_received" || confirm("Cancel this order because the UPI money didn't arrive?")) done(Centra.post(`${API}/pickups/${id}/payment`, { action: v }), { received: "Payment confirmed", not_received: "Order cancelled", refunded: "Refund marked as sent" }[v]); break;
      case "st-scanmode": S.scanMode = v; close(); state.page = "scan"; render(); window.scrollTo({ top: 0 }); break;
      default: break;
    }
  };

  // ------------------------------------------------------------------ forms and inputs
  document.addEventListener("submit", (e) => {
    const f = e.target;
    if (!f.id || !f.id.startsWith("st")) return;
    e.preventDefault();
    const d = new FormData(f);
    if (f.id === "stAcceptForm") {
      const o = orderById(f.dataset.id);
      const lines = o.items.map((i) => ({ item_id: i.id, qty: Number(d.get("q" + i.id)) }));
      if (lines.every((l) => !l.qty)) { toast("Nothing to give: decline the order instead."); return; }
      call(Centra.post(`${API}/pickups/${o.id}/accept`, { lines }), "Accepted. Units reserved and customer told.").then(() => { close(); fetchList("orders", true); fetchList("products", true); }, () => {});
    } else if (f.id === "stDeclineForm") {
      call(Centra.post(`${API}/pickups/${f.dataset.id}/decline`, { reason: d.get("reason") }), "Order declined").then(() => { close(); fetchList("orders", true); }, () => {});
    } else if (f.id === "stCollectForm") {
      const o = orderById(f.dataset.id);
      const missing = o.items.filter((i) => i.accepted).map((i) => ({ item_id: i.id, qty: Number(d.get("m" + i.id) || 0) })).filter((m) => m.qty);
      call(Centra.post(`${API}/pickups/${o.id}/collect`, { code: String(d.get("code") || "").trim(), missing }), null)
        .then((r) => { toast(`Handed over ${r.order.code}${r.order.payMode === "shop" ? " · collect " + rs(r.order.total) : ""}`); close(); fetchList("orders", true); fetchList("products", true); }, () => {});
    } else if (f.id === "stProductForm") {
      const body = Object.fromEntries(d);
      const req = f.dataset.id ? Centra.put(`${API}/products/${f.dataset.id}`, body) : Centra.post(`${API}/products`, f.dataset.catalog ? { ...body, catalog_id: Number(f.dataset.catalog) } : body);
      call(req, f.dataset.id ? "Saved" : "Product added").then(() => { close(); fetchList("products", true); if (state.page === "scan") startCam(); }, () => {});
    } else if (f.id === "stPayForm") {
      const pp = d.get("pp");
      call(Centra.put("/api/dashboard/settings", { upiId: d.get("upiId").trim(), upiName: d.get("upiName").trim() }).then(() => Centra.put(`${API}/settings`, { pickupPayment: pp })), "Payment settings saved").catch(() => {});
    } else if (f.id === "stScanForm") {
      const code = String(d.get("code") || "").trim();
      if (code) onScan(code);
      f.reset();
    }
  });
  document.addEventListener("change", (e) => {
    const t = e.target;
    if (t.dataset && t.dataset.pf) saveField(t.dataset.id, t.dataset.pf, t.value);
    if (t.dataset && t.dataset.pick) { const n = Number(t.dataset.pick); if (t.checked) S.pick.add(n); else S.pick.delete(n); drawCat(); }
  });
  document.addEventListener("input", (e) => {
    const t = e.target;
    if (t.id === "stPq") { S.pq = t.value; const pos = t.selectionStart; render(); const i = $("#stPq"); if (i) { i.focus(); i.setSelectionRange(pos, pos); } }
    const acc = t.closest && t.closest("#stAcceptForm");
    if (acc) { let s = 0; acc.querySelectorAll("input[data-price]").forEach((x) => { s += Number(x.dataset.price) * Math.max(0, Math.min(Number(x.value) || 0, Number(x.max))); }); $("#stAccTot").textContent = rs(s); }
    const col = t.closest && t.closest("#stCollectForm");
    if (col && t.dataset.acc) { let s = 0; col.querySelectorAll("input[data-acc]").forEach((x) => { s += Number(x.dataset.price) * (Number(x.dataset.acc) - Math.max(0, Math.min(Number(x.value) || 0, Number(x.dataset.acc)))); }); $("#stColTot").textContent = rs(s); }
  });
  // New orders arrive as notifications (the page's SSE listener calls reload()): refresh store lists too.
  const baseReload = window.reload;
  window.reload = async function () { const r = await baseReload(); if (isStore()) { fetchList("orders"); } return r; };
  void refreshAll;
})();
