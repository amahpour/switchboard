// The speech worker (DESIGN.md §65, #1259): sound in, words out, on the person's own device. talk.js starts it
// when someone talks. It is served at /speech/worker.js with a CSP of its own, the one response here that may
// compile WebAssembly; it can reach this broker's own address and nothing else.
import { env, pipeline } from '/static/vendor/speech/transformers.min.js';

const MODEL = 'whisper-tiny.en-794207fe';  // broker/speech.py's MODEL: the name holds its revision
const ENGINE = '/speech/engine-06ba0577.wasm';  // and its ENGINE, named by its sha256
const BYTES = 57801212;  // all of them together, for the percentage (tests/unit/test_speech.py)
const STORE = 'switchboard-speech';
const WINDOW_S = 30;  // what Whisper hears at once: longer speech goes in overlapping pieces
const RATE = 16000;

let refused = '';  // why the broker had no file, in its own words
let got = 0;
let percent = -1;
const used = new Set();

// One of the model's files or the engine: from this browser if it has it, else from the broker, once. A
// phone's ordinary cache may not keep a file of 30 MB; this one does.
async function kept(path) {
  const url = new URL(path, self.location.href).href;
  used.add(url);
  const store = await openStore();
  const had = store && await store.match(url);
  if (had) return had;
  if (refused) return new Response(null, { status: 503 });  // the library asks again for each file: once is enough
  const res = await fetch(url, { cache: store ? 'no-store' : 'default' });  // one copy on the device, not two
  if (res.status === 503) {
    const said = await res.clone().json().catch(function () { return {}; });
    refused = typeof said.message === 'string' ? said.message : '';
  }
  if (!res.ok || !res.body) return res;
  const parts = [];
  const reader = res.body.getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    parts.push(value);
    got += value.length;
    const now = Math.min(99, Math.floor(got * 100 / BYTES));
    if (now !== percent) self.postMessage({ progress: now });
    percent = now;
  }
  const whole = new Blob(parts);
  const head = { headers: { 'content-type': res.headers.get('content-type'), 'content-length': String(whole.size) } };
  if (store) await store.put(url, new Response(whole, head)).catch(function () {});  // no room: it works anyway
  return new Response(whole, head);
}

function openStore() {
  return self.caches ? caches.open(STORE).catch(function () { return null; }) : null;
}

env.allowRemoteModels = false;
env.allowLocalModels = true;
env.localModelPath = '/speech/';
env.useBrowserCache = false;  // kept() keeps them: the library's own cache downloads each file twice the first time
env.useWasmCache = false;     // and starts the engine from a blob: address
env.fetch = kept;
env.backends.onnx.wasm.numThreads = 1;  // more needs the whole page cross-origin isolated
env.backends.onnx.wasm.wasmPaths = { mjs: '/static/vendor/speech/ort-wasm-simd-threaded.mjs', wasm: ENGINE };

async function start() {
  const engine = await kept(ENGINE);
  if (!engine.ok) throw new Error('no engine (' + engine.status + ')');
  env.backends.onnx.wasm.wasmBinary = await engine.arrayBuffer();
  const listen = await pipeline('automatic-speech-recognition', MODEL, { dtype: 'q8', device: 'wasm' });
  const store = await openStore();
  for (const old of store ? await store.keys() : []) if (!used.has(old.url)) await store.delete(old);  // an older model
  return listen;
}

let model = null;
self.onmessage = async function (ev) {
  const { id, sound } = ev.data;
  try {
    if (!model) model = start();
    const listen = await model;
    if (!sound) {
      self.postMessage({ id: id, ok: true });
      return;
    }
    const long = sound.length > WINDOW_S * RATE ? { chunk_length_s: WINDOW_S, stride_length_s: 5 } : {};
    const out = await listen(sound, long);
    self.postMessage({ id: id, ok: true, text: String(out.text || '') });
  } catch (e) {
    self.postMessage({ id: id, ok: false, said: refused, error: String((e && e.message) || e) });
  }
};
