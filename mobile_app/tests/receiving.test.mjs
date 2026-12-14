import test from 'node:test';
import assert from 'node:assert/strict';
import { bootReceiving, exactInventoryId } from '../static/receiving.mjs';

class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.hidden = true; this.disabled = false;
    this.handlers = new Map(); this.children = [];
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
  click() { return this.handlers.get('click')(); }
}
const reply = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});
const REQUEST = '11111111-1111-4111-8111-111111111111';
const request_id = REQUEST.replaceAll('-', '');
const ID = 'INV-000001';
const CONFIG = { enabled: true, scope: 'isolated_test', csrf_token: 'csrf' };
const unit = (inventory_id = ID, extra = {}) => ({
  inventory_id, product_name: 'Pending sneaker', style_code: 'TEST-1', size: '9W',
  status: 'Pending', location: 'Demo store', purchase_date: '2026-11-14', ...extra,
});
const stock = (...units) => reply({ units, next_after: null });
const reviewed = (pair = unit()) => reply({ inventory_id: pair.inventory_id, unit: pair, review_token: 'signed' });
const received = (mirror_state = 'synced') => ({ request_id, inventory_id: ID, status: 'Inventory', mirror_state });

function fixture(send, { search = '', stored = [] } = {}) {
  const nodes = new Map(), saved = new Map(stored), calls = [];
  const get = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const document = { getElementById: get, createElement: () => new Element() };
  const storage = {
    getItem: key => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key),
  };
  const app = bootReceiving({ document, send: (url, options) => {
    calls.push([url, options]); return send(url, options);
  }, crypto: { randomUUID: () => REQUEST }, storage, location: { search } });
  return { get, saved, app, calls };
}

test('exact pair ID is required and disabled controls stay hidden', async () => {
  assert.equal(exactInventoryId(' inv-000001 '), 'INV-000001');
  assert.throws(() => exactInventoryId('1234567890123'), /Choose a product/);
  assert.throws(() => exactInventoryId('INV-000000'), /Choose a product/);
  const view = fixture(async () => reply({ enabled: false }));
  await view.app.ready;
  assert.equal(view.get('receiving-controls').hidden, true);
  assert.equal(view.calls.length, 1);
});

