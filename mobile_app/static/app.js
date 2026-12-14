import { LIMIT, STORAGE_KEY, ScanSession, restoreHistory, validGtin } from "./scan-state.mjs";
import { readDecodeResponse } from "./decode-response.mjs";
import { ProductLookups } from "./product-lookup.mjs";
import { SellerMarkets } from "./seller-market.mjs";
import { bootBatchIntake } from "./batch-intake.mjs";

const $ = selector => document.querySelector(selector);
let restored = [];
let storageAvailable = true;
try { restored = restoreHistory(localStorage.getItem(STORAGE_KEY)); }
catch { storageAvailable = false; }
const session = new ScanSession(restored);
const markets = new SellerMarkets(() => render());
const lookups = new ProductLookups(() => {
  for (const candidate of session.candidates) {
    const product = lookups.records.get(candidate.key)?.product;
    if (product) void markets.lookup(candidate, product);
  }
  render();
});
const video = $("#camera");
let stream = null;
let timer = null;
let controller = null;
let generation = 0;
let busy = false;
let starting = false;
let scanFailures = 0;
let resumeCameraOnNextPair = false;
let batch = null;
const canvas = document.createElement("canvas");

function status(message, error = false) {
  $("#scan-status").textContent = message;
  $("#scan-status").classList.toggle("error", error);
}

function save() {
  try { localStorage.setItem(STORAGE_KEY, session.serialize()); storageAvailable = true; }
  catch { storageAvailable = false; }
}

function render() {
  $("#scan-count").textContent = String(session.scans.length);
  $("#empty-history").hidden = session.scans.length > 0;
  $("#undo").disabled = !session.scans.length;
  $("#storage-status").textContent = storageAvailable
    ? "Saved on this device."
    : "Device storage is off. Scans clear when you close this page.";
  $("#history").replaceChildren();
  session.scans.slice().reverse().forEach((scan, index) => {
    const row = document.createElement("li");
    const content = document.createElement("div");
    const code = document.createElement("code");
    code.textContent = scan.gtin;
    const detail = document.createElement("small");
    detail.textContent = `${scan.format} · ${new Date(scan.acceptedAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    const number = document.createElement("span");
    number.className = "ordinal";
    number.textContent = String(session.scans.length - index).padStart(2, "0");
    content.append(code, detail); row.append(content, number); $("#history").append(row);
    if (scan.product) {
      const product = document.createElement("small");
      product.textContent = `${scan.product.title} · ${scan.product.style_code} · Size ${scan.product.variant_value}`;
      content.append(product);
    }
  });
  $("#candidate-panel").hidden = session.phase !== "review";
  $("#accepted-panel").hidden = session.phase !== "accepted";
  $("#candidates").replaceChildren();
  session.candidates.forEach(candidate => {
    const row = document.createElement("div"); row.className = "candidate-choice";
    const record = lookups.records.get(candidate.key);
    let productDetails = null;
    if (record?.product) {
      const product = record.product;
      markets.mountImage(row, candidate, product);
      const title = document.createElement("strong"); title.textContent = product.title;
      const style = document.createElement("p"); style.textContent = `Style: ${product.style_code}`;
      const size = document.createElement("p");
      size.textContent = `Size: ${product.variant_value}`;
      const eligibility = document.createElement("p"); eligibility.className = "small-note";
      const eligible = value => value === null ? "Unknown" : value ? "Yes" : "No";
      eligibility.textContent = `Flex eligible: ${eligible(product.is_flex_eligible)} · Direct eligible: ${eligible(product.is_direct_eligible)}`;
      row.append(title, style, size);
      for (const warning of product.warnings) { const note = document.createElement("p"); note.className = "small-note"; note.textContent = warning; row.append(note); }
      markets.mount(row, candidate, product);
      const details = document.createElement("details");
      const summary = document.createElement("summary"); summary.textContent = "Product details";
      const digits = document.createElement("code"); digits.textContent = candidate.gtin;
      details.append(summary, digits, eligibility);
      if (product.stockx_url) {
        const link = document.createElement("a"); link.textContent = "View on StockX"; link.href = product.stockx_url; link.target = "_blank"; link.rel = "noopener noreferrer"; details.append(link);
      }
      productDetails = details;
    } else {
      const digits = document.createElement("code"); digits.textContent = candidate.gtin;
      const description = document.createElement("p"); description.className = "small-note";
      description.textContent = record?.message || "Look up this barcode.";
      row.append(digits, description);
    }
    if (!record || record.state === "error") {
      const lookup = document.createElement("button"); lookup.type = "button"; lookup.className = "secondary";
      lookup.textContent = record ? "Retry StockX lookup" : "Look up on StockX";
      lookup.addEventListener("click", () => lookups.lookup(candidate)); row.append(lookup);
    }
    const inventoryButton = document.createElement("button");
    inventoryButton.type = "button"; inventoryButton.className = "primary";
    inventoryButton.textContent = "Add to inventory";
    inventoryButton.disabled = record?.state === "loading";
    inventoryButton.addEventListener("click", () => {
      try {
        sessionStorage.setItem("inventoryiq-intake-product", JSON.stringify({ gtin: candidate.gtin, product: record?.product || null }));
      } catch { /* The purchase page also supports manual entry. */ }
      stopCamera(); window.location.assign("/inventory");
    });
    row.append(inventoryButton);
    if (productDetails) row.append(productDetails);
    const button = document.createElement("button");
    button.type = "button"; button.className = "secondary";
    button.textContent = session.scans.length >= LIMIT ? "Scan list full (100 scans)" : record?.product ? "Confirm match · add scan" : "Save barcode only";
    button.disabled = session.scans.length >= LIMIT || record?.state === "loading";
    button.addEventListener("click", () => {
      const id = `SCAN-${crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`}`;
      if (!session.accept(candidate.key, id, new Date().toISOString(), record?.product)) return;
      save(); render();
      status(storageAvailable ? "Added." : "Added (this page only).", !storageAvailable);
      $("#next-pair").focus();
    });
    row.append(button); $("#candidates").append(row);
  });
  const ready = session.phase === "ready";
  $("#capture-panel").hidden = !ready;
  $("#photo").disabled = !ready || busy || starting || !!batch?.leaving;
  $("#manual-form button").disabled = !ready || busy || starting || !!batch?.leaving;
  $("#start-camera").disabled = !!stream || starting || busy || !ready || !!batch?.leaving;
  $("#start-camera-label").textContent = batch?.active ? "Scan more" : "Start camera";
  $("#stop-camera").disabled = !!batch?.leaving || (!stream && !starting && !(batch?.active && batch.canFinish));
  $("#stop-camera").textContent = batch?.active ? "Done scanning" : "Stop";
  $("#manual-form button").textContent = batch?.active ? "Add to batch" : "Review";
  $("#scan-manual-purchase").hidden = Boolean(batch?.active);
  $("#camera-state").textContent = stream ? (ready ? "Camera live" : "Reading paused") : "Camera off";
  $("#camera-state").hidden = !stream;
  $("#camera-placeholder").hidden = !!stream;
  video.hidden = !stream;
  $("#camera-frame").hidden = !!batch?.active && !stream && !starting && !batch.leaving;
  $("#camera-frame").classList.toggle("live", !!stream);
}

