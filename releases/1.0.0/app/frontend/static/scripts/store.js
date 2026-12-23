/*
 * CENTRA customer store pages (served as store.html):
 *   /<slug>           store page: browse, basket, place a pickup order
 *   /pickup?token=…   the customer's order: status, timers, pay (UPI / online), pickup QR, cancel
 *   /stores           find an item at nearby stores
 * Everything shown comes from /api/public/*. Values are escaped before they reach the page.
 */
(function () {
  const app = document.getElementById("app");
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const money = (n) => "₹" + Number(n || 0).toLocaleString("en-IN", { minimumFractionDigits: Number(n) % 1 ? 2 : 0, maximumFractionDigits: 2 });
  const qs = new URLSearchParams(location.search);
  let toastTimer;
  function toast(msg) {
    let t = document.querySelector(".toast");
    if (!t) { t = document.createElement("div"); t.className = "toast"; t.setAttribute("role", "status"); document.body.appendChild(t); }
    t.textContent = msg; t.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 3500);
  }
  const sheetBg = document.getElementById("sheetBg"), sheet = document.getElementById("sheet");
  function openSheet(html) { sheet.innerHTML = html; sheetBg.classList.add("on"); document.body.style.overflow = "hidden"; }
  function closeSheet() { sheetBg.classList.remove("on"); document.body.style.overflow = ""; }
  sheetBg.addEventListener("click", (e) => { if (e.target === sheetBg) closeSheet(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSheet(); });
  function fail(msg) { app.innerHTML = `<div class="card empty"><h2>${esc(msg)}</h2><p><a href="/stores">Find a store</a></p></div>`; }
  function left(iso) {
    if (!iso) return null;
    const ms = new Date(iso) - Date.now();
    if (ms <= 0) return "time's up";
    const m = Math.floor(ms / 60000), h = Math.floor(m / 60);
    return h ? `${h} h ${m % 60} min left` : `${Math.max(m, 1)} min left`;
  }

  // ------------------------------------------------------------------ store page
  const store = { data: null, q: "", cat: "", cart: {} };
  const cartKey = (slug) => "centra.cart." + slug;
  function loadCart(slug) { try { return JSON.parse(localStorage.getItem(cartKey(slug)) || "{}"); } catch (e) { return {}; } }
  function saveCart() { try { localStorage.setItem(cartKey(store.data.slug), JSON.stringify(store.cart)); } catch (e) { /* private mode */ } }

  async function storePage(slug) {
    try { store.data = await Centra.get("/api/public/stores/" + encodeURIComponent(slug)); }
    catch (e) { return fail(e.status === 404 ? "This store page isn't available." : e.message); }
    const d = store.data;
    document.title = d.name + " | Order for pickup";
    store.q = qs.get("q") || "";
    const byId = Object.fromEntries(d.products.map((p) => [p.id, p]));
    for (const [id, q] of Object.entries(loadCart(slug))) {          // keep only what can still be ordered
      const p = byId[id];
      if (p && p.available > 0) store.cart[id] = Math.min(q, p.available, 99);
    }
    const payText = { shop: "Pay at the store", upi: "Pay by UPI after the store accepts", centra: "Pay online after the store accepts" }[d.payMode];
    app.innerHTML = `
      <section class="card hero">
        <div class="mark">${d.logo ? `<img src="${esc(d.logo)}" alt="">` : esc(d.icon)}</div>
        <div><div class="type">${esc(d.type)}</div><h1>${esc(d.name)}</h1>
          <div class="meta"><span>📍 ${esc(d.address)}</span><span>🕘 ${esc(d.days.join(", "))} · ${esc(d.hours)}</span>${d.phone ? `<span>📞 <a href="tel:${esc(d.phone)}">${esc(d.phone)}</a></span>` : ""}</div></div>
      </section>
      <div class="how">
        <div><b><i>1</i>Order</b>Pick items and send the order.</div>
        <div><b><i>2</i>Store confirms</b>Within ${d.acceptMinutes} min, from real stock.</div>
        <div><b><i>3</i>Pay</b>${esc(payText)}.</div>
        <div><b><i>4</i>Collect</b>Show your pickup QR at the counter.</div>
      </div>
      <div class="tools">
        <label class="search"><span aria-hidden="true">🔎</span><input id="q" type="search" placeholder="Search ${esc(d.name)}" value="${esc(store.q)}" autocomplete="off" aria-label="Search products"></label>
        <div class="chips" id="chips"></div>
      </div>
      <div class="grid" id="grid"></div>`;
    document.getElementById("q").addEventListener("input", (e) => { store.q = e.target.value; drawGrid(); });
    drawChips(); drawGrid(); drawCartBar();
  }
  function drawChips() {
    const cats = store.data.categories;
    document.getElementById("chips").innerHTML = cats.length < 2 ? "" :
      [["", "All"], ...cats.map((c) => [c, c])].map(([v, l]) => `<button type="button" class="chip ${store.cat === v ? "on" : ""}" data-act="cat" data-v="${esc(v)}">${esc(l)}</button>`).join("");
  }
  function visible() {
    const words = store.q.toLowerCase().split(/\s+/).filter(Boolean);
    return store.data.products.filter((p) => (!store.cat || p.category === store.cat) &&
      words.every((w) => (p.label + " " + p.category).toLowerCase().includes(w)));
  }
  function stepper(p) {
    const q = store.cart[p.id] || 0;
    if (!q) return `<button type="button" class="btn sm" data-act="add" data-id="${p.id}">Add</button>`;
    return `<span class="step"><button type="button" data-act="minus" data-id="${p.id}" aria-label="One less">−</button><span>${q}</span><button type="button" data-act="add" data-id="${p.id}" aria-label="One more" ${q >= Math.min(p.available, 99) ? "disabled" : ""}>+</button></span>`;
  }
  function drawGrid() {
    const list = visible(), g = document.getElementById("grid");
    if (!store.data.products.length) { g.innerHTML = `<div class="card empty" style="grid-column:1/-1">This store hasn't listed products for online orders yet.</div>`; return; }
    if (!list.length) { g.innerHTML = `<div class="card empty" style="grid-column:1/-1">Nothing matches “${esc(store.q)}”. Try another word.</div>`; return; }
    g.innerHTML = list.map((p) => `
      <article class="card prod" id="p${p.id}">
        <div class="cat">${esc(p.category)}</div>
        <h3>${esc(p.name)}</h3><div class="sub">${esc([p.brand, p.size].filter(Boolean).join(" · "))}</div>
        <div class="row"><span class="price">${money(p.price)}${p.mrp ? `<s>${money(p.mrp)}</s>` : ""}</span>
          ${p.available > 0 ? stepper(p) : `<span class="sold">Sold out</span>`}</div>
      </article>`).join("");
  }
  function cartLines() {
    const byId = Object.fromEntries(store.data.products.map((p) => [p.id, p]));
    return Object.entries(store.cart).filter(([id, q]) => q > 0 && byId[id]).map(([id, q]) => ({ p: byId[id], q }));
  }
  function drawCartBar() {
    const lines = cartLines(), n = lines.reduce((a, l) => a + l.q, 0), bar = document.getElementById("cartbar");
    bar.hidden = !n;
    if (n) {
      document.getElementById("cartCount").textContent = `🧺 ${n} item${n > 1 ? "s" : ""} · Review order`;
      document.getElementById("cartTotal").textContent = money(lines.reduce((a, l) => a + l.p.price * l.q, 0)) + " →";
    }
  }
  function setQty(id, delta) {
    const p = store.data.products.find((x) => x.id === Number(id));
    if (!p) return;
    const q = Math.max(0, Math.min((store.cart[id] || 0) + delta, p.available, 99));
    if (q) store.cart[id] = q; else delete store.cart[id];
    if (delta > 0 && q === p.available && (store.cart[id] || 0) === p.available) toast(`That's all ${p.available} available online.`);
    saveCart();
    const card = document.getElementById("p" + id);
    if (card) card.querySelector(".row").lastElementChild.outerHTML = stepper(p);
    drawCartBar();
    if (sheetBg.classList.contains("on") && document.getElementById("cartLines")) drawCart();
  }
  function savedContact() { try { return JSON.parse(localStorage.getItem("centra.contact") || "{}"); } catch (e) { return {}; } }
  function drawCart() {
    const lines = cartLines(), d = store.data, c = savedContact();
    if (!lines.length) { closeSheet(); return; }
    const total = lines.reduce((a, l) => a + l.p.price * l.q, 0);
    const pay = { shop: `You pay ${esc(d.name)} at the counter when you collect.`,
      upi: `After the store accepts, you get ${d.payMinutes} minutes to pay by UPI straight to the store.`,
      centra: `After the store accepts, you get ${d.payMinutes} minutes to pay online. CENTRA holds the money until you collect.` }[d.payMode];
    const keep = document.getElementById("cartForm") ? Object.fromEntries(new FormData(document.getElementById("cartForm"))) : null;
    openSheet(`
      <button class="x" type="button" data-act="close" aria-label="Close">×</button>
      <h2>Your order</h2><p class="muted small">${esc(d.name)} · pickup only</p>
      <div id="cartLines">${lines.map((l) => `<div class="line"><div class="n"><b>${esc(l.p.label)}</b><small>${money(l.p.price)} each</small></div>
        <span class="step"><button type="button" data-act="minus" data-id="${l.p.id}" aria-label="One less">−</button><span>${l.q}</span><button type="button" data-act="add" data-id="${l.p.id}" aria-label="One more" ${l.q >= Math.min(l.p.available, 99) ? "disabled" : ""}>+</button></span>
        <b style="min-width:70px;text-align:right">${money(l.p.price * l.q)}</b></div>`).join("")}</div>
      <div class="tot"><span>Total</span><span>${money(total)}</span></div>
      <div class="note">The store checks its shelf and accepts within ${d.acceptMinutes} minutes. If something is short, they may lower the quantity and your total goes down. ${pay}</div>
      <form id="cartForm" autocomplete="on">
        <div class="two"><label class="field"><span>Your name</span><input name="name" required autocomplete="name" value="${esc((keep || c).name || "")}"></label>
        <label class="field"><span>Phone</span><input name="phone" required inputmode="tel" autocomplete="tel" value="${esc((keep || c).phone || "")}"></label></div>
        <label class="field"><span>Email (order updates and your pickup QR)</span><input name="email" type="email" required autocomplete="email" value="${esc((keep || c).email || "")}"></label>
        <label class="field"><span>Note for the store (optional)</span><textarea name="note" rows="2" maxlength="300">${esc((keep || {}).note || "")}</textarea></label>
        <div id="cartErr"></div>
        <button class="btn block" type="submit" id="placeBtn">Place pickup order · ${money(total)}</button>
        <p class="muted small center">By ordering you agree to the <a href="/terms" target="_blank">terms</a>. Collect within ${d.collectHours} hours of acceptance.</p>
      </form>`);
    document.getElementById("cartForm").addEventListener("submit", placeOrder);
  }
  async function placeOrder(e) {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target)), btn = document.getElementById("placeBtn");
    btn.disabled = true; btn.textContent = "Sending your order…";
    try {
      const r = await Centra.post(`/api/public/stores/${encodeURIComponent(store.data.slug)}/orders`, {
        items: cartLines().map((l) => ({ product_id: l.p.id, qty: l.q })), name: f.name, phone: f.phone, email: f.email, note: f.note });
      try {
        localStorage.setItem("centra.contact", JSON.stringify({ name: f.name, phone: f.phone, email: f.email }));
        const mine = JSON.parse(localStorage.getItem("centra.orders") || "[]");
        mine.unshift({ token: r.token, code: r.code, store: store.data.name, at: Date.now() });
        localStorage.setItem("centra.orders", JSON.stringify(mine.slice(0, 20)));
        localStorage.removeItem(cartKey(store.data.slug));
      } catch (x) { /* storage off: the order link is also emailed */ }
      location.href = "/pickup?token=" + encodeURIComponent(r.token);
    } catch (err) {
      document.getElementById("cartErr").innerHTML = `<div class="note err">${esc(err.message)}</div>`;
      if (err.code === "not_enough" || err.code === "item_gone") {          // refresh stock so the basket is honest
        const fresh = await Centra.get("/api/public/stores/" + encodeURIComponent(store.data.slug)).catch(() => null);
        if (fresh) { store.data = fresh; for (const id of Object.keys(store.cart)) { const p = fresh.products.find((x) => x.id === Number(id)); if (!p || !p.available) delete store.cart[id]; else store.cart[id] = Math.min(store.cart[id], p.available); } saveCart(); drawGrid(); drawCartBar(); }
      }
      btn.disabled = false; btn.textContent = "Try again";
    }
  }

  // ------------------------------------------------------------------ order page
  let orderTimer;
  async function orderPage(token) {
    let o;
    try { o = await Centra.get("/api/public/pickup?token=" + encodeURIComponent(token)); }
    catch (e) { return fail(e.status === 404 ? "This order link isn't valid." : e.message); }
    document.title = `Order ${o.code} | ${o.store.name}`;
    const steps = [["Ordered", true], ["Accepted", ["accepted", "ready", "collected"].includes(o.status)]];
    if (o.payMode !== "shop") steps.push(["Paid", ["paid", "refund_due", "refunded"].includes(o.payStatus) && o.status !== "cancelled" || o.status === "collected"]);
    steps.push(["Ready", ["ready", "collected"].includes(o.status)], ["Collected", o.status === "collected"]);
    const closed = ["collected", "declined", "cancelled", "expired"].includes(o.status);
    const firstOpen = steps.findIndex((s) => !s[1]);
    let timer = "", timerIso = null;
    if (o.status === "requested") { timerIso = o.acceptBy; timer = "Store replies within"; }
    else if (o.payStatus === "pending" && o.payMode !== "shop") { timerIso = o.payBy; timer = "Pay within"; }
    else if (["accepted", "ready"].includes(o.status)) { timerIso = o.collectBy; timer = "Collect within"; }
    const headline = { requested: "Waiting for the store to accept", accepted: o.payStatus === "pending" ? "Accepted: please pay" : (o.payStatus === "claimed" ? "Payment sent: show your QR" : "Accepted: come and collect"),
      ready: "Packed and ready for pickup", collected: "Collected. Thank you!", declined: "The store couldn't take this order", cancelled: "Order cancelled", expired: "Order expired" }[o.status];
    const changed = o.items.some((i) => i.accepted != null && o.status !== "requested" && i.accepted !== i.requested);
    const expired = { not_accepted: "The store didn't accept in time. Nothing was charged.", not_paid: "The payment window closed, so the items went back on the shelf.", not_collected: "The order wasn't collected in time." }[o.closeReason] || "";
    app.innerHTML = `<div class="order">
      <section class="card status">
        <div class="muted small">${esc(o.store.name)} · order <span class="code">${esc(o.code)}</span></div>
        <div class="big">${esc(headline)}</div>
        ${timerIso && !closed ? `<span class="timer ${left(timerIso) === "time's up" ? "late" : ""}" data-iso="${esc(timerIso)}" data-label="${esc(timer)}">${esc(timer)} · ${esc(left(timerIso))}</span>` : ""}
        ${["declined", "cancelled", "expired"].includes(o.status) ? "" : `<div class="track">${steps.map((s, i) => `<div class="${s[1] ? "done" : (i === firstOpen ? "now" : "")}"><i>${s[1] ? "✓" : i + 1}</i>${s[0]}</div>`).join("")}</div>`}
        ${expired && o.status === "expired" ? `<div class="note">${esc(expired)}</div>` : ""}
        ${o.status === "declined" && o.closeReason && o.closeReason !== "declined" ? `<div class="note">Reason: ${esc(o.closeReason)}</div>` : ""}
        ${o.payStatus === "refunded" ? `<div class="note">${money(o.refund)} refunded to your payment method.</div>` : ""}
        ${o.payStatus === "refund_due" ? `<div class="note warn">The store owes you ${money(o.refund)}. They send it back by UPI.</div>` : ""}
      </section>
      ${payBox(o, token)}
      ${o.pickupCode ? `<section class="card box center"><h3>Your pickup QR</h3><p class="muted small">Show this at the counter. The store scans it to hand over your order.</p>
        <img class="qr" src="${o.pickupQr}" alt="Pickup QR code"><div class="muted small">or tell them the code</div><div class="pin">${esc(o.pickupCode)}</div>
        <p class="muted small">Keep it private: anyone with this code can collect the order.</p></section>` : ""}
      <section class="card box">
        <h3>Items</h3>${changed ? `<div class="chg">The store changed some quantities to match its shelf.</div>` : ""}
        ${o.items.map((i) => { const q = o.status === "collected" ? i.collected : (o.status === "requested" || i.accepted == null ? i.requested : i.accepted);
          return `<div class="line"><div class="n"><b>${esc(i.name)}</b><small>${money(i.price)} each</small></div>
          <span>${q !== i.requested ? `<s class="muted">${i.requested}</s> ` : ""}<b>× ${q}</b></span><b style="min-width:70px;text-align:right">${money(i.price * q)}</b></div>`; }).join("")}
        <div class="tot"><span>Total</span><span>${money(o.total)}</span></div>
        <p class="muted small">📍 ${esc(o.store.address)}${o.store.phone ? ` · 📞 <a href="tel:${esc(o.store.phone)}">${esc(o.store.phone)}</a>` : ""}</p>
        ${o.canCancel ? `<button class="btn danger block" type="button" data-act="cancel-order">Cancel order</button>` : ""}
      </section>
      <p class="center small"><a href="/${esc(o.store.slug)}">← Back to ${esc(o.store.name)}</a></p></div>`;
    const claim = document.getElementById("claimForm");
    if (claim) claim.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = claim.querySelector("button"); btn.disabled = true;
      try { await Centra.post("/api/public/pickup/claim", { token, ref: claim.ref.value }); toast("Thanks! The store will check its UPI app."); orderPage(token); }
      catch (err) { document.getElementById("claimErr").innerHTML = `<div class="note err">${esc(err.message)}</div>`; btn.disabled = false; }
    });
    app.dataset.token = token;
    clearInterval(orderTimer);
    if (!closed) orderTimer = setInterval(() => {
      document.querySelectorAll(".timer[data-iso]").forEach((t) => { const l = left(t.dataset.iso); t.textContent = `${t.dataset.label} · ${l}`; t.classList.toggle("late", l === "time's up"); });
    }, 20000);
    if (!closed && !sheetBg.classList.contains("on")) setTimeout(() => { if (app.dataset.token === token && !document.hidden && !document.activeElement.matches("input")) orderPage(token); }, 30000);
  }
  function payBox(o, token) {
    if (o.upi) return `<section class="card box"><h3>Pay ${money(o.total)} by UPI</h3>
      <p class="muted small">This goes straight to ${esc(o.upi.payee)}. Then tap “I've paid” so the store can check.</p>
      <img class="qr" src="${o.upi.qr}" alt="UPI QR code"><div class="muted small center" style="overflow-wrap:anywhere">${esc(o.upi.id)}</div>
      <a class="btn block" style="margin-top:10px" href="${esc(o.upi.link)}">Open UPI app</a>
      <form id="claimForm" style="margin-top:14px;border-top:1px solid var(--line);padding-top:12px">
        <label class="field"><span>UPI reference (12 digits, from your UPI app, optional)</span><input name="ref" inputmode="numeric" maxlength="35" autocomplete="off"></label>
        <div id="claimErr"></div><button class="btn block" type="submit">I've paid</button></form></section>`;
    if (o.payMode === "centra" && o.payStatus === "pending" && ["accepted", "ready"].includes(o.status))
      return `<section class="card box"><h3>Pay ${money(o.total)} online</h3><p class="muted small">CENTRA holds the money and pays the store when you collect. Missing items are refunded.</p>
        <button class="btn block" type="button" data-act="pay-online">Pay now</button><div id="payErr"></div></section>`;
    if (o.payStatus === "claimed") return `<section class="card box"><div class="note">You said you've paid${o.upiRef ? ` (ref ${esc(o.upiRef)})` : ""}. The store will confirm. You can still collect with your QR.</div></section>`;
    if (o.payMode === "shop" && ["accepted", "ready"].includes(o.status)) return `<section class="card box"><div class="note">Pay ${money(o.total)} at the store when you collect.</div></section>`;
    return "";
  }

  // ------------------------------------------------------------------ search page
  async function searchPage() {
    document.title = "Find an item nearby | CENTRA";
    document.getElementById("findLink").hidden = true;
    const q = qs.get("q") || "", area = qs.get("area") || localStorage.getItem("centra.area") || "", city = qs.get("city") || "";
    let mine = [];
    try { mine = JSON.parse(localStorage.getItem("centra.orders") || "[]").slice(0, 3); } catch (e) { /* ignore */ }
    app.innerHTML = `
      <section class="card find"><h1>Find it nearby</h1><p class="muted">See which local stores have an item in stock right now, then order for pickup.</p>
        <form id="findForm"><input name="q" placeholder="What do you need? e.g. toor dal" value="${esc(q)}" required aria-label="Item">
          <input name="area" placeholder="Your area, e.g. Kukatpally" value="${esc(area)}" aria-label="Area">
          <input name="city" placeholder="City" value="${esc(city)}" aria-label="City"><button class="btn" type="submit">Search</button></form></section>
      ${mine.length ? `<p class="small muted" style="margin:14px 2px 0">Your recent orders: ${mine.map((m) => `<a href="/pickup?token=${encodeURIComponent(m.token)}">${esc(m.code)} · ${esc(m.store)}</a>`).join(" · ")}</p>` : ""}
      <div id="results"></div>`;
    document.getElementById("findForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const f = Object.fromEntries(new FormData(e.target));
      try { if (f.area) localStorage.setItem("centra.area", f.area); } catch (x) { /* ignore */ }
      history.replaceState(null, "", "/stores?" + new URLSearchParams(f).toString());
      runSearch(f.q, f.area, f.city);
    });
    if (q) runSearch(q, area, city);
  }
  async function runSearch(q, area, city) {
    const box = document.getElementById("results");
    box.innerHTML = `<div class="skel" style="margin-top:12px"></div>`;
    try {
      const r = await Centra.get(`/api/public/search?${new URLSearchParams({ q, area, city })}`);
      box.innerHTML = r.results.length ? r.results.map((s) => `
        <article class="card res"><h3><a href="/${esc(s.slug)}?q=${encodeURIComponent(q)}">${esc(s.name)}</a>${s.match ? `<span class="tag">In your area</span>` : ""}</h3>
          <div class="muted small">📍 ${esc(s.address)} · 🕘 ${esc(s.hours)}</div>
          <div class="items">${s.items.map((i) => `<span class="it">${esc(i.label)}<b>${money(i.price)}</b></span>`).join("")}</div>
          <a class="btn sm" style="display:inline-block;margin-top:12px;text-decoration:none" href="/${esc(s.slug)}?q=${encodeURIComponent(q)}">Order for pickup →</a></article>`).join("")
        : `<div class="card empty" style="margin-top:12px">No store has “${esc(q)}” in stock right now${area ? " near " + esc(area) : ""}. Try a shorter word.</div>`;
    } catch (e) { box.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
  }

  // ------------------------------------------------------------------ actions
  document.addEventListener("click", async (e) => {
    const el = e.target.closest("[data-act]");
    if (!el) return;
    const act = el.dataset.act;
    if (act === "add") setQty(el.dataset.id, 1);
    else if (act === "minus") setQty(el.dataset.id, -1);
    else if (act === "cat") { store.cat = el.dataset.v; drawChips(); drawGrid(); }
    else if (act === "open-cart") drawCart();
    else if (act === "close") closeSheet();
    else if (act === "cancel-order") {
      if (!confirm("Cancel this order? Reserved items go back on the shelf.")) return;
      el.disabled = true;
      try { await Centra.post("/api/public/pickup/cancel", { token: app.dataset.token }); toast("Order cancelled."); orderPage(app.dataset.token); }
      catch (err) { toast(err.message); el.disabled = false; }
    } else if (act === "pay-online") {
      el.disabled = true;
      try { const order = await Centra.post("/api/public/pickup/pay", { token: app.dataset.token }); await Centra.pay(order); toast("Paid. Show your pickup QR at the store."); }
      catch (err) { if (err.code !== "dismissed") document.getElementById("payErr").innerHTML = `<div class="note err">${esc(err.message)}</div>`; }
      el.disabled = false; orderPage(app.dataset.token);
    }
  });

  const path = location.pathname.replace(/\/+$/, "");
  if (path === "/pickup") orderPage(qs.get("token") || "");
  else if (path === "/stores" || path === "") searchPage();
  else storePage(path.slice(1));
})();
