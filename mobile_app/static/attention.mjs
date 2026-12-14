export async function readAttentionCount(response) {
  if (!response.ok || !(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) return null;
  let body;
  try { body = JSON.parse(await response.text()); } catch { return null; }
  const count = body && body.attention_count;
  return Number.isSafeInteger(count) && count >= 0 ? count : null;
}

export async function bootAttention({ document, fetch: send }) {
  const link = document.querySelector("#attention-link"), badge = document.querySelector("#attention-count");
  if (!link || !badge) return null;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10_000);
  try {
    const count = await readAttentionCount(await send("/api/activity/attention", {
      credentials: "same-origin", cache: "no-store", signal: controller.signal,
      headers: { "X-Scan-Request": "1" },
    }));
    // An unavailable or unconfigured Activity feed shows nothing rather than a false zero.
    badge.textContent = count === null ? "" : count > 99 ? "99+" : String(count);
    link.hidden = !count;
    return count;
  } catch {
    link.hidden = true;
    return null;
  } finally { clearTimeout(timeout); }
}

if (typeof document !== "undefined" && document.querySelector("#attention-link")) void bootAttention({ document, fetch });
