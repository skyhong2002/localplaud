/* localplaud recording workspace: player, synchronized transcript, inline
 * correction, speakers, mind map, and phone sheets.
 *
 * Loaded as a classic script at the end of detail.html, so it re-runs on every
 * full load and every HTMX #app-view swap. Each run binds to the current DOM and
 * tears itself down when #app-view is cleaned up or the next run starts.
 * User-visible strings go through window.localplaudT (see i18n.py).
 */
(() => {
  'use strict';
  const configElement = document.getElementById('ws-config');
  if (!configElement) return;
  const cfg = JSON.parse(configElement.textContent || '{}');
  const tr = window.localplaudT || window.lp?.t || (message => message);
  const SINGLE_KEYS = 'localplaud:single-key-shortcuts';
  const singleKeysOff = () => { try { return localStorage.getItem(SINGLE_KEYS) === 'off'; } catch (_error) { return false; } };
  const setSingleKeysOff = value => { try { if (value) localStorage.setItem(SINGLE_KEYS, 'off'); else localStorage.removeItem(SINGLE_KEYS); } catch (_error) { /* private mode */ } };
  const controller = new AbortController();
  const { signal } = controller;
  window.localplaudWorkspaceTeardown?.();
  window.localplaudWorkspaceTeardown = () => controller.abort();
  const appView = document.getElementById('app-view');
  appView?.addEventListener('htmx:beforeCleanupElement', event => { if (event.target === appView) controller.abort(); }, { signal });

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const on = (target, type, handler, options = {}) => target?.addEventListener(type, handler, { signal, ...options });
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const phone = window.matchMedia('(max-width: 820px)');
  const scrollBehavior = () => (reduceMotion.matches ? 'auto' : 'smooth');
  const stamp = seconds => {
    const total = Math.max(0, Math.floor(seconds || 0)), h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`;
  };
  const isTyping = target => target?.closest?.('input,textarea,select,[contenteditable="true"],[contenteditable=""]');
  // Keep Tab inside a modal surface (plus any extra regions that stay usable,
  // such as the player under the Ask sheet).
  const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]):not([type="hidden"]),select:not([disabled]),textarea:not([disabled]),summary,[tabindex]:not([tabindex="-1"]),[contenteditable="true"]';
  const trapTab = (event, regions) => {
    if (event.key !== 'Tab') return;
    const items = regions.filter(Boolean).flatMap(region => [...region.querySelectorAll(FOCUSABLE)])
      .filter(item => !item.closest('[hidden],[inert]') && item.getClientRects().length && getComputedStyle(item).visibility !== 'hidden');
    if (!items.length) return;
    const index = items.indexOf(document.activeElement);
    if (index === -1) { event.preventDefault(); items[event.shiftKey ? items.length - 1 : 0].focus(); return; }
    if (event.shiftKey && index === 0) { event.preventDefault(); items[items.length - 1].focus(); }
    else if (!event.shiftKey && index === items.length - 1) { event.preventDefault(); items[0].focus(); }
  };
  // Back closes what is open. A panel over the page (the find-source list,
  // the speaker sheet, the phone note picker) takes one history entry at the
  // same URL, so Back closes it and the page under it stays as it was.
  // Closed any other way, it drops that entry first and only then carries on,
  // so a tab switch it leads to is not undone by the pending Back.
  let overlay = null, afterOverlayBack = null;
  const workspaceShell = document.querySelector('.recording-shell');
  function pushOverlay(name, close) {
    const id = workspaceShell?.dataset.tabWorkspace;
    if (!id || overlay) return;
    history.replaceState({ ...history.state, localplaudTabWorkspace: id }, '');
    history.pushState({ ...history.state, localplaudTabWorkspace: id, localplaudOverlay: name }, '');
    overlay = { name, close };
  }
  function dropOverlay(name, then) {
    if (overlay?.name !== name) { then?.(); return; }
    overlay = null;
    if (signal.aborted || history.state?.localplaudOverlay !== name) { then?.(); return; }
    let done = false;
    const run = () => { if (done) return; done = true; afterOverlayBack = null; then?.(); };
    afterOverlayBack = run;
    history.back();
    setTimeout(run, 600);
  }
  on(workspaceShell, 'lp:recording-tab-history', () => {
    if (afterOverlayBack) { setTimeout(afterOverlayBack, 0); return; }
    if (overlay && history.state?.localplaudOverlay !== overlay.name) {
      const { close } = overlay;
      overlay = null;
      close();
    }
  });
  const speakerVars = ['--sp0', '--sp1', '--sp2', '--sp3', '--sp4', '--sp5', '--sp6', '--sp7'];
  const colorFor = key => (key && window.spkColor ? `var(${speakerVars[window.spkColor(key)]})` : '');

  // Shared live state for the workspace controls and transcript replacement.
  const state = window.localplaudWorkspaceState = {
    revision: Number(cfg.revision || 0),
    view: cfg.view || 'corrected',
    speakers: new Map((cfg.speakers || []).map(item => [item.key, item.name || ''])),
  };
  let legendEditBase = {revision: state.revision, rawVersion: cfg.editRawVersion || ''};
  on(document, 'localplaud:raw-speakers', ({detail}) => {
    legendEditBase = state.transcriptEditBase();
    cfg.fallback_names = detail.fallback_names;
    state.speakers = new Map(detail.speakers.map(key => [key, detail.names[key] || '']));
    $$('#name-speakers-backdrop .swatch[data-spk]').forEach(swatch => {
      swatch.style.background = colorFor(swatch.dataset.spk);
    });
  });
  const anonymousSpeakerLabel = key => {
    const label = cfg.fallback_names?.[key] || key;
    const numbered = /^Speaker (\d+)$/.exec(label || '');
    return numbered ? tr('Speaker {number}').replace('{number}', numbered[1]) : label;
  };
  const speakerLabel = key => state.speakers.get(key) || anonymousSpeakerLabel(key);
  // Sprite icons (<svg class="i"><use href="#i-NAME">) with a legacy mask fallback.
  function setIcon(node, name) {
    if (!node) return;
    const use = node.querySelector?.('use');
    if (use) use.setAttribute('href', `#i-${name}`);
    else node.style?.setProperty('--nav-icon', `url('/static/lucide/${name}.svg')`);
  }
  // Chapter outline state (filled from /api/files/{id}/outline when present).
  const outline = { chapters: [] };
  const outlineSection = $('[data-outline]');
  const chapterNow = document.createElement('span');
  chapterNow.className = 'ws-chapter-now';
  chapterNow.setAttribute('aria-live', 'off');
  document.getElementById('player-clock')?.before(chapterNow);

  // ---------------------------------------------------------------- toast
  // Earlier confirmations must not cover a sheet or editor opened afterwards.
  function clearToasts() {
    $$('#toast-region .toast:not(.toast-error)').forEach(item => item.remove());
    document.getElementById('ws-toast')?.classList.remove('show');
    hideNotice({ keepErrors: true });
  }
  // --------------------------------------------------- where-you-are row
  // One row at the top of the player says where the reader is and offers the
  // next step. What just happened (saved, undone, renamed, copied) is said
  // there too, instead of a toast floating over the text.
  let noticeTimer = 0;
  function syncFocusRow() {
    const row = document.getElementById('ws-focus');
    if (!row) return;
    const transcriptOn = !document.getElementById('recording-panel-transcript')?.hidden;
    const notesOn = !document.getElementById('recording-panel-notes')?.hidden;
    const view = transcriptOn ? 'transcript' : notesOn ? 'notes' : 'other';
    if (row.dataset.view !== view) row.dataset.view = view;
    const stale = row.querySelector('.ws-focus-stale');
    if (stale) stale.classList.toggle('is-elsewhere', document.querySelector('#recording-panel-notes .note-panel:not([hidden])')?.dataset.notePanel !== stale.dataset.notePanel);
    const visible = [...row.children].some(item => !item.hidden && !item.classList.contains('is-elsewhere') && (item.dataset.focusFor === 'any' || item.dataset.focusFor === row.dataset.view));
    if (row.hidden === visible) row.hidden = !visible;
  }
  function hideNotice({ keepErrors = false } = {}) {
    const notice = document.querySelector('#ws-focus .ws-focus-notice');
    if (!notice || notice.hidden || (keepErrors && notice.classList.contains('is-error'))) return;
    clearTimeout(noticeTimer);
    notice.hidden = true;
    syncFocusRow();
  }
  // `short` is what a phone shows on its one line; the full message is still
  // announced and kept as the notice's title.
  function showNotice(message, { error = false, action = null, short = '' } = {}) {
    const notice = document.querySelector('#ws-focus .ws-focus-notice');
    if (!notice) return false;
    clearTimeout(noticeTimer);
    notice.classList.toggle('is-error', error);
    const brief = short && window.matchMedia('(max-width: 820px)').matches;
    notice.querySelector('.ws-focus-notice-text').textContent = brief ? short : message;
    notice.title = brief ? message : '';
    notice.querySelector('.ws-focus-notice-icon use')?.setAttribute('href', error ? '#i-alert-circle' : '#i-circle-check');
    const button = notice.querySelector('[data-focus-notice-action]');
    button.hidden = !action;
    button.textContent = action?.label || '';
    button.onclick = action ? () => { hideNotice(); action.onClick?.(); } : null;
    notice.hidden = false;
    syncFocusRow();
    announceStatus(message);
    // It stays while the pointer or focus is on it (time to reach Undo).
    const wait = error ? 9000 : action ? 8000 : 4500;
    const schedule = () => { clearTimeout(noticeTimer); noticeTimer = setTimeout(() => hideNotice(), wait); };
    notice.onpointerenter = notice.onfocusin = () => clearTimeout(noticeTimer);
    notice.onpointerleave = notice.onfocusout = event => { if (!notice.contains(event.relatedTarget)) schedule(); };
    if (!notice.contains(document.activeElement)) schedule();
    return true;
  }
  function toast(message, { error = false, action = null, short = '' } = {}) {
    if (!String(message).includes('\n') && showNotice(message, { error, action, short })) return;
    // Prefer the shared design-system toast (CONVENTIONS: lp.toast) when present.
    if (typeof window.lp?.toast === 'function') { window.lp.toast(message, { type: error ? 'error' : 'success', action, ...(action ? { timeout: 7000 } : {}) }); return; }
    let host = document.getElementById('ws-toast');
    if (!host) {
      host = document.createElement('div');
      host.id = 'ws-toast'; host.className = 'ws-toast';
      host.setAttribute('role', 'status'); host.setAttribute('aria-live', 'polite');
      document.body.append(host);
    }
    host.textContent = message;
    host.classList.toggle('error', error);
    host.classList.add('show');
    clearTimeout(host.hideTimer);
    host.hideTimer = setTimeout(() => host.classList.remove('show'), error ? 5200 : 2600);
  }

  // ------------------------------------------------------- transcript index
  const transcript = document.getElementById('transcript');
  const transcriptPanel = document.getElementById('recording-panel-transcript');
  const editBaseMarker = () => transcript && $('[data-transcript-edit-base]', transcript);
  state.transcriptEditBase = () => {
    const marker = editBaseMarker();
    return marker && {
      revision: Number(marker.dataset.transcriptEditBase),
      rawVersion: marker.dataset.editRawVersion,
    };
  };
  function segmentEditBase(form) {
    return {
      revision: Number(form.elements.base_revision.value),
      rawVersion: form.elements.base_raw_version?.value || '',
    };
  }
  const sameEditBase = (left, right) => left?.revision === right.revision
    && left.rawVersion === right.rawVersion;
  const index = { dirty: true, segments: [], starts: [] };
  const segmentsInOrder = () => {
    if (index.dirty) {
      index.segments = transcript ? $$('.seg[data-start]', transcript) : [];
      index.starts = index.segments.map(seg => parseFloat(seg.dataset.start) || 0);
      index.dirty = false;
    }
    return index.segments;
  };
  if (transcript) {
    const observer = new MutationObserver(() => { index.dirty = true; });
    observer.observe(transcript, { childList: true });
    signal.addEventListener('abort', () => observer.disconnect(), { once: true });
  }
  const colorize = root => {
    const segs = root.matches?.('.seg[data-spk]') ? [root] : [];
    segs.push(...$$('.seg[data-spk]', root));
    segs.forEach(seg => seg.style.setProperty('--c', colorFor(seg.dataset.spk)));
  };

  // Load further transcript pages until `seconds` is covered (deep links,
  // seeking, and following playback beyond the lazily loaded window).
  let loading = null;
  async function ensureLoaded(seconds, segmentIndex = null) {
    if (!transcript) return;
    if (loading) return loading;
    loading = (async () => {
      for (let guard = 0; guard < 80 && !signal.aborted; guard += 1) {
        const segs = segmentsInOrder();
        const last = segs.at(-1);
        if (last && (segmentIndex !== null
          ? Number(last.dataset.idx) >= segmentIndex
          : (parseFloat(last.dataset.end) || parseFloat(last.dataset.start) || 0) >= seconds)) return;
        const loader = $('.transcript-page-loader', transcript);
        if (!loader || loader.classList.contains('htmx-request') || !loader.getAttribute('hx-get')) return;
        const url = new URL(loader.getAttribute('hx-get'), location.href);
        url.searchParams.set('limit', '200');
        const placeholder = loader.cloneNode(true);
        ['hx-get', 'hx-trigger', 'hx-target', 'hx-swap'].forEach(name => placeholder.removeAttribute(name));
        loader.before(placeholder);
        window.htmx?.remove(loader);
        try {
          const response = await fetch(url, { signal, credentials: 'same-origin', headers: { 'HX-Request': 'true' } });
          if (!response.ok) throw new Error(String(response.status));
          const template = document.createElement('template');
          template.innerHTML = await response.text();
          if (!placeholder.isConnected) return;
          const nextLoader = template.content.querySelector('.transcript-page-loader');
          nextLoader?.remove();
          const inserted = [...template.content.children];
          placeholder.before(template.content);
          inserted.forEach(node => { window.htmx?.process(node); colorize(node); });
          index.dirty = true;
          if (nextLoader) { placeholder.replaceWith(nextLoader); window.htmx?.process(nextLoader); } else placeholder.remove();
        } catch (error) {
          if (placeholder.isConnected) {
            placeholder.setAttribute('hx-get', url.pathname + url.search.replace(/([?&])limit=200/, '$1limit=120'));
            placeholder.setAttribute('hx-trigger', 'intersect once threshold:0.1');
            placeholder.setAttribute('hx-target', 'this');
            placeholder.setAttribute('hx-swap', 'outerHTML');
            window.htmx?.process(placeholder);
          }
          return;
        }
      }
    })().finally(() => { loading = null; });
    return loading;
  }

  // After an edit, later lazily loaded pages must come from the new revision.
  function repinLoader(revision) {
    const loader = transcript && $('.transcript-page-loader', transcript);
    if (!loader || loader.classList.contains('htmx-request') || !loader.getAttribute('hx-get')) return;
    const url = new URL(loader.getAttribute('hx-get'), location.href);
    ['page_transcript_id', 'page_transcript_token', 'revision'].forEach(name => url.searchParams.delete(name));
    url.searchParams.set('view', 'corrected');
    url.searchParams.set('page_revision', String(revision));
    const fresh = loader.cloneNode(true);
    fresh.setAttribute('hx-get', url.pathname + url.search);
    loader.before(fresh);
    window.htmx?.remove(loader);
    window.htmx?.process(fresh);
  }

  function setRevision(revision, previousBase) {
    state.revision = Number(revision);
    if (sameEditBase(state.transcriptEditBase(), previousBase)) {
      const marker = editBaseMarker();
      marker.dataset.transcriptEditBase = String(revision);
      marker.dataset.editRawVersion = '';
    }
    if (sameEditBase(legendEditBase, previousBase)) {
      legendEditBase = {revision: state.revision, rawVersion: ''};
    }
    for (const form of $$('.segedit')) {
      if (sameEditBase(segmentEditBase(form), previousBase)) {
        form.elements.base_revision.value = String(revision);
        form.elements.base_raw_version?.remove();
      }
    }
    if (state.view !== 'corrected') {
      state.view = 'corrected';
      $$('.segedit input[name="view"]').forEach(input => { input.value = 'corrected'; });
      const url = new URL(location.href);
      url.searchParams.set('view', 'corrected');
      history.replaceState(history.state, '', url);
    }
    repinLoader(revision);
  }

  // ---------------------------------------------------------------- player
  // Shared app-wide player (app.js): reuses the live element when this recording is
  // already playing from another page, so playback continues across navigation.
  const pagePlayer = document.getElementById('player');
  const player = window.lp?.player?.attach
    ? window.lp.player.attach(pagePlayer, { fileId: cfg.fileId, title: cfg.title, href: `/file/${encodeURIComponent(cfg.fileId)}?tab=transcript` })
    : pagePlayer;
  // Sheets that sit above the player use its real height (it grows with text size).
  const playerBar = document.getElementById('persistent-player');
  const recordingRoot = document.querySelector('.recording-shell');
  if (playerBar && recordingRoot && 'ResizeObserver' in window) {
    const measure = new ResizeObserver(() => {
      const height = playerBar.getClientRects().length ? Math.ceil(playerBar.getBoundingClientRect().height) : 0;
      recordingRoot.style.setProperty('--ws-player-live', `${height}px`);
    });
    measure.observe(playerBar);
    signal.addEventListener('abort', () => measure.disconnect(), { once: true });
  }
  const followPill = document.getElementById('ws-follow');
  let following = true, activeSegment = null, activeWord = null, lastProgrammaticScroll = 0;

  const transcriptVisible = () => transcriptPanel && !transcriptPanel.hidden;
  function updateFollowPill() {
    if (!followPill) return;
    // Only while the playing paragraph is out of view: next to it, the pill
    // would just cover the text being read or corrected.
    const box = activeSegment?.getBoundingClientRect();
    const offscreen = !box || box.bottom < 120 || box.top > (window.visualViewport?.height || window.innerHeight) - 80;
    const show = !following && transcriptVisible() && player && !player.paused && offscreen;
    followPill.hidden = !show;
  }
  // Plaud parity: the active paragraph is brought to the top of the reading
  // area (just under the sticky tabs/toolbar, via CSS scroll-margin-top).
  function scrollToSegment(seg, force = false) {
    if (!seg || !transcriptVisible()) return;
    const margin = parseFloat(getComputedStyle(seg).scrollMarginTop) || 0;
    const top = seg.getBoundingClientRect().top;
    if (!force && Math.abs(top - margin) < 24) return;
    lastProgrammaticScroll = Date.now();
    // Far jumps (a citation, a search hit) land at once: a long glide through
    // an hour of transcript reads as the page sliding away.
    const far = Math.abs(top) > 2 * (window.visualViewport?.height || window.innerHeight);
    seg.scrollIntoView({ block: 'start', behavior: far ? 'auto' : scrollBehavior() });
  }
  function updateActive(seconds) {
    const segs = segmentsInOrder();
    let low = 0, high = segs.length - 1, found = -1;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (index.starts[mid] <= seconds) { found = mid; low = mid + 1; } else high = mid - 1;
    }
    let seg = found >= 0 ? segs[found] : null;
    if (seg) {
      const end = parseFloat(seg.dataset.end) || 0;
      if (end && seconds > end + 1.5) seg = null;
    }
    if (seg !== activeSegment) {
      activeSegment?.classList.remove('active');
      activeSegment?.removeAttribute('aria-current');
      seg?.classList.add('active');
      seg?.setAttribute('aria-current', 'time');
      activeSegment = seg;
      if (seg && following && player && !player.paused) scrollToSegment(seg);
    }
    let word = null;
    if (seg) {
      for (const span of seg.querySelectorAll('.w')) {
        if (parseFloat(span.dataset.s) <= seconds) word = span; else break;
      }
      if (word && seconds > parseFloat(word.dataset.e) + 0.6) word = null;
    }
    if (word !== activeWord) {
      activeWord?.classList.remove('on');
      word?.classList.add('on');
      activeWord = word;
    }
    const last = segs.at(-1);
    if (!seg && last && seconds > (parseFloat(last.dataset.end) || 0) && player && !player.paused && following) {
      ensureLoaded(seconds + 30).then(() => { if (!signal.aborted) updateActive(player.currentTime); });
    }
    updateFollowPill();
  }
  on(transcript, 'htmx:afterSwap', event => {
    if (event.target.hasAttribute('data-local-raw-version') && player?.paused) {
      index.dirty = true;
      updateActive(player.currentTime);
    }
  });

  // --- deep-link helpers (exercised in Node by tests/test_playback_deeplink.py)
  // ?t= accepts only finite, non-negative seconds; anything else is ignored.
  function deepLinkSeconds(search) {
    const raw = new URLSearchParams(search).get('t');
    if (raw === null) return null;
    const s = parseFloat(raw);
    return Number.isFinite(s) && s >= 0 ? s : null;
  }
  function playbackRestoreSeconds(search, stored, reusingLivePlayer) {
    const linked = deepLinkSeconds(search);
    if (linked !== null) return linked;
    // The parked element kept playing while this workspace's storage listener
    // was torn down. Its current position is newer than sessionStorage.
    if (reusingLivePlayer) return null;
    const seconds = parseInt(stored || '', 10);
    return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
  }
  // Cached media may already have metadata (seek now); cold media must load
  // first, otherwise the browser resets currentTime when metadata arrives.
  function seekWhenReady(media, seconds, abortSignal, after) {
    const apply = () => { media.currentTime = seconds; after?.(); };
    if (media.readyState >= 1) apply();
    else { media.addEventListener('loadedmetadata', apply, { once: true, signal: abortSignal }); media.load(); }
  }
  // --- end deep-link helpers

  function seekTo(seconds, { play = false, follow = true } = {}) {
    if (!player || !Number.isFinite(seconds)) return;
    const target = Math.max(0, Math.min(Number.isFinite(player.duration) ? player.duration : Infinity, seconds));
    seekWhenReady(player, target, signal, () => { if (play) player.play().catch(() => {}); });
    if (follow) {
      following = true;
      ensureLoaded(seconds).then(() => {
        if (signal.aborted) return;
        updateActive(seconds);
        scrollToSegment(activeSegment, false);
      });
    }
  }

  const decisionReturn = $('[data-decision-return]');
  const linked = deepLinkSeconds(location.search);
  function revealPosition(seconds) {
    // Overlapping speakers can share timestamps. Resolve the verified index
    // once for the citation while normal playback continues to follow time.
    const rawIndex = decisionReturn?.dataset.decisionSegment;
    const segmentIndex = rawIndex === undefined ? null : Number(rawIndex);
    const reveal = () => ensureLoaded(seconds, segmentIndex).then(() => {
      if (signal.aborted) return;
      updateActive(seconds);
      const target = segmentIndex === null ? activeSegment
        : segmentsInOrder().find(seg => Number(seg.dataset.idx) === segmentIndex);
      if (linked !== null) scrollToSegment(target, true);
      if (decisionReturn && target) {
        target.classList.add('ws-source-target');
        target.tabIndex = -1;
        target.focus({ preventScroll: true });
      } else if (decisionReturn) {
        toast(tr('Could not open the source. Try again.'), { error: true });
      }
    });
    if (transcript && !$('.seg', transcript)) on(transcript, 'htmx:afterSwap', reveal, { once: true });
    else reveal();
  }

  function consumeDecisionPlay() {
    if (!decisionReturn || linked === null) return false;
    try {
      const key = 'localplaud:decision-play';
      const click = JSON.parse(sessionStorage.getItem(key));
      sessionStorage.removeItem(key);
      return click?.path === decisionReturn.dataset.decisionPath && Date.now() - click.at < 30000;
    } catch (_error) { return false; }
  }

  const playDecision = consumeDecisionPlay();
  if (!player && decisionReturn && linked !== null) revealPosition(linked);

  let collapseInlinePlayer;
  if (player) {
    const toggle = document.getElementById('player-toggle');
    const toggleIcon = document.getElementById('player-toggle-icon');
    const progress = document.getElementById('player-progress');
    const clock = document.getElementById('player-clock');
    const current = document.getElementById('player-current');
    const speed = document.getElementById('player-speed');
    const canvas = document.getElementById('waveform');
    const context = canvas?.getContext('2d');
    const knownDuration = Number(cfg.durationSeconds || 0);
    let peaks = [];
    const duration = () => (Number.isFinite(player.duration) && player.duration > 0 ? player.duration : knownDuration);
    const colors = () => {
      const style = getComputedStyle(canvas);
      return { played: style.getPropertyValue('--ws-wave-played').trim() || '#111', rest: style.getPropertyValue('--ws-wave').trim() || '#cbd5e1' };
    };
    const draw = () => {
      if (!canvas || !context) return;
      const ratio = window.devicePixelRatio || 1, width = Math.max(1, canvas.clientWidth), height = Math.max(1, canvas.clientHeight);
      canvas.width = width * ratio; canvas.height = height * ratio;
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      context.clearRect(0, 0, width, height);
      const played = duration() ? player.currentTime / duration() : 0;
      const { played: playedColor, rest } = colors();
      const bars = peaks.length ? peaks : Array(Math.max(24, Math.floor(width / 4))).fill(0.12);
      const step = width / bars.length, barWidth = Math.max(1, step * 0.6);
      bars.forEach((peak, i) => {
        const x = i * step, h = Math.max(2, Math.min(1, peak) * (height - 2));
        context.fillStyle = (x + barWidth / 2) / width <= played ? playedColor : rest;
        context.fillRect(x, (height - h) / 2, barWidth, h);
      });
    };
    const sync = () => {
      const t = player.currentTime, d = duration();
      if (progress && !progress.matches(':active')) progress.value = d ? String(Math.round((t / d) * 1000)) : '0';
      progress?.setAttribute('aria-valuetext', `${stamp(t)} / ${stamp(d)}`);
      if (clock) clock.textContent = `${stamp(t)} / ${stamp(d)}`;
      if (current) current.textContent = stamp(t);
      setIcon(toggleIcon, player.paused ? 'play' : 'pause');
      toggle?.setAttribute('aria-label', player.paused ? tr('Play') : tr('Pause'));
      document.getElementById('persistent-player')?.classList.toggle('playing', !player.paused);
      updateActive(t);
      draw();
      updateChrome(t);
    };
    const togglePlay = () => (player.paused ? player.play().catch(() => {}) : player.pause());
    const skip = delta => seekTo(player.currentTime + delta, { follow: following });
    on(toggle, 'click', togglePlay);
    on(document.getElementById('player-back'), 'click', () => skip(-15));
    on(document.getElementById('player-forward'), 'click', () => skip(15));
    // Speed: Plaud-style popover (bottom sheet on phones) with checked rate.
    const speedMenu = document.getElementById('player-speed-menu');
    const rates = speedMenu ? $$('[data-rate]', speedMenu).map(item => item.dataset.rate) : ['1'];
    const setRate = (rate, { remember = true } = {}) => {
      if (!rates.includes(String(rate))) return;
      player.playbackRate = Number(rate);
      speed.dataset.rate = String(rate);
      speed.textContent = String(rate) + "×";
      $$('[data-rate]', speedMenu).forEach(item => item.setAttribute('aria-checked', String(item.dataset.rate === String(rate))));
      if (remember) { try { localStorage.setItem('localplaud:playback-rate', String(rate)); } catch (_error) { /* storage unavailable */ } }
    };
    const setSpeedMenu = open => {
      speedMenu.hidden = !open;
      speed.setAttribute('aria-expanded', String(open));
      if (open) requestAnimationFrame(() => ($('[aria-checked="true"]', speedMenu) || $('[data-rate]', speedMenu))?.focus());
    };
    on(speed, 'click', event => { event.stopPropagation(); setSpeedMenu(speedMenu.hidden); });
    on(speedMenu, 'click', event => {
      const item = event.target.closest('[data-rate]');
      if (!item) return;
      setRate(item.dataset.rate);
      setSpeedMenu(false);
      speed.focus();
    });
    on(speedMenu, 'keydown', event => {
      const items = $$('[data-rate]', speedMenu), index = items.indexOf(document.activeElement);
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') { event.preventDefault(); items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length].focus(); }
      else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); setSpeedMenu(false); speed.focus(); }
      else if (event.key === 'Tab') setSpeedMenu(false);
    });
    on(document, 'click', event => { if (!speedMenu.hidden && !event.target.closest('.ws-speed')) setSpeedMenu(false); });
    const dock = document.getElementById('persistent-player');
    const controls = dock?.querySelector('.ws-player-row');
    const inlineHost = document.getElementById('ws-inline-player');
    const inlineToggle = $('[data-inline-player-toggle]');
    if (controls && inlineHost && inlineToggle) {
      const setInline = open => {
        const focused = controls.contains(document.activeElement);
        setSpeedMenu(false);
        (open ? inlineHost : dock).append(controls);
        inlineHost.hidden = !open;
        dock.hidden = open;
        inlineToggle.setAttribute('aria-expanded', String(open));
        inlineToggle.setAttribute('aria-label', tr(open ? 'Collapse playback controls' : 'Expand playback controls'));
        if (focused && !signal.aborted) (phone.matches ? inlineToggle : toggle)?.focus({ preventScroll: true });
      };
      collapseInlinePlayer = () => { if (!inlineHost.hidden) setInline(false); };
      on(inlineToggle, 'click', () => { if (phone.matches) setInline(inlineHost.hidden); });
      on(inlineHost, 'keydown', event => {
        if (event.key !== 'Escape' || event.defaultPrevented) return;
        event.preventDefault();
        inlineToggle.focus();
        collapseInlinePlayer();
      });
      on(phone, 'change', collapseInlinePlayer);
      on(document, 'htmx:beforeHistorySave', collapseInlinePlayer);
      signal.addEventListener('abort', collapseInlinePlayer, { once: true });
    }
    try { const stored = localStorage.getItem('localplaud:playback-rate'); if (stored) setRate(stored, { remember: false }); } catch (_error) { /* storage unavailable */ }
    on(progress, 'input', () => { const d = duration(); if (d) { player.currentTime = (Number(progress.value) / 1000) * d; sync(); } });
    on(progress, 'change', () => { following = true; scrollToSegment(activeSegment, true); });
    ['loadedmetadata', 'timeupdate', 'play', 'pause', 'ratechange', 'ended', 'seeked'].forEach(name => on(player, name, sync));
    on(player, 'play', () => { following = true; });
    if (canvas) {
      const resize = new ResizeObserver(draw);
      resize.observe(canvas);
      signal.addEventListener('abort', () => resize.disconnect(), { once: true });
    }
    let waveformTimer = null;
    signal.addEventListener('abort', () => {
      if (waveformTimer) clearTimeout(waveformTimer);
      if (window.lp?.player?.audio !== player) player.pause();
    }, { once: true });
    const loadWaveform = async () => {
      if (signal.aborted) return;
      try {
        const response = await fetch(`/audio/${encodeURIComponent(cfg.fileId)}/waveform?buckets=240`, { signal });
        if (response.status === 202) { waveformTimer = setTimeout(loadWaveform, 1200); return; }
        if (!response.ok) return;
        const data = await response.json();
        if (Array.isArray(data.peaks)) { peaks = data.peaks; draw(); }
      } catch (_error) { /* waveform is decorative; the range input still seeks */ }
    };
    // A missing or unreadable file must not leave a dead transport in the dock.
    // Keep the focus row, transcript and notes available during recovery.
    const audioError = dock?.querySelector('.ws-audio-error');
    if (audioError && controls) {
      const retryAudio = audioError.querySelector('button');
      const showAudioError = () => {
        const focused = controls.contains(document.activeElement);
        collapseInlinePlayer?.();
        controls.hidden = true;
        audioError.hidden = false;
        if (focused) retryAudio.focus();
      };
      on(player, 'error', showAudioError);
      on(player, 'loadedmetadata', () => {
        if (audioError.hidden) return;
        const focused = document.activeElement === retryAudio;
        controls.hidden = false;
        audioError.hidden = true;
        if (focused) toggle.focus();
        loadWaveform();
      });
      on(retryAudio, 'click', () => player.load());
      if (player.error) showAudioError();
    }
    if (!player.error) loadWaveform();
    sync();

    // Keyboard: Space/K play-pause, ←/→ 5 s (Shift 30 s), J/L 15 s, [ ] speed.
    // Single-character keys can be turned off (WCAG 2.1.4), from the
    // shortcut list; arrows and Ctrl/⌘ shortcuts stay.
    on(document, 'keydown', event => {
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
      if (isTyping(event.target) || document.body.classList.contains('dialog-open')) return;
      const onControl = event.target?.closest?.('button,a,summary,[role="tab"]');
      const key = event.key;
      // Space is not a character key in WCAG 2.1.4; it keeps play/pause.
      if (key.length === 1 && key !== ' ' && singleKeysOff()) return;
      if ((key === ' ' && !onControl) || key === 'k' || key === 'K') { event.preventDefault(); togglePlay(); }
      else if (key === 'ArrowLeft' || key === 'ArrowRight') {
        if (event.target?.closest?.('[role="tablist"],#player-progress')) return;
        event.preventDefault();
        skip((key === 'ArrowRight' ? 1 : -1) * (event.shiftKey ? 30 : 5));
      } else if ((key === 'a' || key === 'A') && !event.target?.closest?.('dialog, [role="dialog"], .ask-dock')) {
        // A: ask about this recording from anywhere in the workspace.
        const askBox = document.getElementById('recording-panel-ask');
        if (!askBox) return;
        event.preventDefault();
        if (askBox.hidden) {
          const visible = item => item?.getClientRects().length && getComputedStyle(item).visibility !== 'hidden';
          [...document.querySelectorAll('[data-open-ask-sheet]'), document.getElementById('open-ask-dock')].find(visible)?.click();
        }
        requestAnimationFrame(() => {
          const input = document.getElementById('ask-q');
          if (askBox.querySelector('#file-answer .ask-thread')) { const answer = document.getElementById('file-answer'); answer.tabIndex = -1; answer.focus({ preventScroll: true }); }
          else if (input && !input.disabled) input.focus();
        });
      } else if (key === 'j' || key === 'J') { event.preventDefault(); skip(-15); }
      else if (key === 'l' || key === 'L') { event.preventDefault(); skip(15); }
      else if (key === '[' || key === ']') {
        const i = Math.max(0, rates.indexOf(speed.dataset.rate || '1'));
        const next = rates[Math.max(0, Math.min(rates.length - 1, i + (key === ']' ? 1 : -1)))];
        setRate(next);
        toast(`${tr('Playback speed')}: ${next}×`);
      }
    });

    if ('mediaSession' in navigator) {
      try {
        navigator.mediaSession.metadata = new window.MediaMetadata({ title: cfg.title || 'localplaud', artist: 'localplaud', artwork: [{ src: '/static/logo.svg', type: 'image/svg+xml' }] });
        navigator.mediaSession.setActionHandler('play', () => player.play());
        navigator.mediaSession.setActionHandler('pause', () => player.pause());
        navigator.mediaSession.setActionHandler('seekbackward', () => skip(-15));
        navigator.mediaSession.setActionHandler('seekforward', () => skip(15));
        navigator.mediaSession.setActionHandler('seekto', details => seekTo(details.seekTime, { follow: following }));
      } catch (_error) { /* optional platform integration */ }
    }

    // Ordinary deep links seek without autoplay. A checked "Play from"
    // navigation also starts the player, once, after seeking.
    const positionKey = `localplaud:playback:${cfg.fileId}`;
    let stored;
    try { stored = sessionStorage.getItem(positionKey); } catch (_error) { /* storage unavailable */ }
    const restoreAt = playbackRestoreSeconds(location.search, stored, player !== pagePlayer);
    if (restoreAt !== null) {
      if (playDecision) {
        on(player, 'error', () => toast(tr('Audio unavailable'), { error: true }), { once: true });
        seekWhenReady(player, restoreAt, signal, () => {
          if (Number.isFinite(player.duration) && restoreAt >= player.duration) {
            toast(tr('Audio unavailable at this timestamp.'), { error: true });
            return;
          }
          player.play().catch(error => {
            if (signal.aborted || error.name === 'AbortError') return;
            const blocked = error.name === 'NotAllowedError';
            toast(blocked ? tr('Press Play to hear this excerpt.') : tr('Audio unavailable'), { error: !blocked });
            if (blocked) toggle?.focus({ preventScroll: true });
          });
        });
      } else seekTo(restoreAt, { follow: false });
      revealPosition(restoreAt);
    }
    let lastStored = -1;
    on(player, 'timeupdate', () => {
      const second = Math.floor(player.currentTime);
      if (second === lastStored) return;
      lastStored = second;
      try { if (second > 0) sessionStorage.setItem(positionKey, String(second)); else sessionStorage.removeItem(positionKey); } catch (_error) { /* storage unavailable */ }
    });
  }

  // Following pauses when the reader scrolls on their own; the pill returns.
  // Manual scrolling pauses following; it resumes after 5 s without scrolling
  // (or immediately through the "Back to current" pill).
  let resumeTimer = null;
  const stopFollowing = event => {
    if (!player || player.paused || Date.now() - lastProgrammaticScroll < 120) return;
    if (event.type === 'keydown' && !['PageUp', 'PageDown', 'Home', 'End', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
    if (event.type === 'keydown' && isTyping(event.target)) return;
    if (!transcriptVisible() || event.target?.closest?.('.ws-speaker-sheet,.import-backdrop,.ask-dock,.mindmap-viewport')) return;
    following = false;
    updateFollowPill();
    clearTimeout(resumeTimer);
    resumeTimer = setTimeout(() => {
      if (signal.aborted || following || !player || player.paused || $('.seg.editing')) return;
      following = true;
      updateFollowPill();
      scrollToSegment(activeSegment, true);
    }, 5000);
  };
  signal.addEventListener('abort', () => clearTimeout(resumeTimer), { once: true });
  ['wheel', 'touchmove'].forEach(type => on(window, type, stopFollowing, { passive: true }));
  on(window, 'keydown', stopFollowing);
  on(followPill, 'click', () => {
    following = true;
    updateFollowPill();
    if (activeSegment) scrollToSegment(activeSegment, true);
    else if (player) seekTo(player.currentTime, { follow: true });
  });

  // In-place next steps on a working status card.
  on(document, 'click', event => {
    if (event.target.closest('[data-play-recording]')) { player?.play?.()?.catch?.(() => {}); return; }
    if (event.target.closest('[data-show-transcript]')) {
      const tab = document.getElementById('recording-tab-transcript');
      tab?.click();
      tab?.focus({ preventScroll: true });
    }
  });
  // The Ask source last played stays marked (in the list and in the answer
  // text), so coming back to the conversation shows where listening left off.
  const markPlayedSource = button => {
    const thread = button.closest('.ask-thread') || button.closest('#recording-panel-ask');
    const number = button.dataset.cite || button.dataset.citeRef;
    if (!thread || !number) return;
    thread.querySelectorAll('.is-played').forEach(item => { item.classList.remove('is-played'); item.removeAttribute('aria-current'); });
    thread.querySelectorAll('.ask-played-badge').forEach(item => item.remove());
    thread.querySelectorAll(`[data-cite="${CSS.escape(number)}"], [data-cite-ref="${CSS.escape(number)}"]`).forEach(item => {
      item.classList.add('is-played');
      item.setAttribute('aria-current', 'true');
      if (item.dataset.cite) {
        const badge = document.createElement('span');
        badge.className = 'ask-played-badge';
        badge.textContent = tr('Just played');
        item.querySelector('.ts')?.append(badge);
      }
    });
  };
  // Click a word or paragraph to seek; timestamp buttons and Ask citations
  // carry data-seek. Editing controls never seek.
  on(document, 'click', event => {
    const seekButton = event.target.closest('[data-seek]');
    if (seekButton) {
      event.preventDefault();
      if (!player) return;
      const seconds = parseFloat(seekButton.dataset.seek) || 0;
      if (seekButton.closest('#recording-panel-ask')) markPlayedSource(seekButton);
      // A played Ask citation is always shown in the transcript, with a way
      // straight back: to the conversation on phones (Ask covers the page),
      // to the note passage on wider screens where Ask stays docked.
      if (seekButton.closest('#recording-panel-ask') && transcriptPanel && (phone.matches || transcriptPanel.hidden)) {
        const key = viewKey();
        const anchor = key.startsWith('notes:') ? anchorFor(key) : null;
        const noteTarget = visibleNote()?.dataset.notePanel, noteName = currentNoteTab()?.textContent.trim() || '';
        // The note passage Ask was opened from; a later citation, played from
        // the transcript, keeps the first one.
        const notePlace = anchor ? { block: anchor.block, offset: anchor.offset, target: noteTarget, name: noteName } : (askNotePlace || askOpenedFrom);
        askNotePlace = null;
        if (phone.matches) { leavingAskForCitation = true; document.getElementById('close-ask-dock')?.click(); leavingAskForCitation = false; }
        document.getElementById('recording-tab-transcript')?.click();
        seekTo(seconds, { play: true });
        if (phone.matches) setReturnTarget({ ask: true, note: notePlace, cite: seekButton });
        // Wider screens: back to the note where it was being read (nothing
        // marked there), with focus back on this citation in the docked Ask.
        else if (anchor) setReturnTarget({ ...notePlace, quiet: true, cite: seekButton });
        // The playing paragraph and the player show it; no toast over the text.
        announceStatus(tr('Playing from {time}').replace('{time}', stamp(seconds)));
        // Focus follows the passage being played, so the keyboard continues there.
        setTimeout(() => {
          if (!activeSegment || signal.aborted) return;
          // The cited passage is marked like a found one (blue), not as playing.
          clearSourceTarget();
          activeSegment.classList.add('ws-source-target');
          activeSegment.tabIndex = -1;
          activeSegment.focus({ preventScroll: true });
        }, 350);
        // The message belongs to this transcript view; leaving it retires it.
        const recordingShell = document.querySelector('.recording-shell');
        if (recordingShell) {
          const watcher = new MutationObserver(() => {
            if (recordingShell.dataset.activePanel === 'transcript') return;
            watcher.disconnect();
            clearToasts();
          });
          watcher.observe(recordingShell, { attributes: true, attributeFilter: ['data-active-panel'] });
          setTimeout(() => watcher.disconnect(), 8000);
          signal.addEventListener('abort', () => watcher.disconnect(), { once: true });
        }
        return;
      }
      seekTo(seconds, { play: true });
      return;
    }
    const seg = event.target.closest('.seg[data-start]');
    if (!seg || event.target.closest('button,input,textarea,select,form,a') || !player) return;
    if (window.getSelection && String(window.getSelection()).length > 0) return;
    const word = event.target.closest('.w[data-s]');
    seekTo(parseFloat(word ? word.dataset.s : seg.dataset.start) || 0, { play: true });
  });

  // A speaker row wider than the screen fades at the edge it continues past,
  // so a cut-off name reads as "scroll for more".
  $$('.recording-shell .legend').forEach(row => {
    const mark = () => {
      row.classList.toggle('ws-more-right', row.scrollLeft + row.clientWidth < row.scrollWidth - 2);
      row.classList.toggle('ws-more-left', row.scrollLeft > 2);
    };
    on(row, 'scroll', mark, { passive: true });
    on(window, 'resize', mark);
    requestAnimationFrame(mark);
  });
  // ---------------------------------------------------- inline correction
  const autosize = area => { area.style.height = 'auto'; area.style.height = `${Math.min(window.innerHeight * 0.5, area.scrollHeight + 2)}px`; };
  function resetSegmentEditor(form) {
    form.reset();
    form.querySelector('.segedit-confirm')?.remove();
    syncEditorSpeaker(form);
    form.querySelector('[data-segment-status]').textContent = '';
    form.querySelector('[type="submit"]').disabled = false;
    form.hidden = true;
    form.closest('.seg')?.classList.remove('editing');
    const chip = form.closest('.seg')?.querySelector('.seg-meta .who');
    if (chip) chip.disabled = false;
    form.parentElement.querySelector('.editbtn')?.focus();
  }
  function openSegmentEditor(seg) {
    const form = seg?.querySelector('.segedit');
    if (!form) return;
    if (!form.hidden) { resetSegmentEditor(form); return; }
    $$('.seg .segedit:not([hidden])').forEach(other => { if (other !== form) resetSegmentEditor(other); });
    clearToasts();
    syncEditorSpeaker(form);
    form.hidden = false;
    seg.classList.add('editing');
    // While editing, the paragraph's speaker is the field inside the editor;
    // the header name stops being a second way to change it.
    const chip = seg.querySelector('.seg-meta .who');
    if (chip) chip.disabled = true;
    // One live region per open editor, not one per paragraph on the page.
    const status = form.querySelector('[data-segment-status]');
    status?.setAttribute('role', 'status');
    status?.setAttribute('aria-live', 'polite');
    // Playback pauses so the highlight does not run on to the next paragraph
    // while this one is being corrected; play resumes from the same spot.
    // The transcript also stops following (the follow pill resumes it).
    if (player && !player.paused) player.pause();
    following = false;
    updateFollowPill();
    const area = form.querySelector('textarea');
    autosize(area);
    area.focus({ preventScroll: true });
    area.setSelectionRange(area.value.length, area.value.length);
    // Keep the whole editor, Save and Cancel included, clear of the sticky
    // toolbar above and the player below (zoomed and short windows).
    // Save and Cancel win over the paragraph's header when both cannot fit
    // (200 % zoom): the header may slide under the toolbar, Save never hides.
    requestAnimationFrame(() => {
      const box = form.getBoundingClientRect(), head = seg.getBoundingClientRect(), area = form.querySelector('textarea').getBoundingClientRect();
      const limit = visibleBottom() - 12, top = readingTop() + 8;
      if (box.bottom > limit) scrollBy(Math.min(box.bottom - limit, Math.max(head.top - top, area.top - top)));
      else if (head.top < top) scrollBy(head.top - top);
    });
  }
  on(document, 'click', event => {
    const button = event.target.closest('.seg .editbtn');
    if (!button) return;
    event.stopPropagation();
    openSegmentEditor(button.closest('.seg'));
  });
  // Double-click (or long text selection-free double tap) also edits.
  on(document, 'dblclick', event => {
    const seg = event.target.closest('.seg[data-start]');
    if (!seg || event.target.closest('button,input,textarea,select,form')) return;
    const form = seg.querySelector('.segedit');
    if (!form || !form.hidden) return;
    window.getSelection?.()?.removeAllRanges?.();
    openSegmentEditor(seg);
  });
  on(document, 'input', event => {
    if (!event.target.matches?.('.segedit textarea')) return;
    autosize(event.target);
    // Typing again answers a pending "discard?" question with "keep editing".
    event.target.closest('.segedit')?.querySelector('.segedit-confirm')?.remove();
  });
  // Escape over an unsaved correction asks in place, inside the editor,
  // before anything is dropped. "Keep editing" is the default answer.
  function segmentEditorChanged(form) {
    const area = form.querySelector('textarea'), select = form.querySelector('select');
    return Boolean((area && area.value !== area.defaultValue) || (select && [...select.options].some(option => option.selected !== option.defaultSelected)));
  }
  function askDiscardCorrection(form) {
    let box = form.querySelector('.segedit-confirm');
    if (!box) {
      box = document.createElement('div');
      box.className = 'segedit-confirm';
      box.setAttribute('role', 'alertdialog');
      const id = `segedit-confirm-${Math.random().toString(36).slice(2, 8)}`;
      box.setAttribute('aria-labelledby', id);
      const text = document.createElement('p');
      text.id = id;
      text.textContent = tr('Discard this unsaved correction?');
      const keep = document.createElement('button');
      keep.type = 'button'; keep.className = 'btn'; keep.dataset.keepEditing = '';
      keep.textContent = tr('Keep editing');
      const drop = document.createElement('button');
      drop.type = 'button'; drop.className = 'btn sec danger-text'; drop.dataset.discardCorrection = '';
      drop.textContent = tr('Discard changes');
      const row = document.createElement('div');
      row.className = 'segedit-confirm-actions';
      row.append(keep, drop);
      box.append(text, row);
      form.querySelector('.actions')?.before(box);
    }
    box.querySelector('[data-keep-editing]').focus({ preventScroll: true });
    requestAnimationFrame(() => {
      const rect = box.getBoundingClientRect(), limit = visibleBottom() - 12;
      if (rect.bottom > limit) scrollBy(rect.bottom - limit);
    });
  }
  function keepEditingCorrection(form) {
    form.querySelector('.segedit-confirm')?.remove();
    form.querySelector('textarea')?.focus({ preventScroll: true });
  }
  on(document, 'click', event => {
    const keep = event.target.closest('.segedit-confirm [data-keep-editing]');
    const drop = event.target.closest('.segedit-confirm [data-discard-correction]');
    if (!keep && !drop) return;
    event.stopPropagation();
    const form = (keep || drop).closest('.segedit');
    if (keep) keepEditingCorrection(form);
    else resetSegmentEditor(form);
  });
  on(document, 'click', event => {
    const cancel = event.target.closest('.seg .segedit [data-cancel]');
    if (!cancel) return;
    event.stopPropagation();
    resetSegmentEditor(cancel.closest('.segedit'));
  });
  on(document, 'keydown', event => {
    const form = event.target.closest?.('.seg .segedit');
    if (!form) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      // Escape never drops a typed correction silently. With unsaved changes
      // it asks in place; Escape on that question means "keep editing".
      if (event.target.closest('.segedit-confirm')) { keepEditingCorrection(form); return; }
      if (segmentEditorChanged(form)) { askDiscardCorrection(form); return; }
      form.querySelector('[data-cancel]').click();
    }
    else if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); form.requestSubmit(); }
  });

  function applySpeaker(seg, key) {
    const meta = seg.querySelector('.seg-meta');
    let chip = meta?.querySelector('.who');
    if (key) {
      seg.dataset.spk = key;
      seg.classList.add('spk');
      seg.style.setProperty('--c', colorFor(key));
      if (!chip && meta) {
        chip = document.createElement('button');
        chip.type = 'button'; chip.className = 'who'; chip.dataset.speakerMenu = '';
        chip.setAttribute('aria-haspopup', 'dialog');
        chip.innerHTML = `<span class="dot"></span><span class="visually-hidden">${tr('Speaker')}: </span><span class="who-name"></span>`;
        meta.prepend(chip);
      }
      chip?.classList.remove('who-none');
      if (chip) { chip.title = speakerLabel(key); chip.querySelector('.who-name').textContent = speakerLabel(key); }
    } else {
      delete seg.dataset.spk;
      seg.classList.remove('spk');
      seg.style.removeProperty('--c');
      if (chip) { chip.classList.add('who-none'); chip.title = ''; chip.querySelector('.who-name').textContent = tr('No speaker'); }
    }
    const select = seg.querySelector('.segedit select[name="speaker"]');
    if (select) {
      const value = key || '__none__';
      [...select.options].forEach(option => { option.defaultSelected = option.value === value; });
      select.value = value;
      syncEditorSpeaker(select.form);
    }
  }
  // In the paragraph editor the speaker is chosen with the same speaker sheet
  // as everywhere else (the plain list stays underneath as the form value and
  // the no-script fallback); "this paragraph" choices are saved with the text.
  function syncEditorSpeaker(form) {
    const select = form?.querySelector('select[name="speaker"]');
    if (!select) return null;
    let button = form.querySelector('.segedit-speaker');
    if (!button) {
      const field = select.closest('label');
      const row = document.createElement('div');
      row.className = 'segedit-speaker-row';
      const label = document.createElement('span');
      label.className = 'sub';
      label.textContent = tr('Speaker for this paragraph');
      button = document.createElement('button');
      button.type = 'button'; button.className = 'segedit-speaker'; button.dataset.speakerMenu = '';
      button.setAttribute('aria-haspopup', 'dialog');
      button.innerHTML = '<span class="dot"></span><span class="who-name"></span><svg class="i" aria-hidden="true"><use href="#i-chevron-down"></use></svg>';
      row.append(label, button);
      (field || select).before(row);
      if (field) field.hidden = true; else select.hidden = true;
    }
    const key = select.value === '__none__' ? null : select.value;
    const name = key ? speakerLabel(key) : tr('No speaker');
    button.querySelector('.who-name').textContent = name;
    button.style.setProperty('--c', colorFor(key) || 'var(--c-text-2)');
    button.setAttribute('aria-label', `${tr('Speaker for this paragraph')}: ${name}`);
    return button;
  }

  const saveErrors = {
    stale_revision: 'Transcript changed. Reload before saving.',
    recording_processing: 'Recording is processing. Wait until it finishes before editing.',
  };
  async function postSegment(form, { text, speaker }) {
    const body = new FormData(form);
    const base = segmentEditBase(form);
    body.set('view', state.view);
    if (text !== undefined) body.set('text', text);
    if (speaker !== undefined) body.set('speaker', speaker);
    if (player) { const second = Math.floor(player.currentTime); body.set('t', second > 0 ? String(second) : ''); }
    let response;
    try {
      response = await fetch(form.action, { method: 'POST', headers: { accept: 'application/json' }, body, signal });
    } catch (error) {
      if (error.name === 'AbortError') throw error;
      // The browser's own wording ("Failed to fetch") is neither translated nor actionable.
      throw Object.assign(new Error(tr('Not saved: the server cannot be reached. Your text is kept; try Save again when you are back online.')), { offline: true });
    }
    let result = {};
    try { result = await response.json(); } catch (_error) { /* non-JSON error */ }
    if (!response.ok) throw new Error(tr(saveErrors[result.code] || result.error || 'Could not save'));
    if (result.changed) { setRevision(result.revision, base); loadOutline(); }
    return result;
  }

  // A transcript change (text or speaker) leaves local notes and the mind map
  // built from the previous revision: say so now, not only after a reload.
  function markDerivedStale() {
    // Local notes were generated from the previous revision: say so now,
    // not only after the next page load.
    $$('[data-note-panel^="sum-"]').forEach(panel => {
      const stale = panel.querySelector('[data-note-stale]');
      if (stale && panel.querySelector('.ws-prov-template')) stale.hidden = false;
    });
    // So was the mind map: label it now, as a reload would.
    const mapPanel = document.getElementById('recording-panel-mindmap');
    if (mapPanel && $('#mindmap-viewport', mapPanel) && !$('.ws-mm-stale', mapPanel)) {
      // The same one-line cue the note gets, with the same next step.
      const notice = document.createElement('p');
      notice.className = 'ws-mm-stale ws-stale-strip ws-status';
      notice.dataset.tier = 'attention';
      notice.setAttribute('role', 'status');
      const icon = document.createElement('span');
      icon.className = 'ws-stale-strip-icon'; icon.setAttribute('aria-hidden', 'true');
      icon.innerHTML = '<svg class="i"><use href="#i-alert-circle"></use></svg>';
      const text = document.createElement('span');
      text.className = 'ws-stale-strip-text';
      text.textContent = `${tr('This mind map doesn’t include the transcript changes yet.')} `;
      const sub = document.createElement('span');
      sub.className = 'ws-stale-strip-sub';
      sub.textContent = tr('Regenerating adds a new version; this one stays in version history.');
      const short = document.createElement('span');
      short.className = 'ws-stale-strip-short'; short.setAttribute('aria-hidden', 'true');
      short.textContent = tr('This version stays in history.');
      text.append(sub, short);
      const regenerate = document.createElement('button');
      regenerate.type = 'button'; regenerate.className = 'btn sec';
      regenerate.textContent = tr('Regenerate');
      regenerate.setAttribute('aria-label', tr('Regenerate notes and mind map…'));
      regenerate.addEventListener('click', () => $('[data-open-note-dialog]')?.click());
      // Its × matches the note's: the notice steps aside (the map's
      // header still says "Out of date").
      const hide = document.createElement('button');
      hide.type = 'button'; hide.className = 'icon-btn ws-stale-strip-unpin';
      hide.setAttribute('aria-label', tr('Hide this notice')); hide.title = tr('Hide this notice');
      hide.innerHTML = '<svg class="i" aria-hidden="true"><use href="#i-x"></use></svg>';
      hide.addEventListener('click', () => { notice.hidden = true; document.getElementById('mindmap-viewport')?.focus({ preventScroll: true }); });
      notice.append(icon, text, regenerate, hide);
      mapPanel.prepend(notice);
    }
  }
  function markCorrected(seg) {
    seg.classList.add('saved', 'ws-corrected');
    if (!$('.ws-corrected-badge', seg)) {
      const badge = document.createElement('span');
      badge.className = 'ws-corrected-badge';
      badge.textContent = tr('Corrected');
      ($('.who', seg) || $('.ts', seg))?.after(badge);
    }
    setTimeout(() => seg.classList.remove('saved'), 2400);
  }

  // Optimistic save: the corrected text shows immediately and is rolled back
  // with the editor reopened (draft intact) if the server rejects it.
  on(document, 'submit', async event => {
    const form = event.target.closest?.('.seg .segedit');
    if (!form) return;
    event.preventDefault();
    const seg = form.closest('.seg'), paragraph = seg.querySelector('.seg-text');
    const status = form.querySelector('[data-segment-status]'), save = form.querySelector('[type="submit"]');
    const area = form.querySelector('textarea'), select = form.querySelector('select[name="speaker"]');
    const text = area.value, speaker = select ? select.value : '__unchanged__';
    const before = { html: paragraph.innerHTML, key: seg.dataset.spk || null };
    paragraph.textContent = text;
    if (select) applySpeaker(seg, speaker === '__none__' ? null : speaker);
    form.hidden = true;
    seg.classList.remove('editing');
    const chip = seg.querySelector('.seg-meta .who');
    if (chip) chip.disabled = false;
    seg.classList.add('saving');
    save.disabled = true;
    const previous = { text: area.defaultValue, speaker: before.key || '__none__' };
    try {
      const result = await postSegment(form, { text, speaker });
      area.defaultValue = text;
      seg.classList.remove('saving');
      clearSourceTarget();
      // The corrected paragraph stays marked, apart from the playing one.
      markCorrected(seg);
      save.disabled = false;
      status.textContent = '';
      if (result.changed) {
        const undo = async () => {
          clearToasts();
          paragraph.textContent = previous.text;
          if (select) applySpeaker(seg, previous.speaker === '__none__' ? null : previous.speaker);
          try {
            const reverted = await postSegment(form, { text: previous.text, ...(select ? { speaker: previous.speaker } : {}) });
            area.defaultValue = previous.text;
            if (select) select.value = previous.speaker;
            seg.classList.remove('ws-corrected', 'saved');
            $('.ws-corrected-badge', seg)?.remove();
            if (reverted.changed) toast(tr('Correction undone. Both versions stay in the history.'));
          } catch (error) {
            if (error.name === 'AbortError') return;
            paragraph.textContent = text;
            if (select) applySpeaker(seg, speaker === '__none__' ? null : speaker);
            toast(error.offline ? tr('Not undone: the server cannot be reached. Try again when you are back online.') : (error.message || tr('Could not save')), { error: true });
          }
        };
        toast(tr('Correction saved. The original transcript is kept.'), { action: { label: tr('Undo'), onClick: undo }, short: tr('Saved · original kept') });
        markDerivedStale();
      }
      // The editor may have scrolled the page to fit; keep the paragraph in
      // view between the sticky chrome and the player (which may just have
      // grown to say "saved"), bottom first so its edit button stays clear.
      seg.querySelector('.editbtn')?.focus({ preventScroll: true });
      requestAnimationFrame(() => {
        if (!seg.isConnected) return;
        const box = seg.getBoundingClientRect(), floor = visibleBottom() - 8, ceil = readingTop() + 4;
        if (box.bottom > floor) scrollBy(box.bottom - floor);
        else if (box.top < ceil) scrollBy(Math.max(box.top - ceil, box.bottom - floor));
      });
      // On short screens the confirmation toast can sit on the corrected
      // paragraph; lift the paragraph above it once the scroll settles.
      if (result.changed) setTimeout(() => {
        const note = [...document.querySelectorAll('.toast-region .toast, #ws-toast.show')].pop();
        if (!note || !seg.isConnected) return;
        const box = seg.getBoundingClientRect(), cover = note.getBoundingClientRect();
        if (box.bottom > cover.top - 8 && box.top < cover.bottom) {
          lastProgrammaticScroll = Date.now();
          seg.scrollIntoView({ block: 'center', behavior: scrollBehavior() });
        }
      }, 400);
    } catch (error) {
      if (error.name === 'AbortError') return;
      paragraph.innerHTML = before.html;
      if (select) {
        applySpeaker(seg, before.key);
        select.value = speaker;
      }
      area.value = text;
      seg.classList.remove('saving');
      form.hidden = false;
      seg.classList.add('editing');
      save.disabled = false;
      status.textContent = error.message || tr('Could not save');
      area.focus();
    }
  });

  // -------------------------------------------------------------- speakers
  const sheet = document.getElementById('ws-speaker-sheet');
  let scrim = null, sheetContext = null;
  function updateSpeakerEverywhere(key) {
    const label = speakerLabel(key);
    $$(`.seg[data-spk="${CSS.escape(key)}"] .who`).forEach(chip => { chip.title = label; chip.querySelector('.who-name').textContent = label; });
    $$(`.legend .swatch[data-spk="${CSS.escape(key)}"]`).forEach(swatch => {
      const pill = swatch.closest('.speaker-pill');
      const text = swatch.nextElementSibling;
      if (text) text.textContent = label;
      const input = pill?.querySelector('.spk-name');
      if (input) { input.value = state.speakers.get(key) || ''; input.defaultValue = input.value; }
    });
    $$('select[name="speaker"] option, select[data-merge-target] option').forEach(option => { if (option.value === key) option.textContent = label; });
  }
  function refreshNoteHistory(host, html) {
    if (!host || typeof html !== 'string') return;
    const parsed = document.createElement('template');
    parsed.innerHTML = html;
    const fresh = parsed.content.querySelector('.note-history-tool');
    const current = host.querySelector('.note-history-tool');
    if (!fresh || !current) return;
    // Retain the details node owned by the workspace popover controller.
    current.replaceChildren(...fresh.childNodes);
    current.hidden = false;
    on(current.querySelector('[data-close-popover]'), 'click', () => {
      current.open = false; current.querySelector('summary')?.focus();
    });
    current.querySelectorAll('[data-version-preview]').forEach(button => on(button, 'click', () => {
      const preview = button.closest('[data-version-row]')?.querySelector('.note-version-preview');
      if (!preview) return;
      preview.hidden = !preview.hidden;
      button.setAttribute('aria-expanded', String(!preview.hidden));
      button.textContent = tr(preview.hidden ? 'Preview' : 'Hide preview');
    }));
  }
  function updateNamedRecordingTitle(updates) {
    if (!updates?.recording_title_changed || typeof updates.display_title !== 'string') return;
    const title = updates.display_title.trim();
    if (!title) return;
    cfg.title = title;
    document.title = `${title} — localplaud`;
    const selector = `#recording-title-display, .ws-crumb-title, .card[data-recording-id="${CSS.escape(cfg.fileId)}"] .ct`;
    document.querySelectorAll(selector).forEach(node => { node.textContent = title; node.title = title; });
    const input = document.getElementById('recording-title');
    if (input) {
      const form = document.getElementById('recording-title-form');
      const draft = input.value;
      input.defaultValue = title;
      input.value = form && !form.hidden ? draft : title;
    }
    window.lp?.player?.updateTitle?.(cfg.fileId, title);
  }
  function applySpeakerNoteProjection(projection, updates = {}) {
    if (!projection || signal.aborted || (projection.file_id && projection.file_id !== cfg.fileId)) return;
    updateNamedRecordingTitle(updates);
    const warning = document.querySelector('[data-speaker-note-warning]');
    if (warning) warning.hidden = !(updates?.unresolved > 0);
    for (const note of projection.notes || []) {
      const panel = document.querySelector(`[data-note-panel="sum-${CSS.escape(String(note.id))}"]`);
      const prose = panel?.querySelector('[data-generated-note-prose]');
      if (!prose || typeof note.content_html !== 'string') continue;
      // HTML is rendered and sanitized by the same server renderer as initial notes.
      // Do not replace the panel: active tabs, user-authored forms and audio stay put.
      prose.innerHTML = note.content_html;
      hideRepeatedNoteTitle(prose);
      const stale = panel.querySelector('[data-note-stale]');
      if (stale) stale.hidden = !note.stale;
      refreshNoteHistory(panel, note.history_html);
    }
    state.refreshNoteOutline?.();
    if (typeof projection.mind_map?.content_md === 'string') {
      state.refreshMindMap?.(projection.mind_map.content_md);
      refreshNoteHistory(document.getElementById('recording-panel-mindmap'), projection.mind_map.history_html);
    }
  }
  async function renameSpeaker(key, name) {
    const body = new URLSearchParams({ key, name, return_to: '/', t: '' });
    const response = await fetch(`/file/${encodeURIComponent(cfg.fileId)}/speakers`, { method: 'POST', headers: { accept: 'application/json' }, body, signal });
    let result = {};
    try { result = await response.json(); } catch (_error) { /* non-JSON */ }
    if (!response.ok) throw new Error(tr(result.error || 'Could not rename speaker'));
    state.speakers.set(key, result.name || '');
    updateSpeakerEverywhere(key);
    recentNames = null;
    applySpeakerNoteProjection(result.note_projection, result.note_updates);
    loadOutline();
    return result;
  }
  // A rename reads as what changed and can be undone, like a text correction.
  async function renameSpeakerWithUndo(key, name) {
    const before = state.speakers.get(key) || '', beforeLabel = speakerLabel(key);
    await renameSpeaker(key, name);
    const afterLabel = speakerLabel(key);
    const message = tr('Renamed “{before}” to “{after}”').replace('{before}', beforeLabel).replace('{after}', afterLabel);
    toast(message, {
      short: `「${beforeLabel}」→「${afterLabel}」`,
      action: { label: tr('Undo'), onClick: async () => {
        try { await renameSpeaker(key, before); toast(tr('Rename undone')); } catch (error) { if (error.name !== 'AbortError') toast(error.message || tr('Could not rename speaker'), { error: true }); }
      } },
    });
  }
  async function renameSpeakers(names) {
    const body = new URLSearchParams({ names: JSON.stringify(names), return_to: '/', t: '' });
    const suggested = Object.keys(names).filter(key => document.querySelector(`[data-suggestion-for="${CSS.escape(key)}"]`)?.dataset.suggestionName === names[key]);
    if (suggested.length) body.set('suggested', JSON.stringify(suggested));
    const response = await fetch(`/file/${encodeURIComponent(cfg.fileId)}/speakers`, { method: 'POST', headers: { accept: 'application/json' }, body, signal });
    let result = {};
    try { result = await response.json(); } catch (_error) { /* non-JSON */ }
    if (!response.ok) throw new Error(tr(result.error || 'Could not rename speaker'));
    for (const [key, name] of Object.entries(result.names || {})) {
      state.speakers.set(key, name || '');
      updateSpeakerEverywhere(key);
    }
    recentNames = null;
    document.dispatchEvent(new CustomEvent('localplaud:speakers-renamed', { detail: { names: result.names || {} } }));
    applySpeakerNoteProjection(result.note_projection, result.note_updates);
    loadOutline();
    return result;
  }
  async function mergeSpeakers(source, target, base) {
    if (!base) throw new Error(tr('This transcript view cannot be edited.'));
    const body = new URLSearchParams({
      source, target, base_revision: String(base.revision), base_raw_version: base.rawVersion,
    });
    const response = await fetch(`/file/${encodeURIComponent(cfg.fileId)}/speakers/merge`, { method: 'POST', headers: { accept: 'application/json' }, body, signal });
    let result = {};
    try { result = await response.json(); } catch (_error) { /* non-JSON */ }
    if (!response.ok) throw new Error(tr(saveErrors[result.code] || result.error || 'Could not merge speakers'));
    if (result.changed) {
      setRevision(result.revision, base);
      $$(`.seg[data-spk="${CSS.escape(source)}"]`).forEach(seg => applySpeaker(seg, target));
      $$(`.legend .swatch[data-spk="${CSS.escape(source)}"]`).forEach(swatch => swatch.closest('.speaker-pill')?.remove());
      loadOutline();
    }
    return result;
  }
  // Legend popovers: rename in place instead of a full reload.
  on(document, 'submit', async event => {
    const form = event.target.closest?.('.speaker-editor');
    if (!form) return;
    event.preventDefault();
    const status = form.querySelector('[data-speaker-status]');
    const key = form.elements.key.value, name = form.elements.name.value.trim();
    if (form.getAttribute('aria-busy') === 'true') return;
    form.setAttribute('aria-busy', 'true');
    if (status) status.textContent = tr('Saving…');
    try {
      await renameSpeakerWithUndo(key, name);
      if (status) status.textContent = '';
      form.closest('details')?.removeAttribute('open');
    } catch (error) { if (error.name !== 'AbortError' && status) status.textContent = error.message; }
    finally { form.removeAttribute('aria-busy'); }
  });
  on(document, 'click', async event => {
    const button = event.target.closest('[data-merge-speaker]');
    if (!button) return;
    const source = button.dataset.mergeSpeaker, select = button.closest('.ws-merge')?.querySelector('[data-merge-target]');
    const target = select?.value;
    if (!target) return;
    const base = legendEditBase;
    if (!await confirmSpeakerMerge(source, target, button)) return;
    const form = button.closest('form');
    const status = form.querySelector('[data-speaker-status]');
    button.disabled = true;
    form.setAttribute('aria-busy', 'true');
    try {
      const result = await mergeSpeakers(source, target, base);
      toast(`${tr('Speakers merged')} · ${result.segments || 0}`);
    } catch (error) { if (error.name !== 'AbortError' && status) status.textContent = error.message; button.disabled = false; }
    finally { form.removeAttribute('aria-busy'); }
  });

  // Recently used names: manual names from this workspace only (server-scoped),
  // minus names already used by a speaker in this recording, which are offered
  // as merge targets above and would otherwise silently merge.
  const RECENT_NAME_LIMIT = 8;
  let recentNames = null;
  function recentNameChoices(names, currentLabels, limit) {
    const taken = new Set([...currentLabels].map(label => String(label || '').trim().toLocaleLowerCase()));
    const seen = new Set(), result = [];
    for (const item of names || []) {
      const name = String(item?.name || '').replace(/\s+/g, ' ').trim();
      const folded = name.toLocaleLowerCase();
      if (!name || taken.has(folded) || seen.has(folded)) continue;
      seen.add(folded);
      result.push(name);
      if (result.length >= limit) break;
    }
    return result;
  }
  async function loadRecentNames() {
    if (recentNames) return recentNames;
    const params = new URLSearchParams({ limit: String(RECENT_NAME_LIMIT + 4), exclude_file_id: cfg.fileId || '' });
    const response = await fetch(`/api/speaker-names/recent?${params}`, { headers: { accept: 'application/json' }, signal });
    if (!response.ok) throw new Error(tr('Could not load recent names'));
    recentNames = (await response.json()).names || [];
    return recentNames;
  }
  function recentNamesSection() {
    let section = sheet && $('[data-recent-names]', sheet);
    if (section || !sheet) return section;
    section = document.createElement('div');
    section.className = 'ws-sheet-section';
    section.dataset.recentNames = '';
    const heading = document.createElement('span');
    heading.className = 'sub'; heading.id = 'ws-recent-names-label';
    heading.textContent = tr('Names you used before, in any recording');
    const list = document.createElement('div');
    list.className = 'ws-speaker-choices'; list.dataset.recentNameList = '';
    list.setAttribute('role', 'group'); list.setAttribute('aria-labelledby', heading.id);
    section.append(heading, list);
    // After this recording's speakers: the people already here come first.
    ($('[data-sheet-choices]', sheet)?.closest('.ws-sheet-section') || $('#ws-speaker-name', sheet))?.after(section);
    return section;
  }
  async function renderRecentNames() {
    const section = recentNamesSection();
    if (!section) return;
    const list = $('[data-recent-name-list]', section);
    const empty = text => { const note = document.createElement('span'); note.className = 'sub'; note.textContent = text; list.replaceChildren(note); };
    empty(tr('Loading…'));
    let names;
    try { names = await loadRecentNames(); } catch (error) {
      if (error.name !== 'AbortError') empty(tr('Could not load recent names'));
      return;
    }
    const labels = [...state.speakers.keys()].map(speakerLabel);
    const choices = recentNameChoices(names, labels, RECENT_NAME_LIMIT);
    if (!choices.length) { empty(tr('No recent names yet. Names you assign to speakers appear here.')); return; }
    list.replaceChildren(...choices.map(name => {
      const chip = document.createElement('button');
      chip.type = 'button'; chip.className = 'ws-speaker-choice'; chip.dataset.recentName = name;
      chip.textContent = name;
      chip.setAttribute('aria-label', `${tr('Use name')} ${name}`);
      return chip;
    }));
  }

  // While the sheet is open the rest of the page is behind its scrim: make it
  // inert too, so focus and assistive technology stay inside the sheet.
  let inerted = [];
  function setPageInert(on) {
    inerted.forEach(node => { node.inert = false; });
    inerted = [];
    if (!on) return;
    for (let node = sheet; node && node !== document.body; node = node.parentElement) {
      for (const sibling of node.parentElement?.children || []) {
        if (sibling === node || sibling === scrim || sibling.inert || ['SCRIPT', 'STYLE', 'TEMPLATE'].includes(sibling.tagName)) continue;
        sibling.inert = true;
        inerted.push(sibling);
      }
    }
  }
  function closeSheet({ restoreFocus = true } = {}) {
    if (!sheet || sheet.hidden) return;
    sheet.hidden = true;
    setPageInert(false);
    scrim?.remove(); scrim = null;
    document.body.classList.remove('ws-sheet-open');
    if (restoreFocus) sheetContext?.opener?.focus();
    sheetContext = null;
    dropOverlay('sheet');
  }
  // The sheet's title says what Save will do: rename everyone's paragraphs,
  // or change who said this one.
  function titleSheetForScope() {
    const title = $('#ws-speaker-sheet-title', sheet);
    const scope = sheet.querySelector('input[name="scope"]:checked')?.value || 'all';
    if (title) title.textContent = scope === 'segment' ? tr('Who said this paragraph?') : tr('Rename this speaker');
    // The field says which it is: pick who said it, or type the new name.
    const label = $('[data-sheet-field-label]', sheet), input = $('#ws-speaker-name', sheet);
    if (label) label.textContent = scope === 'segment' ? tr('Speaker of this paragraph (pick below or type a name from this recording)') : tr('New name for this speaker, in every paragraph');
    if (input && scope === 'segment') input.placeholder = tr('Speaker name');
    // Names from other recordings, and what renaming to an existing name
    // does, belong to renaming; picking who said one paragraph needs neither.
    const recent = $('[data-recent-names]', sheet);
    if (recent) recent.hidden = scope === 'segment';
    describeSheetEffect();
  }
  // One line under the field says exactly what Save will change, before it
  // is pressed: this paragraph only, a rename, or a merge of two speakers.
  function describeSheetEffect() {
    const effect = $('[data-sheet-effect]', sheet), hint = $('.ws-hint', sheet);
    if (!effect || !sheetContext) return;
    const scope = sheet.querySelector('input[name="scope"]:checked')?.value || 'all';
    const { key, chosen } = sheetContext;
    const typed = $('#ws-speaker-name', sheet)?.value.trim() || '';
    const quote = value => (document.documentElement.lang || '').startsWith('zh') ? `「${value}」` : `“${value}”`;
    let text = '', merge = false;
    if (scope === 'segment' || !key) {
      text = chosen && chosen !== key
        ? tr('Only this paragraph changes, to {to}.').replace('{to}', quote(speakerLabel(chosen)))
        : tr('Only this paragraph changes. Pick who said it.');
    } else if (chosen && chosen !== key) {
      merge = true;
      text = tr('Every paragraph of {from} becomes {to}: the two speakers are merged.').replace('{from}', quote(speakerLabel(key))).replace('{to}', quote(speakerLabel(chosen)));
    } else if (typed && typed !== speakerLabel(key)) {
      text = tr('Renames {from} to {to} in every paragraph.').replace('{from}', quote(speakerLabel(key))).replace('{to}', quote(typed));
    }
    effect.textContent = text;
    effect.hidden = !text;
    if (hint) hint.hidden = !merge;
  }
  on(document, 'change', event => { if (event.target.matches?.('#ws-speaker-sheet input[name="scope"]')) titleSheetForScope(); });
  function openSheet(opener) {
    if (!sheet) return;
    const seg = opener.closest('.seg');
    const key = seg?.dataset.spk || null;
    // From an open paragraph editor, the speaker picked there so far (not yet
    // saved) is the current choice.
    const editor = opener.closest('.segedit');
    const pending = editor?.querySelector('select[name="speaker"]')?.value;
    const current = editor ? (pending && pending !== '__none__' ? pending : null) : key;
    // (Renaming or merging from there acts on the speaker shown on its button.)
    sheetContext = { opener, seg, key: current, chosen: current, editor };
    const input = $('#ws-speaker-name', sheet), choices = $('[data-sheet-choices]', sheet), status = $('[data-sheet-status]', sheet);
    input.value = current ? (state.speakers.get(current) || '') : '';
    input.placeholder = current ? speakerLabel(current) : tr('Speaker name');
    status.textContent = '';
    choices.replaceChildren(...[...state.speakers.keys()].map(other => {
      const chip = document.createElement('button');
      chip.type = 'button'; chip.className = 'ws-speaker-choice'; chip.dataset.key = other;
      chip.style.setProperty('--c', colorFor(other));
      chip.setAttribute('aria-pressed', String(other === current));
      chip.innerHTML = '<span class="dot"></span><span></span>';
      chip.lastChild.textContent = speakerLabel(other);
      return chip;
    }));
    renderRecentNames();
    // Opened from one paragraph, a change applies to that paragraph unless the
    // reader widens it; opened from the speaker list, it renames the speaker.
    const segmentScope = sheet.querySelector('input[name="scope"][value="segment"]');
    const paragraphOnly = Boolean(seg?.querySelector('.segedit'));
    if (segmentScope) segmentScope.disabled = !paragraphOnly;
    const scope = sheet.querySelector(`input[name="scope"][value="${paragraphOnly ? 'segment' : 'all'}"]`);
    if (scope) scope.checked = true;
    titleSheetForScope();
    clearToasts();
    sheet.hidden = false;
    document.body.classList.add('ws-sheet-open');
    scrim = document.createElement('div');
    scrim.className = 'ws-scrim';
    scrim.addEventListener('click', () => closeSheet());
    sheet.before(scrim);
    setPageInert(true);
    pushOverlay('sheet', () => closeSheet());
    if (!phone.matches) {
      const rect = opener.getBoundingClientRect();
      const width = Math.min(340, window.innerWidth - 24);
      sheet.style.left = `${Math.max(12, Math.min(rect.left, window.innerWidth - width - 12))}px`;
      // Beside the paragraph, never over it: below its text, else above it,
      // and never over the player and its where-you-are row. The sheet
      // scrolls inside the room it gets (Save and Cancel stay pinned), so
      // names that load later never push it onto the paragraph.
      let around = seg ? seg.getBoundingClientRect() : rect;
      const floor = Math.min(window.innerHeight, visibleBottom()) - 12, ceiling = 12, enough = 300;
      if (seg && floor - around.bottom - 8 < enough && around.top - 8 - ceiling < enough) {
        scrollBy(around.top - (readingTop() + 8));
        around = seg.getBoundingClientRect();
      }
      const below = floor - around.bottom - 8, above = around.top - 8 - ceiling;
      if (below >= enough || below >= above) {
        Object.assign(sheet.style, { top: `${Math.round(around.bottom + 8)}px`, bottom: 'auto', maxHeight: `${Math.round(Math.max(below, 200))}px` });
      } else {
        Object.assign(sheet.style, { top: 'auto', bottom: `${Math.round(window.innerHeight - around.top + 8)}px`, maxHeight: `${Math.round(above)}px` });
      }
    } else Object.assign(sheet.style, { left: '', top: '', bottom: '', maxHeight: '' });
    requestAnimationFrame(() => { input.focus(); input.select(); });
  }
  on(document, 'click', event => {
    const opener = event.target.closest('[data-speaker-menu]');
    if (!opener || opener.closest('.transcript-import')) return;
    event.preventDefault();
    openSheet(opener);
  });
  on(sheet, 'click', event => {
    if (event.target.closest('[data-sheet-close]')) { closeSheet(); return; }
    const recent = event.target.closest('[data-recent-name]');
    if (recent) {
      const input = $('#ws-speaker-name', sheet);
      input.value = recent.dataset.recentName;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.focus();
      return;
    }
    const choice = event.target.closest('.ws-speaker-choice');
    if (!choice || !sheetContext) return;
    sheetContext.chosen = choice.dataset.key;
    $('#ws-speaker-name', sheet).value = state.speakers.get(choice.dataset.key) || '';
    $('#ws-speaker-name', sheet).placeholder = speakerLabel(choice.dataset.key);
    $$('.ws-speaker-choice', sheet).forEach(item => item.setAttribute('aria-pressed', String(item === choice)));
    describeSheetEffect();
  });
  on(sheet && $('#ws-speaker-name', sheet), 'input', () => {
    if (!sheetContext) return;
    const typed = $('#ws-speaker-name', sheet).value.trim();
    const match = [...state.speakers.keys()].find(key => speakerLabel(key) === typed);
    sheetContext.chosen = match || null;
    $$('.ws-speaker-choice', sheet).forEach(item => item.setAttribute('aria-pressed', String(item.dataset.key === match)));
    describeSheetEffect();
  });
  on(sheet && $('[data-sheet-form]', sheet), 'submit', async event => {
    event.preventDefault();
    if (!sheetContext) return;
    const { seg, key, editor } = sheetContext;
    const status = $('[data-sheet-status]', sheet), save = $('.ws-sheet-save', sheet);
    const name = $('#ws-speaker-name', sheet).value.trim();
    const scope = sheet.querySelector('input[name="scope"]:checked')?.value || 'all';
    const chosen = sheetContext.chosen;
    const editorSelect = editor?.querySelector('select[name="speaker"]');
    // From the paragraph editor, "this paragraph" is part of the correction:
    // it is saved (or cancelled) together with the text.
    if (editorSelect && (scope === 'segment' || !key)) {
      if (!chosen) { status.textContent = tr('Choose a speaker from this recording to reassign this paragraph.'); return; }
      editorSelect.value = chosen;
      syncEditorSpeaker(editor);
      editor.querySelector('.segedit-confirm')?.remove();
      closeSheet();
      return;
    }
    save.disabled = true;
    status.textContent = tr('Saving…');
    try {
      if (scope === 'segment' || !key) {
        if (!chosen) throw new Error(tr('Choose a speaker from this recording to reassign this paragraph.'));
        const form = seg?.querySelector('.segedit');
        if (!form) throw new Error(tr('This transcript view cannot be edited.'));
        if (chosen !== key) {
          const text = form.querySelector('textarea').defaultValue;
          const wasCorrected = seg.classList.contains('ws-corrected');
          const result = await postSegment(form, { text, speaker: chosen });
          applySpeaker(seg, chosen);
          if (result.changed) {
            markCorrected(seg);
            markDerivedStale();
            const undo = async () => {
              clearToasts();
              applySpeaker(seg, key || null);
              try {
                const reverted = await postSegment(form, { text: form.querySelector('textarea').defaultValue, speaker: key || '__none__' });
                if (!wasCorrected) { seg.classList.remove('ws-corrected', 'saved'); $('.ws-corrected-badge', seg)?.remove(); }
                if (reverted.changed) toast(tr('Correction undone. Both versions stay in the history.'));
              } catch (error) {
                if (error.name === 'AbortError') return;
                applySpeaker(seg, chosen);
                toast(error.offline ? tr('Not undone: the server cannot be reached. Try again when you are back online.') : (error.message || tr('Could not save')), { error: true });
              }
            };
            toast(tr('Paragraph reassigned. The original transcript is kept.'), { action: { label: tr('Undo'), onClick: undo }, short: tr('Reassigned · original kept') });
          } else toast(tr('Paragraph reassigned'));
        }
      } else if (chosen && chosen !== key) {
        if (!cfg.canEdit) throw new Error(tr('This transcript view cannot be edited.'));
        const form = seg?.querySelector('.segedit');
        const base = form ? segmentEditBase(form) : null;
        if (!await confirmSpeakerMerge(key, chosen, save)) { status.textContent = ''; save.disabled = false; return; }
        const result = await mergeSpeakers(key, chosen, base);
        if (editorSelect && editorSelect.value === key) { editorSelect.value = chosen; syncEditorSpeaker(editor); }
        toast(`${tr('Speakers merged')} · ${result.segments || 0}`);
      } else {
        await renameSpeakerWithUndo(key, name === key ? '' : name);
        syncEditorSpeaker(editor);
      }
      save.disabled = false;
      closeSheet();
    } catch (error) {
      if (error.name === 'AbortError') return;
      save.disabled = false;
      status.textContent = error.offline ? tr('Not saved: the server cannot be reached. Try again when you are back online.') : (error.message || tr('Could not save'));
    }
  });
  on(document, 'keydown', event => {
    if (!sheet || sheet.hidden) return;
    if (event.key === 'Escape') { event.preventDefault(); closeSheet(); }
    else trapTab(event, [sheet]);
  });
  signal.addEventListener('abort', () => closeSheet({ restoreFocus: false }), { once: true });

  // -------------------------------------------------------------- mind map
  function parseMindMap(markdown) {
    // Decode Markdown punctuation escapes as text, never as HTML.
    const plainText = value => value.replace(/\\([\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e])/g, '$1');
    let rootLabel = tr('Mind map');
    const roots = [], headings = [], bullets = [];
    for (const line of String(markdown || '').split('\n')) {
      const heading = line.match(/^ {0,3}(#{1,6})\s+(.*)$/);
      if (heading) {
        const level = heading[1].length;
        const text = plainText(heading[2].trim().replace(/\s+#+\s*$/, ''));
        if (!text) continue;
        bullets.length = 0;
        if (level === 1) { rootLabel = text; headings.length = 0; continue; }
        while (headings.length && headings.at(-1).level >= level) headings.pop();
        const node = { text, children: [] };
        (headings.length ? headings.at(-1).node.children : roots).push(node);
        headings.push({level, node});
        continue;
      }
      const bullet = line.match(/^(\s*)[-*+]\s+(.*)$/);
      if (!bullet || !bullet[2].trim()) continue;
      const depth = Math.min(Math.floor(bullet[1].replace(/\t/g, '  ').length / 2), bullets.length);
      const node = { text: plainText(bullet[2].trim()), children: [] };
      const parent = depth ? bullets[depth - 1].children : headings.length ? headings.at(-1).node.children : roots;
      parent.push(node);
      bullets.length = depth;
      bullets.push(node);
    }
    return { text: rootLabel, children: roots };
  }
  const mindmapSource = document.getElementById('mindmap-src');
  // Phones clamp a long root title; a tap on it shows or folds the rest.
  on(document, 'click', event => {
    // The map viewport captures the pointer for panning, so the click may
    // land on the viewport; resolve the label under the pointer instead.
    const viaViewport = event.target.id === 'mindmap-viewport';
    const under = viaViewport ? document.elementFromPoint(event.clientX, event.clientY) : event.target;
    const root = under?.closest?.('.mm-root > .mm-label');
    if (!root || under.closest('.mm-toggle')) return;
    root.classList.toggle('mm-root-open');
  });
  if (mindmapSource) {
    const render = (node, depth = 0) => {
      const wrap = document.createElement('div');
      wrap.className = `mm-node${depth === 0 ? ' mm-root' : ''}`;
      wrap.style.setProperty('--mm-branch', depth === 0 ? 'var(--fg)' : `var(${speakerVars[(node.branch ?? 0) % speakerVars.length]})`);
      const label = document.createElement('div');
      label.className = 'mm-label';
      label.textContent = node.text;
      if (depth === 0) label.title = node.text;
      wrap.append(label);
      if (node.children.length) {
        const toggle = document.createElement('button');
        toggle.type = 'button'; toggle.className = 'mm-toggle';
        toggle.setAttribute('aria-expanded', 'true');
        toggle.setAttribute('aria-label', `${tr('Collapse branch')}: ${node.text}`);
        toggle.textContent = String(node.children.length);
        label.append(toggle);
        const children = document.createElement('div');
        children.className = 'mm-children';
        node.children.forEach((child, i) => {
          child.branch = depth === 0 ? i : node.branch;
          const item = document.createElement('div');
          item.className = 'mm-child';
          item.append(render(child, depth + 1));
          children.append(item);
        });
        wrap.append(children);
      }
      return wrap;
    };
    const tree = document.getElementById('mindmap-tree');
    const previewTree = $('[data-mindmap-preview-tree]');
    const viewport = document.getElementById('mindmap-viewport');
    const zoom = document.getElementById('mm-zoom');
    // Open with only the first level showing; later refreshes keep the reader's expansion state.
    let initialRender = true;
    state.refreshMindMap = markdown => {
      mindmapSource.textContent = markdown;
      const collapsed = $$('.mm-node', tree).map(node => node.classList.contains('collapsed'));
      const root = parseMindMap(markdown);
      tree.replaceChildren(render(root));
      if (previewTree) {
        const title = document.createElement('span');
        title.className = 'ws-m-mindmap-root';
        title.textContent = root.text;
        const branches = document.createElement('span');
        branches.className = 'ws-m-mindmap-branches';
        root.children.slice(0, 3).forEach((child, index) => {
          const branch = document.createElement('span');
          branch.textContent = child.text;
          branch.style.setProperty('--mm-branch', `var(${speakerVars[index % speakerVars.length]})`);
          branches.append(branch);
        });
        previewTree.replaceChildren(title, branches);
        previewTree.hidden = false;
      }
      $$('.mm-node', tree).forEach((node, index) => {
        const branch = !node.classList.contains('mm-root') && node.querySelector('.mm-children');
        if (branch && (initialRender || collapsed[index])) setCollapsed(node, true);
      });
      initialRender = false;
    };
    const setCollapsed = (node, collapsed) => {
      node.classList.toggle('collapsed', collapsed);
      const toggle = node.querySelector(':scope > .mm-label > .mm-toggle');
      if (toggle) {
        toggle.setAttribute('aria-expanded', String(!collapsed));
        toggle.setAttribute('aria-label', `${tr(collapsed ? 'Expand branch' : 'Collapse branch')}: ${node.querySelector(':scope > .mm-label').firstChild.textContent}`);
      }
    };
    state.refreshMindMap(mindmapSource.textContent);
    on(tree, 'click', event => {
      const toggle = event.target.closest('.mm-toggle');
      if (!toggle) return;
      const node = toggle.closest('.mm-node');
      setCollapsed(node, !node.classList.contains('collapsed'));
    });
    const toggleAll = document.getElementById('mm-toggle-all');
    on(toggleAll, 'click', () => {
      // The button names what it will do next (no pressed state to misread).
      const collapse = toggleAll.dataset.next === 'collapse';
      $$('.mm-node', tree).forEach(node => { if (!node.classList.contains('mm-root') && node.querySelector('.mm-children')) setCollapsed(node, collapse); });
      toggleAll.dataset.next = collapse ? 'expand' : 'collapse';
      toggleAll.textContent = tr(collapse ? 'Expand all' : 'Collapse all');
    });
    const setZoom = value => {
      const clamped = Math.max(Number(zoom.min), Math.min(Number(zoom.max), Number(value)));
      zoom.value = String(clamped);
      tree.style.setProperty('--mm-scale', clamped / 100);
    };
    const naturalSize = () => {
      const prior = zoom.value;
      setZoom(100);
      const size = { width: Math.max(1, tree.scrollWidth), height: Math.max(1, tree.scrollHeight) };
      setZoom(prior);
      return size;
    };
    // Until the reader zooms or pans, the map keeps fitting its frame (Ask
    // opening or closing beside it, a resized window); after that it stays where they put it.
    let adjusted = false, frameWidth = 0;
    const adjust = value => { adjusted = true; setZoom(value); };
    const fit = () => {
      adjusted = false;
      frameWidth = viewport.clientWidth;
      const natural = naturalSize();
      setZoom(Math.min(100, ((viewport.clientWidth - 24) / natural.width) * 100, ((viewport.clientHeight - 24) / natural.height) * 100));
      viewport.scrollTo({ left: 0, top: 0, behavior: scrollBehavior() });
    };
    on(zoom, 'input', () => adjust(zoom.value));
    on(document.getElementById('mm-zoom-out'), 'click', () => adjust(Number(zoom.value) - 10));
    on(document.getElementById('mm-zoom-in'), 'click', () => adjust(Number(zoom.value) + 10));
    on(document.getElementById('mm-fit'), 'click', fit);
    on(viewport, 'keydown', event => {
      if (/^(Arrow|Page)|^(Home|End)$/.test(event.key)) adjusted = true;
      if (event.key === '+' || event.key === '=') { event.preventDefault(); adjust(Number(zoom.value) + 10); }
      else if (event.key === '-') { event.preventDefault(); adjust(Number(zoom.value) - 10); }
      else if (event.key === '0') { event.preventDefault(); fit(); }
    });
    // Ctrl/⌘ + wheel (and trackpad pinch, which browsers report the same way) zooms.
    on(viewport, 'wheel', event => {
      if (!event.ctrlKey && !event.metaKey) {
        // A plain wheel or two-finger scroll over an overflowing map is a pan.
        if (viewport.scrollWidth > viewport.clientWidth || viewport.scrollHeight > viewport.clientHeight) adjusted = true;
        return;
      }
      event.preventDefault();
      adjust(Number(zoom.value) * (event.deltaY < 0 ? 1.08 : 0.92));
    }, { passive: false });
    // One pointer pans; two pointers pinch-zoom (touch).
    const pointers = new Map();
    let pan = null, pinch = null;
    on(viewport, 'pointerdown', event => {
      if (event.target.closest('button,a,input')) return;
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      viewport.setPointerCapture(event.pointerId);
      if (pointers.size === 1) pan = { x: event.clientX, y: event.clientY, left: viewport.scrollLeft, top: viewport.scrollTop };
      if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        pinch = { distance: Math.hypot(a.x - b.x, a.y - b.y), zoom: Number(zoom.value) };
        pan = null;
      }
      viewport.classList.add('dragging');
    });
    on(viewport, 'pointermove', event => {
      if (!pointers.has(event.pointerId)) return;
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (pinch && pointers.size >= 2) {
        const [a, b] = [...pointers.values()];
        adjust(pinch.zoom * (Math.hypot(a.x - b.x, a.y - b.y) / Math.max(1, pinch.distance)));
      } else if (pan) {
        const before = viewport.scrollLeft + viewport.scrollTop;
        viewport.scrollLeft = pan.left - (event.clientX - pan.x);
        viewport.scrollTop = pan.top - (event.clientY - pan.y);
        if (viewport.scrollLeft + viewport.scrollTop !== before) adjusted = true;
      }
    });
    const release = event => {
      pointers.delete(event.pointerId);
      if (pointers.size < 2) pinch = null;
      if (!pointers.size) { pan = null; viewport.classList.remove('dragging'); }
    };
    on(viewport, 'pointerup', release);
    on(viewport, 'pointercancel', release);
    const panel = document.getElementById('recording-panel-mindmap');
    const fullscreen = document.getElementById('mm-fullscreen');
    const setFull = full => {
      panel.classList.toggle('ws-mm-full', full);
      document.body.classList.toggle('ws-mm-full-open', full);
      fullscreen?.setAttribute('aria-pressed', String(full));
      requestAnimationFrame(fit);
    };
    on(fullscreen, 'click', () => setFull(!panel.classList.contains('ws-mm-full')));
    on(document, 'keydown', event => { if (event.key === 'Escape' && panel.classList.contains('ws-mm-full')) { event.preventDefault(); setFull(false); fullscreen?.focus(); } });
    signal.addEventListener('abort', () => document.body.classList.remove('ws-mm-full-open'), { once: true });
    // Fit once the panel is first shown with real dimensions.
    let fitted = false;
    const fitWhenVisible = () => { if (!fitted && !panel.hidden && viewport.clientWidth > 0) { fitted = true; fit(); } };
    const visibility = new MutationObserver(fitWhenVisible);
    visibility.observe(panel, { attributes: true, attributeFilter: ['hidden'] });
    let refit = 0;
    const resized = new ResizeObserver(() => {
      const width = viewport.clientWidth;
      if (!width || width === frameWidth) return;
      if (!fitted) { fitWhenVisible(); return; }
      frameWidth = width;
      if (!adjusted && !panel.hidden && !refit) refit = requestAnimationFrame(() => { refit = 0; fit(); });
    });
    resized.observe(viewport);
    signal.addEventListener('abort', () => { visibility.disconnect(); resized.disconnect(); }, { once: true });
    fitWhenVisible();
  }

  // ------------------------------------------------- panels, sheets, menus
  const askPanel = document.getElementById('recording-panel-ask');
  const askThreadOpen = () => Boolean(askPanel?.querySelector('#file-answer .ask-thread'));
  // Earlier confirmations must not sit on the Ask composer once Ask opens.
  if (askPanel) {
    const askShown = new MutationObserver(() => { if (!askPanel.hidden) clearToasts(); });
    askShown.observe(askPanel, { attributes: true, attributeFilter: ['hidden'] });
    signal.addEventListener('abort', () => askShown.disconnect(), { once: true });
    // Desktop below 1600 px: docking Ask folds the file list away so the
    // note keeps its reading width, and brings it back when Ask closes
    // (unless the reader showed or hid the list meanwhile).
    const askNeedsRoom = window.matchMedia('(min-width: 821px) and (max-width: 1599px)');
    let listFoldedForAsk = false;
    const fitListToAsk = () => {
      const root = document.documentElement, open = !askPanel.hidden && askNeedsRoom.matches;
      if (open && !root.classList.contains('lp-list-collapsed')) { root.classList.add('lp-list-collapsed'); listFoldedForAsk = true; }
      else if (!open && listFoldedForAsk) { root.classList.remove('lp-list-collapsed'); listFoldedForAsk = false; }
      else return;
      document.dispatchEvent(new CustomEvent('lp:panels-sync'));
    };
    const askRoom = new MutationObserver(fitListToAsk);
    askRoom.observe(askPanel, { attributes: true, attributeFilter: ['hidden'] });
    on(askNeedsRoom, 'change', fitListToAsk);
    on(document, 'click', event => { if (event.target.closest?.('[data-collapse-toggle="list"]')) listFoldedForAsk = false; }, { capture: true });
    fitListToAsk();
    // On phones Ask is a sheet over the page: a dialog (not modal, since the
    // player above its scrim stays usable and in the Tab loop); on wider
    // screens it is a panel beside the note.
    const syncAskRole = () => {
      if (phone.matches) { askPanel.setAttribute('role', 'dialog'); askPanel.setAttribute('aria-label', tr('Ask')); askPanel.removeAttribute('aria-labelledby'); }
      else { askPanel.setAttribute('role', 'tabpanel'); askPanel.removeAttribute('aria-label'); askPanel.setAttribute('aria-labelledby', 'recording-tab-ask'); }
    };
    syncAskRole();
    on(phone, 'change', syncAskRole);
    signal.addEventListener('abort', () => {
      askRoom.disconnect();
      if (listFoldedForAsk) { document.documentElement.classList.remove('lp-list-collapsed'); document.dispatchEvent(new CustomEvent('lp:panels-sync')); }
    }, { once: true });
  }
  // Wide screens: the docked Ask ends at the player wherever it starts (it
  // sits lower until the page scrolls up to its sticky top), so the composer
  // is never under the player.
  if (askPanel) {
    let askFrame = 0;
    const fitAsk = () => {
      askFrame = 0;
      if (phone.matches || askPanel.hidden) return;
      // The column starts level with the recording title, so it stays in one
      // place instead of starting lower until the page scrolls.
      const layout = askPanel.closest('.recording-workspace-layout'), head = document.querySelector('.recording-shell .ws-head');
      if (layout && head) {
        const pull = Math.max(0, Math.round(layout.getBoundingClientRect().top - head.getBoundingClientRect().top));
        if (askPanel.style.getPropertyValue('--ws-ask-pull') !== `${pull}px`) askPanel.style.setProperty('--ws-ask-pull', `${pull}px`);
        const box = scroller(), boxTop = box === pane ? pane.getBoundingClientRect().top : 0;
        const stick = Math.max(0, Math.round(head.getBoundingClientRect().top - boxTop + box.scrollTop));
        if (askPanel.style.getPropertyValue('--ws-ask-stick') !== `${stick}px`) askPanel.style.setProperty('--ws-ask-stick', `${stick}px`);
      }
      const top = Math.max(48, Math.round(askPanel.getBoundingClientRect().top));
      if (askPanel.style.getPropertyValue('--ws-ask-top') !== `${top}px`) askPanel.style.setProperty('--ws-ask-top', `${top}px`);
    };
    const queueFitAsk = () => { if (!askFrame) askFrame = requestAnimationFrame(fitAsk); };
    on(window, 'scroll', queueFitAsk, { passive: true });
    on(window, 'resize', queueFitAsk, { passive: true });
    on(document.querySelector('.recording-pane'), 'scroll', queueFitAsk, { passive: true });
    const askLayout = new MutationObserver(queueFitAsk);
    askLayout.observe(askPanel, { attributes: true, attributeFilter: ['hidden'] });
    const askShell = document.querySelector('.recording-shell');
    if (askShell) askLayout.observe(askShell, { attributes: true, attributeFilter: ['data-active-panel'] });
    signal.addEventListener('abort', () => askLayout.disconnect(), { once: true });
    queueFitAsk();
  }
  on(document, 'click', event => {
    const opener = event.target.closest('[data-open-ask-sheet]');
    if (!opener) return;
    window.localplaudAskOpener = opener;
    document.getElementById('open-ask-dock')?.click();
    // An open conversation is read first; the empty state starts typing.
    requestAnimationFrame(() => {
      if (askThreadOpen()) { const answer = document.getElementById('file-answer'); answer.tabIndex = -1; answer.focus({ preventScroll: true }); }
      // Touch: the on-screen keyboard would cover the suggested questions, so
      // focus lands on the panel's title and typing starts with a tap.
      else if (window.matchMedia('(pointer: coarse)').matches) { const title = $('.ask-dock-title'); if (title) { title.tabIndex = -1; title.focus({ preventScroll: true }); } }
      else document.getElementById('ask-q')?.focus();
    });
  });
  // Workspace tabs follow the ARIA tabs pattern: arrows (and Home/End) move
  // between tabs, Enter or Space opens one. Only the open tab is in Tab order.
  on(document, 'keydown', event => {
    const tab = event.target.closest?.('.recording-shell .tabs > button[role="tab"]');
    if (!tab || event.altKey || event.ctrlKey || event.metaKey) return;
    const tabs = $$('.recording-shell .tabs > button[role="tab"]').filter(item => item.getClientRects().length);
    const index = tabs.indexOf(tab), count = tabs.length;
    const moves = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1, ArrowUp: index - 1, Home: 0, End: count - 1 };
    if (!(event.key in moves) || !count) return;
    event.preventDefault();
    tabs[(moves[event.key] + count) % count].focus();
  });
  // "Skip to content" on a recording lands on what is being read in the open
  // view (the note's text, the playing paragraph, the map), past the app
  // navigation, the recordings list and the page header. (Shift+Tab reaches
  // the view's tabs.)
  on(document, 'click', event => {
    if (!event.target.closest('.skip-link')) return;
    const shown = item => item?.getClientRects().length && !item.closest('[hidden]');
    const view = document.querySelector('.recording-shell')?.dataset.activePanel;
    const reading = view === 'notes' ? $('#recording-panel-notes [data-note-panel]:not([hidden]) .md[tabindex="0"]')
      : view === 'transcript' ? ($('#recording-panel-transcript .seg.active .ts') || $('#recording-panel-transcript .seg .ts'))
      : view === 'mindmap' ? document.getElementById('mindmap-viewport') : null;
    const target = [reading, $('.recording-shell .tabs > button[role="tab"][aria-selected="true"]'), $('[data-m-switch][aria-pressed="true"]')].find(shown);
    if (!target) return;
    event.preventDefault();
    target.focus();
    target.scrollIntoView({ block: 'nearest' });
  });
  // A partial result's notice opens the processing details where retry lives.
  on(document, 'click', event => {
    if (!event.target.closest('[data-open-processing]')) return;
    const details = document.getElementById('recording-advanced');
    if (!details) return;
    details.open = true;
    details.scrollIntoView({ block: 'start', behavior: scrollBehavior() });
    details.querySelector('summary')?.focus({ preventScroll: true });
  });
  // Arriving on a saved conversation (Recent threads, History) starts at its
  // answer, not on the page body.
  if (askPanel && !askPanel.hidden && new URLSearchParams(location.search).has('ask_thread') && askThreadOpen()) {
    requestAnimationFrame(() => { const answer = document.getElementById('file-answer'); answer.tabIndex = -1; answer.focus({ preventScroll: true }); });
  }
  // Saved conversations (Recent threads, History) open inside the Ask panel.
  // Following their link reloaded the page, which reset the note being read
  // and its position — and on desktop switched the main column away.
  async function openAskThreadInPlace(threadId) {
    const answer = document.getElementById('file-answer');
    if (!answer) return false;
    answer.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(`/file/${encodeURIComponent(cfg.fileId)}/ask/threads/${encodeURIComponent(threadId)}`, { signal, credentials: 'same-origin' });
      if (!response.ok) throw new Error(String(response.status));
      const html = await response.text();
      const parsed = new DOMParser().parseFromString(html, 'text/html');
      answer.replaceChildren(...parsed.body.childNodes);
      // The fragment's helper script (Save as note) does not run when parsed.
      answer.querySelectorAll('script').forEach(old => { const script = document.createElement('script'); script.textContent = old.textContent; old.replaceWith(script); });
      window.htmx?.process(answer);
      $$('.ask-recent .chip').forEach(chip => chip.classList.toggle('on', new URL(chip.href, location.href).searchParams.get('ask_thread') === threadId));
      answer.tabIndex = -1;
      answer.focus({ preventScroll: true });
      askPanel.scrollTop = 0;
      answer.querySelector('.ask-thread')?.scrollTo(0, 0);
      return true;
    } catch (error) {
      if (error.name !== 'AbortError') toast(tr('Could not open this conversation.'), { error: true });
      return false;
    } finally {
      answer.removeAttribute('aria-busy');
    }
  }
  // Reprocess replies are short server phrases; show them in the page's language.
  on(document, 'htmx:afterSwap', event => {
    if (event.target?.id !== 'reprocess-msg') return;
    const line = event.target.firstElementChild || event.target;
    if (line.children.length === 0) line.textContent = tr(line.textContent.trim());
  });
  // On window, in capture: ahead of the app's link router, which would
  // otherwise follow the link and switch the main column to Ask's tab.
  on(window, 'click', event => {
    const link = event.target.closest?.('a[href]');
    if (!link || !askPanel || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const url = new URL(link.href, location.href);
    const threadId = url.searchParams.get('ask_thread');
    if (!threadId || url.pathname !== location.pathname) return;
    event.preventDefault();
    event.stopPropagation();
    if (link.closest('#ask-history-backdrop:not([hidden])')) document.getElementById('ask-history-close')?.click();
    if (askPanel.hidden) document.getElementById('open-ask-dock')?.click();
    openAskThreadInPlace(threadId);
  }, { capture: true });
  // "New question" steps out of the open conversation (it stays in History).
  on(document, 'click', event => {
    if (!event.target.closest('[data-ask-new]')) return;
    document.getElementById('file-answer')?.replaceChildren();
    $$('.ask-recent .chip.on').forEach(chip => chip.classList.remove('on'));
    const url = new URL(location.href);
    if (url.searchParams.has('ask_thread')) { url.searchParams.delete('ask_thread'); history.replaceState(history.state, '', url); }
    document.getElementById('ask-q')?.focus();
  });
  // Running stages say how long they have been running, so slow and stalled
  // work can be told apart.
  const elapsedNodes = $$('[data-elapsed-since]');
  if (elapsedNodes.length) {
    const paintElapsed = () => elapsedNodes.forEach(node => {
      const since = Number(node.dataset.elapsedSince);
      if (!since) return;
      const minutes = Math.max(0, Math.floor((Date.now() - since) / 60000));
      const stalledNotice = node.parentElement?.querySelector('[data-stalled-notice]');
      const stalledNow = stalledNotice && (!stalledNotice.hidden || minutes >= (Number(node.dataset.elapsedWarn) || 30));
      // A run that may have stopped says when it started, not that it is
      // "running", so the two lines never contradict each other.
      const span = minutes < 60 ? tr('{minutes} min').replace('{minutes}', String(minutes))
        : tr('{hours} h {minutes} min').replace('{hours}', String(Math.floor(minutes / 60))).replace('{minutes}', String(minutes % 60));
      node.textContent = stalledNow ? tr('Started {duration} ago, with no progress since').replace('{duration}', span)
        : minutes < 1 ? tr('Started less than a minute ago')
        : minutes < 60 ? tr('Running for {minutes} min').replace('{minutes}', String(minutes))
        : tr('Running for {hours} h {minutes} min').replace('{hours}', String(Math.floor(minutes / 60))).replace('{minutes}', String(minutes % 60));
      // Well past the usual time (the server's threshold, the same one that
      // set the header badge), reveal the "may have stopped" notice and move
      // the badge with it, so the two never disagree.
      const notice = node.parentElement?.querySelector('[data-stalled-notice]');
      if (notice?.hidden && minutes >= (Number(node.dataset.elapsedWarn) || 30)) {
        notice.hidden = false;
        const card = node.closest('.ws-progress-card, .empty');
        card?.classList.add('ws-run-long');
        if (card?.dataset.tier) card.dataset.tier = 'attention';
        const title = card?.querySelector('[data-stalled-title]');
        if (title) title.textContent = title.dataset.stalledTitle;
        card?.querySelector('#generation-progress-note')?.setAttribute('hidden', '');
        const badge = document.getElementById('recording-state-label');
        if (badge && badge.dataset.state !== 'stalled') {
          badge.classList.replace(badge.dataset.state, 'stalled');
          badge.dataset.state = 'stalled';
          badge.dataset.needsAttention = 'true';
          badge.dataset.tier = 'attention';
          badge.textContent = tr('May have stopped');
        }
      }
    });
    paintElapsed();
    const elapsedTimer = setInterval(paintElapsed, 30000);
    signal.addEventListener('abort', () => clearInterval(elapsedTimer), { once: true });
  }
  // Wide screens: Escape inside the docked Ask closes it and returns focus to
  // the Ask button, as on phones.
  on(document, 'keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || phone.matches || !askPanel || askPanel.hidden) return;
    if (!askPanel.contains(document.activeElement) || document.querySelector('dialog[open]') || document.body.classList.contains('dialog-open')) return;
    event.preventDefault();
    document.getElementById('close-ask-dock')?.click();
    document.getElementById('open-ask-dock')?.focus({ preventScroll: true });
  });
  // Transcript paragraphs: Enter or Space on a focused paragraph plays from it.
  on(document, 'keydown', event => {
    if ((event.key !== 'Enter' && event.key !== ' ') || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    const seg = event.target.matches?.('#transcript .seg[data-start]') ? event.target : null;
    if (!seg || !player) return;
    event.preventDefault();
    seekTo(parseFloat(seg.dataset.start) || 0, { play: true });
  });
  // On phones Ask is a sheet over the page: Escape closes it and Tab stays in
  // the sheet and the player that remains above the scrim.
  on(document, 'keydown', event => {
    if (!askPanel || askPanel.hidden || !phone.matches || event.defaultPrevented) return;
    if (document.querySelector('dialog[open]') || document.body.classList.contains('dialog-open') || document.body.classList.contains('ws-sheet-open')) return;
    if (event.key === 'Escape') { event.preventDefault(); document.getElementById('close-ask-dock')?.click(); return; }
    trapTab(event, [askPanel, document.getElementById('persistent-player')]);
  });
  // Find & replace covers the transcript and every note, so it opens from the
  // top bar over whichever tab is showing instead of switching to the transcript.
  const openFind = () => {
    const details = document.getElementById('transcript-find')?.closest('details');
    if (!details) return;
    details.open = true;
    requestAnimationFrame(() => document.getElementById('transcript-find')?.focus({ preventScroll: true }));
  };
  on(document, 'keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f' && !document.body.classList.contains('dialog-open') && document.getElementById('transcript-find')) {
      event.preventDefault();
      openFind();
    }
  });

  // Keyboard shortcut reference, with the switch for single-key shortcuts.
  const showShortcuts = () => {
    const off = singleKeysOff();
    toast([
      ...(off ? [tr('Single-key shortcuts are off.'), `${tr('Space')} · ${tr('Play')} / ${tr('Pause')}`] : [
        `${tr('Space')} / K · ${tr('Play')} / ${tr('Pause')}`,
        `J / L · 15 s`,
        `[ ] · ${tr('Playback speed')}`,
        `A · ${tr('Ask about this recording')}`,
      ]),
      `← → · 5 s (${tr('Shift')} 30 s)`,
      `Ctrl/⌘ F · ${tr('Find in transcript')}`,
    ].join('\n'), { action: { label: off ? tr('Turn on single-key shortcuts') : tr('Turn off single-key shortcuts'), onClick: () => {
      setSingleKeysOff(!off);
      const askButton = document.getElementById('open-ask-dock');
      if (off) askButton?.setAttribute('aria-keyshortcuts', 'A'); else askButton?.removeAttribute('aria-keyshortcuts');
      document.getElementById('player-shortcuts')?.focus();
      toast(off ? tr('Single-key shortcuts are on.') : tr('Single-key shortcuts are off.'));
    } } });
  };
  on(document.getElementById('player-shortcuts'), 'click', showShortcuts);
  if (singleKeysOff()) document.getElementById('open-ask-dock')?.removeAttribute('aria-keyshortcuts');

  // Shared design-system dialogs (CONVENTIONS: lp.openDialog/closeDialog on a
  // native <dialog class="dialog sheet-on-phone">), with a showModal fallback.
  const dialogModal = dialog => ({
    open(opener, focus) {
      if (window.lp?.openDialog) window.lp.openDialog(dialog, opener); else if (!dialog.open) dialog.showModal();
      if (focus) requestAnimationFrame(() => focus.focus());
    },
    close() { if (window.lp?.closeDialog) window.lp.closeDialog(dialog); else dialog.close(); },
  });
  function confirmSpeakerMerge(source, target, opener) {
    const dialog = document.getElementById('ws-merge-confirm');
    if (!dialog || dialog.open || signal.aborted) return Promise.resolve(false);
    $('[data-merge-message]', dialog).textContent = `${speakerLabel(source)} → ${speakerLabel(target)}`;
    dialog.returnValue = '';
    return new Promise(resolve => {
      const finish = () => {
        signal.removeEventListener('abort', cancel);
        dialog.removeEventListener('close', finish);
        resolve(!signal.aborted && dialog.returnValue === 'merge');
      };
      const cancel = () => { dialog.close(); finish(); };
      dialog.addEventListener('close', finish, { once: true });
      signal.addEventListener('abort', cancel, { once: true });
      dialogModal(dialog).open(opener);
    });
  }
  signal.addEventListener('abort', () => $$('dialog.ws-note-dialog[open], dialog.ws-name-speakers[open]').forEach(dialog => dialog.close()), { once: true });

  // Template chooser dialog for (re)generating notes.
  const noteBackdrop = document.getElementById('note-generate-backdrop');
  if (noteBackdrop) {
    const modal = dialogModal(noteBackdrop);
    const select = document.getElementById('note-template-select');
    const cards = $$('[data-template-card]', noteBackdrop);
    on(document, 'click', event => {
      const opener = event.target.closest('[data-open-note-dialog]');
      if (!opener || opener.disabled) return;
      const checked = noteBackdrop.querySelector('input[name="note-template-card"]:checked') || noteBackdrop.querySelector('input[name="note-template-card"]');
      modal.open(opener, checked);
    });
    on(document.getElementById('note-generate-cancel'), 'click', () => modal.close());
    on(noteBackdrop, 'change', event => {
      if (event.target.name !== 'note-template-card' || !select) return;
      select.value = event.target.value;
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    // Auto vs custom generation, and the provider privacy boundary of the
    // selected AI profile (principle 7: egress is visible before generating).
    const customBlock = $('[data-gen-custom]', noteBackdrop);
    const profileSelect = document.getElementById('note-profile-select');
    const boundary = $('[data-gen-boundary]', noteBackdrop);
    const labels = $('template[data-privacy-labels]', noteBackdrop)?.content;
    const syncMode = () => {
      const auto = noteBackdrop.querySelector('input[name="note-generate-mode"]:checked')?.value === 'auto';
      if (customBlock) customBlock.hidden = auto;
      if (auto && select) {
        select.value = 'auto';
        if (profileSelect) { profileSelect.value = ''; profileSelect.dispatchEvent(new Event('change', { bubbles: true })); }
      } else if (select) {
        const checked = noteBackdrop.querySelector('input[name="note-template-card"]:checked');
        if (checked) select.value = checked.value;
      }
    };
    const syncBoundary = () => {
      const option = profileSelect?.selectedOptions[0];
      if (!option || !boundary || !labels) return;
      const privacy = option.dataset.privacy || 'unknown';
      const badge = $('.ws-privacy', boundary);
      badge.className = `ws-privacy ws-privacy-${privacy}`;
      badge.textContent = labels.querySelector(`[data-label="${privacy}"]`)?.textContent || '';
      $('[data-gen-model]', boundary).textContent = option.dataset.model || '';
      $('[data-gen-note]', boundary).textContent = labels.querySelector(`[data-note="${privacy}"]`)?.textContent || '';
    };
    on(noteBackdrop, 'change', event => { if (event.target.name === 'note-generate-mode') syncMode(); });
    on(profileSelect, 'change', syncBoundary);
    syncMode();
    syncBoundary();
    on(document.getElementById('note-template-filter'), 'input', event => {
      const query = event.target.value.trim().toLocaleLowerCase();
      let shown = 0;
      cards.forEach(card => { const match = !query || card.dataset.search.includes(query); card.hidden = !match; shown += match ? 1 : 0; });
      const empty = $('[data-template-empty]', noteBackdrop);
      if (empty) empty.hidden = shown > 0;
    });
  }

  // ------------------------------------------------------ clipboard, menus
  async function writeClipboard(text) {
    try { await navigator.clipboard.writeText(text); return; } catch (_error) { /* fall back */ }
    const area = document.createElement('textarea');
    area.value = text; area.setAttribute('readonly', ''); area.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
    document.body.append(area); area.select();
    const copied = document.execCommand('copy');
    area.remove();
    if (!copied) throw new Error('clipboard unavailable');
  }
  on(document, 'click', async event => {
    const button = event.target.closest('[data-copy-segment]');
    if (!button) return;
    event.stopPropagation();
    const seg = button.closest('.seg');
    const text = seg.querySelector('.seg-text')?.textContent.trim() || '';
    const who = seg.querySelector('.who:not(.who-none) .who-name')?.textContent.trim();
    const time = seg.querySelector('.ts')?.textContent.trim();
    try { await writeClipboard(`${time ? `[${time}] ` : ''}${who ? `${who}: ` : ''}${text}`); toast(tr('Copied')); } catch (_error) { toast(tr('Copy failed'), { error: true }); }
  });

  on(document.getElementById('open-find-inline'), 'click', () => openFind());

  // Name speakers dialog: one field per voice with sample clips.
  const namesBackdrop = document.getElementById('name-speakers-backdrop');
  if (namesBackdrop) {
    const modal = dialogModal(namesBackdrop);
    const form = document.getElementById('name-speakers-form');
    $$('.swatch[data-spk]', namesBackdrop).forEach(swatch => { swatch.style.background = colorFor(swatch.dataset.spk); });
    on(document.getElementById('menu-name-speakers'), 'click', event => {
      event.currentTarget.closest('details')?.removeAttribute('open');
      $$('input', form).forEach(input => {
        input.value = state.speakers.get(input.name) || '';
        input.placeholder = anonymousSpeakerLabel(input.name);
        input.setAttribute('aria-label', `${tr('Display name for')} ${speakerLabel(input.name)}`);
      });
      modal.open(event.currentTarget, $('input', form));
    });
    on(document.getElementById('name-speakers-cancel'), 'click', () => modal.close());
    on(form, 'submit', async event => {
      event.preventDefault();
      if (form.dataset.busy === 'true') return;
      const status = document.getElementById('name-speakers-status');
      const changed = $$('input', form).filter(input => input.value.trim() !== (state.speakers.get(input.name) || ''));
      if (!changed.length) { modal.close(); return; }
      status.textContent = tr('Saving…');
      form.dataset.busy = 'true';
      namesBackdrop.dataset.busy = 'true';
      const submit = form.querySelector('[type=submit]');
      submit.disabled = true;
      try {
        await renameSpeakers(Object.fromEntries(changed.map(input => [input.name, input.value.trim()])));
        status.textContent = '';
        delete namesBackdrop.dataset.busy;
        modal.close();
        toast(tr('Speaker names saved'));
      } catch (error) { if (error.name !== 'AbortError') status.textContent = error.message || tr('Could not save'); }
      finally { delete form.dataset.busy; delete namesBackdrop.dataset.busy; submit.disabled = false; }
    });
  }

  // Custom speech settings (per-recording ASR language and speaker count).
  const speechForm = document.getElementById('speech-settings-form');
  if (speechForm) {
    const speechDialog = speechForm.closest('dialog');
    const status = document.getElementById('speech-settings-status');
    on(document.getElementById('menu-speech-settings'), 'click', event => event.currentTarget.closest('details')?.removeAttribute('open'));
    on(speechForm, 'submit', async event => {
      event.preventDefault();
      if (speechForm.dataset.busy === 'true') return;
      const data = new FormData(speechForm), mode = data.get('speaker_mode');
      const count = name => (data.get(name) ? Number(data.get(name)) : null);
      const body = { language: data.get('language') || null };
      if (mode === 'exact') body.num_speakers = count('num_speakers');
      if (mode === 'range') { body.min_speakers = count('min_speakers'); body.max_speakers = count('max_speakers'); }
      if (mode === 'range' && body.min_speakers && body.max_speakers && body.min_speakers > body.max_speakers) {
        status.textContent = tr('The minimum number of speakers cannot be more than the maximum.');
        speechForm.elements.min_speakers.focus();
        return;
      }
      const rebuild = event.submitter?.value === 'rebuild';
      speechForm.dataset.busy = 'true'; speechDialog.dataset.busy = 'true';
      status.textContent = tr('Saving…');
      try {
        const response = await fetch(`/api/files/${encodeURIComponent(speechForm.dataset.fileId)}/speech-settings`, { method: 'PUT', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body), signal });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : tr('Could not save'));
        const menuItem = document.getElementById('menu-speech-settings');
        const custom = Object.values(body).some(value => value !== null && value !== undefined);
        let chip = menuItem?.querySelector('.chip');
        if (menuItem && custom && !chip) { chip = document.createElement('span'); chip.className = 'chip'; chip.textContent = tr('Custom'); menuItem.append(' ', chip); }
        if (!custom) chip?.remove();
        if (rebuild) {
          let queued, result;
          try {
            queued = await fetch(`/file/${encodeURIComponent(speechForm.dataset.fileId)}/reprocess?force=true`, { method: 'POST', signal });
            result = await queued.text();
          } catch (error) {
            if (error.name === 'AbortError') throw error;
            throw new Error(tr('Speech settings saved. Could not confirm the rebuild. Check processing status before trying again.'));
          }
          const message = document.getElementById('reprocess-msg');
          if (!queued.ok) {
            // A proxy/worker failure can return an HTML error page. Keep it
            // out of the dialog and never report a rejected POST as success.
            const error = tr(queued.status === 409
              ? 'Speech settings saved. Rebuild was not started. Check processing status before trying again.'
              : 'Speech settings saved. Could not start the rebuild. Check processing status before trying again.');
            if (message) message.textContent = error;
            throw new Error(error);
          }
          if (message) message.innerHTML = result;
        }
        status.textContent = '';
        delete speechDialog.dataset.busy;
        if (window.lp?.closeDialog) window.lp.closeDialog(speechDialog); else speechDialog.close();
        toast(rebuild ? tr('Speech settings saved. Rebuilding this recording.') : tr('Speech settings saved. They apply on the next rebuild.'));
      } catch (error) { if (error.name !== 'AbortError') status.textContent = error.message || tr('Could not save'); }
      finally { delete speechForm.dataset.busy; delete speechDialog.dataset.busy; }
    });
  }

  // Template chooser categories.
  on(document, 'click', event => {
    const chip = event.target.closest('[data-template-category]');
    if (!chip) return;
    const category = chip.dataset.templateCategory;
    $$('[data-template-category]').forEach(item => item.setAttribute('aria-pressed', String(item === chip)));
    $$('[data-template-card]').forEach(card => { card.hidden = Boolean(category) && card.dataset.category !== category && card.querySelector('input').value !== 'auto'; });
  });

  // Notes outline rail (Plaud Web section TOC): one dash per heading of the
  // visible note, the current section highlighted, hover/focus reveals the
  // titles, and the rail can be collapsed (remembered per browser).
  const notesPanel = document.getElementById('recording-panel-notes');
  if (notesPanel) {
    const storageKey = 'localplaud:note-outline';
    let collapsed = false;
    try { collapsed = localStorage.getItem(storageKey) === 'collapsed'; } catch (_error) { /* storage unavailable */ }
    const column = document.createElement('div');
    column.className = 'ws-toc-col';
    const nav = document.createElement('nav');
    nav.className = 'ws-toc';
    nav.setAttribute('aria-label', tr('Note outline'));
    column.append(nav);
    notesPanel.append(column);
    let headings = [];
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'ws-toc-toggle';
    toggle.innerHTML = '<svg class="i i-sm" aria-hidden="true" focusable="false"><use href="#i-list-collapse"></use></svg>';
    const list = document.createElement('ol');
    list.className = 'ws-toc-list';
    // A word under the icon says what the dashes are.
    const caption = document.createElement('span');
    caption.className = 'ws-toc-caption';
    caption.setAttribute('aria-hidden', 'true');
    caption.textContent = tr('Sections');
    nav.append(toggle, caption, list);
    // The expanded outline opens below the note's own actions (edit, find,
    // more), never over them.
    const placeOutline = () => {
      const head = $('[data-note-panel]:not([hidden]) .ws-note-head', notesPanel)?.getBoundingClientRect();
      const base = nav.getBoundingClientRect().top;
      list.style.top = head && head.bottom > base + 34 && head.top < window.innerHeight ? `${Math.round(head.bottom - base + 8)}px` : '';
    };
    on(list, 'pointerenter', placeOutline);
    on(list, 'focusin', placeOutline);
    const applyCollapsed = () => {
      nav.classList.toggle('collapsed', collapsed);
      toggle.setAttribute('aria-expanded', String(!collapsed));
      toggle.setAttribute('aria-label', tr(collapsed ? 'Show note outline' : 'Hide note outline'));
      toggle.title = toggle.getAttribute('aria-label');
    };
    on(toggle, 'click', () => {
      collapsed = !collapsed;
      try { localStorage.setItem(storageKey, collapsed ? 'collapsed' : 'open'); } catch (_error) { /* storage unavailable */ }
      applyCollapsed();
    });
    const build = () => {
      const body = $('[data-note-panel]:not([hidden]) .md', notesPanel);
      headings = body ? $$('h1, h2, h3', body).filter(item => item.textContent.trim()) : [];
      column.hidden = headings.length < 2;
      list.replaceChildren(...headings.map((heading, index) => {
        const item = document.createElement('li');
        const link = document.createElement('button');
        link.type = 'button';
        link.dataset.level = heading.tagName.slice(1);
        link.dataset.index = String(index);
        link.innerHTML = '<span class="ws-toc-dash" aria-hidden="true"></span><span class="ws-toc-label"></span>';
        link.lastChild.textContent = heading.textContent.trim();
        link.setAttribute('aria-label', heading.textContent.trim());
        link.title = heading.textContent.trim();
        item.append(link);
        return item;
      }));
      highlight();
    };
    const highlight = () => {
      if (!headings.length || notesPanel.hidden) return;
      let current = 0;
      headings.forEach((heading, index) => { if (heading.getBoundingClientRect().top < 140) current = index; });
      $$('button[data-index]', list).forEach(link => {
        const here = Number(link.dataset.index) === current;
        link.classList.toggle('on', here);
        if (here) link.setAttribute('aria-current', 'location');
        else link.removeAttribute('aria-current');
      });
    };
    on(list, 'click', event => {
      const link = event.target.closest('button[data-index]');
      if (!link) return;
      const heading = headings[Number(link.dataset.index)];
      heading?.scrollIntoView({ block: 'start', behavior: scrollBehavior() });
      heading?.setAttribute('tabindex', '-1');
      heading?.focus({ preventScroll: true });
    });
    const scroller = document.querySelector('.recording-pane');
    let ticking = false;
    const onScroll = () => { if (ticking) return; ticking = true; requestAnimationFrame(() => { ticking = false; highlight(); }); };
    on(scroller, 'scroll', onScroll, { passive: true });
    on(window, 'scroll', onScroll, { passive: true });
    const watcher = new MutationObserver(build);
    [notesPanel, ...$$('[data-note-panel]', notesPanel)].forEach(target => watcher.observe(target, { attributes: true, attributeFilter: ['hidden'] }));
    signal.addEventListener('abort', () => watcher.disconnect(), { once: true });
    state.refreshNoteOutline = build;
    applyCollapsed();
    build();
  }

  // The reading title already names the recording. Keep a distinct note heading,
  // but avoid repeating the same title and consuming the phone's first screen.
  function hideRepeatedNoteTitle(prose) {
    const normalize = value => String(value || '').trim().replace(/\s+/g, ' ');
    const heading = prose.firstElementChild;
    if (heading?.tagName === 'H1' && normalize(heading.textContent) === normalize(cfg.title)) heading.hidden = true;
  }
  $$('[data-generated-note-prose], [data-workspace-note-body]').forEach(hideRepeatedNoteTitle);

  // ------------------------------------------------ chapter outline (Sources)
  // API chapters use milliseconds. Keep generation/recovery controls visible
  // when no artifact exists; only an available outline replaces the phone's
  // inline transcript preview.
  function chapterAt(seconds) {
    let found = null;
    for (const chapter of outline.chapters) { if (chapter.start <= seconds) found = chapter; else break; }
    return found;
  }
  function updateChrome(seconds) {
    const paused = !player || player.paused;
    $$('[data-m-time]').forEach(node => { node.textContent = paused && !seconds ? stamp(Number(cfg.durationSeconds || 0)) : stamp(seconds); });
    $$('[data-m-play]').forEach(button => {
      button.setAttribute('aria-label', tr(paused ? 'Play' : 'Pause'));
      setIcon(button.querySelector('.i, .nav-icon'), paused ? 'play' : 'pause');
    });
    const chapter = chapterAt(seconds);
    const title = chapter ? chapter.title : '';
    if (chapterNow.textContent !== title) chapterNow.textContent = title;
    $$('[data-chapter-title]').forEach(node => { if (node.textContent !== title) node.textContent = title; });
    $$('[data-outline-list] button[data-seek]').forEach(button => button.classList.toggle('on', chapter !== null && Number(button.dataset.seek) === chapter.start));
  }
  let outlineTimer;
  let outlinePayload;
  let outlineBusy = false;
  let outlineLoadSequence = 0;
  const outlineStatus = $('[data-outline-status]');
  const outlineGenerate = $('[data-outline-generate]');
  const outlineMethod = $('[data-outline-method]');
  const outlineRefresh = $('[data-outline-refresh]');
  function outlineProvider() {
    const node = $('[data-outline-provider]');
    if (!node) return;
    const model = outlinePayload?.generation?.selection;
    node.textContent = outlineMethod?.value === 'time_slices'
      ? tr('Time sections are generated locally without a model.')
      : [tr('Uses this recording’s configured provider and quota.'), model?.provider_type, model?.model, model?.execution_target, model?.data_egress].filter(Boolean).join(' · ');
  }
  const renderOutline = data => {
    if (!outlineSection) return;
    outlinePayload = data;
    const stale = Boolean(data.stale);
    outline.chapters = (data.chapters || [])
      .map(item => ({ start: Number(item.start_ms) / 1000, end: Number(item.end_ms) / 1000, title: String(item.title || '').trim() }))
      .filter(item => Number.isFinite(item.start) && item.start >= 0 && item.end > item.start && item.title)
      .sort((a, b) => a.start - b.start);
    const list = $('[data-outline-list]', outlineSection);
    list.replaceChildren(...outline.chapters.map(chapter => {
      const item = document.createElement('li');
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.seek = String(chapter.start);
      button.innerHTML = '<span class="ws-outline-time"></span><span class="ws-outline-title"></span>';
      button.firstChild.textContent = stamp(chapter.start);
      button.lastChild.textContent = chapter.title;
      item.append(button);
      return item;
    }));
    const busy = ['pending', 'running'].includes(data.status);
    // Phones fold the empty outline's method picker behind one button, so the
    // transcript is not pushed a screen down on first visit.
    outlineSection.toggleAttribute('data-empty', !outline.chapters.length && !busy && data.status !== 'failed');
    outlineBusy = busy;
    outlineSection.setAttribute('aria-busy', String(busy));
    // Only progress and failure are announced; the resting state ("no outline
    // yet", "topic chapters") is not news after every transcript edit.
    outlineStatus.setAttribute('aria-live', busy || data.status === 'failed' ? 'polite' : 'off');
    outlineStatus.textContent = busy ? tr('Generating outline…') : data.status === 'failed'
      ? tr('Outline failed. Your transcript and notes are still available.')
      : stale ? tr('Outline is out of date after transcript edits.')
      : outline.chapters.length ? (data.method === 'time_slices' ? tr('Time sections · no AI') : tr('Topic chapters'))
      : tr('No outline yet. Choose a method to generate one.');
    const llmOption = outlineMethod.querySelector('[value="llm"]');
    if (llmOption) llmOption.disabled = !data.generation?.llm_available;
    if (llmOption?.disabled && outlineMethod.value === 'llm') outlineMethod.value = 'time_slices';
    outlineGenerate.disabled = busy;
    outlineMethod.disabled = busy;
    outlineGenerate.textContent = tr(outline.chapters.length ? 'Regenerate outline' : 'Generate outline');
    outlineRefresh.hidden = true;
    const provenance = data.provenance;
    const prov = $('[data-outline-provenance]', outlineSection);
    if (prov) prov.textContent = provenance ? [provenance.provider, provenance.model, `${tr('Revision')} ${provenance.revision}`].filter(Boolean).join(' · ') : '';
    transcriptPanel?.classList.toggle('ws-has-outline', outline.chapters.length > 0);
    $('[data-transcript-expand]', outlineSection).hidden = !outline.chapters.length;
    outlineProvider();
    if (player) updateChrome(player.currentTime);
    clearTimeout(outlineTimer);
    if (busy) outlineTimer = setTimeout(loadOutline, 3000);
  };
  state.renderOutline = renderOutline;
  async function loadOutline() {
    if (!outlineSection || signal.aborted) return;
    const sequence = ++outlineLoadSequence;
    clearTimeout(outlineTimer);
    try {
      const response = await fetch(`/api/files/${encodeURIComponent(cfg.fileId)}/outline`, { signal, headers: { accept: 'application/json' }, cache: 'no-store' });
      if (!response.ok) throw new Error('outline unavailable');
      const data = await response.json();
      if (sequence !== outlineLoadSequence || signal.aborted) return;
      renderOutline(data);
    } catch (_error) {
      if (signal.aborted || sequence !== outlineLoadSequence) return;
      outlineStatus.textContent = tr('Could not load outline. Retry to check its status.');
      outlineRefresh.hidden = false;
      outlineGenerate.disabled = true;
    }
  }
  on(outlineRefresh, 'click', loadOutline);
  on($('[data-outline-reveal]'), 'click', event => {
    outlineSection?.classList.add('ws-outline-open');
    event.currentTarget.setAttribute('aria-expanded', 'true');
    outlineMethod?.focus();
  });
  on(outlineMethod, 'change', outlineProvider);
  on(outlineGenerate, 'click', async () => {
    if (outlineBusy) return;
    outlineBusy = true;
    outlineGenerate.disabled = true;
    outlineMethod.disabled = true;
    outlineStatus.textContent = tr('Generating outline…');
    try {
      const response = await fetch(`/api/files/${encodeURIComponent(cfg.fileId)}/outline/regenerate`, {
        method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ method: outlineMethod.value }),
      });
      if (!response.ok) throw new Error('outline request failed');
      await loadOutline();
    } catch (_error) {
      if (signal.aborted) return;
      outlineStatus.textContent = tr('Could not start outline. Check its status before retrying.');
      outlineRefresh.hidden = false;
    }
  });
  signal.addEventListener('abort', () => clearTimeout(outlineTimer), { once: true });
  loadOutline();

  // Phone inline player + full-screen transcript (Plaud app "expand").
  on(document, 'click', event => {
    if (event.target.closest('[data-m-play]')) {
      if (!player) return;
      if (player.paused) player.play().catch(() => {}); else player.pause();
      return;
    }
    if (event.target.closest('[data-transcript-expand]')) { setTranscriptFull(true); return; }
    if (event.target.closest('[data-transcript-collapse]')) setTranscriptFull(false);
  });
  function setTranscriptFull(full) {
    if (!transcriptPanel) return;
    if (full) collapseInlinePlayer?.();
    transcriptPanel.classList.toggle('ws-full', full);
    document.body.classList.toggle('ws-transcript-full', full);
    const card = $('[data-chapter-card]', transcriptPanel);
    if (card) card.hidden = !full;
    if (full) {
      following = true;
      $('[data-transcript-collapse]', transcriptPanel)?.focus({ preventScroll: true });
      const at = player ? player.currentTime : 0;
      ensureLoaded(at).then(() => setTimeout(() => {
        if (signal.aborted || !transcriptPanel.classList.contains('ws-full')) return;
        updateActive(at);
        if (activeSegment) scrollToSegment(activeSegment, true); else transcriptPanel.scrollTop = 0;
      }, 60));
    } else {
      $('[data-transcript-expand]', transcriptPanel)?.focus();
    }
  }
  on(document, 'keydown', event => {
    if (event.key === 'Escape' && transcriptPanel?.classList.contains('ws-full') && !document.body.classList.contains('dialog-open')) { event.preventDefault(); setTranscriptFull(false); }
  });
  signal.addEventListener('abort', () => document.body.classList.remove('ws-transcript-full'), { once: true });

  // Phone header switch (Sources | Notes) and the note picker ("Summary ⌄").
  const shell = document.querySelector('.recording-shell');
  const noteTabs = () => $$('.tabs > button[data-note-target], #recording-tab-mindmap');
  // The note the reader last had open, even while Sources or Ask is showing
  // (switching panels clears the tab row's highlight from note tabs).
  const currentNoteTab = () => {
    const visible = $('#recording-panel-notes [data-note-panel]:not([hidden])');
    return (visible && $(`.tabs > button[data-note-target="${CSS.escape(visible.dataset.notePanel)}"]`)) || $('.tabs > button[data-note-target].on');
  };
  const syncSwitch = () => {
    const panel = shell?.dataset.activePanel || 'transcript';
    if (panel !== 'transcript') collapseInlinePlayer?.();
    if (panel === 'ask') return;
    $$('[data-m-switch]').forEach(button => button.setAttribute('aria-pressed', String((button.dataset.mSwitch === 'transcript') === (panel === 'transcript'))));
    const active = panel === 'mindmap' ? document.getElementById('recording-tab-mindmap') : currentNoteTab();
    const label = $('[data-note-picker-label]');
    if (label && active) label.textContent = active.textContent.trim();
    // Phones: the header names the note being read (or the one the reader
    // returns to from the transcript), so the control keeps one name.
    const notesSwitch = $('[data-m-switch="notes"]');
    if (notesSwitch) {
      const name = noteTabs().length > 1 && active ? active.textContent.trim() : '';
      let text = $('.ws-m-switch-name', notesSwitch);
      if (!text) {
        notesSwitch.dataset.label = notesSwitch.textContent.trim();
        text = document.createElement('span');
        text.className = 'ws-m-switch-name';
        notesSwitch.replaceChildren(text);
      }
      text.textContent = name || notesSwitch.dataset.label;
      if (name) notesSwitch.setAttribute('aria-label', `${notesSwitch.dataset.label}: ${name}`);
      else notesSwitch.removeAttribute('aria-label');
    }
    if (panel !== 'transcript') setTranscriptFull(false);
  };
  if (shell) {
    const switchWatcher = new MutationObserver(syncSwitch);
    switchWatcher.observe(shell, { attributes: true, attributeFilter: ['data-active-panel'] });
    signal.addEventListener('abort', () => switchWatcher.disconnect(), { once: true });
  }
  on(document, 'click', event => {
    const target = event.target.closest('[data-m-switch]');
    if (!target) return;
    if (target.dataset.mSwitch === 'transcript') document.getElementById('recording-tab-transcript')?.click();
    else if (['notes', 'mindmap'].includes(shell?.dataset.activePanel) && pickerMenu && noteTabs().length > 1) {
      // Already reading notes: "Notes" switches between them from anywhere in
      // a long note, without scrolling back up to the picker.
      pickerOpener = target;
      setPicker(pickerMenu.hidden, { top: true });
    }
    else (currentNoteTab() || $('.tabs > button[data-note-target]') || document.getElementById('recording-tab-notes'))?.click();
  });
  const pickerButton = $('[data-note-picker]');
  const pickerMenu = document.getElementById('ws-note-picker-menu');
  // The menu is a sheet over the whole workspace; it lives outside the notes
  // panel so it still opens while the mind map (or another view) hides that panel.
  if (pickerMenu && shell && pickerMenu.parentElement !== shell) shell.append(pickerMenu);
  let pickerOpener = null;
  // Focus goes back to whichever switcher is on screen (phones hide the
  // in-page picker button behind the header's).
  const pickerReturn = () => [pickerOpener, pickerButton, $('[data-m-switch="notes"]')].find(item => item?.getClientRects().length);
  const syncNotesSwitchPopup = () => {
    const notesSwitch = $('[data-m-switch="notes"]');
    if (!notesSwitch) return;
    const picks = ['notes', 'mindmap'].includes(shell?.dataset.activePanel) && pickerMenu && noteTabs().length > 1;
    if (picks) { notesSwitch.setAttribute('aria-haspopup', 'menu'); notesSwitch.setAttribute('aria-controls', 'ws-note-picker-menu'); notesSwitch.setAttribute('aria-expanded', 'false'); }
    else ['aria-haspopup', 'aria-controls', 'aria-expanded'].forEach(name => notesSwitch.removeAttribute(name));
    notesSwitch.classList.toggle('ws-m-switch-picks', Boolean(picks));
  };
  if (shell) {
    const popupWatcher = new MutationObserver(syncNotesSwitchPopup);
    popupWatcher.observe(shell, { attributes: true, attributeFilter: ['data-active-panel'] });
    signal.addEventListener('abort', () => popupWatcher.disconnect(), { once: true });
  }
  syncNotesSwitchPopup();
  const setPicker = (open, { top = false, then = null } = {}) => {
    if (!pickerMenu) return;
    // On phones the picker is a sheet over the page: Back closes it.
    if (!open) dropOverlay('picker', then);
    else if (phone.matches && pickerMenu.hidden) pushOverlay('picker', () => setPicker(false));
    const notesSwitch = $('[data-m-switch="notes"]');
    if (notesSwitch?.hasAttribute('aria-haspopup')) notesSwitch.setAttribute('aria-expanded', String(Boolean(open && top)));
    if (open && !top) pickerOpener = null;
    if (open) {
      const current = shell?.dataset.activePanel === 'mindmap' ? document.getElementById('recording-tab-mindmap') : currentNoteTab();
      pickerMenu.replaceChildren(...noteTabs().map(tab => {
        const item = document.createElement('button');
        item.type = 'button';
        item.setAttribute('role', 'menuitemradio');
        item.setAttribute('aria-checked', String(tab === current));
        item.dataset.pickTab = tab.id || '';
        item.textContent = tab.textContent.trim();
        // Read the opener first: the tab's own click closes the menu as an
        // outside click and forgets it.
        item.addEventListener('click', () => { const back = pickerReturn(); setPicker(false, { then: () => { tab.click(); back?.focus(); } }); });
        return item;
      }));
      // Sections of the open note: phones have no outline rail beside it.
      const headings = shell?.dataset.activePanel === 'notes' ? $$('h2, h3', $('#recording-panel-notes [data-note-panel]:not([hidden]) .md') || document.createElement('div')) : [];
      if (headings.length > 1) {
        const caption = document.createElement('div');
        caption.className = 'ws-note-picker-caption';
        caption.setAttribute('role', 'presentation');
        caption.textContent = tr('Sections');
        // The section being read is marked, so the list also says where you are.
        const top = readingTop() + 8;
        const here = headings.reduce((found, heading) => (heading.getBoundingClientRect().top <= top ? heading : found), headings[0]);
        pickerMenu.append(caption, ...headings.map(heading => {
          const item = document.createElement('button');
          item.type = 'button';
          item.setAttribute('role', 'menuitem');
          item.className = `ws-note-picker-section ws-note-picker-${heading.tagName.toLowerCase()}`;
          item.textContent = heading.textContent.trim();
          if (heading === here) { item.setAttribute('aria-current', 'location'); item.classList.add('is-current'); }
          // Note blocks are never given attributes (the editor compares their
          // HTML), so focus returns to the opener rather than the heading.
          item.addEventListener('click', () => {
            const back = pickerReturn();
            setPicker(false, { then: () => {
              back?.focus({ preventScroll: true });
              scrollBlockTo(heading, 12);
              recordPosition();
            } });
          });
          return item;
        }));
      }
      // Phones fold the "+" pill into this menu instead of giving it a row.
      const generate = $('.ws-m-add [data-open-note-generation]');
      if (generate && phone.matches) {
        const item = document.createElement('button');
        item.type = 'button';
        item.setAttribute('role', 'menuitem');
        item.className = 'ws-note-picker-generate';
        item.textContent = tr('Generate AI note');
        item.addEventListener('click', () => setPicker(false, { then: () => generate.click() }));
        pickerMenu.append(item);
      }
    }
    // Arrow keys move between items; Tab leaves the menu (and closes it).
    // (Roving tabindex: the item that holds focus is the menu's one tab stop.)
    $$('button', pickerMenu).forEach(item => { item.tabIndex = -1; });
    const entry = $('[aria-checked="true"]', pickerMenu) || $('button', pickerMenu);
    if (entry) entry.tabIndex = 0;
    pickerMenu.hidden = !open;
    pickerButton.setAttribute('aria-expanded', String(open && !top));
    if (!open) pickerOpener = null;
    if (open) requestAnimationFrame(() => entry?.focus());
  };
  on(pickerMenu, 'focusin', event => {
    const item = event.target.closest?.('button');
    if (!item) return;
    $$('button', pickerMenu).forEach(other => { other.tabIndex = other === item ? 0 : -1; });
  });
  on(pickerButton, 'click', event => { event.stopPropagation(); setPicker(pickerMenu.hidden); });
  on(document, 'click', event => { if (pickerMenu && !pickerMenu.hidden && !event.target.closest('.ws-note-picker, #ws-note-picker-menu, [data-m-switch="notes"]')) setPicker(false); });
  on(pickerMenu, 'keydown', event => {
    const items = $$('button', pickerMenu), index = items.indexOf(document.activeElement);
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') { event.preventDefault(); items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.focus(); }
    else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); const back = pickerReturn(); setPicker(false); back?.focus(); }
  });
  // Tabbing out of the open menu closes it, like any other menu. (A pointer
  // that drops focus has no relatedTarget; the document click handler covers it.)
  on(pickerMenu, 'focusout', event => {
    const next = event.relatedTarget;
    if (pickerMenu.hidden || !next || pickerMenu.contains(next) || next.closest('.ws-note-picker, [data-m-switch="notes"]')) return;
    setPicker(false);
  });
  syncSwitch();

  // ------------------------------------------- reading position per view
  // Notes, Sources, Mind map and Ask share one scroll container. Remember where
  // the reader was in each view (each note separately) by the block at the top
  // of the reading area, so leaving to check the transcript and coming back —
  // by tab, phone switch, Back, or the "Back to note" button — lands on the
  // same passage even after the layout reflowed (Ask dock, font size).
  const pane = $('.recording-pane');
  const scroller = () => {
    if (pane && pane.scrollHeight > pane.clientHeight + 1 && /(auto|scroll)/.test(getComputedStyle(pane).overflowY)) return pane;
    return document.scrollingElement || document.documentElement;
  };
  const visibleNote = () => $('#recording-panel-notes [data-note-panel]:not([hidden])');
  const viewKey = () => {
    const panel = shell?.dataset.activePanel || 'transcript';
    return panel === 'notes' ? `notes:${visibleNote()?.dataset.notePanel || ''}` : panel;
  };
  const viewRoot = key => (key.startsWith('notes:') ? visibleNote() : document.getElementById(`recording-panel-${key}`));
  const blockSelector = key => (key === 'transcript' ? '.seg[data-start]' : key.startsWith('notes:') ? '.md > :not(ul,ol), .md li' : '');
  // Bottom edge of whatever sticky chrome covers the top of the reading area.
  const readingTop = ({ pinned = true } = {}) => {
    const box = scroller() === pane ? pane.getBoundingClientRect().top : 0;
    let top = box;
    // Measure sticky chrome where it rests once the content scrolls under it,
    // so positions are the same before and after it becomes stuck.
    $$('.ws-tabrow, .ws-topbar, .transcript-toolbar').forEach(element => {
      if (!element.getClientRects().length || element.closest('[hidden]')) return;
      const style = getComputedStyle(element);
      if (style.position !== 'sticky' || style.top === 'auto') return;
      top = Math.max(top, box + (parseFloat(style.top) || 0) + element.getBoundingClientRect().height);
    });
    // A note's out-of-date strip is pinned just under that chrome.
    shell?.style.setProperty('--ws-stick', `${Math.round(top - box)}px`);
    const strip = $('#recording-panel-notes:not([hidden]) [data-note-panel]:not([hidden]) [data-note-stale]:not([hidden]):not(.is-unpinned)');
    if (pinned && strip?.getClientRects().length) top += strip.getBoundingClientRect().height;
    return top;
  };
  const positions = new Map();
  let currentView = viewKey(), restoringUntil = 0;
  const anchorFor = key => {
    const root = viewRoot(key), selector = blockSelector(key);
    if (!root || !selector) return null;
    const top = readingTop();
    const block = $$(selector, root).find(element => element.getClientRects().length && element.getBoundingClientRect().bottom > top + 4);
    return block ? { block, offset: block.getBoundingClientRect().top - top } : null;
  };
  readingTop();
  on(window, 'resize', () => readingTop());
  // Scroll events during a restore are ignored (they would record a place
  // mid-move); an explicit call after a jump (a chapter, a return) always
  // records, so switching away and back lands on that jump.
  const recordPosition = ({ fromScroll = false } = {}) => {
    if (fromScroll && Date.now() < restoringUntil) return;
    positions.set(currentView, { scrollTop: scroller().scrollTop, anchor: anchorFor(currentView) });
  };
  let recordFrame = 0;
  const onScroll = () => { if (!recordFrame) recordFrame = requestAnimationFrame(() => { recordFrame = 0; recordPosition({ fromScroll: true }); }); };
  on(window, 'scroll', onScroll, { passive: true });
  on(pane, 'scroll', onScroll, { passive: true });
  // Phones: the pinned Ask entry tucks away while reading down a long note or
  // transcript and returns on any upward scroll or at the end, so large text
  // keeps a usable reading area.
  const askPin = $('.ws-ask-pin');
  let pinY = scroller().scrollTop;
  const tuckAskPin = () => {
    if (!askPin) return;
    const box = scroller(), y = box.scrollTop;
    const atEnd = y + box.clientHeight >= box.scrollHeight - 80;
    if (!phone.matches || atEnd || y < 40 || y < pinY - 12 || askPin.matches(':focus-visible')) askPin.classList.remove('ws-ask-pin-tucked');
    else if (y > pinY + 24) askPin.classList.add('ws-ask-pin-tucked');
    else return;
    pinY = y;
  };
  on(window, 'scroll', tuckAskPin, { passive: true });
  on(pane, 'scroll', tuckAskPin, { passive: true });
  const scrollBy = delta => {
    if (Math.abs(delta) < 1) return;
    restoringUntil = Date.now() + 160;
    scroller().scrollTop += delta;
  };
  const scrollBlockTo = (block, offset) => scrollBy(block.getBoundingClientRect().top - readingTop() - offset);
  // First visit: start at the top of the view instead of wherever the
  // previous view happened to be scrolled.
  const showViewStart = key => {
    const root = viewRoot(key);
    if (!root) return;
    // (The panel's first child can be its sticky toolbar, which never scrolls
    // off; measure the first real block instead, so no line starts cut off.)
    const selector = blockSelector(key);
    const first = !key.startsWith('notes:') && selector && $$(selector, root).find(element => element.getClientRects().length);
    const start = first || (key.startsWith('notes:') ? root : root.firstElementChild) || root;
    const top = start.getBoundingClientRect().top - readingTop();
    // The mind map opens at its very top: when only the short recording
    // header sits above it, show that whole page head rather than a sliver.
    // Phones: the map starts right under the tabs (the title is already in
    // the header bar), so the map, not the page head, fills the screen.
    if (key === 'mindmap' && phone.matches) { scrollBy(top - 4); return; }
    if (key === 'mindmap' && top < 0 && scroller().scrollTop + top < window.innerHeight / 2) { scrollBy(-scroller().scrollTop); return; }
    if (top < 0) scrollBy(top - 8);
  };
  const restorePosition = key => {
    const saved = positions.get(key);
    if (saved?.anchor?.block.isConnected && saved.anchor.block.getClientRects().length) scrollBlockTo(saved.anchor.block, saved.anchor.offset);
    else if (saved) { restoringUntil = Date.now() + 160; scroller().scrollTop = saved.scrollTop; }
    else showViewStart(key);
    if (key === 'transcript' && !saved && player && !player.paused && following && activeSegment) scrollToSegment(activeSegment, true);
  };
  const onViewChange = () => {
    const key = viewKey();
    if (key === currentView) return;
    currentView = key;
    restorePosition(key);
    hideSourceHint();
    if (key.startsWith('notes:')) setReturnTarget(null);
  };
  if (shell) {
    const viewWatcher = new MutationObserver(onViewChange);
    viewWatcher.observe(shell, { attributes: true, attributeFilter: ['data-active-panel'] });
    $$('#recording-panel-notes [data-note-panel]').forEach(panel => viewWatcher.observe(panel, { attributes: true, attributeFilter: ['hidden'] }));
    // Opening or closing the Ask dock rewraps the text; keep the same passage in view.
    const layout = $('.recording-workspace-layout');
    const layoutWatcher = new MutationObserver(() => {
      const saved = positions.get(currentView);
      if (saved?.anchor?.block.isConnected) requestAnimationFrame(() => scrollBlockTo(saved.anchor.block, saved.anchor.offset));
    });
    if (layout) layoutWatcher.observe(layout, { attributes: true, attributeFilter: ['class'] });
    signal.addEventListener('abort', () => { viewWatcher.disconnect(); layoutWatcher.disconnect(); }, { once: true });
  }

  // ------------------------------------------- note passage -> transcript
  // Generated notes carry no stored citations. "Find in transcript" ranks the
  // transcript paragraphs that read most like the passage (server-side lexical
  // match), so the reader can play or open the likely origin and come back.
  const sourceStrings = JSON.parse($('#ws-source-strings')?.textContent || 'null');
  const sourceHint = $('[data-source-hint]');
  const sourceDialog = document.getElementById('ws-source-dialog');
  const returnButton = $('[data-return-note]');
  const NOTE_BLOCKS = 'li, p, blockquote, td, th';
  let hintBlock = null, hintHovered = false, returnTarget = null;
  // Phones: Ask covers the page. After a citation and "Back to Ask", closing
  // Ask lands on the note passage it was opened from, not the transcript.
  let askNotePlace = null, askOpenedFrom = null, leavingAskForCitation = false;
  // (Measured as Ask opens: on phones Ask then becomes the active view.)
  on(document, 'click', event => {
    if (!event.target.closest?.('#open-ask-dock')) return;
    const key = viewKey(), anchor = key.startsWith('notes:') ? anchorFor(key) : null;
    askOpenedFrom = anchor ? { block: anchor.block, offset: anchor.offset, target: visibleNote()?.dataset.notePanel, name: currentNoteTab()?.textContent.trim() || '' } : null;
  }, { capture: true });
  // The where-you-are row (top of the player) holds the next step for the
  // current place: find the selected note passage, go back to the note or
  // Ask, back to the playing paragraph, regenerate a stale note.
  const focusRow = document.getElementById('ws-focus');
  if (focusRow) {
    const adopt = (element, view) => {
      if (!element) return;
      element.classList.add('ws-focus-item');
      element.dataset.focusFor = view;
      focusRow.append(element);
    };
    adopt(sourceHint, 'notes');
    adopt(returnButton, 'transcript');
    adopt(followPill, 'transcript');
    on($('[data-focus-notice-close]', focusRow), 'click', () => hideNotice());
    const watch = new MutationObserver(syncFocusRow);
    watch.observe(focusRow, { subtree: true, attributes: true, attributeFilter: ['hidden'] });
    ['recording-panel-transcript', 'recording-panel-notes', 'recording-panel-mindmap', 'recording-panel-ask'].forEach(id => {
      const panel = document.getElementById(id);
      if (panel) watch.observe(panel, { attributes: true, attributeFilter: ['hidden'] });
    });
    $$('#recording-panel-notes .note-panel').forEach(panel => watch.observe(panel, { attributes: true, attributeFilter: ['hidden'] }));
    signal.addEventListener('abort', () => watch.disconnect(), { once: true });
    syncFocusRow();
  }
  const noteBlockFrom = node => {
    const element = node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement;
    const block = element?.closest?.(NOTE_BLOCKS);
    const body = block?.closest('#recording-panel-notes .note-panel:not([hidden]) .md');
    return body && !body.closest('[hidden]') ? block : null;
  };
  const blockText = block => {
    const copy = block.cloneNode(true);
    copy.querySelectorAll('ul, ol, input, .ws-source-hint').forEach(node => node.remove());
    return copy.textContent.replace(/\s+/g, ' ').trim();
  };
  // The passage being pointed at (tap, click or arrow keys) is marked with a
  // CSS highlight, so the note's own markup never changes.
  const readMarks = window.CSS?.highlights && typeof Highlight === 'function' ? CSS.highlights : null;
  const readBlocks = body => [...body.querySelectorAll(NOTE_BLOCKS)]
    .filter(block => !block.querySelector(':scope > p, :scope > blockquote') && blockText(block).length >= 4 && block.getClientRects().length);
  const markRead = block => {
    if (!readMarks) return;
    if (!block) { readMarks.delete('note-read-cursor'); return; }
    const range = document.createRange();
    range.selectNodeContents(block);
    readMarks.set('note-read-cursor', new Highlight(range));
  };
  function hideSourceHint() {
    if (!sourceHint || sourceHint.hidden) return;
    // Keep it while its dialog is open: closing the dialog returns focus here.
    if (sourceHint.contains(document.activeElement) || sourceDialog?.open) return;
    sourceHint.hidden = true;
    hintBlock = null;
    markRead(null);
  }
  const visibleBottom = () => {
    const viewport = window.visualViewport;
    const bottom = viewport ? viewport.offsetTop + viewport.height : window.innerHeight;
    const bar = document.getElementById('persistent-player');
    return Math.min(bottom, bar?.getClientRects().length ? bar.getBoundingClientRect().top : bottom);
  };
  // A control reached with the keyboard is never left hidden under the
  // player or the sticky chrome above the text (WCAG 2.4.11).
  const keepFocusClear = (target = document.activeElement) => {
    if (!(target instanceof Element) || target.tabIndex < 0 || !target.matches(':focus-visible')) return;
    if (!shell?.contains(target) || target.closest('#persistent-player, .ws-tabrow, .ws-topbar, .transcript-toolbar, #ws-focus, [role="dialog"], .ask-dock, dialog')) return;
    const rect = target.getBoundingClientRect();
    const floor = visibleBottom() - 8, ceil = readingTop() + 4;
    if (!rect.height || rect.height > (floor - ceil) / 2) return;
    if (rect.bottom > floor) scrollBy(rect.bottom - floor);
    else if (rect.top < ceil) scrollBy(rect.top - ceil);
  };
  on(document, 'focusin', event => requestAnimationFrame(() => keepFocusClear(event.target)));
  // The player grows when the where-you-are row says something: keep the
  // focused control clear of it then too.
  if (playerBar && 'ResizeObserver' in window) {
    const watcher = new ResizeObserver(() => requestAnimationFrame(() => keepFocusClear()));
    watcher.observe(playerBar);
    signal.addEventListener('abort', () => watcher.disconnect(), { once: true });
  }
  // The selected passage is named in the where-you-are row with its next
  // step (find where it was said); the note text itself is never covered.
  const placeSourceHint = block => {
    if (!sourceHint || !block) return;
    const text = blockText(block);
    if (text.length < 4) { hideSourceHint(); return; }
    hintBlock = block;
    sourceHint.setAttribute('aria-label', `${sourceStrings.hint_label}: ${text.slice(0, 80)}`);
    const quote = $('[data-source-hint-quote]', sourceHint);
    if (quote) quote.textContent = text;
    sourceHint.hidden = false;
    syncFocusRow();
    // The row grows the player: keep the passage clear of it (short screens,
    // large text), never under the sticky header.
    requestAnimationFrame(() => {
      if (sourceHint.hidden || hintBlock !== block) return;
      const box = block.getBoundingClientRect(), floor = visibleBottom() - 8;
      if (box.bottom > floor) scrollBy(Math.min(box.bottom - floor, Math.max(0, box.top - readingTop() - 8)));
    });
  };
  if (sourceHint && sourceStrings) {
    // Keyboard and touch: the block that holds the caret.
    let tappedAt = 0;
    on(document, 'selectionchange', () => {
      const selection = document.getSelection();
      const block = selection?.rangeCount ? noteBlockFrom(selection.anchorNode) : null;
      if (block) { if (block !== hintBlock) placeSourceHint(block); return; }
      if (!hintHovered && !sourceHint.matches(':focus') && performance.now() - tappedAt > 600) hideSourceHint();
    });
    // Notes are read-only until Edit: a click or tap leaves no caret, so the
    // clicked block itself is the passage to find.
    on(document, 'click', event => {
      if (event.target.closest?.('a[href], button, input, [data-source-hint]')) return;
      const block = noteBlockFrom(event.target);
      if (!block || block.closest('.md')?.isContentEditable) return;
      tappedAt = performance.now();
      placeSourceHint(block);
      markRead(block);
    });
    // Keyboard reading: with a note focused (not editing), Up/Down step
    // through its passages and Enter finds the current one in the transcript.
    on(document, 'keydown', event => {
      const body = event.target.closest?.('#recording-panel-notes .md');
      if (!body || body.isContentEditable || event.target !== body || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === 'Enter') {
        if (!hintBlock || !body.contains(hintBlock)) return;
        event.preventDefault();
        openSourceDialog(hintBlock);
        return;
      }
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
      const blocks = readBlocks(body);
      if (!blocks.length) return;
      event.preventDefault();
      const index = blocks.indexOf(hintBlock);
      const next = index < 0
        ? (event.key === 'ArrowDown' ? blocks.find(block => block.getBoundingClientRect().bottom > readingTop()) || blocks[0] : blocks[blocks.length - 1])
        : blocks[Math.min(blocks.length - 1, Math.max(0, index + (event.key === 'ArrowDown' ? 1 : -1)))];
      next.scrollIntoView({ block: 'nearest' });
      const box = next.getBoundingClientRect();
      if (box.top < readingTop()) scroller().scrollBy(0, box.top - readingTop() - 8);
      else if (box.bottom > visibleBottom() - 24) scroller().scrollBy(0, box.bottom - visibleBottom() + 32);
      tappedAt = performance.now();
      placeSourceHint(next);
      markRead(next);
      announcePassage(next);
    });
    on(document, 'focusout', event => {
      if (event.target.closest?.('#recording-panel-notes .md') && !event.relatedTarget?.closest?.('[data-source-hint]')) markRead(null);
    });
    on(sourceHint, 'blur', () => setTimeout(() => {
      const selection = document.getSelection();
      if (!sourceHint.matches(':focus') && !hintHovered && !(selection?.rangeCount && noteBlockFrom(selection.anchorNode))) hideSourceHint();
    }, 0));
    on(sourceHint, 'pointerenter', () => { hintHovered = true; });
    on(sourceHint, 'pointerleave', () => { hintHovered = false; });
    on(sourceHint, 'click', event => {
      event.preventDefault();
      if (hintBlock) openSourceDialog(hintBlock);
    });
    // The row follows its passage: once that passage leaves the screen the
    // row lets it go too (unless it holds focus).
    let hintScrollFrame = 0;
    const followPassage = () => {
      if (hintScrollFrame || sourceHint.hidden) return;
      hintScrollFrame = requestAnimationFrame(() => {
        hintScrollFrame = 0;
        const box = hintBlock?.getBoundingClientRect();
        if (!box || box.bottom < readingTop() || box.top > visibleBottom()) hideSourceHint();
      });
    };
    on(window, 'scroll', followPassage, { passive: true });
    on(document.querySelector('.recording-pane'), 'scroll', followPassage, { passive: true });
  }

  // A note's provenance (model, time, source) folds behind one "Details"
  // button so the note itself leads; phones fold the lineage too.
  $$('[data-note-provenance]').forEach(provenance => {
    if (provenance.children.length < 2 || $('.ws-prov-toggle', provenance)) return;
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'ws-prov-toggle';
    toggle.setAttribute('aria-expanded', 'false');
    toggle.setAttribute('aria-label', tr('Details'));
    toggle.title = tr('Details');
    toggle.innerHTML = '<svg class="i" aria-hidden="true"><use href="#i-info"></use></svg><span class="ws-prov-label"></span>';
    toggle.lastChild.textContent = tr('Details');
    toggle.addEventListener('click', () => {
      const open = provenance.classList.toggle('ws-prov-open');
      toggle.setAttribute('aria-expanded', String(open));
    }, { signal });
    (provenance.querySelector(':scope > .ws-prov-lineage') || provenance.firstElementChild).after(toggle);
  });

  // One-time tip so "Find in transcript" is discoverable before the first
  // hover or tap; it retires once dismissed or once the reader has used it.
  const sourceTip = $('[data-source-tip]');
  const TIP_KEY = 'localplaud:source-tip-done';
  const tipDone = () => { try { return localStorage.getItem(TIP_KEY) === '1'; } catch (_error) { return false; } };
  const retireTip = () => { if (sourceTip) sourceTip.hidden = true; try { localStorage.setItem(TIP_KEY, '1'); } catch (_error) { /* private mode */ } };
  if (sourceTip && sourceHint && !tipDone()) sourceTip.hidden = false;
  on($('[data-source-tip-close]'), 'click', retireTip);

  const sourceModal = {
    open(opener) {
      if (window.lp?.openDialog) window.lp.openDialog(sourceDialog, opener); else sourceDialog.showModal();
      pushOverlay('source', () => sourceModal.close());
    },
    // `then` runs once the list's history entry is gone (see pushOverlay).
    close(then) {
      if (window.lp?.closeDialog) window.lp.closeDialog(sourceDialog); else sourceDialog.close();
      dropOverlay('source', then);
    },
  };
  // Escape and the close button shut the dialog without sourceModal.close.
  on(sourceDialog, 'close', () => dropOverlay('source'));
  let sourceRequest = null;
  function openSourceDialog(block) {
    if (!sourceDialog) return;
    const text = blockText(block);
    const notePanel = block.closest('.note-panel');
    const tab = currentNoteTab();
    const origin = { block, offset: block.getBoundingClientRect().top - readingTop(), target: notePanel?.dataset.notePanel, name: tab?.textContent.trim() || '' };
    $('[data-source-quote]', sourceDialog).textContent = text;
    retireTip();
    // One clearly matching paragraph: go straight there and play it. The
    // list of candidates opens only when there is a real choice to make (or
    // the search is slow, so the reader sees it working).
    sourceRequest?.abort();
    const request = sourceRequest = new AbortController();
    sourceHint?.setAttribute('aria-busy', 'true');
    let opened = false;
    const openList = () => {
      if (opened || request !== sourceRequest) return;
      opened = true;
      sourceModal.open(sourceHint);
      // On phones the caret opened the keyboard; reading results does not need it.
      if (document.activeElement?.closest?.('.md')) document.activeElement.blur();
      const host = resultsHost();
      host.setAttribute('aria-busy', 'true');
      host.replaceChildren(statusLine(sourceStrings.searching));
      host.firstElementChild.classList.add('ws-source-loading');
    };
    const slow = setTimeout(openList, 600);
    fetchSourceMatches(text, request).then(data => {
      if (request !== sourceRequest) return;
      clearTimeout(slow);
      sourceHint?.removeAttribute('aria-busy');
      const only = data.matches.length === 1 && data.matches[0].coverage >= 0.5 ? data.matches[0] : null;
      if (only && !opened) { showInTranscript(only, origin, { passage: text }); return; }
      openList();
      renderSourceMatches(data, text, origin);
    }, error => {
      if (error.name === 'AbortError' || request !== sourceRequest) return;
      clearTimeout(slow);
      sourceHint?.removeAttribute('aria-busy');
      openList();
      renderSourceError(text, origin);
    });
  }
  const resultsHost = () => $('[data-source-results]', sourceDialog);
  const statusLine = (message, actions = []) => {
    const wrap = document.createElement('div');
    wrap.className = 'ws-source-status';
    const line = document.createElement('p');
    line.textContent = message;
    wrap.append(line);
    if (actions.length) {
      const row = document.createElement('div');
      row.className = 'ws-source-actions';
      actions.forEach(({ label, handler, primary }) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = primary ? 'btn' : 'btn sec';
        button.textContent = label;
        button.addEventListener('click', handler, { signal });
        row.append(button);
      });
      wrap.append(row);
    }
    return wrap;
  };
  async function fetchSourceMatches(text, request) {
    const url = new URL(`/api/files/${encodeURIComponent(cfg.fileId)}/transcript-matches`, location.origin);
    // A query string stays well under the server's request-line limit even for
    // a very long CJK passage (about 9 bytes per character once encoded).
    url.searchParams.set('text', text.trim().slice(0, 800));
    url.searchParams.set('view', state.view === 'raw' ? 'raw' : 'corrected');
    if (new URLSearchParams(location.search).get('source') === 'local') url.searchParams.set('source', 'local');
    const response = await fetch(url, { signal: AbortSignal.any ? AbortSignal.any([signal, request.signal]) : request.signal, credentials: 'same-origin', headers: { accept: 'application/json' } });
    if (!response.ok) throw new Error(String(response.status));
    return response.json();
  }
  function renderSourceMatches(data, text, origin) {
    const host = resultsHost();
    host.setAttribute('aria-busy', 'false');
    if (!data.matches.length) {
      host.replaceChildren(statusLine(sourceStrings.none, [{ label: sourceStrings.search, handler: () => sourceModal.close(() => openFindFor(text)) }]));
      return;
    }
    const list = document.createElement('ol');
    list.className = 'ws-source-list';
    data.matches.forEach((match, position) => list.append(sourceItem(match, position, origin, text)));
    host.replaceChildren(list);
    // Keyboard users land on the first result's main action, not the close button.
    if (sourceDialog.open && !document.activeElement?.closest?.('.ws-source-results')) $('.ws-source-actions .btn:not(.sec)', list)?.focus();
  }
  function renderSourceError(text, origin) {
    const host = resultsHost();
    host.setAttribute('aria-busy', 'false');
    host.replaceChildren(statusLine(sourceStrings.error, [{ label: sourceStrings.retry, primary: true, handler: () => loadSourceMatches(text, origin) }]));
  }
  // Retry from inside the open list.
  async function loadSourceMatches(text, origin) {
    const host = resultsHost();
    sourceRequest?.abort();
    const request = sourceRequest = new AbortController();
    host.setAttribute('aria-busy', 'true');
    host.replaceChildren(statusLine(sourceStrings.searching));
    host.firstElementChild.classList.add('ws-source-loading');
    try {
      const data = await fetchSourceMatches(text, request);
      if (request === sourceRequest) renderSourceMatches(data, text, origin);
    } catch (error) {
      if (error.name !== 'AbortError' && request === sourceRequest) renderSourceError(text, origin);
    }
  }
  // Mark the passage's words inside the transcript excerpt (CJK bigrams and
  // Latin words) so the reader sees why it matched.
  const highlightShared = (paragraph, excerpt, passage) => {
    const norm = value => value.normalize('NFKC').toLowerCase();
    const source = norm(passage);
    const keep = new Array(excerpt.length).fill(false);
    const lower = norm(excerpt);
    for (let i = 0; i < lower.length - 1; i += 1) {
      const pair = lower.slice(i, i + 2);
      if (/[㐀-鿿]{2}/.test(pair) && source.includes(pair)) { keep[i] = true; keep[i + 1] = true; }
    }
    for (const word of lower.matchAll(/[a-z0-9]{3,}/g)) {
      if (source.includes(word[0])) for (let i = word.index; i < word.index + word[0].length; i += 1) keep[i] = true;
    }
    let run = '', marked = false;
    const flush = () => {
      if (!run) return;
      if (marked) { const mark = document.createElement('mark'); mark.textContent = run; paragraph.append(mark); } else paragraph.append(run);
      run = '';
    };
    [...excerpt].forEach((char, i) => { if (keep[i] !== marked) { flush(); marked = keep[i]; } run += char; });
    flush();
  };
  function sourceItem(match, position, origin, passage) {
    const item = document.createElement('li');
    item.className = 'ws-source-item';
    const head = document.createElement('div');
    head.className = 'ws-source-meta';
    const time = document.createElement('strong');
    time.textContent = stamp(match.start);
    const who = document.createElement('span');
    who.textContent = match.speaker || sourceStrings.no_speaker;
    if (match.speaker_key) who.style.setProperty('--c', colorFor(match.speaker_key));
    who.className = 'ws-source-who';
    const strength = document.createElement('span');
    strength.className = `ws-source-strength ${match.coverage >= 0.5 ? 'strong' : ''}`;
    strength.textContent = match.coverage >= 0.5 ? sourceStrings.close_match : sourceStrings.partial_match;
    head.append(time, who, strength);
    const excerpt = document.createElement('p');
    excerpt.className = 'ws-source-text';
    highlightShared(excerpt, match.text, passage);
    const actions = document.createElement('div');
    actions.className = 'ws-source-actions';
    const play = document.createElement('button');
    play.type = 'button'; play.className = 'btn sec';
    play.innerHTML = '<svg class="i" aria-hidden="true"><use href="#i-play"></use></svg>';
    play.append(document.createTextNode(sourceStrings.play));
    play.setAttribute('aria-label', `${sourceStrings.play} ${stamp(match.start)}`);
    play.addEventListener('click', () => sourceModal.close(() => {
      seekTo(match.start, { play: true, follow: false });
      toast(sourceStrings.playing_from.replace('{time}', stamp(match.start)));
    }), { signal });
    const show = document.createElement('button');
    show.type = 'button'; show.className = position === 0 ? 'btn' : 'btn sec';
    show.textContent = sourceStrings.show;
    show.setAttribute('aria-label', `${sourceStrings.show} ${stamp(match.start)}`);
    show.addEventListener('click', () => sourceModal.close(() => setTimeout(() => showInTranscript(match, origin), 0)), { signal });
    if (player) actions.append(play);
    actions.append(show);
    item.append(head, excerpt, actions);
    return item;
  }
  function openFindFor(text) {
    const details = document.getElementById('transcript-find')?.closest('details');
    if (!details) return;
    details.open = true;
    const input = document.getElementById('transcript-find');
    const words = text.match(/[A-Za-z0-9][\w.-]{2,}|[㐀-鿿]{2,6}/g) || [];
    input.value = words.sort((a, b) => b.length - a.length)[0] || '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    requestAnimationFrame(() => { input.focus({ preventScroll: true }); input.select(); });
  }
  // Only one passage was close enough to open directly. Say, beside it, that
  // it was found by wording (notes keep no citations), with a way to search.
  function captionSourceTarget(seg, passage) {
    const caption = document.createElement('p');
    caption.className = 'ws-source-caption';
    const text = document.createElement('span');
    text.id = 'ws-source-caption-text';
    text.textContent = tr('Closest passage by wording. Notes keep no citations, so listen to confirm.');
    const search = document.createElement('button');
    search.type = 'button'; search.className = 'ws-source-caption-search';
    search.textContent = sourceStrings.search;
    search.addEventListener('click', () => openFindFor(passage), { signal });
    caption.append(text, ' ', search);
    // At the top of the card, so it is read before the passage and nothing
    // docked at the bottom of the screen covers it.
    seg.prepend(caption);
    seg.setAttribute('aria-describedby', text.id);
  }
  function clearSourceTarget() {
    $$('.seg.ws-source-target').forEach(item => { item.classList.remove('ws-source-target'); item.removeAttribute('aria-describedby'); });
    $$('.ws-source-caption').forEach(item => item.remove());
  }
  async function showInTranscript(match, origin, { passage = '' } = {}) {
    const tab = document.getElementById('recording-tab-transcript');
    if (!tab || !transcript) return;
    tab.click();
    setReturnTarget(origin);
    await ensureLoaded(match.end || match.start);
    if (signal.aborted) return;
    const segs = segmentsInOrder();
    const seg = segs.find(item => Number(item.dataset.idx) === match.index && Math.abs((parseFloat(item.dataset.start) || 0) - match.start) < 0.6)
      || segs.find(item => Math.abs((parseFloat(item.dataset.start) || 0) - match.start) < 0.6);
    if (!seg) { toast(sourceStrings.not_loaded, { error: true }); return; }
    following = false;
    // Finding where it was said and hearing it is one step: jump and play.
    // The highlighted paragraph and the player show it; no toast covers the
    // text that follows (screen readers hear it).
    if (player) {
      seekTo(match.start, { play: true, follow: false });
      announceStatus(sourceStrings.playing_from.replace('{time}', stamp(match.start)));
    }
    updateFollowPill();
    clearSourceTarget();
    seg.classList.add('ws-source-target');
    if (passage) captionSourceTarget(seg, passage);
    const top = seg.getBoundingClientRect().top - readingTop();
    const room = (window.visualViewport?.height || window.innerHeight) - readingTop();
    scrollBy(top - Math.max(16, Math.min(room * 0.25, 120)));
    const box = seg.getBoundingClientRect(), floor = visibleBottom() - 8;
    if (box.bottom > floor) scrollBy(Math.min(box.bottom - floor, Math.max(0, box.top - readingTop() - 8)));
    seg.tabIndex = -1;
    seg.focus({ preventScroll: true });
    recordPosition();
  }
  function announceStatus(message) {
    let live = document.getElementById('ws-status-live');
    if (!live) {
      live = document.createElement('span');
      live.id = 'ws-status-live';
      live.className = 'visually-hidden';
      live.setAttribute('role', 'status');
      live.setAttribute('aria-live', 'polite');
      document.querySelector('.recording-shell')?.append(live);
    }
    live.textContent = message;
  }
  // Focus stays on the note body, so name the current passage for screen
  // readers (the note's blocks themselves are never changed).
  function announcePassage(block, prefix = '') {
    let live = document.getElementById('note-read-live');
    if (!live) {
      live = document.createElement('span');
      live.id = 'note-read-live';
      live.className = 'visually-hidden';
      live.setAttribute('aria-live', 'polite');
      document.getElementById('recording-panel-notes')?.append(live);
    }
    live.textContent = prefix + blockText(block);
  }
  // An overlay, not a class on the block: editable note blocks are compared by
  // their exact HTML to decide what to re-serialize.
  function flashNoteBlock(block) {
    const notePanel = block.closest('.note-panel');
    if (!notePanel) return;
    const flash = document.createElement('span');
    flash.className = 'ws-source-flash';
    flash.setAttribute('aria-hidden', 'true');
    const panelBox = notePanel.getBoundingClientRect(), box = block.getBoundingClientRect();
    Object.assign(flash.style, { top: `${box.top - panelBox.top - 4}px`, left: `${box.left - panelBox.left - 8}px`, width: `${box.width + 16}px`, height: `${box.height + 8}px` });
    notePanel.append(flash);
    setTimeout(() => flash.remove(), 2200);
  }
  function setReturnTarget(origin) {
    returnTarget = origin;
    if (!returnButton) return;
    returnButton.hidden = !origin;
    // The same pill returns to a note passage or, after a phone citation, to Ask.
    const label = $('.ws-return-label', returnButton);
    if (label && !label.dataset.noteLabel) label.dataset.noteLabel = label.textContent;
    if (label) label.textContent = origin?.ask ? tr('Back to Ask') : label.dataset.noteLabel;
    $('[data-return-name]', returnButton).textContent = !origin?.ask && origin?.name ? `「${origin.name}」` : '';
    returnButton.title = origin?.ask ? `${tr('Back to Ask')} (Esc)` : origin?.name ? `${sourceStrings.back_to}「${origin.name}」 (Esc)` : '';
  }
  // Back in a note the transcript has outgrown: its out-of-date strip stays
  // pinned under the header (the same place as on the mind map), so the
  // passage returned to is in view below it and nothing covers the text.
  function showStaleReturnBar(panel) {
    const strip = panel?.querySelector('[data-note-stale]:not([hidden])');
    if (!strip) return;
    announceStatus(tr('This note doesn’t include the transcript changes yet.'));
  }
  // The strip can stop following the reader; it stays at the top of the note.
  on(document, 'click', event => {
    const unpin = event.target.closest?.('[data-stale-unpin]');
    if (!unpin) return;
    const strip = unpin.closest('[data-note-stale]');
    strip?.classList.add('is-unpinned');
    unpin.hidden = true;
    strip?.closest('.note-panel')?.querySelector('.md')?.focus({ preventScroll: true });
  });
  // `quiet`: put the reader back where they were reading (closing Ask)
  // without marking a passage they never chose.
  // The heading of the note section a passage sits in (the nearest h1–h4 before it).
  const sectionHeading = block => {
    if (/^H[1-4]$/.test(block.tagName)) return null;
    const panel = block.closest('.note-panel');
    for (let node = block; node && node !== panel; node = node.parentElement) {
      for (let prev = node.previousElementSibling; prev; prev = prev.previousElementSibling) {
        if (/^H[1-4]$/.test(prev.tagName)) return prev;
      }
    }
    return null;
  };
  const returnToNote = (fromKeyboard, { quiet: quietRequest = false } = {}) => {
    const origin = returnTarget;
    if (!origin) return;
    const quiet = quietRequest || Boolean(origin.quiet);
    // Notices about the transcript stay with the transcript.
    clearToasts();
    if (origin.ask) {
      setReturnTarget(null);
      ($('[data-open-ask-sheet]:not([hidden])') || document.getElementById('open-ask-dock'))?.click();
      askNotePlace = origin.note || null;
      // Back on the citation that was played (now marked), after Ask has
      // placed its own focus on the conversation: by keyboard or touch alike.
      const cite = origin.cite;
      if (cite) requestAnimationFrame(() => requestAnimationFrame(() => {
        if (cite.isConnected && cite.getClientRects().length) { cite.focus({ preventScroll: true }); cite.scrollIntoView?.({ block: 'nearest' }); }
      }));
      return;
    }
    const tab = $(`.tabs > button[data-note-target="${CSS.escape(origin.target || '')}"]`);
    if (!tab) { setReturnTarget(null); return; }
    tab.click();
    requestAnimationFrame(() => {
      if (origin.block.isConnected) {
        // The passage returns to the place it was left; if the grown player
        // would cover it, it moves up just enough (never under the header).
        showStaleReturnBar(origin.block.closest('.note-panel'));
        // (Measured before the note had its out-of-date strip: the passage
        // keeps its place unless the strip would cover it.)
        scrollBy(origin.block.getBoundingClientRect().top - Math.max(readingTop({ pinned: false }) + origin.offset, readingTop() + 4));
        const box = origin.block.getBoundingClientRect(), floor = visibleBottom() - 8;
        if (box.bottom > floor) scrollBy(Math.min(box.bottom - floor, Math.max(0, box.top - readingTop() - 8)));
        // Its section heading comes back into sight too when both fit, so the
        // out-of-date strip never hides which section the reader is in.
        const heading = sectionHeading(origin.block);
        if (heading) {
          const lift = readingTop() + 4 - heading.getBoundingClientRect().top;
          if (lift > 0 && origin.block.getBoundingClientRect().bottom + lift <= visibleBottom() - 8) scrollBy(-lift);
        }
        if (!quiet) flashNoteBlock(origin.block);
        recordPosition();
        // Keyboard users land beside the passage they left; touch and mouse
        // users just see it highlighted.
        // The note itself takes focus with that passage current, so the
        // arrow keys carry on reading from there.
        if (fromKeyboard && quiet) {
          const cite = origin.cite;
          if (cite?.isConnected && cite.getClientRects().length) { cite.focus({ preventScroll: true }); cite.scrollIntoView?.({ block: 'nearest' }); return; }
          const body = origin.block.closest('.md');
          if (body?.tabIndex === 0) { body.focus({ preventScroll: true }); return; }
        } else if (fromKeyboard) {
          placeSourceHint(origin.block);
          markRead(origin.block);
          const body = origin.block.closest('.md');
          if (body?.tabIndex === 0) {
            body.focus({ preventScroll: true });
            const stale = origin.block.closest('.note-panel')?.querySelector('[data-note-stale]:not([hidden])');
            announcePassage(origin.block, stale ? `${tr('This note was generated before the transcript changed.')} ` : '');
            return;
          }
          if (sourceHint && !sourceHint.hidden) { sourceHint.focus({ preventScroll: true }); return; }
        }
      }
      const shown = item => item?.getClientRects().length && getComputedStyle(item).visibility !== 'hidden';
      [tab, $('[data-m-switch="notes"]')].find(shown)?.focus({ preventScroll: true });
    });
  };
  on(returnButton, 'click', () => returnToNote(returnButton.matches(':focus-visible')));
  // The browser's Back from the transcript to that note lands like the
  // button: the passage left is in place and marked. (Runs before the view
  // change forgets the way back.)
  on(workspaceShell, 'lp:recording-tab-history', () => {
    const origin = returnTarget;
    if (afterOverlayBack || !origin || origin.ask || !currentView.startsWith('transcript')) return;
    if (workspaceShell.dataset.activePanel !== 'notes' || !origin.block?.isConnected || origin.block.closest('[data-note-panel]')?.hidden) return;
    requestAnimationFrame(() => { setReturnTarget(origin); returnToNote(false); });
  });
  on(document, 'click', event => {
    if (leavingAskForCitation || !event.target.closest?.('#close-ask-dock')) return;
    const place = askNotePlace || (returnTarget?.ask ? returnTarget.note : null);
    askNotePlace = null;
    if (!phone.matches || !place?.block?.isConnected) return;
    requestAnimationFrame(() => { setReturnTarget(place); returnToNote(event.detail === 0, { quiet: true }); });
  });
  // Escape from anywhere in the transcript (outside an editor or dialog)
  // goes back to the note passage, however deep the reader went.
  returnButton?.setAttribute('aria-keyshortcuts', 'Escape');
  on(document, 'keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || !returnTarget || !transcriptVisible() || returnButton.hidden) return;
    if (isTyping(event.target) || event.target.closest?.('dialog, [role="dialog"], .ask-dock, .segedit, [role="menu"]') || document.querySelector('dialog[open]')) return;
    if (document.body.classList.contains('dialog-open') || document.body.classList.contains('ws-sheet-open')) return;
    event.preventDefault();
    returnToNote(true);
  });

  // Phones: the global top bar is replaced by the workspace's own header.
  document.body.classList.add('ws-recording-open');
  signal.addEventListener('abort', () => document.body.classList.remove('ws-recording-open', 'ws-sheet-open'), { once: true });
})();
