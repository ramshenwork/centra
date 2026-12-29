/*
 * CENTRA browser helper, shared by every page.
 * - Centra.api(): JSON calls with the X-Centra header the server requires on changes (CSRF guard).
 *   Errors are thrown as {status, code, message, ref, extra} with a message written for people; server
 *   errors (5xx) end with "(ref xxxxxxxx)", the request id to search for in the logs.
 * - Centra.pay(): opens Razorpay Checkout for an order created by the server, then hands the result
 *   back to the server to verify. With mock payments (development only) it shows a confirm box instead.
 *   For a plan paid by UPI straight to CENTRA (order.method "upi") it shows CENTRA's UPI id / QR and asks
 *   for the 12-digit UPI reference; it then resolves with {pending: true}: the CENTRA admin confirms later.
 */
(function () {
  async function api(method, url, body) {
    const opts = { method, headers: { "X-Centra": "1" }, credentials: "same-origin" };
    if (body instanceof FormData) opts.body = body;
    else if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    let res;
    try { res = await fetch(url, opts); }
    catch (e) { throw { status: 0, code: "network", message: "You appear to be offline. Check your connection and try again." }; }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      const err = (data && data.error) || {};
      const { code, message, ref, ...extra } = err;
      const rid = ref || res.headers.get("X-Request-Id") || "";
      let text = message || "Something went wrong. Please try again.";
      if (res.status >= 500 && rid && !text.includes(rid)) text += ` (ref ${rid})`;  // quote this ref to trace the failure
      throw { status: res.status, code: code || "error", message: text, ref: rid, extra };
    }
    return data;
  }

  let checkoutLoading = null;
  function loadCheckout() {
    if (window.Razorpay) return Promise.resolve();
    if (!checkoutLoading) checkoutLoading = new Promise((ok, fail) => {
      const s = document.createElement("script");
      s.src = "https://checkout.razorpay.com/v1/checkout.js";
      s.onload = ok;
      s.onerror = () => { checkoutLoading = null; fail({ message: "The payment window couldn't load. Check your connection and try again." }); };
      document.head.appendChild(s);
    });
    return checkoutLoading;
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }

  function payUpi(order) {
    return new Promise((resolve, reject) => {
      const rupees = (order.amount / 100).toLocaleString("en-IN", { style: "currency", currency: "INR" });
      const wrap = document.createElement("div");
      wrap.setAttribute("style", "position:fixed;inset:0;background:#24241966;display:grid;place-items:center;padding:16px;z-index:50");
      wrap.innerHTML = `<div role="dialog" aria-modal="true" aria-label="Pay by UPI" style="width:min(100%,380px);max-height:92vh;overflow:auto;background:#fffaf1;border-radius:20px;padding:22px;box-shadow:0 20px 80px #0003;font:14px/1.5 Inter,system-ui,sans-serif;color:#2c2b22">
        <div style="font-size:11px;letter-spacing:.16em;text-transform:uppercase;color:#59652e;font-weight:800">Pay by UPI</div>
        <h2 style="font-family:Georgia,serif;font-weight:500;margin:6px 0 4px">${esc(rupees)} to CENTRA</h2>
        <p style="margin:0 0 12px;color:#6b6656;font-size:13px">${esc(order.description || "")}</p>
        <img src="${esc(order.qr)}" alt="UPI QR code" style="display:block;width:180px;height:180px;margin:0 auto 10px;background:#fff;border-radius:12px">
        <p style="margin:0 0 4px;font-size:13px">UPI ID: <strong>${esc(order.upi_id)}</strong> · ${esc(order.payee)}</p>
        <p style="margin:0 0 12px;font-size:12px;color:#6b6656">Add the note “${esc(order.note)}” if your app allows it.</p>
        <a href="${esc(order.upi_link)}" style="display:block;text-align:center;border-radius:999px;background:#59652e;color:#fff;padding:11px;font-weight:700;text-decoration:none;margin-bottom:14px">Open UPI app</a>
        <label for="upiRefInput" style="font-size:12px;font-weight:700">After paying, enter the 12-digit UPI reference (UTR)</label>
        <input id="upiRefInput" inputmode="numeric" autocomplete="off" maxlength="14" placeholder="e.g. 412345678901" style="width:100%;box-sizing:border-box;margin:6px 0 4px;border:1px solid #d8cdb9;border-radius:12px;padding:11px;font-size:15px;background:#fff">
        <div id="upiRefError" style="color:#a94c3f;font-size:12px;min-height:18px"></div>
        <p style="font-size:11px;color:#6b6656;margin:4px 0 12px">CENTRA checks its bank account and turns your plan on, usually within a working day. You'll get an email.</p>
        <div style="display:flex;gap:8px"><button type="button" data-upi="cancel" style="flex:1;border-radius:999px;border:1px solid #d8cdb9;background:transparent;padding:11px;font-weight:700">Cancel</button>
        <button type="button" data-upi="done" style="flex:1;border-radius:999px;border:0;background:#59652e;color:#fff;padding:11px;font-weight:700">I've paid</button></div></div>`;
      document.body.appendChild(wrap);
      const input = wrap.querySelector("#upiRefInput"), err = wrap.querySelector("#upiRefError");
      const done = wrap.querySelector('[data-upi="done"]');
      wrap.querySelector('[data-upi="cancel"]').addEventListener("click", () => {
        wrap.remove(); reject({ code: "dismissed", message: "Payment was not completed." });
      });
      done.addEventListener("click", async () => {
        const ref = input.value.replace(/\s+/g, "");
        if (!/^\d{12}$/.test(ref)) { err.textContent = "Enter the 12-digit UPI reference from your UPI app."; return; }
        done.disabled = true; err.textContent = "";
        try { const r = await api("POST", order.claim_url, { order_id: order.order_id, ref }); wrap.remove(); resolve({ pending: true, ...r }); }
        catch (e) { done.disabled = false; err.textContent = e.message; }
      });
      input.focus();
    });
  }

  async function pay(order, prefill) {
    if (order.method === "upi") return payUpi(order);
    if (order.mock) {
      const rupees = (order.amount / 100).toLocaleString("en-IN", { style: "currency", currency: "INR" });
      if (!window.confirm("Development payment (no money moves)\n\n" + order.description + "\n" + rupees + "\n\nPress OK to simulate a successful payment."))
        throw { code: "dismissed", message: "Payment was not completed." };
      return api("POST", "/api/payments/mock-pay", { order_id: order.order_id });
    }
    await loadCheckout();
    return new Promise((resolve, reject) => {
      const rz = new window.Razorpay({
        key: order.key, order_id: order.order_id, amount: order.amount, currency: order.currency || "INR",
        name: order.name || "CENTRA", description: order.description || "", prefill: prefill || {},
        theme: { color: "#59652e" },
        handler: (resp) => api("POST", "/api/payments/verify", {
          order_id: resp.razorpay_order_id, payment_id: resp.razorpay_payment_id, signature: resp.razorpay_signature,
        }).then(resolve, reject),
        modal: { ondismiss: () => reject({ code: "dismissed", message: "Payment was not completed." }) },
      });
      rz.on("payment.failed", (r) => reject({ code: "failed", message: (r && r.error && r.error.description) || "The payment failed. Please try again." }));
      rz.open();
    });
  }

  window.Centra = {
    api,
    get: (u) => api("GET", u),
    post: (u, b) => api("POST", u, b === undefined ? {} : b),
    put: (u, b) => api("PUT", u, b),
    del: (u) => api("DELETE", u),
    upload: (u, file) => { const f = new FormData(); f.append("file", file); return api("POST", u, f); },
    pay,
    signOut: () => api("POST", "/api/auth/signout", {}).finally(() => { window.location.href = "/"; }),
  };
})();
