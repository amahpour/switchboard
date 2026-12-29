/*
 * pictures.js: pictures shown as pictures (DESIGN.md §53, "Pictures"; #1266), exposed as window.SBPictures.
 *
 *   show({id, name, card, link})  -> an element that draws the stored file, or puts `card` in its place
 *   preview(file, name)           -> a promise of a button that shows a file of this device, not sent yet
 *   isPicture(name)               -> whether a file's name says it is one of the kinds drawn here
 *   bind({around})                -> app.js's hook around a change of size, so the room keeps its place
 *
 * A stored file is untrusted bytes, and the broker only ever serves it as a download. So nothing here makes
 * an <img>, and no file is given an address that shows it: the bytes are fetched from /api/files/<id>, which
 * checks who may read the room, their first bytes must say PNG, JPEG, WebP or GIF (never SVG, never what the
 * name or the sender claims), and the browser's own decoder draws them on a canvas. A canvas runs no script,
 * loads nothing else and needs no change to the page's CSP. A picture anywhere else stays a link (md.js).
 * A small file can still decode to an enormous picture, so its size is read from its header first, and one
 * picture is decoded at a time. Whatever can't be drawn is the card it would have been.
 */
/* global module */
'use strict';
(function () {
  const NAMED = /\.(png|jpe?g|webp|gif)$/i;
  const ID = /^[0-9a-f]{32}$/;
  const MAX_BYTES = 25 * 1024 * 1024;  // a larger one waits for Download
  const MAX_PIXELS = 50e6;             // a phone's 48-megapixel photo; 200 MB once it is decoded
  const ROOM = [720, 600];             // twice what style.css shows at most, for a sharp screen
  const HELD = [400, 240];
  const FULL = [4096, 4096];           // the largest canvas an iPhone draws

  // ------------------------------------------------------------------ what the bytes say (pure)
  function ascii(b, at, text) {
    for (let i = 0; i < text.length; i++) if (b[at + i] !== text.charCodeAt(i)) return false;
    return true;
  }

  function jpegSize(b) {
    const v = new DataView(b.buffer, b.byteOffset, b.byteLength);
    let i = 2;
    while (i + 9 <= b.length && b[i] === 0xff) {
      const m = b[i + 1];
      if (m === 0xff) { i++; continue; }  // a fill byte before the marker
      const bare = m === 0x01 || (m >= 0xd0 && m <= 0xd8);
      if (m >= 0xc0 && m <= 0xcf && m !== 0xc4 && m !== 0xc8 && m !== 0xcc) return [v.getUint16(i + 7), v.getUint16(i + 5)];
      i += bare ? 2 : 2 + v.getUint16(i + 2);
    }
    return null;
  }

  function webpSize(b) {
    const v = new DataView(b.buffer, b.byteOffset, b.byteLength);
    if (ascii(b, 12, 'VP8 ')) return [v.getUint16(26, true) & 0x3fff, v.getUint16(28, true) & 0x3fff];
    if (ascii(b, 12, 'VP8L')) {
      const bits = v.getUint32(21, true);
      return [(bits & 0x3fff) + 1, ((bits >>> 14) & 0x3fff) + 1];
    }
    if (ascii(b, 12, 'VP8X')) return [(v.getUint32(24, true) & 0xffffff) + 1, (v.getUint32(26, true) >>> 8) + 1];
    return null;
  }

  // A GIF's first picture can be larger than the screen its header states: a decoder makes room for it.
  function gifSize(b) {
    const v = new DataView(b.buffer, b.byteOffset, b.byteLength);
    let i = 13 + (b[10] & 0x80 ? 3 << ((b[10] & 7) + 1) : 0);  // past the colours every picture shares
    while (b[i] === 0x21) {  // an extension: its label, then blocks, each with its length, up to an empty one
      i += 2;
      while (i < b.length && b[i]) i += b[i] + 1;
      i++;
    }
    if (b[i] !== 0x2c || i + 9 > b.length) return null;
    const n = function (at) { return v.getUint16(at, true); };
    return [Math.max(n(6), n(i + 1) + n(i + 5)), Math.max(n(8), n(i + 3) + n(i + 7))];
  }

  // {type, width, height} of a picture this page draws, or null for any other bytes
  function read(b) {
    if (b.length < 30) return null;
    const v = new DataView(b.buffer, b.byteOffset, b.byteLength);
    let type = '';
    let size = null;
    if (b[0] === 0x89 && ascii(b, 1, 'PNG\r\n\x1a\n')) {
      type = 'image/png';
      size = ascii(b, 12, 'IHDR') ? [v.getUint32(16), v.getUint32(20)] : null;
    } else if (b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) {
      type = 'image/jpeg';
      size = jpegSize(b);
    } else if (ascii(b, 0, 'RIFF') && ascii(b, 8, 'WEBP')) {
      type = 'image/webp';
      size = webpSize(b);
    } else if (ascii(b, 0, 'GIF87a') || ascii(b, 0, 'GIF89a')) {
      type = 'image/gif';
      size = gifSize(b);
    }
    return size && size[0] > 0 && size[1] > 0 ? { type: type, width: size[0], height: size[1] } : null;
  }

  // width and height to draw at: as it is, or shrunk to fit the box
  function fit(w, h, box) {
    const k = Math.min(1, box[0] / w, box[1] / h);
    return [Math.max(1, Math.round(w * k)), Math.max(1, Math.round(h * k))];
  }

  // ------------------------------------------------------------------ drawing
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }

  let turn = Promise.resolve();  // one decode at a time: a room full of photos would hold them all at once
  function draw(canvas, bytes, box, around) {
    const job = turn.then(async function () {
      const is = read(bytes);
      if (!is || is.width * is.height > MAX_PIXELS) throw new Error('not a picture this page draws');
      const pic = await createImageBitmap(new Blob([bytes], { type: is.type }));
      try {
        if (pic.width * pic.height > MAX_PIXELS) throw new Error('larger than its header says');
        const size = fit(pic.width, pic.height, box);  // the bitmap's own: a photo taken upright is turned
        around(function () {
          canvas.width = size[0];
          canvas.height = size[1];
          const ctx = canvas.getContext('2d');
          ctx.imageSmoothingQuality = 'high';
          ctx.drawImage(pic, 0, 0, size[0], size[1]);
        });
      } finally {
        pic.close();  // up to 200 MB: not left to the garbage collector
      }
    });
    turn = job.catch(function () {});
    return job;
  }

  // The download, stopped at MAX_BYTES whatever length it claimed.
  async function stored(id) {
    const r = await fetch('/api/files/' + id, { credentials: 'same-origin', cache: 'no-store' });
    if (!r.ok || !r.body) throw new Error('no such file');
    const from = r.body.getReader();
    const parts = [];
    let n = 0;
    for (;;) {
      const got = await from.read();
      if (got.done) break;
      n += got.value.length;
      if (n > MAX_BYTES) {
        from.cancel().catch(function () {});
        throw new Error('too large to show');
      }
      parts.push(got.value);
    }
    const all = new Uint8Array(n);
    let at = 0;
    for (const p of parts) { all.set(p, at); at += p.length; }
    return all;
  }

  function opener(name) {
    const b = el('button', 'picture-open');
    b.type = 'button';
    b.title = name;
    b.setAttribute('aria-label', 'Open picture: ' + name);
    const c = el('canvas');
    b.append(c);
    return b;
  }

  // ------------------------------------------------------------------ in a message
  const plain = function (change) { change(); };
  let hook = plain;
  let seen = null;
  const waiting = new WeakMap();

  // Drawn when it is near the screen, so opening a room doesn't fetch every picture in its history.
  function whenNear(box, go) {
    if (typeof IntersectionObserver !== 'function') return go();
    if (!seen) {
      seen = new IntersectionObserver(function (rows) {
        for (const row of rows) {
          if (!row.isIntersecting) continue;
          seen.unobserve(row.target);
          const f = waiting.get(row.target);
          waiting.delete(row.target);
          if (f) f();
        }
      }, { rootMargin: '400px', scrollMargin: '400px' });
    }
    waiting.set(box, go);
    seen.observe(box);
  }

  function show(o) {
    if (!ID.test(o.id) || typeof createImageBitmap !== 'function') return o.card;
    const box = el('div', 'picture');
    const b = opener(o.name);
    box.append(b);
    const around = function (change) { hook(change, box); };
    whenNear(box, async function () {
      try {
        await draw(b.firstChild, await stored(o.id), ROOM, function (change) {
          around(function () { change(); box.classList.add('drawn'); });
        });
      } catch (e) {
        around(function () {
          const had = box.contains(document.activeElement);
          box.replaceWith(o.card);
          const link = had && o.card.querySelector('a');
          if (link) link.focus({ preventScroll: true });
        });
      }
    });
    b.addEventListener('click', function () { view(o.name, function () { return stored(o.id); }, o.link()); });
    return box;
  }

  // ------------------------------------------------------------------ not sent yet
  async function preview(file, name) {
    if (file.size > MAX_BYTES || typeof createImageBitmap !== 'function') throw new Error('too large to show');
    const bytes = async function () { return new Uint8Array(await file.arrayBuffer()); };
    const b = opener(name);
    await draw(b.firstChild, await bytes(), HELD, plain);
    b.addEventListener('click', function () { view(name, bytes, null); });
    return b;
  }

  // ------------------------------------------------------------------ large, over the page
  let dlg = null;
  function view(name, load, link) {
    if (dlg) dlg.remove();
    dlg = el('dialog', 'picture-view');
    dlg.setAttribute('aria-label', name);
    const head = el('div', 'picture-head');
    const close = el('button', 'btn', 'Close');
    close.type = 'button';
    close.autofocus = true;
    const say = el('p', 'picture-say', 'Loading…');
    say.setAttribute('role', 'status');
    const stage = el('div', 'picture-stage');
    const canvas = el('canvas', 'hidden');
    canvas.setAttribute('role', 'img');
    canvas.setAttribute('aria-label', name);
    const shown = el('span', 'picture-name', name);
    shown.title = name;
    head.append(shown);
    if (link) head.append(link);
    head.append(close);
    stage.append(say, canvas);
    dlg.append(head, stage);
    document.body.append(dlg);
    const mine = dlg;
    const shut = function () { mine.close(); };
    close.addEventListener('click', shut);
    stage.addEventListener('click', function (ev) { if (ev.target !== canvas) shut(); });
    dlg.addEventListener('close', function () {  // the browser gives the keyboard back to the picture
      mine.remove();
      if (dlg === mine) dlg = null;
    });
    dlg.showModal();
    load().then(function (bytes) { return draw(canvas, bytes, FULL, plain); }).then(function () {
      say.textContent = '';
      canvas.classList.remove('hidden');
    }).catch(function () { say.textContent = 'This picture can’t be shown.'; });
  }

  const api = Object.freeze({
    show: show, preview: preview, read: read, fit: fit,
    isPicture: function (name) { return NAMED.test(String(name)); },
    bind: function (o) { hook = o.around; },
  });
  if (typeof window !== 'undefined') window.SBPictures = api;
  if (typeof module !== 'undefined') module.exports = api;
})();
