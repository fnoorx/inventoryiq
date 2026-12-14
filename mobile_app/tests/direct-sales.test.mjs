import test from 'node:test';
import assert from 'node:assert/strict';
import { bootDirectSales, readSaleReply, salePayload } from '../static/direct-sales.mjs';

class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.hidden = true; this.checked = false;
    this.disabled = false; this.dataset = {}; this.handlers = new Map(); this.children = [];
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  replaceChildren() { this.children = []; }
  append(child) { this.children.push(child); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}

const response = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});
const REQUEST = '11111111-1111-4111-8111-111111111111';
function fixture(send, randomUUID = () => REQUEST) {
  const nodes = new Map(), saved = new Map();
  const get = (selector) => {
    if (!nodes.has(selector)) nodes.set(selector, new Element());
    return nodes.get(selector);
  };
  const document = { querySelector: get, createElement: () => new Element() };
  const storage = { getItem: (key) => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value), removeItem: (key) => saved.delete(key) };
  const app = bootDirectSales({ document, send, crypto: { randomUUID }, storage });
  return { get, app, saved };
}

function fill(view) {
  view.get('#sale-inventory-id').value = 'INV-000001';
  view.get('#sale-time').value = '2026-07-01T12:00';
  view.get('#sale-item-price').value = '150.00';
  view.get('#sale-net-received').value = '120.55';
}

test('sale payload contains only reviewed sale fields and exact decimal text', () => {
  const payload = salePayload({ inventory_id: 'inv-000001', sold_at: '2026-07-01T12:00:00-04:00',
    item_price: '150.00', net_received: '120.55', shipping_charged: '10.00' });
  assert.equal(payload.inventory_id, 'INV-000001');
  assert.equal(payload.sold_at, '2026-07-01T16:00:00.000Z');
  assert.equal(payload.net_received, '120.55');
  assert.equal(payload.shipping_charged, '10.00');
  assert.equal(payload.buyer_name, undefined);
  assert.throws(() => salePayload({ ...payload, item_price: '' }), /sale price/);
  assert.throws(() => salePayload({ ...payload, net_received: '12.345' }), /what you received/);
});

test('disabled service hides test sale controls', async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return response({ enabled: false }); });
  await view.app.ready;
  assert.equal(view.get('#sale-controls').hidden, true);
  assert.equal(calls.length, 1);
});

test('review, physical confirmation and save use one durable request ID', async () => {
  const calls = [];
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url.endsWith('/review')) return response({ scope: 'isolated_test', review_token: 'signed',
      preview: { inventory_id: 'INV-000001', item_price: '150.00', net_received: '120.55',
        total_cost: '105.00', profit: '15.55', holds: [], ready_for_confirmation: true } });
    if (url.endsWith('/confirm')) return response({ sale_id: 'a'.repeat(32), inventory_id: 'INV-000001',
      state: 'sold', mirror_state: 'synced' }, 201);
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  fill(view);
  await view.get('#sale-review').handlers.get('click')();
  assert.equal(view.get('#sale-review-panel').hidden, false);
  assert.match(view.get('#sale-review-details').children[0].textContent, /INV-000001/);
  const before = calls.length;
  await view.get('#sale-confirm').handlers.get('click')();
  assert.equal(calls.length, before);
  view.get('#sale-physical-confirmed').checked = true;
  await view.get('#sale-confirm').handlers.get('click')();
  const confirm = calls.find(([url]) => url.endsWith('/confirm'));
  assert.equal(confirm[1].headers['X-CSRF-Token'], 'csrf');
  assert.equal(JSON.parse(confirm[1].body).request_id, REQUEST.replaceAll('-', ''));
  assert.equal(view.saved.size, 0);
  assert.match(view.get('#sale-status').textContent, /Saved sale [a-f0-9]+ \(INV-000001\)/);
});