function reviewCandidates() {
  if (stream) resumeCameraOnNextPair = true;
  lookups.reset(); markets.reset(); stopCamera();
  if (session.candidates.length === 1) void lookups.lookup(session.candidates[0]);
}

function invalidatePending() {
  generation += 1;
  clearTimeout(timer);
  controller?.abort(); controller = null;
  busy = false;
}

function stopCamera() {
  invalidatePending();
  stream?.getTracks().forEach(track => track.stop());
  stream = null;
  video.srcObject = null;
  starting = false;
  scanFailures = 0;
  render();
}

async function sendImage(blob, epoch) {
  controller = new AbortController();
  const currentController = controller;
  const timeout = setTimeout(() => currentController.abort(), 12000);
  try {
    const response = await fetch("/api/decode", {
      method: "POST", headers: { "Content-Type": blob.type, "X-Scan-Request": "1" },
      body: blob, signal: currentController.signal,
      credentials: "same-origin", cache: "no-store",
    });
    const codes = await readDecodeResponse(response);
    if (epoch !== generation) return false;
    if (batch?.active) return batch.acceptCodes(codes);
    if (session.detect(codes)) {
      status(session.candidates.length > 1 ? "Several barcodes found. Pick one." : "Found. Looking it up…");
      reviewCandidates();
      $("#candidate-panel").scrollIntoView({ block: "start", behavior: "smooth" });
      return true;
    }
    return false;
  } catch (error) {
    if (epoch !== generation) return false;
    if (error.name === "AbortError") throw new Error("Timed out. Check your connection.");
    throw error;
  } finally {
    clearTimeout(timeout);
    if (controller === currentController) controller = null;
  }
}

function jpeg(source, width, height) {
  const scale = Math.min(1, 1600 / Math.max(width, height));
  canvas.width = Math.round(width * scale); canvas.height = Math.round(height * scale);
  canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve, reject) => canvas.toBlob(
    blob => blob ? resolve(blob) : reject(new Error("Couldn't read the image. Try another photo.")), "image/jpeg", .9,
  ));
}

async function scanFrame() {
  if (!stream || document.hidden || busy || session.phase !== "ready") return;
  const epoch = generation;
  if (!video.videoWidth || video.readyState < 2) { scheduleFrame(); return; }
  busy = true;
  let retryDelay = 650;
  try {
    const frame = await jpeg(video, video.videoWidth, video.videoHeight);
    if (epoch !== generation) return;
    const found = await sendImage(frame, epoch);
    if (epoch === generation) {
      scanFailures = 0;
      if (!found) status("Hold steady, closer, away from glare.");
    }
  } catch (error) {
    if (epoch === generation) {
      if (error.signInRequired) {
        stopCamera(); status(error.message, true);
      } else {
        scanFailures += 1;
        retryDelay = Math.min(5000, 650 * 2 ** Math.min(scanFailures, 3));
        status(`${error.message} Camera is still on; retrying. You can also stop and use a photo.`, true);
      }
    }
  } finally {
    if (epoch === generation) { busy = false; render(); scheduleFrame(retryDelay); }
  }
}

