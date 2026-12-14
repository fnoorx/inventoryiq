export async function readInventoryResponse(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in again.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("No reply.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("Unreadable reply."); }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Invalid reply.");
  if (!response.ok) throw new Error(typeof body.error === "string" ? body.error : "The request failed.");
  return body;
}
