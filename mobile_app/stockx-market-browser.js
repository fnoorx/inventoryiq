// Fixed browser function, bundled only into the optional local Chrome extension.
// Only the two observed, read-only marketplace queries are allowed here.
async function stockxMarketQuery(input) {
  const deadline = Number.isSafeInteger(input.deadline_ms) ? input.deadline_ms : null;
  if (location.origin !== 'https://stockx.com') throw new Error('Open the StockX product page first.');
  const products = Array.from(document.scripts).filter(script => script.type === 'application/ld+json')
    .flatMap(script => { try { const value = JSON.parse(script.textContent); return Array.isArray(value) ? value : [value]; } catch { return []; } });
  const product = products.find(value => value['@type'] === 'Product' && value.sku === input.product_id);
  if (!product) throw new Error('The page did not confirm the requested product identity.');
  // chrome.scripting drops null object properties, so a whole-product request can
  // arrive with variant_id undefined; only a string names a variant.
  const variantId = typeof input.variant_id === 'string' && input.variant_id ? input.variant_id : null;
  const context = { market: 'CA', viewerContext: 'SELLER', currencyCode: 'CAD', condition: 'new-and-verified', isVariant: variantId !== null };
  const id = variantId || input.product_id;
  const operations = [
    { operationName: 'GetProductMarketCards', variables: { id, ...context }, hash: '1bbffeefba30f611f0aa844286d6365134a3d189bbf2a4628419d4f54bfc0311' },
    { operationName: 'GetProductMarketSalesByCondition', variables: { productId: id, ...context }, hash: 'e56e2616a42f6e418cf7cd1cd4f3a566dca13fbeaf987a463a2ee2ad5478b442' },
  ];
  const replies = [];
  for (const operation of operations) {
    const started = Date.now();
    try {
      if (deadline !== null && deadline <= started) throw new Error('Market request expired.');
      const response = await fetch('https://gateway.stockx.com/api/graphql', {
        method: 'POST', credentials: 'include', redirect: 'error',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json',
          'apollographql-client-name': 'Iron', 'apollographql-client-version': '2026.10.25.00',
          'App-Platform': 'Iron', 'App-Version': '2026.10.25.00',
          'selected-country': 'CA', 'x-operation-name': operation.operationName },
        body: JSON.stringify({ operationName: operation.operationName, variables: operation.variables,
          extensions: { persistedQuery: { version: 1, sha256Hash: operation.hash } } }),
        signal: AbortSignal.timeout(deadline === null ? 12000 : Math.max(1, Math.min(12000, deadline - Date.now()))),
      });
      const json = response.headers.get('Content-Type')?.includes('application/json');
      let text = response.status === 200 && json ? await response.text() : null;
      if (text !== null && text.length <= 1000000) {
        const payload = JSON.parse(text);
        if (!payload || typeof payload !== 'object' || payload.errors) text = null;
      } else text = null;
      replies.push({ operation: operation.operationName, variables: operation.variables, status: response.status,
        text });
    } catch { replies.push({ operation: operation.operationName, variables: operation.variables, status: null, text: null }); }
    const remaining = Math.min(1000 - (Date.now() - started), deadline === null ? 1000 : deadline - Date.now());
    if (remaining > 0) await new Promise(resolve => setTimeout(resolve, remaining));
  }
  return JSON.stringify({ product_id: product.sku, image_url: typeof product.image === 'string' ? product.image : null,
    viewer_context: 'SELLER', currency: 'CAD', market: 'CA', replies, fetched_at: new Date().toISOString() });
}