test('pending pairs open an exact signed review and require explicit physical confirmation', async () => {
  const pair = unit(ID, { product_name: '<script>unsafe</script>' });
  const duplicates = unit('INV-000002', { product_name: pair.product_name });
  const view = fixture(async url => {
    if (url.endsWith('/config')) return reply(CONFIG);
    if (url.startsWith('/api/stock?')) return stock(pair, duplicates, unit('INV-000003', { status: 'Sold' }));
    if (url.endsWith('/review')) return reviewed(pair);
    if (url.endsWith('/confirm')) return reply(received(), 201);
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  const rows = view.get('receiving-list').children;
  assert.equal(rows.length, 2);
  assert.match(rows[1].children[0].textContent, /Size 9W.*INV-000002/);
  assert.equal(new URL(view.calls[1][0], 'https://test.example').searchParams.get('status'), 'Pending');
  await rows[0].click();
  assert.equal(view.get('receiving-controls').hidden, true);
  assert.equal(view.get('receiving-review-panel').hidden, false);
  assert.match(view.get('receiving-details').children[0].children[0].textContent, /<script>unsafe<\/script>/);
  assert.equal(view.calls.filter(([, request]) => request.method === 'POST').length, 1);
  await view.get('receiving-confirm').click();
  const confirm = view.calls.find(([url]) => url.endsWith('/confirm'));
  assert.deepEqual(JSON.parse(confirm[1].body), { scope: 'isolated_test',
    inventory_id: ID, request_id, review_token: 'signed', physical_possession: true });
  assert.equal(view.saved.size, 0);
  assert.match(view.get('receiving-status').textContent, /received and synced/);
});

test('lost receiving reply is looked up automatically without replay', async () => {
  let posts = 0;
  const view = fixture(async url => {
    if (url.endsWith('/config')) return reply(CONFIG);
    if (url.startsWith('/api/stock?')) return stock(unit());
    if (url.endsWith('/review')) return reviewed();
    if (url.endsWith('/confirm')) { posts++; throw new Error('Connection lost'); }
    if (url.includes('/requests/')) return reply(received('needs_review'));
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  await view.get('receiving-list').children[0].click();
  await view.get('receiving-confirm').click();
  assert.equal(posts, 1);
  assert.equal(view.saved.size, 0);
  assert.match(view.get('receiving-status').textContent, /received.*Sheet update pending/);
  assert.equal(view.get('receiving-sheet-panel').hidden, false);
  assert.match(view.get('receiving-sheet-pair').textContent, /INV-000001/);
});

test('Sheet retry is pinned to the received pair and has a separate confirmation', async () => {
  let receives = 0, retries = 0;
  const view = fixture(async (url, request) => {
    if (url.endsWith('/config')) return reply(CONFIG);
    if (url.startsWith('/api/stock?')) return stock(unit());
    if (url === '/api/receiving/review') return reviewed();
    if (url === '/api/receiving/confirm') { receives++; return reply(received('needs_review'), 201); }
    if (url.endsWith('/sheet-retry/review')) return reviewed(unit(ID, { status: 'Inventory' }));
    if (url.endsWith('/sheet-retry/confirm')) {
      retries++; assert.equal(JSON.parse(request.body).inventory_id, ID);
      return reply({ request_id, inventory_id: ID, mirror_state: 'synced', completed: true }, 201);
    }
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  await view.get('receiving-list').children[0].click();
  await view.get('receiving-confirm').click();
  assert.equal(view.get('receiving-sheet-panel').hidden, false);
  assert.match(view.get('receiving-sheet-pair').textContent, /Pending sneaker.*9W.*INV-000001/);
  await view.get('receiving-sheet-review').click();
  assert.equal(retries, 0);
  await view.get('receiving-sheet-confirm').click();
  assert.equal(receives, 1);
  assert.equal(retries, 1);
  assert.match(view.get('receiving-status').textContent, /Sheet update synced/);
});

test('the retry link checks a saved request before reviewing its exact pair', async () => {
  const view = fixture(async (url, request) => {
    if (url.endsWith('/config')) return reply(CONFIG);
    if (url.startsWith('/api/stock?')) return stock();
    if (url.includes('/requests/')) return reply({ error: 'Not saved' }, 404);
    if (url.endsWith('/sheet-retry/review')) {
      assert.equal(JSON.parse(request.body).inventory_id, ID);
      return reviewed(unit(ID, { status: 'Inventory' }));
    }
    throw new Error(`Unexpected ${url}`);
  }, { search: '?retry=INV-000001',
    stored: [['inventoryiq-test-receiving-sheet-retry', JSON.stringify({ request_id, inventory_id: ID })]] });
  await view.app.ready;
  const paths = view.calls.map(([path]) => path);
  assert.ok(paths.indexOf('/api/receiving/sheet-retry/requests/' + request_id) < paths.indexOf('/api/receiving/sheet-retry/review'));
  assert.equal(view.get('receiving-sheet-confirm').hidden, false);
  assert.equal(paths.some(path => path.endsWith('/confirm')), false);
});

test('checking a started Sheet retry keeps the original request and offers only a status check', async () => {
  const view = fixture(async url => {
    if (url.endsWith('/config')) return reply(CONFIG);
    if (url.startsWith('/api/stock?')) return stock();
    if (url.includes('/requests/')) return reply({ request_id, inventory_id: ID, mirror_state: 'needs_review', completed: false });
    throw new Error(`Unexpected ${url}`);
  }, { search: '?retry=INV-000001',
    stored: [['inventoryiq-test-receiving-sheet-retry', JSON.stringify({ request_id, inventory_id: ID })]] });
  await view.app.ready;
  assert.equal(view.saved.size, 1);
  assert.equal(view.get('receiving-sheet-check-request').hidden, false);
  assert.equal(view.get('receiving-sheet-confirm').hidden, true);
  assert.equal(view.calls.some(([, request]) => request.method === 'POST'), false);
});
