// Runs the web UI's md.js and app.js in node against a tiny fake DOM, a fake fetch and a
// fake WebSocket, and prints what one scenario left on screen and on the socket as JSON
// (tests/unit/test_web_app_behavior.py). No browser, no network, no timers waited on:
// settle() only lets queued promise callbacks and setImmediate turns run.
//
// The fake DOM is deliberately small: app.js promises to use only what it offers on the
// boot, frame, send and command paths (see app.js's header), so a call outside that set
// fails here first.
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const STATIC = path.join(__dirname, '..', 'src', 'switchboard', 'web', 'static');
const MD = path.join(STATIC, 'md.js');
const APP = path.join(STATIC, 'app.js');

// A class change tells its element's MutationObservers (the stand-in in makeWorld), as the class attribute's
// change would in a browser.
class ClassList {
  constructor(owner) { this.s = new Set(); this.owner = owner || null; }
  changed(before) {
    const s = this.s;
    if (s.size !== before.size || [...before].some(function (c) { return !s.has(c); })) this.mutated();
  }
  mutated() { if (this.owner && this.owner.mutated) this.owner.mutated('class'); }
  add(...c) { const b = new Set(this.s); for (const x of c) this.s.add(x); this.changed(b); }
  remove(...c) { const b = new Set(this.s); for (const x of c) this.s.delete(x); this.changed(b); }
  contains(c) { return this.s.has(c); }
  toggle(c, force) {
    const b = new Set(this.s);
    const on = force === undefined ? !this.s.has(c) : !!force;
    if (on) this.s.add(c); else this.s.delete(c);
    this.changed(b);
    return on;
  }
}

class El {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.classList = new ClassList(this);
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.own = '';
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.value = '';
    this.disabled = false;
    this.nodeType = tag === '#text' ? 3 : (tag === '#fragment' ? 11 : 1);
  }
  get childNodes() { return this.children; }
  get firstChild() { return this.children.length ? this.children[0] : null; }
  get lastChild() { return this.children.length ? this.children[this.children.length - 1] : null; }
  set className(v) {
    const list = new ClassList();
    for (const c of String(v).split(/\s+/)) if (c) list.add(c);
    list.owner = this;
    this.classList = list;
    list.mutated();
  }
  // What a MutationObserver watching this element's attributes hears (makeWorld's stand-in): a record a microtask
  // later, as in a browser.
  mutated(attr) {
    for (const o of this.observers || []) {
      if (o.filter && o.filter.indexOf(attr) < 0) continue;
      o.obs.records.push({ type: 'attributes', target: this, attributeName: attr });
      if (o.obs.records.length === 1) queueMicrotask(function () { o.obs.flush(); });
    }
  }
  get className() { return Array.from(this.classList.s).join(' '); }
  set textContent(v) { this.children = []; this.own = String(v); }
  get textContent() {
    return this.own + this.children.map(function (c) { return typeof c === 'string' ? c : c.textContent; }).join('');
  }
  append(...xs) {
    for (const x of xs) {
      if (x instanceof El && x.tag === '#fragment') this.children.push(...x.children);
      else this.children.push(x);
    }
  }
  replaceChildren(...xs) { this.children = []; this.own = ''; this.append(...xs); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  dispatch(t, ev) { for (const f of this.listeners[t] || []) f(ev || { preventDefault() {} }); }
  focus() {}
  contains(n) {
    if (n === this) return true;
    return this.children.some(function (c) { return c instanceof El && c.contains(n); });
  }
  // No layout here (see layout in makeWorld): a node is visible unless it, or the log under a view that the
  // stylesheet hides it behind, is hidden; its box is the whole window.
  checkVisibility() { return !this.classList.contains('hidden') && !(this.layout && this.layout.logCovered(this)); }
  getBoundingClientRect() { return { left: 0, top: 0, right: 1000, bottom: 800, width: 1000, height: 800 }; }
  showModal() { this.open = true; }
  close(value) { this.returnValue = value || ''; this.open = false; if (this.onclose) this.onclose(); }
  requestSubmit() { this.dispatch('submit', { preventDefault() {} }); }
}

// ------------------------------------------------------------------ fakes
function makeWorld(rooms) {
  const byId = new Map();
  // The page's layout, made explicit (#914, §64.4): app.js reads from the page whether the log is on screen
  // (checkVisibility, elementFromPoint, a painted frame). This stands in for style.css's rules that hide #log
  // under a view (Search, Home, Usage, the whiteboard, a review board), and `cover` puts a node over the log's
  // middle, as an overlay would. A scenario may set `hidden` to say the tab is in the background.
  const layout = {
    cover: null,
    hidden: false,
    logCovered(el) {
      if (el.id !== 'log') return false;
      const app = byId.get('app'), main = byId.get('main');
      const on = function (n, c) { return !!n && n.classList.contains(c); };
      return on(app, 'search-open') || on(app, 'home-open') || on(app, 'usage-open') ||
        on(app, 'whiteboard-open') || on(main, 'board-open') || !!(main && main.inert);
    },
  };
  const document = {
    title: '',
    get visibilityState() { return layout.hidden ? 'hidden' : 'visible'; },
    elementFromPoint() { return layout.cover || byId.get('log') || null; },
    documentElement: new El('html'),
    activeElement: null,
    listeners: {},
    getElementById(id) {
      if (!byId.has(id)) {
        const e = new El(id === 'app-dialog' ? 'dialog' : 'div');
        e.id = id;
        e.ownerDocument = document;
        e.layout = layout;
        // as index.html starts them
        if (['empty', 'closed-panel', 'closed-rooms', 'room-empty', 'palette', 'mentions', 'scrim',
             'catchup-menu', 'insp-queue', 'passkeys-panel', 'home', 'usage', 'preview-bar', 'room-preview',
             'room-menu', 'room-menu-wrap'].includes(id)) e.classList.add('hidden');
        byId.set(id, e);
      }
      return byId.get(id);
    },
    createElement(tag) { const e = new El(tag); e.ownerDocument = document; return e; },
    createDocumentFragment() { return new El('#fragment'); },
    createTextNode(t) { const n = new El('#text'); n.own = String(t); return n; },
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); },
  };

  const server = {
    rooms: rooms,   // [{id, name, created_at}]
    closed: 0,
    fail: new Set(),  // 'GET /api/rooms': answer 500 once
    holdNext: new Set(),  // hold the next request to this key until release(key)
    held: [],
    onCommand: null,  // (slug, text) -> body; may change state and deliver frames first
    members: {},      // slug -> [member_dict], for GET /api/rooms/{slug}/members
    me: null,         // the body of GET /api/me, when a scenario needs more than the human's name
    boards: {},       // slug -> the room's open review boards (one, or a list), for GET /api/rooms/{slug}/review
    details: {},      // 'slug/name' -> the member-detail body; missing -> 404
    calls: {},        // slug -> the call's details for this viewer (GET /api/rooms/{slug}/call), or none
    commands: [],     // every command text the page sent, in order
    said: [],         // every /say text the page sent, in order
    saidBodies: [],   // every /say body (text and reply_to)
    home: null,       // the body of GET /api/home (#626); an empty page when a scenario sets none
    seen: [],         // every POST /api/home/seen body
    homeGets: 0,      // how many times the page asked for GET /api/home
    trail: [],        // 'home' for each GET /api/home and 'seen:<slug>:<id>' for each room's seen mark, as answered (#663)
    roomSeen: [],     // every POST /api/rooms/{slug}/seen body, with its room
    snoozes: [],      // every POST /api/rooms/{slug}/home-snooze body, with its room
    moves: [],        // every POST /api/rooms/{slug}/review body, with its room
  };

  function roomDict(r) {
    const d = { id: r.id, name: r.name, slug: r.name.slice(1), created_at: r.created_at, members: 0, last_id: 0,
                settings: {} };
    if (r.private) { d.private = true; d.people = r.people; }  // a private room lists its people (§44)
    else if (r.people) d.people = r.people;  // a public room's members (§63)
    if (r.member === false) d.member = false;  // a room this person is not a member of (§63)
    if (r.joined_with) d.joined_with = r.joined_with;
    return d;
  }

  function route(method, url, body) {
    if (method === 'GET' && url === '/api/me') {
      return function () { return [200, server.me || { human: 'alice', test_mode: false }]; };
    }
    const mr = /^\/api\/rooms\/([^/]+)\/review$/.exec(url);
    if (method === 'GET' && mr) {
      return function () {
        const b = server.boards[decodeURIComponent(mr[1])];
        return [200, { boards: Array.isArray(b) ? b : b ? [b] : [] }];
      };
    }
    if (method === 'GET' && url.indexOf('/api/usage') === 0) {
      return function () { return [200, server.usage || { agents: [], reviews: { agents: [] }, rooms: [] }]; };
    }
    if (method === 'GET' && url === '/api/home') {
      return function () {
        server.homeGets += 1;
        server.trail.push('home');
        return [200, server.home || { now: TS, since: TS, waiting: [], waiting_total: 0, done: [], done_total: 0, live: [] }];
      };
    }
    if (method === 'POST' && url === '/api/home/seen') {
      server.seen.push(body);
      return function () { return [200, { seen: body.at }]; };
    }
    const mseen = /^\/api\/rooms\/([^/]+)\/seen$/.exec(url);
    if (method === 'POST' && mseen) {
      server.roomSeen.push(Object.assign({ room: decodeURIComponent(mseen[1]) }, body));
      return function () {
        server.trail.push('seen:' + decodeURIComponent(mseen[1]) + ':' + body.id);
        return [200, { seen: body.id }];
      };
    }
    const msnooze = /^\/api\/rooms\/([^/]+)\/home-snooze$/.exec(url);
    if (method === 'POST' && msnooze) {
      server.snoozes.push(Object.assign({ room: decodeURIComponent(msnooze[1]) }, body));
      return function () {
        if (server.onSnooze) server.onSnooze(body);
        return [server.snoozeFails ? 404 : 200, server.snoozeFails ? { message: server.snoozeFails } : { snoozed_at: TS }];
      };
    }
    const mv = /^\/api\/rooms\/([^/]+)\/review$/.exec(url);
    if (method === 'POST' && mv) {
      server.moves.push(Object.assign({ room: decodeURIComponent(mv[1]) }, body));
      return function () { return [server.moveFails ? 400 : 200, server.moveFails ? { message: server.moveFails } : { ok: true, boards: [] }]; };
    }
    // join, add someone or leave a public room (§63): the listing follows, as the broker's does
    const mp = /^\/api\/rooms\/([^/]+)\/people$/.exec(url);
    if (method === 'POST' && mp) {
      server.peopleCalls = (server.peopleCalls || []).concat([Object.assign({ room: decodeURIComponent(mp[1]) }, body)]);
      const r = server.rooms.find(function (x) { return x.name === '#' + decodeURIComponent(mp[1]); });
      if (r && body.name === 'alice') {
        r.member = body.action === 'add';
        r.joined_with = '';
        r.people = (r.people || []).filter(function (n) { return n !== 'alice'; }).concat(r.member ? ['alice'] : []);
      }
      return function () { return [200, { text: 'ok', room: r ? roomDict(r) : null }]; };
    }
    if (method === 'GET' && url === '/api/people') {
      return function () { return [200, { people: server.people || [] }]; };
    }
    if (method === 'GET' && url === '/api/rooms') {
      return function () { return [200, { rooms: server.rooms.map(roomDict), closed: server.closed }]; };
    }
    if (method === 'POST' && url === '/api/rooms') {
      if (server.onCreate) server.onCreate(body.name);
      server.rooms = server.rooms.concat([{ id: 9, name: body.name, created_at: 900 }]);
      return function () { return [200, { room: roomDict(server.rooms[server.rooms.length - 1]) }]; };
    }
    if (method === 'GET' && url === '/api/closed-rooms') return function () { return [200, { rooms: [] }]; };
    const m = /^\/api\/rooms\/([^/]+)\/command$/.exec(url);
    if (method === 'POST' && m) {
      server.commands.push(body.text);
      const got = server.onCommand ? server.onCommand(decodeURIComponent(m[1]), body.text)  // side effects now
        : { ok: true, text: 'ok' };
      return function () { return [200, got]; };
    }
    const ms = /^\/api\/rooms\/([^/]+)\/say$/.exec(url);
    if (method === 'POST' && ms) {
      server.said.push(body.text);
      server.saidBodies.push(body);
      if (server.onSay) server.onSay(body);
      return function () { return [200, { ok: true }]; };
    }
    const ml = /^\/api\/rooms\/([^/]+)\/members$/.exec(url);
    if (method === 'GET' && ml) {
      return function () { return [200, { members: server.members[decodeURIComponent(ml[1])] || [] }]; };
    }
    const md = /^\/api\/rooms\/([^/]+)\/members\/([^/]+)$/.exec(url);
    if (method === 'GET' && md) {
      const key = decodeURIComponent(md[1]) + '/' + decodeURIComponent(md[2]);
      return function () {
        const d = server.details[key];
        return d ? [200, d] : [404, { error: 'not_found', message: key + ' is not in the room' }];
      };
    }
    // a room's Mentions or Files (§64): onFilter(slug, params) answers, an empty page when a scenario sets none
    const mf = /^\/api\/rooms\/([^/]+)\/filter\?(.*)$/.exec(url);
    if (method === 'GET' && mf) {
      server.filterGets = (server.filterGets || []).concat([url]);
      const slug = decodeURIComponent(mf[1]);
      const params = Object.fromEntries(new URLSearchParams(mf[2]));
      return function () {
        return [200, server.onFilter ? server.onFilter(slug, params) : { messages: [], next: null }];
      };
    }
    const mc = /^\/api\/rooms\/([^/]+)\/call$/.exec(url);
    if (method === 'GET' && mc) {
      const slug = decodeURIComponent(mc[1]);
      return function () { return [200, { room: '#' + slug, call: server.calls[slug] || null }]; };
    }
    return function () { return [404, { message: 'no route ' + method + ' ' + url }]; };
  }

  function respond(key, answer, resolve) {
    let status;
    let data;
    if (server.fail.has(key)) {
      server.fail.delete(key);
      status = 500;
      data = { message: 'broker hiccup' };
    } else {
      [status, data] = answer();
    }
    resolve({ status: status, ok: status < 400, statusText: String(status), json: async function () { return data; } });
  }

  function fetch(url, opts) {
    const method = opts.method || 'GET';
    const key = method + ' ' + url;
    const answer = route(method, url, opts.body ? JSON.parse(opts.body) : null);
    return new Promise(function (resolve) {
      if (server.holdNext.has(key)) {
        server.holdNext.delete(key);
        server.held.push({ key: key, go: function () { respond(key, answer, resolve); } });
      } else {
        setImmediate(function () { respond(key, answer, resolve); });
      }
    });
  }

  server.release = function (key) {
    const i = server.held.findIndex(function (h) { return h.key === key; });
    if (i < 0) throw new Error('nothing held for ' + key);
    server.held.splice(i, 1)[0].go();
  };

  const sockets = [];
  const held = [];
  let heldId = 0;
  server.fireHome = function () { const fs = held.splice(0); for (const h of fs) h.f(); };
  server.heldHome = function () { return held.length; };
  class WebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.sent = [];
      this.listeners = {};
      sockets.push(this);
    }
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
    send(data) { this.sent.push(JSON.parse(data)); }
    fire(t, ev) { for (const f of this.listeners[t] || []) f(ev); }
    open() { this.readyState = 1; this.fire('open', {}); }
    deliver(frame) { this.fire('message', { data: JSON.stringify(frame) }); }
  }
  WebSocket.OPEN = 1;

  const location = {
    protocol: 'http:', host: '127.0.0.1:7419', hostname: '127.0.0.1', pathname: '/', hash: '',
    replace(u) { this.replaced = u; },
  };
  const history = {
    replaceState(_s, _t, u) { location.hash = String(u).startsWith('#') ? String(u) : ''; },
  };

  const ctx = {
    document: document, location: location, history: history, fetch: fetch, WebSocket: WebSocket,
    console: console, Date: Date, JSON: JSON, Map: Map, Set: Set, Promise: Promise, Error: Error,
    // Home's two refresh delays (750 and 10100 ms, app.js) are held until a scenario calls fireHome(): no sleeping
    setTimeout: function (f, ms) {
      if (ms === 750 || ms === 10100) { held.push({ id: ++heldId, f: f }); return heldId; }
      return setTimeout(f, ms);
    },
    clearTimeout: function (id) {
      const i = held.findIndex(function (h) { return h.id === id; });
      if (i >= 0) held.splice(i, 1); else clearTimeout(id);
    },
    setInterval: function () { return 0; }, clearInterval: function () {},  // the ping and refresh timers
    encodeURIComponent: encodeURIComponent, decodeURIComponent: decodeURIComponent, URL: URL,
    URLSearchParams: URLSearchParams,
    // a painted frame: the next setImmediate turn, which settle() runs
    requestAnimationFrame: function (f) { return setImmediate(function () { f(0); }); },
    // the attribute half of a MutationObserver: class changes on the elements it observes (ClassList tells them)
    MutationObserver: class {
      constructor(cb) { this.cb = cb; this.records = []; }
      observe(el, opts) {
        (el.observers = el.observers || []).push({ obs: this, filter: (opts && opts.attributeFilter) || null });
      }
      flush() { const r = this.records; this.records = []; if (r.length) this.cb(r, this); }
      disconnect() {}
    },
    innerWidth: 1000, innerHeight: 800,
  };
  ctx.window = ctx;
  ctx.window.alert = function (m) { throw new Error('alert: ' + m); };
  ctx.window.prompt = function () { return null; };
  ctx.window.confirm = function () { throw new Error('native confirm called'); };
  vm.createContext(ctx);
  // as index.html loads them: md.js (window.SBMarkdown) first, then app.js
  if (fs.existsSync(MD)) vm.runInContext(fs.readFileSync(MD, 'utf8'), ctx, { filename: 'md.js' });
  vm.runInContext(fs.readFileSync(APP, 'utf8'), ctx, { filename: 'app.js' });

  return { document: document, server: server, sockets: sockets, location: location, window: ctx, layout: layout,
           $: document.getElementById.bind(document) };
}