function scheduleFrame(delay = 650) {
  clearTimeout(timer);
  if (stream && session.phase === "ready" && !document.hidden) timer = setTimeout(scanFrame, delay);
}

async function startCamera() {
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    status("Live camera needs HTTPS. Use a photo instead.", true); return;
  }
  stopCamera(); starting = true; render();
  const epoch = generation;
  status("Allow camera access, then point at the barcode.");
  let acquired = null;
  try {
    acquired = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } },
    });
    if (epoch !== generation || document.hidden) { acquired.getTracks().forEach(track => track.stop()); return; }
    stream = acquired;
    video.controls = false; video.muted = true; video.defaultMuted = true; video.playsInline = true;
    video.srcObject = stream; video.hidden = false;
    await video.play();
    if (epoch !== generation) return;
    status("Point at the barcode.");
    const behavior = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
    $("#scanner").scrollIntoView({ block: "start", behavior });
    scheduleFrame();
  } catch (error) {
    acquired?.getTracks().forEach(track => track.stop());
    if (epoch !== generation) return;
    stopCamera();
    status(error.name === "NotAllowedError"
      ? "Camera blocked. Allow it in Safari settings, or use a photo."
      : "Camera didn't start. Close other camera apps and retry.", true);
  } finally {
    if (epoch === generation) { starting = false; render(); }
  }
}
$("#start-camera").addEventListener("click", startCamera);

$("#stop-camera").addEventListener("click", () => {
  if (batch?.active) batch.finishScanning();
  stopCamera();
  status(batch?.active ? "" : "Camera off.");
});
async function nextPair() {
  const resume = resumeCameraOnNextPair;
  resumeCameraOnNextPair = false;
  lookups.reset(); markets.reset(); session.nextPair(); render();
  if (resume) await startCamera();
  else status("Ready for the next pair.");
}
$("#next-pair").addEventListener("click", nextPair);
$("#skip-candidate").addEventListener("click", nextPair);
$("#undo").addEventListener("click", () => { session.scans.pop(); save(); render(); status("Last scan undone."); });

$("#manual-form").addEventListener("submit", event => {
  event.preventDefault();
  if (session.phase !== "ready" || busy || starting) return;
  const gtin = $("#manual-code").value.trim();
  if (!validGtin(gtin)) { status("Not a valid barcode. Check the digits.", true); return; }
  if (batch?.active) {
    if (batch.acceptCodes([{ gtin, format: "MANUAL" }], true)) $("#manual-code").value = "";
    return;
  }
  invalidatePending();
  session.detect([{ gtin, format: "MANUAL" }]); reviewCandidates();
  $("#candidate-panel").scrollIntoView({ block: "start", behavior: "smooth" });
  status("Check the match against the box.");
});

async function decodePhoto(blob) {
  stopCamera(); busy = true; render();
  const epoch = generation;
  status("Reading photo…");
  try {
    const found = await sendImage(blob, epoch);
    if (epoch === generation && !found) status("No barcode found. Try the box label or type the number.", true);
  } catch (error) { if (epoch === generation) status(error.message, true); }
  finally { if (epoch === generation) { busy = false; render(); } }
}

$("#photo").addEventListener("change", async event => {
  const file = event.target.files[0]; event.target.value = "";
  if (!file || session.phase !== "ready") return;
  stopCamera(); busy = true; render();
  const epoch = generation;
  const url = URL.createObjectURL(file);
  try {
    const image = new Image(); image.src = url; await image.decode();
    const blob = await jpeg(image, image.naturalWidth, image.naturalHeight);
    if (epoch === generation) await decodePhoto(blob);
  } catch { if (epoch === generation) status("Couldn't open this photo. Try another.", true); }
  finally { URL.revokeObjectURL(url); if (epoch === generation) { busy = false; render(); } }
});


document.addEventListener("visibilitychange", () => {
  if (document.hidden) { lookups.reset(); markets.reset(); stopCamera(); }
  else { render(); if (session.phase === "review") reviewCandidates(); status("Welcome back."); }
});
window.addEventListener("pagehide", () => { lookups.reset(); markets.reset(); stopCamera(); });
window.addEventListener("pageshow", () => render());
batch = bootBatchIntake({ document, window, startCamera, refreshScanner: render, resetScanner: () => {
  lookups.reset(); markets.reset(); resumeCameraOnNextPair = false;
  session.nextPair(); stopCamera(); status("");
} });
window.addEventListener("offline", () => { lookups.reset(); markets.reset(); stopCamera(); status("Offline. Reconnect to scan.", true); });
$("#connection-note").textContent = window.isSecureContext
  ? ""
  : "Live camera needs HTTPS. Use a photo or type the barcode.";
render();
