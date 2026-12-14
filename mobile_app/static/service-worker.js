/* Push only. Authenticated business pages and API replies are never cached. */
const alertTypes = {
  sale: ["Sale recorded", "Open Activity for the pair and payout.", false, "/activity"],
  sync: ["Sync needs attention", "Open Operations to resolve it.", false, "/operations"],
  repricer: ["Repricer needs attention", "Open Repricer to review it.", false, "/repricer"],
  job: ["A job needs attention", "Open Activity to review it.", false, "/activity"],
  scan: ["Scan ready", "Open Research for the results.", true, "/research"],
  scan_issue: ["Scan needs attention", "Open Research to review it.", true, "/research"],
  digest: ["Daily summary ready", "Open Activity for your summary.", true, "/activity"],
  routine: ["InventoryIQ", "You have a new update. Open Activity to review.", true, "/activity"],
  generic: ["InventoryIQ", "You have a new update. Open Activity to review.", false, "/activity"],
};
self.addEventListener("push", (event) => {
  // Only fixed codes select wording/routes. Remote text, prices and URLs
  // are never displayed. Legacy pushes still show a visible generic alert.
  let code = "generic", id = null;
  try {
    const payload = event.data?.json();
    if (payload?.version === 1 && Object.hasOwn(alertTypes, payload.code)
        && Number.isSafeInteger(payload.event_id) && payload.event_id > 0) {
      code = payload.code; id = payload.event_id;
    }
  } catch { /* Malformed payload. */ }
  const [title, body, silent, url] = alertTypes[code];
  event.waitUntil(self.registration.showNotification(title, {
    body, silent, data: { code, url, ...(id === null ? {} : { event_id: id }) },
    ...(id === null ? {} : { tag: `inventoryiq-${code}-${id}`, renotify: false }),
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const { code, event_id: id } = event.notification.data || {};
    const path = Object.hasOwn(alertTypes, code) && Number.isSafeInteger(id) && id > 0
      ? `/activity?event=${id}` : Object.hasOwn(alertTypes, code) ? alertTypes[code][3] : "/activity";
    const target = new URL(path, self.location.origin).href;
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) {
      if (new URL(client.url).origin === self.location.origin && "navigate" in client) {
        try {
          const navigated = await client.navigate(target);
          if (navigated) return navigated.focus();
        } catch {
          // A window can disappear between enumeration and navigation.
        }
      }
    }
    return self.clients.openWindow(target);
  })());
});
