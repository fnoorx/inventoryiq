import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../stockx-market-browser.js', import.meta.url), 'utf8');
const productId = '11111111-1111-4111-8111-111111111111';

function browser({ sku = productId, deadline, advance = 0, replyText = '{}', input = { variant_id: null } } = {}) {
  let now = 100000;
  const calls = [];
  const timeouts = [];
  const waits = [];
  class Clock extends Date { static now() { return now; } }
  const context = {
    location: { origin: 'https://stockx.com' },
    document: { scripts: [{ type: 'application/ld+json', textContent: JSON.stringify({ '@type': 'Product', sku, image: null }) }] },
    Date: Clock,
    AbortSignal: { timeout(value) { timeouts.push(value); return {}; } },
    setTimeout(fn, value) { waits.push(value); fn(); },
    async fetch(url, options) {
      calls.push({ url, options, body: JSON.parse(options.body) });
      now += advance;
      return { status: 200, headers: { get: () => 'application/json' }, text: async () => replyText };
    },
  };
  const expression = '(' + source + ')(' + JSON.stringify({ product_id: productId, ...input,
    ...(deadline === undefined ? {} : { deadline_ms: deadline }) }) + ')';
  return { run: () => vm.runInNewContext(expression, context), calls, timeouts, waits };
}

test('normal proof allows only the two fixed seller reads with existing default timeout', async () => {
  const fixture = browser();
  const result = JSON.parse(await fixture.run());
  assert.equal(result.product_id, productId);
  assert.deepEqual(fixture.calls.map(call => call.body.operationName), ['GetProductMarketCards', 'GetProductMarketSalesByCondition']);
  assert.deepEqual(fixture.timeouts, [12000, 12000]);
  for (const call of fixture.calls) {
    assert.equal(call.url, 'https://gateway.stockx.com/api/graphql');
    assert.equal(call.body.variables.viewerContext, 'SELLER');
    assert.equal(call.body.variables.currencyCode, 'CAD');
  }
});

test('a wrong SKU prevents every market query', async () => {
  const fixture = browser({ sku: 'other-product' });
  await assert.rejects(fixture.run(), /product identity/);
  assert.equal(fixture.calls.length, 0);
});

test('an expired worker request cannot issue queries or rate-limit waits', async () => {
  const fixture = browser({ deadline: 99999 });
  const result = JSON.parse(await fixture.run());
  assert.equal(fixture.calls.length, 0);
  assert.deepEqual(result.replies.map(reply => reply.status), [null, null]);
  assert.equal(fixture.waits.length, 0);
});

test('deadline bounds each fetch and prevents a second query after expiry', async () => {
  const fixture = browser({ deadline: 101000, advance: 2000 });
  const result = JSON.parse(await fixture.run());
  assert.deepEqual(fixture.timeouts, [1000]);
  assert.equal(fixture.calls.length, 1);
  assert.deepEqual(result.replies.map(reply => reply.status), [200, null]);
  assert.equal(fixture.waits.length, 0);
});

test('provider error bodies are removed before a worker can queue them', async () => {
  const fixture = browser({ replyText: JSON.stringify({ errors: [{ message: 'synthetic-private-detail' }] }) });
  const raw = await fixture.run();
  assert.equal(raw.includes('synthetic-private-detail'), false);
  assert.deepEqual(JSON.parse(raw).replies.map(reply => reply.text), [null, null]);
});

test('whole-product read stays whole-product when Chrome drops the null variant', async () => {
  for (const input of [{}, { variant_id: null }, { variant_id: '' }]) {
    const fixture = browser({ input });
    await fixture.run();
    for (const call of fixture.calls) {
      assert.equal(call.body.variables.isVariant, false);
      assert.equal(call.body.variables.id ?? call.body.variables.productId, productId);
    }
  }
  const variantId = '22222222-2222-4222-8222-222222222222';
  const fixture = browser({ input: { variant_id: variantId } });
  await fixture.run();
  for (const call of fixture.calls) {
    assert.equal(call.body.variables.isVariant, true);
    assert.equal(call.body.variables.id ?? call.body.variables.productId, variantId);
  }
});
