import test from "node:test";
import assert from "node:assert/strict";
import { LIMIT, ScanSession, restoreHistory, validGtin } from "../static/scan-state.mjs";

const code = { gtin: "0012345678905", format: "EAN13" };
const key = code.gtin.padStart(14, "0");
const stamp = "2026-10-29T12:00:00.000Z";

test("accept requires a candidate and repeated camera frames cannot add pairs", () => {
  const session = new ScanSession();
  assert.equal(session.accept(key, "TEST-1", stamp), null);
  assert.equal(session.detect([code]), true);
  for (let index = 0; index < 10; index++) assert.equal(session.detect([code]), false);
  assert.ok(session.accept(key, "TEST-1", stamp));
  assert.equal(session.accept(key, "TEST-2", stamp), null);
  assert.equal(session.detect([code]), false);
  assert.equal(session.scans.length, 1);
});

test("a deliberate next pair allows the same UPC as a second physical pair", () => {
  const session = new ScanSession();
  session.detect([code]); session.accept(key, "TEST-1", stamp);
  session.nextPair(); session.detect([code]); session.accept(key, "TEST-2", stamp);
  assert.equal(session.scans.length, 2);
  assert.notEqual(session.scans[0].id, session.scans[1].id);
});

test("UPC-A and its zero-prefixed EAN-13 collapse to one candidate", () => {
  const session = new ScanSession();
  session.detect([code, { gtin: "012345678905", format: "UPCA" }]);
  assert.equal(session.candidates.length, 1);
});

test("multiple distinct valid codes require choosing an existing candidate", () => {
  const session = new ScanSession();
  session.detect([code, { gtin: "0040000000044", format: "EAN13" }]);
  assert.equal(session.candidates.length, 2);
  assert.equal(session.accept("unrelated", "TEST-1", stamp), null);
  assert.ok(session.accept(key, "TEST-1", stamp));
});

test("bad checksums, nonnumeric values, and malicious markup never become candidates", () => {
  const session = new ScanSession();
  assert.equal(validGtin("0012345678906"), false);
  assert.equal(validGtin("<script>alert(1)</script>"), false);
  assert.equal(validGtin("123"), false);
  assert.equal(session.detect([{ gtin: "0012345678906" }, null]), false);
  assert.equal(session.phase, "ready");
});

test("accepted history survives reload; unaccepted candidates do not persist", () => {
  const session = new ScanSession();
  session.detect([code]); session.accept(key, "TEST-1", stamp);
  session.nextPair(); session.detect([code]);
  const restored = new ScanSession(restoreHistory(session.serialize()));
  assert.deepEqual(restored.scans, session.scans);
  assert.deepEqual(restored.candidates, []);
  assert.equal(restored.phase, "ready");
});

test("corrupt, old-version, duplicate-ID, and invalid history is rejected", () => {
  const valid = { ...code, id: "TEST-1", acceptedAt: stamp };
  assert.deepEqual(restoreHistory("broken"), []);
  assert.deepEqual(restoreHistory(JSON.stringify({ version: 2, scans: [valid] })), []);
  const records = [valid, valid, { ...valid, id: "<img>" }, { ...valid, id: "TEST-2", acceptedAt: "bad" }, { ...valid, id: "TEST-3", gtin: "123" }];
  assert.equal(restoreHistory(JSON.stringify({ version: 1, scans: records })).length, 1);
});

test("history has an explicit limit, never silently drops an accepted scan", () => {
  const session = new ScanSession(Array.from({ length: LIMIT }, (_, index) => ({ ...code, id: `TEST-${index}`, acceptedAt: stamp })));
  session.detect([code]);
  assert.equal(session.accept(key, "TEST-extra", stamp), null);
  assert.equal(session.scans.length, LIMIT);
});
