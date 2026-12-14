import test from "node:test";
import assert from "node:assert/strict";
import { bootPushConsent } from "../static/push-consent.mjs";

const publicKey = Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 1)]).toString("base64url");
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

async function fixture({ enabled = true, supported = true, permission = "granted", saveStatus = 200,
                         existing = false, rotatedKey = false, unsubscribeWorks = true,
                         initialRoutine = false, preferenceStatus = 200, testEnabled = false } = {}) {
  const nodes = new Map(), calls = [];
  function get(key) {
    if (!nodes.has(key)) nodes.set(key, { hidden: true, disabled: false, textContent: "", handlers: {},
      addEventListener(name, handler) { this.handlers[name] = handler; }, async click() { return this.handlers.click?.(); } });
    return nodes.get(key);
  }
  let subscribed = existing;
  let registered = existing;
  const categories = { sale: true, scan: initialRoutine, digest: initialRoutine, routine: initialRoutine, generic: true };
  get("#push-categories").querySelectorAll = () => Object.keys(categories).map(code => {
    const node = get(code);
    node.dataset = { notificationCode: code };
    return node;
  });
  const subscription = {
    endpoint: "https://web.push.apple.com/synthetic-device",
    options: { applicationServerKey: Buffer.from(rotatedKey ? Buffer.alloc(65, 2) : Buffer.from(publicKey, "base64url")) },
    toJSON: () => ({ endpoint: subscription.endpoint, keys: { p256dh: publicKey, auth: "synthetic" } }),
    async unsubscribe() { calls.push("unsubscribe"); subscribed = !unsubscribeWorks; return unsubscribeWorks; },
  };
  const registration = { active: {}, pushManager: {
    async getSubscription() { return subscribed ? subscription : null; },
    async subscribe(options) { calls.push(["subscribe", options]); subscribed = true; return subscription; },
  } };
  const navigator = { serviceWorker: {
    async getRegistration() { return existing ? registration : null; },
    async register(url, options) { calls.push(["register", url, options]); return registration; },
  } };
  const Notification = { permission: "default", async requestPermission() { calls.push("permission"); return permission; } };
  await bootPushConsent({ document: { querySelector: get }, navigator, Notification,
    PushManager: supported ? function PushManager() {} : null, isSecureContext: true,
    fetch: async (url, options) => {
      calls.push(["fetch", url, options]);
      if (url.endsWith("config")) return reply({ enabled, public_key: publicKey, test_enabled: testEnabled });
      if (url.endsWith("/test")) return reply({ status: "accepted" });
      if (url.endsWith("categories")) {
        if (preferenceStatus !== 200) return reply({ error: "Preference unavailable" }, preferenceStatus);
        if (options.method === "PUT") {
          const { code, enabled } = JSON.parse(options.body);
          categories[code] = enabled;
        }
        return reply({ subscribed: registered, categories });
      }
      if (options.method === "DELETE") { registered = false; return reply({ subscribed: false }); }
      if (saveStatus === 200) { registered = true; return reply({ subscribed: true }); }
      return reply({ error: "Save unavailable" }, saveStatus);
    },
  });
  return { calls, get };
}

test("consent and registration never happen automatically or when server is disabled", async () => {
  for (const options of [{ enabled: false }, { supported: false }, {}]) {
    const view = await fixture(options);
    assert.equal(view.calls.length, 1);
    assert.equal(view.get("#push-consent").hidden, options.enabled === false || options.supported === false);
  }
});

test("local tests require explicit click and routine consent; default config hides tests", async () => {
  const ordinary = await fixture({ existing: true });
  assert.equal(ordinary.get("#push-test").hidden, true);
  const view = await fixture({ existing: true, testEnabled: true });
  assert.equal(view.get("#push-test").hidden, false);
  assert.equal(view.get("#push-test-routine").hidden, true);
  assert.equal(view.calls.some(call => call[1] === "/api/push/test"), false);
  await view.get("#push-test").click();
  let sent = JSON.parse(view.calls.at(-1)[2].body);
  assert.equal(sent.routine, false);
  assert.match(sent.request_id, /^[a-f0-9-]{36}$/);
  assert.match(view.get("#push-status").textContent, /Test sent\. Check this device/);
  view.get("routine").checked = true;
  await view.get("routine").handlers.change();
  assert.equal(view.get("#push-test-routine").hidden, false);
  await view.get("#push-test-routine").click();
  sent = JSON.parse(view.calls.at(-1)[2].body);
  assert.equal(sent.routine, true);
});

