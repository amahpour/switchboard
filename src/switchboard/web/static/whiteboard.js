// One fixed sandboxed board frame. The app alone owns authentication and the room socket (§56.8).
'use strict';
(function () {
  const rules = window.SBBoardRules;
  let frame = null, current = null, options = null, serial = 0, session = '', ready = false;
  const cache = new Map();
  const committed = new Map(); // room -> what the broker has told this tab: the only scene an export may show
  const seqs = new Map(); // room -> the board's seq in the last frame from the broker
  const waiting = new Map(); // room -> an image task that came before the broker's frames caught up to it
  const pendingImages = new Set();
  // room -> what the page could not send because its socket was down, by element id, newest version winning. The
  // frame has already counted these as sent and will not offer them again, so they wait here until the socket is back
  // and the broker's board has landed, and go out then (#1103).
  const unsent = new Map();
  let playing = false, selected = null;
  const el = id => document.getElementById('whiteboard-' + id);
  // Match the summary's round-to-even row grouping, including negative coordinates and half rows.
  const row = y => { const n = Math.floor(y / 100), f = y / 100 - n; return f === 0.5 ? n + Math.abs(n % 2) : Math.round(y / 100); };
  const frames = () => (cache.get(current) || []).filter(e => e.type === 'frame' && !e.isDeleted).sort((a,b) => row(a.y) - row(b.y) || a.x - b.x);
  function showFrame(index) {
    const all = frames();
    if (!all.length) { stopPlay(); return; }
    const i = Math.max(0, Math.min(all.length-1, index)), f = all[i];
    selected = f.id;
    el('caption').textContent = (i+1) + ' / ' + all.length + ' · ' + (f.name || 'Untitled frame');
    el('prev').disabled = i === 0; el('next').disabled = i === all.length-1;
    post('present', { id: f.id });
  }
  // A step is fitted to the view when it is shown, so a view that changes size afterwards (a phone turned
  // sideways, a window dragged, full screen settling after Play) asks for the same step again, which fits it
  // again. It waits a moment for the frame's own size to settle, and sends nothing when nothing is playing.
  let refitTimer = 0;
  if (window.ResizeObserver && el('host')) {
    new ResizeObserver(() => {
      clearTimeout(refitTimer);
      refitTimer = setTimeout(() => { if (playing && selected) post('present', { id: selected }); }, 120);
    }).observe(el('host'));
  }
  function stopPlay() {
    playing = false; selected = null;
    if (document.fullscreenElement === el('panel')) document.exitFullscreen().catch(() => {});
    el('panel').classList.remove('whiteboard-playing');
    for (const key of ['prev','next','exit','caption']) el(key).classList.add('hidden');
    el('play').classList.remove('hidden');
    post('present', { id: null });
  }
  function navigate(key) {
    if (!playing) return;
    if (key === 'Escape') { stopPlay(); el('play').focus(); return; }
    showFrame(frames().findIndex(f => f.id === selected) + (key === 'ArrowRight' ? 1 : -1));
  }
  el('play').addEventListener('click', () => {
    if (!frames().length) return;
    playing = true; el('panel').classList.add('whiteboard-playing');
    for (const key of ['prev','next','exit','caption']) el(key).classList.remove('hidden');
    el('play').classList.add('hidden'); showFrame(0); el('exit').focus();
    if (el('panel').requestFullscreen) el('panel').requestFullscreen().catch(() => {});
  });
  document.addEventListener('fullscreenchange', () => { if (playing && !document.fullscreenElement) { stopPlay(); el('play').focus(); } });
  el('prev').addEventListener('click', () => navigate('ArrowLeft'));
  el('next').addEventListener('click', () => navigate('ArrowRight'));
  el('exit').addEventListener('click', () => navigate('Escape'));
  document.addEventListener('keydown', ev => { if (playing && ['ArrowRight','ArrowLeft','Escape'].includes(ev.key)) { ev.preventDefault(); navigate(ev.key); } });
  function post(action, extra) {
    if (frame && ready && current) frame.contentWindow.postMessage({ t: 'sb-board', action, room: current, session, ...extra }, '*');
  }
  function dark() { return document.documentElement.dataset.theme === 'dark' || (document.documentElement.dataset.theme !== 'light' && window.matchMedia('(prefers-color-scheme: dark)').matches); }
  function init() { post('init', { elements: cache.get(current) || [], dark: dark() }); }
  // The board mounts in Excalidraw's light theme and learns the app's theme from the `init` above, so for a
  // moment a dark app showed a white frame (#684). The frame stays hidden, over the host's own background
  // (the app's), until it reports its first render, which is after the theme is set; two animation frames
  // later it has painted that. A frame that never renders is shown after a while, not kept hidden for good.
  let revealTimer = 0;
  function reveal(now) {
    const shown = frame;
    const show = () => { if (frame && frame === shown) options.host.classList.remove('whiteboard-loading'); };
    if (now) show(); else requestAnimationFrame(() => requestAnimationFrame(show));
  }
  function close() {
    stopPlay();
    clearTimeout(revealTimer);
    if (frame) frame.remove();
    frame = null; current = null; ready = false; pendingImages.clear();
    if (options) options.host.classList.remove('whiteboard-loading');
    if (options) options.host.classList.add('hidden');
  }
  window.addEventListener('message', function (ev) {
    if (!frame || ev.source !== frame.contentWindow || ev.origin !== 'null') return;
    const m = ev.data;
    if (!m || typeof m !== 'object' || m.t !== 'sb-board' || typeof m.action !== 'string') return;
    if (m.action === 'ready' && Object.keys(m).every(k => ['t', 'action', 'session', 'room'].includes(k))) {
      ready = true; init(); flushHeld(current); return;
    }
    if (m.session !== session || m.room !== current) return;
    if (m.action === 'navigate' && Object.keys(m).length === 5 && ['ArrowRight','ArrowLeft','Escape'].includes(m.key)) { navigate(m.key);
    } else if (m.action === 'change' && Object.keys(m).every(k => ['t', 'action', 'session', 'room', 'elements'].includes(k))) {
      const elements = rules.batch(m.elements);
      const merged = elements && elements.length ? rules.batch(rules.merge(cache.get(current) || [], elements), true) : null;
      if (!merged) {
        // The frame has counted this batch as sent. A refusal is told to it, so it offers the elements again, and to
        // the person, who is not left looking at a drawing that is not stored (#1103). An empty batch says nothing.
        if (elements && !elements.length) return;
        post('refused', { ids: Array.isArray(m.elements) ? m.elements.map(e => e && e.id).filter(id => typeof id === 'string').slice(0, 1500) : [] });
        options.status.textContent = 'This change could not be saved.';
        return;
      }
      const waiting = unsent.get(current);
      const batch = waiting ? rules.batch(rules.merge(Array.from(waiting.values()), elements), true) || elements : elements;
      if (options.send(current, batch)) { cache.set(current, merged); unsent.delete(current); }
      else {
        const held = waiting || new Map();
        for (const e of batch) held.set(e.id, e);
        unsent.set(current, held);
        cache.set(current, merged);  // the person's latest scene, so a pane reopened offline shows and builds on it
        options.status.textContent = 'Disconnected. Reconnect before drawing.';
      }
    } else if (m.action === 'rendered' && Object.keys(m).length === 4) {
      reveal(false);
      const count = (cache.get(current) || []).filter(e => !e.isDeleted).length;
      // A change held back for a socket that is down is still unsent: a late render must not say "Live" over it.
      if (unsent.has(current)) { options.status.textContent = 'Disconnected. Reconnect before drawing.'; return; }
      options.status.textContent = 'Live · ' + count + (count === 1 ? ' shape' : ' shapes');
    } else if (m.action === 'image' && Object.keys(m).length === 6 && typeof m.request === 'string' && pendingImages.has(m.request) && /^[0-9a-f]{32}$/.test(m.request) && m.bytes instanceof ArrayBuffer && m.bytes.byteLength <= 600000) {
      const bytes = new Uint8Array(m.bytes);
      if (bytes.length < 24 || bytes[0] !== 137 || bytes[1] !== 80 || bytes[2] !== 78 || bytes[3] !== 71) return;
      const view = new DataView(m.bytes);
      if (view.getUint32(16) > 1200 || view.getUint32(20) > 1200) return;
      let binary = '';
      for (const byte of bytes) binary += String.fromCharCode(byte);
      pendingImages.delete(m.request);
      options.result(current, m.request, btoa(binary));
    } else if (m.action === 'error' && Object.keys(m).length === 5 && typeof m.text === 'string' && m.text.length <= 200) {
      options.status.textContent = m.text; // the frame's own words: the limits, or that it could not be sent
    }
  });
  // Send what a room holds back, once the socket takes it. Called when the broker's board lands, and when the pane
  // opens or starts; a socket still down leaves it held for the next call (#1103).
  function flushHeld(room) {
    const held = unsent.get(room);
    if (!held || !options) return;
    const batch = Array.from(held.values());
    if (!options.send(room, batch)) return;
    unsent.delete(room);
    cache.set(room, rules.batch(rules.merge(cache.get(room) || [], batch), true) || cache.get(room) || []);
  }
  function exportCommitted(room, request) {
    post('export', { request, elements: committed.get(room) || [] });
  }
  window.SBWhiteboard = {
    configure(value) { options = value; },
    open(room) {
      if (!options || typeof room !== 'string') return;
      close(); current = room; el('play').disabled = !(cache.get(room) || []).some(e => e.type === 'frame' && !e.isDeleted); session = 'board-' + (++serial);
      frame = document.createElement('iframe');
      frame.setAttribute('sandbox', 'allow-scripts');
      frame.setAttribute('credentialless', '');
      frame.setAttribute('title', 'Whiteboard for ' + room);
      frame.src = '/board';
      options.host.classList.add('whiteboard-loading');
      revealTimer = setTimeout(() => reveal(true), 8000);
      options.status.textContent = 'Opening whiteboard…';
      options.host.replaceChildren(frame);
      options.host.classList.remove('hidden');
      flushHeld(room);
    },
    close,
    forget(room) { unsent.delete(room); },
    rename(old, name) {
      if (old === name) return;
      for (const m of [unsent, cache]) if (m.has(old)) { m.set(name, m.get(old)); m.delete(old); }
      if (current === old) current = name;
    },
    receive(room, raw, full, seq) {
      const elements = rules.batch(raw, true); // what the broker stored, as it is: only a write is refused
      if (!elements || typeof room !== 'string') return;
      // What the broker sends is the committed copy, and the tab shows its own drawing until it arrives: an echo
      // of what this tab drew replaces the tab's copy (the broker may have cut a secret out of it), and a full
      // board replaces what the tab has. A shape the broker did not keep is gone at the next full board.
      committed.set(room, rules.batch(full ? elements : rules.adopt(committed.get(room) || [], elements), true) || []);
      if (typeof seq === 'number') seqs.set(room, seq);
      const held = waiting.get(room);
      if (held && (seqs.get(room) || 0) >= held.seq) { waiting.delete(room); if (pendingImages.has(held.id)) exportCommitted(room, held.id); }
      const merged = rules.batch(full ? elements : rules.adopt(cache.get(room) || [], elements), true);
      if (!merged) return;
      // What this tab drew while its socket was down is not in the broker's board, and the frame will not offer it
      // again: keep it on the screen, and send it now that the broker is talking to this tab again (#1103).
      const offline = unsent.get(room);
      const kept = offline ? rules.batch(rules.merge(merged, Array.from(offline.values())), true) || merged : merged;
      cache.set(room, kept);
      // Held changes go whether or not the pane is open: it may have been closed while the socket was down.
      flushHeld(room);
      if (current === room) {
        post('elements', { elements: kept, full: full === true });
        el('play').disabled = !frames().length;
        if (playing) showFrame(Math.max(0, frames().findIndex(f => f.id === selected)));
      }
    },
    task(room, task) {
      if (room === current && ready && task && task.kind === 'image' && Number.isInteger(task.seq) && typeof task.id === 'string' && /^[0-9a-f]{32}$/.test(task.id) && pendingImages.size < 16) {
        pendingImages.add(task.id);
        setTimeout(() => pendingImages.delete(task.id), 4000);
        // The picture is made from the committed scene the broker has sent this tab, at the board's seq the agent
        // asked about, never from the live drawing: that holds text the broker has not read yet, or has refused.
        if ((seqs.get(room) || 0) >= task.seq) exportCommitted(room, task.id); else waiting.set(room, task);
      }
    },
    theme() { post('theme', { dark: dark() }); },
  };
})();