async function settle() {
  for (let i = 0; i < 50; i++) await new Promise(function (r) { setImmediate(r); });
}

async function boot(w) {
  for (const f of w.document.listeners.DOMContentLoaded) f();
  await settle();
  const ws = w.sockets[w.sockets.length - 1];
  ws.open();
  await settle();
  return ws;
}

function lines(w) {
  return w.$('log').children.map(function (c) { return c.textContent; });
}

function hellos(ws) {
  return ws.sent.filter(function (f) { return f.t === 'hello'; });
}

function report(w, ws, extra) {
  const tabs = w.$('tabs').children.map(function (c) { return c.dataset.room; });
  return Object.assign({
    log: lines(w),
    logHidden: w.$('log').classList.contains('hidden'),
    tabs: tabs,
    title: w.document.title,
    hellos: hellos(ws),
  }, extra || {});
}

async function send(w, text) {
  w.$('input').value = text;
  w.$('composer').dispatch('submit', { preventDefault() {} });
}

// ------------------------------------------------------------ tree helpers
function walk(node, fn) {
  if (!(node instanceof El)) return;
  fn(node);
  for (const c of node.children) walk(c, fn);
}

function findAll(root, pred) {
  const out = [];
  walk(root, function (n) { if (pred(n)) out.push(n); });
  return out;
}

function key(el, k, extra) {
  el.dispatch('keydown', Object.assign({ key: k, preventDefault() {}, stopPropagation() {} }, extra || {}));
}

function type(w, text) {
  const input = w.$('input');
  input.value = text;
  input.dispatch('input', {});
}

function click(el) { el.dispatch('click', { target: el, preventDefault() {}, stopPropagation() {} }); }

function memberButton(w, name) {
  const b = findAll(w.$('buddy-list'), function (n) { return n.tag === 'button' && n.dataset.name === name; })[0];
  if (!b) throw new Error('no member row for ' + name);
  return b;
}

const TS = 1790000000;

// a room with the four agents of the approved mockups (Chosen.dc): one approvals-off, one
// parked, one on a remote machine
const MEMBERS = [
  { name: 'claude-1', harness: 'claude', status: 'idle', tier: 'claude:https', tier_note: '', away: null,
    approval_mode: 'prompting', held: false, queued: 0, inflight: 0, parked: false, parked_reason: null, host: '' },
  { name: 'codex-1', harness: 'codex', status: 'busy', tier: 'codex:https', tier_note: '', away: null,
    approval_mode: 'bypass', held: false, queued: 2, inflight: 1, parked: false, parked_reason: null, host: '' },
  { name: 'devin-1', harness: 'devin', status: 'idle', tier: 'devin:https', tier_note: '', away: null,
    approval_mode: 'prompting', held: false, queued: 4, inflight: 0, parked: true,
    parked_reason: 'its turn ended without wait()', host: '' },
  { name: 'bench', harness: 'claude', status: 'idle', tier: 'claude:https', tier_note: '', away: null,
    approval_mode: 'prompting', held: false, queued: 0, inflight: 0, parked: false, parked_reason: null,
    host: 'fpga-pi' },
];

function chat(id, from, text, extra) {
  return Object.assign({ id: id, ts: TS + id, kind: 'chat', from: from, harness: 'claude', sender_kind: 'agent',
                         via: 'mcp', text: text, reply_to: null, mentions: [], host: null }, extra || {});
}

async function buildRoom(members) {
  const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
  w.location.hash = '#build';
  const ws = await boot(w);
  if (members) {
    ws.deliver({ t: 'members', room: '#build', members: members });
    await settle();
  }
  return { w: w, ws: ws };
}

async function buildRoomWithMe(me, members) {
  const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
  w.server.me = me;
  w.location.hash = '#build';
  const ws = await boot(w);
  ws.deliver({ t: 'members', room: '#build', members: members });
  await settle();
  return { w: w, ws: ws };
}

function rowInfo(w) {
  return w.$('log').children.map(function (c) {
    return { cls: c.className, role: c.attrs.role || null, text: c.textContent, from: c.dataset.from || null,
             id: c.dataset.id || null };
  });
}

const CLOSE_REPLY = 'closed #build: 2 agent(s) removed (1 on fpga-pi); history kept.' +
  ' The name is free again; reopen this room from Closed rooms in the web UI';

// A room tab's badge (red count, addressed to you) and quiet dot (other activity), by name.
function tabInfo(w, name) {
  const b = findAll(w.$('tabs'), function (n) { return n.tag === 'button' && n.dataset.room === name; })[0];
  if (!b) return null;
  const badge = findAll(b, function (n) { return n.classList.contains('badge'); })[0];
  const dot = findAll(b, function (n) { return n.classList.contains('dot'); })[0];
  return {
    badge: badge ? { text: badge.textContent, label: badge.attrs['aria-label'] } : null,
    quietDot: dot ? { label: dot.attrs['aria-label'] } : null,
  };
}

function roomsBadge(w) {
  return { text: w.$('rooms-badge').textContent, hidden: w.$('rooms-badge').classList.contains('hidden') };
}

// ---------------------------------------------------------------- scenarios

const QUESTION_CARD = { kind: 'question', room: '#build', slug: 'build', id: 7, from: 'codex-1', from_kind: 'agent',
  harness: 'codex', host: null, text: 'Keep the old upload endpoint, or remove it?', ts: TS - 720, more: 0 };
const BOARD_CARD = { kind: 'board', room: '#build', slug: 'build', url: 'https://example.com/shop/pull/7', ts: TS - 3600, need: 3,
  agents: ['claude-1', 'codex-1'], items: [
    { label: 'Q1', kind: 'question', state: 'open', title: 'Keep v1?', raised_by: 'claude-1', owner: '', options: ['Keep it', 'Remove it'],
      recommend: 1, moves: ['answer'], insist_line: '', updated_at: TS - 3600 },
    { label: 'F2', kind: 'finding', state: 'contested', title: 'Limit is too low', raised_by: 'claude-1', owner: '', options: [],
      recommend: null, moves: ['concede', 'drop'], insist_line: 'Insists: it breaks uploads', updated_at: TS - 3000 },
    { label: 'F3', kind: 'finding', state: 'fixed', title: 'Old path', raised_by: 'claude-1', owner: 'codex-1', options: [],
      recommend: null, moves: ['confirm'], insist_line: '', updated_at: TS - 2000 }] };

function homeBody(over) {
  return Object.assign({
    now: TS, since: TS - 3600, waiting: [QUESTION_CARD], waiting_total: 1,
    done: [{ kind: 'turn', room: '#uploads', slug: 'uploads', who: 'claude-1', harness: 'claude', ts: TS - 1200, id: 5,
             text: 'raised the upload limit' }], done_total: 1,
    live: [{ kind: 'agent', room: '#build', slug: 'build', agent: 'codex-1', harness: 'codex', host: '', busy: true,
             note: 'Reviewing the upload fix', claim: null }],
  }, over || {});
}

