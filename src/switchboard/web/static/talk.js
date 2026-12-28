// Talk (DESIGN.md §65, #1259): a person speaks, and the words go in the message box; after they send it, the
// answer is read aloud. The sound stays here: the microphone's recording goes to a worker of this page
// (speech-worker.js) and is dropped once it is text. The voice is the browser's own. app.js says what to do
// with the words and which messages to read; this file knows no room and no message.
/* global module */
'use strict';
(function () {
  const RATE = 16000;
  const MAX_S = 120;       // the microphone turns itself off after this long
  const QUIET = 0.004;     // a recording whose loudest tenth of a second is under this has no speech in it
  const READ_MAX = 600;    // characters read aloud of one message: about 40 seconds
  const PIECE_MAX = 200;   // Chrome drops the end of one long utterance, so a message is read in pieces
  const REST_MS = 180000;  // the worker holds about 200 MB: it goes after this long unused
  const el = function (id) { return document.getElementById(id); };

  // -------------------------------------------------- what is read aloud, from a message's Markdown (pure)
  function speakable(markdown) {
    let t = String(markdown || '').slice(0, 8000);
    t = t.replace(/```[\s\S]*?(```|$)/g, '\nThere is code in the room.\n');
    t = t.replace(/^artifact: ([^|\n]+)\|.*$/gm, 'A file: $1');
    t = t.replace(/!?\[([^\]\n]*)\]\([^)\s]*\)/g, '$1');
    t = t.replace(/\b[a-z][a-z0-9+.-]*:\/\/\S+/gi, 'a link');
    t = t.replace(/^[ \t:|-]*-{3}[ \t:|-]*$/gm, '');  // a table's rule, and ---
    t = t.replace(/^[ \t]*\|(.*)\|[ \t]*$/gm, function (_, row) {
      return row.split('|').map(function (c) { return c.trim(); }).join(', ');
    });
    t = t.replace(/^[ \t]*(#{1,6}[ \t]+|>[ \t]?|[-*+][ \t]+(\[[ xX]\][ \t]+)?)+/gm, '');
    t = t.replace(/(\*\*|__|~~|`)/g, '');
    t = t.replace(/(^|[\s(])[*_](\S(?:[^*_\n]*\S)?)[*_](?=$|[\s).,;:!?])/gm, '$1$2');
    t = t.replace(/(^|[\s(])@(?=\w)/g, '$1');
    t = t.replace(/[\p{Extended_Pictographic}\u{FE0F}\u{200D}]/gu, '');
    const lines = t.split('\n').map(function (l) { return l.replace(/\s+/g, ' ').trim(); }).filter(Boolean);
    t = lines.map(function (l) { return /[.!?:;,]$/.test(l) ? l : l + '.'; }).join(' ');
    if (t.length <= READ_MAX) return t;
    const cut = t.slice(0, READ_MAX);
    const end = Math.max(cut.lastIndexOf('. '), cut.lastIndexOf('! '), cut.lastIndexOf('? '));
    return (end > READ_MAX / 3 ? cut.slice(0, end + 1) : cut.slice(0, cut.lastIndexOf(' ')) + '.') + ' The rest is in the room.';
  }

  // sentences, joined while they fit; one too long for a piece is cut between words
  function pieces(text) {
    const out = [];
    for (const s of String(text).match(/\S.*?(?:[.!?](?=\s|$)|$)/g) || []) {
      for (const part of s.length <= PIECE_MAX ? [s] : s.split(' ')) {
        const last = out.length - 1;
        if (last >= 0 && out[last].length + part.length < PIECE_MAX) out[last] += ' ' + part;
        else out.push(part);
      }
    }
    return out;
  }

  // Whisper writes a sound that isn't speech as [MUSIC] or (sighs), and hears words in silence
  function cleaned(text) {
    return String(text || '').replace(/\[[^\]]*\]|\([^)]*\)/g, ' ').replace(/\s+/g, ' ').trim();
  }
  function silent(sound) {
    const step = RATE / 10;
    for (let i = 0; i < sound.length; i += step) {
      let sum = 0;
      const end = Math.min(sound.length, i + step);
      for (let j = i; j < end; j++) sum += sound[j] * sound[j];
      if (Math.sqrt(sum / (end - i)) >= QUIET) return false;
    }
    return true;
  }

  // Some browsers list voices that send the text to their maker beside the device's own: then one of the
  // device's own is named. With only one kind, the browser's choice stands (null).
  function ownVoice(voices, lang) {
    const english = voices.filter(function (v) { return /^en/i.test(v.lang); });
    const own = english.filter(function (v) { return v.localService; });
    if (own.length === english.length) return null;
    return own.find(function (v) { return v.default; })
      || own.find(function (v) { return v.lang.replace('_', '-') === lang; }) || own[0] || null;
  }

  const pure = { speakable: speakable, pieces: pieces, cleaned: cleaned, silent: silent, ownVoice: ownVoice };
  if (typeof window === 'undefined') {
    module.exports = pure;
    return;
  }

  // --------------------------------------------------------------------------------- the one state
  // idle -> asking (for the microphone) -> listening -> writing -> idle; reading, when an answer is read
  let mode = 'idle';
  let hooks = {};
  let turn = 0;            // moves on when what was going on is given up: an answer for an older turn is dropped
  let recorder = null;
  let since = 0;
  let clock = 0;
  let progress = null;     // the first download's percentage, while there is one

  function set(next) {
    mode = next;
    clearInterval(clock);
    clock = mode === 'idle' ? 0 : setInterval(tick, 1000);
    show();
  }

  function show() {
    const on = mode === 'listening';
    el('talk-btn').setAttribute('aria-pressed', String(on));
    el('talk-bar').classList.toggle('hidden', mode === 'idle');
    el('talk-bar').classList.toggle('listening', on);
    const words = mode === 'asking' ? 'Allow the microphone to talk'
      : on ? 'Listening. Tap the microphone when done'
        : mode === 'writing' ? (progress === null ? 'Writing down what you said' : 'Getting speech ready. This happens once')
          : mode === 'reading' ? 'Reading the reply aloud' : '';
    if (el('talk-words').textContent !== words) {
      el('talk-words').textContent = words;
      el('talk-live').textContent = words;  // always in the page, so a screen reader says each change
    }
    const at = Math.floor((Date.now() - since) / 1000);
    el('talk-clock').textContent = on ? Math.floor(at / 60) + ':' + String(at % 60).padStart(2, '0')
      : mode === 'writing' && progress !== null ? progress + '%' : '';
    el('talk-stop').textContent = mode === 'reading' ? 'Stop' : 'Cancel';
  }

  function tick() {
    if (mode === 'listening' && Date.now() - since >= MAX_S * 1000) finish();
    else show();
  }

  // An iPhone plays sound through the earpiece, or not at all, unless the page says what it is for.
  function session(type) {
    try {
      if (navigator.audioSession) navigator.audioSession.type = type;
    } catch { /* an older iPhone */ }
  }

  // ------------------------------------------------------------------------------------- the worker
  let worker = null;
  let asks = new Map();
  let serial = 0;
  let rest = 0;

  function ask(sound) {
    if (!worker) {
      worker = new Worker('/speech/worker.js', { type: 'module' });
      worker.onmessage = function (ev) {
        const m = ev.data;
        if (typeof m.progress === 'number') {
          progress = m.progress;
          if (mode === 'writing') show();
          return;
        }
        if (!m.ok) {
          drop(m.said || 'Speech didn’t work in this browser: ' + m.error);  // the next try starts clean
          return;
        }
        const a = asks.get(m.id);
        asks.delete(m.id);
        progress = null;
        if (a) a.done(m.text);
        if (!asks.size) rest = setTimeout(function () { drop(); }, REST_MS);
      };
      worker.onerror = function (ev) {
        ev.preventDefault();
        drop();
      };
    }
    clearTimeout(rest);
    const id = ++serial;
    const p = new Promise(function (done, fail) { asks.set(id, { done: done, fail: fail }); });
    worker.postMessage({ id: id, sound: sound || null }, sound ? [sound.buffer] : []);
    return p;
  }

  function drop(why) {
    clearTimeout(rest);
    if (worker) worker.terminate();
    worker = null;
    progress = null;
    const left = asks;
    asks = new Map();
    for (const a of left.values()) a.fail(new Error(why || 'Speech didn’t start in this browser. Try again.'));
  }

  // ---------------------------------------------------------------------------------- the microphone
  const REFUSED = {
    NotAllowedError: 'The microphone is blocked for this site. Allow it in your browser’s settings, then try again.',
    NotFoundError: 'No microphone was found.',
    NotReadableError: 'The microphone is in use by something else.',
  };

  async function start() {
    hush();
    const mine = ++turn;
    unlock();
    session('play-and-record');
    set('asking');
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch (e) {
      if (mine === turn) quit(REFUSED[e && e.name] || 'The microphone didn’t start.');
      return;
    }
    const off = function () { for (const t of stream.getTracks()) t.stop(); };
    if (mine !== turn) {  // given up while the browser was asking
      off();
      return;
    }
    ask(null).catch(function () {});  // the model loads while they speak; writing() reports what went wrong
    const parts = [];
    try {
      recorder = new MediaRecorder(stream);
      const type = recorder.mimeType;
      recorder.ondataavailable = function (ev) { parts.push(ev.data); };
      recorder.onstop = function () {
        off();
        session('auto');
        if (mine === turn) writing(mine, new Blob(parts, { type: type }));
      };
      recorder.start();
    } catch {
      off();
      quit('This browser can’t record from the microphone.');
      return;
    }
    since = Date.now();
    set('listening');
  }

  function finish() {
    const r = recorder;
    recorder = null;
    set('writing');
    if (r && r.state !== 'inactive') r.stop();  // its onstop goes on with writing()
  }

  // any recording the browser can decode, as 16 kHz mono
  async function samples(blob) {
    const a = await new OfflineAudioContext(1, 1, RATE).decodeAudioData(await blob.arrayBuffer());
    if (a.sampleRate === RATE && a.numberOfChannels === 1) return new Float32Array(a.getChannelData(0));
    const mix = new OfflineAudioContext(1, Math.ceil(a.duration * RATE), RATE);
    const src = mix.createBufferSource();
    src.buffer = a;
    src.connect(mix.destination);
    src.start();
    return new Float32Array((await mix.startRendering()).getChannelData(0));
  }

  async function writing(mine, blob) {
    try {
      const sound = await samples(blob).catch(function () { throw new Error('That recording was empty. Try again.'); });
      const text = silent(sound) ? '' : cleaned(await ask(sound));
      if (mine !== turn) return;
      if (!text) throw new Error('Nothing was heard. Try again, closer to the microphone.');
      set('idle');
      hooks.text(text);
      el('talk-live').textContent = 'In the message box: ' + text;
      next();
    } catch (e) {
      if (mine === turn) quit(e.message);
    }
  }

  // give up what is going on: the microphone goes off and nothing is written
  function cancel() {
    if (mode === 'idle' || mode === 'reading') return;
    turn += 1;
    const r = recorder;
    recorder = null;
    if (r && r.state !== 'inactive') r.stop();
    session('auto');
    set('idle');
    next();
  }

  function quit(why) {
    cancel();
    hooks.fail(why);
  }

  // ----------------------------------------------------------------------------------- reading aloud
  const canSpeak = 'speechSynthesis' in window && 'SpeechSynthesisUtterance' in window;
  const saying = new Set();  // kept until each ends: an utterance nothing holds never says so
  let later = [];            // answers that came while the microphone was on

  // An iPhone speaks later only if a tap spoke first; an empty line is enough.
  function unlock() {
    if (canSpeak) speechSynthesis.speak(new SpeechSynthesisUtterance(''));
  }

  function read(name, text) {
    const words = canSpeak ? speakable(text) : '';
    if (!words) return;
    later.push(name + ' says: ' + words);
    next();
  }

  // Only the voice's own events say that it is done. An iPhone can answer that nothing is speaking and nothing
  // waits while a reply does, and ending there would take its sound to the earpiece in mid-sentence.
  function next() {
    if (!later.length || (mode !== 'idle' && mode !== 'reading')) return;
    session('playback');
    const lang = /^en\b/i.test(navigator.language || '') ? navigator.language : 'en-US';
    const voice = ownVoice(speechSynthesis.getVoices(), lang);
    for (const piece of later.splice(0).flatMap(pieces)) {
      const u = new SpeechSynthesisUtterance(piece);
      u.lang = lang;
      if (voice) u.voice = voice;
      u.onend = u.onerror = function () {
        saying.delete(u);
        if (!saying.size) readDone();
      };
      saying.add(u);
      speechSynthesis.speak(u);
    }
    set('reading');
  }

  function readDone() {
    saying.clear();
    if (mode !== 'reading') return;
    session('auto');
    set('idle');
  }

  function hush() {
    later = [];
    if (mode !== 'reading') return;
    saying.clear();
    speechSynthesis.cancel();
    readDone();
  }

  // Cancel, Stop and Esc: whatever is going on ends. False when nothing was.
  function stop() {
    if (mode === 'idle') return false;
    const reading = mode === 'reading';
    if (reading) {
      hush();
      hooks.stopped();
    } else cancel();
    // the button that was pressed is gone; someone typing while a reply was read stays where they are
    if (!reading || document.activeElement === el('talk-stop')) el('talk-btn').focus();
    return true;
  }

  window.SBTalk = {
    supported: !!(window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia
      && window.MediaRecorder && window.OfflineAudioContext && window.WebAssembly && window.Worker),
    // h.text(words): what they said; h.fail(why): in words for the person; h.stopped(): Stop, while reading
    bind: function (h) {
      hooks = h;
      el('talk-btn').addEventListener('click', function () {
        if (mode === 'listening') finish();
        else if (mode === 'idle' || mode === 'reading') start();
      });
      el('talk-stop').addEventListener('click', stop);
      // a phone turns the microphone off when the page goes away: what was said so far is written down
      document.addEventListener('visibilitychange', function () { if (document.hidden && mode === 'listening') finish(); });
    },
    stop: stop,
    cancel: cancel,
    hush: hush,
    read: read,
    // in the tap on Send: the reply may be spoken later, and through the speaker
    unlock: function () {
      session('playback');
      unlock();
    },
    pure: pure,
  };
})();
