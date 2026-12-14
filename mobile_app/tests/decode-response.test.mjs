import test from "node:test";
import assert from "node:assert/strict";
import { readDecodeResponse } from "../static/decode-response.mjs";

test("valid empty and matching results are decoded via text, not Safari response.json", async () => {
  const response = { status: 200, ok: true, redirected: false,
    headers: new Headers({ "Content-Type": "application/json" }),
    text: async () => JSON.stringify({ codes: [] }),
    json: async () => { throw new SyntaxError("The string did not match the expected pattern."); },
  };
  assert.deepEqual(await readDecodeResponse(response), []);
  response.text = async () => JSON.stringify({ codes: [{ gtin: "0012345678905", format: "EAN13" }] });
  assert.equal((await readDecodeResponse(response))[0].gtin, "0012345678905");
});

test("empty 200 or 204 response is a clear retryable error, not a Safari parsing error", async () => {
  for (const status of [200, 204]) {
    const response = new Response(null, { status, headers: { "Content-Type": "application/json" } });
    await assert.rejects(readDecodeResponse(response), error => /empty reply/.test(error.message) && !error.signInRequired);
  }
});

test("HTML login and redirects require sign-in without printing server response content", async () => {
  const response = new Response("<html>private login form</html>", { headers: { "Content-Type": "text/html" } });
  await assert.rejects(readDecodeResponse(response), error => error.signInRequired && !error.message.includes("private"));
  await assert.rejects(readDecodeResponse({ redirected: true, headers: new Headers(), status: 200 }), error => error.signInRequired);
});

test("temporary HTML gateway failure remains retryable", async () => {
  const response = new Response("<html>unavailable</html>", { status: 502, headers: { "Content-Type": "text/html" } });
  await assert.rejects(readDecodeResponse(response), error => /Scan failed \(502\)/.test(error.message) && !error.signInRequired);
});

test("malformed JSON and missing codes receive clear errors", async () => {
  for (const body of ["broken", "{}", "null", '{"codes":null}']) {
    await assert.rejects(readDecodeResponse(new Response(body, { headers: { "Content-Type": "application/json" } })), /unreadable|incomplete/);
  }
});

test("API errors preserve their useful explanation", async () => {
  const response = new Response('{"error":"Image too large."}', { status: 413, headers: { "Content-Type": "application/json" } });
  await assert.rejects(readDecodeResponse(response), /Image too large/);
});

test("password-session expiry requests a new login instead of endless camera retries", async () => {
  const response = new Response(JSON.stringify({ sign_in_required: true }), { status: 401, headers: { "Content-Type": "application/json" } });
  await assert.rejects(readDecodeResponse(response), error => error.signInRequired && /Signed out/.test(error.message));
});