const SCENARIOS = {
  // Only a fixed item that someone has confirmed gets the card's check (#427): not a fix still
  // waiting for its raiser, and not any other state. A live frame that confirms one adds it.
  async review_confirmed_check() {
    const { w, ws } = await buildRoom();
    // every field a card and the header read, as the broker sends them (a board missing one throws)
    const item = function (label, state, extra) {
      return Object.assign({ label: label, kind: label[0] === 'Q' ? 'question' : 'finding', state: state,
        title: 'title of ' + label, detail: '', file: '', lines: '', raised_by: 'codex-1', owner: '', commit: '',
        proof: '', confirmed_by: '', outdated_head: '', deferred_to: '', reason: '', options: [], recommend: null,
        answer: '', answered_by: '', needs_person: false, lines_url: null, commit_url: null, history: [] },
        extra || {});
    };
    const items = [
      item('F1', 'fixed', { owner: 'claude-1', confirmed_by: 'codex-1' }),  // confirmed by its raiser
      item('F2', 'fixed', { owner: 'claude-1', confirmed_by: 'alice' }),    // confirmed by a person
      item('F3', 'fixed', { owner: 'claude-1' }),                           // awaiting its raiser
      item('F4', 'raised'),
      item('F5', 'conceded', { owner: 'claude-1' }),
      item('F6', 'contested', { needs_person: true }),
      item('F7', 'dropped', { reason: 'not a bug' }),
      item('F8', 'dropped', { deferred_to: 'SHOP-9' }),
      item('Q1', 'open', { needs_person: true, options: ['yes', 'no'] }),
      item('Q2', 'answered', { answer: 'yes', answered_by: 'alice' }),
    ];
    const board = { id: 7, url: 'https://example.com/shop/pull/7', forge: null, head: '4f2c9e1a7b30',
                    opened_by: 'codex-1', opened_at: 1, settled: false, counts: {}, items: items,
                    plan: { summary: '', comments: [] }, agents: ['claude-1', 'codex-1'],
                    agent_people: {}, posted_at: null, posted_by: null };
    w.server.boards.build = board;  // what opening the board reads back
    ws.deliver({ t: 'review', room: '#build', boards: [board] });
    click(w.$('board-toggle'));
    await settle();
    const checked = function () {
      return items.filter(function (i) {
        const card = findAll(w.$('board'), function (n) { return n.dataset.item === i.label; })[0];
        return findAll(card, function (n) {
          return n.classList.contains('board-confirmed') && n.classList.contains('ic-check');
        }).length === 1;
      }).map(function (i) { return i.label; });
    };
    const cards = findAll(w.$('board'), function (n) { return n.classList.contains('board-card'); }).length;
    const before = checked();
    items[2] = { ...items[2], confirmed_by: 'codex-1' };
    w.server.boards.build = { ...board, items: items };
    ws.deliver({ t: 'review', room: '#build', boards: [w.server.boards.build] });
    await settle();
    return { cards: cards, before: before, after: checked() };
  },
  // A rooms frame whose listing looks unchanged (the room was closed, which dropped this page's
  // subscription, then reopened under the same id before the listing was served).
  async rooms_frame_hellos_again() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.location.hash = '#build';
    const ws = await boot(w);
    ws.sent.length = 0;
    ws.deliver({ t: 'rooms', rooms: [] });  // the close's frame; the listing already has #build again
    await settle();
    return report(w, ws);
  },

  // The resync after a (re)connect fails: the socket must still follow the tabs it has.
  async resync_fails_on_open() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    for (const f of w.document.listeners.DOMContentLoaded) f();
    await settle();
    w.server.fail.add('GET /api/rooms');
    const ws = w.sockets[0];
    ws.open();
    await settle();
    return report(w, ws);
  },

  // More rooms than one hello may name: the broker refuses a hello over 64 rooms and closes the
  // socket, so the page says hello in batches (each room once, none over 64).
  async hello_batches_many_rooms() {
    const rooms = [];
    for (let i = 0; i < 70; i++) rooms.push({ id: i + 1, name: '#room-' + String(i).padStart(2, '0'), created_at: 100 + i });
    const w = makeWorld(rooms);
    w.location.hash = '#room-00';
    const ws = await boot(w);
    const sent = hellos(ws).map(function (h) { return h.rooms; });
    return { sizes: sent.map(function (r) { return r.length; }), all: [].concat(...sent), names: rooms.map(function (r) { return r.name; }) };
  },

  // /close from the composer: the reply must still be on screen after the tab is pruned.
  async close_reply_frame_late() { return closeScenario(true, true); },
  async close_reply_frame_first() { return closeScenario(true, false); },
  async close_reply_last_room() { return closeScenario(false, true); },

  // The active room was closed and a new room took its name (another id).
  async replaced_active_room() { return replacedScenario(2, 200); },
  // ... or it was deleted and re-created, which reused its id (only created_at differs).
  async reused_id_room() { return replacedScenario(1, 200); },

  // Chat bodies are Markdown (md.js): markup renders, raw HTML stays text, a non-http(s)
  // link is never a link.
  async markdown_in_log() {
    const { w, ws } = await buildRoom(MEMBERS);
    const bad = 'java' + 'script:alert(1)';
    ws.deliver({ t: 'msg', room: '#build', msg: chat(10, 'claude-1', '**hi** <b>x</b> [a](' + bad + ')') });
    await settle();
    const log = w.$('log');
    return report(w, ws, {
      rows: rowInfo(w),
      strong: findAll(log, function (n) { return n.tag === 'strong'; }).map(function (n) { return n.textContent; }),
      hrefs: findAll(log, function (n) { return n.href !== undefined || n.attrs.href !== undefined; }).length,
      anchors: findAll(log, function (n) { return n.tag === 'a'; }).length,
      blocked: findAll(log, function (n) { return n.classList.contains('md-blocked'); }).length,
      bodyText: findAll(log, function (n) { return n.classList.contains('msg-text'); }).map(function (n) { return n.textContent; }),
    });
  },

  // A second message from the same sender within 5 minutes is a continuation row; another
  // sender, or a reply, starts a new group.
  async grouped_continuation() {
    const { w, ws } = await buildRoom(MEMBERS);
    ws.deliver({ t: 'msg', room: '#build', msg: chat(10, 'claude-1', 'first') });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(11, 'claude-1', 'second') });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(12, 'codex-1', 'other', { harness: 'codex' }) });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(13, 'codex-1', 'a reply', { harness: 'codex', reply_to: 10 }) });
    await settle();
    return report(w, ws, { rows: rowInfo(w) });
  },

  // Focus mode (#99): which messages collapse (an agent message not addressed to alice - the
  // same addressedToMe check as the room badges, #109) and which don't; a click expands just
  // the row clicked, and Focus off rebuilds every row back to normal. Issue #138: an agent's
  // own @humans (id 15) is addressed to alice too, so it never collapses either.
  async focus_mode_collapsing() {
    const { w, ws } = await buildRoom(MEMBERS);
    ws.deliver({ t: 'msg', room: '#build', msg: { id: 9, ts: TS + 9, kind: 'chat', from: 'alice', sender_kind: 'human',
                                                    via: 'web', text: 'any update on the sweep?', reply_to: null,
                                                    mentions: [], host: null } });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(10, 'claude-1', 'on it, checking now', { reply_to: 9 }) });
    ws.deliver({ t: 'msg', room: '#build',
      msg: chat(11, 'codex-1', '@alice take a look', { harness: 'codex', mentions: ['alice'] }) });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(12, 'devin-1', 'nothing unusual here', { harness: 'devin' }) });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(13, 'codex-1', 'thanks', { harness: 'codex', reply_to: 10 }) });
    ws.deliver({ t: 'msg', room: '#build', msg: { id: 14, ts: TS + 14, kind: 'chat', from: 'alice', sender_kind: 'human',
                                                    via: 'web', text: 'thanks all', reply_to: null, mentions: [], host: null } });
    ws.deliver({ t: 'msg', room: '#build',
      msg: chat(15, 'claude-1', '@humans need a decision: ship tonight or wait?', { mentions: ['humans'] }) });
    ws.deliver({ t: 'msg', room: '#build', msg: { id: 16, ts: TS + 16, kind: 'chat', from: 'alice', sender_kind: 'human',
                                                    via: 'web', text: '@humans I can decide', reply_to: null,
                                                    mentions: ['humans'], host: null } });
    await settle();
    const before = rowInfo(w);  // Focus off: nobody is marked collapsible yet

    click(w.$('focus-toggle'));
    await settle();
    const on = { pressed: w.$('focus-toggle').attrs['aria-pressed'], rows: rowInfo(w) };

    // expand only devin-1's collapsed message (id 12) by clicking its summary
    const devinRow = findAll(w.$('log'), function (n) { return n.dataset && n.dataset.id === '12'; })[0];
    const summary = findAll(devinRow, function (n) { return n.classList.contains('collapsed-line'); })[0];
    click(summary);
    await settle();
    const expanded = { rows: rowInfo(w), summaryText: summary.textContent };

    click(w.$('focus-toggle'));
    await settle();
    const off = { pressed: w.$('focus-toggle').attrs['aria-pressed'], rows: rowInfo(w) };

    return { before: before, on: on, expanded: expanded, off: off };
  },

  // A warn notice is a red row, announced (role=alert) only when it arrives live.
  async warn_notice() {
    const { w, ws } = await buildRoom(MEMBERS);
    ws.deliver({ t: 'msg', room: '#build', msg: { id: 10, ts: TS, kind: 'notice', from: 'switchboard', sender_kind: 'system',
                                                    text: 'loop guard: 30 agent messages in a row; #build paused', level: 'warn',
                                                    mentions: [] } });
    ws.deliver({ t: 'msg', room: '#build', msg: { id: 11, ts: TS + 1, kind: 'notice', from: 'switchboard', sender_kind: 'system',
                                                    text: 'devin-1 is parked', mentions: [] } });
    await settle();
    return report(w, ws, { rows: rowInfo(w) });
  },

  // The Members list keeps every flag of the old buddy list.
  async member_flags() {
    const { w, ws } = await buildRoom(MEMBERS);
    return report(w, ws, {
      buddies: w.$('buddy-list').textContent,
      agentsTitle: w.$('agents-title').textContent,
      approvals: w.$('st-approvals').textContent,
      approvalsHidden: w.$('st-approvals').classList.contains('hidden'),
      alert: w.$('buddy-alert').textContent,
      roomSub: w.$('room-sub').textContent,
      roomEmptyHidden: w.$('room-empty').classList.contains('hidden'),
    });
  },

  async approvals_chip_cases() {
    const one = await buildRoom(MEMBERS);
    const oneText = one.w.$('st-approvals').textContent;
    const manyMembers = MEMBERS.map(function (m) { return m.name === 'bench' ? m : { ...m, approval_mode: 'bypass' }; });
    const many = await buildRoom(manyMembers);
    const mixedMembers = MEMBERS.map(function (m) { return Object.assign({}, m, {
      approval_mode: m.name === 'codex-1' || m.name === 'claude-1' ? 'bypass' : 'unknown',
    }); });
    const mixed = await buildRoom(mixedMembers);
    return {
      one: oneText,
      many: many.w.$('st-approvals').textContent,
      mixed: mixed.w.$('st-approvals').textContent,
      mixedTip: mixed.w.$('approvals-tip').textContent,
    };
  },

  async member_flag_tooltips() {
    const members = MEMBERS.map(function (m) { return m.name === 'bench' ? Object.assign({}, m, { approval_mode: 'unknown' }) : m; });
    const { w, ws } = await buildRoom(members);
    const list = w.$('buddy-list');
    const flags = findAll(list, function (n) { return n.classList && n.classList.contains('approval-flag'); });
    return report(w, ws, {
      warnings: findAll(list, function (n) { return n.classList && n.classList.contains('m-warn'); }).length,
      flags: flags.map(function (f) { return { role: f.attrs.role, tabindex: f.attrs.tabindex, label: f.attrs['aria-label'] }; }),
    });
  },

  // An unknown approval mode may also let the agent act without asking.
  async unknown_approval_mode() {
    const members = MEMBERS.map(function (m) { return m.name === 'codex-1' ? { ...m, approval_mode: 'unknown' } : m; });
    const { w, ws } = await buildRoom(members);
    const row = memberButton(w, 'codex-1');
    const flag = findAll(w.$('buddy-list'), function (n) { return n.classList.contains('flag-unknown'); })[0];
    click(row);
    return report(w, ws, {
      row: row.textContent,
      flagLabel: flag.attrs['aria-label'],
      chipTip: w.$('approvals-tip').textContent,
      inspector: w.$('insp-body').textContent,
    });
  },

  // Cloud agents (#1083, §49.16): waiting messages are a neutral line, never "Parked", and a connection whose
  // client is Claude Code's shows as Claude Code (label and tile only: the tier stays cloud).
  // An agent's look (#1281): the tile and its badge in Members and the log, no badge at 16 px, a colour the page
  // doesn't know drawn as today, a members frame that changes it repainting the lines already there, and the
  // letters and colour the dialog opens with.
  async agent_look() {
    const base = MEMBERS[0];
    const names = ['dispatch-linux', 'claude-1', 'codex', 'odd', 'bad'];
    const looks = {
      'dispatch-linux': { color: 'teal', letters: 'DL' },
      odd: { color: 'chartreuse', letters: 'OD' },
      bad: { color: 'teal', letters: '<b>' },
    };
    const members = names.map(function (n) {
      return Object.assign({}, base, { name: n, host: '', harness: n === 'codex' ? 'codex' : 'claude' },
        looks[n] ? { look: looks[n] } : {});
    });
    const { w, ws } = await buildRoom(members);
    const tile = function (a) {
      const badge = a.children.filter(function (c) { return c.classList && c.classList.contains('look-badge'); })[0];
      const letters = a.children.filter(function (c) { return c.classList && c.classList.contains('look-letters'); })[0];
      return { cls: a.className, letters: letters ? letters.textContent : null, badge: badge ? badge.className : null,
               text: a.textContent };
    };
    const tiles = function (root) {
      return findAll(root, function (n) {
        return n.classList && n.classList.contains('avatar') && !n.classList.contains('look-badge') &&
          !n.classList.contains('human') && !n.classList.contains('sys');
      }).map(tile);
    };
    const line = function (id, from, extra) {
      ws.deliver({ t: 'msg', room: '#build', msg: chat(id, from, 'line ' + id, extra || {}) });
    };
    line(10, 'dispatch-linux', { look: looks['dispatch-linux'] });
    line(11, 'claude-1');
    line(12, 'codex', { harness: 'codex', reply_to: 10 });
    await settle();
    const out = { members: tiles(w.$('buddy-list')), log: tiles(w.$('log')) };
    const changed = members.map(function (m) {
      if (m.name === 'dispatch-linux') return Object.assign({}, m, { look: { color: 'pink', letters: 'P' } });
      if (m.name === 'codex') return Object.assign({}, m, { look: { color: 'blue', letters: 'CX' } });
      return m;
    });
    ws.deliver({ t: 'members', room: '#build', members: changed });
    await settle();
    out.changed = tiles(w.$('log'));
    ws.deliver({ t: 'members', room: '#build', members: members.map(function (m) {
      const n = Object.assign({}, m);
      delete n.look;
      return n;
    }) });
    await settle();
    out.cleared = tiles(w.$('log'));

    // the dialog, for an admin
    w.server.me = { human: 'alice', can_set_icons: true };
    const other = await buildRoomWithMe(w.server.me, members);
    const dialog = async function (name) {
      click(memberButton(other.w, name));
      await settle();
      const open = findAll(other.w.$('insp-body'), function (n) { return n.id === 'insp-look'; })[0];
      click(open);
      await settle();
      const dlg = other.w.$('app-dialog');
      const radios = findAll(dlg, function (n) { return n.tag === 'input' && n.type === 'radio'; });
      const got = {
        letters: findAll(dlg, function (n) { return n.id === 'app-dialog-look-letters'; })[0].value,
        color: radios.filter(function (r) { return r.checked; }).map(function (r) { return r.value; }),
        names: radios.map(function (r) { return r.attrs['aria-label']; }),
        clear: findAll(dlg, function (n) { return n.id === 'app-dialog-look-clear'; }).map(function (n) { return n.textContent; }),
      };
      dlg.close('cancel');
      await settle();
      return got;
    };
    out.dialogs = {};
    for (const n of ['dispatch-linux', 'claude-1', 'codex']) out.dialogs[n] = await dialog(n);
    const plain = await buildRoom(members);
    click(memberButton(plain.w, 'claude-1'));
    await settle();
    out.plainButtons = findAll(plain.w.$('insp-body'), function (n) { return n.id === 'insp-look'; }).length;
    return out;
  },

  // A look is one agent's in every room (#1281): a members frame of a room it is in changes its lines in the room
  // shown and in one that isn't, both rooms it has left, and leaves the same name on another device alone. So does the first frame that has it.
  async agent_look_rooms() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#docs', created_at: 101 },
      { id: 3, name: '#ops', created_at: 102 }]);
    w.location.hash = '#build';
    const ws = await boot(w);
    const agent = Object.assign({}, MEMBERS[0], { name: 'scout', host: '', harness: 'claude' });
    ws.deliver({ t: 'members', room: '#ops', members: [agent] });
    for (const room of ['#build', '#docs']) {
      ws.deliver({ t: 'members', room: room, members: [] });  // it has left both
      const id = room === '#build' ? 10 : 20;
      ws.deliver({ t: 'msg', room: room, msg: chat(id, 'scout', 'mine') });
      ws.deliver({ t: 'msg', room: room, msg: chat(id + 1, 'scout', 'another device', { host: 'desk' }) });
    }
    await settle();
    const tiles = function () {
      return findAll(w.$('log'), function (n) {
        return n.classList && n.classList.contains('avatar') && !n.classList.contains('look-badge') &&
          !n.classList.contains('human') && !n.classList.contains('sys');
      }).map(function (n) { return n.className; });
    };
    const change = async function (look) {
      ws.deliver({ t: 'members', room: '#ops', members: [Object.assign({}, agent, look ? { look: look } : {})] });
      await settle();
    };
    const show = async function (room) {
      click(findAll(w.$('tabs'), function (n) { return n.tag === 'button' && n.dataset.room === room; })[0]);
      await settle();
      return tiles();
    };
    const out = { before: tiles() };
    await change({ color: 'teal', letters: 'SC' });
    out.shown = tiles();
    out.notShown = await show('#docs');
    await change(null);
    out.cleared = tiles();
    out.clearedOther = await show('#build');
    // it leaves #ops and is back with a look set before this page heard it had joined: no change to see, only the look
    ws.deliver({ t: 'members', room: '#ops', members: [] });
    await change({ color: 'pink', letters: 'SC' });
    out.firstSeen = tiles();
    out.firstSeenOther = await show('#docs');
    ws.deliver({ t: 'members', room: '#ops', members: [] });
    await change(null);  // and back again, cleared meanwhile
    out.firstSeenCleared = tiles();
    out.firstSeenClearedOther = await show('#build');
    return out;
  },

  // Usage folds an agent's rooms into one row (#1281). A row is one name, harness and device, so one agent, whose
  // look every room's row carries; a change on a members frame of any room reaches its rows and no other agent's.
  // Both of its lists.
  async usage_looks() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.location.hash = '#build';
    const teal = { color: 'teal', letters: 'TL' };
    // [name, host, look]: each in two rooms the page doesn't have
    const who = [['planner', '', teal], ['planner', 'desk', null], ['scribe', '', null]];
    const agents = [], reviews = [];
    for (const c of who) {
      for (const room of ['#r0', '#r1']) {
        const base = Object.assign({ name: c[0], harness: 'codex', host: c[1], room: room }, c[2] ? { look: c[2] } : {});
        agents.push(Object.assign({ wakes_today: 1, wakes_week: 1, posts_today: 0, posts_week: 0 }, base));
        const win = { raised: 1, confirmed: 0, dropped: 0 };
        reviews.push(Object.assign({ today: win, week: win }, base));
      }
    }
    w.server.usage = { agents: agents, reviews: { agents: reviews }, rooms: [] };
    const ws = await boot(w);
    const member = Object.assign({}, MEMBERS[0], { name: 'planner', host: '', harness: 'codex', look: teal });
    ws.deliver({ t: 'members', room: '#build', members: [member] });
    click(w.$('usage-nav'));
    await settle();
    w.$('usage').querySelector = function () { return null; };  // the switch looks for itself, to keep the focus
    w.$('usage').querySelectorAll = function () { return []; };  // and so does a redraw
    const tiles = function (id) {
      const list = findAll(w.$('usage'), function (n) { return n.id === id; })[0];
      return list.children.map(function (li) {
        const tile = findAll(li, function (n) { return n.classList && n.classList.contains('avatar'); })[0];
        const name = findAll(li, function (n) { return n.classList && n.classList.contains('usage-agent-name'); })[0];
        return name.textContent.split(' · ')[0] + ' ' + tile.className;
      }).sort();
    };
    const both = function () { return { agents: tiles('usage-agents'), reviews: tiles('usage-reviews') }; };
    const out = { first: both() };
    ws.deliver({ t: 'members', room: '#build',
      members: [Object.assign({}, member, { look: { color: 'pink', letters: 'PK' } })] });
    await settle();
    out.changed = both();
    return out;
  },

  async cloud_members() {
    const cloud = { harness: 'cloud', status: 'idle', tier: 'cloud', tier_note: 'pull only', away: null,
      approval_mode: 'unknown', held: false, inflight: 0, parked: false, parked_reason: null, host: 'phone' };
    const members = [
      { ...cloud, name: 'pull-1', queued: 2, unread_note: '2 unread: it reads when you ask it to' },
      { ...cloud, name: 'wake-1', queued: 1, unread_note: '1 unread: its routine wakes it',
        routine: { at: TS, ok: true, result: 'started', broken: null } },
      { ...cloud, name: 'broken-1', queued: 1, unread_note: '1 unread: its routine wake stopped',
        routine: { at: TS, ok: false, result: 'failed', broken: 'the routine was removed' } },
      { ...cloud, name: 'cc-1', queued: 0, shown_as: 'claude' },  // a token made in Settings: no avatar slot
    ];
    const { w, ws } = await buildRoom(members);
    // the client it reported is in the detail only, never in the members frame (#1083)
    w.server.details['build/cc-1'] = { room: '#build', session: { id: null, why: 'x' }, queued: [], timeline: [],
      member: { ...members[3], client_name: 'claude-code', client_version: '2.1.0' } };
    const rows = {};
    const lis = findAll(w.$('buddy-list'), function (n) { return n.tag === 'li'; });
    for (const m of members) rows[m.name] = lis.filter(function (n) { return n.textContent.indexOf(m.name) > -1; }).map(function (n) { return n.textContent; }).join('|');
    const avatars = findAll(w.$('buddy-list'), function (n) { return n.classList && n.classList.contains('avatar'); })
      .map(function (n) { return n.textContent + ':' + [...n.classList.s].filter(function (c) { return c.indexOf('h-') === 0; }).join(''); });
    click(memberButton(w, 'cc-1'));
    await settle();
    return report(w, ws, { rows: rows, avatars: avatars, buddies: w.$('buddy-list').textContent, inspector: w.$('insp-body').textContent,
      alert: w.$('buddy-alert').textContent });
  },

  // A cloud agent's approval warning says who decides (#1086): the same "?" flag and Inspector note, with
  // the text for a routine-woken agent or for a pull-only one.
  async cloud_approval_text() {
    const cloud = { harness: 'cloud', status: 'idle', tier: 'cloud', tier_note: 'pull only', away: null,
      approval_mode: 'unknown', held: false, inflight: 0, parked: false, parked_reason: null, host: 'phone', queued: 0 };
    const members = [
      { ...cloud, name: 'pull-1' },
      { ...cloud, name: 'wake-1', routine: { at: TS, ok: true, result: 'started', broken: null } },
    ];
    const { w, ws } = await buildRoom(members);
    const out = {};
    for (const m of members) {
      const li = findAll(w.$('buddy-list'), function (n) { return n.tag === 'li' && n.textContent.indexOf(m.name) > -1; })[0];
      const flag = findAll(li, function (n) { return n.classList && n.classList.contains('flag-unknown'); })[0];
      click(memberButton(w, m.name));
      await settle();
      out[m.name] = { flag: flag.attrs['aria-label'], inspector: w.$('insp-body').textContent };
    }
    return report(w, ws, out);
  },

  // Header chips: Paused, and the loop guard off.
  async status_chips() {
    const { w, ws } = await buildRoom(MEMBERS);
    ws.deliver({ t: 'room', room: '#build', settings: { paused: true, paused_reason: 'loop guard', hop_limit: 0, hop_count: 7,
                                                         budget_remaining: 0, budget_per_hour: 60 } });
    await settle();
    const on = { t: 'room', room: '#build', settings: { paused: false, hop_limit: 30, hop_count: 3, budget_remaining: 47,
                                                         budget_per_hour: 60 } };
    const first = {
      state: w.$('st-state').textContent, stateBad: w.$('st-state').classList.contains('bad'),
      hops: w.$('st-hops').textContent, hopsHidden: w.$('st-hops').classList.contains('hidden'),
      budget: w.$('st-budget').textContent, budgetBad: w.$('st-budget').classList.contains('bad'),
      paused: w.$('banner-paused').textContent, pausedHidden: w.$('banner-paused').classList.contains('hidden'),
      pauseLabel: w.$('pause-toggle').attrs['aria-label'],
    };
    ws.deliver(on);
    await settle();
    const fill = findAll(w.$('st-budget'), function (n) { return n.classList.contains('meter-fill'); })[0];
    const second = {
      state: w.$('st-state').textContent, hops: w.$('st-hops').textContent, hopsHidden: w.$('st-hops').classList.contains('hidden'),
      budget: w.$('st-budget').textContent, fill: fill ? fill.className : null,
      pausedHidden: w.$('banner-paused').classList.contains('hidden'), pauseLabel: w.$('pause-toggle').attrs['aria-label'],
    };
    // a rate of 0 and a hop limit of 0 are no limit (#965): neither chip is shown, with nothing left over from before
    ws.deliver({ t: 'room', room: '#build', settings: { paused: false, hop_limit: 0, hop_count: 9, budget_remaining: 0, budget_per_hour: 0 } });
    await settle();
    const none = {
      hopsHidden: w.$('st-hops').classList.contains('hidden'), hops: w.$('st-hops').textContent,
      budgetHidden: w.$('st-budget').classList.contains('hidden'), budget: w.$('st-budget').textContent,
      budgetBad: w.$('st-budget').classList.contains('bad'), budgetTitle: w.$('st-budget').title,
    };
    return report(w, ws, { first: first, second: second, none: none });
  },

  // An empty room shows the join hint; the first member hides it.
  async room_empty_hint() {
    const { w, ws } = await buildRoom(null);
    const before = { hidden: w.$('room-empty').classList.contains('hidden'), line: w.$('join-line').textContent };
    ws.deliver({ t: 'members', room: '#build', members: MEMBERS.slice(0, 1) });
    await settle();
    return report(w, ws, { before: before, after: w.$('room-empty').classList.contains('hidden') });
  },

  // The Inspector: opens from a member row, renders from member_dict at once, then from the
  // member-detail GET; only the newest answer counts; a member that leaves closes it.
  async inspector() {
    const { w, ws } = await buildRoom(MEMBERS);
    ws.deliver({ t: 'msg', room: '#build', msg: chat(212, 'claude-1', 'please review parse_port') });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(213, 'codex-1', 'Two issues', { harness: 'codex' }) });
    await settle();
    w.server.details['build/codex-1'] = {
      room: '#build',
      member: Object.assign({}, MEMBERS[1], { joined_at: TS - 600, held_at: null, status_at: TS - 60, status_src: 'hook',
                                              last_seen: TS + 213, last_seen_what: 'said' }),
      session: { id: '3f2a0000000000000000000000c91e', why: '', where: 'this machine' },
      queued: [{ id: 212, prio: 'mention' }, { id: 999, prio: 'chatter' }],
      counts: { pending: 2, offered: 0, handled: 4 },
      timeline: [{ ts: TS + 100, kind: 'offer', path: 'inbox', n: 2, from: ['claude-1', 'bench@fpga-pi'], prio: 'mention' },
                 { ts: TS + 213, kind: 'said', id: 213 }, { ts: TS + 214, kind: 'pass' }],
    };
    w.server.details['build/devin-1'] = {
      room: '#build', member: Object.assign({}, MEMBERS[2], { joined_at: TS - 600, last_seen: null, last_seen_what: null }),
      session: { id: null, why: 'a test session', where: 'this machine' }, queued: [], counts: {},
      timeline: [{ ts: TS + 50, kind: 'parked', reason: 'its turn ended without wait()' }],
    };
    // codex-1's answer is held; devin-1 is opened next and answers first; codex-1's late answer must not win
    w.server.holdNext.add('GET /api/rooms/build/members/codex-1');
    click(memberButton(w, 'codex-1'));
    const early = { body: w.$('insp-body').textContent, inspecting: w.$('pane').classList.contains('inspecting') };
    const sel = rowInfo(w).filter(function (r) { return r.cls.split(' ').includes('sel'); }).map(function (r) { return r.from; });
    click(memberButton(w, 'devin-1'));
    await settle();
    w.server.release('GET /api/rooms/build/members/codex-1');
    await settle();
    const devin = w.$('insp-body').textContent;
    // back to codex-1, answered this time
    click(memberButton(w, 'codex-1'));
    await settle();
    const codex = { body: w.$('insp-body').textContent, pos: w.$('insp-pos').textContent };
    // codex-1 leaves
    ws.deliver({ t: 'members', room: '#build', members: MEMBERS.filter(function (m) { return m.name !== 'codex-1'; }) });
    await settle();
    return report(w, ws, {
      early: early, sel: sel, devin: devin, codex: codex,
      after: { inspecting: w.$('pane').classList.contains('inspecting'), membersOff: w.$('members-view').classList.contains('offscreen') },
    });
  },

  // Whose an agent is (#496): a Members row names its owner only once the `people` frame names
  // more than one person (and drops it again when the second leaves); the Inspector always names
  // the owner and the device; an agent whose owner the broker could not work out shows none.
  async member_owner() {
    const rows = MEMBERS.slice(0, 3).map(function (m, i) {
      return Object.assign({}, m, { owner: [ 'alice', 'bob', null ][i], host: i < 2 ? 'dev-' + i : '' });
    });
    const { w, ws } = await buildRoom(rows);
    const owners = function () {
      return findAll(w.$('buddy-list'), function (n) { return n.classList.contains('m-owner'); })
        .map(function (n) { return n.textContent; });
    };
    const seen = { desktop: owners() };  // a desktop broker sends no people frame
    ws.deliver({ t: 'people', people: ['alice'], online: ['alice'] });
    await settle();
    seen.one = owners();
    ws.deliver({ t: 'people', people: ['alice', 'bob'], online: ['alice'] });
    await settle();
    seen.two = owners();
    ws.deliver({ t: 'people', people: ['alice'], online: ['alice'] });
    await settle();
    seen.back = owners();
    const inspector = async function (name) {
      w.server.details['build/' + name] = { room: '#build', member: rows.find(function (m) { return m.name === name; }),
                                             session: { id: null, why: 'x' }, queued: [], timeline: [] };
      click(memberButton(w, name));
      await settle();
      return findAll(w.$('insp-body'), function (n) { return n.id === 'insp-owner'; }).map(function (n) { return n.textContent; });
    };
    seen.inspector = { alice: await inspector('claude-1'), bob: await inspector('codex-1'), none: await inspector('devin-1') };
    return seen;
  },

  // A public room's members (§63): the sidebar lists the rooms alice is in, with "joined with" the first time,
  // and folds the rest under Other rooms, with a dot when a call is live in one; a message there counts
  // nothing. Opening one is a preview with a Join bar in place of the composer; Join makes it hers, and Leave
  // (the room's menu, then a confirm) makes it a preview again.
  async room_members() {
    const w = makeWorld([
      { id: 1, name: '#build', created_at: 100, people: ['alice', 'bob'] },
      { id: 2, name: '#infra', created_at: 100, people: ['alice'], joined_with: 'claude-2' },
      { id: 3, name: '#ops', created_at: 100, member: false, people: ['bob', 'carol'] },
      { id: 4, name: '#random', created_at: 100, member: false, people: ['bob'] },
    ]);
    w.location.hash = '#build';
    const ws = await boot(w);
    ws.deliver({ t: 'people', people: ['alice', 'bob', 'carol'], online: ['alice'] });
    await settle();
    const side = function () {
      return w.$('tabs').children.map(function (c) {
        if (c.id === 'other-rooms') {
          const live = findAll(c, function (n) { return n.classList.contains('live'); }).length ? ':live' : '';
          return 'toggle:' + c.textContent + (c.attrs['aria-expanded'] === 'true' ? ':open' : '') + live;
        }
        if (c.id === 'other-rooms-list') return c.children.map(function (b) { return b.dataset.room + '|' + b.textContent; });
        return c.dataset.room + '|' + c.textContent;
      });
    };
    const shown = function (id) { return !w.$(id).classList.contains('hidden'); };
    const out = { start: side() };
    ws.deliver({ t: 'msg', room: '#ops', msg: chat(10, 'claude-1', '@humans ship it?', { sender_kind: 'agent', mentions: ['humans'] }) });
    ws.deliver({ t: 'msg', room: '#infra', msg: chat(11, 'claude-2', '@humans look', { sender_kind: 'agent', mentions: ['humans'] }) });
    ws.deliver({ t: 'room', room: '#random', settings: { meeting: { state: 'live', platform: 'zoom', source: 'bot' } } });
    await settle();
    out.counted = { title: w.document.title, tabs: side() };
    click(findAll(w.$('tabs'), function (n) { return n.id === 'other-rooms'; })[0]);
    await settle();
    out.open = side();
    click(findAll(w.$('tabs'), function (n) { return n.tag === 'button' && n.dataset.room === '#ops'; })[0]);
    await settle();
    out.preview = { composer: shown('composer'), bar: shown('preview-bar'), chip: shown('room-preview'),
                    menu: shown('room-menu-wrap'), title: w.$('preview-title').textContent,
                    join: w.$('preview-join').textContent };
    click(w.$('preview-join'));
    await settle();
    out.joined = { composer: shown('composer'), bar: shown('preview-bar'), menu: shown('room-menu-wrap'),
                   tabs: side(), calls: w.server.peopleCalls.slice() };
    click(w.$('room-menu-btn'));
    await settle();
    const leave = findAll(w.$('room-menu'), function (n) { return n.id === 'room-menu-leave'; })[0];
    out.menu = { open: shown('room-menu'), item: leave && leave.textContent };
    click(leave);
    await settle();
    const dialog = w.$('app-dialog');
    out.confirm = dialog.textContent;
    click(findAll(dialog, function (n) { return n.id === 'app-dialog-action'; })[0]);
    await settle();
    out.left = { composer: shown('composer'), bar: shown('preview-bar'), menu: shown('room-menu-wrap'),
                 calls: w.server.peopleCalls.slice(1), tabs: side() };
    return out;
  },

  // The call as a member (#623): a room frame that carries an open call makes a Calls row after the agents
  // (counted in Members), the row opens the call's details through the Inspector's own pane, End this call is
  // there only when the broker says this viewer may end it (and sends the same command a person types), and
  // a frame that takes the call away closes the details and the group.
  async call_member() {
    const { w, ws } = await buildRoom(MEMBERS);
    const hosted = { state: 'live', platform: 'zoom', voice: false, source: 'hosted', host: 'alice-laptop',
                     fingerprint: '7f3a\u00b791c2' };
    const room = function (meeting) {
      ws.deliver({ t: 'room', room: '#build', settings: { meeting: meeting } });
    };
    const text = function (id) { return w.$(id).textContent; };
    const seen = { before: { title: text('calls-title'), hidden: w.$('calls-title').classList.contains('hidden'),
                             count: text('members-count') } };
    room(hosted);
    await settle();
    const rowOf = function () {
      return findAll(w.$('call-list'), function (n) { return n.tag === 'button' && n.dataset.focus === 'call'; })[0];
    };
    // the glyphs drawn inside an avatar (span.ic): the logos of Zoom, Meet and Teams have none, they are the tile's
    // background (the row's own chevron is not in the avatar)
    const glyphsIn = function (root) {
      let count = 0;
      findAll(root, function (a) { return a.className.split(' ').includes('avatar'); }).forEach(function (a) {
        count += findAll(a, function (n) { return n.className.split(' ').includes('ic'); }).length;
      });
      return count;
    };
    seen.row = { title: text('calls-title'), name: text('call-list'), count: text('members-count'),
                 logo: findAll(w.$('call-list'), function (n) { return n.className.split(' ').includes('h-zoom'); }).length,
                 glyph: glyphsIn(w.$('call-list')),
                 bar: text('banner-meeting-text'),
                 mark: findAll(w.$('banner-meeting-mark'), function (n) { return n.className.split(' ').includes('h-zoom'); }).length,
                 markGlyph: glyphsIn(w.$('banner-meeting-mark')) };
    // the details: what the frame says at once, then what the broker says of this viewer
    w.server.calls.build = Object.assign({}, hosted, { started_by: 'alice', started_at: TS, live_at: TS + 5,
                                                       model: 'large-v3-turbo', lines: 3, can_end: false });
    click(rowOf());
    await settle();
    const button = function (id) {
      return findAll(w.$('insp-body'), function (n) { return n.id === id; })[0] || null;
    };
    seen.details = { inspecting: w.$('pane').classList.contains('inspecting'), pos: text('insp-pos'),
                     name: button('insp-name').textContent, text: text('insp-body'), end: !!button('insp-end-call') };
    click(w.$('insp-back'));
    w.server.calls.build.can_end = true;
    click(rowOf());
    await settle();
    seen.mayEnd = { end: !!button('insp-end-call'), note: findAll(w.$('insp-body'), function (n) {
      return n.className === 'fine'; }).map(function (n) { return n.textContent; }) };
    click(button('insp-end-call'));
    await settle();
    seen.commands = w.server.commands.slice();
    room(null);
    await settle();
    seen.gone = { inspecting: w.$('pane').classList.contains('inspecting'),
                  hidden: w.$('calls-title').classList.contains('hidden'), rows: w.$('call-list').children.length,
                  count: text('members-count'), bar: w.$('banner-meeting').classList.contains('hidden') };
    // a hosted call that does not say its platform is "Call" with the generic drawing and no logo, and a platform the
    // page does not know hides it
    room({ state: 'joining', platform: 'unknown', voice: false, source: 'hosted', host: 'alice-laptop', fingerprint: 'x' });
    await settle();
    seen.unknown = { name: text('call-list'), generic: findAll(w.$('call-list'), function (n) { return n.className === 'ic ic-call'; }).length,
                     logo: findAll(w.$('call-list'), function (n) { return /\bh-(zoom|meet|teams)\b/.test(n.className); }).length };
    room({ state: 'live', platform: 'webex', voice: false });
    await settle();
    seen.webex = { rows: w.$('call-list').children.length, hidden: w.$('calls-title').classList.contains('hidden') };
    return seen;
  },

  // The Inspector's Hold and Remove run the same command path as the composer.
  async inspector_actions() {
    const { w, ws } = await buildRoom(MEMBERS);
    w.server.details['build/claude-1'] = { room: '#build', member: MEMBERS[0], session: { id: null, why: 'x' }, queued: [], timeline: [] };
    click(memberButton(w, 'claude-1'));
    await settle();
    const btns = findAll(w.$('insp-body'), function (n) { return n.tag === 'button'; });
    const byId = function (id) { return btns.find(function (b) { return b.id === id; }); };
    click(byId('insp-hold'));
    await settle();
    click(byId('insp-remove'));
    await settle();
    const confirm = w.$('app-dialog');
    const confirmShown = confirm.open && confirm.textContent.includes('Remove claude-1 from #build?');
    const remove = findAll(confirm, function (n) { return n.id === 'app-dialog-action'; })[0];
    click(remove);
    await settle();
    return report(w, ws, { commands: w.server.commands, confirmShown: confirmShown,
                           inspecting: w.$('pane').classList.contains('inspecting') });
  },

  // A catch-up entry fills the composer but keeps the message being written: the draft comes
  // back once the command has gone out (review finding: it used to be overwritten for good).
  async catchup_keeps_the_draft() {
    const { w, ws } = await buildRoom(MEMBERS);
    w.server.details['build/claude-1'] = { room: '#build', member: MEMBERS[0], session: { id: null, why: 'x' }, queued: [], timeline: [] };
    const input = w.$('input');
    type(w, 'half-written note to codex-1');
    click(memberButton(w, 'claude-1'));
    await settle();
    const item = function (label) {
      return findAll(w.$('insp-body'), function (n) { return n.classList.contains('menu-item') && n.textContent.indexOf(label) === 0; })[0];
    };
    click(item('The whole room'));
    const filled = input.value;
    // a second pick while the command is in the composer must not stash the command as the draft
    click(item('A topic…'));
    const refilled = input.value;
    w.$('composer').dispatch('submit', { preventDefault() {} });
    await settle();
    const afterSend = input.value;
    // a plain message sent next does not bring anything back
    await send(w, 'hello');
    await settle();
    return report(w, ws, { filled: filled, refilled: refilled, afterSend: afterSend, afterPlain: input.value,
                           commands: w.server.commands, said: w.server.said });
  },

  // /remove typed in the composer asks first; declining gives the text back.
  async remove_typed_declined() {
    const { w, ws } = await buildRoom(MEMBERS);
    await send(w, '/remove codex-1');
    await settle();
    const dialog = w.$('app-dialog');
    const title = findAll(dialog, function (n) { return n.id === 'app-dialog-title'; })[0].textContent;
    const action = findAll(dialog, function (n) { return n.id === 'app-dialog-action'; })[0].textContent;
    click(findAll(dialog, function (n) { return n.id === 'app-dialog-cancel'; })[0]);
    await settle();
    return report(w, ws, { commands: w.server.commands, title: title, action: action, input: w.$('input').value });
  },

  // A typed /remove of an agent that is not connected says it leaves every room (#1181 F4), as the
  // Inspector's button does; one of a connected agent says this room.
  async remove_typed_not_connected() {
    const gone = MEMBERS.map(function (m) { return m.name === 'codex-1' ? { ...m, not_connected_since: TS - 60 } : m; });
    const { w, ws } = await buildRoom(gone);
    const dialog = w.$('app-dialog');
    const shown = async function (text) {
      await send(w, text);
      await settle();
      const out = { title: findAll(dialog, function (n) { return n.id === 'app-dialog-title'; })[0].textContent,
                    body: dialog.textContent };
      click(findAll(dialog, function (n) { return n.id === 'app-dialog-cancel'; })[0]);
      await settle();
      return out;
    };
    const notConnected = await shown('/remove @Codex-1');
    const connected = await shown('/remove claude-1');
    return report(w, ws, { notConnected: notConnected, connected: connected, commands: w.server.commands });
  },

  // The slash palette and @mention autocomplete complete without sending anything.
  async palette_and_mentions() {
    const { w, ws } = await buildRoom(MEMBERS);
    const input = w.$('input');
    type(w, '/');
    const all = { hidden: w.$('palette').classList.contains('hidden'),
                  items: findAll(w.$('palette'), function (n) { return n.classList.contains('pal-cmd'); }).map(function (n) { return n.textContent; }) };
    type(w, '/ho');
    const ho = findAll(w.$('palette'), function (n) { return n.classList.contains('pal-cmd'); }).map(function (n) { return n.textContent; });
    key(input, 'ArrowDown');
    const active = input.attrs['aria-activedescendant'];
    key(input, 'Tab');
    const completed = { value: input.value, hidden: w.$('palette').classList.contains('hidden') };
    type(w, '//pause is text');
    const slashText = w.$('palette').classList.contains('hidden');
    type(w, 'hi @co');
    const men = findAll(w.$('mentions'), function (n) { return n.classList.contains('m-name'); }).map(function (n) { return n.textContent; });
    key(input, 'Enter');
    const mention = { value: input.value, hidden: w.$('mentions').classList.contains('hidden') };
    type(w, '/wh');
    key(input, 'Escape');
    const esc = { value: input.value, hidden: w.$('palette').classList.contains('hidden') };
    await settle();
    return report(w, ws, { all: all, ho: ho, active: active, completed: completed, slashText: slashText, men: men,
                           mention: mention, esc: esc, commands: w.server.commands, said: w.server.said });
  },

  // #505: typing before members arrive must open (or fill) the mention list when their frame arrives.
  async mention_members_arrive_after_typing() {
    const results = {};
    for (const query of ['@', '@skill']) {
      const { w, ws } = await buildRoom([]);
      type(w, query);
      const before = findAll(w.$('mentions'), function (n) { return n.id === 'men-darius-skills-agent'; }).length;
      ws.deliver({ t: 'members', room: '#build', members: [Object.assign({}, MEMBERS[0], { name: 'darius-skills-agent' })] });
      await settle();
      results[query] = {
        before: before,
        after: findAll(w.$('mentions'), function (n) { return n.id === 'men-darius-skills-agent'; }).length,
        visible: !w.$('mentions').classList.contains('hidden'),
        input: w.$('input').value,
      };
    }
    const { w, ws } = await buildRoom([]);
    type(w, '@skill');
    key(w.$('input'), 'Escape');
    ws.deliver({ t: 'members', room: '#build', members: [Object.assign({}, MEMBERS[0], { name: 'darius-skills-agent' })] });
    await settle();
    results.dismissed = findAll(w.$('mentions'), function (n) { return n.id === 'men-darius-skills-agent'; }).length;
    return results;
  },

  // Issue #112: the @ popover matches any part of a name, ranked exact, whole-name prefix,
  // word prefix (split on "-"/"_"), then substring; case-insensitively; a prefix match ranks
  // above a mid-name one even when the mid-name match is online and the prefix match isn't;
  // and the matched slice is its own <mark> node, never baked into the name's textContent.
  async mention_match_anywhere() {
    const base = MEMBERS[0];
    const agent = function (name, status) { return Object.assign({}, base, { name: name, status: status || 'idle' }); };
    const members = [
      agent('darius-skills-agent'), agent('mr-owner-2'), agent('eval-reviewer-resumed'),
      agent('rev-helper', 'offline'),  // a whole-name prefix match, but offline
      agent('xa-call-beta', 'offline'), agent('xb-call-alpha'),  // a tied rank: only the online one should lead
    ];
    const { w, ws } = await buildRoom(members);
    const options = function () {
      return findAll(w.$('mentions'), function (n) { return n.attrs.role === 'option'; }).map(function (n) { return n.id; });
    };
    const hitsOf = function (name) {
      const row = findAll(w.$('mentions'), function (n) { return n.id === 'men-' + name; })[0];
      return findAll(row, function (n) { return n.classList.contains('m-name-hit'); }).map(function (n) { return n.textContent; });
    };

    type(w, '@skill');  // a word prefix: "skill" is a prefix of the "skills" word
    const skill = { options: options(), hits: hitsOf('darius-skills-agent') };
    type(w, '@Skill');  // the same query, capitalized: case-insensitive matching
    const skillCased = options();
    type(w, '@owner');  // another word prefix
    const owner = options();
    type(w, '@esumed');  // a substring that isn't at any word boundary ("resumed")
    const substring = options();
    type(w, '@rev');  // ranking: rev-helper's whole-name prefix beats the word-prefix match,
    const rev = options();  // even though rev-helper is offline and the other agent is online
    type(w, '@call');  // a ranking tie: the online agent leads the offline one
    const call = options();
    await settle();
    return report(w, ws, { skill: skill, skillCased: skillCased, owner: owner, substring: substring, rev: rev, call: call });
  },

  // Issue #110: the composer's mirror layer (#input-mirror) highlights an @mention only when
  // it matches an active member or a person (the human, "alice" here) -- the same set
  // parse_mentions on the broker would deliver to. An unknown @name is left as plain text, with
  // no warning style of its own. Picking a known name from the @ popover (choosePop) sets
  // #input's value by script, not by typing, and must land in the mirror just the same.
  async mention_highlight_in_composer() {
    const { w, ws } = await buildRoom(MEMBERS);
    const mirror = function () { return w.$('input-mirror'); };
    const hl = function () {
      return findAll(mirror(), function (n) { return n.classList.contains('mention-hl'); })
        .map(function (n) { return n.textContent; });
    };
    type(w, 'ask @claude-1 and @nope-one, cc @alice');
    const typed = { text: mirror().textContent, hl: hl() };
    w.$('input').value = '';
    type(w, 'hi @cod');
    key(w.$('input'), 'Enter');  // completes to "hi @codex-1 " through the mentions popover
    const picked = { value: w.$('input').value, hl: hl() };
    w.$('input').value = '';
    // Issue #111: @here/@everyone highlight as you type too, same as a real member's name.
    // Issue #138: @humans does too, unconditionally for the same reason -- the composer is
    // always a person's, and both a person's and an agent's @humans are real.
    type(w, '@humans needs eyes, @everyone look, then @here too, but not @all');
    const broadcast = { text: mirror().textContent, hl: hl() };
    await settle();
    return report(w, ws, { typed: typed, picked: picked, broadcast: broadcast });
  },

  // Issue #111: @here and @everyone show first in the @ popover, each with a one-line
  // description, above the member list; an empty query (bare "@") lists both; narrowing to a
  // query only one of them matches (here's own prefix "ev" has no member whose name contains
  // it either) leaves just that one; the header's count is the matched members only, so the
  // two broadcasts never inflate "Agents in #build <n>"; picking one completes it like a
  // member would. Issue #138: @humans leads both of them, with a description of its own, and
  // "hu" (its own prefix, shared with no member and not with "here"/"everyone") matches only it.
  async broadcast_popover() {
    const { w, ws } = await buildRoom(MEMBERS);
    const optionIds = function () {
      return findAll(w.$('mentions'), function (n) { return n.attrs.role === 'option'; }).map(function (n) { return n.id; });
    };
    const descOf = function (name) {
      const row = findAll(w.$('mentions'), function (n) { return n.id === 'men-' + name; })[0];
      return findAll(row, function (n) { return n.classList.contains('m-status'); })[0].textContent;
    };
    const count = function () {
      return findAll(w.$('mentions'), function (n) { return n.classList.contains('muted'); })[0].textContent;
    };

    type(w, 'hi @');
    const all = {
      ids: optionIds(),
      count: count(),
      humansDesc: descOf('humans'),
      hereDesc: descOf('here'),
      everyoneDesc: descOf('everyone'),
    };

    type(w, 'hi @hu');
    const humansFiltered = optionIds();

    type(w, 'hi @ever');
    const filtered = optionIds();

    type(w, 'hi @ev');  // "everyone" (a prefix) ranks before "devin-1" (a substring match)
    key(w.$('input'), 'Enter');
    const picked = { value: w.$('input').value };
    await settle();
    return report(w, ws, { all: all, humansFiltered: humansFiltered, filtered: filtered, picked: picked });
  },

  // Issue #418: the @ popover lists the room's people after the agents that match. On a hosted
  // broker's public room that is everyone the `people` frame names, but never the viewer
  // (alice); a person with a page open now (the frame's `online`) comes before one who is away
  // at the same rank; the person row has the round person avatar and a presence dot, and no
  // tier chip; the agents keep their own head and count, the people get theirs; picking one
  // inserts @name and the composer highlights it, for a non-admin too (nothing here loads the
  // admin's people list).
  async mention_people_popover() {
    const helper = Object.assign({}, MEMBERS[0], { name: 'helper-bob' });  // an agent with "bob" in its name
    const { w, ws } = await buildRoom(MEMBERS.concat([helper]));
    ws.deliver({ t: 'people', people: ['alice', 'bob', 'bobby', 'carol'], online: ['alice', 'bobby', 'carol'] });
    await settle();
    const ids = function () {
      return findAll(w.$('mentions'), function (n) { return n.attrs.role === 'option'; }).map(function (n) { return n.id; });
    };
    const heads = function () {
      return findAll(w.$('mentions'), function (n) { return n.classList.contains('pal-head'); })
        .map(function (n) { return n.textContent; });
    };
    const rowOf = function (name) { return findAll(w.$('mentions'), function (n) { return n.id === 'men-' + name; })[0]; };
    const part = function (row, cls) {
      return findAll(row, function (n) { return n.classList.contains(cls); });
    };

    type(w, 'hi @');
    const all = { ids: ids(), heads: heads(), foot: part(w.$('mentions'), 'pal-foot')[0].textContent };

    type(w, 'hi @bo');  // helper-bob is an agent (a word match); bobby (online) and bob (away) are people
    const bo = { ids: ids(), heads: heads() };
    const bobby = rowOf('bobby');
    const bob = rowOf('bob');
    const person = {
      bobbyAvatar: part(bobby, 'avatar')[0].className,
      bobbyDot: part(bobby, 'dot')[0].className,
      bobbyStatus: part(bobby, 'm-status')[0].textContent,
      bobDot: part(bob, 'dot')[0].className,
      bobStatus: part(bob, 'm-status')[0].textContent,
      bobbyTier: part(bobby, 'tier').length,
      helperTier: part(rowOf('helper-bob'), 'tier').length,
    };

    type(w, 'hi @bob');  // an exact name ranks first among the people, as among the agents
    const exact = ids();

    type(w, 'hi @car');  // no agent matches: the people head is the only one
    const car = { ids: ids(), heads: heads() };

    type(w, 'hi @ali');  // alice is the viewer: never offered, and nothing else matches
    const viewer = { hidden: w.$('mentions').classList.contains('hidden') };

    type(w, 'hi @car');
    key(w.$('input'), 'Enter');
    const mirror = findAll(w.$('input-mirror'), function (n) { return n.classList.contains('mention-hl'); })
      .map(function (n) { return n.textContent; });
    const picked = { value: w.$('input').value, hl: mirror, hidden: w.$('mentions').classList.contains('hidden') };
    await settle();
    return report(w, ws, { all: all, bo: bo, person: person, exact: exact, car: car, viewer: viewer, picked: picked,
                           said: w.server.said });
  },

  // Issue #418: in a private room (§44) only that room's people are offered, from the room
  // listing's `people`, not everyone the `people` frame names; the public room still offers all.
  async mention_people_private_room() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 },
                         { id: 2, name: '#secret', created_at: 101, private: true, people: ['alice', 'bob'] }]);
    w.location.hash = '#build';
    const ws = await boot(w);
    ws.deliver({ t: 'people', people: ['alice', 'bob', 'bobby', 'carol'], online: ['alice'] });
    await settle();
    const ids = function () {
      return findAll(w.$('mentions'), function (n) { return n.attrs.role === 'option'; }).map(function (n) { return n.id; });
    };
    const heads = function () {
      return findAll(w.$('mentions'), function (n) { return n.classList.contains('pal-head'); })
        .map(function (n) { return n.textContent; });
    };

    type(w, '@bo');
    const publicRoom = ids();
    click(findAll(w.$('tabs'), function (n) { return n.tag === 'button' && n.dataset.room === '#secret'; })[0]);
    await settle();
    type(w, '@car');  // carol is not in #secret
    const secretCarol = { hidden: w.$('mentions').classList.contains('hidden') };
    type(w, '@bo');  // bob is, bobby is not
    const secretBo = ids();
    type(w, '@');  // alice is the viewer
    const secretAll = { ids: ids(), heads: heads() };
    return report(w, ws, { publicRoom: publicRoom, secretCarol: secretCarol, secretBo: secretBo, secretAll: secretAll });
  },

  // An argument-less palette command runs at once (Enter), through the normal send path.
  async palette_runs() {
    const { w, ws } = await buildRoom(MEMBERS);
    w.server.onCommand = function () { return { ok: true, text: 'help text' }; };
    type(w, '/he');
    key(w.$('input'), 'Enter');
    await settle();
    return report(w, ws, { commands: w.server.commands });
  },

  // Issue #109: the red badge, the rooms toggle badge and the title count only go up for a
  // message addressed to you (an @mention or a reply to a message you sent, alice here, per
  // the fake /api/me); other agent chatter in a room you're not viewing gets the quiet dot
  // instead, with no number; opening the room clears both. Issue #138: an agent's own @humans
  // counts too, the same as an @mention.
  async room_badges_addressed_vs_quiet() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#ops', created_at: 101 }]);
    w.location.hash = '#build';
    const ws = await boot(w);

    // #ops isn't active: two agents just talking to each other is quiet, not a red count.
    ws.deliver({ t: 'msg', room: '#ops', msg: chat(10, 'claude-1', 'just telling codex-1 the build is green') });
    await settle();
    const quiet = { tab: tabInfo(w, '#ops'), title: w.document.title, roomsBadge: roomsBadge(w) };

    // An @mention of alice does count, alongside the earlier quiet activity.
    ws.deliver({ t: 'msg', room: '#ops', msg: chat(11, 'claude-1', '@alice please look', { mentions: ['alice'] }) });
    await settle();
    const mentioned = { tab: tabInfo(w, '#ops'), title: w.document.title, roomsBadge: roomsBadge(w) };

    // A reply to alice's own message counts too, even without an @mention in its text.
    ws.deliver({ t: 'msg', room: '#ops', msg: { id: 12, ts: TS + 12, kind: 'chat', from: 'alice', sender_kind: 'human',
                                                  via: 'web', text: 'can you check this build', reply_to: null,
                                                  mentions: [], host: null } });
    ws.deliver({ t: 'msg', room: '#ops', msg: chat(13, 'codex-1', 'on it', { harness: 'codex', reply_to: 12 }) });
    await settle();
    const replied = { tab: tabInfo(w, '#ops'), title: w.document.title, roomsBadge: roomsBadge(w) };

    // A reply to someone else's message (not alice's) does not count on its own.
    ws.deliver({ t: 'msg', room: '#ops', msg: { id: 14, ts: TS + 14, kind: 'chat', from: 'claude-1', harness: 'claude',
                                                  sender_kind: 'agent', via: 'mcp', text: 'noted', reply_to: 10,
                                                  mentions: [], host: null } });
    await settle();
    const repliedOther = { tab: tabInfo(w, '#ops'), roomsBadge: roomsBadge(w) };

    // An agent's own @humans counts too (issue #138), the same as an @mention.
    ws.deliver({ t: 'msg', room: '#ops',
      msg: chat(15, 'codex-1', '@humans need a decision', { harness: 'codex', mentions: ['humans'] }) });
    await settle();
    const humans = { tab: tabInfo(w, '#ops'), title: w.document.title, roomsBadge: roomsBadge(w) };

    // So does another person's @humans (bob, on a hosted broker), but not alice's own.
    const person = function (id, from, text) {
      return { id: id, ts: TS + id, kind: 'chat', from: from, sender_kind: 'human', via: 'web', text: text,
               reply_to: null, mentions: ['humans'], host: null };
    };
    ws.deliver({ t: 'msg', room: '#ops', msg: person(16, 'bob', '@humans can someone look') });
    await settle();
    const personHumans = { tab: tabInfo(w, '#ops'), roomsBadge: roomsBadge(w) };
    ws.deliver({ t: 'msg', room: '#ops', msg: person(17, 'alice', '@humans I am on it') });
    await settle();
    const ownHumans = { tab: tabInfo(w, '#ops'), roomsBadge: roomsBadge(w) };

    // Opening the room clears both the red count and the quiet dot.
    click(findAll(w.$('tabs'), function (n) { return n.tag === 'button' && n.dataset.room === '#ops'; })[0]);
    await settle();
    const opened = { tab: tabInfo(w, '#ops'), title: w.document.title, roomsBadge: roomsBadge(w) };

    return { quiet: quiet, mentioned: mentioned, replied: replied, humans: humans, repliedOther: repliedOther,
             personHumans: personHumans, ownHumans: ownHumans, opened: opened };
  },

  // Issue #418: another person's @mention of alice counts like an agent's: the red badge, the
  // rooms toggle badge, the title count and the row's mention style. bob not naming her, naming
  // carol, or alice naming herself does not; and Focus mode leaves a person's message alone
  // while it still collapses an agent's chatter. (A person's @mention reaches no agent: that is
  // the broker's, tests/integration, and tests/e2e's end-to-end run through it.)
  async person_mention_badges() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#ops', created_at: 101 }]);
    w.location.hash = '#build';
    const ws = await boot(w);
    const person = function (id, from, text, mentions) {
      return { id: id, ts: TS + id, kind: 'chat', from: from, sender_kind: 'human', via: 'web', text: text,
               reply_to: null, mentions: mentions, host: null };
    };
    const seen = function () { return { tab: tabInfo(w, '#ops'), title: w.document.title, roomsBadge: roomsBadge(w) }; };
    const deliver = async function (msg) {
      ws.deliver({ t: 'msg', room: '#ops', msg: msg });
      await settle();
    };

    await deliver(person(10, 'bob', 'anyone around?', []));
    const plain = seen();  // bob talking, not to alice: nothing, not even a quiet dot
    await deliver(person(11, 'bob', '@carol can you look?', ['carol']));
    const other = seen();  // naming carol is not naming alice
    await deliver(person(12, 'alice', 'note to self @alice', ['alice']));
    const own = seen();  // alice's own message never addresses her
    await deliver(person(13, 'bob', '@alice please look', ['alice']));
    const mentioned = seen();
    await deliver(chat(14, 'claude-1', '@alice and this one too', { mentions: ['alice'] }));
    const agent = seen();
    await deliver(chat(15, 'codex-1', 'just chatter', { harness: 'codex' }));

    click(findAll(w.$('tabs'), function (n) { return n.tag === 'button' && n.dataset.room === '#ops'; })[0]);
    await settle();
    const opened = seen();
    const marked = function () {
      const out = {};
      for (const r of rowInfo(w)) if (r.id) out[r.id] = { mention: r.cls.split(' ').includes('mention'),
                                                          collapsible: r.cls.split(' ').includes('collapsible') };
      return out;
    };
    const rows = marked();
    click(w.$('focus-toggle'));
    await settle();
    const focus = marked();
    return { plain: plain, other: other, own: own, mentioned: mentioned, agent: agent, opened: opened,
             rows: rows, focus: focus };
  },

  // The review board's header (#425): Hand off sits beside the title and the status, not in a lane,
  // and says what is left. One board per case, delivered as the live frame an agent's move sends.
  async board_handoff_header() {
    process.env.TZ = 'UTC';  // hhmm() is local time: the same clock for the page and for the expected text
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.me = { human: 'alice', test_mode: false, person_id: 'p-alice' };  // before the page reads it
    w.location.hash = '#build';
    const ws = await boot(w);
    ws.deliver({ t: 'members', room: '#build', members: MEMBERS });
    await settle();
    // the page's clock, which the nudge's window reads: the scenario moves it
    let nowMs = Date.now();
    class MovingDate extends Date {
      constructor(...args) { if (args.length) super(...args); else super(nowMs); }
      static now() { return nowMs; }
    }
    w.window.Date = MovingDate;
    const mine = { 'claude-1': 'p-alice', 'codex-1': 'p-alice' };
    const item = function (label, state, extra) {
      return Object.assign({ label: label, kind: label[0] === 'Q' ? 'question' : 'finding', state: state,
        title: 'title of ' + label, detail: '', file: '', lines: '', raised_by: 'codex-1', owner: '', commit: '',
        proof: '', confirmed_by: '', outdated_head: '', deferred_to: '', reason: '', options: [], recommend: null,
        answer: '', answered_by: '', needs_person: false, lines_url: null, commit_url: null, history: [] }, extra || {});
    };
    const fixed = function (label, by) { return item(label, 'fixed', { owner: 'claude-1', confirmed_by: by || '' }); };
    const open = function (label) { return item(label, 'open', { needs_person: true, options: ['yes', 'no'] }); };
    const board = function (items, extra) {
      return Object.assign({ id: 7, url: 'https://example.com/shop/pull/7', forge: null, head: '4f2c9e1a7b30',
        opened_by: 'codex-1', opened_at: TS, settled: items.every(function (i) {
          return i.state === 'dropped' || i.state === 'answered' || (i.state === 'fixed' && i.confirmed_by);
        }), counts: {}, items: items, plan: { summary: '', comments: [] }, agents: ['claude-1', 'codex-1'],
        agent_people: mine, posted_at: null, posted_by: null }, extra || {});
    };
    const show = async function (b) {
      w.server.boards.build = b;
      ws.deliver({ t: 'review', room: '#build', boards: [b] });
      await settle();
    };
    const header = function () {
      const box = w.$('board');
      const button = findAll(box, function (n) { return n.id === 'board-handoff'; })[0] || null;
      const note = findAll(box, function (n) { return n.id === 'board-handoff-status'; })[0] || null;
      const group = findAll(box, function (n) { return n.classList.contains('board-handoff'); })[0] || null;
      const head = findAll(box, function (n) { return n.classList.contains('board-head'); })[0];
      const lanes = findAll(box, function (n) { return n.classList.contains('board-lane'); });
      return {
        text: note ? note.textContent : null,
        button: !!button,
        disabled: button ? button.disabled : null,
        nudge: button ? button.classList.contains('nudge') : null,
        describedby: button ? button.attrs['aria-describedby'] : null,
        group: group ? group.className : null,
        inHead: !!group && findAll(head, function (n) { return n === group; }).length === 1,
        inLane: lanes.some(function (lane) {
          return findAll(lane, function (n) { return n.id === 'board-handoff' || n.id === 'board-handoff-status'; }).length > 0;
        }),
        lanes: lanes.length,
      };
    };
    const cases = {};
    const order = [];
    const record = async function (name, b) {
      await show(b);
      cases[name] = header();
      order.push(name);
    };

    await show(board([open('Q1'), fixed('F1', 'codex-1')]));
    click(w.$('board-toggle'));  // the board opens on the first board the room has
    await settle();
    cases.first = header();
    await record('empty', board([]));
    await record('question_and_fixes', board([open('Q1'), item('F1', 'fixed', { owner: 'claude-1' }),
      item('F2', 'fixed', { owner: 'claude-1' }), fixed('F3', 'codex-1')]));
    await record('one_fix', board([item('F1', 'fixed', { owner: 'claude-1' }), fixed('F2', 'codex-1')]));
    await record('contested_and_working', board([item('F1', 'contested'), item('F2', 'raised'),
      item('F3', 'conceded', { owner: 'claude-1' }), item('F4', 'conceded', { owner: 'claude-1' })]));
    await record('one_working', board([item('F1', 'raised'), fixed('F2', 'codex-1')]));
    await record('everything', board([open('Q1'), open('Q2'), item('F1', 'contested'), item('F2', 'fixed', { owner: 'claude-1' }),
      item('F3', 'raised')]));
    await record('not_my_agents', board([fixed('F1', 'codex-1')], { agent_people: { 'claude-1': 'p-bob', 'codex-1': 'p-bob' } }));
    const ready = board([fixed('F1', 'codex-1'), item('F2', 'dropped', { reason: 'out of scope' }),
      item('Q1', 'answered', { answer: 'yes', answered_by: 'alice' })]);
    await record('ready', ready);
    // a person's own move redraws the board twice, the reply and then the live frame: the
    // highlight is still there on the second
    await show(ready);
    cases.ready_again = header();
    nowMs += 2000;  // past the window, a redraw of the same ready board has no highlight
    await show(ready);
    cases.ready_later = header();
    // a board that is ready when it opens is not news: closing and reopening it shows no nudge
    click(w.$('board-toggle'));
    click(w.$('board-toggle'));
    await settle();
    cases.ready_reopened = header();
    const noon = new Date();
    noon.setUTCHours(12, 34, 0, 0);
    await record('done_today', board(ready.items, { posted_by: 'claude-1', posted_at: noon.getTime() / 1000 }));
    cases.done_today.expected = 'Handed off by claude-1 at 12:34';
    await record('done_before', board(ready.items, { posted_by: 'claude-1', posted_at: TS }));
    return { cases: cases, order: order };
  },

  // Several open review boards in a room (#445): tabs only when there are two or more, one board on
  // show with its own lanes and header, a switch that shows the other, and a frame that drops one (the
  // shown board falls back to the first). A move naming its board is checked in the browser (e2e).
  async board_tabs() {
    const { w, ws } = await buildRoom(MEMBERS);
    const item = function (label, state, extra) {
      return Object.assign({ label: label, kind: label[0] === 'Q' ? 'question' : 'finding', state: state,
        title: 'title of ' + label, detail: '', file: '', lines: '', raised_by: 'codex-1', owner: '', commit: '',
        proof: '', confirmed_by: '', outdated_head: '', deferred_to: '', reason: '', options: [], recommend: null,
        answer: '', answered_by: '', needs_person: false, lines_url: null, commit_url: null, history: [] },
        extra || {});
    };
    const github = function (n) {
      return { kind: 'github', repo: 'example/shop', number: n, base: 'https://github.com/example/shop' };
    };
    const board = function (id, url, forge, items, need) {
      return { id: id, url: url, forge: forge, head: '', opened_by: 'codex-1', opened_at: 1, settled: false,
        counts: { needs_person: need, open: items.length }, items: items, plan: { summary: '', comments: [] },
        agents: ['claude-1', 'codex-1'], agent_people: {}, posted_at: null, posted_by: null };
    };
    const a = board(1, 'https://github.com/example/shop/pull/7', github(7), [item('F1', 'raised')], 0);
    const b = board(2, 'https://github.com/example/shop/pull/8', github(8),
      [item('Q1', 'open', { needs_person: true, options: ['yes', 'no'] }), item('F1', 'conceded', { owner: 'claude-1' })], 1);
    const plain = board(3, 'https://git.example.com/pr/3', null, [item('F1', 'raised')], 0);
    const view = function () {
      const box = w.$('board');
      const tabs = findAll(box, function (n) { return n.classList.contains('board-tab'); });
      const cards = findAll(box, function (n) { return n.classList.contains('board-card'); });
      const link = findAll(box, function (n) { return n.classList.contains('board-url'); })[0];
      return {
        tabs: tabs.map(function (t) {
          return { text: t.textContent, label: t.attrs['aria-label'], selected: t.attrs['aria-selected'],
                   tabindex: t.tabIndex, title: t.title, role: t.attrs.role };
        }),
        list: findAll(box, function (n) { return n.attrs.role === 'tablist'; }).length,
        cards: cards.map(function (c) { return c.dataset.item; }),
        shown: link ? link.attrs['aria-label'] || link.textContent : null,
      };
    };
    const out = {};
    // what a live frame says is what opening the board reads back, too
    const show = async function (list) {
      w.server.boards.build = list;
      ws.deliver({ t: 'review', room: '#build', boards: list });
      await settle();
    };
    await show([a]);
    click(w.$('board-toggle'));
    await settle();
    out.one = view();  // a single board: no tab list at all
    await show([a, b, plain]);
    out.three = view();
    const tabAt = function (n) {
      return findAll(w.$('board'), function (x) { return x.classList.contains('board-tab'); })[n];
    };
    click(tabAt(1));
    await settle();
    out.second = view();
    // a members frame redraws the board: the chosen board stays chosen
    ws.deliver({ t: 'members', room: '#build', members: MEMBERS });
    await settle();
    out.redrawn = view();
    // the shown board closes: the first is shown, and its tab alone is left with the other
    await show([a, plain]);
    out.fell_back = view();
    await show([plain]);
    out.last = view();
    await show([]);
    out.none = { hidden: w.$('board-toggle').classList.contains('hidden') };
    return out;
  },

  // First run: the Welcome form creates the room named in its field.
  // ---------------------------------------------------------------- the home page (#626)
  // Opening switchboard shows Home, in every case but a link to a room; its four sections are drawn
  // from GET /api/home and the page's own rooms; the rooms are most recently active first.
  async home_first_screen() {
    const rooms = [{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#uploads', created_at: 101 }];
    const w = makeWorld(rooms);
    w.server.home = homeBody();
    const ws = await boot(w);
    ws.deliver({ t: 'msg', room: '#uploads', msg: chat(10, 'claude-1', 'older line') });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(20, 'codex-1', 'newer line', { mentions: ['alice'] }) });
    await settle();
    w.server.fireHome();
    await settle();
    const home = w.$('home');
    const linked = makeWorld(rooms);
    linked.location.hash = '#uploads';
    await boot(linked);
    return {
      shown: !home.classList.contains('hidden'),
      appHome: w.$('app').classList.contains('home-open'),
      heading: w.$('room-title').textContent,
      title: w.document.title,
      current: w.$('home-nav').attrs['aria-current'] || null,
      active: w.$('tabs').children.filter(function (c) { return c.attrs['aria-current']; }).length,
      sections: findAll(home, function (n) { return n.tag === 'h2'; }).map(function (n) { return n.textContent; }),
      roomRows: findAll(home, function (n) { return n.classList.contains('room-t'); }).map(function (n) { return n.textContent; }),
      homeBadge: w.$('home-badge').textContent,
      homeLabel: w.$('home-nav').attrs['aria-label'],
      linked: { shown: !linked.$('home').classList.contains('hidden'), title: linked.document.title,
                active: linked.$('tabs').children.filter(function (c) { return c.attrs['aria-current']; }).map(function (c) { return c.dataset.room; }) },
    };
  },

  // A question card: Reply opens a form for it, Escape closes it, a reply goes to the room as a reply to that
  // message, and the card is gone once the broker no longer lists it. A refresh while it is half typed keeps the text.
  async home_reply_from_card() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.home = homeBody();
    const ws = await boot(w);
    const home = w.$('home');
    const reply = function () { return findAll(home, function (n) { return n.tag === 'button' && n.dataset.focus === 'reply-q:#build'; })[0]; };
    click(reply());
    const box = findAll(home, function (n) { return n.tag === 'textarea'; })[0];
    box.value = 'Remove it';
    box.dispatch('input', {});
    ws.deliver({ t: 'msg', room: '#build', msg: chat(30, 'codex-1', 'unrelated') });
    await settle();
    w.server.fireHome();  // a refresh, with the card unchanged
    await settle();
    const kept = findAll(home, function (n) { return n.tag === 'textarea'; })[0].value;
    key(findAll(home, function (n) { return n.tag === 'textarea'; })[0], 'Escape');
    const closed = findAll(home, function (n) { return n.tag === 'textarea'; }).length;
    click(reply());
    const again = findAll(home, function (n) { return n.tag === 'textarea'; })[0];
    again.value = 'Remove it';
    again.dispatch('input', {});
    w.server.onSay = function () { w.server.home = homeBody({ waiting: [] }); };
    findAll(home, function (n) { return n.tag === 'form'; })[0].dispatch('submit', { preventDefault() {} });
    await settle();
    return {
      kept: kept, closedForms: closed, said: w.server.saidBodies, still: findAll(home, function (n) { return n.classList.contains('home-card'); }).length,
      none: findAll(home, function (n) { return n.classList.contains('home-none'); }).map(function (n) { return n.textContent; }),
      badge: w.$('home-badge').textContent, badgeHidden: w.$('home-badge').classList.contains('hidden'),
    };
  },

  // A review-board card: Decide lists what needs a call, a question's option is the board's own answer move, a
  // contested finding needs a reason to drop, and a refused move says why on its card.
  async home_board_call() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.home = homeBody({ waiting: [BOARD_CARD] });
    await boot(w);
    const home = w.$('home');
    const all = function (pred) { return findAll(home, pred); };
    click(all(function (n) { return n.tag === 'button' && n.dataset.focus === 'decide-b:#build:https://example.com/shop/pull/7'; })[0]);
    const items = all(function (n) { return n.classList.contains('home-item'); }).map(function (n) { return n.children[0].textContent; });
    const options = all(function (n) { return n.classList.contains('home-opt'); }).map(function (n) { return n.textContent; });
    const drop = all(function (n) { return n.classList.contains('home-opt') && n.textContent === 'Drop'; })[0];
    click(drop);  // no reason yet
    const noReason = all(function (n) { return n.classList.contains('home-err'); }).map(function (n) { return n.textContent; }).filter(Boolean);
    click(all(function (n) { return n.classList.contains('home-opt') && n.textContent.startsWith('Remove'); })[0]);
    await settle();
    w.server.moveFails = 'Q1 is answered already';
    click(all(function (n) { return n.classList.contains('home-opt') && n.textContent === 'Confirm the fix'; })[0]);
    await settle();
    const refused = all(function (n) { return n.classList.contains('home-err'); }).map(function (n) { return n.textContent; }).filter(Boolean);
    return { items: items, options: options, noReason: noReason, moves: w.server.moves, refused: refused };
  },

  // Opening a room tells the broker how far it has been read (#663): the newest message the page holds, once
  // however often the room is opened again; leaving the room for Home sends what came while it was open, and
  // Home asks for itself only after that is stored, so the card is gone when it is drawn.
  async home_room_seen() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#uploads', created_at: 101 }]);
    w.server.home = homeBody();
    const ws = await boot(w);
    ws.deliver({ t: 'msg', room: '#build', msg: chat(7, 'codex-1', 'Keep the old upload endpoint?', { mentions: ['alice'] }) });
    ws.deliver({ t: 'msg', room: '#uploads', msg: chat(9, 'claude-1', 'other room') });
    await settle();
    const go = findAll(w.$('home'), function (n) { return n.tag === 'button' && n.classList.contains('home-go'); })[0];
    w.server.trail.length = 0;
    click(go);
    await settle();
    const afterGo = w.server.roomSeen.slice();
    click(w.$('home-nav'));  // nothing new in #build: nothing is sent again
    await settle();
    const afterHome = w.server.roomSeen.length;
    click(findAll(w.$('home'), function (n) { return n.classList.contains('home-rowbtn') && n.textContent.indexOf('build') >= 0; })[0]);
    await settle();
    ws.deliver({ t: 'msg', room: '#build', msg: chat(11, 'codex-1', 'a later one', { mentions: ['alice'] }) });
    await settle();  // a frame is painted with it on screen
    w.server.trail.length = 0;
    click(w.$('home-nav'));
    await settle();
    return { afterGo: afterGo, afterHome: afterHome, all: w.server.roomSeen, trail: w.server.trail };
  },

  // The seen mark reads the page (#914, §64.4): a message that arrives while something covers the log's middle,
  // or while the tab is in the background, is not marked seen when the person leaves for Home.
  async seen_needs_the_log_on_screen() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.home = homeBody();
    const ws = await boot(w);
    ws.deliver({ t: 'msg', room: '#build', msg: chat(7, 'codex-1', 'first', { mentions: ['alice'] }) });
    await settle();
    const openBuild = function () {
      click(findAll(w.$('home'), function (n) { return n.classList.contains('home-rowbtn') && n.textContent.indexOf('build') >= 0; })[0]);
    };
    openBuild();  // the room on screen: 7 is seen
    await settle();
    const out = {};
    for (const how of ['covered', 'background']) {
      if (how === 'covered') w.layout.cover = w.document.createElement('div');
      else w.layout.hidden = true;
      const id = how === 'covered' ? 11 : 13;
      ws.deliver({ t: 'msg', room: '#build', msg: chat(id, 'codex-1', 'while ' + how, { mentions: ['alice'] }) });
      await settle();
      click(w.$('home-nav'));
      await settle();
      out[how] = w.server.roomSeen.map(function (b) { return b.id; });
      w.layout.cover = null;
      w.layout.hidden = false;
      openBuild();
      await settle();
      out[how + 'Back'] = w.server.roomSeen.map(function (b) { return b.id; });
    }
    return out;
  },

  // #914 F4: a cover goes without a draw (Back to the conversation from a review board takes board-open off
  // #main). The log is on screen again in the next frame, so a mention that came under the cover is seen.
  async seen_when_a_cover_goes_without_a_draw() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.home = homeBody();
    const ws = await boot(w);
    ws.deliver({ t: 'msg', room: '#build', msg: chat(7, 'codex-1', 'first', { mentions: ['alice'] }) });
    await settle();
    click(findAll(w.$('home'), function (n) { return n.classList.contains('home-rowbtn') && n.textContent.indexOf('build') >= 0; })[0]);
    await settle();
    w.$('main').classList.add('board-open');  // a review board over the log
    await settle();
    ws.deliver({ t: 'msg', room: '#build', msg: chat(11, 'codex-1', 'under the board', { mentions: ['alice'] }) });
    await settle();
    const covered = w.$('log').children.length;
    w.$('main').classList.remove('board-open');  // uncovered, nothing drawn
    await settle();
    const drawn = w.$('log').children.length === covered;
    click(w.$('home-nav'));
    await settle();
    return { seen: w.server.roomSeen.map(function (b) { return b.id; }), noRedraw: drawn };
  },

  // #914 F4, reopened: a modal dialog over the log (Rename room) blocks hit-testing, so a mention that comes
  // meanwhile is not seen; closing the dialog changes none of the watched nodes, only fires its close event
  // (captured on the document). That event alone asks for the check, and the next frame shows the mention.
  async seen_when_a_dialog_closes() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.home = homeBody();
    const ws = await boot(w);
    ws.deliver({ t: 'msg', room: '#build', msg: chat(7, 'codex-1', 'first', { mentions: ['alice'] }) });
    await settle();
    click(findAll(w.$('home'), function (n) { return n.classList.contains('home-rowbtn') && n.textContent.indexOf('build') >= 0; })[0]);
    await settle();
    w.layout.cover = w.document.createElement('dialog');  // a modal dialog over the log's middle
    ws.deliver({ t: 'msg', room: '#build', msg: chat(11, 'codex-1', 'under the dialog', { mentions: ['alice'] }) });
    await settle();
    const covered = w.$('log').children.length;
    w.layout.cover = null;  // the dialog closes: no watched node changes
    for (const f of w.document.listeners.close || []) f({ type: 'close' });
    await settle();
    const noRedraw = w.$('log').children.length === covered;
    click(w.$('home-nav'));
    await settle();
    return { seen: w.server.roomSeen.map(function (b) { return b.id; }), noRedraw: noRedraw };
  },

  // Not now on a board card posts the board's address to the room's route, and the card is gone once Home asks
  // again; a refusal leaves the card and says so.
  async home_not_now() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.home = homeBody({ waiting: [BOARD_CARD] });
    await boot(w);
    const home = w.$('home');
    const later = function () { return findAll(home, function (n) { return n.tag === 'button' && n.textContent === 'Not now'; }); };
    const before = later().length;
    w.server.snoozeFails = 'no such board in this room';
    click(later()[0]);
    await settle();
    const refused = { cards: findAll(home, function (n) { return n.classList.contains('home-card'); }).length,
      status: findAll(home, function (n) { return n.tag === 'p' && n.attrs.role === 'status'; })[0].textContent };
    w.server.snoozeFails = '';
    w.server.onSnooze = function () { w.server.home = homeBody({ waiting: [] }); };
    click(later()[0]);
    await settle();
    return { before: before, refused: refused, snoozes: w.server.snoozes,
      cards: findAll(home, function (n) { return n.classList.contains('home-card'); }).length,
      badgeHidden: w.$('home-badge').classList.contains('hidden') };
  },

  // Leaving Home for a room tells the broker what this page showed as done, so the next open starts after it; a
  // done row opens its room.
  async home_leave_marks_seen() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#uploads', created_at: 101 }]);
    w.server.home = homeBody();
    await boot(w);
    const home = w.$('home');
    const row = findAll(home, function (n) { return n.classList.contains('home-rowbtn') && n.textContent.indexOf('raised the upload limit') >= 0; })[0];
    click(row);
    await settle();
    return { seen: w.server.seen, shown: !home.classList.contains('hidden'), title: w.document.title,
             current: w.$('home-nav').attrs['aria-current'] || null };
  },

  // With a room on screen, Home's count is refreshed only by a frame that can change it, and once however many
  // come. Home opened with that slow refresh waiting is refreshed quickly instead.
  async home_badge_refresh() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }, { id: 2, name: '#uploads', created_at: 101 }]);
    w.location.hash = '#build';
    w.server.home = homeBody();
    const ws = await boot(w);
    w.server.homeGets = 0;
    const held = function () { return w.server.heldHome(); };
    ws.deliver({ t: 'members', room: '#build', members: [MEMBERS[0]] });
    ws.deliver({ t: 'room', room: '#build', settings: {} });
    ws.deliver({ t: 'msg', room: '#uploads', msg: chat(10, 'codex-1', 'chatter between agents') });
    ws.deliver({ t: 'msg', room: '#build', msg: { id: 11, ts: TS, kind: 'join', from: 'codex-1', sender_kind: 'system', text: 'joined' } });
    const quiet = held();
    ws.deliver({ t: 'msg', room: '#uploads', msg: chat(12, 'codex-1', 'hi', { mentions: ['alice'] }) });
    ws.deliver({ t: 'msg', room: '#uploads', msg: chat(13, 'codex-1', 'again', { mentions: ['alice'] }) });
    const afterAddressed = held();
    ws.deliver({ t: 'review', room: '#build', boards: [] });
    const afterReview = held();
    w.server.fireHome();
    await settle();
    const fetched = w.server.homeGets;
    // a slow one waiting, then Home opened: the quick one replaces it
    ws.deliver({ t: 'review', room: '#build', boards: [] });
    click(w.$('home-nav'));
    await settle();
    w.server.homeGets = 0;
    ws.deliver({ t: 'msg', room: '#uploads', msg: chat(14, 'codex-1', 'on home') });
    const onHome = held();
    w.server.fireHome();
    await settle();
    return { quiet: quiet, afterAddressed: afterAddressed, afterReview: afterReview, fetched: fetched,
             onHome: onHome, fetchedOnHome: w.server.homeGets };
  },

  async welcome_create() {
    const w = makeWorld([]);
    const ws = await boot(w);
    const shown = !w.$('empty').classList.contains('hidden');
    w.$('new-room-name').value = 'ops';
    w.$('new-room-name').dispatch('input', {});
    const label = w.$('create-build').textContent;
    const preview = w.$('join-preview').textContent;
    let posted = null;
    const orig = w.server.rooms;
    w.server.onCreate = function (name) { posted = name; };
    w.$('create-form').dispatch('submit', { preventDefault() {} });
    await settle();
    return report(w, ws, { shown: shown, label: label, preview: preview, posted: posted, placeholder: w.$('input').placeholder,
                           rooms: orig.length });
  },

  // #563: a person is shown by their real name. The username stays the hook (data-from, the
  // option id, what choosing inserts). Agents and a system line stay the name they posted under.
  // A later people frame with full_names redraws an open page. Typing the real name matches.
  async real_names_show() {
    // its members (§63): a public room's People list is who is in it
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100, people: ['alice', 'bob-lee', 'carol'] }]);
    w.server.me = {
      human: 'alice', admin: false, test_mode: false,
      full_names: { alice: 'Alice Ng', 'bob-lee': 'Bob Lee' },
    };
    w.location.hash = '#build';
    const ws = await boot(w);
    ws.deliver({ t: 'members', room: '#build', members: [MEMBERS[0]] });
    ws.deliver({
      t: 'people', people: ['alice', 'bob-lee', 'carol'], online: ['alice'],
      full_names: { alice: 'Alice Ng', 'bob-lee': 'Bob Lee' },
    });
    const human = function (id, from, text) {
      return chat(id, from, text, { sender_kind: 'human', harness: null, via: 'web' });
    };
    ws.deliver({ t: 'msg', room: '#build', msg: human(1, 'bob-lee', 'from bob') });
    ws.deliver({ t: 'msg', room: '#build', msg: human(2, 'carol', 'from carol') });
    ws.deliver({ t: 'msg', room: '#build', msg: chat(3, 'claude-1', 'from claude') });
    ws.deliver({
      t: 'msg', room: '#build',
      msg: chat(4, 'switchboard', 'a notice', { sender_kind: 'system', harness: null }),
    });
    await settle();
    const nickOf = function (text) {
      const row = findAll(w.$('log'), function (n) {
        return n.classList.contains('k-chat') && n.textContent.indexOf(text) >= 0;
      })[0];
      const nick = findAll(row, function (n) { return n.classList.contains('nick'); })[0];
      return { text: nick.textContent, title: nick.title || '', from: row.dataset.from, cls: nick.className };
    };
    const people = function () {
      return findAll(w.$('room-people'), function (n) { return n.classList.contains('person-row'); })
        .map(function (n) {
          const handle = findAll(n, function (c) { return c.classList.contains('m-full'); })[0];
          return { name: n.dataset.name, text: n.textContent, handle: handle ? handle.textContent : '' };
        });
    };
    const youName = findAll(w.$('buddy-me'), function (n) { return n.classList.contains('m-name'); })[0];
    const youHandle = findAll(w.$('buddy-me'), function (n) { return n.classList.contains('m-full'); })[0];
    const before = {
      bob: nickOf('from bob'), carol: nickOf('from carol'),
      agent: nickOf('from claude'), system: nickOf('a notice'),
      you: { name: youName.textContent, handle: youHandle ? youHandle.textContent : '' },
      people: people(),
    };
    click(w.$('focus-toggle'));
    await settle();
    const collapsed = findAll(w.$('log'), function (n) { return n.classList.contains('collapsed-sender'); })
      .map(function (n) { return n.textContent; });
    click(w.$('focus-toggle'));
    type(w, '@lee');
    const option = function (n) {
      const handle = findAll(n, function (c) { return c.classList.contains('m-full'); })[0];
      const name = findAll(n, function (c) { return c.classList.contains('m-name'); })[0];
      return { id: n.id, name: name ? name.textContent : '', handle: handle ? handle.textContent : '' };
    };
    const byFull = findAll(w.$('mentions'), function (n) { return n.attrs.role === 'option'; }).map(option);
    key(w.$('input'), 'Enter');
    const inserted = w.$('input').value;
    type(w, '@rob');  // no match yet: the real name is still Bob Lee
    const beforeRename = w.$('mentions').classList.contains('hidden');
    ws.deliver({
      t: 'people', people: ['alice', 'bob-lee', 'carol'], online: ['alice'],
      full_names: { alice: 'Alice Ng', 'bob-lee': 'Robert Lee' },
    });
    await settle();
    type(w, '@rob');
    const afterRename = findAll(w.$('mentions'), function (n) { return n.attrs.role === 'option'; }).map(option);
    key(w.$('input'), 'Enter');
    return {
      before: before, collapsed: collapsed, byFull: byFull, inserted: inserted,
      beforeRename: beforeRename, after: nickOf('from bob'), afterRename: afterRename,
      insertedAfter: w.$('input').value, peopleAfter: people(),
    };
  },

  // #563: Add someone's username follows the email's local part, the broker's slug and digit
  // rule, and stops once the admin types a name. The first name does not fill it.
  async suggest_name_from_email() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.me = { human: 'alice', admin: true, signin: true, fresh: true, test_mode: false };
    w.server.people = [
      { id: null, name: 'alice', admin: true, email: 'alice@example.com', first_name: 'Alice',
        last_name: 'Ng', sign_in: 'admin', passkeys: 0, password: true },
      { id: 2, name: 'sam-lee', admin: false, email: 'taken@example.com', first_name: 'Sam',
        last_name: 'Lee', sign_in: 'password', passkeys: 0 },
    ];
    w.location.hash = '#build';
    await boot(w);
    click(w.$('open-people'));
    await settle();
    const field = function (id) {
      return findAll(w.$('people-body'), function (n) { return n.id === id; })[0];
    };
    const email = field('person-email');
    const name = field('person-name');
    const first = field('person-first');
    first.value = 'Sam';
    first.dispatch('input', {});
    const afterFirst = name.value;
    email.value = 'pat.smith@example.com';
    email.dispatch('input', {});
    const free = name.value;
    email.value = 'extra.person+x@example.com';
    email.dispatch('input', {});
    const plus = name.value;
    email.value = 'sam.lee@example.com';
    email.dispatch('input', {});
    const taken = name.value;
    name.value = 'chosen';
    name.dispatch('input', {});
    email.value = 'other.person@example.com';
    email.dispatch('input', {});
    return {
      placeholder: name.placeholder, emailPlaceholder: email.placeholder,
      afterFirst: afterFirst, free: free, plus: plus, taken: taken, afterHand: name.value,
    };
  },

  // #566: SWITCHBOARD_HUMAN_NAME locks the username only. The owner's Name input is
  // read-only; First name and Last name on the same card stay editable.
  async owner_names_editable_when_username_locked() {
    const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
    w.server.me = {
      human: 'alice', admin: true, signin: true, fresh: true, test_mode: false, name_locked: true,
      first_name: 'Alice', last_name: 'Ng',
    };
    w.server.people = [
      { id: null, name: 'alice', admin: true, email: 'alice@example.com', first_name: 'Alice',
        last_name: 'Ng', sign_in: 'admin', passkeys: 0, password: true },
    ];
    w.location.hash = '#build';
    await boot(w);
    click(w.$('open-people'));
    await settle();
    const field = function (id) {
      const n = findAll(w.$('people-body'), function (el) { return el.id === id; })[0];
      if (!n) throw new Error('no #' + id);
      return n;
    };
    const labelText = function (id) {
      const n = findAll(w.$('people-body'), function (el) {
        return el.tag === 'label' && el.attrs.for === id;
      })[0];
      if (!n) throw new Error('no label for #' + id);
      return n.textContent;
    };
    const name = field('name-owner');
    const first = field('first-owner');
    const last = field('last-owner');
    const save = field('names-save-owner');
    return {
      nameReadOnly: !!name.readOnly,
      firstReadOnly: !!first.readOnly,
      lastReadOnly: !!last.readOnly,
      firstLabel: labelText('first-owner'),
      lastLabel: labelText('last-owner'),
      save: save.textContent,
      saveDisabled: !!save.disabled,
    };
  },

  // #914 F3: the socket brings A while the first page is on its way, and the page holds A and a later B; then the
  // socket brings B. The log is A, B in id order, each once.
  async filter_overlap() {
    const { w, ws } = await buildRoom(MEMBERS);
    const a = chat(600, 'claude-1', '@alice which branch?', { mentions: ['alice'] });
    const b = chat(601, 'codex-1', '@alice and the tests?', { mentions: ['alice'] });
    w.server.onFilter = function () { return { messages: [a, b], next: null }; };
    w.server.holdNext.add('GET /api/rooms/build/filter?show=mentions');
    click(w.$('filter-mentions'));
    await settle();
    ws.deliver({ t: 'msg', room: '#build', msg: a });
    await settle();
    w.server.release('GET /api/rooms/build/filter?show=mentions');
    await settle();
    ws.deliver({ t: 'msg', room: '#build', msg: b });
    await settle();
    return { ids: logIds(w), note: w.$('room-filter-note').textContent };
  },

  // #914 F2: a message outside the page's history has one stored file when Files first asks; a second upload ends
  // before that answer comes, and its file frame asks the broker for a fresh row. The first answer lands first,
  // then the fresh row with both files. The row shows a download for each.
  async filter_file_after_page() {
    const { w, ws } = await buildRoom(MEMBERS);
    const sha = 'sha256:' + '0'.repeat(64);
    const one = { id: 'a'.repeat(32), name: 'one.txt', state: 'stored', size: 3 };
    const two = { id: 'b'.repeat(32), name: 'two.txt', state: 'stored', size: 3 };
    const text = 'artifact: one.txt | 3 | ' + sha + ' | /Users/someone/one.txt\n' +
      'artifact: two.txt | 3 | ' + sha + ' | /Users/someone/two.txt';
    const early = chat(700, 'claude-1', text, { files: [one] });
    const late = chat(700, 'claude-1', text, { files: [one, two] });
    w.server.onFilter = function (_slug, p) {
      return p.limit === '1' ? { messages: [late], next: null } : { messages: [early], next: null };
    };
    w.server.holdNext.add('GET /api/rooms/build/filter?show=files');
    w.server.holdNext.add('GET /api/rooms/build/filter?show=files&before=701&limit=1');
    click(w.$('filter-files'));
    await settle();
    ws.deliver({ t: 'file', room: '#build', message_id: 700, file: two });
    await settle();
    w.server.release('GET /api/rooms/build/filter?show=files');
    await settle();
    w.server.release('GET /api/rooms/build/filter?show=files&before=701&limit=1');
    await settle();
    const row = w.$('log').children.find(function (c) { return c.dataset && c.dataset.id === '700'; });
    const links = row ? findAll(row, function (n) { return n.tag === 'a' && n.classList.contains('md-file'); }) : [];
    return { ids: logIds(w), downloads: links.map(function (a) { return a.href; }).sort(),
             asked: w.server.filterGets };
  },

  // #914 F7: Files shows its newest page (more before it); an upload is stored for a much older message, and the
  // broker's row for it comes in. The note counts what is shown without calling it the newest.
  async filter_old_file_note() {
    const { w, ws } = await buildRoom(MEMBERS);
    const file = function (c) { return { id: c.repeat(32), name: c + '.txt', state: 'stored', size: 3 }; };
    const page = [chat(800, 'claude-1', 'one', { files: [file('a')] }), chat(801, 'claude-1', 'two', { files: [file('b')] })];
    const old = chat(300, 'claude-1', 'old', { files: [file('c')] });
    w.server.onFilter = function (_slug, p) {
      return p.limit === '1' ? { messages: [old], next: 299 } : { messages: page, next: 800 };
    };
    click(w.$('filter-files'));
    await settle();
    const before = w.$('room-filter-note').textContent;
    ws.deliver({ t: 'file', room: '#build', message_id: 300, file: file('c') });
    await settle();
    return { before: before, ids: logIds(w), note: w.$('room-filter-note').textContent };
  },
};