test('lost confirm reply checks request status without submitting another sale', async () => {
  let posts = 0;
  const view = fixture(async (url) => {
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url.endsWith('/review')) return response({ review_token: 'signed', preview: {
      inventory_id: 'INV-000001', item_price: '150.00', net_received: '120.55',
      total_cost: '105.00', profit: '15.55', holds: [], ready_for_confirmation: true } });
    if (url.endsWith('/confirm')) { posts++; throw new Error('Connection lost'); }
    if (url.includes('/requests/')) return response({ sale_id: 'a'.repeat(32),
      inventory_id: 'INV-000001', mirror_state: 'retry_pending' });
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  fill(view);
  await view.get('#sale-review').handlers.get('click')();
  view.get('#sale-physical-confirmed').checked = true;
  await view.get('#sale-confirm').handlers.get('click')();
  assert.equal(posts, 1);
  assert.equal(view.saved.size, 1);
  await view.get('#sale-check-request').handlers.get('click')();
  assert.equal(posts, 1);
  assert.equal(view.saved.size, 0);
  assert.match(view.get('#sale-status').textContent, /retry_pending/);
});

test('a rejected request can re-review the same sale with its original UUID', async () => {
  const confirmations = [];
  const view = fixture(async (url, options) => {
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url.endsWith('/review')) return response({ review_token: 'signed', preview: {
      inventory_id: 'INV-000001', item_price: '150.00', net_received: '120.55',
      total_cost: '105.00', profit: '15.55', holds: [], ready_for_confirmation: true } });
    if (url.endsWith('/confirm')) {
      confirmations.push(JSON.parse(options.body).request_id);
      return confirmations.length === 1 ? response({ error: 'Review again.' }, 409)
        : response({ sale_id: 'a'.repeat(32), inventory_id: 'INV-000001', mirror_state: 'synced' }, 201);
    }
    if (url.includes('/requests/')) return response({ error: 'Not yet saved.' }, 404);
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  fill(view);
  await view.get('#sale-review').handlers.get('click')();
  view.get('#sale-physical-confirmed').checked = true;
  await view.get('#sale-confirm').handlers.get('click')();
  assert.equal(view.saved.size, 1);
  await view.get('#sale-check-request').handlers.get('click')();
  await view.get('#sale-review').handlers.get('click')();
  view.get('#sale-physical-confirmed').checked = true;
  await view.get('#sale-confirm').handlers.get('click')();
  assert.deepEqual(confirmations, [REQUEST.replaceAll('-', ''), REQUEST.replaceAll('-', '')]);
  assert.equal(view.saved.size, 0);
});

test('failed copied-Sheet mirror gets a separate reviewed retry without a second sale', async () => {
  let salePosts = 0, retryPosts = 0;
  const view = fixture(async (url) => {
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url === '/api/direct-sales/review') return response({ review_token: 'signed', preview: {
      inventory_id: 'INV-000001', item_price: '150.00', net_received: '120.55',
      total_cost: '105.00', profit: '15.55', holds: [], ready_for_confirmation: true } });
    if (url === '/api/direct-sales/confirm') {
      salePosts++; return response({ sale_id: 'a'.repeat(32), inventory_id: 'INV-000001',
        state: 'sold', mirror_state: 'needs_review' }, 201);
    }
    if (url.endsWith('/sheet-retry/review')) return response({ inventory_id: 'INV-000001',
      sale_id: 'a'.repeat(32), mirror_state: 'needs_review', review_token: 'sheet-signed' });
    if (url.endsWith('/sheet-retry/confirm')) {
      retryPosts++; return response({ scope: 'isolated_test', request_id: REQUEST.replaceAll('-', ''),
        inventory_id: 'INV-000001', mirror_state: 'synced', result_saved: true }, 201);
    }
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  fill(view);
  await view.get('#sale-review').handlers.get('click')();
  view.get('#sale-physical-confirmed').checked = true;
  await view.get('#sale-confirm').handlers.get('click')();
  assert.equal(view.get('#sale-sheet-panel').hidden, false);
  assert.equal(view.get('#sale-sheet-inventory-id').value, 'INV-000001');
  await view.get('#sale-sheet-review').handlers.get('click')();
  assert.equal(view.get('#sale-sheet-review-panel').hidden, false);
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  assert.equal(salePosts, 1);
  assert.equal(retryPosts, 1);
  assert.equal(view.saved.size, 0);
  assert.match(view.get('#sale-status').textContent, /synced/);
});

test('completed failed Sheet retry can be reviewed again without another sale', async () => {
  let retryPosts = 0;
  const view = fixture(async (url, options) => {
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url.endsWith('/sheet-retry/review')) return response({ inventory_id: 'INV-000001',
      sale_id: 'a'.repeat(32), mirror_state: 'needs_review', review_token: 'signed' });
    if (url.endsWith('/sheet-retry/confirm')) {
      retryPosts++; return response({ scope: 'isolated_test', request_id: JSON.parse(options.body).request_id,
        inventory_id: 'INV-000001', mirror_state: retryPosts === 1 ? 'needs_review' : 'synced', result_saved: true }, 201);
    }
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  view.get('#sale-sheet-inventory-id').value = 'INV-000001';
  await view.get('#sale-sheet-review').handlers.get('click')();
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  assert.equal(view.saved.size, 0);
  await view.get('#sale-sheet-review').handlers.get('click')();
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  assert.equal(retryPosts, 2);
  assert.match(view.get('#sale-status').textContent, /synced/);
});

test('unsaved Sheet retry reuses its UUID after an authoritative 404', async () => {
  const ids = [], second = '22222222-2222-4222-8222-222222222222';
  let generated = 0;
  const view = fixture(async (url, options) => {
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url.endsWith('/sheet-retry/review')) return response({ inventory_id: 'INV-000001',
      sale_id: 'a'.repeat(32), mirror_state: 'needs_review', review_token: 'signed' });
    if (url.endsWith('/sheet-retry/confirm')) {
      ids.push(JSON.parse(options.body).request_id);
      if (ids.length === 1) throw new Error('Connection lost');
      return response({ scope: 'isolated_test', request_id: ids.at(-1),
        inventory_id: 'INV-000001', mirror_state: 'synced', result_saved: true }, 201);
    }
    if (url.includes('/sheet-retry/requests/')) return response({ error: 'Not saved.' }, 404);
    throw new Error(`Unexpected ${url}`);
  }, () => { generated++; return generated === 1 ? REQUEST : second; });
  await view.app.ready;
  view.get('#sale-sheet-inventory-id').value = 'INV-000001';
  await view.get('#sale-sheet-review').handlers.get('click')();
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  assert.equal(view.saved.size, 1);
  await view.get('#sale-sheet-check-request').handlers.get('click')();
  await view.get('#sale-sheet-review').handlers.get('click')();
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  assert.deepEqual(ids, [REQUEST.replaceAll('-', ''), REQUEST.replaceAll('-', '')]);
  assert.equal(generated, 1);
  assert.equal(view.saved.size, 0);
});

test('HTML/error replies do not leak into the sale page', async () => {
  await assert.rejects(() => readSaleReply(new Response('<html>private details</html>', { status: 502 })), /unreadable/);
});

test('a started Sheet retry with no saved result stays pending', async () => {
  let retries = 0;
  const view = fixture(async (url, options) => {
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url.endsWith('/sheet-retry/review')) return response({ inventory_id: 'INV-000001',
      sale_id: 'a'.repeat(32), mirror_state: 'needs_review', review_token: 'signed' });
    if (url.endsWith('/sheet-retry/confirm')) { retries++; throw new Error('Connection lost'); }
    if (url.includes('/sheet-retry/requests/')) return response({ scope: 'isolated_test',
      request_id: url.split('/').at(-1), inventory_id: 'INV-000001', mirror_state: 'needs_review', result_saved: false });
    throw new Error(`Unexpected ${url}`);
  });
  await view.app.ready;
  view.get('#sale-sheet-inventory-id').value = 'INV-000001';
  await view.get('#sale-sheet-review').handlers.get('click')();
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  await view.get('#sale-sheet-check-request').handlers.get('click')();
  assert.equal(view.saved.size, 1);
  assert.match(view.get('#sale-status').textContent, /no saved result yet/);
  await view.get('#sale-sheet-confirm').handlers.get('click')();
  assert.equal(retries, 1);
});
