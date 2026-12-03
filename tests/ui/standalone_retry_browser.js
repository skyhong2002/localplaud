// Run from the isolated browser fixture. All requests use the current origin.
const text = selector => document.querySelector(selector)?.textContent.trim();
const transcript = () => text('#transcript .seg-text');
const result = () => text('[data-retry-announcement]');
const values = (selector, read) => [...document.querySelectorAll(selector)].map(read);
const conditions = () => ({
  transcript: transcript(),
  retry: result(),
  documentTimeOrigin: performance.timeOrigin,
  focus: document.activeElement?.id || document.activeElement?.tagName,
  search: location.search,
  viewport: innerWidth,
  scrollWidth: document.documentElement.scrollWidth,
  badges: values('#transcript .seg[data-spk]', seg => seg.dataset.spk),
  legend: values('#legend:not([hidden]) .swatch', swatch => swatch.dataset.spk),
  nameRows: values('[data-speaker-row]', row => row.dataset.speakerRow),
  speakerMenu: !!document.querySelector('#menu-name-speakers:not([hidden])'),
  canEdit: !!document.querySelector('#transcript .editbtn'),
});

let initial = null;
let focusBefore = null;
let mountedPlayer = null;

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
  if (initial.badges.length || initial.legend.length) throw Error(JSON.stringify(initial));
  mountedPlayer = document.getElementById('player');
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
  await until(() => result()?.includes('Transcription completed') && transcript() === expected, 15000);
  const current = conditions();
  const checks = {
    sameDocument: current.documentTimeOrigin === initial.documentTimeOrigin,
    sameView: current.search === initial.search,
    completedB: /Transcription completed.*synthetic-b/s.test(current.retry),
    expectedTranscript: current.transcript === expected,
    retainedFocus: !!focusBefore && current.focus === focusBefore,
    fitsViewport: current.scrollWidth === current.viewport,
    samePlayer: mountedPlayer && mountedPlayer === document.getElementById('player'),
    sameEditAccess: current.canEdit === initial.canEdit,
    speakerControls: raw
      ? current.badges.length === 1 && current.legend.join() === current.badges.join()
        && current.nameRows.join() === current.badges.join() && current.speakerMenu
        && window.localplaudWorkspaceState?.speakers.has(current.badges[0])
      : current.legend.join() === initial.legend.join() && current.badges.length === 0,
  };
  return {passed: Object.values(checks).every(Boolean), checks, initial, current};
}

export async function speakerControlsWork() {
  const summary = document.querySelector('#legend .speaker-pill > summary');
  const input = summary.parentElement.querySelector('.spk-name');
  summary.click();
  const openedEditor = await until(() => document.activeElement === input);
  input.value = 'Unsaved speaker draft';
  summary.parentElement.querySelector('[data-close-popover]').click();
  const closedEditor = !summary.parentElement.open && input.value === input.defaultValue
    && document.activeElement === summary;
  const menu = document.getElementById('menu-name-speakers');
  menu.closest('details').open = true;
  menu.click();
  const dialog = document.getElementById('name-speakers-backdrop');
  const openedDialog = await until(() => dialog.open && document.activeElement.matches('[data-speaker-row] input'));
  document.getElementById('name-speakers-cancel').click();
  return {openedEditor, closedEditor, openedDialog, closedDialog: !dialog.open};
}
