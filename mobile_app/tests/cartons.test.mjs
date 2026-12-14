import test from 'node:test';
import assert from 'node:assert/strict';
import { bootCartons } from '../static/cartons.mjs';

class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.hidden = true; this.checked = false;
    this.handlers = new Map(); this.children = [];
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  setAttribute() {}
  dispatchEvent(event) { return this.handlers.get(event.type)?.(event); }
  replaceChildren() { this.children = []; }
  append(child) { this.children.push(child); child.parent = this; }
  remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}

const response = (data, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { 'Content-Type': 'application/json' },
});
const CARTON = 'a'.repeat(32);
const REQUEST = '11111111-1111-4111-8111-111111111111';

function fixture(send, randomUUID = () => REQUEST, confirm = () => true) {
  const nodes = new Map();
  const get = (id) => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  const document = { getElementById: get, createElement: () => new Element() };
  const app = bootCartons({ document, fetch: send, randomUUID, confirm });
  return { get, app };
}

test('disabled server shows no carton controls or writes', async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return response({ enabled: false }); });
  await view.app.ready;
  assert.equal(view.get('cartons-controls').hidden, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].method, 'GET');
});

test('carton actions show icons and only delete or ship after confirmation', async () => {
  const calls = [];
  let state, packed = false, approved = false;
  const assignment = 'b'.repeat(32);
  const inventory = 'INV-000001';
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    if (url.endsWith('/config')) return response({ enabled: true, scope: 'isolated_test', csrf_token: 'csrf' });
    if (url === '/api/cartons' && options.method === 'GET') return response({
      scope: 'isolated_test', cartons: state === 'open' ? [{ carton_id: CARTON, label: 'A', state }] : [],
    });
    if (url === '/api/cartons') { state = 'open'; return response({ carton_id: CARTON, state }, 201); }
    if (url.includes('/available-pairs?')) return response({
      pairs: packed ? [] : [{ inventory_id: inventory, product_name: '<img src=x>', style_code: 'T', size: '9' }],
      next_after: null,
    });
    if (url === `/api/cartons/${CARTON}`) return response({
      carton: { carton_id: CARTON, label: 'A', state },
      confirmation: 'snapshot',
      items: packed ? [{ assignment_id: assignment, inventory_id: inventory, product_name: '<img src=x>',
        style_code: 'T', size: '9', status: 'Inventory' }] : [],
    });
    if (url.endsWith('/pack')) { packed = true; return response({ carton_id: CARTON, inventory_id: inventory, state: 'packed' }, 201); }
    if (url.endsWith('/remove')) { packed = false; return response({ carton_id: CARTON, assignment_id: assignment, state: 'removed' }); }
    if (url.endsWith('/ship')) { state = 'shipped'; return response({ shipment_id: CARTON }); }
    if (url.endsWith('/delete')) { state = 'deleted'; return response({ carton_id: CARTON, state }); }
    throw new Error(`Unexpected ${url}`);
  }, undefined, () => approved);
  const click = id => view.get(id).handlers.get('click')();
  await view.app.ready;
  view.get('carton-label').value = 'A';
  await click('carton-create');
  const actions = () => view.get('carton-list').children[0].children[1].children;
  assert.deepEqual(actions().map(button => button.textContent), ['✎', '×', '🚚']);
  assert.equal(view.get('carton-list').children[0].children[0].textContent, 'A');
  const pairList = view.get('carton-pair-list');
  assert.equal(view.get('carton-pair-search').value, '');
  assert.equal(pairList.children[0].textContent, '<img src=x>');
  assert.match(pairList.children[0].children[0].textContent, /Size 9/);
  await pairList.children[0].handlers.get('click')();
  assert.equal(pairList.children.length, 0);
  assert.match(view.get('carton-items').children[0].children[0].textContent, /<img src=x>/);
  const removal = view.get('carton-items').children[0].children[1];
  assert.equal(removal.textContent, '×');
  await actions()[1].handlers.get('click')();
  await actions()[2].handlers.get('click')();
  assert.equal(calls.some(([url]) => /\/(delete|ship)$/.test(url)), false);
  approved = true;
  await removal.handlers.get('click')();
  await actions()[1].handlers.get('click')();
  assert.equal(view.get('carton-detail').hidden, true);
  view.get('carton-label').value = 'A';
  await click('carton-create');
  await pairList.children[0].handlers.get('click')();
  await actions()[2].handlers.get('click')();
  assert.equal(view.get('carton-list').children.length, 0);
  assert.equal(calls.some(([url]) => url.includes('/review')), false);
  const getWrite = action => calls.find(([url]) => url.endsWith('/' + action))[1];
  assert.deepEqual(JSON.parse(getWrite('pack').body), {
    scope: 'isolated_test', inventory_id: inventory, request_id: REQUEST.replaceAll('-', ''), edit: true,
  });
  assert.equal(getWrite('pack').headers['X-CSRF-Token'], 'csrf');
  assert.equal(JSON.parse(getWrite('remove').body).assignment_id, assignment);
  assert.deepEqual(JSON.parse(getWrite('ship').body).confirmation, 'snapshot');
});

test('missing secure UUID support cannot create even a test carton', async () => {
  const calls = [];
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    return response(url.endsWith('/config') ? { enabled: true, scope: 'isolated_test', csrf_token: 'csrf' } :
      { scope: 'isolated_test', cartons: [] });
  }, null);
  await view.app.ready;
  view.get('carton-label').value = 'A';
  await view.get('carton-create').handlers.get('click')();
  assert.equal(calls.length, 2);
  assert.match(view.get('cartons-status').textContent, /Reload over HTTPS/);
});
