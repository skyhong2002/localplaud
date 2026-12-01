// Run from the isolated browser fixture. All requests use the current origin.
const text = selector => document.querySelector(selector)?.textContent.trim();
const transcript = () => text('#transcript .seg-text');
const result = () => text('[data-retry-announcement]');
const conditions = () => ({
  transcript: transcript(),
  retry: result(),
  documentTimeOrigin: performance.timeOrigin,
  focus: document.activeElement?.id || document.activeElement?.tagName,
  search: location.search,
  viewport: innerWidth,
  scrollWidth: document.documentElement.scrollWidth,
});

let initial = null;
let focusBefore = null;

async function until(check, timeout = 10000) {
  const deadline = performance.now() + timeout;
  while (performance.now() < deadline) {
    if (check()) return true;
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  return false;
}

export async function before() {
  const query = new URLSearchParams(location.search);
  const expected = query.get('view') === 'raw' ? 'Raw fixture from synthetic-a'
    : query.get('revision') === '1' ? 'Historical fixture transcript'
    : 'Manually corrected fixture transcript';
  if (!await until(() => transcript() === expected)) throw Error(JSON.stringify(conditions()));
  initial = conditions();
  focus();
  return initial;
}

export function focus() {
  const control = document.getElementById('retry-open-corrected');
  if (!control) throw Error('Corrected transcript link is missing');
  control.focus();
  focusBefore = document.activeElement.id;
  return conditions();
}

export async function after() {
  if (!initial) throw Error('Run before() in this document before releasing B');
  const raw = new URLSearchParams(initial.search).get('view') === 'raw';
  const expected = raw ? 'Raw fixture from synthetic-b' : initial.transcript;
  await until(() => result()?.includes('Transcription completed') && transcript() === expected);
  const current = conditions();
  const checks = {
    sameDocument: current.documentTimeOrigin === initial.documentTimeOrigin,
    sameView: current.search === initial.search,
    completedB: /Transcription completed.*synthetic-b/s.test(current.retry),
    expectedTranscript: current.transcript === expected,
    retainedFocus: !!focusBefore && current.focus === focusBefore,
    fitsViewport: current.scrollWidth === current.viewport,
  };
  return {passed: Object.values(checks).every(Boolean), checks, initial, current};
}
