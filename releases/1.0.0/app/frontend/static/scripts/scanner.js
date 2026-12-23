/*
 * CENTRA phone scanner (self-hosted, no external library).
 * Uses the browser's built-in BarcodeDetector (Chrome / Edge on Android, Chrome on desktop with camera).
 * Where it doesn't exist (e.g. iPhone Safari) Scanner.supported() is false and the page shows the typed box,
 * which also works with a USB / Bluetooth barcode gun (they type the code and press Enter).
 *   Scanner.start(videoEl, {formats:[...], onCode(code)}) -> Promise   Scanner.stop()
 * The same code is ignored for 1.5 s so one packet held in front of the camera counts once.
 */
(function () {
  let stream = null, timer = null, detector = null, last = { code: "", at: 0 };
  const PRODUCT = ["ean_13", "ean_8", "upc_a", "upc_e"];
  const supported = () => "BarcodeDetector" in window && !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);

  async function start(video, opts) {
    stop();
    if (!supported()) throw { message: "This phone's browser can't scan with the camera. Type the code, or use Chrome on Android." };
    let formats = opts.formats || PRODUCT;
    try {
      const ok = await window.BarcodeDetector.getSupportedFormats();
      formats = formats.filter((f) => ok.includes(f));
    } catch (e) { /* older versions: try anyway */ }
    if (!formats.length) throw { message: "This browser can't read these codes. Type the code instead." };
    detector = new window.BarcodeDetector({ formats });
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 } }, audio: false });
    } catch (e) {
      throw { message: e && e.name === "NotAllowedError" ? "Camera permission was refused. Allow the camera for this site in your browser settings, or type the code."
                                                       : "The camera couldn't start. Type the code instead." };
    }
    video.srcObject = stream;
    video.setAttribute("playsinline", "");
    video.muted = true;
    await video.play().catch(() => {});
    const tick = async () => {
      if (!stream) return;
      try {
        if (video.readyState >= 2) {
          const found = await detector.detect(video);
          const code = found && found[0] && found[0].rawValue;
          const now = Date.now();
          if (code && (code !== last.code || now - last.at > 1500)) {
            last = { code, at: now };
            if (navigator.vibrate) navigator.vibrate(60);
            opts.onCode(code);
          } else if (code) last.at = now;
        }
      } catch (e) { /* a frame that couldn't be read: keep going */ }
      timer = setTimeout(tick, 180);
    };
    tick();
  }

  function stop() {
    clearTimeout(timer); timer = null;
    if (stream) { stream.getTracks().forEach((t) => t.stop()); stream = null; }
    last = { code: "", at: 0 };
  }

  window.Scanner = { supported, start, stop, PRODUCT, QR: ["qr_code"] };
  document.addEventListener("visibilitychange", () => { if (document.hidden) stop(); });
})();
