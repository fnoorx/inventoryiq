export function bootCartons({ document, fetch, randomUUID, confirm = message => window.confirm(message) }) {
  const $ = id => document.getElementById(id);
  const search = $('carton-pair-search');
  const pairList = $('carton-pair-list');
  const morePairs = $('carton-pair-more');
  const pairStatus = $('carton-pair-status');
  const retryPairs = $('carton-pair-retry');
  const status = $('cartons-status');
  const requests = new Map(), pairButtons = new Map();
  let csrf, scope, selected, busy = false;
  let pairGeneration = 0, pairTimer, pairCursor, loadingPairs = false;

  function note(message) {
    status.textContent = selected ? '' : message;
    $('carton-edit-status').textContent = selected ? message : '';
  }

  function icon(symbol, label, action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'secondary action-icon';
    button.textContent = symbol;
    button.title = label;
    button.setAttribute('aria-label', label);
    button.addEventListener('click', action);
    return button;
  }

  function requestId(action, target) {
    const previous = requests.get(action);
    if (previous?.target === target) return previous.id;
    if (typeof randomUUID !== 'function') throw new Error('Reload over HTTPS.');
    const id = randomUUID().replaceAll('-', '');
    requests.set(action, { target, id });
    return id;
  }

  async function api(path, payload) {
    const headers = { 'X-Scan-Request': '1' };
    if (payload) {
      headers['Content-Type'] = 'application/json';
      headers['X-CSRF-Token'] = csrf;
    }
    const response = await fetch(path, {
      method: payload ? 'POST' : 'GET', headers, credentials: 'same-origin',
      ...(payload ? { body: JSON.stringify({ scope, ...payload }) } : {}),
    });
    if (response.redirected || !(response.headers.get('content-type') || '').includes('application/json')) {
      throw new Error('No reply. Refresh and check the carton.');
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data?.error || 'The action could not finish.');
    return data;
  }

  function resetPairs() {
    clearTimeout(pairTimer);
    pairGeneration++;
    pairCursor = null;
    loadingPairs = false;
    pairButtons.clear();
    pairList.replaceChildren();
    morePairs.hidden = retryPairs.hidden = true;
    pairStatus.textContent = '';
    $('carton-pair-scroll').scrollTop = 0;
  }

  async function loadPairs(append = false) {
    if (!selected || (append && (!pairCursor || loadingPairs))) return;
    if (!append) resetPairs();
    const current = pairGeneration, id = selected.carton.carton_id;
    const query = search.value.trim();
    const params = new URLSearchParams({ query, ...(append ? { after: pairCursor } : {}) });
    loadingPairs = true;
    morePairs.disabled = true;
    pairStatus.textContent = 'Loading pairs…';
    try {
      const data = await api(`/api/cartons/${id}/available-pairs?${params}`);
      if (current !== pairGeneration) return;
      const isInventoryId = value => typeof value === 'string' && /^INV-\d{6,}$/.test(value);
      if (!Array.isArray(data.pairs) || !(data.next_after === null || isInventoryId(data.next_after))) {
        throw new Error("Couldn't load available pairs.");
      }
      for (const pair of data.pairs) {
        if (!isInventoryId(pair?.inventory_id) || pairButtons.has(pair.inventory_id)) continue;
        const button = document.createElement('button'), detail = document.createElement('small');
        button.type = 'button';
        button.className = 'secondary product-match';
        const name = pair.product_name || 'Unnamed pair';
        const size = pair.size ? `Size ${pair.size}` : 'Size unknown';
        button.textContent = name;
        detail.textContent = [size, pair.style_code, pair.inventory_id].filter(Boolean).join(' · ');
        button.setAttribute('aria-label', `Add ${name}, ${size}, ${pair.inventory_id}`);
        button.disabled = busy;
        button.append(detail);
        button.addEventListener('click', () => packPair(id, pair, button));
        pairButtons.set(pair.inventory_id, button);
        pairList.append(button);
      }
      pairCursor = data.next_after;
      morePairs.hidden = !pairCursor;
      pairStatus.textContent = pairButtons.size ? '' : query ? 'No matching pairs.' : 'No pairs available to pack.';
    } catch (error) {
      if (current === pairGeneration) {
        pairStatus.textContent = error.message || "Couldn't load available pairs.";
        retryPairs.hidden = append;
      }
    } finally {
      if (current === pairGeneration) {
        loadingPairs = false;
        morePairs.disabled = false;
      }
    }
  }

  function updateButtons() {
    for (const button of pairButtons.values()) button.disabled = busy;
    for (const id of ['carton-create', 'carton-rename', 'carton-close', 'carton-refresh']) {
      $(id).disabled = busy;
    }
  }

  async function run(action) {
    if (busy) return;
    busy = true;
    updateButtons();
    try { await action(); }
    catch (error) { note(error.message || 'The action is unavailable.'); }
    finally { busy = false; updateButtons(); }
  }

  function remove(item) {
    return run(async () => {
      const id = selected.carton.carton_id;
      if (!confirm(`Remove ${item.product_name} from this carton?`)) return;
      const result = await api(`/api/cartons/${id}/remove`, { assignment_id: item.assignment_id, edit: true });
      if (result.carton_id !== id || result.assignment_id !== item.assignment_id || result.state !== 'removed') {
        throw new Error("Couldn't confirm the removal. Refresh the carton.");
      }
      await selectCarton(id);
      note('Pair removed.');
    });
  }

  async function loadCarton(id) {
    const data = await api(`/api/cartons/${encodeURIComponent(id)}`);
    if (data.carton?.carton_id !== id || !Array.isArray(data.items)) throw new Error("Couldn't load the carton.");
    return data;
  }

  async function selectCarton(id, focus = false, refreshPairs = true) {
    const data = await loadCarton(id);
    const changedCarton = selected?.carton.carton_id !== id;
    if (changedCarton) search.value = '';
    selected = data;
    const { carton, items } = selected;
    $('carton-detail').hidden = false;
    if (changedCarton || refreshPairs) $('carton-edit-name').value = carton.label;
    const list = $('carton-items');
    list.replaceChildren();
    if (!items.length) {
      const row = document.createElement('li');
      row.textContent = 'No pairs packed yet.';
      list.append(row);
    }
    for (const item of items) {
      const row = document.createElement('li'), description = document.createElement('span');
      description.textContent = [item.product_name, item.style_code, item.size && `Size ${item.size}`].filter(Boolean).join(' · ');
      row.append(description);
      row.append(icon('×', `Remove ${item.product_name} (${item.inventory_id})`, () => remove(item)));
      list.append(row);
    }
    note(`${items.length} pair${items.length === 1 ? '' : 's'} inside.`);
    if (focus) $('carton-detail-title').focus?.();
    if (refreshPairs) await loadPairs();
  }

  function finishCarton(id, action) {
    return run(async () => {
      const { carton, items, confirmation } = await loadCarton(id);
      const name = carton.label || 'Unnamed carton';
      const shipping = action === 'ship';
      if (shipping && !items.length) throw new Error('Add a pair before marking the carton shipped.');
      const contents = items.map(item => [item.product_name, item.size, item.inventory_id].filter(Boolean).join(' · '));
      if (!confirm(shipping ? `Mark "${name}" shipped?\n\n${contents.join('\n')}`
        : `Delete "${name}"?${items.length ? ' Its pairs will be available to pack again.' : ''}`)) return;
      const data = await api(`/api/cartons/${id}/${action}`, { confirmation });
      await refreshCartons(selected?.carton.carton_id === id ? null : selected?.carton.carton_id);
      if (shipping && /^[a-f0-9]{32}$/.test(data.shipment_id)) {
        const link = document.createElement('a');
        link.href = `/shipments?query=${data.shipment_id}`;
        link.textContent = 'View shipment';
        status.textContent = 'Marked shipped. ';
        status.append(link);
      } else if (!shipping && data.state === 'deleted') {
        note('Carton deleted.');
      }
    });
  }

  async function refreshCartons(id = selected?.carton.carton_id) {
    const data = await api('/api/cartons');
    if (data.scope !== scope || !Array.isArray(data.cartons)) throw new Error('Cartons unavailable.');
    const list = $('carton-list');
    list.replaceChildren();
    for (const carton of data.cartons) {
      const row = document.createElement('li'), name = document.createElement('strong');
      const actions = document.createElement('span');
      actions.className = 'icon-actions';
      name.textContent = carton.label || 'Unnamed carton';
      actions.append(icon('✎', `Edit ${name.textContent}`, () => run(() => selectCarton(carton.carton_id, true))));
      actions.append(icon('×', `Delete ${name.textContent}`, () => finishCarton(carton.carton_id, 'delete')));
      actions.append(icon('🚚', `Mark ${name.textContent} shipped`, () => finishCarton(carton.carton_id, 'ship')));
      row.append(name);
      row.append(actions);
      list.append(row);
    }
    if (id && data.cartons.some(carton => carton.carton_id === id)) await selectCarton(id);
    else {
      selected = null;
      resetPairs();
      $('carton-detail').hidden = true;
      note(data.cartons.length ? '' : 'No cartons yet.');
    }
  }

  $('carton-create').addEventListener('click', () => run(async () => {
    const label = $('carton-label').value.trim();
    if (!label) throw new Error('Enter a carton name.');
    const data = await api('/api/cartons', { label, request_id: requestId('create', label) });
    if (!/^[a-f0-9]{32}$/.test(data.carton_id)) throw new Error("Couldn't load the carton.");
    requests.delete('create');
    $('carton-label').value = '';
    await refreshCartons(data.carton_id);
    $('carton-detail-title').focus?.();
    note('Carton created.');
  }));

  $('carton-refresh').addEventListener('click', () => run(() => refreshCartons()));
  search.addEventListener('input', () => {
    resetPairs();
    pairTimer = setTimeout(() => void loadPairs(), 200);
  });
  retryPairs.addEventListener('click', () => loadPairs());
  morePairs.addEventListener('click', () => loadPairs(true));
  $('carton-pair-scroll').addEventListener('scroll', event => {
    const list = event.currentTarget;
    if (list.scrollHeight - list.clientHeight - list.scrollTop < 40) void loadPairs(true);
  });

  function packPair(id, pair, button) {
    return run(async () => {
      const inventoryId = pair.inventory_id;
      if (selected?.carton.carton_id !== id || pairButtons.get(inventoryId) !== button) return;
      const data = await api(`/api/cartons/${id}/pack`, {
        inventory_id: inventoryId, request_id: requestId('pack', `${id}:${inventoryId}`), edit: true,
      });
      if (data.carton_id !== id || data.inventory_id !== inventoryId || data.state !== 'packed') {
        throw new Error("Couldn't confirm the addition. Refresh the carton.");
      }
      requests.delete('pack');
      const visible = pairButtons.get(inventoryId);
      visible?.remove();
      pairButtons.delete(inventoryId);
      await selectCarton(id, false, false);
      if (!pairButtons.size && !loadingPairs) await loadPairs(Boolean(pairCursor));
      note(`Added ${pair.product_name || 'pair'}.`);
    });
  }

  $('carton-rename').addEventListener('click', () => run(async () => {
    const carton = selected?.carton, label = $('carton-edit-name').value.trim();
    if (!label) throw new Error('Enter a carton name.');
    if (!carton || label === carton.label || !confirm(`Save the new name "${label}"?`)) return;
    await api(`/api/cartons/${carton.carton_id}/rename`, { label, expected_label: carton.label });
    await refreshCartons(carton.carton_id);
    note('Name saved.');
  }));
  $('carton-close').addEventListener('click', () => {
    selected = null;
    $('carton-detail').hidden = true;
    search.value = '';
    resetPairs();
    note('');
  });

  const ready = run(async () => {
    const config = await api('/api/cartons/config');
    if (!config.enabled) { note('Cartons are unavailable.'); return; }
    if (!['isolated_test', 'business_rehearsal', 'business'].includes(config.scope)
        || typeof config.csrf_token !== 'string') throw new Error('Cartons unavailable.');
    scope = config.scope;
    csrf = config.csrf_token;
    $('cartons-controls').hidden = false;
    await refreshCartons();
  });
  return { ready };
}

if (typeof document !== 'undefined' && document.getElementById('cartons-status')) {
  bootCartons({ document, fetch: globalThis.fetch,
    randomUUID: globalThis.crypto?.randomUUID?.bind(globalThis.crypto) });
}
