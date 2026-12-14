// Runs the actual app module with a minimal DOM and synthetic camera/timers.
// No real camera, network, printer, or inventory is used.
import test from "node:test";
import assert from "node:assert/strict";

class Element {
  constructor() {
    this.listeners = new Map(); this.children = []; this.hidden = false;
    this.disabled = false; this.textContent = ""; this.value = "";
    this.classList = { toggle() {} };
  }
  addEventListener(name, handler) {
    const handlers = this.listeners.get(name) || [];
    handlers.push(handler); this.listeners.set(name, handlers);
  }
  async emit(name, event = {}) {
    for (const handler of this.listeners.get(name) || []) {
      await handler({ target: this, preventDefault() {}, ...event });
    }
  }
  append(...children) { this.children.push(...children); }
  setAttribute(name, value) { this[name] = value; }
  replaceChildren(...children) { this.children = children; }
  scrollIntoView() {}
  focus() {}
}

let fixtureId = 0;
async function loadApp(t, reply) {
  const nodes = new Map();
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector, new Element());
    return nodes.get(selector);
  };
  const document = new Element();
  document.hidden = false;
  document.querySelector = selector => selector === "#batch-start" ? null : get(selector);
  document.createElement = kind => {
    const element = new Element();
    element.tagName = kind.toUpperCase();
    if (kind === "canvas") {
      element.getContext = () => ({ drawImage() {} });
      element.toBlob = callback => callback(new Blob(["synthetic-frame"], { type: "image/jpeg" }));
    }
    return element;
  };
  const window = new Element(); window.isSecureContext = true;
  window.location = { assign(url) { window.destination = url; } };
  const track = { readyState: "live", stop() { this.readyState = "ended"; } };
  const stream = { getTracks: () => [track] };
  const tracks = [track]; let cameraRequests = 0;
  const video = get("#camera");
  video.videoWidth = 1280; video.videoHeight = 720; video.readyState = 2; video.play = async () => {};
  const timers = new Map(); let timerId = 0;
  const storage = new Map();
  const transferStorage = new Map();
  const globals = {
    document, window,
    navigator: { mediaDevices: { getUserMedia: async () => {
      if (cameraRequests++ === 0) return stream;
      const next = { readyState: "live", stop() { this.readyState = "ended"; } };
      tracks.push(next); return { getTracks: () => [next] };
    } } },
    localStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value) },
    sessionStorage: { getItem: key => transferStorage.get(key) || null, setItem: (key, value) => transferStorage.set(key, value) },
    fetch: reply,
    setTimeout: (callback, delay) => { const id = ++timerId; timers.set(id, { callback, delay }); return id; },
    clearTimeout: id => timers.delete(id),
  };
  const originals = new Map(Object.keys(globals).map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  t.after(() => {
    for (const [key, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });
  await import(`../static/app.js?fixture=${++fixtureId}`);
  return {
    get, get track() { return tracks.at(-1); }, get cameraRequests() { return cameraRequests; }, document, window, timers, storage, transferStorage,
    start: () => get("#start-camera").emit("click"),
    async frame() {
      const entry = [...timers].find(([, timer]) => timer.delay < 12000);
      assert.ok(entry, "a subsequent scan must be scheduled");
      timers.delete(entry[0]);
      await entry[1].callback();
    },
  };
}

const json = codes => new Response(JSON.stringify({ codes }), { headers: { "Content-Type": "application/json" } });
const upc = { gtin: "0012345678905", format: "EAN13" };

test("scanner transfers a reviewed barcode into intake and stops the camera without creating a test scan", async t => {
  const app = await loadApp(t, async url => url === "/api/lookup"
    ? new Response(JSON.stringify({ status: "not_found", gtin: upc.gtin, product: null }), { headers: { "Content-Type": "application/json" } })
    : json([upc]));
  await app.start(); await app.frame();
  await new Promise(resolve => setImmediate(resolve));
  const button = app.get("#candidates").children[0].children.find(child => child.textContent === "Add to inventory");
  await button.emit("click");
  assert.equal(app.track.readyState, "ended");
  assert.equal(app.window.destination, "/inventory");
  assert.equal(app.get("#scan-count").textContent, "0");
  assert.deepEqual(JSON.parse(app.transferStorage.get("inventoryiq-intake-product")), { gtin: upc.gtin, product: null });
});

test("one live reading looks up its product once and saves the match only after confirmation", async t => {
  let decodeCalls = 0, lookupCalls = 0, marketCalls = 0, livePriceCalls = 0;
  const product = {
    gtin: upc.gtin, product_id: "11111111-1111-4111-8111-111111111111", variant_id: "22222222-2222-4222-8222-222222222222",
    title: "Synthetic Test Shoe", style_code: "TEST01-001", variant_value: "W 10.5", size: "10.5", size_system: "us w", warnings: [],
  };
  const app = await loadApp(t, async url => {
    if (url === "/api/market/live") {
      livePriceCalls++;
      return new Response(JSON.stringify({ error: "Live prices temporarily unavailable" }), { status: 503, headers: { "Content-Type": "application/json" } });
    }
    if (url === "/api/market") {
      marketCalls++;
      return new Response(JSON.stringify({ error: "Seller market temporarily unavailable" }), { status: 503, headers: { "Content-Type": "application/json" } });
    }
    if (url === "/api/lookup") {
      lookupCalls++;
      return new Response(JSON.stringify({ status: "matched", gtin: upc.gtin, product }), { headers: { "Content-Type": "application/json" } });
    }
    decodeCalls++; return json(decodeCalls > 2 ? [upc] : []);
  });
  await app.start(); await app.frame(); await app.frame(); await app.frame();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(decodeCalls, 3); assert.equal(lookupCalls, 1);
  assert.equal(marketCalls, 1); // Enrichment failure must not block confirming a match.
  assert.equal(livePriceCalls, 1); // A size market lookup makes one independent live-price request.
  assert.equal(app.get("#scan-count").textContent, "0");
  const row = app.get("#candidates").children[0];
  assert.ok(row.children.some(child => child.textContent === product.title));
  assert.ok(row.children.some(child => child.textContent === "Size: W 10.5"));
  assert.equal(row.children[0].className, "product-image");
  assert.equal(row.children[1].textContent, product.title);
  assert.equal(row.children[2].textContent, "Style: TEST01-001");
  assert.equal(row.children[3].textContent, "Size: W 10.5");
  assert.equal(row.children[4].className, "seller-market");
  const button = row.children.find(child => child.textContent.includes('add scan'));
  await button.emit("click");
  assert.equal(app.get("#scan-count").textContent, "1");
  const stored = JSON.parse([...app.storage.values()][0]);
  assert.equal(stored.scans[0].product.variant_id, product.variant_id);
  assert.equal(stored.scans[0].product.size_system, "us w");
});

test("idle camera video stays hidden and explicit start enables muted inline playback", async t => {
  const app = await loadApp(t, async () => json([]));
  assert.equal(app.get("#camera").hidden, true);
  await app.start();
  assert.equal(app.get("#camera").hidden, false);
  assert.equal(app.get("#camera").controls, false);
  assert.equal(app.get("#camera").muted, true);
  assert.equal(app.get("#camera").playsInline, true);
  await app.get("#stop-camera").emit("click");
  assert.equal(app.get("#camera").hidden, true);
  assert.equal(app.get("#camera").srcObject, null);
});

test("live camera searches through empty frames, then stops and hides capture without accepting", async t => {
  let calls = 0;
  const app = await loadApp(t, async () => json(++calls > 4 ? [upc] : []));
  await app.start();
  for (let index = 0; index < 4; index++) {
    await app.frame();
    assert.equal(app.track.readyState, "live");
    assert.match(app.get("#scan-status").textContent, /Hold steady/);
  }
  await app.frame();
  assert.equal(app.get("#candidate-panel").hidden, false);
  assert.equal(app.get("#scan-count").textContent, "0");
  assert.equal(app.track.readyState, "ended");
  assert.equal(app.get("#camera").srcObject, null);
  assert.equal(app.get("#capture-panel").hidden, true);
  assert.ok([...app.timers.values()].every(timer => timer.delay >= 12000)); // Catalog may still be loading; no camera frame is scheduled.
});

test("empty replies and gateway errors do not close the live camera; next valid frame recovers", async t => {
  let calls = 0;
  const app = await loadApp(t, async () => {
    calls++;
    if (calls === 1) return new Response(null, { headers: { "Content-Type": "application/json" } });
    if (calls === 2) return new Response("<html>bad gateway</html>", { status: 502, headers: { "Content-Type": "text/html" } });
    return json([upc]);
  });
  await app.start();
  await app.frame();
  assert.equal(app.track.readyState, "live");
  assert.match(app.get("#scan-status").textContent, /empty reply.*Camera is still on/);
  await app.frame();
  assert.equal(app.track.readyState, "live");
  assert.match(app.get("#scan-status").textContent, /Scan failed \(502\).*retrying/);
  await app.frame();
  assert.equal(app.get("#candidate-panel").hidden, false);
});

test("Safari response.json pattern failure is avoided in the real camera flow", async t => {
  const app = await loadApp(t, async () => ({
    status: 200, ok: true, redirected: false,
    headers: new Headers({ "Content-Type": "application/json" }),
    text: async () => JSON.stringify({ codes: [upc] }),
    json: async () => { throw new SyntaxError("The string did not match the expected pattern."); },
  }));
  await app.start(); await app.frame();
  assert.equal(app.track.readyState, "ended");
  assert.equal(app.get("#candidate-panel").hidden, false);
});

test("Next pair restarts a fresh camera only after confirmation and permits a second identical pair", async t => {
  const app = await loadApp(t, async url => url === "/api/lookup"
    ? new Response(JSON.stringify({ status: "not_found", gtin: upc.gtin, product: null }), { headers: { "Content-Type": "application/json" } })
    : json([upc]));
  await app.start(); const first = app.track; await app.frame();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(first.readyState, "ended");
  await app.get("#candidates").children[0].children.find(child => child.textContent === "Save barcode only").emit("click");
  assert.equal(app.get("#scan-count").textContent, "1");
  await app.get("#next-pair").emit("click");
  assert.notEqual(app.track, first); assert.equal(app.track.readyState, "live");
  assert.equal(app.get("#capture-panel").hidden, false);
  await app.frame();
  assert.equal(app.track.readyState, "ended");
  assert.equal(app.get("#scan-count").textContent, "1");
  assert.equal(app.get("#candidate-panel").hidden, false);
});

test("Scan another pair resumes without accepting the discarded reading", async t => {
  const app = await loadApp(t, async url => url === "/api/lookup"
    ? new Response(JSON.stringify({ status: "not_found", gtin: upc.gtin, product: null }), { headers: { "Content-Type": "application/json" } })
    : json([upc]));
  await app.start(); await app.frame();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(app.track.readyState, "ended");
  await app.get("#skip-candidate").emit("click");
  assert.equal(app.track.readyState, "live");
  assert.equal(app.get("#candidate-panel").hidden, true);
  assert.equal(app.get("#capture-panel").hidden, false);
  assert.equal(app.get("#scan-count").textContent, "0");
});

test("manually entered barcodes return to ready without requesting the camera", async t => {
  const app = await loadApp(t, async url => url === "/api/lookup"
    ? new Response(JSON.stringify({ status: "not_found", gtin: upc.gtin, product: null }), { headers: { "Content-Type": "application/json" } })
    : json([]));
  app.get("#manual-code").value = upc.gtin;
  await app.get("#manual-form").emit("submit");
  assert.equal(app.get("#candidate-panel").hidden, false);
  assert.equal(app.get("#capture-panel").hidden, true);
  await app.get("#skip-candidate").emit("click");
  assert.equal(app.cameraRequests, 0);
  assert.equal(app.get("#capture-panel").hidden, false);
  assert.equal(app.get("#candidate-panel").hidden, true);
});

test("expired preview login stops capture with a clear sign-in message", async t => {
  const app = await loadApp(t, async () => new Response("<html>login</html>", { headers: { "Content-Type": "text/html" } }));
  await app.start(); await app.frame();
  assert.equal(app.track.readyState, "ended");
  assert.match(app.get("#scan-status").textContent, /Signed out\. Reload and sign in/);
  assert.equal(app.timers.size, 0);
});

test("password session expiry stops capture with password guidance", async t => {
  const app = await loadApp(t, async () => new Response(JSON.stringify({ sign_in_required: true }), {
    status: 401, headers: { "Content-Type": "application/json" },
  }));
  await app.start(); await app.frame();
  assert.equal(app.track.readyState, "ended");
  assert.match(app.get("#scan-status").textContent, /Signed out\. Reload and sign in/);
  assert.equal(app.timers.size, 0);
});

test("Stop and backgrounding cancel capture instead of scheduling another frame", async t => {
  const app = await loadApp(t, async () => json([]));
  await app.start(); await app.frame();
  app.document.hidden = true;
  await app.document.emit("visibilitychange");
  assert.equal(app.track.readyState, "ended");
  assert.equal(app.timers.size, 0);
});

test("a late decode response after Stop cannot create a candidate", async t => {
  let release;
  const reply = new Promise(resolve => { release = resolve; });
  const app = await loadApp(t, () => reply);
  await app.start();
  const frame = app.frame();
  await Promise.resolve(); await Promise.resolve();
  await app.get("#stop-camera").emit("click");
  release(json([upc]));
  await frame;
  assert.equal(app.track.readyState, "ended");
  assert.equal(app.get("#candidate-panel").hidden, true);
  assert.equal(app.get("#scan-count").textContent, "0");
});