function logIds(w) {
  return w.$('log').children.filter(function (c) { return c.dataset && c.dataset.id; })
    .map(function (c) { return c.dataset.id; });
}

async function closeScenario(twoRooms, frameLate) {
  const rooms = [{ id: 1, name: '#build', created_at: 100 }];
  if (twoRooms) rooms.push({ id: 2, name: '#ops', created_at: 101 });
  const w = makeWorld(rooms);
  w.location.hash = '#build';
  const ws = await boot(w);
  let ws2 = ws;
  if (!frameLate) w.server.holdNext.add('POST /api/rooms/build/command');
  w.server.onCommand = function (slug, text) {
    if (slug !== 'build' || text !== '/close') throw new Error('unexpected command ' + slug + ' ' + text);
    w.server.rooms = w.server.rooms.filter(function (r) { return r.name !== '#build'; });
    w.server.closed = 1;
    // the broker sends the rooms frame before it answers the command
    if (frameLate) w.server.holdNext.add('GET /api/rooms');
    ws2.deliver({ t: 'rooms', rooms: w.server.rooms.map(function (r) { return r.name; }) });
    return { ok: true, text: CLOSE_REPLY };
  };
  await send(w, '/close');
  await settle();
  click(findAll(w.$('app-dialog'), function (n) { return n.id === 'app-dialog-action'; })[0]);
  await settle();
  if (frameLate) w.server.release('GET /api/rooms');  // the frame's listing lands last
  else w.server.release('POST /api/rooms/build/command');  // the command's answer lands last
  await settle();
  return report(w, ws, { hash: w.location.hash });
}

async function replacedScenario(newId, newCreated) {
  const w = makeWorld([{ id: 1, name: '#build', created_at: 100 }]);
  w.location.hash = '#build';
  const ws = await boot(w);
  ws.deliver({ t: 'msg', room: '#build', msg: { id: 10, ts: 1790000000, kind: 'chat', from: 'alice',
                                                  sender_kind: 'human', text: 'old history line' } });
  await settle();
  ws.sent.length = 0;
  w.server.rooms = [{ id: newId, name: '#build', created_at: newCreated }];
  ws.deliver({ t: 'rooms', rooms: ['#build'] });
  await settle();
  return report(w, ws);
}

async function main() {
  const name = process.argv[2];
  if (!SCENARIOS[name]) throw new Error('no scenario ' + name);
  const out = await SCENARIOS[name]();
  process.stdout.write(JSON.stringify(out) + '\n');
}

main().catch(function (e) {
  process.stderr.write(String(e && e.stack || e) + '\n');
  process.exit(1);
});
