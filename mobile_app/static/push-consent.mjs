function publicKey(value) {
  if (typeof value !== "string" || !/^[A-Za-z0-9_-]+={0,2}$/.test(value) || value.length > 90) {
    throw new Error("Alerts aren't set up on the server.");
  }
  const raw = atob(value.replace(/-/g, "+").replace(/_/g, "/"));
  const key = Uint8Array.from(raw, char => char.charCodeAt(0));
  if (key.length !== 65 || key[0] !== 4) throw new Error("Invalid notification public key.");
  return key;
}

async function activeWorker(registration) {
  if (registration.active) return;
  const worker = registration.installing || registration.waiting;
  if (!worker) throw new Error("Alerts unavailable. Retry.");
  await new Promise((resolve, reject) => {
    const finish = (error) => {
      clearTimeout(timer); worker.removeEventListener("statechange", changed);
      error ? reject(error) : resolve();
    };
    const changed = () => {
      if (worker.state === "activated") finish();
      else if (worker.state === "redundant") finish(new Error("Alert setup failed. Retry."));
    };
    const timer = setTimeout(() => finish(new Error("Timed out. Retry.")), 15_000);
    worker.addEventListener("statechange", changed); changed();
  });
}

export async function bootPushConsent({ document, navigator, Notification, PushManager,
                                        isSecureContext, fetch: send }) {
  const panel = document.querySelector("#push-consent");
  if (!panel) return;
  const enable = document.querySelector("#push-enable"), disable = document.querySelector("#push-disable");
  const fields = document.querySelector("#push-categories");
  const unavailable = document.querySelector("#push-unavailable");
  const choices = [...fields.querySelectorAll("[data-notification-code]")];
  const test = document.querySelector("#push-test"), testRoutine = document.querySelector("#push-test-routine");
  const status = document.querySelector("#push-status");
  let key, subscription = null, busy = false, registered = false, categories = {}, testEnabled = false;
  async function request(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15_000);
    try {
      const response = await send(path, { ...options, credentials: "same-origin", cache: "no-store",
        signal: controller.signal, headers: { "X-Scan-Request": "1", "Content-Type": "application/json" } });
      if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
      if (!(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("Alerts unavailable.");
      const body = await response.json();
      if (!response.ok) throw new Error(typeof body?.error === "string" ? body.error : "Alerts unavailable.");
      return body;
    } finally { clearTimeout(timeout); }
  }
  function render() {
    enable.hidden = registered;
    disable.hidden = !subscription;
    fields.hidden = !registered;
    for (const choice of choices) choice.checked = categories[choice.dataset.notificationCode] === true;
    test.hidden = !testEnabled || !registered || !categories.generic;
    testRoutine.hidden = !testEnabled || !registered || !categories.routine;
  }
  function working(value) {
    busy = value;
    for (const control of [enable, disable, fields, test, testRoutine]) control.disabled = value;
  }
  function applyPreferences(result) {
    if (typeof result?.subscribed !== "boolean" || (result.subscribed && choices.some(
      choice => typeof result.categories?.[choice.dataset.notificationCode] !== "boolean"))) {
      throw new Error("Couldn't confirm. Retry.");
    }
    registered = result.subscribed;
    categories = registered ? result.categories : {};
    render();
  }
  async function readPreference() {
    const result = await request("/api/push/categories", {
      method: "POST", body: JSON.stringify({ endpoint: subscription.endpoint }),
    });
    applyPreferences(result);
  }

  try {
    const config = await request("/api/push/config");
    if (config?.enabled !== true) {
      unavailable.textContent = "Notifications are unavailable.";
      return;
    }
    if (!isSecureContext || !navigator?.serviceWorker || !Notification || !PushManager) return;
    key = publicKey(config.public_key);
    testEnabled = config.test_enabled === true;
    const registration = await navigator.serviceWorker.getRegistration("/");
    subscription = registration ? await registration.pushManager.getSubscription() : null;
    render();
    unavailable.hidden = true;
    panel.hidden = false;
    if (subscription) {
      try { await readPreference(); }
      catch { status.textContent = "Couldn't check this device. Retry."; }
    }
  } catch {
    unavailable.textContent = "Notifications are unavailable. Reload to retry.";
    return;
  }

  enable.addEventListener("click", async () => {
    if (busy) return;
    working(true);
    let created = null;
    try {
      // Keep the OS consent prompt directly inside this user gesture.
      const permission = Notification.permission === "granted" ? "granted" : await Notification.requestPermission();
      if (permission !== "granted") throw new Error("Notifications blocked. Allow them in device settings.");
      const registration = await navigator.serviceWorker.register("/service-worker.js", { scope: "/", updateViaCache: "none" });
      await activeWorker(registration);
      subscription = await registration.pushManager.getSubscription();
      const existingKey = subscription?.options?.applicationServerKey;
      if (existingKey && (new Uint8Array(existingKey).length !== key.length ||
          new Uint8Array(existingKey).some((byte, index) => byte !== key[index]))) {
        disable.hidden = false;
        throw new Error("Settings changed. Turn alerts off and on again.");
      }
      if (!subscription) {
        subscription = await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
        created = subscription;
      }
      const result = await request("/api/push/subscriptions", { method: "POST", body: JSON.stringify({ subscription: subscription.toJSON() }) });
      if (result?.subscribed !== true) throw new Error("Couldn't confirm. Retry.");
      disable.hidden = false;
      try { await readPreference(); }
      catch {
        registered = false; render();
        status.textContent = "Alerts on. Couldn't load alert types. Retry.";
        return;
      }
      status.textContent = "Alerts on.";
    } catch (error) {
      if (created) {
        let removed = false;
        try { removed = await created.unsubscribe(); } catch { /* Offer explicit cleanup below. */ }
        subscription = removed ? null : created;
        disable.hidden = removed;
        if (!removed) {
          status.textContent = "Couldn't confirm. Turn alerts off or retry.";
          return;
        }
      }
      status.textContent = error.name === "AbortError" ? "Timed out. Retry." : error.message;
    } finally { working(false); }
  });

  disable.addEventListener("click", async () => {
    if (busy || !subscription) return;
    working(true);
    try {
      const result = await request("/api/push/subscriptions", { method: "DELETE", body: JSON.stringify({ endpoint: subscription.endpoint }) });
      if (result?.subscribed !== false) throw new Error("Couldn't confirm alerts off. Retry.");
      registered = false; categories = {}; render();
      const removed = await subscription.unsubscribe();
      if (!removed) throw new Error("Alerts off. Retry to finish.");
      subscription = null; render();
      status.textContent = "Alerts off.";
    } catch (error) { status.textContent = error.message; }
    finally { working(false); }
  });

  for (const choice of choices) choice.addEventListener("change", async () => {
    if (busy || !subscription || !registered) return;
    working(true);
    const code = choice.dataset.notificationCode, enabled = choice.checked;
    try {
      const result = await request("/api/push/categories", {
        method: "PUT", body: JSON.stringify({ endpoint: subscription.endpoint, code, enabled }),
      });
      if (result?.subscribed !== true || result.categories?.[code] !== enabled) {
        throw new Error("Couldn't confirm. Retry.");
      }
      applyPreferences(result);
      status.textContent = "Saved.";
    } catch (error) {
      render();
      status.textContent = error.message;
    } finally { working(false); }
  });

  async function sendTest(routineTest) {
    if (busy || !subscription || !registered || !testEnabled || !categories[routineTest ? "routine" : "generic"]) return;
    working(true);
    try {
      const result = await request("/api/push/test", { method: "POST", body: JSON.stringify({
        endpoint: subscription.endpoint, request_id: globalThis.crypto.randomUUID(), routine: routineTest,
      }) });
      status.textContent = result.status === "accepted"
        ? "Test sent. Check this device."
        : "Test recorded. Delivery: " + String(result.status || "unavailable");
    } catch (error) { status.textContent = error.message; }
    finally { working(false); }
  }
  if (test) test.addEventListener("click", () => sendTest(false));
  if (testRoutine) testRoutine.addEventListener("click", () => sendTest(true));
}

if (typeof document !== "undefined") void bootPushConsent({ document, navigator,
  Notification: globalThis.Notification, PushManager: globalThis.PushManager,
  isSecureContext: globalThis.isSecureContext, fetch });