test("explicit enable registers root worker and saves only this browser subscription", async () => {
  const view = await fixture();
  await view.get("#push-enable").click();
  assert.equal(view.calls[1], "permission");
  assert.deepEqual(view.calls[2], ["register", "/service-worker.js", { scope: "/", updateViaCache: "none" }]);
  assert.equal(view.calls[3][1].userVisibleOnly, true);
  assert.equal(view.calls[3][1].applicationServerKey.length, 65);
  const save = view.calls[4];
  assert.equal(save[1], "/api/push/subscriptions");
  assert.equal(save[2].credentials, "same-origin");
  assert.equal(save[2].headers["X-Scan-Request"], "1");
  assert.deepEqual(Object.keys(JSON.parse(save[2].body)), ["subscription"]);
  assert.equal(view.get("#push-disable").hidden, false);
  await view.get("#push-disable").click();
  assert.equal(view.calls.at(-2)[2].method, "DELETE");
  assert.equal(view.calls.at(-1), "unsubscribe");
  assert.equal(view.get("#push-disable").hidden, true);
});

test("denied permission never subscribes or writes", async () => {
  const view = await fixture({ permission: "denied" });
  await view.get("#push-enable").click();
  assert.deepEqual(view.calls.slice(1), ["permission"]);
  assert.match(view.get("#push-status").textContent, /Notifications blocked/);
});

test("failed persistence removes a newly created browser subscription", async () => {
  const view = await fixture({ saveStatus: 503 });
  await view.get("#push-enable").click();
  assert.equal(view.calls.at(-1), "unsubscribe");
  assert.match(view.get("#push-status").textContent, /Save unavailable/);
  assert.equal(view.get("#push-enable").disabled, false);
});

test("failed account binding preserves preexisting subscription for explicit revocation", async () => {
  const view = await fixture({ saveStatus: 409, existing: true });
  await view.get("#push-enable").click();
  assert.equal(view.calls.some(call => call === "unsubscribe"), false);
  assert.equal(view.calls.some(call => call[0] === "subscribe"), false);
  assert.equal(view.get("#push-disable").hidden, false);
});

test("changed VAPID key requires explicit unsubscribe before new registration", async () => {
  const view = await fixture({ existing: true, rotatedKey: true });
  await view.get("#push-enable").click();
  assert.equal(view.calls.filter(call => call[0] === "fetch").length, 2);
  assert.match(view.get("#push-status").textContent, /Settings changed/);
  assert.equal(view.get("#push-disable").hidden, false);
});

test("changing one alert type leaves the other device choices alone", async () => {
  const view = await fixture({ existing: true });
  assert.equal(view.get("#push-categories").hidden, false);
  assert.equal(view.get("scan").checked, false);
  assert.equal(view.calls.filter(call => call[0] === "fetch" && call[2].method === "PUT").length, 0);
  view.get("scan").checked = true;
  await view.get("scan").handlers.change();
  const enabled = view.calls.at(-1);
  assert.equal(enabled[1], "/api/push/categories");
  assert.equal(enabled[2].method, "PUT");
  assert.deepEqual(JSON.parse(enabled[2].body), {
    endpoint: "https://web.push.apple.com/synthetic-device", code: "scan", enabled: true,
  });
  assert.equal(view.get("scan").checked, true);
  assert.equal(view.get("digest").checked, false);
  assert.equal(view.get("sale").checked, true);
  view.get("sale").checked = false;
  await view.get("sale").handlers.change();
  assert.equal(view.get("sale").checked, false);
  assert.equal(view.get("scan").checked, true);
  assert.match(view.get("#push-status").textContent, /Saved/);
});

test("saved routine preference is shown after reopening without an automatic write", async () => {
  const view = await fixture({ existing: true, initialRoutine: true });
  assert.equal(view.get("scan").checked, true);
  assert.ok(view.calls.every(call => call[0] !== "fetch" || call[2].method !== "PUT"));
});

test("preference read failure leaves actionable subscription intact", async () => {
  const view = await fixture({ preferenceStatus: 503 });
  await view.get("#push-enable").click();
  assert.equal(view.calls.includes("unsubscribe"), false);
  assert.equal(view.get("#push-disable").hidden, false);
  assert.equal(view.get("#push-categories").hidden, true);
  assert.match(view.get("#push-status").textContent, /Alerts on\. Couldn't load alert types/);
});

test("failed browser cleanup keeps explicit revoke available", async () => {
  const view = await fixture({ saveStatus: 503, unsubscribeWorks: false });
  await view.get("#push-enable").click();
  assert.match(view.get("#push-status").textContent, /Couldn't confirm\. Turn alerts off or retry/);
  assert.equal(view.get("#push-disable").hidden, false);
  assert.equal(view.get("#push-enable").disabled, false);
});
