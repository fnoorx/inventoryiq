// Run through Orca eval on the local app. Uses a synthetic video stream, never
// the computer's real camera. Accepted records are explicitly marked TEST.
// Launch in the foreground scanner tab. Poll globalThis.phoneLabSmokeResult;
// keep the eval call synchronous because embedded hosts may not await promises.
globalThis.phoneLabSmokeResult = { running: true };
(async () => {
  const assert = (value, message) => { if (!value) throw new Error(message); };
  const waitFor = async predicate => {
    const deadline = Date.now() + 15000;
    while (!predicate()) {
      if (Date.now() > deadline) throw new Error('Browser check timed out');
      await new Promise(resolve => setTimeout(resolve, 75));
    }
  };
  const count = () => Number(document.getElementById('scan-count').textContent);
  const originalMediaDevices = navigator.mediaDevices;
  assert(originalMediaDevices, 'Secure-context mediaDevices unavailable');
  const originalGetUserMedia = originalMediaDevices.getUserMedia;
  let fakeStream;
  let repaint;
  const streams = [];
  try {
    const source = new Image();
    source.src = '/sample-barcode.png'; await source.decode();
    const canvas = document.createElement('canvas');
    canvas.width = 1000; canvas.height = 650;
    const context = canvas.getContext('2d');
    context.fillStyle = 'white'; context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(source, 100, 100);
    repaint = setInterval(() => context.drawImage(source, 100, 100), 180);
    originalMediaDevices.getUserMedia = async () => {
      fakeStream = canvas.captureStream(5); streams.push(fakeStream); return fakeStream;
    };
    const accept = () => Array.from(document.getElementById('candidates').querySelectorAll('button'))
      .find(button => button.textContent === 'Save barcode only' || button.textContent.startsWith('Confirm match')).click();
    const baseline = count();
    document.getElementById('start-camera').click();
    await waitFor(() => !document.getElementById('candidate-panel').hidden);
    assert(fakeStream.getTracks().every(track => track.readyState === 'ended'), 'Camera did not stop on barcode detection');
    assert(document.getElementById('capture-panel').hidden, 'Camera capture still covers the product result');
    assert(count() === baseline, 'Detection must not accept automatically');
    await waitFor(() => !Array.from(document.getElementById('candidates').querySelectorAll('button')).find(button => button.textContent === 'Save barcode only' || button.textContent.startsWith('Confirm match'))?.disabled);
    accept();
    assert(count() === baseline + 1, 'Acceptance did not add exactly once');
    await new Promise(resolve => setTimeout(resolve, 1400));
    assert(count() === baseline + 1, 'Repeated video frames added an extra pair');
    document.getElementById('next-pair').click();
    await waitFor(() => !document.getElementById('candidate-panel').hidden);
    await waitFor(() => !Array.from(document.getElementById('candidates').querySelectorAll('button')).find(button => button.textContent === 'Save barcode only' || button.textContent.startsWith('Confirm match'))?.disabled);
    accept();
    assert(count() === baseline + 2, 'Deliberate second identical pair was blocked');
    window.dispatchEvent(new Event('pagehide'));
    assert(fakeStream.getTracks().every(track => track.readyState === 'ended'), 'Camera tracks survived pagehide');
    assert(document.getElementById('camera-state').textContent === 'Camera off', 'Camera UI did not stop');
    assert(document.documentElement.scrollWidth <= innerWidth, 'Phone layout overflows');
    const saved = JSON.parse(localStorage.getItem('inventoryiq-phone-prototype-v1'));
    assert(saved.scans.length === count(), 'Accepted history was not saved');
    return { passed: true, syntheticVideo: true, duplicateFrameGuard: true, repeatPair: true, stopOnExit: true, persistedCount: count(), width: innerWidth };
  } finally {
    clearInterval(repaint);
    window.dispatchEvent(new Event('pagehide'));
    streams.forEach(stream => stream.getTracks().forEach(track => track.stop()));
    originalMediaDevices.getUserMedia = originalGetUserMedia;
  }
})().then(result => { globalThis.phoneLabSmokeResult = result; }).catch(error => {
  globalThis.phoneLabSmokeResult = { passed: false, error: error.message };
});
'Synthetic camera check started; inspect globalThis.phoneLabSmokeResult.';
