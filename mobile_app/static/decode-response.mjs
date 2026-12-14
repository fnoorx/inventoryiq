// Validate the transport before interpreting a decoder result. Safari's JSON
// parser otherwise reports empty/HTML replies as an unhelpful pattern error.
export class DecodeResponseError extends Error {
  constructor(message, signInRequired = false) {
    super(message);
    this.signInRequired = signInRequired;
  }
}

export async function readDecodeResponse(response) {
  const type = (response.headers.get("Content-Type") || "").toLowerCase();
  if (response.redirected || ((response.status === 401 || response.status === 403) && !type.includes("json"))) {
    throw new DecodeResponseError("Signed out. Reload and sign in.", true);
  }
  const text = await response.text();
  if (!text.trim()) {
    throw new DecodeResponseError(`Scan failed (empty reply, ${response.status}).`);
  }
  if (!type.includes("application/json")) {
    if (type.includes("text/html") && response.ok) {
      throw new DecodeResponseError("Signed out. Reload and sign in.", true);
    }
    throw new DecodeResponseError(`Scan failed (${response.status}).`);
  }
  let data;
  try { data = JSON.parse(text); }
  catch { throw new DecodeResponseError(`Scan failed (unreadable, ${response.status}).`); }
  if (!response.ok) {
    if (response.status === 401 && data?.sign_in_required === true) {
      throw new DecodeResponseError("Signed out. Reload and sign in.", true);
    }
    throw new DecodeResponseError(typeof data?.error === "string" ? data.error : `Scan failed (${response.status}).`);
  }
  if (!data || !Array.isArray(data.codes)) {
    throw new DecodeResponseError("Scan incomplete. Try again.");
  }
  return data.codes;
}
