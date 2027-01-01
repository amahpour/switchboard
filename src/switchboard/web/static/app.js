// switchboard web UI ("A · Native", issue #19). Vanilla JS, no build step, one IIFE.
//
// Security model (DESIGN.md §5.5, §12.1, §29):
// - Every node is built with createElement / textContent. No HTML strings are ever parsed,
//   so text from agents can never become markup or script.
// - Chat bodies go through md.js (window.SBMarkdown.render), which builds a DOM fragment
//   from a small Markdown subset. md.js owns the only link path in the static JS (http(s)
//   only, never this switchboard page). This file never sets a link target itself.
// - Icons are inline SVG built with createElementNS (SVG namespace only) and a fixed path
//   table below; no icon data ever comes from the network.
// - The page never holds a token: the session is an HttpOnly cookie, and every write
//   carries the X-Switchboard header (the broker's CSRF check).
// - Nothing is kept in browser storage; all state lives in memory for this page view.
//
// Test harness contract (tests/web_app_harness.js runs this file in node against a tiny
// fake DOM): the boot, msg, members, room, rooms, notice, send and command paths use only
// getElementById, createElement, createDocumentFragment, className/classList, dataset,
// textContent, append, replaceChildren, setAttribute, addEventListener, focus,
// requestSubmit and plain property sets. Anything else (createElementNS, navigator,
// matchMedia, querySelector, closest, scrollIntoView, ...) is feature-checked or used
// only from click handlers.
'use strict';

(function () {
  const $ = (id) => document.getElementById(id);
  const roomTitleButton = $('room-title-button');
  const whiteboard = window.SBWhiteboard;
  const talk = window.SBTalk && window.SBTalk.supported ? window.SBTalk : null;  // §65
  const pictures = window.SBPictures || null;  // §53
  let whiteboardOpen = false;
  function closeWhiteboard() {
    if (!whiteboard) return;
    whiteboard.close(); whiteboardOpen = false;
    $('whiteboard-panel').classList.add('hidden');
    $('app').classList.remove('whiteboard-open');
    $('whiteboard-toggle').setAttribute('aria-pressed', 'false');
  }
  // The button works only with a room: disabled until the page has chosen one, and again when it has none, so
  // a click is never lost and nothing remembers it (#1113). Call it wherever `state.active` is set.
  function syncWhiteboardButton() { $('whiteboard-toggle').disabled = !state.active; }
  // A held board change is the person's to send from that room. Navigating (another room, Home, Usage) keeps it;
  // only really leaving the room, or the room going away, drops what waits (#1103).
  function forgetBoard(room) { if (whiteboard && room) whiteboard.forget(room); }
  if (whiteboard) {
    whiteboard.configure({ host: $('whiteboard-host'), status: $('whiteboard-status'), result: function (room, request, result) {
      if (state.wsOpen && state.active === room) state.ws.send(JSON.stringify({ t: 'board', room, request, result }));
    }, send: function (room, elements) {
      if (!state.wsOpen || !state.ws || !state.rooms.has(room)) return false;
      state.ws.send(JSON.stringify({ t: 'board', room, elements }));
      return true;
    } });
    $('whiteboard-toggle').addEventListener('click', function () {
      if (whiteboardOpen) { closeWhiteboard(); noteShown(); return; }
      if (!state.active) return;
      state.pastBoards = null;
      state.boardOpen = false; renderBoard();
      whiteboardOpen = true;
      $('app').classList.add('whiteboard-open');
      $('whiteboard-panel').classList.remove('hidden');
      $('whiteboard-toggle').setAttribute('aria-pressed', 'true');
      whiteboard.open(state.active);
    });
    $('whiteboard-close').addEventListener('click', function () {
      closeWhiteboard();
      noteShown();  // the log is back on screen
      // the pencil is a row of the More sheet on a phone (§29.2): focus goes to More, which opened it
      if (!tryFocus($('whiteboard-toggle'))) $('room-more').focus();
    });
  }
  const MAX_LINES = 2000;
  const CONT_WINDOW_S = 300;       // a same-sender message within 5 minutes is a continuation row
  const REFETCH_MS = 800;          // Inspector refetch debounce
  const COPIED_MS = 1600;          // how long "Copied" / "Session id copied" shows
  // what each of the two wake limits stops, said once for the room's wake dialog and Settings (#131, #965):
  // 0 is the normal value for both (no limit), so neither warns about it
  const BUDGET_HINT = 'The most times agents in the room are woken in an hour. 0 means no limit.';
  const HOPS_HINT = 'Pauses the room after this many agent messages in a row with none from a person. 0 means no limit.';
  const QUIET_HINT = 'Agents here wake only for messages addressed to them: from you, an @mention or a reply. ' +
    'Agents that join later are quiet too.';
  // a room's cloud agents (§49.16, #1054): what letting them in means, in the room's wake dialog
  const CLOUD_HINT = 'A chat app or another MCP client with a cloud agent token may join. Nothing wakes it unless ' +
    'its person gave it a Claude routine: otherwise it reads and posts only when its person asks. On for every room unless you untick it.';

  // harness key -> [avatar monogram, display name, avatar glyph (an ICONS name) shown instead,
  //                  a word written under the glyph on the Inspector's large avatar]
  const HARNESS = {
    claude: ['CC', 'Claude Code', 'bubble', 'Claude'], codex: ['CX', 'Codex'], devin: ['DV', 'Devin'],
    cursor: ['CU', 'Cursor'], opencode: ['OC', 'OpenCode', 'code', 'OC'], grok: ['GK', 'Grok Build'],
    antigravity: ['AG', 'Antigravity'],
    cloud: ['CL', 'Cloud agent'], test: ['TS', 'Test'], unknown: ['??', 'Unknown'],
  };
  const STATUS_WORD = {
    starting: 'Starting', idle: 'Idle', busy: 'Busy', 'waiting-approval': 'Waiting for approval', offline: 'Offline',
  };

  const state = {
    me: null,          // { human, admin, test_mode, version, commit, preferences, hosted, signin, passkeys, password, fresh }
    // name -> { name, slug, id, createdAt, lastId, msgs: [], members: [], settings: {},
    //           unread: 0 (addressed to me: the red count), quiet: false (other new agent chat) }
    rooms: new Map(),
    ncOpen: false,     // the Members group "Not connected (n)" is unfolded (#814)
    otherOpen: null,   // the sidebar's Other rooms is unfolded (§63); null: open only when they are in no room
    home: false,       // the home page is shown instead of a room (#626, §55); no room is active then
    usage: false,      // the usage page is shown instead of a room (#818, §61); no room is active then
    usagePeriod: 'today',  // 'today' or 'week': the Usage page's switch, kept until the page is reloaded (§61.6)
    usageData: null,   // the last GET /api/usage
    usageError: null,  // a failed refresh keeps usageData and says why
    usageSeq: 0,       // only the newest answer is drawn
    homeData: null,    // the last GET /api/home
    homeSeq: 0,        // only the newest answer is applied
    roomsAsked: 0,     // GET /api/rooms calls made (loadRooms)
    roomsApplied: 0,   // the newest of them applied: an older listing landing later is dropped
    homeTimer: null,
    homeTimerMs: 0,    // the delay the pending refresh was set with
    homeSkew: 0,       // the broker's clock minus this page's, so "12 min" is the broker's
    homeForms: new Map(),  // card key -> { open, text, ... }: what a person has half done survives a refresh
    seenWait: new Set(),   // POST /api/rooms/{slug}/seen requests in flight: Home waits for them before it asks (#663)
    pinsOpen: false,   // the header's pinned list is open (#292)
    claimsOpen: false, // the header's claim board is open (#545)
    closed: 0,         // how many closed rooms there are (GET /api/rooms), for the Closed row
    closedRooms: [],   // GET /api/closed-rooms, as the Closed sheet shows it
    active: null,
    ws: null,
    wsOpen: false,
    wsEverOpen: false,  // a socket was up once: a close now is a drop, not the first connect (#129)
    backoff: 500,
    pingTimer: null,
    offlineTimer: null,
    held: [],          // files waiting in the composer: {file, name, up, room, sending}
    sendQueue: null,   // sends (typed or from the Inspector) go out one at a time, in order
    // Inspector: which agent, the latest member-detail GET, and its UI toggles
    inspect: null,     // { room, name, host } for an agent, { room, call: true } for the room's call, or null (Members)
    detail: null,      // { room, name, data } from GET /api/rooms/{slug}/members/{name}
    callEnd: null,  // { key, can }: whether this viewer may end the room's hosted call (#623), per room and key
    callEndAsk: null,  // the key whose answer is on its way
    callDetail: null,  // { room, data } from GET /api/rooms/{slug}/call: the open call's details, for this viewer (#623)
    callRow: null,     // the call's row button in Members, for focus on "back"
    inspSeq: 0,        // only the newest detail response is applied
    inspTimer: null,
    statusTimer: null,
    inspUi: null,      // { menu, queueOpen, copied, pokeCopied }
    insp: {},          // references to Inspector nodes built here (ids are not looked up)
    rowRefs: new Map(),  // member name -> its row button, for focus on "back"
    pop: null,         // composer popover: { kind: 'palette'|'mentions', items, sel, start }
    mentionIntent: false, // an @ query can have no matches until a members frame arrives (#505)
    sheetOpener: null, // the control that opened the Closed or People sheet (focus returns to it)
    passkeyBusy: false, // an Add a passkey ceremony is under way
    pastBoards: null,  // the room's past boards, list or selected read-only board
    boardOpen: false,  // the active room's review board is shown instead of its log (#80)
    everyone: [],        // every person on a hosted broker, from the `people` frame (#354); empty on a desktop
    online: new Set(),   // those of them with a page open now
    peopleAll: false,    // a long People list is shown whole
    boardDetailW: null,  // the open card's width, set with its divider (#343): a step, 'max', or null (its share)
    boardSel: null,    // the label of the board card whose detail is open
    // Focus mode (#99): collapse agent chat not addressed to you. In memory only: no existing
    // preference fits a plain on/off toggle, and the lint bans browser storage for a new one
    // (§5.5, DESIGN.md §29.1), so it starts off again on every reload.
    focusMode: false,
    sheetOpenerKey: null, // its data-focus key
    focusAfter: null,  // a data-focus key to move to at the next render (a new agent token's card)
    winSteps: {},  // which of the new token's Windows steps are open ('claude', 'codex')
    spoken: false,     // the message box holds words that were spoken (§65)
    aloud: null,       // the room whose replies are read aloud, after a spoken message
    draft: null,       // composer text a catch-up entry replaced; it comes back after the command (fillComposer)
    // people (a hosted broker, §32): the admin section's list, and the one-time password just made
    people: [],
    // what's typed in Add someone, kept across renders (#192): the name follows the first name
    // until it's typed by hand
    peopleDraft: { first: '', last: '', email: '', name: '', nameTyped: false },
    emailDrafts: new Map(),  // person key -> the email typed on their card, kept across renders
    emailNotes: new Map(),   // person key -> {text, bad}: what the last save on their card said
    nameDrafts: new Map(),   // the same for the name in the rooms on their card (#114)
    nameNotes: new Map(),
    namesDrafts: new Map(),  // person key -> {first, last}: First and Last name typed on the card (#566)
    namesNotes: new Map(),
    adminNotes: new Map(),  // person key -> {text, bad}: Make admin / Remove admin on their card (#569)
    peopleBusy: new Map(),  // person id (or 'add') -> what is running for them
    invite: null,      // { id, name, password, invite } to send, until Done
    copiedInvite: false,
    passwordBusy: false,
  };

  // ------------------------------------------------------------ helpers
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }

  function btn(cls, text) {
    const b = el('button', cls, text);
    b.type = 'button';
    return b;
  }

  // An option row (#995): a checkbox, its label and, tight under the label, its hint, all one <label> so a click
  // on the hint ticks the box. The box is named by the label text alone and described by the hint.
  function optionRow(id, labelText, hint, on) {
    const row = el('label', 'opt-row');
    const box = el('input');
    box.type = 'checkbox';
    box.id = id;
    box.checked = on === true;
    const text = el('span', 'opt-text');
    const name = el('span', 'opt-label', labelText);
    name.id = id + '-label';
    box.setAttribute('aria-labelledby', name.id);
    text.append(name);
    if (hint) {
      const note = el('span', 'opt-hint', hint);
      note.id = id + '-hint';
      box.setAttribute('aria-describedby', note.id);
      text.append(note);
    }
    row.append(box, text);
    return { row: row, box: box };
  }

  // Select all for a list of three or more boxes (#995): ticked when every box is, empty when none is, mixed
  // (`indeterminate`) otherwise. Returns its row, or null for a shorter list.
  function selectAllRow(id, labelText, boxes) {
    if (boxes.length < 3) return null;
    const made = optionRow(id, labelText, null, false);
    made.row.classList.add('opt-all');
    const sync = function () {
      const n = boxes.filter(function (b) { return b.checked; }).length;
      made.box.checked = n === boxes.length;
      made.box.indeterminate = n > 0 && n < boxes.length;
    };
    made.box.addEventListener('change', function () {
      for (const b of boxes) b.checked = made.box.checked;
      made.box.indeterminate = false;
    });
    for (const b of boxes) b.addEventListener('change', sync);
    sync();
    return made.row;
  }

  // One modal for actions, notices, and the New room form. The dialog's native close event
  // handles both Esc and Cancel; every caller gets the same answer and focus goes back to its opener.
  let dialogQueue = Promise.resolve();
  function openDialog(options) {
    const next = dialogQueue.then(function () {
      return new Promise(function (resolve) {
        const dlg = $('app-dialog');
        const opener = document.activeElement;
        // A render while the dialog is open can replace its opener (a search result redrawn when a
        // search lands): the opener's data-focus key finds its replacement in the same container.
        const openerKey = opener && opener.dataset ? opener.dataset.focus || null : null;
        const openerBox = openerKey && opener.parentElement ? opener.parentElement.closest('[id]') : null;
        const settings = options.kind === 'settings';
        unsetAttr(dlg, 'aria-describedby');  // shared: only the look and picture dialogs set it
        const form = el(settings ? 'div' : 'form', 'app-dialog-form' + (settings ? ' settings-content' : ''));
        form.noValidate = true;
        const title = el('h2', null, options.title);
        title.id = 'app-dialog-title';
        let settingsFocus = null;
        if (settings) {
          const head = el('div', 'settings-head');
          const close = btn('icon-btn', null);
          close.id = 'settings-close';
          close.setAttribute('aria-label', 'Close settings');
          close.append(icon('close'));
          close.addEventListener('click', function () { dlg.close('cancel'); });
          form.append(head);
          settingsFocus = options.build(form, head, title, close, options.group);
        } else form.append(title);
        if (options.body) {
          const body = el('p', 'app-dialog-body', options.body);
          body.id = 'app-dialog-body';
          form.append(body);
        }
        if (options.note) {  // a smaller second line
          const note = el('p', 'app-dialog-note', options.note);
          note.id = 'app-dialog-note';
          form.append(note);
        }
        let name = null;
        let validName = null;
        let rulesInput = null;
        let privateBox = null;
        if (options.kind === 'room' || options.kind === 'rename') {
          const label = el('label', null, 'Name');
          label.setAttribute('for', 'app-dialog-name');
          name = el('input');
          name.id = 'app-dialog-name';
          name.type = 'text';
          name.autocomplete = 'off';
          name.placeholder = '#build';
          name.value = options.initial || '';
          name.setAttribute('aria-describedby', 'app-dialog-error');
          const error = el('p', 'app-dialog-error');
          error.id = 'app-dialog-error';
          error.setAttribute('role', 'status');
          form.append(label, name, error);
          if (options.kind === 'room' && state.me && state.me.signin) {
            // a hosted broker with people (§44): a room only the people you add see
            const row = el('label', 'check-row');
            privateBox = el('input');
            privateBox.type = 'checkbox';
            privateBox.id = 'app-dialog-private';
            row.append(privateBox, el('span', null, 'Private: only the people you add see it'));
            form.append(row);
          }
          validName = function () {
            const value = String(name.value || '').trim().toLowerCase();
            const room = value.startsWith('#') ? value : '#' + value;
            const valid = /^#[a-z0-9][a-z0-9_-]{0,31}$/.test(room);
            // Renaming: the name the dialog opens with is taken, by this room. That is nothing to
            // warn about (it said "already exists" before anyone had typed, #334) and nothing
            // to save, so Rename waits for a different name.
            const same = options.kind === 'rename' && room === String(options.initial || '').toLowerCase();
            const taken = !same && state.rooms.has(room);
            error.textContent = !value ? '' : !valid
              ? 'Use a name like #build: letters, numbers, _ or -, up to 32 characters.'
              : taken ? room + ' already exists. Pick another name.' : '';
            action.disabled = !valid || taken || same;
            return action.disabled ? null : room;
          };
        }
        if (options.kind === 'rules') {
          const label = el('label', null, 'Room rules');
          label.setAttribute('for', 'app-dialog-rules');
          rulesInput = el('textarea', 'rules-textarea');
          rulesInput.id = 'app-dialog-rules';
          rulesInput.maxLength = 2000;
          rulesInput.value = options.initial || '';
          const count = el('span', 'rules-count');
          count.id = 'app-dialog-rules-count';
          const updateCount = function () { count.textContent = rulesInput.value.length + ' / 2000'; };
          rulesInput.addEventListener('input', updateCount);
          updateCount();
          form.append(label, rulesInput, count);
        }
        let budgetInput = null, hopsInput = null, quietBox = null, cloudBox = null, validWake = null;
        if (options.kind === 'wake') {
          const init = options.initial || {};
          const budgetLabel = el('label', null, 'Wake budget per hour');
          budgetLabel.setAttribute('for', 'app-dialog-budget');
          budgetInput = el('input');
          budgetInput.id = 'app-dialog-budget';
          budgetInput.type = 'number';
          budgetInput.min = '0';
          budgetInput.max = '1000000';
          budgetInput.inputMode = 'numeric';
          budgetInput.value = String(init.budget_per_hour);
          const hopsLabel = el('label', null, 'Hop limit');
          hopsLabel.setAttribute('for', 'app-dialog-hops');
          hopsInput = el('input');
          hopsInput.id = 'app-dialog-hops';
          hopsInput.type = 'number';
          hopsInput.min = '0';
          hopsInput.max = '1000';
          hopsInput.inputMode = 'numeric';
          hopsInput.value = String(init.hop_limit);
          const budgetHint = el('p', 'fine', BUDGET_HINT);
          budgetHint.id = 'app-dialog-budget-hint';
          const hopsHint = el('p', 'fine', HOPS_HINT);
          hopsHint.id = 'app-dialog-hops-hint';
          const wakeError = el('p', 'app-dialog-error');
          wakeError.id = 'app-dialog-wake-error';
          wakeError.setAttribute('role', 'status');
          validWake = function () {
            const b = Number(budgetInput.value);
            const h = Number(hopsInput.value);
            const bOk = budgetInput.value !== '' && Number.isInteger(b) && b >= 0 && b <= 1000000;
            const hOk = hopsInput.value !== '' && Number.isInteger(h) && h >= 0 && h <= 1000;
            wakeError.textContent = !bOk
              ? 'Wake budget per hour must be a whole number from 0 to 1,000,000.'
              : !hOk ? 'Hop limit must be a whole number from 0 to 1,000.' : '';
            action.disabled = !(bOk && hOk);
          };
          budgetInput.addEventListener('input', validWake);
          hopsInput.addEventListener('input', validWake);
          // a quiet room (§50.1, #975): a plain checkbox, which Save types as the person's own /room quiet on|off
          const quiet = optionRow('app-dialog-quiet', 'Quiet room', QUIET_HINT, init.quiet === true);
          quietBox = quiet.box;
          form.append(budgetLabel, budgetInput, budgetHint, hopsLabel, hopsInput, hopsHint, quiet.row);
          // cloud agents (§49.16, #1054): shown only while an admin has them on; Save types /room cloud on|off
          if (typeof init.cloud === 'boolean') {
            const cloud = optionRow('app-dialog-cloud', 'Cloud agents may join', CLOUD_HINT, init.cloud);
            cloudBox = cloud.box;
            form.append(cloud.row);
          }
          form.append(wakeError);
        }
        let voiceBox = null, listenBox = null;
        if (options.kind === 'calls') {
          const init = options.initial || {};
          // two plain checkboxes: Save types "/room voice on|off" and "/room listen on|off" for the person, so
          // the broker checks the role as it does for the commands (§52.3)
          const rowFor = function (id, labelText, hint, on) {
            const made = optionRow(id, labelText, hint, on);
            form.append(made.row);
            return made.box;
          };
          voiceBox = rowFor('app-dialog-call-voice', 'Calls start with Voice on',
            'Agents can speak in every call here, from the first moment. You can still turn Voice off on the call bar.',
            init.voice);
          listenBox = rowFor('app-dialog-call-listen', 'Agents listen on calls',
            'Every agent here wakes on call talk without being named, up to the cap for the call. You can turn one off on the call bar.',
            init.listen);
        }
        // the room's coordinator (§50.2, #976): the six room actions a person may tick for one agent, all unticked
        // for a new one; Save types "/coordinator <name> <actions>", Remove "/coordinator off"
        const coordBoxes = {};
        let removeBtn = null;
        if (options.kind === 'coordinator') {
          const init = options.initial || {};
          const made = options.actions.map(function (a) {
            return optionRow('app-dialog-coord-' + a.key, a.label, a.hint, (init.actions || []).indexOf(a.key) >= 0);
          });
          options.actions.forEach(function (a, i) { coordBoxes[a.key] = made[i].box; });
          const all = selectAllRow('app-dialog-coord-all', 'All actions', made.map(function (m) { return m.box; }));
          if (all) form.append(all);
          for (const m of made) form.append(m.row);
          if (init.current) {
            removeBtn = btn('btn-danger', 'Remove coordinator');
            removeBtn.id = 'app-dialog-coord-remove';
          }
        }
        // an agent's picture (#1281, §29.12): the upload card's slots, sent as soon as a file is chosen
        if (options.kind === 'picture') {
          dlg.setAttribute('aria-describedby', 'app-dialog-body');
          removeBtn = options.build(form, function () { return dlg.open && form.parentNode === dlg; });
        }
        // an agent's look (#1281): a preview at the log's size, the colours as radios, two letters
        let lookRadios = null, lookLetters = null, lookError = null, lookValue = null;
        if (options.kind === 'look') {
          // who the change reaches is said with the dialog's name, not only on the way through it
          dlg.setAttribute('aria-describedby', 'app-dialog-body app-dialog-note');
          const preview = el('div', 'look-preview');
          const colours = el('fieldset', 'look-colors');
          colours.append(el('legend', null, 'Colour'));
          lookRadios = LOOK_COLORS.map(function (c) {
            const row = el('label', 'look-swatch c-' + c);
            row.title = c.charAt(0).toUpperCase() + c.slice(1);
            const radio = el('input');
            radio.type = 'radio';
            radio.name = 'app-dialog-look-color';
            radio.id = 'app-dialog-look-' + c;
            radio.value = c;
            radio.checked = c === options.initial.color;
            radio.setAttribute('aria-label', row.title);
            row.append(radio);
            colours.append(row);
            return radio;
          });
          const label = el('label', null, 'Letters');
          label.setAttribute('for', 'app-dialog-look-letters');
          lookLetters = el('input');
          lookLetters.id = 'app-dialog-look-letters';
          lookLetters.type = 'text';
          lookLetters.maxLength = 2;
          lookLetters.autocomplete = 'off';
          lookLetters.spellcheck = false;
          lookLetters.value = options.initial.letters;
          lookError = el('p', 'app-dialog-error');
          lookError.setAttribute('role', 'alert');
          lookValue = function () {
            const on = lookRadios.find(function (x) { return x.checked; });
            return { color: on ? on.value : '', letters: String(lookLetters.value).toUpperCase() };
          };
          const draw = function () {
            const v = lookValue();
            // no letters in the preview until they are ones that can be saved
            const letters = LOOK_LETTERS.test(v.letters) ? v.letters : '';
            preview.replaceChildren(avatar(avatarOf(options.agent), 'agent', options.agent.name, '', { color: v.color, letters: letters }));
          };
          for (const radio of lookRadios) radio.addEventListener('change', draw);
          lookLetters.addEventListener('input', draw);
          draw();
          form.append(preview, colours, label, lookLetters, lookError);
          if (options.pictured) {
            const line = el('p', 'fine', 'This agent has a picture, which is shown instead of these.');
            line.id = 'app-dialog-look-pictured';
            form.insertBefore(line, preview);
            dlg.setAttribute('aria-describedby', 'app-dialog-body app-dialog-note app-dialog-look-pictured');
          }
          if (options.clearLabel) {
            removeBtn = btn('btn', options.clearLabel);
            removeBtn.id = 'app-dialog-look-clear';
          }
        }
        let personPick = null;
        if (options.kind === 'person') {
          const label = el('label', null, 'Person');
          label.setAttribute('for', 'app-dialog-person');
          personPick = el('select');
          personPick.id = 'app-dialog-person';
          for (const n of options.people) {
            const o = el('option', null, n);
            o.value = n;
            personPick.append(o);
          }
          form.append(label, personPick);
        }
        let handoffPick = null;
        if (options.kind === 'handoff') {
          const label = el('label', null, 'Posted by');
          label.setAttribute('for', 'app-dialog-agent');
          handoffPick = el('select');
          handoffPick.id = 'app-dialog-agent';
          for (const agent of options.agents) {
            const option = el('option', null, agent);
            option.value = agent;
            handoffPick.append(option);
          }
          handoffPick.value = options.initial;
          const summaryLabel = el('h3', 'handoff-label', 'Review summary');
          const summary = el('pre', 'handoff-summary', options.plan.summary);
          const commentsLabel = el('h3', 'handoff-label', 'Line comments · leave conversations open');
          const comments = el('ul', 'handoff-comments');
          for (const comment of options.plan.comments) {
            const row = el('li', 'handoff-comment');
            row.append(el('strong', null, comment.file + ':' + comment.line),
              el('p', null, comment.body));
            comments.append(row);
          }
          if (!options.plan.comments.length) comments.append(el('li', null, 'No line comments.'));
          form.append(label, handoffPick, summaryLabel, summary, commentsLabel, comments);
        }
        const buttons = el('div', 'app-dialog-buttons');
        const cancel = btn('btn', 'Cancel');
        cancel.id = 'app-dialog-cancel';
        const action = btn(options.danger ? 'btn-danger' : 'btn-primary', options.action);
        action.id = 'app-dialog-action';
        action.type = 'submit';
        if (options.kind === 'notice' || options.kind === 'picture') cancel.classList.add('hidden');
        if (!settings) {
          if (removeBtn) buttons.append(removeBtn, el('span', 'dialog-spacer'));
          buttons.append(cancel, action);
          form.append(buttons);
        }
        dlg.replaceChildren(form);
        dlg.classList.toggle('app-dialog-settings', settings);
        dlg.dataset.kind = options.kind || 'confirm';
        dlg.returnValue = 'cancel';
        let answer = null;
        dlg.onclose = function () {
          dlg.onclose = null;
          dlg.dataset.kind = '';
          const returnTo = settings && phone() ? $('rooms-toggle')
            : options.kind === 'handoff' ? $('board-handoff')
              : (opener && opener.id === 'insp-remove' ? $('insp-remove') : opener);
          if (returnTo === opener && opener && !opener.isConnected && openerBox && openerBox.isConnected) {
            refocus(openerBox, openerKey);
          } else if (returnTo && typeof returnTo.focus === 'function') returnTo.focus();
          resolve(dlg.returnValue === 'action' ? answer : null);
        };
        if (!settings) {
          cancel.addEventListener('click', function () { dlg.close('cancel'); });
          // the look dialog's Save and clear: the request first, and a refusal is said here, with the dialog open
          // one request at a time, and its answer acts only while this form is the one on the page: #app-dialog is
          // shared, so after Cancel or Esc it may hold another dialog
          let lookBusy = false;
          const stillHere = function () { return dlg.open && form.parentNode === dlg; };
          const lookOff = function (off) {
            action.disabled = off;
            if (removeBtn) removeBtn.disabled = off;
          };
          const saveLook = async function (look) {
            if (lookBusy) return;
            lookError.textContent = '';
            if (look && !LOOK_LETTERS.test(look.letters)) {  // said here, without a request the broker would refuse
              lookError.textContent = 'Letters: one or two of A to Z or 0 to 9.';
              return;
            }
            const had = document.activeElement;  // a button turned off loses the focus
            lookBusy = true;
            lookOff(true);
            try {
              await options.save(look);
              if (!stillHere()) return;
              answer = true;
              dlg.close('action');
            } catch (e) {
              const why = String(e.message || e);
              if (!stillHere()) { options.lost(why); return; }
              lookBusy = false;
              lookOff(false);
              lookError.textContent = why;
              const at = document.activeElement;
              if (had && had.focus && (!at || at === document.body || at === dlg)) had.focus();
            }
          };
          if (removeBtn && options.kind !== 'picture') {  // the picture's removes for itself, and stays open
            removeBtn.type = 'button';
            removeBtn.addEventListener('click', function () {
              if (options.kind === 'look') { saveLook(null); return; }
              answer = { remove: true };
              dlg.close('action');
            });
          }
          action.addEventListener('click', function (ev) {
            ev.preventDefault();
            form.requestSubmit();
          });
          form.addEventListener('submit', function (ev) {
            ev.preventDefault();
            if (options.kind === 'look') { saveLook(lookValue()); return; }
            if (options.kind === 'room' || options.kind === 'rename') {
              const room = validName();
              if (!room) return;
              answer = privateBox ? { name: room, private: privateBox.checked } : room;
            } else if (options.kind === 'rules') answer = rulesInput.value;
            else if (options.kind === 'person') answer = personPick.value;
            else if (options.kind === 'handoff') answer = handoffPick.value;
            else if (options.kind === 'calls') answer = { voice: voiceBox.checked, listen: listenBox.checked };
            else if (options.kind === 'coordinator') {
              answer = { actions: options.actions.filter(function (a) { return coordBoxes[a.key].checked; })
                .map(function (a) { return a.key; }) };
            } else if (options.kind === 'wake') {
              answer = {
                budget_per_hour: Number(budgetInput.value), hop_limit: Number(hopsInput.value), quiet: quietBox.checked,
              };
              if (cloudBox) answer.cloud = cloudBox.checked;
            } else answer = true;
            dlg.close('action');
          });
        }
        if (name) {
          name.addEventListener('input', validName);
          validName();
        }
        if (validWake) validWake();
        dlg.showModal();
        (settings ? (settingsFocus || $('settings-close'))
          : (name || rulesInput || budgetInput || (options.kind === 'picture' && dlg.querySelector('.agent-icon-slot-row button')) || (lookRadios && lookRadios.find(function (x) { return x.checked; })) || voiceBox || coordBoxes[Object.keys(coordBoxes)[0]] || personPick || handoffPick || (options.danger ? cancel : action))).focus();
      });
    });
    dialogQueue = next.then(function () {}, function () {});
    return next;
  }

  function confirmDialog(title, body, action, danger) {
    return openDialog({ title: title, body: body, action: action, danger: danger });
  }

  // Remove's one confirmation (#1181): an agent that is not connected leaves every room it is in (§49.14),
  // by the Inspector's button and by a typed /remove alike, so the dialog says so
  function confirmRemove(name, room, m) {
    if (m && notConnected(m)) {
      return confirmDialog('Remove ' + name + '?',
        'It is not connected. It leaves every room it is in and its claims are released. It can join again.',
        'Remove', true);
    }
    return confirmDialog('Remove ' + name + ' from ' + room + '?',
      'It leaves this room and its claims here are released. It can join again.', 'Remove', true);
  }

  // removeAttribute where the DOM has it (the harness's fake DOM does not)
  function unsetAttr(e, k) {
    if (typeof e.removeAttribute === 'function') e.removeAttribute(k);
    else e.setAttribute(k, '');
  }

  function pad2(n) { return (n < 10 ? '0' : '') + n; }

  // `bench@laptop` for a member or sender on a device, the plain name on this machine
  function label(name, host) { return host ? name + '@' + host : name; }

  function hhmm(ts) {
    const d = new Date(ts * 1000);
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }

  function dayKey(ts) {
    const d = new Date(ts * 1000);
    return d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate();
  }

  function dayLabel(ts) {
    const now = Date.now() / 1000;
    if (dayKey(ts) === dayKey(now)) return 'Today';
    if (dayKey(ts) === dayKey(now - 86400)) return 'Yesterday';
    return new Date(ts * 1000).toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
  }

  // "Today, 14:02" / "Yesterday, 09:10" / "Mon, Sep 28, 14:02"
  function dayTime(ts) { return dayLabel(ts) + ', ' + hhmm(ts); }

  // "14:02" for today, else with the date: a session last heard from three weeks ago must not read "14:02"
  function seenAt(ts) { return dayKey(ts) === dayKey(Date.now() / 1000) ? hhmm(ts) : dayTime(ts); }

  function timeEl(ts, cls) {
    const t = el('time', cls, hhmm(ts));
    const d = new Date(ts * 1000);
    t.dateTime = d.toISOString();
    t.title = d.toLocaleString();
    return t;
  }

  function has(v) { return v !== null && v !== undefined; }

  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }

  // A fixed-width local stamp, "2026-09-28 13:40" (Composer.dc's Closed rooms card).
  function stamp(ts) {
    const d = new Date(ts * 1000);
    const p2 = function (n) { return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + p2(d.getMonth() + 1) + '-' + p2(d.getDate()) + ' ' + p2(d.getHours()) + ':' + p2(d.getMinutes());
  }

  // The avatar a member or message shows (#1072): the slot the broker names for a cloud agent whose connector
  // sign-in was Claude's or ChatGPT's (#1256), else its harness. Only the picture: every other use of the harness is unchanged.
  // Nothing an agent sends picks it, so the client name it reports (``shown_as``) is not read here (#1083).
  function avatarOf(o) {
    if (o && o.avatar && Object.hasOwn(HARNESS, o.avatar)) return o.avatar;
    return o && o.harness;
  }
  function harnessOf(h) { return HARNESS[h] || HARNESS.unknown; }

  // An agent's look (#1281, §29.12): the colour and letters an admin gave it, or the picture, which is shown instead
  // of them, in every room it is in. A colour becomes a class only if it is one of these, letters only if they are one
  // or two of A-Z and 0-9, and a picture only if its id is 32 hex digits: else the tile is drawn as ever.
  const LOOK_COLORS = ['blue', 'teal', 'green', 'olive', 'orange', 'red', 'pink', 'violet'];
  const LOOK_LETTERS = /^[A-Z0-9]{1,2}$/;
  const PICTURE_ID = /^[0-9a-f]{32}$/;
  function lookOf(o) {
    const l = o && o.look;
    if (l && typeof l.picture === 'string' && PICTURE_ID.test(l.picture)) return l;
    return l && LOOK_COLORS.indexOf(l.color) >= 0 && typeof l.letters === 'string' && LOOK_LETTERS.test(l.letters) ? l : null;
  }
  function lookKey(o) { const l = lookOf(o); return l ? l.picture || l.color + ':' + l.letters : ''; }
  // The letters the dialog opens with: the first of the name's first and last part (dispatch-linux: DL, claude-1:
  // C1), or the first two of a one-part name (codex: CO).
  function lettersFor(name) {
    const parts = String(name || '').split(/[^A-Za-z0-9]+/).filter(Boolean);
    if (!parts.length) return '';
    const got = parts.length > 1 ? parts[0].charAt(0) + parts[parts.length - 1].charAt(0) : parts[0].slice(0, 2);
    return got.toUpperCase();
  }
  // a member's label (#1083): a cloud connection whose client name is Claude Code's shows as Claude Code. The text
  // only: its tile is still avatarOf's, and its tier stays cloud, pull only
  function labelOf(m) { return harnessOf(m && m.shown_as === 'claude' ? 'claude' : m && m.harness)[1]; }

  function mq(q) {
    try { return typeof window.matchMedia === 'function' && window.matchMedia(q).matches; } catch (e) { return false; }
  }
  function narrow() { return mq('(max-width: 1100px)'); }  // the pane is an overlay (drawer or sheet)
  function phone() { return mq('(max-width: 760px)'); }    // rooms drawer, bottom sheet

  // A copy the browser refused (no permission, an unfocused page, plain http on a LAN address,
  // no navigator.clipboard): the button says so, and the text is selected so it can be copied by
  // hand (#224). Before, nothing changed, and the person pasted whatever was on the clipboard.
  const COPY_FAILED = 'Couldn’t copy: the text is selected, copy it by hand';

  function copyFailed(button, source, label) {
    button.setAttribute('aria-label', COPY_FAILED);
    button.title = COPY_FAILED;
    button.classList.add('copy-failed');
    if (label) label.textContent = 'Couldn’t copy';
    else button.replaceChildren(icon('warn'));
    if (!source || typeof window.getSelection !== 'function' || typeof document.createRange !== 'function') return;
    const sel = window.getSelection();
    if (!sel) return;
    const range = document.createRange();
    range.selectNodeContents(source);
    sel.removeAllRanges();
    sel.addRange(range);
  }

  function clipboardWrite(text) {
    if (typeof navigator === 'undefined' || !navigator.clipboard || !navigator.clipboard.writeText) {
      return Promise.reject(new Error('no clipboard'));
    }
    return navigator.clipboard.writeText(text);
  }

  // The first line of a message, markup stripped (md.js), for reply lines, the queue and the timeline.
  function firstLine(text, max) {
    const md = window.SBMarkdown;
    if (md && typeof md.firstLine === 'function') {
      try { return md.firstLine(String(text || ''), max); } catch (e) { /* fall through */ }
    }
    const line = String(text || '').split('\n').find(function (l) { return l.trim(); }) || '';
    return line.length > max ? line.slice(0, max - 1) + '…' : line;
  }

  // ---------------------------------------------------------------- icons
  // A fixed table of 16x16 stroke icons (paths from the approved mockups). Stroke and fill
  // come from CSS (`.ic`). Built with the SVG namespace only; without createElementNS (the
  // node harness) an icon is an empty span.ic.ic-<name>. An icon never has text content.
  function rr(x, y, w, h, r) {  // a rounded rectangle as path data
    const iw = w - 2 * r;
    const ih = h - 2 * r;
    const a = 'a' + r + ' ' + r + ' 0 0 1 ';
    return 'M' + (x + r) + ' ' + y + 'h' + iw + a + r + ' ' + r + 'v' + ih + a + (-r) + ' ' + r +
      'h' + (-iw) + a + (-r) + ' ' + (-r) + 'v' + (-ih) + a + r + ' ' + (-r) + 'z';
  }
  function circ(cx, cy, r) {
    return 'M' + (cx - r) + ' ' + cy + 'a' + r + ' ' + r + ' 0 1 0 ' + 2 * r + ' 0a' + r + ' ' + r + ' 0 1 0 ' + (-2 * r) + ' 0';
  }
  const ICONS = {
    hash: 'M6 2.5 4.8 13.5M11.2 2.5 10 13.5M2.8 6h11M2.2 10h11',
    // a chat bubble with a prompt chevron: Claude Code's avatar, switchboard's own drawing, not
    // Anthropic's mark, which its terms don't let a third party use as an avatar (#62)
    bubble: 'M3 3.5h10a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H7.5L4.6 13.6V11.5H3a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1zM6.2 6l1.8 1.5L6.2 9',
    // angle brackets around a slash: OpenCode's avatar, switchboard's own generic "code" drawing,
    // not any company's mark (#518)
    code: 'M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5M9 3.5 7 12.5',
    // sound-wave bars (a call's audio): the avatar of a call that doesn't say its platform (#623, §29.9). Zoom, Meet and
    // Teams show their own logo, a file under static/calls/ that style.css puts on the tile, so there is no drawing here
    // for them. The name is always written beside the tile, and an admin can upload another image (§29.11).
    call: 'M3 6.2v3.6M6 4.2v7.6M10 4.2v7.6M13 6.2v3.6',
    plus: 'M8 3v10M3 8h10',
    // the Home page (#626): a house; and a board's three columns, for a review-board card
    home: 'M2.5 7.5 8 3l5.5 4.5M4 6.7V13h8V6.7M6.7 13V9.5h2.6V13',
    usage: 'M3 13V8M8 13V3M13 13V6M2 13.5h12',  // three bars: Usage (#818)
    board: rr(2, 2.5, 12, 11, 1.5) + 'M6 2.5v11M10 2.5v11',
    archive: 'M2 3.5h12v3H2zM3 6.5v6h10v-6M6.5 9h3',
    server: rr(2.5, 3, 11, 4.5, 1.2) + rr(2.5, 8.5, 11, 4.5, 1.2) + 'M5 5.25h.01M5 10.75h.01',
    laptop: rr(3, 3.5, 10, 7, 1.2) + 'M1.5 12.5h13',
    'chev-left': 'M10 3 5 8l5 5',
    'chev-right': 'm6 3.5 4.5 4.5L6 12.5',
    'chev-down': 'm4 6 4 4 4-4',
    pause: 'M5.5 3.5v9M10.5 3.5v9',
    play: 'M5 3.5v9l7-4.5-7-4.5Z',
    sidebar: rr(2, 3, 12, 10, 2) + 'M10 3v10',
    // a thumbtack, for a pinned message (#292)
    pin: 'M5.5 2.5h5M6.3 2.5l-.4 4L4 8.3v.7h8v-.7l-1.9-1.8-.4-4M8 9v4.5',
    people: circ(6, 5, 2.5) + 'M1.5 13.5c.4-2.4 2.3-3.8 4.5-3.8s4.1 1.4 4.5 3.8M10.5 2.7a2.5 2.5 0 0 1 0 4.6M12 9.9c1.4.5 2.3 1.7 2.5 3.6',
    at: circ(8, 8, 2.5) + 'M10.5 8v1a2 2 0 0 0 4 0V8a6.5 6.5 0 1 0-2.6 5.2',
    slash: rr(2, 2, 12, 12, 3) + 'M9.8 5 6.2 11',
    'arrow-up': 'M8 13V3M3.5 7.5 8 3l4.5 4.5',
    logout: 'M6 3H3.5v10H6M9.5 5 12.5 8l-3 3M12.5 8H6',
    copy: rr(5.5, 5.5, 8, 8, 1.5) + 'M10.5 3.5V3a1 1 0 0 0-1-1h-6a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h.5',
    check: 'm3.5 8.5 3 3 6-7',
    reply: 'M13.5 12.5V8.5a3 3 0 0 0-3-3H5.5M8 3 5.5 5.5 8 8',
    door: 'M3.5 14V2.5h8V14M1.5 14h13M9 8.5h.01',
    info: circ(8, 8, 6) + 'M8 7.3V11M8 5h.01',
    warn: 'M8 2.3 14.6 13.6H1.4L8 2.3ZM8 6.6v3.2M8 11.8h.01',
    // a bell, for Wake now (#137): the body, the rim and the clapper
    bell: 'M4.5 11V7a3.5 3.5 0 0 1 7 0v4l1.5 1.5h-10L4.5 11ZM6.5 13.5a1.5 1.5 0 0 0 3 0',
    hourglass: 'M4.5 2.5h7M4.5 13.5h7M5.5 2.5c0 3 5 3 5 5.5s-5 2.5-5 5.5M10.5 2.5c0 3-5 3-5 5.5s5 2.5 5 5.5',
    history: 'M2.5 8a5.5 5.5 0 1 0 1.7-4M2.5 2.5V5.5h3M8 5.5V8l2 1.5',
    remove: circ(6.5, 5, 2.5) + 'M1.5 13.5c.4-2.4 2.3-3.8 5-3.8 1.2 0 2.2.3 3 .8M11 10l3.5 3.5M14.5 10 11 13.5',
    close: 'M4 4l8 8M12 4l-8 8',
    terminal: 'M3 4.5 6.5 8 3 11.5M8.5 11.5H13',
    browser: rr(2, 3, 12, 10, 1.5) + 'M2 6.2h12',   // "web only": needs this signed-in browser
    key: circ(5.5, 8, 3) + 'M8.5 8h5.5M12 8v2.5M14 8v1.5',
    lock: rr(3.5, 7, 9, 6.5, 1.5) + 'M5.5 7V5a2.5 2.5 0 0 1 5 0v2',  // a private room (§44)
    // a viewfinder, for Focus mode (#99): four corner brackets and a center dot
    focus: 'M2.5 5V2.5H5M11 2.5h2.5V5M13.5 11v2.5H11M5 13.5H2.5V11' + circ(8, 8, 1.3),
    // Settings' groups (#232): a person (Profile) and a circle split in half (Appearance)
    person: circ(8, 5.6, 2.6) + 'M2.3 13.5c.6-3.3 2.8-5.1 5.7-5.1s5.1 1.8 5.7 5.1',
    contrast: circ(8, 8, 5.5) + 'M8 2.5v11',
    // Settings' Files group: a paperclip
    clip: 'M10.2 4.2v6.2a2.2 2.2 0 0 1-4.4 0V4.4a1.2 1.2 0 0 1 2.4 0v5.6',
  };

  function icon(name) {
    if (typeof document.createElementNS !== 'function') return el('span', 'ic ic-' + name);
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('class', 'ic ic-' + name);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    p.setAttribute('d', ICONS[name] || '');
    svg.append(p);
    return svg;
  }

  // The forges' own marks, for the review board's link to a pull request or merge request
  // (#247): filled 24x24 paths from Simple Icons (CC0 1.0), built like icon() above.
  const MARKS = {
    github: 'M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12',
    gitlab: 'm23.6004 9.5927-.0337-.0862L20.3.9814a.851.851 0 0 0-.3362-.405.8748.8748 0 0 0-.9997.0539.8748.8748 0 0 0-.29.4399l-2.2055 6.748H7.5375l-2.2057-6.748a.8573.8573 0 0 0-.29-.4412.8748.8748 0 0 0-.9997-.0537.8585.8585 0 0 0-.3362.4049L.4332 9.5015l-.0325.0862a6.0657 6.0657 0 0 0 2.0119 7.0105l.0113.0087.03.0213 4.976 3.7264 2.462 1.8633 1.4995 1.1321a1.0085 1.0085 0 0 0 1.2197 0l1.4995-1.1321 2.4619-1.8633 5.006-3.7489.0125-.01a6.0682 6.0682 0 0 0 2.0094-7.003z',
  };
  const FORGE_NAME = { github: 'GitHub', gitlab: 'GitLab' };

  function mark(name) {
    if (typeof document.createElementNS !== 'function') return el('span', 'mark mark-' + name);
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('class', 'mark mark-' + name);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    p.setAttribute('d', MARKS[name] || '');
    svg.append(p);
    return svg;
  }

  // ------------------------------------------------------------------ api
  async function api(method, path, body, file) {
    const opts = { method: method, credentials: 'same-origin', cache: 'no-store', headers: {} };
    if (method !== 'GET') {
      opts.headers['X-Switchboard'] = '1';
      if (file) {  // a chosen file goes as the whole body, with the type the browser named it
        opts.headers['Content-Type'] = file.type || 'application/octet-stream';
        // the download name. A header value is Latin-1; anything else is named by the server.
        if (file.name) opts.headers['X-Switchboard-Filename'] = encodeURIComponent(file.name);
        opts.body = file;
      } else {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(body || {});
      }
    }
    const r = await fetch(path, opts);
    let data;
    try { data = await r.json(); } catch (e) { data = null; }
    if (r.status === 401) {
      location.replace('/');
      throw new Error('signed out');
    }
    if (!r.ok) {
      const err = new Error((data && data.message) || r.statusText || ('HTTP ' + r.status));
      err.status = r.status;  // the Inspector tells a departed member (404) from a hiccup
      err.code = data && data.error;  // 'reauth': a passkey check first (withFreshCheck)
      throw err;
    }
    return data;
  }

  function room(name) {
    let r = state.rooms.get(name);
    if (!r) {
      r = { name: name, slug: name.replace(/^#/, ''), lastId: 0, msgs: [], members: [], settings: {}, rules: '',
        pins: [], unread: 0, quiet: false };
      state.rooms.set(name, r);
    }
    return r;
  }

  function activeRoom() { return state.active ? state.rooms.get(state.active) || null : null; }

  // A public room's members are who is pinged there (§63, #843): the rooms someone is in fill the sidebar,
  // and the others wait under Other rooms, to read and join. A broker that says nothing (an older one) makes
  // every room theirs, and so does one with a single person, whose list says member for every room.
  function isMember(r) { return !!r && r.member !== false; }

  // Leave is for a member of a public room on a switchboard with people (§63): with one person every room
  // is theirs, and a private room's own Leave is in Members, as before (§44).
  function canLeave(r) { return isMember(r) && !r.private && state.everyone.length > 1; }

  // Make private… is an admin's, on an open public room of a switchboard with people (§44.1, #1185): the
  // server sends `admin` only to an admin of a hosted broker, and refuses everyone else again
  function canMakePrivate(r) { return !!r && !r.private && !!state.me && state.me.admin === true; }
  function roomMenuHasItems(r) { return canLeave(r) || canMakePrivate(r); }

  function memberOf(r, name, host) {
    if (!r) return null;
    return r.members.find(function (m) { return m.name === name && (m.host || '') === (host || ''); }) || null;
  }

  function nearBottom(log) {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  }

  // The log shrinks when a band appears above it (approvals off, paused, test mode) or the
  // composer grows; the browser keeps scrollTop, so the newest rows would slide out of view.
  // Remember whether the reader was at the end (updated on every scroll) and, when the log's
  // box changes size, pin it back to the end. Feature-checked: the node harness has no
  // ResizeObserver, and the page works without it (it just no longer re-pins).
  function keepLogPinned() {
    const log = $('log');
    if (typeof ResizeObserver !== 'function' || !log.addEventListener) return;
    let pinned = true;
    log.addEventListener('scroll', function () { pinned = nearBottom(log); }, { passive: true });
    new ResizeObserver(function () {
      if (pinned) log.scrollTop = log.scrollHeight;
    }).observe(log);
  }

  // A picture takes its size only once it is drawn. The newest message stays in view, and so does what the
  // person is reading: a browser that doesn't hold it itself (Safari) is moved by what was added above it.
  function pictureDrawn(change, box) {
    const log = $('log');
    const stick = nearBottom(log);
    const above = log.contains(box) && box.getBoundingClientRect().top < log.getBoundingClientRect().top;
    const had = log.scrollHeight;
    change();
    if (stick) log.scrollTop = log.scrollHeight;
    else if (above && !CSS.supports('overflow-anchor', 'auto')) log.scrollTop += log.scrollHeight - had;
  }

  // ---------------------------------------------------- shared small parts
  // An agent's tile, from a member, a message, a pin, a Home or Usage row or a search hit: its look where it has
  // one (#1281), and `data-tile` to find it again when a live change brings another.
  function agentAvatar(o, kind, name, extra) {
    const a = avatar(avatarOf(o), kind, name, extra, kind === 'agent' ? lookOf(o) : null);
    if (kind === 'agent') a.dataset.tile = tileKey(name, o && o.host, o && o.harness, avatarOf(o));
    return a;
  }

  function tileKey(name, host, harness, slot) { return JSON.stringify([name || '', host || '', harness || '', slot || '']); }

  function avatar(harness, kind, name, extra, look) {
    let a;
    if (kind === 'human') a = el('span', 'avatar human', (name || '?').charAt(0).toUpperCase());
    else if (kind === 'system') a = el('span', 'avatar sys', '⚙');
    else if (look) {
      // a picture is the broker's stylesheet's to draw (.avatar.p-<id>): nothing under it, so no letters flash
      a = el('span', look.picture ? 'avatar pic p-' + look.picture : 'avatar look c-' + look.color);
      if (!look.picture) a.append(el('span', 'look-letters', look.letters));
      // its harness's own tile in a corner, so nobody mistakes which tool it is; 16 px has no room for one
      if (!(extra && extra.split(' ').includes('mini'))) a.append(avatar(harness, 'agent', name, 'look-badge'));
    } else {
      const [mono, , glyph, word] = harnessOf(harness);
      a = el('span', 'avatar h-' + (HARNESS[harness] ? harness : 'unknown'), glyph ? '' : mono);
      if (glyph) a.append(icon(glyph));
      // the name, in plain text, where the avatar is big enough to read it (the Inspector's)
      if (word && extra && extra.split(' ').includes('lg')) {
        a.classList.add('named');
        a.append(el('span', 'av-word', word));
      }
    }
    if (extra) for (const c of extra.split(' ')) if (c) a.classList.add(c);
    a.setAttribute('aria-hidden', 'true');
    return a;
  }

  // The @ popover's @here/@everyone/@humans rows (issues #111, #138): not an agent, so the
  // people icon instead of a harness glyph, on the same .avatar.sys tile a system message uses.
  function broadcastAvatar() {
    const a = el('span', 'avatar sys');
    a.append(icon('people'));
    a.setAttribute('aria-hidden', 'true');
    return a;
  }

  // A call's avatar (#623): its platform's logo, or the sound-wave drawing for a call that doesn't say its platform, on
  // the avatar tile. The class is the platform's name (h-zoom), so style.css's built-in logo and an admin's upload for
  // it (§29.11) are both rules on that class, as an agent's are, and nothing in a message or a URL chooses an image.
  // A logo is the tile's background, so a known platform has no glyph inside. `extra` adds classes (lg, bar).
  function callAvatar(platform, extra, live) {
    const known = meetingLabel(platform) !== undefined;
    const a = el('span', 'avatar call h-' + (known ? platform : 'call'));
    if (!known) a.append(icon('call'));
    if (extra) for (const c of extra.split(' ')) if (c) a.classList.add(c);
    // the corner dot of a call that is a row or a heading: solid while it is live, dashed while it is joining
    if (live !== undefined) {
      const d = el('span', 'dot ' + (live ? 's-idle' : 's-starting'));
      d.title = live ? 'Live: transcribing' : 'Joining the call';
      a.append(d);
    }
    a.setAttribute('aria-hidden', 'true');
    return a;
  }

  // A person in the @ popover (#418): the round avatar the log gives them, with the green dot of
  // a page open now or the hollow one of nobody there (the same two as the You row's).
  function personAvatar(name, online) {
    const a = avatar(null, 'human', name);
    const d = el('span', 'dot ' + (online ? 's-human' : 's-offline'));
    d.title = online ? 'Online' : 'Offline';
    a.append(d);
    return a;
  }

  // Not connected (#814, §49.14): no wait open and quiet for too long; the broker says since when it was last heard
  function notConnected(m) { return Number.isFinite(m.not_connected_since); }

  function statusKey(m) { return notConnected(m) ? 'notconnected' : m.parked ? 'parked' : m.status; }

  function statusWord(m) {
    if (notConnected(m)) return 'Not connected';
    return m.parked ? 'Parked' : (STATUS_WORD[m.status] || m.status || '');
  }

  function withDot(av, m) {
    const d = el('span', 'dot s-' + statusKey(m));
    d.title = statusWord(m);
    av.append(d);
    return av;
  }

  // Who decides whether a cloud agent asks (#1086, §49.16): switchboard can't learn it, so the mode stays
  // unknown and this is text only. A routine's runs are in auto mode; any other cloud agent's own settings decide.
  function cloudWhoDecides(m) {
    if (m.tier !== 'cloud') return null;
    return m.routine
      ? 'Its runs are in auto mode: a classifier, not a person, approves each action.'
      : 'Its own settings decide whether it asks you: Claude\'s connector settings, or its Claude Code session\'s mode. switchboard can\'t see them.';
  }

  function approvalsFlag(m, interactive) {
    let f;
    let explanation;
    if (m.approval_mode === 'bypass') {
      f = el('span', 'flag-approvals');
      explanation = 'Approvals off: this agent can run commands and edit files without asking.';
      f.append(icon('warn'));
    } else if (m.approval_mode === 'unknown') {
      f = el('span', 'flag-unknown', '?');
      explanation = 'Approval mode unknown: ' + (cloudWhoDecides(m)
        || 'this agent may run commands and edit files without asking.');
    } else {
      return null;
    }
    f.setAttribute('aria-label', explanation);
    if (interactive) {
      f.classList.add('approval-flag');
      f.setAttribute('role', 'button');
      f.setAttribute('tabindex', '0');
      f.dataset.focus = 'approval:' + m.name;
      f.dataset.tooltip = explanation;
      f.addEventListener('click', function (ev) {
        ev.stopPropagation();
        const open = f.classList.toggle('tip-open');
        if (open) f.focus();
        else f.blur();
      });
      f.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); f.click(); }
        if (ev.key === 'Escape') { f.classList.remove('tip-open'); f.blur(); ev.stopPropagation(); }
      });
    } else {
      f.setAttribute('role', 'img');
      f.title = explanation;
    }
    return f;
  }

  // How switchboard wakes an agent of each delivery tier, in a line (#211): the badge says it
  // on hover, the Inspector under the badge, instead of a paragraph under the Members list
  const TIER_HOW = {
    'claude:https': 'Claude Code over HTTPS: its Stop hook waits for messages and wakes it when it is idle',
    'codex:https': 'Codex over HTTPS: its Stop hook waits for messages and starts its next turn when it is idle',
    'opencode:https': 'OpenCode over HTTPS: its plugin waits while idle and queues the broker’s wake as a new turn',
    'cursor:https': 'Cursor over HTTPS: its Stop hook waits up to an hour for messages (10 minutes with an older plugin copy) and hands it the next one. After that, type in Cursor to start listening again.',
    'antigravity:https': 'Antigravity over HTTPS: its Stop hook waits up to an hour for messages and wakes it, at most 10 times before you next type. After that, type in Antigravity to start listening again.',
    'grok:https': 'Grok Build over HTTPS: its Stop hook waits up to an hour for messages and wakes it, at most 7 times before you next type. After that, type in Grok to start listening again.',
    'devin:https': 'Devin hears idle mentions only while wait() is open. Stop reminders are capped; when they run out, type in Devin to restart listening.',
    'mcp-only': 'switchboard can’t wake it: it gets messages when it calls read() or wait()',
    cloud: 'A cloud agent: it reads and posts when its person asks it to, or when the Claude routine its person gave it is started.',
  };

  function tierHow(m) {
    if (m.tier === 'cloud' && m.routine) return routineHow(m.routine);
    return TIER_HOW[m.tier] || 'switchboard is still working out how to wake it';
  }

  // a cloud agent its Claude routine wakes (§49.17): what wakes it, and how the last fire went
  function routineHow(r) {
    const head = 'A cloud agent its Claude routine wakes: switchboard starts the routine when a message is addressed to it.';
    if (r.broken) return head + ' The wake has stopped: its person saves it again in Settings, Agents.';
    if (!r.at) return head + ' Not fired yet.';
    return head + ' Last fire ' + ago(r.at) + ': ' + (r.result || 'unknown') + '.';
  }

  // the tier and its note, as in /who (models.tier_label)
  function tierChip(m) {
    const note = m.tier === 'cloud' && m.routine ? (m.routine.broken ? 'routine wake stopped' : 'wakes through a routine')
      : m.tier_note;
    const t = (m.tier || 'no tier yet') + (note ? ' (' + note + ')' : '');
    const c = el('code', 'tier', t);
    c.title = 'How switchboard wakes it: ' + tierHow(m);
    return c;
  }

  // the host chip: "@laptop" in lists, "laptop" in the Inspector, "This machine" for an agent with
  // no device (one an earlier release left in a room)
  function hostChip(m, long) {
    if (!m.host) {
      const c = el('span', 'host-chip local');
      c.append(icon('laptop'), 'This machine');
      c.title = 'runs on this machine';
      return c;
    }
    const c = el('span', 'host-chip device');
    c.append(icon('server'), long ? m.host : '@' + m.host);
    c.title = 'runs on ' + m.host + ', a device with an agent token: its text may quote what that device saw';
    return c;
  }

  // Whose an agent is (#496, §29.10): m.owner, the display name the broker worked out from its
  // device's token, or null when it could not (then nothing is shown, never a guess). The Inspector
  // always names it; Members only on a switchboard with more than one person, where it tells
  // something: with one, every agent is that person's.
  function ownerLine(m, long) {
    if (!m.owner) return null;
    const p = long ? el('p', 'insp-owner') : el('span', 'm-owner');
    p.append('Owner: ', el('strong', null, m.owner));
    if (long && m.host) p.append(' · device ' + m.host);
    return p;
  }

  function showOwners() { return state.everyone.length > 1; }

  // ------------------------------------------------------------- log rows
  // An @mention of the viewer, from an agent or from another person (#418): m.mentions is what
  // the broker matched against the room's agents and people. Never the viewer's own message,
  // even one that names themself.
  function mentionsMe(m) {
    if (!state.me) return false;
    const me = state.me.human.toLowerCase();
    if (m.sender_kind === 'human' && String(m.from).toLowerCase() === me) return false;
    return (m.mentions || []).indexOf(me) >= 0;
  }

  // @humans (issue #138): the literal word in m.mentions, added by service.human_say and
  // agents.py's say() alike (the same way @everyone's literal word is, issue #111) means every
  // person in the room is addressed: this page is always a person's, so it's addressed to the
  // viewer, from an agent or from another person, but not when it's the viewer's own message.
  function addressesHumans(m) {
    if ((m.mentions || []).indexOf('humans') < 0) return false;
    return !(state.me && m.sender_kind === 'human' && m.from === state.me.human);
  }

  // Whether m is addressed to this person: an @mention (mentionsMe), @humans (addressesHumans),
  // or a reply to a message they sent. The one check behind the unread badges (#109) and,
  // later, focus mode (#99), so the room list and the message log agree on what needs this
  // person's attention.
  function addressedToMe(r, m) {
    if (mentionsMe(m) || addressesHumans(m)) return true;
    if (!state.me || !m.reply_to) return false;
    const parent = r.msgs.find(function (x) { return x.id === m.reply_to; });
    return !!parent && parent.sender_kind === 'human' && parent.from === state.me.human;
  }

  // Markdown for every sender (human messages too), via md.js; plain text if md.js is missing.
  function mdBody(text, mentions, files) {
    const box = el('div', 'msg-text md');
    const md = window.SBMarkdown;
    if (md && typeof md.render === 'function') {
      try {
        const lower = (mentions || []).map(function (x) { return String(x).toLowerCase(); });
        box.append(md.render(String(text || ''), {
          mentions: lower, localHost: location.hostname || '', files: Array.isArray(files) ? files : [],
        }));
        return box;
      } catch (e) { box.replaceChildren(); }
    }
    box.textContent = String(text || '');
    box.classList.add('md-plain');  // white-space: pre-wrap
    return box;
  }

  // An agent's upload finished: the card's path becomes a download, without rebuilding the log
  // (a rebuild would jump the scroll).
  function refreshMsgText(m) {
    const row = $('log').querySelector('[data-id="' + String(m.id) + '"]');
    const old = row && row.querySelector('.msg-text');
    if (!old) return;
    const log = $('log');
    const stick = nearBottom(log);
    const top = log.scrollTop;
    // a control in the text (a download link) that had the keyboard gets it back on its new node, found by
    // what it is (a link by its file id), not by its place: a file stored above it adds a link before it
    const spot = hasFocusIn(old) ? rowFocusSpot(log) : null;
    old.replaceWith(mdBody(m.text, m.mentions, m.files));
    if (spot) rowFocusBack(log, spot);
    if (stick) log.scrollTop = log.scrollHeight;
    else log.scrollTop = top;
  }

  // Is m a continuation of prev: same sender, host and kind, within 5 minutes, same day, no reply.
  function isCont(prev, m) {
    return !!(prev && prev.kind === 'chat' && m.kind === 'chat' && !m.reply_to &&
      prev.from === m.from && (prev.host || '') === (m.host || '') && prev.sender_kind === m.sender_kind &&
      m.ts - prev.ts >= 0 && m.ts - prev.ts < CONT_WINDOW_S && dayKey(prev.ts) === dayKey(m.ts));
  }

  function messageMeta(m, gutter) {
    const meta = el('span', 'msg-meta' + (gutter ? ' gutter' : ''));
    meta.append(timeEl(m.ts, 'ts'), el('span', 'msg-number', '#' + String(m.id)));
    return meta;
  }

  // ----------------------------------------------------------- pinned decisions (#292, §48)
  // A person pins a chat message: every agent that joins is shown it, and the room's header lists
  // it. The button is the same as typing /pin <id>, and goes through it, so the broker's rules
  // (a person's web session, at most five) are the only ones. The buttons and the strip follow the
  // broker's `pins` frames, never what a click expects.
  function isPinned(r, id) {
    return !!r && Array.isArray(r.pins) && r.pins.some(function (p) { return p.id === id; });
  }

  // aria-pressed says which; the label stays one thing, so a screen reader doesn't hear both
  function setPinState(b, on, id) {
    b.setAttribute('aria-pressed', String(on));
    b.title = on ? 'Pinned: click to unpin' : 'Pin: agents that join are shown it first';
    b.dataset.pin = String(id);
  }

  // a chat row's pin button (the last thing in the row, out of the grid: style.css) and its mark
  function withPin(line, r, m) {
    line.classList.toggle('is-pinned', isPinned(r, m.id));
    line.append(pinButton(r, m.id));
    return line;
  }

  function pinButton(r, id) {
    const b = btn('msg-pin');
    b.setAttribute('aria-label', 'Pin message ' + id);
    b.append(icon('pin'));
    setPinState(b, isPinned(r, id), id);
    b.addEventListener('click', function () {
      setPinned(r, id, b.getAttribute('aria-pressed') !== 'true');
    });
    return b;
  }

  async function setPinned(r, id, on) {
    try {
      await api('POST', '/api/rooms/' + encodeURIComponent(r.slug) + '/command', { text: (on ? '/pin ' : '/unpin ') + id });
    } catch (e) {
      renderLocal(String(e.message || e), true);  // a sixth pin says to unpin one first
    }
  }

  // the rows on screen, after the room's pins changed: in place, so focus stays where it is
  function markPinned(r) {
    for (const row of $('log').children) {
      if (!row.classList || !row.classList.contains('k-chat')) continue;
      const id = Number(row.dataset.id);
      row.classList.toggle('is-pinned', isPinned(r, id));
      for (const b of row.children) {
        if (b.classList && b.classList.contains('msg-pin')) setPinState(b, isPinned(r, id), id);
      }
    }
  }

  // the room's pins in the header: a count and the newest pin on one line, opened to a list of
  // each with a link to its message and Unpin. A pin's text is the sender's: textContent only.
  function renderPins() {
    const r = activeRoom();
    const box = $('pins');
    const pins = r && Array.isArray(r.pins) ? r.pins : [];
    const focused = focusKey(box);
    box.classList.toggle('hidden', pins.length === 0);
    const list = $('pins-list');
    list.replaceChildren();
    if (!pins.length) {
      if (focused) tryFocus($('input'));
      return;
    }
    const open = !!state.pinsOpen;
    const toggle = $('pins-toggle');
    toggle.setAttribute('aria-expanded', String(open));
    $('pins-count').textContent = 'Pinned (' + pins.length + ')';
    const newest = pins[pins.length - 1];
    $('pins-peek').textContent = senderShown(newest) + ': ' + firstLine(newest.text, 100);
    list.classList.toggle('hidden', !open);
    for (const p of pins) {
      const li = el('li', 'pin-row');
      li.dataset.id = String(p.id);
      const who = senderShown(p);  // a person by their real name (#563)
      const link = btn('pin-link');
      link.dataset.focus = 'pin-link:' + p.id;
      const snippet = firstLine(p.text, 160);
      link.append(agentAvatar(p, p.sender_kind, p.from, 'mini'), el('span', 'pin-from', who), el('span', 'pin-text', snippet));
      link.setAttribute('aria-label', 'Go to message ' + p.id + ' from ' + who + ': ' + snippet);
      link.title = p.text + (p.cut ? '…' : '') + '\n#' + p.id + ' · pinned by ' + p.pinned_by;
      link.addEventListener('click', function () { jumpToPin(r, p.id); });
      const un = btn('btn btn-ghost-sm pin-unpin', 'Unpin');
      un.dataset.focus = 'pin-unpin:' + p.id;
      un.setAttribute('aria-label', 'Unpin message ' + p.id);
      un.addEventListener('click', function () { setPinned(r, p.id, false); });
      li.append(link, un);
      list.append(li);
    }
    // an Unpin that took its row with it hands the focus to the strip's own button
    if (focused && !refocus(box, focused) && !refocus(box, 'pins-toggle')) tryFocus(toggle);
  }

  // A claim note is peer text. A bare http(s) URL goes through md.js (safeUrl, then the one
  // link assignment). The page's own host is refused there, the same as in a message.
  function noteNodes(text) {
    const md = window.SBMarkdown;
    const host = typeof location === 'object' && location ? location.hostname : '';
    if (md && md.linkifyNote) return md.linkifyNote(text, host);
    return document.createTextNode(String(text || ''));
  }

  // Active claims in the open room, soonest to expire first is not required: key order, the
  // store's. An entry past its deadline is left out, the same check Members uses.
  function claimItems(r) {
    const out = [];
    for (const m of (r && r.members) || []) {
      for (const c of m.claims || []) {
        if (!Number.isFinite(claimDeadline(c)) || claimDeadline(c) <= performance.now()) continue;
        out.push({
          key: c.key, note: c.note || '', expires_at: c.expires_at,
          holder: label(m.name, m.host),
        });
      }
    }
    out.sort(function (a, b) { return a.key < b.key ? -1 : a.key > b.key ? 1 : 0; });
    return out;
  }

  // The room's claims under the pins (#545). Hidden when empty. The toggle keeps the keyboard
  // focus when the list opens or a row goes away; the last claim sends it to the composer.
  function renderClaimBoard() {
    const box = $('claim-board');
    if (!box) return;
    const r = activeRoom();
    const items = claimItems(r);
    const focused = focusKey(box);
    box.classList.toggle('hidden', items.length === 0);
    const list = $('claim-board-list');
    list.replaceChildren();
    if (!items.length) {
      if (focused) tryFocus($('input'));
      return;
    }
    const open = !!state.claimsOpen;
    const toggle = $('claim-board-toggle');
    toggle.setAttribute('aria-expanded', String(open));
    $('claim-board-count').textContent = 'Board (' + items.length + ')';
    const first = items[0];
    $('claim-board-peek').textContent = first.holder + ': ' + first.key;
    list.classList.toggle('hidden', !open);
    for (const c of items) {
      const li = el('li', 'claim-board-row');
      li.dataset.key = c.key;
      const until = new Date(c.expires_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
      li.append(el('span', 'claim-board-key', c.key), el('span', 'claim-board-holder', c.holder));
      if (c.note) {
        const note = el('span', 'claim-board-note');
        note.append(noteNodes(c.note));
        li.append(note);
      }
      li.append(el('span', 'claim-board-exp', 'Expires ' + until));
      list.append(li);
    }
    if (focused && !refocus(box, focused) && !refocus(box, 'claim-board-toggle')) tryFocus(toggle);
  }

  function jumpToPin(r, id) {
    if ($('log').querySelector('[data-id="' + String(id) + '"]')) jumpTo(id);
    else renderLocal('Message #' + id + ' is older than the history this page has loaded.');
  }

  function inspectedLabel() {
    const ins = state.inspect;
    if (!ins || ins.call || ins.room !== state.active) return null;
    const m = memberOf(activeRoom(), ins.name, ins.host);
    return m ? label(m.name, m.host) : null;
  }

  function replyLine(r, m) {
    const parent = r.msgs.find(function (x) { return x.id === m.reply_to; });
    if (!parent) return null;  // not loaded: the reply line is omitted
    const b = btn('reply-to');
    b.title = 'Jump to the message it replies to';
    const g = el('span', 'reply-gutter');
    g.append(icon('reply'));
    b.append(g, agentAvatar(parent, parent.sender_kind, parent.from, 'mini'),
      el('span', 'reply-nick', senderShown(parent)),
      el('span', 'reply-snippet', firstLine(parent.text, 80)));
    b.addEventListener('click', function () { jumpTo(parent.id); });
    return b;
  }

  // click-driven only: scroll to a loaded row and flash it
  function jumpTo(id) {
    const log = $('log');
    if (typeof log.querySelector !== 'function') return;
    const row = log.querySelector('[data-id="' + String(Number(id)) + '"]');
    if (!row) return;
    if (typeof row.scrollIntoView === 'function') row.scrollIntoView({ block: 'center' });
    row.classList.add('flash');
    setTimeout(function () { row.classList.remove('flash'); }, 1200);
  }

  function askToFixDiagram(r, m, line) {
    if (m.sender_kind !== 'agent') return;
    line.addEventListener('diagramerror', function (ev) {
      const note = ev.target.querySelector('.md-diagram-error');
      const diagnostic = String((ev.detail && ev.detail.diagnostic) || '');
      if (!note || !diagnostic || !memberOf(r, m.from, m.host)) return;
      const ask = btn('md-copy md-ask-fix', 'Ask ' + m.from + ' to fix it');
      ask.addEventListener('click', async function () {
        if (!memberOf(r, m.from, m.host)) { ask.remove(); return; }
        ask.disabled = true;
        const text = '@' + m.from + ' Please fix this Mermaid diagram. Mermaid said: ' + diagnostic;
        if (await submitText(text, { reply_to: m.id })) ask.textContent = 'Asked ' + m.from + ' to fix it';
        else ask.disabled = false;
      });
      note.append(ask);
    });
  }

  // a person's first and last name by their name in the rooms, from /api/me and the people
  // frame (§39.6, #563), or null. An empty string is no name.
  function fullNameOf(name) {
    const map = (state.me && state.me.full_names) || {};
    const full = Object.prototype.hasOwnProperty.call(map, name) ? map[name] : null;
    return full || null;
  }

  // How a person is shown (#563): the real name, with the username on hover. No real name
  // means the username, and no hover. Agents never come through here.
  function personShown(name) {
    const full = fullNameOf(name);
    return full ? { text: full, title: '@' + name } : { text: name, title: '' };
  }

  // A message's sender as a line names it (#563): a person by their real name, an agent (or
  // anyone on another machine) by name@host, as before.
  function senderShown(m) {
    return m.sender_kind === 'human' && !m.host ? personShown(m.from).text : label(m.from, m.host);
  }

  // The real name, then the username smaller (m-full). data-name and every other hook stay
  // on the username, on the caller.
  function appendShownPerson(parent, name) {
    const shown = personShown(name);
    parent.append(el('span', 'm-name', shown.text));
    if (shown.title) parent.append(el('span', 'm-full', shown.title));
  }

  // Copy full_names off a people frame (#563). Strings only, and a missing map leaves what
  // the page already has: an older frame must not wipe the names. True when the map changed.
  function takeFullNames(raw) {
    if (!state.me || !raw || typeof raw !== 'object' || Array.isArray(raw)) return false;
    const next = {};
    for (const k of Object.keys(raw)) {
      const v = raw[k];
      if (typeof v === 'string' && v) next[k] = v;
    }
    const prev = state.me.full_names || {};
    const nextKeys = Object.keys(next);
    let changed = Object.keys(prev).length !== nextKeys.length;
    if (!changed) {
      for (const k of nextKeys) {
        if (prev[k] !== next[k]) { changed = true; break; }
      }
    }
    if (!changed) return false;
    state.me.full_names = next;
    return true;
  }

  // Focus mode (#99): the one-line stand-in for a collapsed message - its sender, then the
  // first line of its text, built with textContent only (no Markdown), so a long or hostile
  // message can never grow past one line. A real button: focusable, and Enter/Space activates
  // it like a click, same as any other button here. Expands only the row it belongs to, and
  // the row takes the focus: the button hides as it expands, which would drop it to the page.
  function collapsedSummary(m, line) {
    const b = btn('collapsed-line');
    b.append(el('span', 'collapsed-sender', senderShown(m)),
      el('span', 'collapsed-snippet', firstLine(m.text, 140)));
    b.title = 'Collapsed by Focus: click to show it in full';
    b.addEventListener('click', function () {
      line.classList.add('expanded');
      line.tabIndex = -1;
      line.focus({ preventScroll: true });
    });
    return b;
  }

  // ------------------------------------------------------------ call cards (#771, DESIGN.md §52)
  // A stretch of call lines is one card in the log: a header (platform, live, Voice, the lines so far), compact
  // rows, and, when the call is over, a closing line. A person's or an agent's chat message ends the card, and the
  // next call line starts another. This is display only: the rows are the same messages, with the same ids.
  const AT_CALL = /^\s*@call(?![A-Za-z0-9_-])[\s:,.;-]*/i;       // what the broker takes for an @call line (meeting/speech.py)
  const SNAPSHOT_LINE = /^artifact: screen-\d{6}\.[a-z]+ \|/;      // the card a snapshot of the shared screen posts
  const SPOKEN_MAX = 300;                                          // the broker speaks at most this much of a line

  // A call row: the speaker, the text, the time; the id shows on hover. `kind` is 'line' (a transcript line),
  // 'snap' (a snapshot's file card) or 'spoken' (an agent's @call line, in the agent's colour).
  function callLineRow(r, m, kind) {
    const line = el('div', 'line k-meeting call-row' + (kind === 'line' ? '' : ' call-' + kind));
    line.dataset.id = String(m.id);
    line.dataset.from = kind === 'line' ? (m.from || 'call') : label(m.from, m.host);
    if (kind === 'spoken') line.classList.add('h-' + (HARNESS[m.harness] ? m.harness : 'unknown'));
    if (mentionsMe(m)) line.classList.add('call-me');
    const who = kind === 'line' ? (m.from && m.from !== 'call' ? m.from : '') : senderShown(m);
    line.append(el('span', 'call-who', who));
    if (kind === 'spoken') {
      const said = String(m.text || '').replace(AT_CALL, '').replace(/\s+/g, ' ').trim();
      const tag = el('span', 'call-spoken-tag', 'spoken');
      tag.title = 'An @call line: spoken aloud when Voice is on. The whole message is in the chat below.';
      line.append(tag, el('span', 'call-said', said.length > SPOKEN_MAX ? said.slice(0, SPOKEN_MAX - 1) + '…' : said));
    } else {
      line.append(mdBody(m.text, m.mentions, m.files));
    }
    const meta = el('span', 'call-meta');
    meta.append(timeEl(m.ts, 'ts'), el('span', 'call-id', '#' + String(m.id)));
    line.append(meta);
    line.title = '#' + m.id;
    return line;
  }

  // What a message is inside a call card, or null when it is a message of its own. `open` is the card just above
  // it, `live` that it just arrived (so the room's open call is the one it belongs to).
  function callPart(r, m, open, live) {
    if (m.kind !== 'chat') return null;
    if (m.sender_kind === 'meeting') return 'line';
    const text = String(m.text || '');
    const cur = live ? callOf(r) : null;
    if (m.sender_kind === 'human' && SNAPSHOT_LINE.test(text) && (open || cur)) return 'snap';
    // an agent's @call line is spoken only while Voice is on; a page loaded later can't tell, so it shows when the
    // card is there
    if (m.sender_kind === 'agent' && AT_CALL.test(text)) {
      if (live) return cur && cur.call.voice === true ? 'spoken' : null;
      return open ? 'spoken' : null;
    }
    return null;
  }

  function callCard() {
    const card = el('section', 'call-card');
    card.setAttribute('role', 'group');
    card.setAttribute('aria-label', 'Call transcript');
    card.dataset.lines = '0';
    card.append(el('header', 'call-head'), el('div', 'call-rows'));
    return card;
  }

  // put a row into `open`, or into a new card appended to `into`; returns the card
  function placeInCard(r, m, part, open, into) {
    let card = open;
    if (!card) {
      card = callCard();
      into.append(card);
    }
    card.querySelector('.call-rows').append(callLineRow(r, m, part));
    if (part === 'line') {
      card.dataset.lines = String(Number(card.dataset.lines) + 1);
      if (!card.dataset.t0) card.dataset.t0 = String(m.ts);
      card.dataset.t1 = String(m.ts);
      // a call hosted on a person's machine (§54) says whose machine heard its lines
      if (!card.dataset.host && typeof m.host === 'string' && m.host) card.dataset.host = m.host;
    }
    return card;
  }

  function callMinutes(card) {
    const secs = Number(card.dataset.t1) - Number(card.dataset.t0);
    const n = Math.round((secs > 0 ? secs : 0) / 60);
    return n < 1 ? 'under a minute' : plural(n, 'minute', 'minutes');
  }

  // Each card's header and closing line, from what the room's call is now: only the room's last card can be live,
  // or be the one the call ended on. Run after rows are built, and whenever the call's settings change.
  function syncCallCards(r) {
    const log = $('log');
    if (typeof log.querySelectorAll !== 'function') return;
    const cards = Array.from(log.querySelectorAll('.call-card'));
    if (!cards.length) return;
    // a window around a search hit, or a filtered room (#914): not the room's latest, so no live call
    const windowed = !!(state.around && r && state.around.room === r.name) || !!filterOf(r);
    const cur = r && !windowed ? callOf(r) : null;
    const known = !!(r && r.settings) && !windowed;
    const seen = r && r.callSeen;
    const last = cards[cards.length - 1];
    for (const card of cards) {
      const head = card.querySelector('.call-head');
      const mine = card === last;
      const live = mine && !!cur;
      const platform = (live ? cur.call.platform : seen && seen.platform) || 'unknown';
      const name = live ? cur.label : seen ? seen.label : '';
      const bits = [callAvatar(platform, 'bar'), el('span', 'call-title', name ? name + ' call' : 'Call')];
      if (live) {
        const on = cur.call.state === 'live';
        bits.push(el('span', 'call-live' + (on ? '' : ' joining'), on ? 'live' : 'joining'));
        bits.push(el('span', 'call-voice' + (cur.call.voice === true ? ' on' : ''),
          cur.call.voice === true ? 'Voice on' : 'Voice off'));
      }
      if (card.dataset.host) bits.push(el('span', 'call-host', 'on ' + card.dataset.host));
      bits.push(el('span', 'call-count', plural(Number(card.dataset.lines), 'line', 'lines')));
      head.replaceChildren(...bits);
      card.classList.toggle('is-live', live);
      let end = card.querySelector('.call-end');
      const ended = mine && known && !cur && Number(card.dataset.lines) > 0;
      if (ended && !end) {
        end = el('footer', 'call-end');
        card.append(end);
      }
      if (end && !ended) end.remove();
      if (ended) {
        end.textContent = 'The call ended. ' + plural(Number(card.dataset.lines), 'line', 'lines') + ', ' +
          callMinutes(card) + '.';
      }
    }
  }

  function chatRow(r, m, prev) {
    const who = label(m.from, m.host);
    const line = el('article', 'line k-chat');
    line.dataset.id = String(m.id);
    line.dataset.from = who;
    askToFixDiagram(r, m, line);
    if (mentionsMe(m) || addressesHumans(m)) line.classList.add('mention');
    if (m.sender_kind === 'agent' && inspectedLabel() === who) line.classList.add('sel');
    // An agent message not addressed to you (the same addressedToMe check as the room badges,
    // #109) collapses while Focus is on. Rows are rebuilt whenever Focus is toggled (setFocusMode),
    // so this only ever applies at birth: a row already on screen keeps whatever it started as.
    if (state.focusMode && m.sender_kind === 'agent' && !addressedToMe(r, m)) {
      line.classList.add('collapsible');
      line.append(collapsedSummary(m, line));
    }
    if (isCont(prev, m)) {
      line.classList.add('cont');
      line.append(messageMeta(m, true), mdBody(m.text, m.mentions, m.files));
      return withPin(line, r, m);
    }
    const reply = m.reply_to ? replyLine(r, m) : null;
    if (reply) {
      line.classList.add('has-reply');
      line.append(reply);
    }
    line.append(agentAvatar(m, m.sender_kind, m.from));
    const body = el('div', 'msg-body');
    const head = el('div', 'msg-head');
    let nick;
    if (m.sender_kind === 'agent') {
      nick = btn('nick nick-agent', m.from);
      nick.title = 'Open ' + who + ' in the inspector';
      nick.addEventListener('click', function () { openInspector(m.from, m.host || ''); });
    } else {
      const shown = m.sender_kind === 'human' && !m.host ? personShown(m.from) : null;
      nick = el('span', 'nick nick-human' + (m.sender_kind === 'system' ? ' nick-system' : ''),
        shown ? shown.text : m.from);
      if (shown && shown.title) nick.title = shown.title;  // the username, on hover (#563)
    }
    if (m.host) nick.append(el('span', 'host-tag', '@' + m.host));
    head.append(nick);
    const cur = m.sender_kind === 'agent' ? memberOf(r, m.from, m.host) : null;
    const flag = cur ? approvalsFlag(cur) : null;
    if (flag) head.append(flag);
    if (m.sender_kind === 'agent') head.append(el('span', 'harness-name', harnessOf(m.harness)[1]));
    if (m.via === 'cli') head.append(el('span', 'via', 'via cli'));
    head.append(messageMeta(m, false));
    body.append(head, mdBody(m.text, m.mentions, m.files));
    line.append(body);
    return withPin(line, r, m);
  }

  // One log row for a message. `live` is true when appendMsg adds it as it arrives:
  // only then is a warning announced (role=alert); history renders as role=note.
  function renderMsg(r, m, prev, live) {
    if (m.kind === 'chat') return chatRow(r, m, prev);
    const line = el('div', 'line k-' + m.kind);
    line.dataset.id = String(m.id);
    line.setAttribute('role', 'note');
    const text = el('span', 'text');
    if (m.kind === 'join' || m.kind === 'leave') {
      text.append(el('strong', null, label(m.from, m.host)), ' ' + (m.text || (m.kind === 'join' ? 'joined' : 'left')));
      line.append(icon('door'), text);
    } else {
      // A warn notice (loop guard, budget, watchdog) arrives once, as this room line.
      if (m.level === 'warn') line.classList.add('warn');
      const warn = line.classList.contains('warn');
      // the row's own warning icon replaces a leading "⚠" in the broker's text (no doubled glyph)
      text.textContent = warn ? String(m.text || '').replace(/^\u26a0\ufe0f?\s*/, '') : m.text;
      if (warn && live) line.setAttribute('role', 'alert');
      line.append(icon(warn ? 'warn' : (/parked/i.test(m.text || '') ? 'hourglass' : 'info')), text);
    }
    return line;
  }

  function dayRow(ts) {
    const d = el('div', 'line day', dayLabel(ts));
    d.setAttribute('role', 'separator');
    return d;
  }

  // A client-only line: a command's reply (in pre.cmd-out), an error, a notice for this page.
  // Its textContent is exactly text + body (the time is in its title, not on screen).
  function renderLocal(text, isError, body) {
    const line = el('div', 'line local' + (isError ? ' error' : ''));
    line.title = new Date().toLocaleTimeString();
    line.append(icon(isError ? 'warn' : 'terminal'), el('span', 'text', text));
    if (body) line.append(el('pre', 'cmd-out', body));
    const log = $('log');
    log.classList.remove('hidden');  // with no room left, the log still shows this line
    const stick = nearBottom(log);
    log.append(line);
    if (stick) log.scrollTop = log.scrollHeight;
  }

  // #room-empty: the active room has nobody in it and no chat yet
  function updateRoomEmpty() {
    const r = activeRoom();
    const show = !!r && r.members.length === 0 && !r.msgs.some(function (m) { return m.kind === 'chat'; });
    $('room-empty').classList.toggle('hidden', !show);
    // only when it changes: writing the same text again replaces its node, and a person's selection of it
    // (a refused copy selects it for them, #224) went with every members or settings frame
    const line = r ? 'join switchboard room ' + r.name : null;
    if (line !== null && $('join-line').textContent !== line) $('join-line').textContent = line;
  }

  // Build every row for r's current history from scratch. Shared by renderLog (a room switch)
  // and setFocusMode (the Focus toggle, #99), which rebuilds in place so rows are born with or
  // without the collapsed treatment; either caller handles the log's scroll position itself.
  function renderRows(r) {
    const log = $('log');
    log.replaceChildren();
    if (!r) return;
    let lastDay = null;
    let prev = null;
    let open = null;  // the call card the last row went into, until a message of any other kind
    const frag = document.createDocumentFragment();
    // a room opened at a search result shows the window around it, not its latest (#724, §58.5);
    // a room filtered to its Mentions or Files shows the broker's answer (#914, §64)
    const f = filterOf(r);
    if (f) frag.append(filterHead(f));
    for (const m of (f ? f.msgs : state.around && state.around.room === r.name ? state.around.msgs : r.msgs)) {
      const k = dayKey(m.ts);
      if (k !== lastDay) {
        frag.append(dayRow(m.ts));
        lastDay = k;
        prev = null;
        open = null;
      }
      const part = callPart(r, m, open, false);
      if (part) open = placeInCard(r, m, part, open, frag);
      if (!part || part === 'spoken') {
        frag.append(renderMsg(r, m, prev, false));
        open = null;  // a chat message ends the card
      }
      prev = m;
    }
    log.append(frag);
    syncCallCards(r);
  }

  // The composer names the room it posts to; a rename changes that name under an open room (#316). On a phone
  // that is all it says: with the hint it wrapped, and the empty box lost a line at the first letter.
  function composerPlaceholder() {
    $('input').placeholder = state.rooms.size === 0 ? 'Create a room first.'
      : 'Message ' + (state.active || '') + (phone() ? '' : ' — @ mentions, / commands');
  }

  // Send is on only while there is something to send: with an empty box, or only spaces, a click did nothing
  // though it looked ready. Everything that changes the box's text ends in renderComposerMentions, which calls this.
  function syncSend() {
    const files = state.held.some(function (h) { return !h.sending; });
    $('send').disabled = state.rooms.size === 0 || !files && !String($('input').value).trim();
  }

  function renderLog() {
    const log = $('log');
    const r = activeRoom();
    const noRooms = state.rooms.size === 0;
    $('empty').classList.toggle('hidden', !noRooms);
    // first run (Welcome.dc): no members pane and no composer, only the Welcome steps
    $('app').classList.toggle('no-rooms', noRooms);
    log.classList.toggle('hidden', noRooms);
    const input = $('input');
    input.disabled = noRooms;
    syncSend();
    $('talk-btn').classList.toggle('hidden', !talk);
    $('talk-btn').disabled = noRooms;
    $('cmd-btn').disabled = noRooms;
    $('mention-btn').disabled = noRooms;
    $('attach-btn').disabled = noRooms;
    composerPlaceholder();
    updateRoomEmpty();
    renderFilters();
    renderRows(r);
    renderPins();
    renderClaimBoard();
    log.scrollTop = log.scrollHeight;
    syncAround();
    noteShown();
  }

  // Focus mode (#99): collapse agent chat not addressed to you to one line, so what needs you
  // stands out. Rebuilds the active room's rows (renderRows) so every one is born collapsed, or
  // born plain when Focus goes off, rather than toggling a class on each: simpler, and it can
  // never drift from what a fresh render of the same room would look like. Stays at the bottom
  // if the log was at the bottom; otherwise its scroll position is left alone.
  function setFocusMode(on) {
    const log = $('log');
    const stick = nearBottom(log);
    state.focusMode = on;
    renderRows(activeRoom());
    if (stick) log.scrollTop = log.scrollHeight;
    const b = $('focus-toggle');
    b.setAttribute('aria-pressed', String(on));
    b.setAttribute('aria-label', on ? 'Focus mode on' : 'Focus mode');
    b.title = on
      ? 'Focus is on: agent chat not addressed to you is collapsed to one line. Click to show it all.'
      : 'Focus: collapse agent chat not addressed to you to one line';
  }

  // ------------------------------------------------------------------ Talk (§65, #1259; talk.js)
  // The words go at the end of what is in the box, to check and send: nothing is posted by itself.
  function saidWords(words) {
    const input = $('input');
    const had = String(input.value).replace(/\s+$/, '');
    input.value = (had ? had + ' ' : '') + words;
    state.spoken = true;
    autoGrow();
    renderComposerMentions();
    // a finger's next tap is Send, and the keyboard would only cover the room; with a keyboard, Enter sends
    if (byTouch()) return $('send').focus();
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  function byTouch() {
    return !!window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
  }

  // After a spoken message, what an agent says back in that room is read aloud: a message to this person, or
  // to nobody in particular. One for somebody else is not. It ends with a typed message, Stop, or leaving the room.
  function readAloud(r, m) {
    if (!talk || state.aloud !== r.name || m.kind !== 'chat' || m.sender_kind !== 'agent') return;
    const names = m.mentions || [];
    const toAll = !m.reply_to && (!names.length || names.indexOf('everyone') >= 0);
    if (toAll || addressedToMe(r, m)) talk.read(m.from, m.text);
  }

  function talkOver() {  // another room, or another page: the microphone goes off and nothing more is read
    state.aloud = null;
    state.spoken = false;
    if (!talk) return;
    talk.cancel();
    talk.hush();
  }

  // `replayed`: one the hello replays because the page missed it (#1092), drawn as history (renderRows), not as
  // news: an @call after a card is its spoken row, and an old warning is no alert. A reload opens the room before
  // the replay lands, so it took this path, and the room looked different after switching away and back.
  function appendMsg(r, m, replayed) {
    if (m.id <= r.lastId) return;  // at-least-once: drop duplicates
    const prev = r.msgs.length ? r.msgs[r.msgs.length - 1] : null;
    r.msgs.push(m);
    r.lastId = m.id;
    if (r.msgs.length > MAX_LINES) r.msgs.splice(0, r.msgs.length - MAX_LINES);
    if (!replayed) readAloud(r, m);
    if (r.name !== state.active) {
      // a person's message counts only when it's another person's @mention of you (#418) or
      // @humans (#138); otherwise a person's messages are left out, as they were before (#109).
      // What this person already read (the broker's mark, §55.8) never counts again.
      // A room they are not a member of counts nothing at all: they read it, it doesn't ping them (§63).
      const unseen = m.id > (r.seenId || 0) && isMember(r);
      if (unseen && m.kind === 'chat' && (m.sender_kind !== 'human' || mentionsMe(m) || addressesHumans(m))) {
        if (addressedToMe(r, m)) r.unread += 1;  // an @mention or a reply to you: the red count
        else r.quiet = true;                     // other agent chatter: a quiet marker, no number
      }
      renderTabs();
      return;
    }
    if (state.around && state.around.room === r.name) return;  // a window around a search result stays as it is
    if (filterOf(r)) { filterTake(r, m); return; }  // a filtered room draws only what its filter takes
    const log = $('log');
    const stick = nearBottom(log);
    const newDay = !prev || dayKey(prev.ts) !== dayKey(m.ts);
    if (newDay) log.append(dayRow(m.ts));
    // group only under the row just above (a local line in between starts a new group)
    const kids = log.children;
    const last = kids.length ? kids[kids.length - 1] : null;
    const above = !newDay && prev && last && last.dataset && last.dataset.id === String(prev.id) ? prev : null;
    const open = !newDay && last && last.classList && last.classList.contains('call-card') ? last : null;
    const part = callPart(r, m, open, !replayed);
    if (part) placeInCard(r, m, part, open, log);
    if (!part || part === 'spoken') log.append(renderMsg(r, m, above, !replayed));
    if (part) syncCallCards(r);
    if (m.kind === 'chat') updateRoomEmpty();
    if (stick) log.scrollTop = log.scrollHeight;
    noteShown();
  }

  // mark the inspected agent's chat rows (.sel) without redrawing the log
  function markSel() {
    const who = inspectedLabel();
    const r = activeRoom();
    for (const row of $('log').children) {
      if (!row.classList || !row.classList.contains('k-chat')) continue;
      let on = false;
      if (who && row.dataset.from === who) {
        const id = Number(row.dataset.id);
        const m = r ? r.msgs.find(function (x) { return x.id === id; }) : null;
        on = !!m && m.sender_kind === 'agent';  // a human named like an agent is never marked
      }
      row.classList.toggle('sel', on);
    }
  }

  // ------------------------------------------------------- sidebar, title
  // One room's row in the sidebar. A room they are a member of has its red count, "joined with <agent>" the
  // first time (§63), or a quiet dot. One under Other rooms pings them for nothing, so it has no count: what
  // is live there (a call), or how many people are in it.
  function roomButton(r, other) {
    const name = r.name;
    const b = btn('room' + (other ? ' room-other' : ''));
    b.dataset.room = name;
    b.dataset.focus = 'room:' + name;  // a redraw (a message, a join) keeps the keyboard on it
    b.title = name;
    if (name === state.active) b.setAttribute('aria-current', 'page');
    b.append(icon(r.private ? 'lock' : 'hash'), el('span', 'room-name', name.replace(/^#/, '')));
    if (r.private) b.title = name + ' (private: only its people see it)';
    if (other) {
      let aside = '';
      if (callOf(r)) {
        aside = 'call';
        b.append(el('span', 'room-aside room-live', 'call'));
      } else if (r.people && r.people.length) {
        aside = plural(r.people.length, 'person', 'people');
        b.append(el('span', 'room-aside', aside));
      }
      b.title = name + ': you are not a member' + (aside === 'call' ? ' (a call is live)' : aside ? ' (' + aside + ')' : '');
    } else if (r.unread > 0 && name !== state.active) {
      const badge = el('span', 'badge', r.unread > 99 ? '99+' : r.unread);
      badge.setAttribute('aria-label', plural(r.unread, 'message', 'messages') + ' for you');
      b.append(badge);
    } else if (r.joinedWith && name !== state.active && state.everyone.length > 1) {
      b.append(el('span', 'room-aside', 'joined with ' + r.joinedWith));
      b.title = name + ': you are a member because ' + r.joinedWith + ' joined it';
    } else if (r.quiet && name !== state.active) {
      const dot = el('span', 'dot quiet');
      dot.setAttribute('aria-label', 'new activity');
      b.append(dot);
    }
    b.addEventListener('click', function () {
      setNav(false);
      selectRoom(name);
    });
    return b;
  }

  function renderTabs() {
    const tabs = $('tabs');
    const focused = focusKey(tabs);
    tabs.replaceChildren();
    const names = Array.from(state.rooms.keys()).sort();
    let total = 0;
    const others = [];
    for (const name of names) {
      const r = state.rooms.get(name);
      if (!isMember(r)) { others.push(r); continue; }
      if (r.unread > 0 && name !== state.active) total += r.unread;
      tabs.append(roomButton(r, false));
    }
    if (others.length) {
      // Other rooms (§63): the public rooms they are not a member of, folded under one row. It is open by
      // itself when they are in none, and opened when one of them is the room on screen (selectRoom).
      const mine = names.length - others.length;
      const open = state.otherOpen === null ? mine === 0 : state.otherOpen;
      const toggle = btn('room room-other-toggle' + (open ? ' open' : ''));
      toggle.id = 'other-rooms';
      toggle.dataset.focus = 'other-rooms';
      toggle.setAttribute('aria-expanded', String(open));
      toggle.append(icon('chev-right'), el('span', 'room-name', 'Other rooms (' + others.length + ')'));
      toggle.title = open ? 'Hide the rooms you are not a member of'
        : 'Public rooms you are not a member of: read one, or join it';
      const live = others.filter(function (r) { return !!callOf(r); });
      if (!open && live.length) {
        const dot = el('span', 'dot live');
        dot.setAttribute('role', 'img');
        dot.setAttribute('aria-label', (live.length === 1 ? 'a call is live in ' + live[0].name
          : 'calls are live in ' + live.length + ' of them'));
        toggle.append(dot);
      }
      toggle.addEventListener('click', function () {
        state.otherOpen = !open;
        renderTabs();
      });
      tabs.append(toggle);
      if (open) {
        const list = el('div', 'room-list other-rooms');
        list.id = 'other-rooms-list';
        toggle.setAttribute('aria-controls', 'other-rooms-list');
        for (const r of others) list.append(roomButton(r, true));
        tabs.append(list);
      }
    }
    refocus(tabs, focused);
    const rb = $('rooms-badge');
    rb.textContent = total > 99 ? '99+' : String(total);
    rb.classList.toggle('hidden', total === 0);
    updateTitle();
  }

  function updateTitle() {
    let unread = 0;
    state.rooms.forEach(function (r) { if (r.name !== state.active) unread += r.unread; });
    const base = state.searchOn ? 'switchboard — Search'
      : state.usage ? 'switchboard — Usage'
      : state.home ? 'switchboard — Home'
      : state.active ? 'switchboard — ' + state.active : 'switchboard';
    document.title = (unread ? '(' + unread + ') ' : '') + base;
    const r = activeRoom();
    const heading = $('room-title');
    if (state.searchOn) {
      heading.textContent = 'Search';
      $('room-sub').textContent = searchStatusText();
      const g = typeof document.querySelector === 'function' ? document.querySelector('.head-hash path') : null;
      if (g) g.setAttribute('d', SEARCH_PATH);
      return;
    }
    if (state.usage) {
      heading.textContent = 'Usage';
      $('room-sub').textContent = 'Today and the last 7 days';
      const usageGlyph = typeof document.querySelector === 'function' ? document.querySelector('.head-hash path') : null;
      if (usageGlyph) usageGlyph.setAttribute('d', ICONS.usage);
      return;
    }
    if (state.home) {
      heading.textContent = 'Home';
      $('room-sub').textContent = '';
      const homeGlyph = typeof document.querySelector === 'function' ? document.querySelector('.head-hash path') : null;
      if (homeGlyph) homeGlyph.setAttribute('d', ICONS.home);
      return;
    }
    if (r && roomTitleButton) {
      roomTitleButton.textContent = r.name.replace(/^#/, '');
      if (roomTitleButton.parentNode !== heading) heading.replaceChildren(roomTitleButton);
    } else heading.textContent = r ? r.name.replace(/^#/, '') : (state.rooms.size ? '' : 'Get started');
    // a private room's header shows its lock, as the sidebar does (§44)
    const glyph = typeof document.querySelector === 'function' ? document.querySelector('.head-hash path') : null;
    if (glyph) glyph.setAttribute('d', ICONS[r && r.private ? 'lock' : 'hash']);
    // the phone's line is "Running · 4 agents" (§29.2): the person's name goes, so the line never wraps or cuts
    const sub = $('room-sub');
    if (!r || !state.me) { sub.textContent = ''; return; }
    // the count is two parts, so a line too narrow for "2 agents" drops the word and keeps the number (CSS)
    const n = r.members.length;
    const parts = [el('span', 'sub-n', n + ' '), el('span', 'sub-word', n === 1 ? 'agent' : 'agents')];
    sub.replaceChildren(...(phone() ? [] : [document.createTextNode(personShown(state.me.human).text + ' and ')]), ...parts);
  }

  // ------------------------------------------------------------- members
  function statusLineStale(m) {
    if (!m.status_line) return false;
    if (m.status_line_stale) return true;
    if (m._statusDeadline === undefined && Number.isFinite(m.status_line_remaining_s))
      m._statusDeadline = performance.now() + m.status_line_remaining_s * 1000;
    return m._statusDeadline !== undefined && performance.now() >= m._statusDeadline;
  }

  function claimDeadline(c) {
    if (c._deadline === undefined && Number.isFinite(c.remaining_s))
      c._deadline = performance.now() + c.remaining_s * 1000;
    return c._deadline;
  }

  // A claim card's time left is words, so a minute tick rewrites them, and only them, in place: a focused link
  // in a note, the scroll and the Board strip stay as they were (renderBuddies still drops a claim at its
  // deadline). It runs while Members holds a card, shown or not, so the words are right when the pane is
  // shown again, and stops when none is left.
  const CLAIM_TICK_MS = 60000;
  let claimLefts = [];  // [node, claim] for each pill the last renderBuddies drew
  let inspLefts = [];   // the same for each card of the inspector's Claims section (#1168)
  let claimTickTimer = null;

  function claimTick() {
    claimTickTimer = null;
    for (const [node, c] of claimLefts) node.textContent = claimLeft(c);
    for (const [node, c] of inspLefts) {
      if (claimDeadline(c) > performance.now()) { node.textContent = claimLeft(c); continue; }
      // a claim past its deadline leaves the inspector as it leaves the row; the section goes with its last card
      const card = node.closest('.insp-claim');
      const sec = card && card.closest('.insp-claims');
      const body = card && card.closest('#insp-body');
      const lost = !!card && hasFocusIn(card);
      if (card) card.remove();
      if (sec && !sec.querySelector('.insp-claim')) sec.remove();
      if (lost && body && state.insp) focusAfterClaim(body, state.insp.name);
    }
    inspLefts = inspLefts.filter(function (x) { return x[0].isConnected; });
    scheduleClaimTick();
  }

  function scheduleClaimTick() {
    if (!claimLefts.length && !inspLefts.length) {  // nothing on screen needs the tick: stop it (#1168)
      if (claimTickTimer !== null) { clearTimeout(claimTickTimer); claimTickTimer = null; }
      return;
    }
    if (claimTickTimer === null) claimTickTimer = setTimeout(claimTick, CLAIM_TICK_MS);
  }

  // The status is a short Markdown note (#1168). A row shows its first line: inline Markdown from md.js
  // (the one paragraph's children), or its plain text when that line is a list item, a heading or the like.
  function noteFirstLine(text) {
    const first = String(text || '').split('\n').find(function (l) { return l.trim() !== ''; }) || '';
    const md = window.SBMarkdown;
    if (md && typeof md.render === 'function') {
      try {
        const frag = md.render(first.trim(), { mentions: [], localHost: location.hostname || '', files: [] });
        if (frag.childNodes.length === 1 && frag.firstChild.nodeType === 1 && frag.firstChild.tagName === 'P') {
          return Array.from(frag.firstChild.childNodes);
        }
      } catch (e) { /* the plain text below */ }
      // only this line: firstLine over the whole note would skip a '---' or a fence and show a later one
      return [document.createTextNode(md.firstLine(first, 200) || first.trim())];
    }
    return [document.createTextNode(first.trim())];
  }

  function staleTitle(m) {
    return 'Stale: not updated for a while' + (m.status_line_at ? ', set ' + ago(m.status_line_at) : '');
  }

  function claimLeft(c) {
    const md = window.SBMarkdown;
    const s = (claimDeadline(c) - performance.now()) / 1000;
    return md && md.timeLeft ? md.timeLeft(s) : '';
  }

  function memberRow(m) {
    const li = el('li', 'member' + (notConnected(m) ? ' nc' : ''));
    li.dataset.name = m.name;
    const b = btn('m-open');
    b.dataset.name = m.name;
    b.dataset.focus = 'member:' + m.name;
    b.title = 'Open ' + label(m.name, m.host) + ' in the inspector';
    const ins = state.inspect;
    if (ins && ins.room === state.active && ins.name === m.name) li.setAttribute('aria-current', 'true');
    const main = el('span', 'm-main');
    const nameLine = el('span', 'm-name-line');
    b.append(el('span', 'm-name', m.name));
    if (m.host) b.append(hostChip(m, false));
    nameLine.append(b);
    const flag = approvalsFlag(m, true);
    if (flag) nameLine.append(flag);
    let st = statusWord(m) + (notConnected(m) ? ' since ' + seenAt(m.not_connected_since) : '') + ' · ' + labelOf(m);
    if (m.unread_note) st += ' · ' + m.unread_note;
    else if (m.queued) st += ' · ' + m.queued + ' queued';
    // the hold on agents' chatter (#137): when those messages wake it, unless you wake it first
    if (m.wakes_at) st += ' · wakes at ' + hhmm(m.wakes_at);
    if (m.inflight) st += ' · ' + m.inflight + ' in flight';
    if (m.held) st += ' · held';
    if (m.quiet) st += ' · quiet';
    if (Array.isArray(m.coordinator)) st += ' · coordinator';
    if (m.listen === true) st += ' · listening';
    // the Kokoro voice its @call lines are spoken in, while the room has a call (#713): shown only as text
    if (typeof m.voice === 'string' && callOf(activeRoom())) st += ' · voice ' + m.voice + (m.voice_pinned === true ? ' (set)' : '');
    const owner = showOwners() ? ownerLine(m, false) : null;
    main.append(nameLine);
    if (owner) main.append(owner);
    main.append(el('span', 'm-status', st));
    if (m.status_line) {
      // one line, muted, cut with an ellipsis; a stale note fades and says so to a screen reader and in the title
      const work = el('span', 'm-work');
      work.append(...noteFirstLine(m.status_line));
      if (statusLineStale(m)) {
        work.classList.add('m-work-faded');
        work.title = staleTitle(m);
        work.prepend(el('span', 'sr-only', 'Stale: '));
      }
      main.append(work);
    }
    for (const c of m.claims || []) {
      if (!Number.isFinite(claimDeadline(c)) || claimDeadline(c) <= performance.now()) continue;
      const until = new Date(c.expires_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
      // a one-line pill (#1159, #1168): the key and the time left; the note is in the inspector
      const pill = el('span', 'm-claim');
      pill.title = 'Expires ' + until;
      pill.append(el('span', 'm-claim-key', c.key));
      const left = el('span', 'm-claim-left', claimLeft(c));
      claimLefts.push([left, c]);
      pill.append(left);
      main.append(pill);
    }
    if (m.away) main.append(el('span', 'm-away', 'Away: ' + m.away));
    if (m.tier === 'cloud' && m.routine && m.routine.broken) {
      main.append(el('span', 'm-warn', 'Routine wake stopped: its person saves it again in Settings, Agents'));
    }
    if (m.parked) {
      const p = el('span', 'm-parked');
      p.append(icon('hourglass'), el('strong', null, 'Parked — needs a poke.'), m.parked_reason ? ' ' + m.parked_reason : '');
      main.append(p);
    }
    const chev = icon('chev-right');
    chev.classList.add('m-chev');
    li.append(withDot(agentAvatar(m, 'agent', m.name), m), main, chev);
    b.addEventListener('click', function (ev) { ev.stopPropagation(); openInspector(m.name, m.host || ''); });
    li.addEventListener('click', function () { openInspector(m.name, m.host || ''); });
    state.rowRefs.set(m.name, b);
    return li;
  }

  function renderBuddies() {
    if (state.statusTimer) clearTimeout(state.statusTimer);
    state.statusTimer = null;
    claimLefts = [];
    const me = $('buddy-me');
    me.replaceChildren();
    if (state.me) {
      const li = el('li');
      const row = el('div', 'member me');
      const av = avatar(null, 'human', state.me.human);
      av.append(el('span', 'dot ' + (state.wsOpen ? 's-human' : 's-offline')));
      const main = el('span', 'm-main');
      const nl = el('span', 'm-name-line');
      appendShownPerson(nl, state.me.human);  // the real name, then @username (#563)
      const conn = state.wsOpen ? 'online' : state.wsEverOpen ? 'reconnecting…' : 'connecting…';
      main.append(nl, el('span', 'm-status', 'Human · ' + conn));
      row.append(av, main);
      li.append(row);
      me.append(li);
      const meShown = personShown(state.me.human);  // the real name, @username on hover (#563)
      $('me-name').textContent = meShown.text;
      $('me-name').title = meShown.title;
      $('me-avatar').textContent = state.me.human.charAt(0).toUpperCase();
    }
    const list = $('buddy-list');
    const focused = focusKey(list);
    list.replaceChildren();
    state.rowRefs = new Map();
    const r = activeRoom();
    const members = r ? r.members : [];
    // after a drop, what the list shows is the last state the socket brought: say so until it's back
    const stale = !state.wsOpen && state.wsEverOpen;
    list.classList.toggle('stale', stale);
    $('agents-title').textContent = 'Agents (' + members.length + ')' + (stale ? ' · last known' : '');
    if (!members.length) {
      list.append(el('li', 'member-empty', 'Nobody yet. Ask an agent to join ' + (state.active || 'a room') + '.'));
    }
    // Not connected members fold into a group at the bottom, the newest heard from first (#814, §49.14)
    const here = members.filter(function (m) { return !notConnected(m); });
    const gone = members.filter(notConnected).sort(function (a, b) { return b.not_connected_since - a.not_connected_since; });
    for (const m of here) list.append(memberRow(m));
    if (gone.length) {
      const ins = state.inspect;
      const holds = !!ins && ins.room === state.active && gone.some(function (m) { return m.name === ins.name; });
      const open = state.ncOpen || holds;  // the one being inspected stays in view
      const head = el('li', 'member-group');
      const toggle = btn('member-group-toggle' + (open ? ' open' : ''));
      toggle.id = 'nc-group';
      toggle.dataset.focus = 'nc-group';
      toggle.setAttribute('aria-expanded', String(open));
      toggle.append(icon('chev-right'), el('span', null, 'Not connected (' + gone.length + ')'));
      toggle.title = 'Agents with no wait open that have not been heard from for a while';
      toggle.addEventListener('click', function () { state.ncOpen = !open; renderBuddies(); });
      head.append(toggle);
      list.append(head);
      if (open) for (const m of gone) list.append(memberRow(m));
    }
    const nextStatus = members.filter(function (m) {
      return m.status_line && !statusLineStale(m) && m._statusDeadline !== undefined;
    }).map(function (m) { return m._statusDeadline - performance.now(); });
    const nextClaims = members.flatMap(function (m) {
      return (m.claims || []).map(claimDeadline).filter(function (d) { return d > performance.now(); })
        .map(function (d) { return d - performance.now(); });
    });
    if (nextStatus.length || nextClaims.length) {
      state.statusTimer = setTimeout(function () {
        renderBuddies();
        if (state.inspect && !state.inspect.call) renderInspector();  // a note going stale, a claim ending
      }, Math.max(1, Math.ceil(Math.min(...nextStatus, ...nextClaims))));
    }
    scheduleClaimTick();
    refocus(list, focused);
    renderClaimBoard();
    const bypass = members.some(function (m) { return m.approval_mode === 'bypass'; });
    const prompting = members.some(function (m) { return m.approval_mode === 'prompting'; });
    $('banner-bridge').classList.toggle('hidden', !(bypass && prompting));
    renderApprovalsChip(members);
    renderBuddyPill(members);
    updateTitle();
    renderRoomPeople();
    renderCalls();  // after People and Agents, and in the Members total
  }

  // A room's people. A private room's (§44) are who sees it, with Remove, Leave and Add a person. A public
  // room's are its members (§63): who @humans, the unread badges and notifications reach there, with Leave
  // on your own row and Add a person for a member. Before #843 a public room listed everyone signed up
  // (#354). Each row has a dot for a page open now, and those people come first. A broker with one person
  // shows no list.
  const PEOPLE_SHOWN = 10;  // a longer public list starts with this many, then "N more"

  function renderRoomPeople() {
    const r = activeRoom();
    const box = $('room-people');
    const isPrivate = !!(r && r.private && r.people);
    const everyone = r && Array.isArray(r.people) && (isPrivate || state.everyone.length > 1) ? r.people : null;
    const show = !!everyone;
    box.classList.toggle('hidden', !show);
    if (!show) { box.replaceChildren(); return; }
    const focused = focusKey(box);
    const stale = !state.wsOpen && state.wsEverOpen;  // as the agents' list: what was last known
    const title = el('div', 'group-label',
      'People (' + everyone.length + ')' + (isPrivate ? ' · private' : '') + (stale ? ' · last known' : ''));
    const list = el('ul', 'member-list');
    list.classList.toggle('stale', stale);
    if (!everyone.length) list.append(el('li', 'member-empty', 'Nobody has joined ' + r.name + ' yet.'));
    const here = function (n) { return state.online.has(n); };
    // those with a page open first, each group in the order it came
    const ordered = everyone.filter(here).concat(everyone.filter(function (n) { return !here(n); }));
    const cut = !isPrivate && !state.peopleAll && ordered.length > PEOPLE_SHOWN;
    for (const n of (cut ? ordered.slice(0, PEOPLE_SHOWN) : ordered)) {
      const li = el('li', 'person-row');
      li.dataset.name = n;
      const dot = el('span', 'p-dot ' + (here(n) ? 'on' : 'off'));
      dot.setAttribute('role', 'img');
      dot.setAttribute('aria-label', here(n) ? 'online' : 'offline');
      dot.title = here(n) ? 'Has switchboard open now' : 'Not here now';
      const names = el('span', 'p-names');
      appendShownPerson(names, n);  // the real name, then @username; data-name stays the username
      li.append(dot, names);
      const mine = !!state.me && n === state.me.human;
      if (!isPrivate) {
        if (mine) li.append(el('span', 'p-you', 'you'));
        if (mine && canLeave(r)) {
          const leave = btn('btn btn-ghost-sm', 'Leave');
          leave.id = 'room-people-leave';
          leave.dataset.focus = 'room-person:' + n;
          leave.setAttribute('aria-label', 'Leave ' + r.name);
          leave.addEventListener('click', function () { leaveRoom(r); });
          li.append(leave);
        }
        list.append(li);
        continue;
      }
      const b = btn('btn btn-ghost-sm', mine ? 'Leave' : 'Remove');
      b.dataset.focus = 'room-person:' + n;
      b.setAttribute('aria-label', mine ? 'Leave ' + r.name : 'Remove ' + n + ' from ' + r.name);
      b.addEventListener('click', function () { roomPeople(r, 'remove', n); });
      li.append(b);
      list.append(li);
    }
    const parts = [title, list];
    if (!isPrivate && ordered.length > PEOPLE_SHOWN) {
      const more = btn('btn btn-ghost-sm', cut ? (ordered.length - PEOPLE_SHOWN) + ' more' : 'Show fewer');
      more.id = 'room-people-more';
      more.dataset.focus = 'room-people-more';
      more.setAttribute('aria-expanded', String(!cut));
      more.addEventListener('click', function () {
        state.peopleAll = !state.peopleAll;
        renderRoomPeople();
      });
      parts.push(more);
    }
    if (!isPrivate) {
      parts.push(el('p', 'people-note',
        'People here get @humans, unread badges and notifications. Agents still answer to everyone.'));
    }
    if (isPrivate || isMember(r)) {
      const add = btn('btn invite-btn', 'Add a person');
      add.id = 'room-people-add';
      add.dataset.focus = 'room-people-add';
      add.addEventListener('click', function () { addRoomPerson(r); });
      parts.push(add);
    }
    box.replaceChildren(...parts);
    refocus(box, focused);
  }

  async function roomPeople(r, action, name) {
    try {
      const res = await api('POST', '/api/rooms/' + encodeURIComponent(r.slug) + '/people',
        { action: action, name: name });
      if (res.room) { r.people = res.room.people; renderRoomPeople(); }
      await loadRooms().catch(function () {});
      return true;
    } catch (e) {
      await openDialog({ kind: 'notice', title: 'People not changed', body: String(e.message || e), action: 'Close' });
      return false;
    }
  }

  async function addRoomPerson(r) {
    let everyone;
    try {
      everyone = (await api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/members')).people || [];
    } catch (e) { everyone = []; }
    const others = everyone.filter(function (n) { return (r.people || []).indexOf(n) < 0; });
    if (!others.length) {
      await openDialog({ kind: 'notice', title: 'Everyone is in it', body: 'Everyone on this switchboard is in ' + r.name + ' already.', action: 'Close' });
      return;
    }
    const answer = await openDialog({ kind: 'person', title: 'Add a person to ' + r.name,
      body: r.private ? 'They see the room, its history and its agents, and their agents can join it.'
        : 'They get @humans, unread badges and notifications from ' + r.name + '. Agents there answer to them already.',
      people: others, action: 'Add' });
    if (answer) roomPeople(r, 'add', answer);
  }

  // ----------------------------------------------------- joining and leaving (§63)
  // A public room they are not a member of is read-only: a Preview chip in the header and a Join bar in
  // place of the composer. A member's room has the "..." menu with Leave (and Leave on their own row in
  // Members). Called whenever the room on screen, the room list or the number of people changes.
  function syncRoomActions() {
    const r = activeRoom();
    const preview = !!r && !isMember(r);
    $('composer').classList.toggle('hidden', preview);
    $('preview-bar').classList.toggle('hidden', !preview);
    $('room-preview').classList.toggle('hidden', !preview);
    if (r) {
      $('preview-title').textContent = 'You’re viewing ' + r.name;
      $('preview-join').textContent = 'Join ' + r.name;
    }
    const items = roomMenuHasItems(r);
    $('room-menu-wrap').classList.toggle('hidden', !items);
    if (!items) setRoomMenu(false);
  }

  // ------------------------------------------------------ the phone's More sheet (§29.2)
  // At 760 px and below the header is one row, so the room's icon buttons (whiteboard, past boards, rules,
  // focus, wake, calls) and the room's menu (Leave) live in a bottom sheet instead, each with its name in
  // words. A row is not a second implementation: choosing it clicks the icon button it stands for, or for
  // Leave calls what the menu's own Leave calls, so what each does cannot drift.
  const MORE_ITEMS = [
    { id: 'board-toggle', label: 'Review board' },
    { id: 'whiteboard-toggle', label: 'Whiteboard', hint: 'Draw together' },
    { id: 'past-boards-toggle', label: 'Past boards' },
    { id: 'room-rules', label: 'Room rules', hint: 'Edit this room’s rules' },
    { id: 'focus-toggle', label: 'Focus mode', hint: 'Collapse agent chat not addressed to you', check: true },
    { id: 'room-wake', label: 'Wake settings', hint: wakeHint },
    { id: 'room-calls', label: 'Call settings', hint: callsHint },
    // the room's own menu (§63) holds one action, Leave, so on a phone it is this row and not a second "more"
    // button; shown when that menu would be (a member of a public room on a switchboard with people)
    { id: 'room-menu-wrap', key: 'private', label: 'Make private…', glyph: 'lock', when: canMakePrivate,
      hint: 'Only its people keep the room', run: function (r) { makeRoomPrivate(r); } },
    { id: 'room-menu-wrap', key: 'leave', label: function (r) { return 'Leave ' + r.name; }, glyph: 'logout',
      danger: true, when: canLeave, run: function (r) { leaveRoom(r); } },
  ];

  // "60/60 an hour · hops 2/30": what the Budget and Hops chips say, for the limits that are on (#965)
  function wakeHint(r) {
    const s = (r && r.settings) || {};
    const parts = [];
    if (Number(s.budget_per_hour) > 0) parts.push((Number(s.budget_remaining) || 0) + '/' + Number(s.budget_per_hour) + ' an hour');
    if (Number(s.hop_limit) > 0) parts.push('hops ' + (Number(s.hop_count) || 0) + '/' + Number(s.hop_limit));
    return parts.join(' · ');
  }

  // what the Hands-free chip says, for a room whose calls start with voice or listening on
  function callsHint(r) {
    const hands = r && r.settings && r.settings.hands_free;
    if (!hands || typeof hands !== 'object') return '';
    const voice = hands.voice === true, listen = hands.listen === true;
    if (voice && listen) return 'Hands-free: voice on, agents listen';
    if (voice) return 'Hands-free: voice on';
    return listen ? 'Hands-free: agents listen' : '';
  }

  function moreOpen() { return $('app').classList.contains('more-open'); }

  function renderMore(r) {
    const list = $('more-list');
    list.replaceChildren();
    $('more-title').textContent = r.name;
    for (const item of MORE_ITEMS) {
      const source = $(item.id);
      if (!source || source.classList.contains('hidden')) continue;  // shown only when its icon button would be
      if (item.when && !item.when(r)) continue;  // a row of the room's menu, shown when its own action is
      const row = btn(item.danger ? 'more-item more-danger' : 'more-item');
      row.setAttribute('role', item.check ? 'menuitemcheckbox' : 'menuitem');
      row.dataset.more = item.key || item.id;
      const svg = source.querySelector('svg');
      row.append(item.glyph ? icon(item.glyph) : svg ? svg.cloneNode(true) : el('span', 'more-glyph', source.textContent));
      const hint = typeof item.hint === 'function' ? item.hint(r) : (item.hint || '');
      const words = el('span', 'more-words');
      words.append(el('span', 'more-label', typeof item.label === 'function' ? item.label(r) : item.label));
      if (hint) words.append(el('span', 'more-hint', hint));
      row.append(words);
      if (item.check) {
        row.setAttribute('aria-checked', String(state.focusMode === true));
        const track = el('span', 'switch-track');
        track.append(el('span', 'switch-knob'));
        track.setAttribute('aria-hidden', 'true');
        row.append(track);
      }
      if (source.disabled) row.disabled = true;  // a row is as usable as the button it stands for (#1113)
      row.addEventListener('click', function () {
        setMore(false);
        $('room-more').focus();  // a dialog this opens hands focus back here when it closes
        if (item.run) item.run(r);
        else source.click();
      });
      list.append(row);
    }
  }

  function setMore(open) {
    const r = activeRoom();
    const on = !!open && !!r && phone();
    if (on) {
      renderMore(r);
      setNav(false);
      setSheet(false);
    }
    $('app').classList.toggle('more-open', on);
    setOverlay();
    if (on) {
      const first = $('more-list').querySelector('.more-item');
      if (first) first.focus();
    }
  }

  // arrow keys move through the menu, as a role=menu promises
  function moreKey(ev) {
    const items = Array.from($('more-list').querySelectorAll('.more-item'));
    const at = items.indexOf(document.activeElement);
    let to = -1;
    if (ev.key === 'ArrowDown') to = (at + 1) % items.length;
    else if (ev.key === 'ArrowUp') to = (at <= 0 ? items.length : at) - 1;
    else if (ev.key === 'Home') to = 0;
    else if (ev.key === 'End') to = items.length - 1;
    if (to < 0 || !items.length) return;
    ev.preventDefault();
    items[to].focus();
  }

  function roomMenuOpen() { return !$('room-menu').classList.contains('hidden'); }

  function setRoomMenu(open) {
    const menu = $('room-menu');
    const b = $('room-menu-btn');
    const r = activeRoom();
    if (!open || !roomMenuHasItems(r)) {
      menu.classList.add('hidden');
      menu.replaceChildren();
      b.setAttribute('aria-expanded', 'false');
      return;
    }
    const rows = [];
    if (canMakePrivate(r)) {
      const priv = btn('menu-item', 'Make private…');
      priv.id = 'room-menu-private';
      priv.setAttribute('role', 'menuitem');
      priv.addEventListener('click', function () {
        b.focus();  // the row goes with the menu; the dialog this opens hands focus back to the button
        setRoomMenu(false);
        makeRoomPrivate(r);
      });
      rows.push(priv);
    }
    if (canLeave(r)) {
      const leave = btn('menu-item menu-danger', 'Leave ' + r.name);
      leave.id = 'room-menu-leave';
      leave.setAttribute('role', 'menuitem');
      leave.addEventListener('click', function () {
        b.focus();  // the row goes with the menu; the dialog this opens hands focus back to the button
        setRoomMenu(false);
        leaveRoom(r);
      });
      rows.push(leave);
    }
    menu.replaceChildren(el('div', 'group-label', r.name), ...rows);
    menu.classList.remove('hidden');
    b.setAttribute('aria-expanded', 'true');
    rows[0].focus();
  }

  // Make private…, an admin's (§44.1, #1185), after a confirm that says who keeps the room and what the rest
  // lose. The room's people stay and the admin joins them; the lock shows when the room list comes back, and
  // the keyboard goes to the composer, since the menu that opened this is gone.
  async function makeRoomPrivate(r) {
    if (!state.me || !canMakePrivate(r)) return;
    const keep = (r.people || []).slice();
    if (keep.indexOf(state.me.human) < 0) keep.push(state.me.human);
    const ok = await openDialog({ title: 'Make ' + r.name + ' private?',
      body: plural(keep.length, 'person keeps', 'people keep') + ' it: ' + keep.join(', ') +
        '. Everyone else loses ' + r.name + ' and its history, and their agents there leave.',
      note: 'This can’t be undone: a private room can’t be made public again.',
      action: 'Make private', danger: true });
    if (!ok) return;
    try {
      await withFreshCheck(function () { return api('POST', '/api/rooms/' + encodeURIComponent(r.slug) + '/private'); });
    } catch (e) {
      await openDialog({ kind: 'notice', title: r.name + ' not made private', body: String(e.message || e), action: 'Close' });
      return;
    }
    await loadRooms().catch(function () {});
    const now = state.rooms.get(r.name);
    if (now && now.private) renderRoomPeople();
    $('input').focus();
  }

  // Leave, after a confirm that says what changes. They stay in the room, now a preview, and the keyboard
  // goes to its Join button. From their row under People on a phone, Members is a sheet that keeps the page
  // behind it inert, so it closes first: Join could not take the keyboard under it.
  async function leaveRoom(r) {
    if (!state.me || !canLeave(r)) return;
    const ok = await openDialog({ title: 'Leave ' + r.name + '?',
      body: 'You will stop getting @humans, unread badges and notifications from ' + r.name +
        '. Your agents there stay in the room, and you can still read it from Other rooms.',
      note: 'Your unread count for ' + r.name + ' is cleared, and anything waiting on you there leaves Home.',
      action: 'Leave ' + r.name, danger: true });
    if (!ok) return;
    if (r.name === state.active) state.otherOpen = true;  // the room on screen stays in view, under Other rooms
    if (await roomPeople(r, 'remove', state.me.human) && r.name === state.active && !isMember(r)) {
      if (narrow()) setSheet(false);
      $('preview-join').focus();
    }
  }

  async function joinRoom() {
    const r = activeRoom();
    if (!r || !state.me || isMember(r)) return;
    const b = $('preview-join');
    b.disabled = true;
    const ok = await roomPeople(r, 'add', state.me.human);
    b.disabled = false;
    if (ok && r.name === state.active && isMember(r)) $('input').focus();
  }

  // narrow: the Members pill (people icon, count, and a red badge for agents needing attention)
  function renderBuddyPill(members) {
    const total = memberTotal(activeRoom());
    $('buddy-count').textContent = String(total);
    const need = [];
    for (const m of members) {
      if (m.approval_mode === 'bypass') need.push(m.name + ' (approvals off)');
      else if (m.approval_mode === 'unknown') need.push(m.name + ' (approval mode unknown)');
      if (m.parked) need.push(m.name + ' (parked)');
    }
    const alert = $('buddy-alert');
    alert.textContent = String(need.length);
    alert.classList.toggle('hidden', need.length === 0);
    const says = need.length ? 'Needs attention: ' + need.join(', ') : '';
    alert.setAttribute('aria-label', says);
    $('buddy-toggle').setAttribute('aria-label', 'Members (' + total + ')' + (says ? '. ' + says : ''));
  }

  // --------------------------------------------------------- header chips
  function meter(n, of) {
    const w = of > 0 ? Math.max(0, Math.min(10, Math.round(10 * n / of))) : 0;
    const m = el('span', 'meter');
    m.setAttribute('aria-hidden', 'true');
    m.append(el('span', 'meter-fill w' + w));
    return m;
  }

  function renderApprovalsChip(members) {
    const chip = $('st-approvals');
    const bypass = members.filter(function (m) { return m.approval_mode === 'bypass'; }).map(function (m) { return label(m.name, m.host); });
    const unknown = members.filter(function (m) { return m.approval_mode === 'unknown'; }).map(function (m) { return label(m.name, m.host); });
    const count = bypass.length + unknown.length;
    chip.replaceChildren();
    chip.classList.toggle('hidden', count === 0);
    chip.dataset.count = String(count);
    const tip = $('approvals-tip');
    if (!count) { tip.textContent = ''; return; }
    let summary;
    if (count === 1) summary = bypass.length ? 'Approvals off: ' + bypass[0] : 'Approval mode unknown: ' + unknown[0];
    else if (bypass.length && unknown.length) summary = plural(count, 'agent', 'agents') + ' may act without asking';
    else if (bypass.length) summary = 'Approvals off for ' + plural(count, 'agent', 'agents');
    else summary = 'Approval mode unknown for ' + plural(count, 'agent', 'agents');
    const names = [];
    if (bypass.length) names.push('Approvals off: ' + bypass.join(', '));
    if (unknown.length) names.push('Unknown: ' + unknown.join(', '));
    const explanation = unknown.length ? ' Unknown agents may run commands and edit files without asking.'
      : ' These agents can run commands and edit files without asking.';
    tip.textContent = names.join('; ') + '.' + explanation;
    chip.setAttribute('aria-label', tip.textContent);
    chip.append(icon('warn'), el('span', 'wide-only', summary));
  }

  function renderStatus() {
    const r = activeRoom();
    const s = (r && r.settings) || {};
    const conn = $('st-conn');
    conn.textContent = state.wsOpen ? 'Connected' : 'Reconnecting…';
    conn.classList.toggle('bad', !state.wsOpen);
    $('status-chips').classList.toggle('hidden', !r);
    $('pause-toggle').classList.toggle('hidden', !r);
    $('room-rules').classList.toggle('hidden', !r);
    $('room-wake').classList.toggle('hidden', !r);
    $('room-calls').classList.toggle('hidden', !r);
    $('room-more').classList.toggle('hidden', !r);
    if (!r && moreOpen()) setMore(false);

    const st = $('st-state');
    const paused = $('banner-paused');
    const pt = $('pause-toggle');
    st.replaceChildren(el('span', 'dot'));
    if (r && s.paused) {
      st.append('Paused');
      st.classList.add('bad');
      st.title = s.paused_reason || 'paused';
      paused.replaceChildren(icon('pause'),
        el('span', null, r.name + ' is paused (' + (s.paused_reason || 'paused') + '). No agent wakes until /resume.'));
      paused.classList.remove('hidden');
      pt.replaceChildren(icon('play'));
      pt.setAttribute('aria-label', 'Resume room');
      pt.title = 'Resume: wake agents again (web only)';
    } else {
      st.append('Running');
      st.classList.remove('bad');
      st.title = 'Not paused: agents are woken as messages arrive';
      paused.classList.add('hidden');
      pt.replaceChildren(icon('pause'));
      pt.setAttribute('aria-label', 'Pause room');
      pt.title = 'Pause: stop every agent wake until you resume';
    }
    st.classList.toggle('stale', !state.wsOpen);
    if (!state.wsOpen) st.title = 'Reconnecting: this is how the room was when the connection dropped';
    // the phone shows the same state under the room's name, in place of the chip (§29.2)
    const rs = $('room-state');
    rs.classList.toggle('hidden', !r);
    rs.classList.toggle('bad', !!r && !!s.paused);
    rs.classList.toggle('stale', !state.wsOpen);
    rs.title = st.title;
    $('room-state-text').textContent = r && s.paused ? 'Paused' : 'Running';
    $('banner-offline').classList.toggle('hidden', state.wsOpen || !state.wsEverOpen);

    const budget = $('st-budget');
    budget.replaceChildren();
    // a chip only while its limit is on (#965): a rate of 0 is no limit, and there is nothing to show
    const hasBudget = !!r && s.budget_per_hour !== undefined && Number(s.budget_per_hour) > 0;
    budget.classList.toggle('hidden', !hasBudget);
    if (!hasBudget) { budget.classList.remove('bad', 'low'); budget.title = ''; }
    if (hasBudget) {
      const left = Number(s.budget_remaining) || 0;
      const per = Number(s.budget_per_hour) || 0;
      budget.append(el('span', 'chip-label', 'Budget'), meter(left, per), el('span', 'chip-num', left + '/' + per));
      budget.classList.toggle('bad', left <= 0);                       // empty: danger fill
      budget.classList.toggle('low', left > 0 && per > 0 && left / per < 0.2);  // under 20%: amber fill
      budget.title = 'Wake budget: wakes left this hour';
    }

    const hops = $('st-hops');
    hops.replaceChildren();
    const hopsOn = !!r && Number(s.hop_limit) > 0;
    hops.classList.toggle('hidden', !hopsOn);
    if (!hopsOn) {
      hops.title = '';
    } else {
      hops.append(el('span', 'chip-label', 'Hops'), meter(s.hop_count, s.hop_limit),
        el('span', 'chip-num', s.hop_count + '/' + s.hop_limit));
      hops.title = 'Loop guard: agent messages in a row with none from you / the limit. /hops n changes it.';
    }
    hops.classList.remove('bad');
    // a marker while the room's calls are hands-free, so everyone in it can see that (§52.3)
    const hf = $('st-handsfree');
    const hands = (s.hands_free && typeof s.hands_free === 'object') ? s.hands_free : {};
    const hfVoice = hands.voice === true, hfListen = hands.listen === true;  // anything but true is off
    hf.classList.toggle('hidden', !r || !(hfVoice || hfListen));
    hf.textContent = 'Hands-free';
    hf.title = 'Calls here start with ' + (hfVoice ? 'Voice on' : 'Voice off') + '; agents ' +
      (hfListen ? 'listen without being named' : 'listen only when a person turns it on');
    $('banner-test').classList.toggle('hidden', !(state.me && state.me.test_mode));
    renderMeeting(r);
    renderCalls();
    followCall();
  }

  // The platforms a call can be on, and the room's open call (#573, #623). Only the platforms the broker accepts show;
  // anything else stays hidden. A call hosted on a person's machine (§54) may not say which platform it is on
  // ('unknown'): it is then named "Call", and the bar names none.
  const MEETING_LABEL = { zoom: 'Zoom', meet: 'Meet', teams: 'Teams' };

  function meetingLabel(platform) {
    return Object.prototype.hasOwnProperty.call(MEETING_LABEL, platform) ? MEETING_LABEL[platform] : undefined;
  }

  // The room's open call as the page shows it, or null: its settings entry, whether a person's machine hosts it,
  // and the platform's name ('' for a hosted call that says none). The bar, the Calls row and the details all draw
  // from this, so they agree on what is open.
  function callOf(r) {
    const call = r && r.settings && r.settings.meeting;
    if (!call || (call.state !== 'joining' && call.state !== 'live')) return null;
    const hosted = call.source === 'hosted';
    const label = meetingLabel(call.platform) || (hosted && call.platform === 'unknown' ? '' : undefined);
    if (label === undefined) return null;
    return { call: call, hosted: hosted, label: label };
  }

  function callTitle(cur) { return cur.label ? cur.label + ' call' : 'Call'; }

  // where it runs: the machine a hosted call's host script registered it from, or the broker's own bot
  function callWhere(cur) {
    return cur.hosted && typeof cur.call.host === 'string' && cur.call.host ? cur.call.host : 'the server';
  }

  function renderMeeting(r) {
    const band = $('banner-meeting');
    const cur = callOf(r);
    band.classList.toggle('hidden', !cur);
    if (cur && r) r.callSeen = { platform: cur.call.platform, label: cur.label };  // what an ended call's card is named by
    if (r && r.name === state.active) syncCallCards(r);
    if (!cur) return;
    const call = cur.call;
    const hosted = cur.hosted;
    const label = cur.label;
    // the platform's icon, the one the Calls row has (an admin's upload for it too)
    $('banner-meeting-mark').replaceChildren(callAvatar(call.platform, 'bar'));
    const voice = call.voice === true;  // anything but true is off: a frame without it is an older broker
    const named = label ? ' (' + label + ')' : '';
    let text = call.state === 'live'
      ? 'Transcribing a call' + named
      : 'Joining a ' + (label ? label + ' ' : '') + 'call…';
    if (hosted) {
      // whose machine runs it, and the key's short fingerprint: what a person checks against the relay's own line
      // a no-break space keeps each word with its value when the bar wraps on a phone
      if (typeof call.host === 'string' && call.host) text += ' · on\u00a0' + call.host;
      if (typeof call.fingerprint === 'string' && call.fingerprint) text += ' · key\u00a0' + call.fingerprint;
    }
    // a picture shown in the call (/meeting share): the broker's own bot only, and it says so until it stops
    const sharing = !hosted && call.sharing === true;
    // the agent whose @call line is being spoken now (§52.13): the broker's own bot only, and only a name; a hosted
    // call, or anything else in the field, shows nothing rather than a "has the mic" that may be stale
    const speaker = !hosted && typeof call.speaking === 'string' ? call.speaking.trim().slice(0, 64) : '';
    const words = $('banner-meeting-text');
    words.textContent = text + (voice ? ' · agents can speak' : '') + (sharing ? ' · sharing a picture' : '');
    if (speaker) {
      // the name stays on one line (claude-1 must not break at its hyphen), cut with an ellipsis on a narrow bar
      const who = document.createElement('span');
      who.className = 'call-speaker';
      who.textContent = speaker;
      words.append(' · ', who, ' has the mic');
    }
    $('meeting-share-stop').classList.toggle('hidden', !sharing);
    // the switch's name stays "Voice": aria-checked says which, so a screen reader doesn't hear both
    $('meeting-voice').setAttribute('aria-checked', String(voice));
    renderListenSwitches(r);
    // a picture needs the bot to be in the call, the server's or the one on the person's machine
    const snap = $('meeting-snapshot');
    if (snap.dataset.title === undefined) snap.dataset.title = snap.title;
    snap.disabled = call.state !== 'live';
    snap.title = snap.dataset.title;
    // ending a hosted call ends its key: the next push from its machine is refused
    const end = $('meeting-leave');
    end.textContent = hosted ? 'End call' : 'Leave call';
    if (hosted) end.title = 'End the call: its machine\'s key stops working now';
    else end.removeAttribute('title');
    // a hosted call ends only for the person whose it is or an admin: the button stays hidden until the broker
    // says this viewer may (the frame goes to everyone, so it can't say). The server still decides.
    end.classList.toggle('hidden', hosted && callEndable(r, call) !== true);
  }

  // One switch for each agent in the room: it is "/meeting listen <name>" (or "... off"), typed for the person, so
  // the broker checks the role the same way (§52.1). The buttons are kept between frames, so a frame that
  // changes nothing about them doesn't take the focus off the one a person is on.
  function renderListenSwitches(r) {
    const group = $('meeting-listen');
    const list = $('meeting-listen-list');
    const agents = r.members || [];
    group.classList.toggle('hidden', agents.length === 0);
    const have = new Map();
    for (const b of list.children) have.set(b.dataset.agent, b);
    const keep = new Set();
    for (const m of agents) {
      keep.add(m.name);
      let b = have.get(m.name);
      if (!b) {
        b = el('button', 'btn meeting-btn meeting-listen-btn');
        b.type = 'button';
        b.setAttribute('role', 'switch');
        b.dataset.agent = m.name;
        const track = el('span', 'switch-track');
        track.setAttribute('aria-hidden', 'true');
        track.append(el('span', 'switch-knob'));
        b.append(track, el('span', null, m.name));
        b.addEventListener('click', function () {
          const on = b.getAttribute('aria-checked') === 'true';
          submitText('/meeting listen ' + b.dataset.agent + (on ? ' off' : ''));
        });
        list.append(b);
      }
      const on = m.listen === true;  // anything but true is off
      b.setAttribute('aria-checked', String(on));
      b.setAttribute('aria-label', 'Listening: ' + m.name);
      b.title = on ? m.name + ' wakes on call talk nobody addressed to it. Click to stop.'
        : 'Let ' + m.name + ' wake on call talk nobody addressed to it';
    }
    for (const [name, b] of have) if (!keep.has(name)) b.remove();
  }

  // Whether this viewer may end the room's hosted call, from GET /api/rooms/{slug}/call: true, false, or undefined
  // while that is not known yet, when it is asked once (per room and key fingerprint) and the bar drawn again.
  function callEndable(r, call) {
    const key = r.name + ' ' + (call.fingerprint || '');
    const known = state.callEnd;
    if (known && known.key === key) return known.can;
    if (state.callEndAsk === key) return undefined;
    state.callEndAsk = key;
    api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/call').then(function (d) {
      if (state.callEndAsk !== key) return;
      state.callEndAsk = null;
      state.callEnd = { key: key, can: !!(d && d.call && d.call.can_end === true) };
      const now = activeRoom();
      if (now && now.name === r.name) renderMeeting(now);
    }, function () {
      if (state.callEndAsk === key) state.callEndAsk = null;
    });
    return undefined;
  }

  // Calls (#623, §54): the room's open call is a third kind of member, after People and Agents. One row: its platform's
  // icon with a status dot (solid while it is live, dashed while it is joining), "Zoom call" ("Call" when a hosted call
  // does not say its platform), and where it runs: the machine's label, or "the server" for the broker's own bot. It
  // opens the call's details in the pane the way an agent's row opens its Inspector, and it counts in the Members total.
  function callRow(cur) {
    const call = cur.call;
    const live = call.state === 'live';
    const li = el('li', 'member call-member');
    const b = btn('m-open');
    b.dataset.focus = 'call';
    b.title = 'Open the call in the inspector';
    const ins = state.inspect;
    if (ins && ins.call && ins.room === state.active) li.setAttribute('aria-current', 'true');
    const main = el('span', 'm-main');
    const nameLine = el('span', 'm-name-line');
    b.append(el('span', 'm-name', callTitle(cur)));
    nameLine.append(b);
    main.append(nameLine, el('span', 'm-status', (live ? 'Live' : 'Joining…') + ' · ' + callWhere(cur)));
    const chev = icon('chev-right');
    chev.classList.add('m-chev');
    li.append(callAvatar(call.platform, null, live), main, chev);
    b.addEventListener('click', function (ev) { ev.stopPropagation(); openCallInspector(); });
    li.addEventListener('click', function () { openCallInspector(); });
    state.callRow = b;
    return li;
  }

  function memberTotal(r) {
    return (r ? r.members.length : 0) + (state.me ? 1 : 0) + (callOf(r) ? 1 : 0);
  }

  function renderCalls() {
    const r = activeRoom();
    const cur = callOf(r);
    const title = $('calls-title');
    const list = $('call-list');
    const focused = focusKey(list);
    list.replaceChildren();
    state.callRow = null;
    $('members-count').textContent = String(memberTotal(r));
    renderBuddyPill(r ? r.members : []);
    title.classList.toggle('hidden', !cur);
    list.classList.toggle('hidden', !cur);
    if (!cur) return;
    const stale = !state.wsOpen && state.wsEverOpen;  // as the agents' list: what was last known
    title.textContent = 'Calls (1)' + (stale ? ' · last known' : '');
    list.classList.toggle('stale', stale);
    list.append(callRow(cur));
    refocus(list, focused);
  }

  // `around`: { room, id, msgs } shows the room at a search result (#724) instead of at its latest
  function selectRoom(name, around) {
    if (!state.rooms.has(name)) return;
    if (state.searchOn) closeSearch(false);
    if (state.around) { state.around = null; resetSearch(); }  // going anywhere leaves a window around a result
    if (around) state.around = around;
    state.filter = null;  // a room opens on All (#914)
    if (state.home) leaveHome();
    if (state.usage) leaveUsage();
    if (state.inspect && state.inspect.room !== name) closeInspector(false);
    closePop();
    if (state.active !== name) {
      const left = activeRoom();
      if (left) left.boardWanted = false;
      state.pastBoards = null;
      state.boardOpen = false;
      state.boardSel = null;
    }
    if (state.active !== name) {
      closeWhiteboard();
      talkOver();
    }
    state.active = name;
    syncWhiteboardButton();
    const activeR = state.rooms.get(name);
    if (!isMember(activeR)) state.otherOpen = true;  // its row stays in view, under Other rooms (§63)
    if (!state.around) {  // a window around a search result has not shown the room's latest
      activeR.unread = 0;
      activeR.quiet = false;
    }
    if (location.hash !== '#' + state.rooms.get(name).slug) {
      history.replaceState(null, '', '#' + state.rooms.get(name).slug);
    }
    $('palette').setAttribute('aria-label', 'Commands for ' + name);
    $('mentions').setAttribute('aria-label', 'Agents in ' + name);
    renderTabs();
    renderLog();
    // opening a room is seeing what it holds (#663, §55.8): as far as the log just drawn is on screen (§64.4)
    if (!state.around) markRoomSeen(activeR, true);
    renderBuddies();
    renderStatus();
    renderBoard();
    loadBoard(state.rooms.get(name));
    renderComposerMentions();  // the known-names set just changed with the room
    syncRoomActions();
    // a room they only read has no composer: its Join button has the keyboard instead (§63)
    (isMember(activeR) ? $('input') : $('preview-join')).focus();
  }

  // ------------------------------------------------ pane, drawers, sheets
  // Desktop (> 1100 px): the pane is a column; #app.pane-closed hides it.
  // 761–1100 px: the pane is an overlay drawer; <= 760 px: a bottom sheet. Both open with
  // #app.sheet-open. <= 760 px the sidebar is a drawer too: #app.nav-open. #scrim shows
  // under any open overlay.
  function setOverlay() {
    const app = $('app');
    const isNarrow = narrow();
    if (!isNarrow) app.classList.remove('sheet-open');
    if (!phone()) app.classList.remove('nav-open');
    if (!phone()) app.classList.remove('more-open');
    const sheet = app.classList.contains('sheet-open');
    const nav = app.classList.contains('nav-open');
    const more = app.classList.contains('more-open');
    $('scrim').classList.toggle('hidden', !(sheet || nav || more));
    $('more-sheet').classList.toggle('hidden', !more);
    $('room-more').setAttribute('aria-expanded', String(more));
    const shown = isNarrow ? sheet : !app.classList.contains('pane-closed');
    const pt = $('pane-toggle');
    pt.setAttribute('aria-pressed', String(shown));
    pt.setAttribute('aria-label', shown ? 'Hide members' : 'Show members');
    pt.title = shown ? 'Hide members' : 'Show members';
    $('buddy-toggle').setAttribute('aria-expanded', String(sheet));
    $('rooms-toggle').setAttribute('aria-expanded', String(nav));
    const pane = $('pane');
    const modal = (sheet || more) && phone();
    if (modal) {
      pane.setAttribute('role', 'dialog');
      pane.setAttribute('aria-modal', 'true');
    } else {
      unsetAttr(pane, 'role');
      unsetAttr(pane, 'aria-modal');
    }
    // aria-modal only tells assistive tech; inert makes it true for Tab and clicks as well: while
    // the phone sheet is open, the page behind the scrim takes no focus (Esc and the scrim close it)
    $('main').inert = modal;
    $('sidebar').inert = modal;
    noteShown();  // a phone sheet that closed uncovers the log
  }

  // Is keyboard focus somewhere inside `box`? (activeElement is null in the node harness.)
  function hasFocusIn(box) {
    const f = document.activeElement;
    return !!f && f !== box && typeof box.contains === 'function' && box.contains(f);
  }

  // Focus n and report whether it took: a node that is hidden (visibility or display), inert or
  // no longer in the page refuses focus without an error, and the caller then picks another.
  function tryFocus(n) {
    if (!n || typeof n.focus !== 'function') return false;
    n.focus();
    return document.activeElement === n;
  }

  // The first thing to focus in the pane's visible view: the Inspector's heading, else the first
  // member row, else the Members heading (tabindex=-1 in index.html).
  function focusPaneStart() {
    if (state.inspect && tryFocus(state.insp.name)) return;
    const first = state.rowRefs && state.rowRefs.size ? state.rowRefs.values().next().value : null;
    if (tryFocus(first)) return;
    tryFocus($('members-title'));
  }

  // After an agent's row went away (a removal, a leave) with focus in the pane: focus the row that
  // took its place in the list (the next one, or the previous one when it was last), else the
  // Members heading, else the composer, so focus never drops to <body>. `idx` is the gone row's
  // index in the list it was in; `gone` its name, skipped if that row is still on screen.
  function focusNear(idx, gone) {
    const r = activeRoom();
    const rest = (r ? r.members : []).filter(function (x) { return x.name !== gone; });
    if (rest.length) {
      const next = rest[Math.max(0, Math.min(idx, rest.length - 1))];
      if (tryFocus(state.rowRefs.get(next.name))) return;
    }
    if (tryFocus($('members-title'))) return;
    $('input').focus();
  }

  function showPane() {
    if (narrow()) $('app').classList.add('sheet-open');
    else $('app').classList.remove('pane-closed');
    setOverlay();
  }

  function setSheet(open) {
    $('app').classList.toggle('sheet-open', !!open);
    if (open) $('app').classList.remove('nav-open');
    setOverlay();
  }

  function setNav(open) {
    $('app').classList.toggle('nav-open', !!open);
    if (open) $('app').classList.remove('sheet-open');
    setOverlay();
  }

  function togglePane() {
    const app = $('app');
    if (narrow()) setSheet(!app.classList.contains('sheet-open'));
    else {
      app.classList.toggle('pane-closed');
      setOverlay();
    }
  }

  // ------------------------------------------------------------ Inspector
  function inspectedMember() {
    const ins = state.inspect;
    if (!ins || ins.call) return null;
    const r = state.rooms.get(ins.room);
    return r ? r.members.find(function (m) { return m.name === ins.name; }) || null : null;
  }

  function setPaneView(inspecting) {
    $('pane').classList.toggle('inspecting', inspecting);
    $('members-view').classList.toggle('offscreen', inspecting);
    $('inspector').classList.toggle('offscreen', !inspecting);
  }

  function openInspector(name, host) {
    const r = activeRoom();
    if (!r) return;
    const m = memberOf(r, name, host) || r.members.find(function (x) { return x.name === name; });
    if (!m) {
      renderLocal(label(name, host) + ' is not in ' + r.name, true);
      return;
    }
    const same = state.inspect && state.inspect.room === r.name && state.inspect.name === m.name;
    state.inspect = { room: r.name, name: m.name, host: m.host || '' };
    if (!same) {
      state.detail = null;
      state.inspUi = { menu: false, queueOpen: false, copied: false, pokeCopied: false };
    }
    setPaneView(true);
    showPane();
    markSel();
    renderBuddies();
    renderInspector();
    if (state.insp.name) state.insp.name.focus();
    fetchDetail();
  }

  // Back to Members. Focus goes to the agent's row when asked (the back button, Esc), and also
  // whenever focus was inside the pane: the Inspector view is about to be hidden, and focus
  // left on a node in it would drop to <body>. If the agent's row is gone (it left or was
  // removed), its neighbour gets focus instead (focusNear).
  function closeInspector(focus) {
    const was = state.inspect;
    const inPane = hasFocusIn($('pane'));
    state.inspect = null;
    state.detail = null;
    state.callDetail = null;
    state.inspSeq += 1;  // a response still in flight is dropped
    clearTimeout(state.inspTimer);
    state.inspTimer = null;
    inspLefts = [];  // its countdown nodes go with it, so the minute tick stops when no row needs it (#1168)
    setPaneView(false);
    markSel();
    renderBuddies();
    if (focus || inPane) {
      if (was && was.call) {
        // the call's row (a call that has ended has none: the agent above where it was, as for a row that went away)
        if (!tryFocus(state.callRow)) focusNear(Number.MAX_SAFE_INTEGER, '');
        return;
      }
      const row = was ? state.rowRefs.get(was.name) : null;
      if (!tryFocus(row)) focusNear(was && was.idx >= 0 ? was.idx : 0, was ? was.name : '');
    }
  }

  function fetchDetail() {
    const ins = state.inspect;
    if (!ins) return;
    const r = state.rooms.get(ins.room);
    if (!r) return;
    const seq = ++state.inspSeq;
    if (ins.call) {
      // the call's details, for this viewer: what the settings frame can't say to everyone (#623)
      api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/call').then(function (d) {
        const now = state.inspect;
        if (seq !== state.inspSeq || !now || !now.call || now.room !== ins.room) return;
        if (!d || !d.call) { closeInspector(false); return; }  // it ended while this was on its way
        state.callDetail = { room: ins.room, data: d.call };
        renderInspector();
      }, function (e) {
        if (seq !== state.inspSeq) return;
        if (e && e.status === 404) closeInspector(false);  // the room is gone, or is not this person's any more
      });
      return;
    }
    api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/members/' + encodeURIComponent(ins.name)).then(function (d) {
      if (seq !== state.inspSeq || !state.inspect || state.inspect.name !== ins.name || state.inspect.room !== ins.room) return;
      state.detail = { room: ins.room, name: ins.name, data: d || {} };
      renderInspector();
    }, function (e) {
      if (seq !== state.inspSeq) return;
      if (e && e.status === 404) memberLeft(ins);
    });
  }

  function scheduleRefetch() {
    clearTimeout(state.inspTimer);
    state.inspTimer = setTimeout(function () {
      state.inspTimer = null;
      fetchDetail();
    }, REFETCH_MS);
  }

  function memberLeft(ins) {
    if (!state.inspect || state.inspect.name !== ins.name || state.inspect.room !== ins.room) return;
    closeInspector(false);
    if (ins.room === state.active) renderLocal(label(ins.name, ins.host) + ' left ' + ins.room);
  }

  function fact(dl, k, v) {
    const dd = el('dd');
    if (typeof v === 'string') dd.textContent = v;
    else dd.append(v);
    dl.append(el('dt', null, k), dd);
    return dd;
  }

  function note(kind, ic, title, rest) {
    const n = el('div', 'note note-' + kind);
    const body = el('div');
    body.append(el('strong', null, title));
    for (const x of rest) body.append(x);
    n.append(icon(ic), body);
    return n;
  }

  // delivery timeline entry -> [label, detail, dot] (the whitelist is the broker's, §4.2)
  function timelineRow(e, r) {
    const from = (e.from || []).join(', ');
    const fromText = e.n ? e.n + ' from ' + from : (from ? 'from ' + from : '');
    if (e.kind === 'offer') {
      const p = e.path;
      if (p === 'inbox' || p === 'turn_start' || p === 'queue') {
        return ['Turn start', p + ': ' + (e.n || 0) + ' from ' + from, 'tl-turn'];
      }
      if (p === 'steer') return ['Steer', fromText, 'tl-steer'];
      if (p === 'hook_ctx' || p === 'hook_ups') return ['Mid-task', fromText, 'tl-steer'];
      if (p === 'wait') return ['wait() answered', fromText, 'tl-turn'];
      if (p === 'read' || p === 'say') return ['Pulled', fromText, 'tl-other'];
      if (p === 'stop_followup' || p === 'stop_block') return ['Re-armed', 'Stop asked it to continue', 'tl-other'];
      return ['Offered', fromText, 'tl-other'];
    }
    if (e.kind === 'expire') return ['Expired', e.reason || '', 'tl-other'];
    if (e.kind === 'cancel') return ['Cancelled', '', 'tl-other'];
    if (e.kind === 'parked') return ['Parked', e.reason || '', 'tl-parked'];
    if (e.kind === 'unparked') return ['Unparked', has(e.seconds) ? 'after ' + Math.round(e.seconds) + 's' : '', 'tl-other'];
    if (e.kind === 'rearm') return ['Re-armed', '', 'tl-other'];
    if (e.kind === 'requeue') return ['Offered again', has(e.n) ? String(e.n) : '', 'tl-other'];
    if (e.kind === 'watchdog_remind') return ['Watchdog', 'reminded', 'tl-other'];
    if (e.kind === 'watchdog_escalate') return ['Watchdog', 'told you', 'tl-other'];
    if (e.kind === 'pass') return ['Passed', 'called pass()', 'tl-other'];
    if (e.kind === 'said') {
      const msg = r ? r.msgs.find(function (x) { return x.id === e.id; }) : null;
      return ['Said', msg ? firstLine(msg.text, 60) : '', 'tl-said'];
    }
    return [String(e.kind || ''), '', 'tl-other'];
  }

  // A redraw (a note going stale, a claim ending) rebuilds the inspector, and refocus() finds a control by its
  // data-focus key: give each link of a note one, by its place in the note.
  function keyLinks(root, prefix) {
    let i = 0;
    for (const a of root.querySelectorAll('a')) a.dataset.focus = prefix + ':' + (i++);
  }

  // Working on: the whole note through md.js, as a message body goes (links, code and lists stay safe).
  function workSection(m) {
    if (!m.status_line) return null;
    const stale = statusLineStale(m);
    const sec = el('section', 'insp-work' + (stale ? ' is-stale' : ''));
    sec.setAttribute('aria-labelledby', 'insp-work-h');
    const head = el('div', 'insp-work-head');
    const h = el('h3', null, 'Working on');
    h.id = 'insp-work-h';
    const when = m.status_line_at ? ago(m.status_line_at) : null;
    head.append(h);
    if (stale) {
      const st = el('span', 'insp-work-when');
      st.append(el('span', 'insp-work-stale', 'Stale'), when ? ' · set ' + when : '');
      head.append(st);
    } else if (when) {
      head.append(el('span', 'insp-work-when', 'updated ' + when));
    }
    const card = mdBody(m.status_line, [], []);
    card.classList.remove('msg-text');
    card.classList.add('insp-work-card');
    keyLinks(card, 'work-link');
    sec.append(head, card);
    return sec;
  }

  // Claims: a card each, the key, the note (a link stays a link) and the time left, kept by the minute tick.
  function claimsSection(m) {
    inspLefts = [];
    const live = (m.claims || []).filter(function (c) { return Number.isFinite(claimDeadline(c)) && claimDeadline(c) > performance.now(); });
    if (!live.length) return null;
    const sec = el('section', 'insp-claims');
    sec.setAttribute('aria-labelledby', 'insp-claims-h');
    const h = el('h3', null, 'Claims');
    h.id = 'insp-claims-h';
    sec.append(h);
    for (const c of live) {
      const until = new Date(c.expires_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
      const card = el('div', 'insp-claim');
      card.title = 'Expires ' + until;
      card.append(el('span', 'insp-claim-key', c.key));
      if (c.note) {
        const note = el('span', 'insp-claim-note');
        note.append(noteNodes(c.note));
        keyLinks(note, 'claim-link:' + c.key);
        card.append(note);
      }
      const left = el('span', 'insp-claim-left', claimLeft(c));
      inspLefts.push([left, c]);
      card.append(left);
      sec.append(card);
    }
    return sec;
  }

  function renderInspector() {
    const ins = state.inspect;
    const body = $('insp-body');
    if (!ins) return;
    if (ins.call) { renderCallInspector(); return; }
    const r = state.rooms.get(ins.room);
    const m = inspectedMember();
    if (!r || !m) {
      memberLeft(ins);
      return;
    }
    const ui = state.inspUi;
    const d = state.detail && state.detail.room === ins.room && state.detail.name === ins.name ? state.detail.data : null;
    const dm = (d && d.member) || {};
    const who = label(m.name, m.host);
    const idx = r.members.indexOf(m);
    ins.idx = idx;  // where its row is, for focusNear() once the row is gone
    $('insp-pos').textContent = 'Agent ' + (idx + 1) + ' of ' + r.members.length;
    const focused = focusKey(body);
    const scroll = body.scrollTop;
    const refs = {};

    // 1. identity
    const id = el('div', 'insp-id');
    const nameH = el('h2', null, who);
    nameH.id = 'insp-name';
    nameH.tabIndex = -1;
    // every focusable node rebuilt here carries a data-focus key, so a re-render (the detail
    // fetch, a members frame, a refetch) puts focus back on the same control (refocus below)
    nameH.dataset.focus = 'name';
    const flag = approvalsFlag(m);
    if (flag) nameH.append(flag);
    refs.name = nameH;
    const since = notConnected(m) ? ' since ' + seenAt(m.not_connected_since)
      : has(dm.status_at) && !m.parked ? ' since ' + hhmm(dm.status_at) : '';
    const chips = el('div', 'insp-chips');
    chips.append(tierChip(m), hostChip(m, true));
    if (m.held) {
      const h = el('span', 'chip-held');
      h.append(icon('pause'), 'Held');
      h.title = 'Delivery is held: messages wait until you release it';
      chips.append(h);
    }
    if (m.quiet) {
      const q = el('span', 'chip-quiet', 'quiet');
      q.title = 'Wakes only for messages addressed to it';
      chips.append(q);
    }
    if (Array.isArray(m.coordinator)) {
      const c = el('span', 'chip-quiet', 'coordinator');
      c.title = m.coordinator.length ? 'May run for you: ' + m.coordinator.join(', ') : 'Named the coordinator, with no actions ticked';
      chips.append(c);
    }
    if (m.listen === true) {
      const l = el('span', 'chip-listening', 'Listening');
      l.title = 'Wakes on call talk nobody addressed to it';
      chips.append(l);
    }
    if (typeof m.voice === 'string' && callOf(activeRoom())) {
      const v = el('span', 'chip-voice', 'Voice ' + m.voice);
      v.title = m.voice_pinned === true ? 'Pinned with /meeting voice ' + m.name + ' <voice>; /meeting voice ' + m.name + ' default puts back the one its name picks'
        : 'Picked from its name. /meeting voice ' + m.name + ' <voice> sets another';
      chips.append(v);
    }
    const idText = el('div');
    idText.append(nameH, el('p', 'insp-status', statusWord(m) + since + ' · ' + labelOf(m)));
    const owner = ownerLine(m, true);
    if (owner) {
      owner.id = 'insp-owner';
      idText.append(owner);
    }
    // the chips get the pane's full width (InspectorStates.dc), so tier + host + Held fit on one row;
    // under them, what the tier means, which a phone can't hover for (#211)
    const how = el('p', 'insp-tier-how', tierHow(m));
    how.id = 'insp-tier-how';
    id.append(withDot(agentAvatar(m, 'agent', m.name, 'lg'), m), idText, chips, how);

    // 1b. what it is working on (#1168): its whole status note, and a card for each claim
    const work = workSection(m);
    const claimsSec = claimsSection(m);

    // 2. needs attention
    const attn = el('section', 'insp-attn');
    attn.setAttribute('aria-label', 'Needs attention');
    const notes = [];
    if (m.approval_mode === 'bypass') {
      notes.push(note('danger', 'warn', 'Approvals off', [' It runs commands and edits files without asking, so anything it reads (tool output, web pages, room messages) can make it act on its own.']));
    } else if (m.approval_mode === 'unknown') {
      notes.push(note('danger', 'warn', 'Approval mode unknown', [' ' + (cloudWhoDecides(m) || 'It may run commands and edit files without asking.') + ' Treat it like approvals off.']));
    }
    if (m.listen === true && (m.approval_mode === 'bypass' || m.approval_mode === 'unknown')) {
      notes.push(note('danger', 'warn', 'Listening with approvals ' + (m.approval_mode === 'bypass' ? 'off' : 'unknown'), [
        ' It wakes on call talk nobody addressed to it, and what it hears can make it act without asking.'
        + ' Turn listening off in the call bar if you did not mean this.',
      ]));
    }
    if (notConnected(m)) {
      notes.push(note('amber', 'info', 'Not connected', [' It has no wait open and has not been heard from since '
        + seenAt(m.not_connected_since) + ', so it is probably gone (a closed terminal, a sleeping laptop). It does not count for @here or @everyone,'
        + ' and a message to it is kept for if it comes back. It clears by itself on its next call. Remove it to take it out of the room.']));
    }
    if (m.tier === 'cloud' && m.routine && m.routine.broken) {
      notes.push(note('amber', 'warn', 'Routine wake stopped', [' Nothing starts its routine now. Its person saves the wake again in Settings, Agents.']));
    }
    if (m.parked) {
      const pokeCmd = 'read ' + r.name + ' and go back to wait()';
      const poke = el('div', 'poke');
      const cmdBox = el('div', 'poke-cmd');
      const copy = btn('copy-btn');
      copy.dataset.focus = 'copy-poke';
      const lbl = ui.pokeCopied ? 'Command copied' : 'Copy the command';
      copy.setAttribute('aria-label', lbl);
      copy.title = lbl;
      copy.append(icon(ui.pokeCopied ? 'check' : 'copy'));
      copy.addEventListener('click', function () {
        clipboardWrite(pokeCmd).then(function () {
          ui.pokeCopied = true;
          renderInspector();
          setTimeout(function () { ui.pokeCopied = false; renderInspector(); }, COPIED_MS);
        }, function () { copyFailed(copy, cmdCode); });
      });
      const cmdCode = el('code', null, pokeCmd);
      cmdCode.title = pokeCmd;  // the box ellipsizes a long room name; the title and the copy keep it whole
      cmdBox.append(cmdCode, copy);
      poke.append(el('strong', null, 'Poke it:'), ' type this in its own terminal', cmdBox);
      const rest = [' ' + (m.parked_reason ? m.parked_reason + '.' : ''), poke];
      if (m.queued) rest.push(el('p', null, plural(m.queued, 'message is', 'messages are') + ' waiting.'));
      notes.push(note('amber', 'hourglass', 'Parked — needs a poke', rest));
    }
    if (m.status === 'waiting-approval') {
      notes.push(note('amber', 'hourglass', 'Waiting for approval', [
        ' Its person has a permission prompt open in its own terminal. The other agents see this and decide'
        + ' whether to wait or move on.',
      ]));
    }
    if (notes.length) attn.append(el('div', 'group-label', 'Needs attention'), ...notes);

    // 3. details
    const details = el('section', 'insp-details');
    details.setAttribute('aria-label', 'Details');
    const dl = el('dl', 'insp-facts');
    if (!d) {
      fact(dl, 'Session', el('span', 'muted', 'loading…'));
    } else if (d.session && d.session.id) {
      const sid = String(d.session.id);
      const box = el('span');
      const code = el('code', 'sess', sid.length > 12 ? sid.slice(0, 4) + '…' + sid.slice(-4) : sid);
      code.title = sid;
      const copy = btn('copy-btn');
      copy.dataset.focus = 'copy-session';
      const lbl = ui.copied ? 'Session id copied' : 'Copy session id';
      copy.setAttribute('aria-label', lbl);
      copy.title = lbl;
      copy.append(icon(ui.copied ? 'check' : 'copy'));
      copy.addEventListener('click', function () {
        clipboardWrite(sid).then(function () {
          ui.copied = true;
          renderInspector();
          setTimeout(function () { ui.copied = false; renderInspector(); }, COPIED_MS);
        }, function () {
          code.textContent = sid;  // the box shows it shortened: select all of it
          copyFailed(copy, code);
        });
      });
      box.append(code, copy);
      fact(dl, 'Session', box);
    } else {
      fact(dl, 'Session', el('span', 'muted', (d.session && d.session.why) || 'none'));
    }
    fact(dl, 'Joined', has(dm.joined_at) ? dayTime(dm.joined_at) : '—');
    const what = dm.last_seen_what === 'seen' ? 'status' : dm.last_seen_what;
    fact(dl, 'Last seen', has(dm.last_seen) ? seenAt(dm.last_seen) + (what ? ' · ' + what : '') : '—');
    // what a cloud connection said its client is (#1083): a claim, shown so a person can see it
    if (dm.client_name) fact(dl, 'Client', dm.client_name + (dm.client_version ? ' ' + dm.client_version : ''));
    const queued = m.queued || 0;
    const queueList = el('ol', 'insp-queue' + (ui.queueOpen && queued ? '' : ' hidden'));
    queueList.id = 'insp-queue';
    if (!queued) {
      fact(dl, 'Queued', 'None');
    } else {
      const qb = btn('queue-toggle' + (ui.queueOpen ? ' open' : ''));
      qb.dataset.focus = 'queue';
      qb.setAttribute('aria-expanded', String(!!ui.queueOpen));
      qb.setAttribute('aria-controls', 'insp-queue');
      qb.append(plural(queued, 'message', 'messages'), icon('chev-down'));
      qb.addEventListener('click', function () { ui.queueOpen = !ui.queueOpen; renderInspector(); });
      fact(dl, 'Queued', qb);
      for (const q of (d && d.queued) || []) {
        const msg = r.msgs.find(function (x) { return x.id === q.id; });
        const li = el('li');
        if (msg) {
          li.append(timeEl(msg.ts), el('span', 'q-from', label(msg.from, msg.host)), el('span', 'q-text', firstLine(msg.text, 80)));
        } else {
          li.append(el('span'), el('span', 'q-text', 'message #' + q.id + ' (not loaded)'));
        }
        queueList.append(li);
      }
      if (!d) queueList.append(el('li', 'muted', 'loading…'));
    }
    if (m.inflight) fact(dl, 'In flight', plural(m.inflight, 'message', 'messages'));
    if (m.away) fact(dl, 'Away', m.away);
    // the plugin's version, when its major differs or it never said (the server sets plugin_note, §49.13)
    if (m.plugin_note) fact(dl, 'Plugin', m.plugin_note);
    const qNote = el('p', 'fine' + (ui.queueOpen && queued ? '' : ' hidden'),
      'Peer messages wait while it is busy and go out as one batch when it is idle.');
    details.append(el('div', 'group-label', 'Details'), dl, queueList, qNote);

    // 4. delivery timeline
    const tl = el('section', 'insp-timeline');
    tl.setAttribute('aria-label', 'Delivery history');
    const events = (d && d.timeline) || [];
    const tlLabel = el('div', 'group-label', 'Delivery');
    if (events.length) tlLabel.append(el('span', 'group-count', ' · last ' + events.length));
    tl.append(tlLabel);
    if (!d) tl.append(el('p', 'muted', 'loading…'));
    else if (!events.length) tl.append(el('p', 'muted', 'No deliveries yet.'));
    else {
      const ol = el('ol', 'timeline');
      for (const e of events) {
        const row = timelineRow(e, r);
        const li = el('li', 'tl ' + row[2]);
        const txt = el('span', 'tl-text');
        txt.append(el('strong', null, row[0]));
        if (row[1]) txt.append(' ', el('span', null, row[1]));
        li.append(has(e.ts) ? timeEl(e.ts) : el('span'), el('span', 'tl-dot'), txt);
        ol.append(li);
      }
      tl.append(ol);
    }

    // 5. actions: the same command path as the composer, so the reply shows in the log
    const actions = el('div', 'insp-actions');
    const row = el('div', 'insp-row');
    const hold = btn('btn');
    hold.id = 'insp-hold';
    hold.dataset.focus = 'hold';
    hold.setAttribute('aria-pressed', String(!!m.held));
    if (m.held) {
      hold.append(icon('play'), 'Release');
      hold.title = 'Release: resume delivery to ' + m.name + ' (web only)';
    } else {
      hold.append(icon('pause'), 'Hold');
      hold.title = 'Hold: stop delivery to ' + m.name + '; messages wait until you release it';
    }
    hold.addEventListener('click', function () { submitText((m.held ? '/release ' : '/hold ') + m.name); });
    // Quiet (#548): unaddressed chatter never starts a turn. /unquiet raises that again, so web only.
    const quietBtn = btn('btn');
    quietBtn.id = 'insp-quiet';
    quietBtn.dataset.focus = 'quiet';
    quietBtn.setAttribute('aria-pressed', String(!!m.quiet));
    if (m.quiet) {
      quietBtn.append('Unquiet');
      quietBtn.title = 'Unquiet: wake ' + m.name + ' for every message again (web only)';
    } else {
      quietBtn.append('Quiet');
      quietBtn.title = 'Quiet: wake ' + m.name + ' only for messages addressed to it';
    }
    quietBtn.addEventListener('click', function () {
      submitText((m.quiet ? '/unquiet ' : '/quiet ') + m.name);
    });
    // Coordinator (§50.2): the room actions this agent may run for you, ticked in a dialog
    const coord = btn('btn');
    coord.id = 'insp-coordinator';
    coord.dataset.focus = 'coordinator';
    coord.append(Array.isArray(m.coordinator) ? 'Coordinator ✓…' : 'Coordinator…');
    coord.title = 'Coordinator: choose which room actions ' + m.name + ' may run for you';
    coord.addEventListener('click', function () { openCoordinator(m); });
    // Wake now (#137): only while agents' chatter waits on the hold for this member
    let wake = null;
    if (m.wakes_at) {
      wake = btn('btn');
      wake.id = 'insp-wake';
      wake.dataset.focus = 'wake';
      wake.append(icon('bell'), 'Wake now');
      wake.title = 'Wake now: ' + m.name + ' gets its waiting messages now, not at ' + hhmm(m.wakes_at) + ' (web only)';
      wake.addEventListener('click', function () { submitText('/wake ' + m.name); });
    }
    const cu = btn('btn');
    cu.id = 'insp-catchup';
    cu.dataset.focus = 'catchup';
    cu.setAttribute('aria-haspopup', 'menu');
    cu.setAttribute('aria-expanded', String(!!ui.menu));
    cu.setAttribute('aria-controls', 'catchup-menu');
    cu.title = '/catchup ' + m.name + ' on a member, a topic or the room';
    cu.append(icon('history'), 'Catch up on…', icon('chev-down'));
    cu.addEventListener('click', function () { setMenu(!ui.menu); });
    if (wake) row.append(wake);
    row.append(hold, quietBtn, coord, cu);
    // its colour and letters, in every room (#1281): an admin's to set, as the avatar uploads are
    if (state.me && state.me.can_set_icons) {
      const look = btn('btn', 'Change look…');
      look.id = 'insp-look';
      look.dataset.focus = 'look';
      look.addEventListener('click', function () { openLook(m); });
      const picture = btn('btn', 'Change picture…');
      picture.id = 'insp-picture';
      picture.dataset.focus = 'picture';
      picture.addEventListener('click', function () { openPicture(m); });
      row.append(look, picture);
    }
    refs.hold = hold;
    refs.quiet = quietBtn;
    refs.catchup = cu;

    const menu = el('div', 'menu' + (ui.menu ? '' : ' hidden'));
    menu.id = 'catchup-menu';
    menu.setAttribute('role', 'menu');
    menu.setAttribute('aria-label', 'Catch ' + m.name + ' up on');
    menu.append(el('div', 'group-label', 'Catch ' + m.name + ' up on'));
    const items = [];
    // shown: the command as the row shows it; fill: what goes in the composer; caretBack: see fillComposer
    function item(text, shown, fill, caretBack) {
      const b = btn('menu-item');
      b.setAttribute('role', 'menuitem');
      b.dataset.focus = 'menu:' + fill;  // the command: stable when the member list re-renders
      b.append(el('span', null, text), el('code', null, shown));
      b.addEventListener('click', function () {
        setMenu(false);
        fillComposer(fill, caretBack);
      });
      items.push(b);
      menu.append(b);
    }
    // commands take bare screen names; the labels keep bench@fpga-pi
    for (const o of r.members) {
      if (o.name === m.name) continue;
      const c = '/catchup ' + m.name + ' on ' + o.name;
      item(label(o.name, o.host) + '’s work', c, c, 0);
    }
    item('A topic…', '/catchup ' + m.name + ' on "…"', '/catchup ' + m.name + ' on ""', 1);
    item('The whole room', '/catchup ' + m.name, '/catchup ' + m.name, 0);
    if (m.approval_mode === 'bypass') {
      menu.append(el('p', 'note note-danger', m.name + ' has approvals off: transcripts it reads can make it act without asking. Prefer an agent that prompts.'));
    }
    menu.addEventListener('keydown', function (ev) {  // arrow keys move between items
      const i = items.indexOf(document.activeElement);
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        const n = items.length;
        items[((i < 0 ? -1 : i) + (ev.key === 'ArrowDown' ? 1 : n - 1) + n) % n].focus();
      }
    });
    refs.menu = menu;
    refs.menuItems = items;

    // Remove for every agent (#1181): a connected one leaves this room by /remove and may join again; one
    // that is not connected leaves every room it is in, by the route that was always for it (#814)
    const remove = btn('btn-danger-ghost');
    remove.id = 'insp-remove';
    remove.dataset.focus = 'remove';
    const gone = notConnected(m);
    remove.title = gone ? 'Remove ' + m.name + ': it is not connected. It can join again.'
      : '/remove ' + m.name + ': take it out of this room. It can join again.';
    remove.append(icon('remove'), 'Remove ' + m.name);
    remove.addEventListener('click', async function () {
      const name = m.name;
      if (gone) {
        if (!await confirmRemove(name, r.name, m)) return;
        try {
          const at = r.members.indexOf(m);
          await api('POST', '/api/rooms/' + encodeURIComponent(r.slug) + '/members/' + encodeURIComponent(name) + '/remove', {});
          closeInspector(false);
          focusNear(at, name);  // the next members frame removes the row; focus its neighbour now
        } catch (e) {
          ui.removeError = String(e.message || e);
          renderInspector();
        }
        return;
      }
      if (!await confirmRemove(name, r.name)) return;
      const at = r.members.indexOf(m);
      closeInspector(false);
      submitText('/remove ' + name, { confirmed: true });
      // The next members frame removes the row; focus its neighbour now.
      focusNear(at, name);
    });
    refs.remove = remove;
    const fine = el('p', 'fine');
    fine.append('Same as ');
    if (wake) fine.append(el('code', null, '/wake'), ', ');
    fine.append(
      el('code', null, '/hold'), ', ', el('code', null, '/quiet'), ', ',
      el('code', null, '/catchup'), ' and ', el('code', null, '/remove'), ' in the composer.'
    );
    actions.append(menu, row, remove);
    if (gone && ui.removeError) {
      const bad = el('p', 'fine bad', ui.removeError);
      bad.id = 'insp-remove-error';
      actions.append(bad);
    }
    actions.append(fine);

    body.replaceChildren(id);
    if (work) body.append(work);
    if (claimsSec) body.append(claimsSec);
    if (notes.length) body.append(attn);
    body.append(details, tl, actions);
    body.scrollTop = scroll;
    scheduleClaimTick();
    state.insp = refs;
    if (focused && !refocus(body, focused)) focusAfterClaim(body, refs.name);
  }

  // The focused control of the inspector went (a claim ended, its card left): focus goes to the first link of
  // a card that is left, else to the name heading, so the keyboard doesn't fall to the page (#1168).
  function focusAfterClaim(body, nameH) {
    if (!tryFocus(body.querySelector('.insp-claim a'))) tryFocus(nameH);
  }

  // ---------------------------------------------------- the call's details (#623, §54)
  // The room's call opens in the pane the way an agent does, with the same keys: Enter or a click on its row opens
  // it and focus goes to its name, Esc or Back closes it and focus returns to its row, and a re-render keeps focus on
  // the control it was on. What the settings frame says to everyone is drawn at once (where it runs, the key's
  // fingerprint, whether voice is on); the rest (who started it, since when, the model, the lines it has sent, and
  // whether *this* viewer may end it) is asked of the broker for each viewer, so End this call is shown only to
  // someone the broker would let end it. The broker still decides: a command from anyone else is refused.
  function openCallInspector() {
    const r = activeRoom();
    if (!r || !callOf(r)) return;
    const same = state.inspect && state.inspect.call && state.inspect.room === r.name;
    state.inspect = { room: r.name, call: true, name: '', host: '' };
    if (!same) {
      state.detail = null;
      state.callDetail = null;
      state.inspUi = { menu: false, queueOpen: false, copied: false, pokeCopied: false };
    }
    setPaneView(true);
    showPane();
    markSel();
    renderBuddies();
    renderInspector();
    if (state.insp.name) state.insp.name.focus();
    fetchDetail();
  }

  // the room's settings changed (a frame, or a room listing) while the details are open: they follow it, or close
  // when the call is over (the room's own notice says why)
  function followCall() {
    const ins = state.inspect;
    if (!ins || !ins.call || ins.room !== state.active) return;
    if (!callOf(activeRoom())) { closeInspector(false); return; }
    renderInspector();  // at once from the frame; the details follow
    scheduleRefetch();
  }

  function renderCallInspector() {
    const ins = state.inspect;
    const body = $('insp-body');
    const r = state.rooms.get(ins.room);
    const cur = r ? callOf(r) : null;
    if (!cur) { closeInspector(false); return; }
    const call = cur.call;
    const hosted = cur.hosted;
    const live = call.state === 'live';
    const ui = state.inspUi;
    const d = state.callDetail && state.callDetail.room === ins.room ? state.callDetail.data : null;
    $('insp-pos').textContent = 'Call 1 of 1';
    const focused = focusKey(body);
    const scroll = body.scrollTop;
    const refs = {};

    // 1. identity: the platform's icon, the title, when it went live, and what runs it
    const id = el('div', 'insp-id');
    const nameH = el('h2', null, callTitle(cur));
    nameH.id = 'insp-name';
    nameH.tabIndex = -1;
    nameH.dataset.focus = 'name';
    refs.name = nameH;
    let since = 'Joining…';
    if (live) since = d && has(d.live_at) ? 'Live since ' + hhmm(d.live_at) + ' · transcribing' : 'Live · transcribing';
    const idText = el('div');
    idText.append(nameH, el('p', 'insp-status', since));
    const chips = el('div', 'insp-chips');
    const where = el('span', 'host-chip device');
    where.append(icon(hosted ? 'laptop' : 'server'), callWhere(cur));
    where.title = hosted ? 'runs on ' + callWhere(cur) + ', where its host script started it' : 'runs on the server';
    chips.append(el('code', 'tier', hosted ? 'hosted bot' : 'server bot'), where);
    const how = el('p', 'insp-tier-how', hosted
      ? 'It pushes what it hears into this room as call lines. Nobody wakes unless called out by name.'
      : 'The server\'s bot listens to the call and posts what it hears into this room as call lines. '
        + 'Nobody wakes unless called out by name.');
    id.append(callAvatar(call.platform, 'lg', live), idText, chips, how);

    // 2. details
    const details = el('section', 'insp-details');
    details.setAttribute('aria-label', 'Details');
    const dl = el('dl', 'insp-facts call-facts');
    const loading = function () { return el('span', 'muted', 'loading…'); };
    fact(dl, 'Hosted on', callWhere(cur));
    if (!d) fact(dl, 'Started by', loading());
    else if (d.started_by) fact(dl, 'Started by', String(d.started_by));
    if (hosted && typeof call.fingerprint === 'string' && call.fingerprint) {
      const fp = call.fingerprint;
      const box = el('span');
      const code = el('code', 'sess', fp);
      code.title = 'The first eight characters of its key\'s hash: the relay prints the same when it starts';
      const copy = btn('copy-btn');
      copy.dataset.focus = 'copy-fingerprint';
      const lbl = ui.copied ? 'Fingerprint copied' : 'Copy the key fingerprint';
      copy.setAttribute('aria-label', lbl);
      copy.title = lbl;
      copy.append(icon(ui.copied ? 'check' : 'copy'));
      copy.addEventListener('click', function () {
        clipboardWrite(fp).then(function () {
          ui.copied = true;
          renderInspector();
          setTimeout(function () { ui.copied = false; renderInspector(); }, COPIED_MS);
        }, function () { copyFailed(copy, code); });
      });
      box.append(code, copy);
      fact(dl, 'Key fingerprint', box);
    }
    if (hosted && d && d.model) fact(dl, 'Model', String(d.model));
    if (hosted) fact(dl, 'Lines sent', d ? String(d.lines) : loading());
    fact(dl, 'Voice', call.voice === true ? 'On' : 'Off');
    details.append(el('div', 'group-label', 'Details'), dl);

    // 3. End this call, for whoever the broker says may (the same words a person types: /meeting leave)
    const actions = el('div', 'insp-actions');
    if (d && d.can_end === true) {
      const end = btn('btn-danger-ghost');
      end.id = 'insp-end-call';
      end.dataset.focus = 'end';
      end.title = '/meeting leave: ' + (hosted ? 'end the call; its machine\'s key stops working now' : 'the bot leaves the call');
      end.append(icon('logout'), 'End this call');
      end.addEventListener('click', function () { submitText('/meeting leave'); });
      refs.end = end;
      const owner = typeof d.started_by === 'string' && d.started_by ? d.started_by : 'the person who hosts it';
      actions.append(end, el('p', 'fine', hosted
        ? 'Only ' + owner + ' and an admin see this. The next push with this key is refused; lines already sent keep their label.'
        : 'The bot leaves the call. What it already posted stays in the room.'));
    }

    body.replaceChildren(id, details);
    if (actions.children.length) body.append(actions);
    body.scrollTop = scroll;
    state.insp = refs;
    refocus(body, focused);
  }

  function setMenu(open) {
    if (!state.inspUi) return;
    state.inspUi.menu = !!open;
    renderInspector();
    if (open && state.insp.menuItems && state.insp.menuItems.length) state.insp.menuItems[0].focus();
    else if (!open && state.insp.catchup) state.insp.catchup.focus();
  }

  // put a command in the composer for the human to finish and send (nothing is sent here);
  // caretBack > 0 leaves the caret that many characters before the end (inside the quotes).
  // A message the human was writing is not thrown away: it is kept in state.draft and comes
  // back into the composer once the command has gone out, or on Esc (restoreDraft). Setting
  // value from script also clears the textarea's own undo, so Ctrl+Z could not bring it back.
  function fillComposer(text, caretBack) {
    const input = $('input');
    const had = String(input.value || '');
    if (had.trim() && had.trim()[0] !== '/' && !state.draft) state.draft = had;
    if (narrow()) setSheet(false);  // first: the phone sheet makes the composer inert while open
    input.value = text;
    autoGrow();
    renderComposerMentions();
    input.focus();
    if (typeof input.setSelectionRange === 'function') {
      const at = text.length - (caretBack || 0);
      input.setSelectionRange(at, at);
    }
    if (state.draft) renderLocal('Your draft is kept: it comes back after this command is sent (or press Esc).');
  }

  // put a kept draft back in the composer (see fillComposer); true if there was one
  function restoreDraft() {
    const d = state.draft;
    if (!d) return false;
    state.draft = null;
    const input = $('input');
    input.value = d;
    autoGrow();
    renderComposerMentions();
    input.focus();
    if (typeof input.setSelectionRange === 'function') input.setSelectionRange(d.length, d.length);
    return true;
  }

  // ----------------------------------------------------- composer popovers
  // The slash palette. Commands take bare screen names (the broker's _screen_name): the UI
  // never writes bench@fpga-pi into a command. The /help reply stays the authority.
  const COMMANDS = [
    { group: 'Wake-ups', cmd: 'pause', args: '', desc: 'Freeze every agent wake in {room}', pill: '', usage: '/pause',
      detail: 'Open wait() calls return “paused”; read() still works.' },
    { group: 'Wake-ups', cmd: 'resume', args: '', desc: 'Unfreeze wakes; also resets the loop guard', pill: 'web only', usage: '/resume',
      detail: 'Raises agent activity, so it needs this signed-in browser.' },
    { group: 'Wake-ups', cmd: 'budget', args: '[n]', desc: 'Show or set the wakes an hour', pill: 'raise: web only',
      usage: '/budget   /budget <n>   (0 means no limit)', detail: 'Lowering works from anywhere; raising it, or 0 for no limit, needs this browser.', live: 'budget' },
    { group: 'Wake-ups', cmd: 'hops', args: '[n]', desc: 'Show or set the loop-guard limit', pill: 'raise: web only',
      usage: '/hops   /hops <n>   (0–1000, 0 means no limit)', detail: 'A new limit never lifts a loop-guard pause: /resume does.', live: 'hops' },
    { group: 'Room', cmd: 'rename', args: '<new-name>', desc: 'Rename this room', pill: 'web only',
      usage: '/rename <new-name>', detail: 'Members stay in the room. Agents can use either name.' },
    { group: 'Room', cmd: 'pin', args: '<id>', desc: 'Pin a message for every agent that joins', pill: 'web only',
      usage: '/pin <id>   (the #number on a message)',
      detail: 'Up to five. Agents that join are shown it, and /catchup carries it. Agents can’t pin.' },
    { group: 'Room', cmd: 'unpin', args: '<id>', desc: 'Unpin a message', pill: '', usage: '/unpin <id>',
      detail: 'It stays in the history; agents that join no longer see it first.' },
    { group: 'Room', cmd: 'meeting', args: '[<link> [mine]|leave]', desc: 'Transcribe a Zoom, Meet or Teams call here',
      pill: 'web only', usage: '/meeting   /meeting <link> [mine]   leave   voice on|off   voice <name> <voice>   snapshot   share <file>|stop',
      detail: 'Add mine to ask your own agent to host it, without a model seeing the link. The link is not kept. Voice lets agents speak with @call; a snapshot posts the shared screen; share shows a PNG or JPEG of this room in a Zoom call.' },
    { group: 'Room', cmd: 'close', args: '', desc: 'Close the room; the history is kept', pill: '', usage: '/close',
      detail: 'Asks first. Reopen it from Closed rooms.' },
    { group: 'Delivery', cmd: 'hold', args: '<name>', desc: 'Stop delivery to one agent', pill: '', usage: '/hold <name>',
      detail: 'Nothing is dropped: held messages go out on /release.' },
    { group: 'Delivery', cmd: 'release', args: '<name>', desc: 'Resume delivery to a held agent', pill: 'web only', usage: '/release <name>',
      detail: 'Raises agent activity, so it needs this signed-in browser.' },
    { group: 'Delivery', cmd: 'quiet', args: '<name>', desc: 'Wake an agent only for messages addressed to it', pill: '',
      usage: '/quiet <name>',
      detail: 'Another agent’s chatter no longer starts a turn. Your messages, an @mention and a reply still do, and that chatter comes along.' },
    { group: 'Delivery', cmd: 'unquiet', args: '<name>', desc: 'Wake that agent for every message again', pill: 'web only',
      usage: '/unquiet <name>', detail: 'Raises what wakes it, so it needs this signed-in browser.' },
    { group: 'Delivery', cmd: 'wake', args: '<name>', desc: 'Wake an agent now for its waiting messages', pill: 'web only',
      usage: '/wake <name>',
      detail: 'Agents’ messages that don’t address it wait a few minutes to arrive together; this sends them now.' },
    { group: 'Delivery', cmd: 'remove', args: '<name>', desc: 'Remove an agent from this room; it may join again', pill: '', usage: '/remove <name>',
      detail: 'Asks first. Takes it out of {room}; it can join again.' },
    { group: 'Work', cmd: 'review', args: '<url> [note]', desc: 'Start a review board for a PR or MR', pill: '',
      usage: '/review <url> [note]',
      detail: 'Opens the board here, and one message asks each agent in {room} to review it on the board.' },
    { group: 'Work', cmd: 'catchup', args: '<agent> [on …]', desc: 'Get one agent up to speed from session history', pill: '',
      usage: '/catchup <agent> [on <member> | on "<topic>"] [note]',
      detail: 'e.g. /catchup bench on claude-1 — the member being read is not woken.' },
    { group: 'Work', cmd: 'coordinator', args: '[<name> <actions>|off]', desc: 'Name the agent that may run room actions for you',
      pill: 'web only', usage: '/coordinator   /coordinator <name> quiet,boards,pins,calls,budget,members|none   /coordinator off',
      detail: 'One a room. It gets a command tool for only the actions you tick, each use shows in the room as “<it> for you”, and it never touches approvals, permissions, tokens, admin settings or another room.' },
    { group: 'Info', cmd: 'who', args: '', desc: 'Members, their sessions and hosts', pill: '', usage: '/who',
      detail: 'Shows session: <id> @ <host> for each member that has one.' },
    { group: 'Info', cmd: 'status', args: '', desc: 'Room status: paused, budget, hops', pill: '', usage: '/status',
      detail: 'Paused or running, the wake budget and the loop guard (or that they have no limit), as a reply.' },
    { group: 'Info', cmd: 'help', args: '', desc: 'List every command', pill: '', usage: '/help',
      detail: 'Lists every command as a reply in the room.' },
  ];

  function cmdDesc(c) {
    const r = activeRoom();
    const s = (r && r.settings) || {};
    let d = c.desc.replace('{room}', r ? r.name : 'the room');
    if (c.live === 'budget' && s.budget_per_hour !== undefined) {
      d += s.budget_per_hour > 0 ? ' · ' + s.budget_remaining + '/' + s.budget_per_hour : ' · no limit';
    }
    if (c.live === 'hops' && s.hop_limit !== undefined) {
      d += s.hop_limit > 0 ? ' · ' + s.hop_count + '/' + s.hop_limit : ' · no limit';
    }
    return d;
  }

  // Grow the composer with its content, including text that wraps with no '\n' in it (#130):
  // counting '\n' alone missed a wrapped line. field-sizing in style.css already does this in
  // Chromium; this is the fallback for browsers without it, and measures scrollHeight instead
  // (collapsing to one row first, since a taller box always reports its own height, not the
  // content's). Skipped where there is no layout to measure (the node harness's fake DOM):
  // the box simply keeps its current rows, which nothing there reads.
  function autoGrow() {
    const input = $('input');
    if (typeof getComputedStyle !== 'function') return;
    const style = getComputedStyle(input);
    const lineHeight = parseFloat(style.lineHeight) || 20;
    const padding = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
    input.rows = 1;
    const lines = Math.ceil((input.scrollHeight - padding) / lineHeight);
    input.rows = Math.max(1, Math.min(8, lines));
  }

  // Highlight @mentions in the composer as they're typed (issue #110), with a mirror layer: a
  // same-font, same-padding <div> behind #input, whose own text is transparent (style.css), kept
  // in sync on every change. Mirrors md.js's MENTION / WORD_BEFORE_MENTION (itself
  // delivery.rules.MENTION_RE): a mention starts only where the previous character isn't a
  // letter, digit, underscore or another "@" (so user@host, or "@@", doesn't start one) and ends
  // at the first character outside [a-z0-9_-]. Every @-prefixed candidate is found; only the
  // ones in knownMentionNames() get the highlight, so a typo stays plain rather than warned
  // about (there is no popover telling you it matched nothing, same as sending it would show).
  const MENTION_CANDIDATE = /@([a-z][a-z0-9_-]{0,23})(?![a-z0-9_-])/iy;
  const WORD_BEFORE_MENTION = /[\p{L}\p{N}_@]/u;

  function scanMentionCandidates(text) {
    const out = [];
    for (let i = 0; i < text.length; i++) {
      if (text[i] !== '@' || (i > 0 && WORD_BEFORE_MENTION.test(text[i - 1]))) continue;
      MENTION_CANDIDATE.lastIndex = i;
      const m = MENTION_CANDIDATE.exec(text);
      if (m) out.push({ start: i, end: i + m[0].length, name: m[1].toLowerCase() });
    }
    return out;
  }

  // Broadcast mentions (issue #111): a person's @here/@everyone reaches every agent, the way
  // service.human_say and delivery.rules.broadcast_targets do on the broker; an agent's own
  // @here/@everyone is plain text, but the web composer is always a person's, so both always
  // show here. "here" above "everyone": the narrower one first, same order the popover keeps.
  // @humans (issue #138) is the opposite direction -- every person, never an agent -- and,
  // unlike the other two, works the same typed by an agent (agents.py's say()) as by a person;
  // it leads the group, since it's the odd one out (who it reaches, not how many agents).
  const BROADCASTS = [
    { name: 'humans', broadcast: true, desc: 'Every person in the room, no agents' },
    { name: 'here', broadcast: true, desc: 'Every agent online now' },
    { name: 'everyone', broadcast: true, desc: 'Every agent in the room, offline ones too' },
  ];
  const BROADCAST_NAMES = BROADCASTS.map(function (b) { return b.name; });

  // Broadcast entries whose name starts with `query` (matchInfo's MATCH_PREFIX rule, kept
  // simple: there's only three of them, always shown above the member list).
  function matchBroadcasts(query) {
    return BROADCASTS.filter(function (b) { return !query || b.name.startsWith(query); });
  }

  // Who an @mention can address, lower-cased: service.mention_names on the broker (active
  // members of `r`, plus the human and everyone else on a hosted broker). "A person" has no
  // delivery row, so it's never in r.members, but parse_mentions on the broker counts it too.
  // "here", "everyone" and "humans" are added too (issues #111, #138): the composer is always
  // a person's, and a person's own broadcast is real, so they get the same highlight as a
  // mention (an agent's @humans is real too, issue #138, but the composer never renders one).
  function knownMentionNames(r) {
    const names = new Set(BROADCAST_NAMES);
    if (state.me && state.me.human) names.add(String(state.me.human).toLowerCase());
    for (const p of state.people) names.add(String(p.name).toLowerCase());
    for (const n of mentionablePeople(r)) names.add(n.toLowerCase());
    if (r) for (const m of r.members) names.add(String(m.name).toLowerCase());
    return names;
  }

  // The people the @ popover offers in room `r` (#418): everyone on a hosted broker in a public
  // room (state.everyone, the `people` frame, #354), only the room's own people in a private one
  // (r.people, §44): the lists the People pane shows, and the names service.mention_names
  // matches on the broker. Never the viewer, who can't address themself. A desktop broker has
  // one person, so the list is empty there. Names are lowercase (PERSON_NAME), like agents'.
  function mentionablePeople(r) {
    const me = state.me && state.me.human ? String(state.me.human).toLowerCase() : '';
    const names = r && r.private && Array.isArray(r.people) ? r.people : state.everyone;
    return names.filter(function (n) { return typeof n === 'string' && n.toLowerCase() !== me; });
  }

  // Rebuild the mirror layer from #input's current value: plain text, with each matching
  // @mention wrapped in its own highlighted span -- createElement/textContent only, never
  // innerHTML. Cheap enough to call on every keystroke, scroll-independent room switch and
  // member-list update: there is no incremental state to keep right instead of just rebuilt.
  function renderComposerMentions() {
    const text = String($('input').value);
    const names = knownMentionNames(activeRoom());
    const frag = document.createDocumentFragment();
    let last = 0;
    for (const c of scanMentionCandidates(text)) {
      if (!names.has(c.name)) continue;
      if (c.start > last) frag.append(text.slice(last, c.start));
      frag.append(el('span', 'mention-hl', text.slice(c.start, c.end)));
      last = c.end;
    }
    if (last < text.length) frag.append(text.slice(last));
    // white-space: pre-wrap collapses a blank last line, so a trailing newline (or no text at
    // all) needs a space after it to keep the mirror as tall as #input, caret line included.
    if (!text || text.endsWith('\n')) frag.append(' ');
    $('input-mirror').replaceChildren(frag);
    fitMirror();
    syncSend();
  }

  // The mirror scrolls with #input (past 8 lines #input scrolls). Its width needs no JS: both
  // reserve the same scrollbar gutter in style.css (#110 review).
  function fitMirror() {
    $('input-mirror').scrollTop = $('input').scrollTop;
  }

  // Ranking for the @ mention popover (issue #112): a typed, lowercased query matches a member
  // by (1) its exact name, (2) a prefix of the whole name (today's behavior, so existing habits
  // keep working), (3) a prefix of one of its words, split on "-" and "_" ("skill" finds
  // darius-skills-agent), or (4) the query anywhere in the name. The first of these that fits
  // sets the rank and where to highlight; nothing later is tried once one has. Names are always
  // lowercase (SCREEN_NAME_RE), so only the query needs lowercasing for case-insensitive matching.
  // A fuzzy subsequence match (rank 5 in the issue, "hc2" -> hillclimber-2) is left out: it would
  // need a scoring heuristic of its own, and nothing in the issue's "Done when" calls for it.
  const MATCH_EXACT = 0;
  const MATCH_PREFIX = 1;
  const MATCH_WORD = 2;
  const MATCH_SUBSTR = 3;

  function matchInfo(name, query) {
    if (!query) return { rank: MATCH_PREFIX, start: 0, len: 0 };
    if (name === query) return { rank: MATCH_EXACT, start: 0, len: query.length };
    if (name.startsWith(query)) return { rank: MATCH_PREFIX, start: 0, len: query.length };
    let pos = 0;
    for (const word of name.split(/[-_]/)) {
      if (word.startsWith(query)) return { rank: MATCH_WORD, start: pos, len: query.length };
      pos += word.length + 1;
    }
    const at = name.indexOf(query);
    return at < 0 ? null : { rank: MATCH_SUBSTR, start: at, len: query.length };
  }

  // Within a rank, a member who is online (any status but offline) sorts first; next, one who
  // most recently spoke in this room -- from the messages already loaded for it, the only
  // "recently active" signal the page has without a fetch of its own. Ties keep the room's own
  // member order, so the list doesn't jitter between keystrokes.
  function lastSpokeAt(r, m) {
    const msgs = r.msgs || [];
    for (let i = msgs.length - 1; i >= 0; i--) {
      const msg = msgs[i];
      if (msg.sender_kind === 'agent' && msg.from === m.name && (msg.host || '') === (m.host || '')) return msg.ts || 0;
    }
    return 0;
  }

  function matchMembers(r, query) {
    const scored = [];
    r.members.forEach(function (m, i) {
      const info = matchInfo(m.name, query);
      if (!info) return;
      scored.push({ m: m, rank: info.rank, i: i, online: !!m.status && m.status !== 'offline' && !notConnected(m), seen: lastSpokeAt(r, m) });
    });
    scored.sort(function (a, b) {
      if (a.rank !== b.rank) return a.rank - b.rank;
      if (a.online !== b.online) return a.online ? -1 : 1;
      if (a.seen !== b.seen) return b.seen - a.seen;
      return a.i - b.i;
    });
    return scored.map(function (s) { return s.m; });
  }

  // The people to list after the agents that match (#418): ranked as the agents are -- exact
  // name, prefix, word prefix, anywhere -- then a person with a page open now (state.online, the
  // `people` frame) before one who is away, then the broker's own order. A person is
  // { name, person: true, online }; renderPop draws it with a person avatar and no tier chip.
  // A person matches on their username or their real name (#563), with the same ranks as an
  // agent. The better rank wins; a tie keeps the username, which is what choosing inserts.
  function personQuery(name, query) {
    const onUser = matchInfo(name, query);
    const full = fullNameOf(name);
    const onFull = full ? matchInfo(full.toLowerCase(), query) : null;
    if (!onUser && !onFull) return null;
    if (onUser && (!onFull || onUser.rank <= onFull.rank)) {
      return { rank: onUser.rank, where: 'user', start: onUser.start, len: onUser.len };
    }
    return { rank: onFull.rank, where: 'full', start: onFull.start, len: onFull.len };
  }

  function matchPeople(r, query) {
    const scored = [];
    mentionablePeople(r).forEach(function (name, i) {
      const info = personQuery(name, query);
      if (!info) return;
      scored.push({ p: { name: name, person: true, online: state.online.has(name) }, rank: info.rank, i: i });
    });
    scored.sort(function (a, b) {
      if (a.rank !== b.rank) return a.rank - b.rank;
      if (a.p.online !== b.p.online) return a.p.online ? -1 : 1;
      return a.i - b.i;
    });
    return scored.map(function (s) { return s.p; });
  }

  // Appends `name` to `target` as plain text, with [start, start + len) wrapped in its own
  // <mark> node -- createElement/textContent only, per this file's security rule (no innerHTML).
  function appendMatch(target, name, start, len) {
    if (!len) { target.append(name); return; }
    const before = name.slice(0, start);
    const hit = name.slice(start, start + len);
    const after = name.slice(start + len);
    if (before) target.append(before);
    target.append(el('mark', 'm-name-hit', hit));
    if (after) target.append(after);
  }

  // /meeting without `mine` (#1051): a host may turn calls hosted on a person's machine off (§54), and the
  // palette offers `mine` only when /api/me says they are on, so a page that hasn't heard yet offers it not
  const MEETING_NO_MINE = {
    args: '[<link>|leave]',
    usage: '/meeting   /meeting <link>   leave   voice on|off   voice <name> <voice>   snapshot   share <file>|stop',
    detail: 'The link is not kept. Voice lets agents speak with @call; a snapshot posts the shared screen; share shows a PNG or JPEG of this room in a Zoom call.',
  };
  let commandsNoMine = null;  // made once, so the highlighted row is kept across keystrokes (keepSel)
  function paletteCommands() {
    if (state.me && state.me.hosted_calls === true) return COMMANDS;
    if (!commandsNoMine) {
      commandsNoMine = COMMANDS.map(function (c) { return c.cmd === 'meeting' ? Object.assign({}, c, MEETING_NO_MINE) : c; });
    }
    return commandsNoMine;
  }

  // What should be open for the text before the caret: the palette, the mention list, or nothing.
  function updatePopover() {
    const input = $('input');
    const v = String(input.value);
    const r = activeRoom();
    if (!r) { state.mentionIntent = false; return closePop(); }
    if (/^\/[a-z]*$/.test(v) && !v.startsWith('//')) {
      state.mentionIntent = false;
      const pre = v.slice(1);
      const items = paletteCommands().filter(function (c) { return c.cmd.startsWith(pre); });
      if (!items.length) return closePop();
      openPop({ kind: 'palette', items: items, sel: keepSel('palette', items), prefix: pre });
      return;
    }
    const caret = typeof input.selectionStart === 'number' ? input.selectionStart : v.length;
    const mm = /(^|[\s(])@([A-Za-z0-9_-]{0,23})$/.exec(v.slice(0, caret));
    state.mentionIntent = !!mm;
    if (mm) {
      const pre = mm[2];
      const query = pre.toLowerCase();
      const members = matchMembers(r, query);
      const people = matchPeople(r, query);
      const items = matchBroadcasts(query).concat(members, people);
      if (!items.length) return closePop();
      openPop({ kind: 'mentions', items: items, sel: keepSel('mentions', items), start: caret - pre.length - 1, end: caret,
                query: query, memberCount: members.length, peopleCount: people.length });
      return;
    }
    closePop();
  }

  // keep the highlighted row across keystrokes when it is still listed
  function keepSel(kind, items) {
    const p = state.pop;
    if (!p || p.kind !== kind) return 0;
    const cur = p.items[p.sel];
    const i = items.indexOf(cur);
    return i < 0 ? 0 : i;
  }

  function optionId(p, i) { return (p.kind === 'palette' ? 'pal-' + p.items[i].cmd : 'men-' + p.items[i].name); }

  function openPop(p) {
    state.pop = p;
    const other = p.kind === 'palette' ? 'mentions' : 'palette';
    $(other).classList.add('hidden');
    $(other).replaceChildren();
    renderPop();
  }

  function closePop() {
    if (!state.pop) return;
    state.pop = null;
    for (const id of ['palette', 'mentions']) {
      $(id).classList.add('hidden');
      $(id).replaceChildren();
    }
    const input = $('input');
    unsetAttr(input, 'aria-activedescendant');
    input.setAttribute('aria-expanded', 'false');
    popHint(null);
  }

  // While a popover is open, the composer says what Enter does (Composer.dc): the palette runs the
  // highlighted command ("Run"), the mention list picks the highlighted agent.
  function popHint(text, run) {
    $('composer-hint').classList.toggle('hidden', !!text);
    const h = $('pop-hint');
    h.textContent = text || '';
    h.classList.toggle('hidden', !text);
    $('send-label').textContent = run ? 'Run' : 'Send';
  }

  // the palette head's legend for the "web only" notes, with the same browser glyph (Composer.dc)
  function webOnlyKey() {
    const k = el('span', 'muted pal-key');
    k.append(icon('browser'), 'web only = needs this signed-in browser');
    return k;
  }

  function renderPop() {
    const p = state.pop;
    if (!p) return;
    const box = $(p.kind);
    const r = activeRoom();
    box.replaceChildren();
    box.classList.remove('hidden');
    let selected = null;
    if (p.kind === 'palette') {
      const head = el('div', 'pal-head');
      head.append(el('strong', null, 'Commands'), el('span', 'muted', p.items.length + ' match “/' + p.prefix + '”'),
        webOnlyKey());
      box.append(head);
      let group = null;
      let g = null;
      p.items.forEach(function (c, i) {
        if (c.group !== group) {
          group = c.group;
          g = el('div', 'pal-group');
          g.setAttribute('role', 'group');
          g.setAttribute('aria-label', group);
          g.append(el('div', 'group-label', group));
          box.append(g);
        }
        const o = el('div', 'pal-item');
        o.id = optionId(p, i);
        o.setAttribute('role', 'option');
        o.setAttribute('aria-selected', String(i === p.sel));
        o.append(el('span', 'pal-cmd', '/' + c.cmd), el('span', 'pal-args', c.args), el('span', 'pal-desc', cmdDesc(c)));
        if (c.pill) {
          // "web only" is text in the row's own muted style, not a badge: eight rows carried one (#995)
          const note = el('span', 'pal-web');
          note.append(icon('browser'), c.pill);
          o.append(note);
        }
        if (i === p.sel) {
          // the usage line only when it says more than the command itself (/pause has no arguments)
          if (c.usage && c.usage !== '/' + c.cmd) o.append(el('code', 'pal-usage', c.usage));
          o.append(el('span', 'pal-detail', c.detail.replace('{room}', r ? r.name : 'the room')));
          selected = o;
        }
        bindOption(o, i);
        g.append(o);
      });
      const foot = el('div', 'pal-foot');
      foot.append(el('kbd', 'kbd', '↑'), el('kbd', 'kbd', '↓'), ' move ', el('kbd', 'kbd', 'Tab'), ' complete ',
        el('kbd', 'kbd', 'Esc'), ' close');
      const tip = el('span', 'pal-tip');
      tip.append(el('code', null, '//text'), ' posts text that begins with /');
      foot.append(tip);
      box.append(foot);
    } else {
      // Agents lead and people follow under a head of their own (#418). With no agent or
      // broadcast to list, the people head is the only one.
      const count = typeof p.memberCount === 'number' ? p.memberCount : p.items.length;
      if (!(p.items.length && p.items[0].person)) {
        const head = el('div', 'pal-head');
        head.append(el('strong', null, 'Agents in ' + (r ? r.name : '')), el('span', 'muted', String(count)));
        box.append(head);
      }
      let peopleHead = false;
      p.items.forEach(function (m, i) {
        if (m.person && !peopleHead) {
          peopleHead = true;
          const head = el('div', 'pal-head');
          head.append(el('strong', null, 'People in ' + (r ? r.name : '')), el('span', 'muted', String(p.peopleCount)));
          box.append(head);
        }
        const o = el('div', 'pal-item mention-opt');
        o.id = optionId(p, i);
        o.setAttribute('role', 'option');
        o.setAttribute('aria-selected', String(i === p.sel));
        const main = el('span', 'm-main');
        const nl = el('span', 'm-name-line');
        if (m.person) {
          // a person (#563): the real name, then @username. Typing either matches; choosing
          // still inserts the username (choosePop uses m.name). The id stays men-<username>.
          // The round avatar and the dot are as before (#418): nothing wakes a person.
          const full = fullNameOf(m.name);
          const picked = personQuery(m.name, p.query || '');
          const nameEl = el('span', 'm-name');
          if (full) {
            const onFull = picked && picked.where === 'full' ? picked : null;
            appendMatch(nameEl, full, onFull ? onFull.start : 0, onFull ? onFull.len : 0);
            nl.append(nameEl);
            const handle = el('span', 'm-full');
            handle.append('@');
            const onUser = picked && picked.where === 'user' ? picked : null;
            appendMatch(handle, m.name, onUser ? onUser.start : 0, onUser ? onUser.len : 0);
            nl.append(handle);
          } else {
            const hit = picked || { start: 0, len: 0 };
            appendMatch(nameEl, m.name, hit.start, hit.len);
            nl.append(nameEl);
          }
          nl.append(el('span', 'm-status', (m.online ? 'Online' : 'Offline') + ' · Person'));
          main.append(nl);
          o.append(personAvatar(m.name, m.online), main);
          if (i === p.sel) selected = o;
          bindOption(o, i);
          box.append(o);
          return;
        }
        const nameEl = el('span', 'm-name');
        const hit = matchInfo(m.name, p.query || '');
        appendMatch(nameEl, m.name, hit ? hit.start : 0, hit ? hit.len : 0);
        nl.append(nameEl);
        if (m.broadcast) {
          // @here/@everyone (issue #111): a description where a member's status goes, on the
          // same line, and a plain icon instead of a harness avatar -- it isn't one.
          nl.append(el('span', 'm-status', m.desc));
          main.append(nl);
          o.append(broadcastAvatar(), main);
          if (i === p.sel) selected = o;
          bindOption(o, i);
          box.append(o);
          return;
        }
        if (m.host) nl.append(hostChip(m, false));
        const flag = approvalsFlag(m);
        if (flag) nl.append(flag);
        nl.append(el('span', 'm-status', statusWord(m) + ' · ' + labelOf(m)));
        main.append(nl);
        if (m.approval_mode === 'bypass') main.append(el('span', 'm-warn', 'Approvals off: acts without asking'));
        if (m.parked) main.append(el('span', 'm-warn', 'Parked — needs a poke'));
        o.append(withDot(agentAvatar(m, 'agent', m.name), m), main);
        if (i === p.sel) selected = o;
        bindOption(o, i);
        box.append(o);
      });
      box.append(el('div', 'pal-foot', p.peopleCount
        ? 'An @mention wakes an agent at once; a person gets a red badge.'
        : 'An @mention wakes that agent at once.'));
    }
    const input = $('input');
    input.setAttribute('aria-controls', p.kind);
    input.setAttribute('aria-expanded', 'true');
    input.setAttribute('aria-activedescendant', optionId(p, p.sel));
    const cur = p.items[p.sel];
    if (p.kind === 'palette') popHint('Enter runs the highlighted command', true);
    else popHint(cur ? 'Tab or Enter picks ' + cur.name : 'No agent matches', false);
    // scrollIntoView counts the space behind the sticky bars. Both can wrap, and the
    // People header sticks over the Agents header only once we reach the people (#1238).
    if (!selected || typeof box.querySelectorAll !== 'function') return;
    if (p.sel === 0) { box.scrollTop = 0; return; }
    const [first, people] = box.querySelectorAll('.pal-head');
    const head = first.getBoundingClientRect();
    let top = head.bottom;
    if (cur.person && people) top = Math.max(top, head.top + people.getBoundingClientRect().height);
    const bottom = box.lastChild.getBoundingClientRect().top;
    const row = selected.getBoundingClientRect();
    // If the row cannot fit (e.g. a command with its detail open), show its start.
    if (row.top < top || row.height > bottom - top) box.scrollTop += row.top - top;
    else if (row.bottom > bottom) box.scrollTop += row.bottom - bottom;
  }

  function bindOption(o, i) {
    // mousedown keeps the focus in the textarea; the click picks the row
    o.addEventListener('mousedown', function (ev) { ev.preventDefault(); });
    o.addEventListener('click', function () {
      if (!state.pop) return;
      state.pop.sel = i;
      choosePop();
    });
  }

  function movePop(delta) {
    const p = state.pop;
    const n = p.items.length;
    p.sel = (p.sel + delta + n) % n;
    renderPop();
  }

  // Tab / Enter / click on a row: complete it (or run an argument-less command)
  function choosePop() {
    const p = state.pop;
    if (!p) return;
    const input = $('input');
    if (p.kind === 'palette') {
      const c = p.items[p.sel];
      closePop();
      if (c.args) {
        input.value = '/' + c.cmd + ' ';
        renderComposerMentions();
        input.focus();
      } else {
        input.value = '/' + c.cmd;
        $('composer').requestSubmit();
      }
      return;
    }
    const m = p.items[p.sel];
    const v = String(input.value);
    const ins = '@' + m.name + ' ';
    input.value = v.slice(0, p.start) + ins + v.slice(p.end);
    renderComposerMentions();
    closePop();
    input.focus();
    if (typeof input.setSelectionRange === 'function') input.setSelectionRange(p.start + ins.length, p.start + ins.length);
  }

  // ---------------------------------------------------------- websocket
  const LONG_OUTAGE_MS = 120000;
  const RECONNECTING_TEXT = 'Disconnected: reconnecting… What you see may be out of date.';

  function connect() {
    const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    const ws = new WebSocket(proto + location.host + '/ws');
    state.ws = ws;
    ws.addEventListener('open', function () {
      const reopened = state.wsEverOpen;
      state.wsOpen = true;
      state.wsEverOpen = true;
      clearTimeout(state.offlineTimer);
      state.offlineTimer = null;
      $('banner-offline-text').textContent = RECONNECTING_TEXT;
      if (reopened) refreshAgentIcons();  // an avatar may have changed while the socket was down
      state.backoff = 500;
      // a close, reopen, create or delete missed while the socket was down: resync, then hello all.
      // The new socket follows nothing until a hello: if the resync fails, hello the tabs we have.
      loadRooms(true).catch(function () { hello(Array.from(state.rooms.keys())); });
      if (!$('closed-panel').classList.contains('hidden')) loadClosed().catch(function () {});
      renderStatus();
      renderBuddies();
      clearInterval(state.pingTimer);
      state.pingTimer = setInterval(function () {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ t: 'ping' }));
      }, 25000);
    });
    ws.addEventListener('message', function (ev) {
      let f;
      try { f = JSON.parse(ev.data); } catch (e) { return; }
      onFrame(f);
    });
    ws.addEventListener('close', function () {
      state.wsOpen = false;
      clearInterval(state.pingTimer);
      if (state.wsEverOpen && state.offlineTimer === null) {
        state.offlineTimer = setTimeout(function () {
          $('banner-offline-text').textContent =
            'Switchboard has been unreachable for at least 2 minutes. Still trying to reconnect.';
        }, LONG_OUTAGE_MS);
      }
      renderStatus();
      renderBuddies();
      const wait = state.backoff;
      state.backoff = Math.min(state.backoff * 2, 10000);
      setTimeout(function () {
        // A closed socket may mean a revoked session: /api/me sends us to sign-on if so.
        api('GET', '/api/me').then(function () { connect(); }, function () { setTimeout(connect, 2000); });
      }, wait);
    });
  }

  // The broker refuses a hello that names more than 64 rooms (WS_MAX_ROOMS in web.py) and closes
  // the socket, so a page with 65 rooms never stayed connected. It says hello in batches of 64:
  // each adds its rooms to what the socket follows, as a second hello always has.
  const HELLO_ROOMS_MAX = 64;

  function hello(names) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN || !names.length) return;
    for (let i = 0; i < names.length; i += HELLO_ROOMS_MAX) {
      const batch = names.slice(i, i + HELLO_ROOMS_MAX);
      const after = {};
      for (const n of batch) {
        const r = state.rooms.get(n);
        if (r && r.lastId > 0) after[n] = r.lastId;
      }
      state.ws.send(JSON.stringify({ t: 'hello', rooms: batch, after: after }));
    }
  }

  // A members frame says the look each of its agents has now (#1281), in every room: a look is an agent's, by its name
  // in any case, its harness and its device. So whatever the page keeps of one of them that differs takes it, with no
  // reload, rooms that aren't showing and rooms it has left included: the live lines, the pins, a filtered log's rows,
  // the window around a search result and Usage's rows. The kept rows are compared, not only the member with what it
  // was: an agent this page first sees in a room may have got its look a moment before. The tiles on screen are
  // repainted in place, so nothing moves under the reader. Usage is redrawn from its own rows; Home asks the broker
  // again on the same frame (scheduleHome), and a search's hits draw no tile.
  function applyLooks(before, now) {
    const agents = new Map(now.map(function (m) { return [agentKey(m.name, m.host, m.harness), m]; }));
    const was = new Map(before.map(function (m) { return [agentKey(m.name, m.host, m.harness), m]; }));
    const changed = new Set();
    for (const [key, m] of agents) if (was.has(key) && lookKey(was.get(key)) !== lookKey(m)) changed.add(m);
    const take = function (row, name) {  // a kept row of one of them: whether its look was another
      const m = agents.get(agentKey(name, row.host, row.harness));
      if (!m || lookKey(row) === lookKey(m)) return false;
      if (m.look) row.look = m.look; else delete row.look;
      changed.add(m);
      return true;
    };
    for (const room of state.rooms.values()) {
      const filtered = state.filter && state.filter.room === room.name ? state.filter.msgs : [];
      const around = state.around && state.around.room === room.name ? state.around.msgs : [];
      for (const x of room.msgs.concat(filtered, around, room.pins || [])) {
        if (x.sender_kind === 'agent') take(x, x.from);
      }
    }
    const data = state.usageData || {};
    let usage = false;
    for (const x of (Array.isArray(data.agents) ? data.agents : [])
      .concat(data.reviews && Array.isArray(data.reviews.agents) ? data.reviews.agents : [])) usage = take(x, x.name) || usage;
    for (const m of changed) repaintTiles($('log'), m);
    if (changed.size) renderPins();
    if (usage && state.usage) redrawUsage();
  }

  // One agent, by the look's rule (#1281): its name in any case, its device and its harness.
  function agentKey(name, host, harness) {
    return [String(name || '').toLowerCase(), host || '', harness || ''].join('\u0000');
  }

  // Draw Usage again with the reader's place and the keyboard left where they were: the focus may be on the
  // period switch or a room's link that is scrolled out of sight.
  function redrawUsage() {
    const root = $('usage');
    const list = function () { return Array.from(root.querySelectorAll('button, a')); };
    const at = list().indexOf(document.activeElement);
    const scroll = root.scrollTop;
    renderUsage();
    if (at >= 0 && list()[at]) list()[at].focus({ preventScroll: true });
    root.scrollTop = scroll;
  }

  function repaintTiles(node, m) {
    for (const c of node.children || []) {
      if (!c || !c.dataset) continue;
      if (!c.dataset.tile) { repaintTiles(c, m); continue; }
      const [name, host, harness, slot] = JSON.parse(c.dataset.tile);
      if (agentKey(name, host, harness) !== agentKey(m.name, m.host, m.harness)) continue;
      const extra = ['mini', 'lg'].filter(function (k) { return c.classList.contains(k); }).join(' ');
      const next = avatar(slot, 'agent', name, extra, lookOf(m));
      c.className = next.className;
      if (next.childNodes.length) c.replaceChildren(...next.childNodes);
      else c.textContent = next.textContent;
    }
  }

  // Frames for a room that is not open here (closed, deleted, or not listed yet) are dropped:
  // only loadRooms() adds a room row, so a late frame never brings back a ghost room.
  function onFrame(f) {
    const r = f.room ? state.rooms.get(f.room) : null;
    const ins = state.inspect;
    // anything that can change what waits, got done or is live: the home page asks again (#626)
    if (f.t === 'msg' || f.t === 'room' || f.t === 'members' || f.t === 'look' || f.t === 'review' || f.t === 'rooms') {
      scheduleHome(homeFrameMatters(f, r));
    }
    if (f.t === 'msg' && f.msg) {
      if (!r) return;
      appendMsg(r, f.msg, f.replay === true);
      // the inspected agent spoke: its Last seen and timeline changed
      if (ins && !ins.call && ins.room === f.room && f.msg.from === ins.name && (f.msg.host || '') === (ins.host || '')) scheduleRefetch();
      // a line the call posted: its count of lines sent changed (#623)
      if (ins && ins.call && ins.room === f.room && f.msg.sender_kind === 'meeting') scheduleRefetch();
    } else if (f.t === 'file') {
      if (!r || !f.file || !f.file.id) return;
      const m = r.msgs.find(function (x) { return x.id === f.message_id; });
      if (m) {
        m.files = (m.files || []).filter(function (x) { return x.id !== f.file.id; });
        m.files.push(f.file);
      }
      // a filtered log holds its own copies of its rows (#914), which can have files the live copy lacks (one
      // stored during a disconnect): the row on screen is drawn once, from the copy it shows, after the merge
      const held = filterFile(r, f.message_id, f.file, m);
      const drawn = held || (filterOf(r) ? null : m);
      if (drawn && r.name === state.active) refreshMsgText(drawn);
    } else if (f.t === 'board') {
      if (r && whiteboard) {
        if (f.task) whiteboard.task(f.room, f.task);
        else whiteboard.receive(f.room, f.elements, f.full === true, f.seq);
      }
    } else if (f.t === 'members') {
      if (!r) return;
      const heldBefore = r.members;
      r.members = f.members || [];
      notifyApprovals(r, heldBefore, r.members);
      applyLooks(heldBefore, r.members);
      if (f.room === state.active) {
        renderBuddies();
        if (callOf(r)) renderListenSwitches(r);  // the call bar's Listening switches: one for each agent (#1059)
        updateRoomEmpty();
        renderComposerMentions();  // an agent just joined or left: who can be @mentioned changed
        if (state.mentionIntent) updatePopover();  // a query with no earlier matches can now have some
        if (state.boardOpen) {
          renderBoard();  // who can use the board may have changed (#249)
          // A departing raiser can put an unconfirmed fix in Needs you (#251).
          if ((r.boards || []).some(function (x) {
            return x.items.some(function (i) { return i.state === 'fixed' && !i.confirmed_by; });
          })) loadBoard(r);
        }
      }
      if (ins && !ins.call && ins.room === f.room) {
        if (!inspectedMember()) memberLeft(ins);
        else {
          renderInspector();  // at once from member_dict; the detail follows
          scheduleRefetch();
        }
      }
    } else if (f.t === 'room') {
      if (!r) return;
      r.settings = f.settings || {};
      if (f.room === state.active) renderStatus();
      if (!isMember(r)) renderTabs();  // a call there shows under Other rooms (§63)
    } else if (f.t === 'pins') {
      if (!r) return;
      r.pins = Array.isArray(f.pins) ? f.pins : [];
      if (f.room === state.active) {
        renderPins();
        markPinned(r);
      }
    } else if (f.t === 'notice') {
      if (f.backup) {
        renderBackupNotice(f.backup, f.text);
        loadBackupStatus(false).catch(function () {});
      }
      if (!f.room || f.room === state.active) renderLocal(f.text, f.level === 'warn');
    } else if (f.t === 'rooms') {
      // hello every room, not only new ones: a close drops this page's subscription, and a
      // reopen (same id, same name) may land before this listing, so nothing looks changed
      loadRooms(true).catch(function () { hello(Array.from(state.rooms.keys())); });
      if (!$('closed-panel').classList.contains('hidden')) loadClosed().catch(function () {});
    } else if (f.t === 'review') {
      if (!r) return;
      // An older HTTP board read may still be in flight. Keep this live frame authoritative.
      r.boardGeneration = (r.boardGeneration || 0) + 1;
      setBoards(r, f.boards);
      if (f.room === state.active) {
        if (state.pastBoards) loadPastBoards(state.pastBoards);
        else renderBoard();
      }
    } else if (f.t === 'icons') {
      // an agent's avatar was set or reset (§29.11): the stylesheet, and the list if Settings shows it
      refreshAgentIcons();
      if (document.getElementById('settings-agent-icons-body')) loadAgentIcons();
    } else if (f.t === 'look') {
      // an agent that has left this room has another look (§29.12): its lines here take it
      if (r && f.agent) applyLooks([], [f.agent]);
    } else if (f.t === 'people') {
      // who is on this switchboard, and who has a page open (#354): the People list
      const owners = showOwners();
      state.everyone = Array.isArray(f.people) ? f.people.filter(function (n) { return typeof n === 'string'; }) : [];
      state.online = new Set(Array.isArray(f.online) ? f.online : []);
      const namesChanged = takeFullNames(f.full_names);
      // a second person arriving (or the second leaving) shows (or hides) each agent's owner in Members
      if (showOwners() !== owners || namesChanged) renderBuddies();
      else renderRoomPeople();
      if (namesChanged) {
        renderPins();
        updateTitle();
        const log = $('log');
        const stick = nearBottom(log);
        renderRows(activeRoom());
        if (stick) log.scrollTop = log.scrollHeight;
      }
      renderComposerMentions();  // who can be @mentioned (and their dot in the popover) changed
      if (state.pop && state.pop.kind === 'mentions') updatePopover();
      renderTabs();  // "joined with" shows only with people (§63)
      syncRoomActions();  // a second person makes Leave possible, the last other one takes it away (§63)
      noteOwnAdmin(f);
    }
  }

  // ------------------------------------------------------------ sheets
  function focusKey(box) {
    const f = document.activeElement;
    return f && box.contains(f) && f.dataset ? f.dataset.focus || null : null;
  }

  // focus the node in box whose data-focus is key; true if it took focus
  function refocus(box, key) {
    if (!key) return false;
    for (const n of box.querySelectorAll('[data-focus]')) {
      if (n.dataset.focus === key) return tryFocus(n);
    }
    return false;
  }

  const SHEETS = ['closed-panel', 'people-panel'];

  function openSheet(id) {
    state.sheetOpener = document.activeElement || null;
    state.sheetOpenerKey = state.sheetOpener && state.sheetOpener.dataset ? state.sheetOpener.dataset.focus || null : null;
    for (const other of SHEETS) if (other !== id) $(other).classList.add('hidden');
    $(id).classList.remove('hidden');
    setNav(false);
  }

  // Focus goes back to the opener if it can still take it. It can't when the phone's rooms
  // drawer closed as the sheet opened (the opener sits in the now hidden drawer), or when the
  // Closed button went away (the last closed room was reopened elsewhere). Then: the Rooms
  // toggle on a phone, else the composer.
  // The people frame names every admin (§51). When this page's own person joins or leaves
  // that list, refetch /api/me and redraw: the sidebar's Admin entry, an open People sheet
  // and Settings > Appearance > Agent icons follow, with no reload. A name that isn't in
  // the frame's people list was renamed; that is not admin being taken away.
  function noteOwnAdmin(f) {
    if (!state.me || !Array.isArray(f.admins) || !Array.isArray(f.people)) return;
    if (f.people.indexOf(state.me.human) < 0) return;
    const mine = f.admins.indexOf(state.me.human) >= 0;
    if (mine === !!state.me.admin) return;
    api('GET', '/api/me').then(function (me) {
      state.me = me;
      $('admin-section').classList.toggle('hidden', !(me && me.admin));
      if (!(me && me.admin) && !$('people-panel').classList.contains('hidden')) closeSheet('people-panel');
      if (!me.can_backup) {
        $('banner-backup').replaceChildren();
        $('banner-backup').classList.add('hidden');
        const backups = document.getElementById('settings-panel-backups');
        if (backups && $('app-dialog').open) $('app-dialog').close();
      }
      const content = document.querySelector('#settings-panel-appearance .settings-panel-content');
      if (!content) return;
      const icons = document.getElementById('settings-agent-icons');
      if (me.can_set_icons && !icons) buildAgentIcons(content);
      else if (!me.can_set_icons && icons) icons.remove();
    }, function () {});
  }

  function closeSheet(id) {
    $(id).classList.add('hidden');
    const back = state.sheetOpener;
    state.sheetOpener = null;
    state.sheetOpenerKey = null;
    if (tryFocus(back)) return;
    if (phone() && tryFocus($('rooms-toggle'))) return;
    $('input').focus();
  }

  // A request that needs a password or passkey check in the last five minutes (§32.4). It asks
  // the broker first (GET /api/me's fresh), so the usual case sends no request that is refused
  // (a browser logs those as errors). If one is needed: the Confirm it's you dialog, for your
  // password (POST /api/signin/check), with Use a passkey beside it when you have one; with no
  // password, your passkey at once (window.SBWebAuthn). Refused anyway ('reauth': the five
  // minutes ran out in between), it checks once more.
  function passkeysHere() {
    const w = window.SBWebAuthn;
    return !!(w && w.supported() && state.me && state.me.hosted && state.me.passkeys);
  }

  async function freshCheck() {
    const me = state.me || {};
    if (me.password) {
      await askPassword();
    } else {
      const w = window.SBWebAuthn;
      if (!w) throw new Error('this page can\'t ask for a passkey');
      if (!w.supported()) throw new Error('this browser can\'t use passkeys');
      await w.signIn();
    }
    if (state.me) state.me.fresh = true;
  }

  // the Confirm it's you dialog: resolves once the broker took your password (or your passkey),
  // rejects if you cancel
  function askPassword() {
    const dlg = $('confirm-dialog');
    const input = $('confirm-password');
    const err = $('confirm-error');
    const ok = $('confirm-ok');
    const pk = $('confirm-passkey');
    $('confirm-user').value = (state.me && (state.me.email || state.me.human)) || '';
    input.value = '';
    err.textContent = '';
    err.classList.add('hidden');
    pk.classList.toggle('hidden', !passkeysHere());
    return new Promise(function (resolve, reject) {
      let done = false;
      function finish(fn, arg) {
        if (done) return;
        done = true;
        $('confirm-form').removeEventListener('submit', onSubmit);
        $('confirm-cancel').removeEventListener('click', onCancel);
        pk.removeEventListener('click', onPasskey);
        dlg.removeEventListener('cancel', onCancel);
        if (dlg.open) dlg.close();
        fn(arg);
      }
      function fail(e) {
        ok.disabled = false;
        pk.disabled = false;
        err.textContent = String(e.message || e);
        err.classList.remove('hidden');
        input.value = '';
        input.focus();
      }
      async function onSubmit(ev) {
        ev.preventDefault();
        ok.disabled = true;
        try {
          await api('POST', '/api/signin/check', { password: input.value });
          finish(resolve);
        } catch (e) {
          fail(e);
        }
      }
      async function onPasskey() {
        pk.disabled = true;
        try {
          await window.SBWebAuthn.signIn();
          finish(resolve);
        } catch (e) {
          fail(e);
        }
      }
      function onCancel(ev) {
        if (ev) ev.preventDefault();
        finish(reject, new Error('cancelled'));
      }
      $('confirm-form').addEventListener('submit', onSubmit);
      $('confirm-cancel').addEventListener('click', onCancel);
      pk.addEventListener('click', onPasskey);
      dlg.addEventListener('cancel', onCancel);
      ok.disabled = false;
      pk.disabled = false;
      if (typeof dlg.showModal === 'function') dlg.showModal();
      input.focus();
    });
  }

  async function withFreshCheck(call) {
    let me;
    try { me = await api('GET', '/api/me'); } catch (e) { me = null; }
    if (me) state.me = me;
    if (me && !me.fresh) await freshCheck();
    try {
      return await call();
    } catch (e) {
      if (e.code !== 'reauth') throw e;
      await freshCheck();
      return call();
    }
  }

  // ------------------------------------------------------------ sign-in
  // The Sign-in sheet (DESIGN.md §31.4, §32.4), on a hosted broker: your password (set or
  // change it), your passkeys where they work (how many, Add a passkey), and Sign out
  // everywhere. Changing either needs a check in the last five minutes (withFreshCheck).
  function passwordCard(me) {
    const card = el('div', 'passkey-card');
    card.id = 'password-card';
    const head = el('div', 'passkey-head');
    head.append(icon('key'), el('span', 'passkey-title', 'Your password'),
      el('span', 'password-state', me.password ? 'set' : 'none'));
    card.append(head);
    const login = me.email ? 'your email, ' + me.email : 'your name, ' + me.human;
    card.append(el('p', 'fine', me.password ? 'You sign in with ' + login + ', and this password.'
      : 'None yet: you sign in with a passkey. Set one to sign in anywhere with ' + login + '.'));
    const form = el('form', 'passkey-add');
    form.id = 'password-form';
    form.setAttribute('autocomplete', 'on');
    const user = el('input', 'sr-only');
    user.type = 'text';
    user.name = 'username';
    user.autocomplete = 'username';
    user.value = me.email || me.human || '';
    user.tabIndex = -1;
    user.readOnly = true;
    user.setAttribute('aria-hidden', 'true');
    const l1 = el('label', null, me.password ? 'New password' : 'Password');
    l1.htmlFor = 'new-password';
    const p1 = el('input');
    p1.type = 'password';
    p1.id = 'new-password';
    p1.autocomplete = 'new-password';
    p1.maxLength = 256;
    const l2 = el('label', null, 'Type it again');
    l2.htmlFor = 'new-password-2';
    const row = el('div', 'passkey-row');
    const p2 = el('input');
    p2.type = 'password';
    p2.id = 'new-password-2';
    p2.autocomplete = 'new-password';
    p2.maxLength = 256;
    const save = btn('btn btn-primary', state.passwordBusy ? 'Saving…' : (me.password ? 'Change' : 'Set password'));
    save.type = 'submit';
    save.id = 'password-save';
    save.disabled = state.passwordBusy;
    row.append(p2, save);
    form.append(user, l1, p1, l2, row);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      setPassword(p1.value, p2.value);
    });
    card.append(form);
    const out = el('div', 'fine passkey-result');
    out.id = 'password-result';
    card.append(out);
    return card;
  }

  function passwordResult(text, bad) {
    const n = document.getElementById('password-result');
    if (n) {
      n.textContent = text;
      n.classList.toggle('bad', !!bad);
    }
  }

  async function setPassword(a, b) {
    if (state.passwordBusy) return;
    if (a !== b) {
      passwordResult('The two passwords are not the same.', true);
      return;
    }
    state.passwordBusy = true;
    renderSettingsAccount();
    try {
      await withFreshCheck(function () { return api('POST', '/api/me/password', { password: a }); });
      state.passwordBusy = false;
      if (state.me) state.me.password = true;
      renderSettingsAccount();
      passwordResult('Saved. Sign in with it from now on.', false);
    } catch (e) {
      state.passwordBusy = false;
      renderSettingsAccount();
      passwordResult(String(e.message || e), true);
    }
  }

  function renderSettingsAccount() {
    if (!$('app-dialog').open || $('app-dialog').dataset.kind !== 'settings') return;
    const body = $('settings-account');
    if (!body) return;  // no Sign-in & security group (a desktop broker, not signed in with a password)
    const me = state.me || {};
    const n = me.passkeys || 0;
    body.replaceChildren();
    if (me.signin) body.append(passwordCard(me));
    if (!me.hosted) return;

    // your passkeys, and adding one: a name and the button on one row
    const card = el('div', 'passkey-card');
    const head = el('div', 'passkey-head');
    head.append(icon('key'), el('span', 'passkey-title', 'Your passkeys'),
      el('span', 'passkey-count', n ? plural(n, 'passkey', 'passkeys') : 'none yet'));
    card.append(head);
    card.append(el('p', 'fine', n ? 'Any of them signs you in, instead of your password.'
      : 'None yet. A passkey signs you in with Touch ID, Windows Hello, your phone or a security key.'));
    const form = el('form', 'passkey-add');
    form.id = 'passkey-add';
    form.setAttribute('autocomplete', 'off');
    const label = el('label', null, 'Name the new passkey');
    label.htmlFor = 'passkey-name';
    const row = el('div', 'passkey-row');
    const input = el('input');
    input.type = 'text';
    input.id = 'passkey-name';
    input.name = 'name';
    input.maxLength = 40;
    input.spellcheck = false;
    input.placeholder = 'phone, security key, this Mac';
    const add = btn('btn btn-primary', state.passkeyBusy ? 'Waiting…' : 'Add a passkey');
    add.type = 'submit';
    add.id = 'passkey-add-btn';
    add.disabled = state.passkeyBusy || !me.hosted;
    add.title = me.fresh ? 'register a new passkey for this switchboard'
      : 'asks you to confirm it\'s you first, then registers the new one';
    row.append(input, add);
    form.append(label, row);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      addPasskey((input.value || '').trim() || 'passkey');
    });
    card.append(form);
    const out = el('div', 'fine passkey-result');
    out.id = 'passkey-result';
    card.append(out);
    body.append(card);

    body.append(signOutCard());
  }

  // every browser you're signed in to signed out; your password and passkeys stay
  function signOutCard() {
    const all = el('div', 'passkey-card');
    const head2 = el('div', 'passkey-head');
    head2.append(icon('logout'), el('span', 'passkey-title', 'Sign out everywhere'));
    all.append(head2);
    all.append(el('p', 'fine', 'Signed in somewhere you no longer trust? Every browser you\'re signed in to is signed'
      + ' out, this one included. Your password and passkeys stay, and nobody else is signed out.'));
    const btns = el('div', 'dialog-buttons');
    const so = btn('btn', 'Sign out everywhere');
    so.id = 'logout-all';
    so.addEventListener('click', logoutEverywhere);
    btns.append(so);
    all.append(btns);
    return all;
  }

  function passkeyResult(text, bad) {
    const n = document.getElementById('passkey-result');
    if (n) {
      n.textContent = text;
      n.classList.toggle('bad', !!bad);
    }
  }

  async function addPasskey(name) {
    if (state.passkeyBusy || !window.SBWebAuthn) return;
    if (!window.SBWebAuthn.supported()) {
      passkeyResult('this browser can\'t create passkeys', true);
      return;
    }
    state.passkeyBusy = true;
    renderSettingsAccount();
    try {
      const res = await window.SBWebAuthn.addPasskey(name);
      state.passkeyBusy = false;
      if (state.me) {
        state.me.passkeys = res.passkeys;
        state.me.fresh = true;
      }
      renderSettingsAccount();
      passkeyResult('added "' + res.name + '"', false);
    } catch (e) {
      state.passkeyBusy = false;
      renderSettingsAccount();
      passkeyResult(String(e.message || e), true);
    }
  }

  async function logoutEverywhere() {
    // The shared modal must close before its next confirmation can open.
    if ($('app-dialog').open && $('app-dialog').dataset.kind === 'settings') $('app-dialog').close('cancel');
    if (!await confirmDialog('Sign out everywhere?',
      'Every browser, including this one, signs out. Your password and passkeys stay.', 'Sign out', true)) return;
    try { await api('POST', '/logout', { all: true }); } catch (e) { /* already signed out */ }
    location.replace('/');
  }

  // What a blank Wake budget / Hop limit default falls back to (#131): only shown with a
  // concrete number when nobody's own default currently applies (``info.source`` says so),
  // since a value already set by this person isn't what blank would fall back to.
  function wakeSourceText(inputValue, info, unit) {
    if (inputValue !== '') return '';
    if (info && info.source !== 'your default') {
      return 'Blank uses ' + info.value + (unit || '') + ', '
        + (info.source === 'config.toml' ? 'from config.toml.' : 'the built-in default.');
    }
    return 'Leave blank to use config.toml’s value, or the built-in default.';
  }

  // Settings' groups (#232): Profile, Appearance, New rooms, Agents (#382), Files for an admin
  // (#544), and Sign-in &
  // security where there's a password or passkeys to show today (a hosted broker, or
  // state.me.signin).
  const SETTINGS_GROUPS = [
    { key: 'profile', label: 'Profile', icon: 'person' },
    { key: 'appearance', label: 'Appearance', icon: 'contrast' },
    { key: 'rooms', label: 'New rooms', icon: 'hash' },
    { key: 'agents', label: 'Agents', icon: 'terminal' },
    { key: 'files', label: 'Files', icon: 'clip' },
    { key: 'links', label: 'Links', icon: 'hash' },
    { key: 'backups', label: 'Backups', icon: 'clip' },
    { key: 'security', label: 'Sign-in & security', icon: 'key' },
  ];

  // The one footer of every Settings panel whose fields are saved together (#995): "Unsaved
  // changes", the status, Discard, then Save as the one primary action, pinned under the panel's
  // scrolling body. `fields` are inputs, textareas or checkboxes; a panel whose draft is not a
  // set of fields (the link rules) passes `opts.read` (the draft as a string), `opts.write` (put
  // such a string back) and `opts.focus`, and calls `bar.changed()` when its draft moves.
  // A field and the hint under it, 4 px apart (UI.md, "Spacing says what belongs together"),
  // so the panel's 12 px between fields doesn't push the hint away from what it explains.
  function settingsField() {
    const box = el('div', 'settings-field');
    box.append.apply(box, arguments);
    return box;
  }

  function settingsSaveBar(panel, key, fields, save, status, afterReset, opts) {
    const content = el('div', 'settings-panel-content');
    while (panel.firstChild) content.append(panel.firstChild);
    const bar = el('div', 'settings-savebar');
    const dirty = el('span', 'settings-savebar-dirty', 'Unsaved changes');
    dirty.id = 'settings-' + key + '-dirty';
    const discard = btn('btn', 'Discard');
    discard.id = 'settings-' + key + '-discard';
    bar.append(dirty, status, discard, save);
    panel.append(content, bar);
    const custom = opts || null;
    const read = function (field) { return field.type === 'checkbox' ? field.checked : field.value; };
    const snapshot = function () { return custom ? [custom.read()] : fields.map(read); };
    let saved = snapshot();
    let busy = false;
    let saveWasFocused = false;
    function update() {
      const now = snapshot();
      const changed = now.some(function (value, i) { return value !== saved[i]; });
      dirty.classList.toggle('hidden', !changed);
      discard.disabled = busy || !changed;
      save.disabled = busy || !changed;
    }
    fields.forEach(function (field) {
      const onEdit = function () { status.textContent = ''; update(); };
      field.addEventListener('input', onEdit);
      if (field.type === 'checkbox') field.addEventListener('change', onEdit);
    });
    discard.addEventListener('click', function () {
      if (custom) custom.write(saved[0]);
      else fields.forEach(function (field, i) {
        if (field.type === 'checkbox') field.checked = saved[i]; else field.value = saved[i];
      });
      status.textContent = '';
      status.classList.remove('bad');
      if (afterReset) afterReset();
      update();
      (custom ? custom.focus : fields[0]).focus();
    });
    update();
    return {
      saving: function (value) {
        if (value) saveWasFocused = document.activeElement === save;
        busy = value;
        update();
        if (!value && saveWasFocused && save.disabled) (custom ? custom.focus : fields[0]).focus();
        if (!value) saveWasFocused = false;
      },
      // what is on the page now is the saved state; `values` is the old way to say it
      saved: function (values) { saved = custom || !values ? snapshot() : values; update(); },
      changed: update,
    };
  }

  function buildSettingsProfile(panel) {
    // Your name (#114, DESIGN.md §41): your first and last name, and your name in the rooms,
    // which others @mention and every agent takes your messages under
    const me = state.me || {};
    panel.append(el('h3', null, 'Profile'), el('p', 'fine', 'How you show up to people and agents.'));
    function youField(id, labelText, value, maxLength) {
      const label = el('label', 'settings-label', labelText);
      label.setAttribute('for', id);
      const input = el('input');
      input.type = 'text';
      input.id = id;
      input.maxLength = maxLength;
      input.spellcheck = false;
      input.value = value || '';
      return [label, input];
    }
    const [firstLabel, firstInput] = youField('settings-first', 'First name', me.first_name, 64);
    const [lastLabel, lastInput] = youField('settings-last', 'Last name', me.last_name, 64);
    const [nameLabel, nameInput] = youField('settings-name', 'Your name in the rooms', me.human, 24);
    nameInput.autocapitalize = 'none';
    const nameNote = el('p', 'fine', me.name_locked
      ? 'Set when switchboard starts (SWITCHBOARD_HUMAN_NAME), so it can’t be changed here.'
      : 'What others @mention, and what agents take your messages under. Your earlier messages keep the name they were sent with.');
    nameNote.id = 'settings-name-note';
    nameInput.readOnly = !!me.name_locked;
    const names = el('div', 'person-names');
    const f1 = el('div', 'person-field');
    f1.append(firstLabel, firstInput);
    const f2 = el('div', 'person-field');
    f2.append(lastLabel, lastInput);
    names.append(f1, f2);
    const youSave = btn('btn-primary', 'Save');
    youSave.id = 'settings-name-save';
    const youStatus = el('span', 'fine');
    youStatus.id = 'settings-name-status';
    youStatus.setAttribute('role', 'status');
    const bar = settingsSaveBar(panel, 'profile', [firstInput, lastInput, nameInput], youSave, youStatus);
    youSave.addEventListener('click', async function () {
      const submitted = [firstInput.value, lastInput.value, nameInput.value];
      const body = { first_name: submitted[0].trim() || null, last_name: submitted[1].trim() || null };
      const name = submitted[2].trim().toLowerCase();
      const renaming = !me.name_locked && name !== String((state.me || {}).human || '').toLowerCase();
      if (renaming) {
        if (!PERSON_NAME.test(name)) {
          youStatus.textContent = 'A name looks like bob or bob-k: a letter first, then letters, digits, _ or -, at most 24.';
          youStatus.classList.add('bad');
          return;
        }
        body.name = name;
      }
      bar.saving(true);
      try {
        const call = function () { return api('POST', '/api/me/name', body); };
        // a new name in the rooms on a hosted broker asks you to confirm it's you, as a password does
        await (renaming && state.me && state.me.signin ? withFreshCheck(call) : call());
        state.me = await api('GET', '/api/me');
        renderBuddies();
        updateTitle();
        youStatus.textContent = 'Saved';
        youStatus.classList.remove('bad');
        bar.saved(submitted);
      } catch (e) {
        youStatus.textContent = String(e.message || e);
        youStatus.classList.add('bad');
      } finally { bar.saving(false); }
    });
    // Fields belong in the scrolling content; the bar stays at its foot.
    panel.querySelector('.settings-panel-content').append(names, settingsField(nameLabel, nameInput, nameNote));
    buildNotifySetting(panel.querySelector('.settings-panel-content'));
  }

  // Settings → Profile → Notifications (#723): the on/off, and the browser's own permission prompt from this click
  function buildNotifySetting(box) {
    box.append(el('h3', null, 'Notifications'),
      el('p', 'fine', 'When switchboard is not the window you are in (another tab, another app, a call), your browser shows a'
        + ' notification when something needs you: a message to you, a review that needs your call, or an agent waiting for'
        + ' your approval. Clicking it opens the item.'));
    const row = el('label', 'check-row');
    const box1 = el('input');
    box1.type = 'checkbox';
    box1.id = 'settings-notify';
    row.append(box1, el('span', null, 'Show notifications when switchboard is not in front'));
    const status = el('p', 'fine');
    status.id = 'settings-notify-status';
    const textRow = el('label', 'check-row');
    const textBox = el('input');
    textBox.type = 'checkbox';
    textBox.id = 'settings-notify-text';
    textRow.append(textBox, el('span', null, 'Show message text in notifications'));
    const textNote = el('p', 'fine', 'On: a notification shows the first line of the message. Off: it says only that there is'
      + ' a message, for a lock screen or a screen share. This is yours, in every browser you sign in to.');
    const notifyHint = el('p', 'fine', 'The browser draws it and nothing is sent to anyone. This is for this browser only.');
    box.append(settingsField(row, notifyHint, status), settingsField(textRow, textNote));
    function show() {
      textBox.checked = notifyTextOn();
      if (!notifySupported()) {
        box1.disabled = true;
        status.textContent = 'This browser can\u2019t show notifications here.';
        return;
      }
      box1.checked = notifyOn() && Notification.permission === 'granted';
      status.textContent = Notification.permission === 'denied'
        ? 'Notifications are blocked for this site. Allow them in the browser\u2019s site settings, then turn this on.' : '';
    }
    box1.addEventListener('change', async function () {
      let want = box1.checked;
      if (want && Notification.permission === 'default') {
        let got = 'denied';
        try { got = await Notification.requestPermission(); } catch (e) { /* denied */ }
        want = got === 'granted';
      } else if (want) {
        want = Notification.permission === 'granted';
      }
      try {
        const res = await api('PUT', '/api/me/notify', { on: want });
        state.me.notify = res.notify;
      } catch (e) {
        show();
        status.textContent = String(e.message || e);
        return;
      }
      show();
    });
    textBox.addEventListener('change', async function () {
      try {
        const res = await api('PUT', '/api/me/notify', { text: textBox.checked });
        state.me.notify_text = res.notify_text;
      } catch (e) {
        show();
        status.textContent = String(e.message || e);
        return;
      }
      show();
    });
    show();
    buildWebhookSetting(box);
  }

  // A webhook route's answer goes into state.me as it is when the answer lands (§62.2). `state.me.webhook = await`
  // reads state.me before the await: a GET /api/me that landed meanwhile (Settings asks for one as it opens)
  // replaced it, the answer went into the old object, and the sheet drew the older one: every part off.
  function keepWebhook(hook) {
    state.me.webhook = hook;
    return hook;
  }

  // Settings → Profile → Webhook (#723, DESIGN.md §62): a URL the broker posts "you're needed" to when something has
  // waited on you and you have not opened it. The address is a secret: the page never gets it back, only its host.
  function buildWebhookSetting(box) {
    const w = function () { return (state.me && state.me.webhook) || { set: false, wait_min: 5, last: null }; };
    box.append(el('h3', null, 'Webhook'),
      el('p', 'fine', 'When something needs you (a message to you, a review that needs your call, an agent waiting for your'
        + ' approval) and you have not opened it after the wait below, switchboard sends one short JSON POST to this address:'
        + ' who and where, and a link. Never the message. Opening the item stops it. A Slack incoming webhook, a Discord'
        + ' webhook or an ntfy topic works. The address must be https, and the broker only posts to public addresses unless'
        + ' its operator allows more.'));
    const urlLabel = el('label', 'settings-label', 'Webhook address');
    urlLabel.setAttribute('for', 'settings-webhook-url');
    const url = el('input');
    url.type = 'text';
    url.id = 'settings-webhook-url';
    url.autocomplete = 'off';
    url.spellcheck = false;
    url.maxLength = 500;
    url.autocapitalize = 'none';
    const waitLabel = el('label', 'settings-label', 'Wait before sending (minutes)');
    waitLabel.setAttribute('for', 'settings-webhook-wait');
    const wait = el('input');
    wait.type = 'number';
    wait.id = 'settings-webhook-wait';
    wait.min = '1';
    wait.max = '120';
    wait.step = '1';
    const note = el('p', 'fine');
    note.id = 'settings-webhook-note';
    // a stored webhook that fails today's checks is not used, and says why here (#923, F12)
    const problem = el('p', 'fine bad');
    problem.id = 'settings-webhook-problem';
    problem.hidden = true;
    const status = el('p', 'fine');
    status.id = 'settings-webhook-status';
    status.setAttribute('role', 'status');
    const save = btn('btn-primary', 'Save');
    save.id = 'settings-webhook-save';
    const test = btn('btn', 'Send a test');
    test.id = 'settings-webhook-test';
    const remove = btn('btn', 'Remove');
    remove.id = 'settings-webhook-remove';
    const bar = el('div', 'settings-actions');
    bar.append(save, test, remove);
    box.append(problem, urlLabel, url, waitLabel, wait, note, bar, status);
    function say(text, bad) {
      status.textContent = text;
      status.classList.toggle('bad', !!bad);
    }
    // why a saved webhook is not used, and what fixes it; every part of it is set as text, never as HTML
    function problemText(cur) {
      if (!cur.set || cur.usable !== false) return '';
      const zone = (cur.quiet && cur.quiet.tz) || '';
      if (cur.problem === 'zone') {
        return 'This webhook is not used: its quiet hours are in a time zone this switchboard does not know ('
          + zone + '). Turn quiet hours off, or save a time zone it knows, below.';
      }
      if (cur.problem === 'address') {
        return 'This webhook is not used: its address is not one switchboard accepts now. Paste a new address'
          + ' and save it, or remove the webhook.';
      }
      if (cur.problem === 'second_address') {
        return 'This webhook is not used: its second address is not one switchboard accepts now. Save a new'
          + ' second address or remove the second alert, below.';
      }
      return 'This webhook is not used: one of its saved settings is not valid now. Save each section again, or'
        + ' remove the webhook.';
    }
    // full: the form is filled again from what is saved, and the status is the last post's; otherwise only
    // the labels and what can be pressed, so a draft typed here survives a save in another section (#923)
    function showFirst(full) {
      const cur = w();
      const usable = cur.set && cur.usable !== false;
      url.placeholder = cur.set ? 'Set. Paste a new address to replace it.' : 'https://…';
      const host = cur.host ? ' ' + cur.host : '';
      if (!cur.set) note.textContent = 'No webhook yet.';
      else if (usable) note.textContent = 'Posting to' + host + ' (the rest of the address is kept secret).';
      else note.textContent = 'Saved for' + (host || ' an address') + ', and not used until it is fixed.';
      problem.textContent = problemText(cur);
      problem.hidden = !problem.textContent;
      test.disabled = !usable;
      remove.disabled = !cur.set;
      if (!full) return;
      url.value = '';
      wait.value = String(cur.wait_min || 5);
      const last = cur.last;
      if (last) say(last.ok ? 'The last post went through.' : 'The last post failed: ' + last.error, !last.ok);
      else say('', false);
    }
    // while a request is out every button of the webhook section waits; afterwards show() sets them again
    async function call(method, path, body) {
      const buttons = Array.from(box.querySelectorAll('button[id^="settings-webhook-"]'));
      const was = buttons.map(function (b) { return b.disabled; });
      for (const b of buttons) b.disabled = true;
      try {
        return await api(method, path, body);
      } finally {
        buttons.forEach(function (b, i) { b.disabled = was[i]; });
      }
    }
    save.addEventListener('click', async function () {
      const body = { wait_min: Number(wait.value) };
      if (url.value.trim()) body.url = url.value.trim();
      else if (!w().set) { say('Paste the address to post to.', true); return; }
      try {
        say('Saving…', false);
        keepWebhook(await call('PUT', '/api/me/webhook', body));
        refresh('first');
        say('Saved.', false);
      } catch (e) { say(String(e.message || e), true); }
    });
    // each address's result is shown in its own section, from this answer, never from a stored status (#923)
    test.addEventListener('click', async function () {
      try {
        const res = await call('POST', '/api/me/webhook/test', {});
        state.me.webhook = res.webhook;
        refresh(null);
        const two = res.second;
        if (!two) say(res.ok ? 'The test went through.' : 'The test failed: ' + res.error, !res.ok);
        else {
          say(res.ok ? 'The test went through to the first address.'
            : 'The test failed at the first address: ' + res.error, !res.ok);
          second.say(two.ok ? 'The test went through to the second address.'
            : 'The test failed at the second address: ' + two.error, !two.ok);
        }
      } catch (e) {
        // a test that stopped (the settings changed while it ran, #923 F15) has no result for either address:
        // its one line takes the place of both, so an earlier test's second result is not left showing
        say(String(e.message || e), true);
        second.say('', false);
      }
    });
    remove.addEventListener('click', async function () {
      try {
        keepWebhook(await call('DELETE', '/api/me/webhook'));
        refresh('all');
        say('Removed.', false);
      } catch (e) { say(String(e.message || e), true); }
    });
    // after a save only that section is filled again; the others get their labels (#923)
    function refresh(which) {
      showFirst(which === 'first' || which === 'all');
      second.show(which === 'second' || which === 'all');
      quiet.show(which === 'quiet' || which === 'all');
    }
    const second = buildWebhookSecond(box, w, call, refresh);
    const quiet = buildWebhookQuiet(box, w, call, refresh);
    refresh('all');
  }

  // Webhook → Second alert (#923, DESIGN.md §62.4): another address, posted once if the item still waits a set time
  // after the first alert. The same rules as the first address: https, public, never shown back (its host only).
  function buildWebhookSecond(box, w, call, refresh) {
    box.append(el('h4', 'settings-sub', 'Second alert'),
      el('p', 'fine', 'If something still needs you this long after the first alert, switchboard posts once more, to a'
        + ' second address: an ntfy topic at top priority, or a flow that texts you or rings your phone. It goes whether'
        + ' or not the first post went through, and opening the item stops it the same way. Both addresses share the'
        + ' limit of 12 posts an hour.'));
    const urlLabel = el('label', 'settings-label', 'Second address');
    urlLabel.setAttribute('for', 'settings-webhook-second-url');
    const url = el('input');
    url.type = 'text';
    url.id = 'settings-webhook-second-url';
    url.autocomplete = 'off';
    url.spellcheck = false;
    url.maxLength = 500;
    url.autocapitalize = 'none';
    const afterLabel = el('label', 'settings-label', 'Minutes after the first alert');
    afterLabel.setAttribute('for', 'settings-webhook-second-after');
    const after = el('input');
    after.type = 'number';
    after.id = 'settings-webhook-second-after';
    after.min = '5';
    after.max = '240';
    after.step = '1';
    const note = el('p', 'fine');
    note.id = 'settings-webhook-second-note';
    const status = el('p', 'fine');
    status.id = 'settings-webhook-second-status';
    status.setAttribute('role', 'status');
    const save = btn('btn', 'Save second alert');
    save.id = 'settings-webhook-second-save';
    const remove = btn('btn', 'Remove second alert');
    remove.id = 'settings-webhook-second-remove';
    const bar = el('div', 'settings-actions');
    bar.append(save, remove);
    box.append(urlLabel, url, afterLabel, after, note, bar, status);
    function say(text, bad) {
      status.textContent = text;
      status.classList.toggle('bad', !!bad);
    }
    function show(full) {
      const cur = w();
      const two = cur.second || { set: false, after_min: 20, last: null };
      url.placeholder = two.set ? 'Set. Paste a new address to replace it.' : 'https://…';
      url.disabled = after.disabled = save.disabled = !cur.set;
      remove.disabled = !cur.set || !two.set;
      if (!cur.set) note.textContent = 'Save a webhook address above first.';
      else if (two.set) {
        note.textContent = 'Second alert to ' + (two.host || 'an address') + ' (the rest of the address is kept secret).';
      }
      else note.textContent = 'No second alert.';
      if (!full) return;
      url.value = '';
      after.value = String(two.after_min || 20);
      const last = two.set ? two.last : null;
      if (last) say(last.ok ? 'The last second alert went through.' : 'The last second alert failed: ' + last.error, !last.ok);
      else say('', false);
    }
    save.addEventListener('click', async function () {
      const body = { second_after_min: Number(after.value) };
      if (url.value.trim()) body.second_url = url.value.trim();
      else if (!(w().second || {}).set) { say('Paste the second address.', true); return; }
      try {
        say('Saving…', false);
        keepWebhook(await call('PUT', '/api/me/webhook', body));
        refresh('second');
        say('Second alert saved.', false);
      } catch (e) { say(String(e.message || e), true); }
    });
    remove.addEventListener('click', async function () {
      try {
        keepWebhook(await call('PUT', '/api/me/webhook', { second_url: null }));
        refresh('second');
        say('Second alert removed.', false);
        save.focus();
      } catch (e) { say(String(e.message || e), true); }
    });
    return { show: show, say: say };
  }

  // Webhook → Quiet hours (#923, DESIGN.md §62.4): a span in the person's own time zone when nothing is sent but the
  // kinds they mark. The zone is proposed from the browser and kept as its IANA name; the server refuses one it does
  // not know.
  function buildWebhookQuiet(box, w, call, refresh) {
    const kinds = [['approval', 'An agent waiting for your approval'], ['question', 'A message to you'],
      ['board', 'A review that needs your call']];
    box.append(el('h4', 'settings-sub', 'Quiet hours'),
      el('p', 'fine', 'Between these times nothing is sent, first or second alert, except what you tick below. What waited'
        + ' is sent when they end, if it still needs you. Send a test always goes.'));
    const times = el('div', 'settings-quiet-times');
    function timeField(id, text) {
      const wrap = el('div', 'settings-quiet-time');
      const label = el('label', 'settings-label', text);
      label.setAttribute('for', id);
      const input = el('input');
      input.type = 'time';
      input.id = id;
      wrap.append(label, input);
      times.append(wrap);
      return input;
    }
    const from = timeField('settings-webhook-quiet-from', 'From');
    const to = timeField('settings-webhook-quiet-to', 'To');
    const tzLabel = el('label', 'settings-label', 'Time zone');
    tzLabel.setAttribute('for', 'settings-webhook-quiet-tz');
    const tz = el('input');
    tz.type = 'text';
    tz.id = 'settings-webhook-quiet-tz';
    tz.autocomplete = 'off';
    tz.spellcheck = false;
    tz.maxLength = 64;
    tz.autocapitalize = 'none';
    const group = el('fieldset', 'settings-quiet-always');
    group.append(el('legend', 'settings-label', 'Sent anyway'));
    const boxes = {};
    for (const [kind, text] of kinds) {
      const row = el('label', 'check-row');
      const c = el('input');
      c.type = 'checkbox';
      c.id = 'settings-webhook-quiet-always-' + kind;
      boxes[kind] = c;
      row.append(c, el('span', null, text));
      group.append(row);
    }
    const note = el('p', 'fine');
    note.id = 'settings-webhook-quiet-note';
    const status = el('p', 'fine');
    status.id = 'settings-webhook-quiet-status';
    status.setAttribute('role', 'status');
    const save = btn('btn', 'Save quiet hours');
    save.id = 'settings-webhook-quiet-save';
    const remove = btn('btn', 'Turn off quiet hours');
    remove.id = 'settings-webhook-quiet-remove';
    const bar = el('div', 'settings-actions');
    bar.append(save, remove);
    box.append(times, tzLabel, tz, group, note, bar, status);
    function browserZone() {
      try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (_) { return ''; }
    }
    function say(text, bad) {
      status.textContent = text;
      status.classList.toggle('bad', !!bad);
    }
    function show(full) {
      const cur = w();
      const q = cur.quiet || { set: false, from: '22:00', to: '07:00', tz: null, always: ['approval'] };
      if (full) {
        from.value = q.from || '22:00';
        to.value = q.to || '07:00';
        tz.value = q.tz || browserZone();
        for (const [kind] of kinds) boxes[kind].checked = (q.always || []).indexOf(kind) >= 0;
      }
      for (const f of [from, to, tz, save].concat(Object.values(boxes))) f.disabled = !cur.set;
      remove.disabled = !cur.set || !q.set;
      if (!cur.set) note.textContent = 'Save a webhook address above first.';
      else if (q.set) note.textContent = 'Quiet from ' + q.from + ' to ' + q.to + ', ' + q.tz + '.';
      else note.textContent = 'No quiet hours.';
    }
    save.addEventListener('click', async function () {
      if (!from.value || !to.value) { say('Give a start and an end time.', true); return; }
      const always = kinds.map(function (k) { return k[0]; }).filter(function (k) { return boxes[k].checked; });
      const body = { quiet: { from: from.value.slice(0, 5), to: to.value.slice(0, 5), tz: tz.value.trim(), always: always } };
      try {
        say('Saving…', false);
        keepWebhook(await call('PUT', '/api/me/webhook', body));
        refresh('quiet');
        say('Quiet hours saved.', false);
      } catch (e) { say(String(e.message || e), true); }
    });
    remove.addEventListener('click', async function () {
      try {
        keepWebhook(await call('PUT', '/api/me/webhook', { quiet: null }));
        refresh('quiet');
        say('Quiet hours turned off.', false);
        save.focus();
      } catch (e) { say(String(e.message || e), true); }
    });
    return { show: show };
  }

  function buildSettingsAppearance(panel) {
    panel.append(el('h3', null, 'Appearance'), el('p', 'fine',
      'Saved to your account: every browser where you sign in looks the same. Changes apply at once.'));
    const themeLabel = el('span', 'settings-label', 'Theme');
    const choices = el('div', 'settings-theme-options');
    choices.setAttribute('role', 'group');
    choices.setAttribute('aria-label', 'Theme');
    const current = ((state.me || {}).preferences || {}).theme || 'system';
    for (const [value, label] of [['system', 'System'], ['light', 'Light'], ['dark', 'Dark']]) {
      const option = btn('settings-theme-option', label);
      option.id = 'settings-theme-' + value;
      option.setAttribute('aria-pressed', String(value === current));
      option.addEventListener('click', async function () {
        if (value === (((state.me || {}).preferences || {}).theme || 'system')) return;
        for (const button of panel.querySelectorAll('button')) button.disabled = true;
        try {
          const result = await api('PUT', '/api/me/preferences', { theme: value });
          state.me.preferences = result.preferences;
          document.documentElement.dataset.theme = result.preferences.theme;
          if (whiteboard) whiteboard.theme();
          window.dispatchEvent(new Event('switchboard-theme-change'));
          for (const button of choices.children) {
            button.setAttribute('aria-pressed', String(button.id === 'settings-theme-' + result.preferences.theme));
          }
          $('settings-error').textContent = '';
        } catch (e) {
          $('settings-error').textContent = String(e.message || e);
        } finally {
          for (const button of panel.querySelectorAll('button')) button.disabled = false;
        }
      });
      choices.append(option);
    }
    const error = el('p', 'app-dialog-error');
    error.id = 'settings-error';
    error.setAttribute('role', 'alert');
    panel.append(themeLabel, choices, error);

    const sizeLabel = el('span', 'settings-label', 'Text size');
    const sizeChoices = el('div', 'settings-theme-options settings-text-options');
    sizeChoices.setAttribute('role', 'group');
    sizeChoices.setAttribute('aria-label', 'Text size');
    const currentSize = ((state.me || {}).preferences || {}).text_size || 'default';
    for (const [value, label] of [['small', 'Small'], ['default', 'Default'], ['large', 'Large'],
      ['larger', 'Larger']]) {
      const option = btn('settings-theme-option', label);
      option.id = 'settings-text-' + value;
      option.setAttribute('aria-pressed', String(value === currentSize));
      option.addEventListener('click', async function () {
        if (value === (((state.me || {}).preferences || {}).text_size || 'default')) return;
        for (const button of panel.querySelectorAll('button')) button.disabled = true;
        try {
          const result = await api('PUT', '/api/me/preferences', { text_size: value });
          state.me.preferences = result.preferences;
          document.documentElement.dataset.textSize = result.preferences.text_size;
          for (const button of sizeChoices.children) {
            button.setAttribute('aria-pressed', String(button.id === 'settings-text-' + result.preferences.text_size));
          }
          $('settings-error').textContent = '';
        } catch (e) {
          $('settings-error').textContent = String(e.message || e);
        } finally {
          for (const button of panel.querySelectorAll('button')) button.disabled = false;
        }
      });
      sizeChoices.append(option);
    }
    panel.append(sizeLabel, sizeChoices);
    if (talk) buildReadAloud(panel);
    if ((state.me || {}).can_set_icons) buildAgentIcons(panel);
  }

  function readsAloud() { return ((state.me || {}).preferences || {}).read_aloud !== false; }

  // The pair on the page, by id: a save or a check may land after its sheet was closed and opened again.
  function markReadAloud() {
    for (const [id, value] of [['settings-aloud-on', true], ['settings-aloud-off', false]]) {
      const option = $(id);
      if (option) option.setAttribute('aria-pressed', String(value === readsAloud()));
    }
  }

  // Whether the reply to a message they spoke is read aloud (§65.4), on every browser of theirs
  function buildReadAloud(panel) {
    const choices = el('div', 'settings-theme-options');
    choices.setAttribute('role', 'group');
    choices.setAttribute('aria-label', 'Read replies aloud');
    for (const [value, label] of [[true, 'On'], [false, 'Off']]) {
      const option = btn('settings-theme-option', label);
      option.id = 'settings-aloud-' + (value ? 'on' : 'off');
      option.setAttribute('aria-pressed', String(value === readsAloud()));
      option.addEventListener('click', async function () {
        if (value === readsAloud()) return;
        for (const button of panel.querySelectorAll('button')) button.disabled = true;
        try {
          const result = await api('PUT', '/api/me/preferences', { read_aloud: value });
          state.me.preferences = result.preferences;  // read after the await, as keepWebhook says
          if (!value) {
            state.aloud = null;
            talk.hush();
          }
          $('settings-error').textContent = '';
        } catch (e) {
          $('settings-error').textContent = String(e.message || e);
        } finally {
          markReadAloud();
          for (const button of panel.querySelectorAll('button')) button.disabled = false;
        }
      });
      choices.append(option);
    }
    panel.append(el('span', 'settings-label', 'Read replies aloud'), choices,
      el('p', 'fine', 'After you send a message you spoke with Talk, the reply is read to you.'));
  }

  // ------------------------------------------- the agents' avatars (#498, DESIGN.md §29.11)
  // Settings → Appearance → Agent icons, for an admin (the one person on a desktop broker): per harness, a
  // light and a dark image to upload, a preview of each, and Reset. The wording is the maintainer's.
  const ICON_HEADING = "Customize your coding harnesses' avatars!";
  const ICON_TIP = "Some companies don't allow their logos to be used, so switchboard can't ship them. "
    + "You're welcome to upload any replacement you like.";

  function buildAgentIcons(panel) {
    const section = el('section', 'agent-icons');
    section.id = 'settings-agent-icons';
    section.setAttribute('aria-labelledby', 'agent-icons-title');
    const head = el('div', 'agent-icons-head');
    const title = el('h4', 'agent-icons-title', ICON_HEADING);
    title.id = 'agent-icons-title';
    // the info button: a real button (so the keyboard reaches it), described by the tip it shows on
    // hover (where there is one), on keyboard focus and on a tap. Esc hides the tip first, and Settings
    // only on a second Esc; the tip is back on the next hover or focus.
    const wrap = el('span', 'info-wrap');
    const info = btn('info-btn', null);
    info.id = 'agent-icons-info';
    info.setAttribute('aria-label', "Why switchboard doesn't ship these avatars");
    info.setAttribute('aria-describedby', 'agent-icons-tip');
    info.append(icon('info'));
    const tip = el('span', 'info-tip', ICON_TIP);
    tip.id = 'agent-icons-tip';
    tip.setAttribute('role', 'tooltip');
    const tipShown = function () {
      return !wrap.classList.contains('tip-dismissed')
        && (wrap.classList.contains('tip-open') || wrap.matches(':hover') || info.matches(':focus-visible'));
    };
    info.addEventListener('click', function () {
      wrap.classList.remove('tip-dismissed');
      wrap.classList.toggle('tip-open');
    });
    info.addEventListener('blur', function () { wrap.classList.remove('tip-open', 'tip-dismissed'); });
    wrap.addEventListener('mouseenter', function () { wrap.classList.remove('tip-dismissed'); });
    info.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && tipShown()) {
        wrap.classList.remove('tip-open');
        wrap.classList.add('tip-dismissed');
        ev.preventDefault();
        ev.stopPropagation();
      }
    });
    wrap.append(info, tip);
    head.append(title, wrap);
    const body = el('div', 'agent-icons-body');
    body.id = 'settings-agent-icons-body';
    // two lines that stay in the page between renders, so a screen reader hears the change in them
    const status = el('p', 'fine agent-icons-status');
    status.id = 'agent-icons-status';
    status.setAttribute('role', 'status');
    const error = el('p', 'app-dialog-error agent-icons-error');
    error.id = 'agent-icons-error';
    error.setAttribute('role', 'alert');
    section.append(head, el('p', 'fine', 'A PNG or a WebP, up to 256 KB and 512 × 512 pixels: one image for the light'
      + ' theme and one for the dark. With only one, it is used for both. Everyone on this switchboard sees them.'),
    body, status, error);
    panel.append(section);
    state.agentIconRefs = { body: body, status: status, error: error };
    state.agentIcons = null;
    state.agentIconMsg = null;
    state.agentIconBusy = false;
    renderAgentIcons();
    loadAgentIcons();
  }

  function loadAgentIcons() {
    return api('GET', '/api/agent-icons').then(function (res) {
      state.agentIcons = res;
      renderAgentIcons();
    }, function (e) {
      state.agentIconMsg = { text: String(e.message || e), bad: true };
      renderAgentIcons();
    });
  }

  // The stylesheet for uploaded avatars is linked from index.html, so it is there at first paint. When
  // an avatar is set or reset with the page open (here, or on another page: an `icons` frame), the
  // stylesheet is fetched again and applied as a constructable sheet, and the linked one is switched
  // off: the new one holds everything the old did, so a reset takes effect too. A browser without
  // constructable sheets shows the change on its next load.
  let iconSheet = null;
  async function refreshAgentIcons() {
    notifyIcons = null;  // a notification's avatar may have changed too
    if (typeof CSSStyleSheet !== 'function' || !('adoptedStyleSheets' in document)) return;
    let css;
    try {
      const r = await fetch('/api/agent-icons.css', { credentials: 'same-origin', cache: 'no-store' });
      if (!r.ok) return;
      css = await r.text();
    } catch (e) { return; }
    if (!iconSheet) iconSheet = new CSSStyleSheet();
    iconSheet.replaceSync(css);
    if (!document.adoptedStyleSheets.includes(iconSheet)) {
      document.adoptedStyleSheets = document.adoptedStyleSheets.concat([iconSheet]);
    }
    const linked = $('agent-icons-css');
    if (linked) linked.disabled = true;
  }

  function iconSentence(text) {
    const t = String(text || '');
    const up = t.charAt(0).toUpperCase() + t.slice(1);
    return /[.!?]$/.test(up) ? up : up + '.';
  }

  // what a call's icon is: the platform a call can be on has a logo where a harness has an avatar
  function isCallIcon(h) { return meetingLabel(h) !== undefined; }
  function iconThing(h) { return isCallIcon(h) ? 'icon' : 'avatar'; }
  function iconName(h) { return isCallIcon(h) ? MEETING_LABEL[h] : harnessOf(h)[1]; }

  function agentIconState(have, thing) {
    if (have.light && have.dark) return 'Your light and dark images';
    if (have.light) return 'Your light image, used for dark too';
    if (have.dark) return 'Your dark image, used for light too';
    return 'The built-in ' + thing;
  }

  function agentIconRow(h, data) {
    const name = iconName(h);
    const have = {};
    for (const i of data.icons) if (i.harness === h) have[i.scheme] = i;
    const row = el('div', 'passkey-card agent-icon-row');
    row.dataset.harness = h;
    const head = el('div', 'agent-icon-head');
    const who = el('span', 'agent-icon-who');
    who.append(el('strong', null, name), el('span', 'fine agent-icon-state', agentIconState(have, iconThing(h))));
    // one upload covers Claude's cloud agents too (#1072), and Codex's covers ChatGPT's (#1256)
    if (h === 'claude') who.append(el('span', 'fine agent-icon-note', 'Also shown for Claude\'s cloud agents.'));
    if (h === 'codex') who.append(el('span', 'fine agent-icon-note', 'Also shown for ChatGPT\'s cloud agents.'));
    const reset = btn('btn', 'Reset');
    reset.id = 'agent-icon-reset-' + h;
    reset.dataset.focus = 'reset-' + h;
    reset.setAttribute('aria-label', 'Reset ' + name + ' to the built-in ' + iconThing(h));
    reset.disabled = state.agentIconBusy || !(have.light || have.dark);
    reset.addEventListener('click', function () { resetAgentIcon(h, name); });
    head.append(isCallIcon(h) ? callAvatar(h, 'lg') : avatar(h, 'agent', name, 'lg'), who, reset);
    row.append(head);
    row.append(iconSlots({
      have: have, name: name, busy: state.agentIconBusy,
      ids: 'agent-icon', key: h + '-', slot: h,
      upload: function (scheme, input) { uploadAgentIcon(h, name, scheme, input); },
    }));
    return row;
  }

  // The Light and Dark slots of an upload card (§29.11, and an agent's picture, §29.12): for each, a preview of the
  // stored file on a swatch of the surface it is for (the broker's stylesheet draws it, `slot-<slot>-<scheme>`), its
  // size, and Upload or Replace, which opens the file chooser; `upload` gets the input once a file is chosen.
  function iconSlots(o) {
    const slots = el('div', 'agent-icon-slots');
    for (const scheme of ['light', 'dark']) {
      const cur = o.have[scheme];
      const slot = el('div', 'agent-icon-slot-row');
      const swatch = el('span', 'agent-icon-slot ' + scheme + (cur ? ' slot-' + o.slot + '-' + scheme : ' empty'));
      swatch.setAttribute('role', 'img');
      swatch.setAttribute('aria-label', o.name + ' ' + scheme + ' image: '
        + (cur ? cur.width + ' by ' + cur.height + ' pixels' : 'none'));
      const caption = el('span', 'agent-icon-slot-text');
      caption.append(el('span', 'settings-label', scheme === 'light' ? 'Light' : 'Dark'),
        el('span', 'fine', cur ? cur.width + ' × ' + cur.height + ', ' + Math.max(1, Math.round(cur.bytes / 1024)) + ' KB'
          : 'None yet'));
      const input = el('input');
      input.type = 'file';
      input.accept = 'image/png,image/webp';
      input.hidden = true;
      input.tabIndex = -1;
      input.id = o.ids + '-file-' + o.key + scheme;
      input.addEventListener('change', function () { o.upload(scheme, input); });
      const pick = btn('btn', cur ? 'Replace' : 'Upload');
      pick.id = o.ids + '-upload-' + o.key + scheme;
      pick.dataset.focus = 'upload-' + o.key + scheme;
      pick.setAttribute('aria-label', (cur ? 'Replace' : 'Upload') + ' the ' + scheme + ' image for ' + o.name);
      pick.disabled = o.busy;
      pick.addEventListener('click', function () { input.click(); });
      slot.append(swatch, caption, pick, input);
      slots.append(slot);
    }
    return slots;
  }

  // A file over the byte limit is refused here, in the broker's words, before it is sent; null when it fits.
  function tooBig(file, bytes) {
    if (file.size <= bytes) return null;
    return iconSentence('that file is ' + Math.ceil(file.size / 1024) + ' KB: the most is ' + Math.round(bytes / 1024) + ' KB');
  }

  function renderAgentIcons() {
    const refs = state.agentIconRefs;
    if (!refs) return;
    const body = refs.body;
    const focused = focusKey(body);
    const data = state.agentIcons;
    body.replaceChildren();
    if (data) {
      for (const h of data.harnesses) body.append(agentIconRow(h, data));
      // the icons of the platforms a call can be on (#623), uploaded the same way
      if (Array.isArray(data.platforms) && data.platforms.length) {
        const sub = el('h5', 'agent-icons-sub', 'Call icons');
        sub.id = 'agent-icons-calls-title';
        body.append(sub, el('p', 'fine', 'A call in a room shows its platform\'s logo beside its name, until you upload'
          + ' an image of your own.'));
        for (const h of data.platforms) body.append(agentIconRow(h, data));
      }
    } else body.append(el('p', 'fine', 'Loading…'));
    const msg = state.agentIconMsg;
    refs.status.textContent = msg && !msg.bad ? msg.text : '';
    refs.error.textContent = msg && msg.bad ? msg.text : '';
    refocus(body, focused);
  }

  async function uploadAgentIcon(h, name, scheme, input) {
    const file = input.files && input.files[0];
    input.value = '';  // the same file may be chosen again
    if (!file || state.agentIconBusy || !state.agentIcons) return;
    const limits = state.agentIcons.limits;
    state.agentIconMsg = null;
    const big = tooBig(file, limits.bytes);
    if (big) {
      state.agentIconMsg = { bad: true, text: big };
      renderAgentIcons();
      return;
    }
    const key = 'upload-' + h + '-' + scheme;  // its button is disabled while this runs, then it is back
    state.agentIconBusy = true;
    renderAgentIcons();
    try {
      await api('PUT', '/api/agent-icons/' + h + '/' + scheme, null, file);
      await Promise.all([refreshAgentIcons(), loadAgentIcons()]);
      state.agentIconMsg = { bad: false, text: 'Set the ' + scheme + ' image for ' + name + '.' };
    } catch (e) {
      state.agentIconMsg = { bad: true, text: iconSentence(e.message || e) };
    } finally {
      state.agentIconBusy = false;
      renderAgentIcons();
      refocus(state.agentIconRefs.body, key);
    }
  }

  async function resetAgentIcon(h, name) {
    if (state.agentIconBusy) return;
    state.agentIconMsg = null;
    state.agentIconBusy = true;
    renderAgentIcons();
    try {
      await api('DELETE', '/api/agent-icons/' + h);
      await Promise.all([refreshAgentIcons(), loadAgentIcons()]);
      state.agentIconMsg = { bad: false, text: name + ' is back to its built-in ' + iconThing(h) + '.' };
    } catch (e) {
      state.agentIconMsg = { bad: true, text: iconSentence(e.message || e) };
    } finally {
      state.agentIconBusy = false;
      renderAgentIcons();
      // Reset is disabled now that nothing is set: focus goes to the first thing to do next
      refocus(state.agentIconRefs.body, 'upload-' + h + '-light');
    }
  }

  function buildSettingsRooms(panel) {
    panel.append(el('h3', null, 'New rooms'), el('p', 'fine',
      'What each room you create starts with. These never change a room that exists: each room has'
      + ' its own, in its header.'));
    const rulesLabel = el('label', 'settings-label', 'Default room rules');
    rulesLabel.setAttribute('for', 'settings-room-rules');
    const rulesInput = el('textarea', 'rules-textarea');
    rulesInput.id = 'settings-room-rules';
    rulesInput.maxLength = 2000;
    rulesInput.value = (((state.me || {}).preferences || {}).room_rules || '');
    const count = el('span', 'rules-count');
    count.id = 'settings-rules-count';
    const countRules = function () { count.textContent = rulesInput.value.length + ' / 2000'; };
    rulesInput.addEventListener('input', function () { countRules(); $('settings-rules-status').textContent = ''; });
    countRules();

    const prefs0 = (state.me || {}).preferences || {};
    const wakeDefaults = (state.me || {}).wake_defaults || {};
    function numberField(id, labelText, max) {
      const label = el('label', 'settings-label', labelText);
      label.setAttribute('for', id);
      const input = el('input');
      input.type = 'number';
      input.id = id;
      input.min = '0';
      input.max = String(max);
      input.inputMode = 'numeric';
      return [label, input];
    }
    const [budgetLabel, budgetInput] = numberField('settings-budget', 'Wake budget per hour', 1000000);
    budgetInput.value = has(prefs0.budget_per_hour) ? String(prefs0.budget_per_hour) : '';
    const budgetSource = el('p', 'fine');
    budgetSource.id = 'settings-budget-source';
    const [hopsLabel, hopsInput] = numberField('settings-hops', 'Hop limit', 1000);
    hopsInput.value = has(prefs0.hop_limit) ? String(prefs0.hop_limit) : '';
    const budgetHint = el('p', 'fine', BUDGET_HINT);
    budgetHint.id = 'settings-budget-hint';
    const hopsHint = el('p', 'fine', HOPS_HINT);
    hopsHint.id = 'settings-hops-hint';
    const hopsSource = el('p', 'fine');
    hopsSource.id = 'settings-hops-source';
    const renderWakeSources = function () {
      budgetSource.textContent = wakeSourceText(budgetInput.value, wakeDefaults.budget_per_hour, '/hour');
      hopsSource.textContent = wakeSourceText(hopsInput.value, wakeDefaults.hop_limit, '');
    };
    renderWakeSources();
    const clearStatus = function () { $('settings-rules-status').textContent = ''; };
    budgetInput.addEventListener('input', function () { renderWakeSources(); clearStatus(); });
    hopsInput.addEventListener('input', function () { renderWakeSources(); clearStatus(); });

    const save = btn('btn-primary', 'Save');
    save.id = 'settings-rules-save';
    const status = el('span', 'fine');
    status.id = 'settings-rules-status';
    status.setAttribute('role', 'status');
    panel.append(
      settingsField(rulesLabel, rulesInput, count),
      settingsField(budgetLabel, budgetInput, budgetHint, budgetSource),
      settingsField(hopsLabel, hopsInput, hopsHint, hopsSource)
    );
    const bar = settingsSaveBar(panel, 'rules', [rulesInput, budgetInput, hopsInput], save, status,
      function () { countRules(); renderWakeSources(); });
    save.addEventListener('click', async function () {
      const submitted = [rulesInput.value, budgetInput.value, hopsInput.value];
      bar.saving(true);
      try {
        const result = await api('PUT', '/api/me/preferences', {
          room_rules: submitted[0],
          budget_per_hour: submitted[1] === '' ? null : Number(submitted[1]),
          hop_limit: submitted[2] === '' ? null : Number(submitted[2]),
        });
        state.me.preferences = result.preferences;
        status.textContent = 'Saved';
        status.classList.remove('bad');
        bar.saved(submitted);
      } catch (e) {
        status.textContent = String(e.message || e);
        status.classList.add('bad');
      } finally { bar.saving(false); }
    });
  }

  function buildSettingsSecurity(panel) {
    panel.append(el('h3', null, 'Sign-in & security'),
      el('p', 'fine', 'Your password and passkeys. Changing either asks you to confirm it’s you.'));
    const signIn = el('div', 'settings-account');
    signIn.id = 'settings-account';
    panel.append(signIn);
  }

  // Settings → Agents (#382, DESIGN.md §49.1): your agent tokens, one per device, for the coding
  // agents that reach this switchboard over HTTPS. A new token shows once, on this sheet, until
  // it closes; the list never has it again. Revoke asks on its own row (Settings is the shared
  // dialog, so a confirmation dialog would have to wait for it to close).
  function buildSettingsAgents(panel) {
    const about = el('p', 'fine', 'An agent token lets the coding agents on one device reach this switchboard over HTTPS.'
      + ' Make one for each device. It is for agents only: it can’t sign you in here, post as you or run a command.'
      + ' An agent can also sign in from your browser (Codex: codex mcp login switchboard; on Windows with only the'
      + ' ChatGPT desktop app, see the ');
    about.append(windowsGuideLink(), '); that shows here too, and Revoke ends it the same way.');
    panel.append(el('h3', null, 'Agents'), about);
    const body = el('div', 'settings-agents');
    body.id = 'settings-agents';
    panel.append(body);
    state.agentTokens = null;
    state.newAgentToken = null;
    state.agentTokenMsg = null;
    state.agentTokenArmed = null;
    state.agentTokenBusy = false;
    renderSettingsAgents(body);
    loadAgentTokens();
    if (state.me && state.me.can_set_icons) {
      buildNotConnectedSetting(panel);
      buildCloudAgentsSetting(panel, body);
      buildConnectorRedirectsSetting(panel);
    }
  }

  // An admin's list (#1055, §49.10): the https addresses a connector's browser sign-in may send its token to, such
  // as Claude's connector callback. Empty by default; each one exact; counted only while cloud agents are on, and
  // a token signed in this way is a cloud agent's. Suggest only fills the field: nothing is allowed until Save.
  function buildConnectorRedirectsSetting(panel) {
    panel.append(el('h3', null, 'Connector sign-in'),
      el('p', 'fine', 'A chat app’s connector, such as Claude on the web, Desktop or a phone, signs in from your'
        + ' browser and gets its token at its own site. List each address it may send the token to, exactly, one'
        + ' a line. They count only while cloud agents are on, and the token is a cloud agent’s.'));
    const label = el('label', 'settings-label', 'Sign-in addresses');
    label.setAttribute('for', 'settings-connector-redirects');
    const input = el('textarea', 'rules-textarea');
    input.id = 'settings-connector-redirects';
    input.rows = 3;
    input.maxLength = 1100;
    input.spellcheck = false;
    input.setAttribute('autocapitalize', 'none');
    input.placeholder = 'https://claude.ai/api/mcp/auth_callback';
    const suggest = btn('btn', 'Suggest Claude’s');
    suggest.id = 'settings-connector-suggest';
    suggest.disabled = true;
    const adds = el('div', 'settings-actions');
    adds.append(suggest);
    const status = el('p', 'fine');
    status.id = 'settings-connector-status';
    status.setAttribute('role', 'status');
    const save = btn('btn btn-primary', 'Save');
    save.id = 'settings-connector-save';
    panel.append(label, input, adds, status, save);
    let suggested = [];
    function lines() {
      return input.value.split('\n').map(function (x) { return x.trim(); }).filter(function (x) { return x; });
    }
    function said(text, bad) {
      status.textContent = text;
      status.classList.toggle('bad', !!bad);
    }
    input.addEventListener('input', function () { said(''); });
    api('GET', '/api/settings/connector-redirects').then(function (res) {
      input.value = (res.redirects || []).join('\n');
      suggested = res.suggested || [];
      suggest.disabled = !suggested.length;
    }, function (e) { said(String(e.message || e), true); });
    suggest.addEventListener('click', function () {
      const have = lines();
      for (const u of suggested) if (have.indexOf(u) < 0) have.push(u);
      input.value = have.join('\n');
      said('Claude’s callbacks are in the field. Nothing is allowed until you save.');
      input.focus();
    });
    save.addEventListener('click', async function () {
      said('');
      // the plainest mistake is said here; the broker checks every address again, exactly
      const plain = lines().filter(function (u) { return !/^https:\/\//i.test(u); });
      if (plain.length) {
        said(plain[0] + ' is not a plain https address: each one starts with https://', true);
        input.focus();
        return;
      }
      try {
        const res = await api('PUT', '/api/settings/connector-redirects', { redirects: lines() });
        input.value = (res.redirects || []).join('\n');
        const n = (res.redirects || []).length;
        said(!n ? 'Saved. No connector may sign in.'
          : res.on ? 'Saved. ' + plural(n, 'address', 'addresses') + ' may get a cloud agent’s sign-in.'
            : 'Saved. ' + plural(n, 'address', 'addresses') + ', counted once cloud agents are on.');
      } catch (e) {
        said(String(e.message || e), true);
      }
    });
  }

  // An admin's switch (§49.16, #1054): whether cloud agents may join at all. Off by default; off again ends every
  // cloud agent in every room at once. Each room lets them in unless a person turned it off there (#1077).
  function buildCloudAgentsSetting(panel, tokensBody) {
    panel.append(el('h3', null, 'Cloud agents'),
      el('p', 'fine', 'A cloud agent is a chat app or another MCP client that reaches this switchboard over HTTPS'
        + ' with a cloud agent token. Nothing wakes it unless its person gives it a Claude routine: otherwise it reads'
        + ' and posts only when its person asks. It may join any room unless a person turned cloud agents off'
        + ' there, in the room\'s wake settings: such a room reads to it as no such room.'));
    const row = el('label', 'check-row');
    const box = el('input');
    box.type = 'checkbox';
    box.id = 'settings-cloud-on';
    box.checked = !!(state.me && state.me.cloud_agents === true);
    row.append(box, el('span', null, 'Let cloud agents join rooms that allow them'));
    const note = el('p', 'fine', 'Turning this off ends every cloud agent in every room at once.');
    note.id = 'settings-cloud-note';
    const status = el('p', 'fine');
    status.id = 'settings-cloud-status';
    status.setAttribute('role', 'status');
    const save = btn('btn btn-primary', 'Save');
    save.id = 'settings-cloud-save';
    panel.append(row, note, status, save);
    box.addEventListener('change', function () { status.textContent = ''; status.classList.remove('bad'); });
    save.addEventListener('click', async function () {
      status.classList.remove('bad');
      try {
        const res = await api('PUT', '/api/settings/cloud-agents', { on: box.checked });
        box.checked = res.on === true;
        if (state.me) state.me.cloud_agents = res.on === true;
        status.textContent = res.on ? 'Saved. Cloud agents may join rooms that allow them.'
          : 'Saved. Cloud agents are off' + (res.ended ? ': ' + plural(res.ended, 'cloud agent', 'cloud agents') + ' left.' : '.');
        renderSettingsAgents(tokensBody);
      } catch (e) {
        status.textContent = String(e.message || e);
        status.classList.add('bad');
      }
    });
  }

  // An admin's setting (#814, §49.14): after how many days not connected a session is removed from its rooms.
  // It only ends the session, not the person's agent token, and the agent can join again.
  function buildNotConnectedSetting(panel) {
    panel.append(el('h3', null, 'Agents that are not connected'),
      el('p', 'fine', 'An agent with no wait open that has not been heard from for a while shows as not connected.'
        + ' After this many days it is removed from its rooms. It can join again, and its token is not touched.'));
    const row = el('div', 'settings-files');
    const label = el('label', 'settings-label', 'Remove after');
    label.setAttribute('for', 'settings-nc-days');
    const days = el('input');
    days.type = 'number';
    days.id = 'settings-nc-days';
    days.min = '1';
    days.max = '365';
    // Empty and disabled, with the checkbox, until the broker says what is saved: the answer, landing
    // later, overwrote what had been typed, and a Save before it sent the default (#1162, as #1160).
    days.disabled = true;
    const neverRow = el('label', 'check-row');
    const never = el('input');
    never.type = 'checkbox';
    never.id = 'settings-nc-never';
    never.disabled = true;
    neverRow.append(never, el('span', null, 'Never remove them on a schedule'));
    const status = el('p', 'fine');
    status.id = 'settings-nc-status';
    const save = btn('btn btn-primary', 'Save');
    save.id = 'settings-nc-save';
    save.disabled = true;  // with the fields: an empty box read as 0 and saved never (#1162)
    row.append(label, days, el('span', null, 'days'));
    panel.append(row, neverRow, status, save);
    function apply(n) {
      never.checked = n === 0;
      never.disabled = false;
      save.disabled = false;
      days.disabled = n === 0;
      if (n !== 0) days.value = String(n);
      else if (!days.value) days.value = '3';  // what unticking never starts from, as before
    }
    never.addEventListener('change', function () { days.disabled = never.checked; status.textContent = ''; });
    days.addEventListener('input', function () { status.textContent = ''; });
    api('GET', '/api/settings/not-connected').then(function (res) { apply(res.days); }, function (e) {
      status.textContent = String(e.message || e);
      status.classList.add('bad');
    });
    save.addEventListener('click', async function () {
      // an empty box is no number, not 0: Number('') is 0, which is never
      const next = never.checked ? 0 : (days.value.trim() === '' ? NaN : Number(days.value));
      if (next !== 0 && (!Number.isInteger(next) || next < 1 || next > 365)) {
        status.textContent = 'Choose 1 to 365 days, or never.';
        status.classList.add('bad');
        return;
      }
      status.classList.remove('bad');
      try {
        const res = await api('PUT', '/api/settings/not-connected', { days: next });
        apply(res.days);
        status.textContent = 'Saved.';
      } catch (e) {
        status.textContent = String(e.message || e);
        status.classList.add('bad');
      }
    });
  }

  function loadAgentTokens() {
    return api('GET', '/api/agent-tokens').then(function (res) {
      state.agentTokens = res;
      renderSettingsAgents();
    }, function (e) {
      state.agentTokenMsg = { text: String(e.message || e), bad: true };
      renderSettingsAgents();
    });
  }

  function renderSettingsAgents(node) {
    const body = node || document.getElementById('settings-agents');
    if (!body) return;
    const focused = focusKey(body);
    const list = state.agentTokens;
    const tokens = list ? list.tokens : [];
    body.replaceChildren();
    const devinLimit = el('p', 'fine', 'Devin hears idle mentions only while wait() is open. Its Stop reminders'
      + ' are capped at 2 per prompt and 12 per hour per session by default, and spend the room’s wake budget.'
      + ' If its turn ends without a listener, later mentions stay queued: type in Devin to restart listening.'
      + ' The member’s tier note shows the broker’s configured limits.');
    devinLimit.id = 'agent-devin-idle-limit';
    body.append(devinLimit);
    const cursorLimit = el('p', 'fine', 'Cursor hears an idle session for up to an hour after each turn ends (10 minutes with an older plugin copy):'
      + ' its Stop hook waits that long for a message. While it waits, something you type in Cursor during a busy turn is queued until a room message arrives or the wait ends. Past that, later mentions stay queued until you type in'
      + ' Cursor; its next Stop starts a new wait. The member’s tier note says so too.');
    cursorLimit.id = 'agent-cursor-idle-limit';
    body.append(cursorLimit);
    if (state.newAgentToken) body.append(newAgentTokenCard(state.newAgentToken));

    const card = el('div', 'passkey-card');
    const head = el('div', 'passkey-head');
    head.append(icon('terminal'), el('span', 'passkey-title', 'Your agent tokens'),
      el('span', 'passkey-count', !list ? '' : tokens.length ? plural(tokens.length, 'device', 'devices') : 'none yet'));
    card.append(head);
    if (tokens.length) {
      const ul = el('ul', 'agent-tokens');
      ul.id = 'agent-tokens';
      tokens.forEach(function (t) { ul.append(agentTokenRow(t)); });
      card.append(ul);
    } else if (list) {
      card.append(el('p', 'fine', 'None yet. Name the device your agents run on, then make its token.'));
    }
    const form = el('form', 'passkey-add');
    form.id = 'agent-token-add';
    form.setAttribute('autocomplete', 'off');
    const label = el('label', null, 'Name the device');
    label.htmlFor = 'agent-token-device';
    const row = el('div', 'passkey-row');
    const input = el('input');
    input.type = 'text';
    input.id = 'agent-token-device';
    input.name = 'device';
    input.maxLength = 24;
    input.spellcheck = false;
    input.setAttribute('autocapitalize', 'none');
    input.placeholder = 'work-laptop';
    input.value = state.agentTokenDraft || '';
    input.dataset.focus = 'agent-token-device';
    input.addEventListener('input', function () { state.agentTokenDraft = input.value; });
    const full = !!list && tokens.length >= list.max;
    const make = btn('btn btn-primary', state.agentTokenBusy ? 'Making…' : 'Make a token');
    make.type = 'submit';
    make.id = 'agent-token-make';
    make.dataset.focus = 'agent-token-make';
    make.disabled = !!state.agentTokenBusy || full;
    if (full) make.title = 'you have ' + list.max + ' already: revoke one first';
    row.append(input, make);
    form.append(label, row);
    // a cloud agent's token (§49.16): offered only while an admin has cloud agents on
    let cloudBox = null;
    if (state.me && state.me.cloud_agents === true) {
      const cloud = optionRow('agent-token-cloud', 'For a cloud agent',
        'A chat app or another MCP client, not a coding agent. It joins only rooms that let cloud agents in.',
        state.agentTokenCloud === true);
      cloudBox = cloud.box;
      cloudBox.dataset.focus = 'agent-token-cloud';
      cloudBox.addEventListener('change', function () { state.agentTokenCloud = cloudBox.checked; });
      form.append(cloud.row);
    }
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      makeAgentToken(input.value, !!(cloudBox && cloudBox.checked));
    });
    card.append(form);
    const out = el('div', 'fine passkey-result');
    out.id = 'agent-token-result';
    out.setAttribute('role', 'status');
    if (state.agentTokenMsg) {
      out.textContent = state.agentTokenMsg.text;
      out.classList.toggle('bad', !!state.agentTokenMsg.bad);
    }
    card.append(out);
    body.append(card);
    const after = state.focusAfter;
    state.focusAfter = null;
    if (after && refocus(body, after)) return;
    if (focused) refocus(body, focused);
  }

  // when a token was last used: "just now", "4 min ago", "3 h ago", then a date
  function ago(ts) {
    if (!ts) return null;
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 45) return 'just now';
    if (s < 5400) return Math.max(1, Math.round(s / 60)) + ' min ago';
    if (s < 129600) return Math.round(s / 3600) + ' h ago';
    return stamp(ts);
  }

  // one device's token: its name, when it was made and last used, and Revoke (asked on the row)
  function agentTokenRow(t) {
    const li = el('li', 'agent-token');
    li.id = 'agent-token-' + t.id;
    const main = el('div', 'agent-token-main');
    const used = t.last_used_at ? 'last used ' + ago(t.last_used_at) : 'never used';
    // a browser sign-in (§49.9) says which agent it was; the name is the agent's own claim
    // a connector's sign-in (#1055) says the host its token went to, which the broker checked, not the name it claims
    const how = t.via === 'oauth' && t.cloud === true && t.signed_in_from
      ? 'cloud agent · signed in from ' + t.signed_in_from + ' · '
      : t.via === 'oauth' ? 'signed in from ' + (t.client || 'an agent') + ' · '
        : t.cloud === true ? 'cloud agent · ' : '';
    main.append(el('span', 'agent-token-device', t.device),
      el('span', 'agent-token-meta', how + 'made ' + stamp(t.created_at) + ' · ' + used));
    if (t.cloud === true && Array.isArray(t.agents)) main.append(cloudAgentList(t));
    li.append(main);
    const busy = state.agentTokenBusy === t.id;
    if (state.agentTokenArmed === t.id) {
      li.classList.add('armed');
      const sure = btn('btn btn-danger', busy ? 'Revoking…' : 'Revoke');
      sure.id = 'agent-token-revoke-' + t.id;
      sure.dataset.focus = 'agent-token-revoke:' + t.id;
      sure.disabled = busy;
      sure.setAttribute('aria-label', 'Revoke the ' + (t.via === 'oauth' ? 'sign-in' : 'token') + ' for ' + t.device
        + ': its agents stop working at once');
      sure.addEventListener('click', function () { revokeAgentToken(t); });
      const keep = btn('btn', 'Keep');
      keep.id = 'agent-token-keep-' + t.id;
      keep.dataset.focus = 'agent-token-keep:' + t.id;
      keep.disabled = busy;
      keep.addEventListener('click', function () {
        state.agentTokenArmed = null;
        state.focusAfter = 'agent-token-ask:' + t.id;
        renderSettingsAgents();
      });
      li.append(sure, keep);
    } else {
      const ask = btn('btn btn-danger-ghost', 'Revoke');
      ask.id = 'agent-token-ask-' + t.id;
      ask.dataset.focus = 'agent-token-ask:' + t.id;
      ask.setAttribute('aria-label', 'Revoke the ' + (t.via === 'oauth' ? 'sign-in' : 'token') + ' for ' + t.device);
      ask.addEventListener('click', function () {
        state.agentTokenArmed = t.id;
        state.focusAfter = 'agent-token-keep:' + t.id;
        renderSettingsAgents();
      });
      li.append(ask);
    }
    return li;
  }

  // A cloud token's named agents (#1064): one sign-in, any number of agents, each joining a room with its own name. Each is
  // listed under its token with the rooms it is in and its own wake. A name is the agent's own label, and changes
  // nothing it may do.
  function cloudAgentList(t) {
    const wrap = el('div', 'agent-cloud-agents');
    wrap.id = 'agent-cloud-agents-' + t.id;
    if (!t.agents.length) {
      wrap.append(el('span', 'agent-cloud-meta', 'No agents yet. Each agent that uses this token joins a room with its own'
        + ' name and is listed here with its own wake.'));
      return wrap;
    }
    wrap.append(el('span', 'agent-cloud-meta', plural(t.agents.length, 'agent', 'agents') + ' on this token'));
    const list = el('ul', 'agent-cloud-list');
    t.agents.forEach(function (a) {
      const li = el('li', 'agent-cloud');
      li.id = 'agent-cloud-' + t.id + '-' + a.name;
      li.append(el('span', 'agent-cloud-name', a.name),
        el('span', 'agent-cloud-meta agent-wake-line', 'in ' + a.rooms.join(', ')));
      li.append(routineWakeBox(t, a));
      list.append(li);
    });
    wrap.append(list);
    return wrap;
  }

  // A cloud agent's wake through a Claude routine (§49.17, #1060): its fire URL and token, its person's own, on one of
  // a cloud token's named agents (#1064), so a token's chat and its builder have their own. The token
  // is never shown back: once saved, the row says only that it is set, the routine id, why it stopped and how the
  // last fire went. Save is the one primary button, on the right; Remove asks on the row like Revoke.
  function routineWakeBox(t, a) {
    const wake = a.wake || { set: false };
    const k = t.id + '-' + a.name;  // a name is a-z, 0-9, '_' and '-': safe in an id
    const box = el('div', 'agent-wake');
    box.id = 'agent-wake-' + k;
    const busy = state.wakeBusy === k;
    const msg = state.wakeMsg && state.wakeMsg.id === k ? state.wakeMsg : null;
    if (state.wakeOpen === k) {
      const form = el('form', 'passkey-add agent-wake-form');
      form.id = 'agent-wake-form-' + k;
      form.setAttribute('autocomplete', 'off');
      form.append(el('p', 'fine', 'switchboard starts this routine when a message is addressed to ' + a.name
        + ' in a room that lets cloud agents in, one run at a time and at most 10 an hour. The run reads the room'
        + ' through its switchboard connector. Give the routine only that connector, and end its prompt with pass().'));
      const urlLabel = el('label', null, 'Fire URL');
      urlLabel.htmlFor = 'agent-wake-url-' + k;
      const url = el('input');
      url.type = 'url';
      url.id = 'agent-wake-url-' + k;
      url.dataset.focus = 'agent-wake-url:' + k;
      url.spellcheck = false;
      url.setAttribute('autocapitalize', 'none');
      url.maxLength = 200;
      url.placeholder = 'https://api.anthropic.com/v1/claude_code/routines/trig_…/fire';
      const draft = state.wakeDraft && state.wakeDraft.id === k ? state.wakeDraft : { id: k, url: '', token: '' };
      state.wakeDraft = draft;
      url.value = draft.url;
      url.addEventListener('input', function () { draft.url = url.value; });
      const tokLabel = el('label', null, 'Token');
      tokLabel.htmlFor = 'agent-wake-token-' + k;
      const tok = el('input');
      tok.type = 'password';
      tok.id = 'agent-wake-token-' + k;
      tok.dataset.focus = 'agent-wake-token:' + k;
      tok.maxLength = 512;
      tok.setAttribute('autocomplete', 'off');
      tok.placeholder = 'sk-ant-oat01-…';
      tok.value = draft.token;
      tok.addEventListener('input', function () { draft.token = tok.value; });
      const hint = el('p', 'fine', 'Both are shown once, when you add an API trigger to the routine at claude.ai/code/routines.'
        + ' The token is kept here as a secret and never shown again.');
      const actions = el('div', 'agent-wake-actions');
      const cancel = btn('btn', 'Cancel');
      cancel.type = 'button';
      cancel.id = 'agent-wake-cancel-' + k;
      cancel.dataset.focus = 'agent-wake-cancel:' + k;
      cancel.disabled = busy;
      cancel.addEventListener('click', function () {
        state.wakeOpen = null;
        state.wakeMsg = null;
        state.wakeDraft = null;
        state.focusAfter = 'agent-wake-open:' + k;
        renderSettingsAgents();
      });
      const save = btn('btn btn-primary', busy ? 'Saving…' : 'Save');
      save.type = 'submit';
      save.id = 'agent-wake-save-' + k;
      save.dataset.focus = 'agent-wake-save:' + k;
      save.disabled = busy;
      actions.append(cancel, save);
      form.append(urlLabel, url, tokLabel, tok, hint, actions);
      form.addEventListener('submit', function (ev) {
        ev.preventDefault();
        saveRoutineWake(t, a, url.value.trim(), tok.value);
      });
      box.append(form);
    } else if (wake.set) {
      box.append(el('span', 'agent-cloud-meta agent-wake-line', 'Wakes through a Claude routine · ' + wake.routine));
      if (wake.broken) {
        const why = el('span', 'agent-cloud-meta agent-wake-line bad', 'Stopped: ' + wake.broken);
        why.id = 'agent-wake-broken-' + k;
        box.append(why);
      } else if (wake.last) {
        box.append(el('span', 'agent-cloud-meta agent-wake-line', 'Last fire ' + ago(wake.last.at) + ': ' + wake.last.result));
      } else {
        box.append(el('span', 'agent-cloud-meta agent-wake-line', 'Not fired yet'));
      }
      const actions = el('div', 'agent-wake-actions');
      if (state.wakeArmed === k) {
        const sure = btn('btn btn-danger', busy ? 'Removing…' : 'Remove');
        sure.id = 'agent-wake-remove-' + k;
        sure.dataset.focus = 'agent-wake-remove:' + k;
        sure.disabled = busy;
        sure.setAttribute('aria-label', 'Remove the routine wake of ' + a.name + ': it is never woken again');
        sure.addEventListener('click', function () { removeRoutineWake(t, a); });
        const keep = btn('btn', 'Keep');
        keep.id = 'agent-wake-keep-' + k;
        keep.dataset.focus = 'agent-wake-keep:' + k;
        keep.disabled = busy;
        keep.addEventListener('click', function () {
          state.wakeArmed = null;
          state.focusAfter = 'agent-wake-ask:' + k;
          renderSettingsAgents();
        });
        actions.append(keep, sure);
      } else {
        const ask = btn('btn btn-danger-ghost', 'Remove');
        ask.id = 'agent-wake-ask-' + k;
        ask.dataset.focus = 'agent-wake-ask:' + k;
        ask.setAttribute('aria-label', 'Remove the routine wake of ' + a.name);
        ask.addEventListener('click', function () {
          state.wakeArmed = k;
          state.focusAfter = 'agent-wake-keep:' + k;
          renderSettingsAgents();
        });
        const change = btn('btn', wake.broken ? 'Save again' : 'Change');
        change.id = 'agent-wake-open-' + k;
        change.dataset.focus = 'agent-wake-open:' + k;
        change.addEventListener('click', function () { openRoutineWake(t, a); });
        actions.append(ask, change);
      }
      box.append(actions);
    } else {
      const open = btn('btn', 'Wake through a Claude routine');
      open.id = 'agent-wake-open-' + k;
      open.dataset.focus = 'agent-wake-open:' + k;
      open.addEventListener('click', function () { openRoutineWake(t, a); });
      const actions = el('div', 'agent-wake-actions agent-wake-start');
      actions.append(open);
      box.append(actions);
    }
    if (msg) {
      const out = el('p', 'fine' + (msg.bad ? ' bad' : ''), msg.text);
      out.id = 'agent-wake-status-' + k;
      out.setAttribute('role', 'status');
      box.append(out);
    }
    return box;
  }

  function openRoutineWake(t, a) {
    const k = t.id + '-' + a.name;
    state.wakeOpen = k;
    state.wakeArmed = null;
    state.wakeMsg = null;
    state.focusAfter = 'agent-wake-url:' + k;
    renderSettingsAgents();
  }

  // the same shapes the broker checks (routine_wake.py), so a near miss is told here before it is sent
  const FIRE_URL_RE = /^https:\/\/api\.anthropic\.com\/v1\/claude_code\/routines\/trig_[A-Za-z0-9]{1,64}\/fire$/;
  const FIRE_TOKEN_RE = /^[\x21-\x7e]{8,512}$/;

  function wakePath(t, a) { return '/api/agent-tokens/' + t.id + '/agents/' + encodeURIComponent(a.name) + '/wake'; }

  async function saveRoutineWake(t, a, url, token) {
    const k = t.id + '-' + a.name;
    const why = !FIRE_URL_RE.test(url)
      ? 'Give the routine\'s fire URL: https://api.anthropic.com/v1/claude_code/routines/trig_…/fire.'
      : !FIRE_TOKEN_RE.test(token)
        ? 'Give the routine\'s token: 8 to 512 printable characters with no spaces (Anthropic\'s start with sk-ant-oat01-).'
        : null;
    if (why) {
      state.wakeMsg = { id: k, text: why, bad: true };
      state.focusAfter = (FIRE_URL_RE.test(url) ? 'agent-wake-token:' : 'agent-wake-url:') + k;
      renderSettingsAgents();
      return;
    }
    state.wakeBusy = k;
    renderSettingsAgents();
    const call = function () { return api('PUT', wakePath(t, a), { url: url, token: token }); };
    try {
      const res = await ((state.me || {}).hosted ? withFreshCheck(call) : call());
      a.wake = res;
      state.wakeOpen = null;
      state.wakeDraft = null;  // the token is not kept on the page once it is saved
      state.wakeMsg = { id: k, text: 'Saved. ' + a.name + ' is woken through its routine when a message is addressed to it.', bad: false };
      state.focusAfter = 'agent-wake-open:' + k;
    } catch (e) {
      state.wakeMsg = e.message === 'cancelled' ? null : { id: k, text: String(e.message || e), bad: true };
    } finally {
      state.wakeBusy = null;
    }
    await loadAgentTokens();
  }

  async function removeRoutineWake(t, a) {
    const k = t.id + '-' + a.name;
    state.wakeBusy = k;
    renderSettingsAgents();
    try {
      await api('DELETE', wakePath(t, a));
      state.wakeArmed = null;
      state.wakeMsg = { id: k, text: 'Removed. ' + a.name + ' is not woken any more.', bad: false };
      state.focusAfter = 'agent-wake-open:' + k;
    } catch (e) {
      state.wakeMsg = { id: k, text: String(e.message || e), bad: true };
    } finally {
      state.wakeBusy = null;
    }
    await loadAgentTokens();
  }

  // the token just made, this once: copy it now, and the steps that connect an agent with it
  // (#384): Claude Code's plugin, from this repository's marketplace
  const PLUGIN_MARKETPLACE = 'amahpour/switchboard';

  // Windows with only a desktop app (the Codex one is called ChatGPT): its own codex.exe or claude.exe is
  // not on the PATH. These two lines find it, the same lines as in the docs (tests/unit/test_windows_commands.py)
  const WIN_FIND_CLAUDE = String.raw`$claude = (Get-ChildItem "$env:LOCALAPPDATA\Claude*\claude-code\*\*\claude.exe", "$env:LOCALAPPDATA\Claude*\*\claude-code\*\*\claude.exe" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1).FullName`;
  const WIN_FIND_CODEX = String.raw`$codex = "$((Get-AppxPackage OpenAI.Codex).InstallLocation)\app\resources\codex.exe"`;
  const WIN_GUIDE = 'https://amahpour.github.io/switchboard/guide/codex-windows/';

  // a PowerShell single-quoted string: nothing in it is expanded, and ' is written twice
  function psQuote(s) {
    return "'" + String(s).replace(/'/g, "''") + "'";
  }

  function windowsGuideLink() {
    return window.SBMarkdown.externalLink('Windows guide', WIN_GUIDE, location.hostname);
  }

  // a closed "On Windows, with the … desktop app" under a step; open, it holds what fill() puts in it.
  // Which are open lives in state, since Copy redraws the card
  function windowsSteps(app, title, fill) {
    const open = !!state.winSteps[app];
    const toggle = btn('agent-win-toggle' + (open ? ' open' : ''));
    toggle.id = 'agent-win-' + app;
    toggle.dataset.focus = toggle.id;
    toggle.setAttribute('aria-expanded', String(open));
    toggle.append(icon('chev-right'), el('span', null, title));
    toggle.addEventListener('click', function () {
      state.winSteps[app] = !open;
      renderSettingsAgents();
    });
    if (!open) return [toggle];
    const body = el('div', 'agent-win-body');
    body.id = toggle.id + '-body';
    fill(body);
    return [toggle, body];
  }

  // a line to copy: the text in a code box, and Copy beside it ("Copied" a moment after)
  function copyLine(key, text, id, copyId) {
    const row = el('div', 'agent-token-show');
    const code = el('code', 'agent-token-value', text);
    code.id = id;
    const copied = state.copiedCmd === key;
    const copy = btn('btn', null);
    copy.id = copyId || id + '-copy';
    copy.dataset.focus = copy.id;
    const label = el('span', null, copied ? 'Copied' : 'Copy');
    copy.append(icon(copied ? 'check' : 'copy'), label);
    copy.addEventListener('click', function () {
      clipboardWrite(text).then(function () {
        state.copiedCmd = key;
        renderSettingsAgents();
        setTimeout(function () {
          if (state.copiedCmd !== key) return;
          state.copiedCmd = null;
          renderSettingsAgents();
        }, COPIED_MS);
      }, function () { copyFailed(copy, code, label); });
    });
    row.append(code, copy);
    return row;
  }

  function newAgentTokenCard(t) {
    const card = el('div', 'passkey-card agent-token-new');
    card.id = 'agent-token-new';
    const head = el('div', 'passkey-head');
    head.append(icon('key'), el('span', 'passkey-title', 'The token for ' + t.device));
    card.append(head);
    card.append(el('p', 'fine', 'Copy it now: it is shown only this once. Keep it like a password:'
      + (t.cloud ? ' whoever has it can speak as your cloud agent ' + t.device + ' in the rooms that let cloud agents in.'
        : ' whoever has it can speak in your rooms as your agents on ' + t.device + '.')));
    card.append(copyLine('agent-token', t.token, 'agent-token-value', 'agent-token-copy'));
    card.append(t.cloud ? cloudConnectSteps(t) : connectSteps(t));
    return card;
  }

  // Connect a cloud agent (§49.16): the MCP server's address and the header its client sends. It is pull only.
  function cloudConnectSteps(t) {
    const box = el('div', 'agent-connect');
    box.id = 'agent-connect';
    box.append(el('h4', 'agent-connect-title', 'Connect the cloud agent ' + t.device));
    const step = el('div', 'agent-connect-step');
    step.id = 'agent-connect-cloud';
    step.append(el('p', null, 'Add an MCP server to the client, at this address, over Streamable HTTP. It must reach'
      + ' this switchboard over HTTPS from where it runs.'));
    step.append(copyLine('agent-connect-cloud-url', location.origin + '/mcp', 'agent-connect-cloud-url'));
    step.append(el('p', null, 'Have it send the token as a bearer token, in this header:'));
    step.append(copyLine('agent-connect-cloud-header', 'Authorization: Bearer ' + t.token, 'agent-connect-cloud-header'));
    step.append(el('p', null, 'Nothing wakes a cloud agent. Ask it to join a room that lets cloud agents in, and to'
      + ' read or post there when you want it to.'));
    box.append(step);
    return box;
  }

  // Connect an agent on that device: one line to run in each harness, and what it asks for
  function connectSteps(t) {
    const box = el('div', 'agent-connect');
    box.id = 'agent-connect';
    box.append(el('h4', 'agent-connect-title', 'Connect an agent on ' + t.device));
    const claude = el('div', 'agent-connect-step');
    claude.append(el('p', null, 'Claude Code: run this in Claude Code. It installs switchboard’s plugin and asks for'
      + ' two things, this switchboard’s address and the token above.'));
    claude.append(copyLine('agent-connect-claude', '/plugin install switchboard --marketplace ' + PLUGIN_MARKETPLACE,
      'agent-connect-claude'));
    claude.append(copyLine('agent-connect-server', location.origin, 'agent-connect-server'));
    claude.append(...windowsSteps('claude', 'On Windows, with the Claude desktop app', function (body) {
      body.append(el('p', null, 'Run this in PowerShell. It asks for the token above. Then quit the app completely'
        + ' and open it again.'));
      // Read-Host keeps the token out of PowerShell's history; it stays on the last line, since in the
      // middle of a pasted block it would read the next line as its answer
      body.append(copyLine('agent-connect-claude-win', [
        WIN_FIND_CLAUDE,
        '& $claude plugin marketplace add ' + PLUGIN_MARKETPLACE,
        '& $claude plugin install switchboard@switchboard',
        '@{ server_url = ' + psQuote(location.origin) + "; token = (Read-Host 'Agent token') } | ConvertTo-Json"
          + ' | & $claude plugin configure switchboard@switchboard --values-stdin',
      ].join('\n'), 'agent-connect-claude-win'));
    }));
    box.append(claude);
    // Codex: its plugin brings the hooks; the server goes in config.toml, since a Codex plugin can't
    // hold an address, and the token in an environment variable Codex reads (§49.5). The plugin's
    // approval hook is a command, so it reads the address from the environment too (§49.9, #472)
    const codex = el('div', 'agent-connect-step');
    codex.append(el('p', null, 'Codex: run these in a terminal. They install switchboard’s plugin, which brings the hooks.'));
    // two lines, not &&: Windows PowerShell 5.1 takes && for a syntax error
    codex.append(copyLine('agent-connect-codex', 'codex plugin marketplace add ' + PLUGIN_MARKETPLACE
      + '\ncodex plugin add switchboard@switchboard', 'agent-connect-codex'));
    codex.append(el('p', null, 'Then add this switchboard to ~/.codex/config.toml, and its address and the token to'
      + ' your shell’s environment (the plugin’s hook that tells the room an approval prompt is open reads them).'
      + ' The tool timeout lets the Stop hook listen for a day: without it Codex stops listening'
      + ' after five minutes. The first time Codex starts, choose Trust all and continue.'));
    codex.append(copyLine('agent-connect-codex-config', '[mcp_servers.switchboard]\nurl = "' + location.origin
      + '/mcp"\nbearer_token_env_var = "SWITCHBOARD_AGENT_TOKEN"\ntool_timeout_sec = 86400',
      'agent-connect-codex-config'));
    codex.append(copyLine('agent-connect-codex-env', 'export SWITCHBOARD_URL=' + location.origin
      + '\nexport SWITCHBOARD_AGENT_TOKEN=' + t.token, 'agent-connect-codex-env'));
    codex.append(...windowsSteps('codex', 'On Windows, with the ChatGPT desktop app', function (body) {
      body.append(el('p', null, 'Run this in PowerShell to install the plugin.'));
      body.append(copyLine('agent-connect-codex-win', [
        WIN_FIND_CODEX,
        '& $codex plugin marketplace add ' + PLUGIN_MARKETPLACE,
        '& $codex plugin add switchboard@switchboard',
      ].join('\n'), 'agent-connect-codex-win'));
      const rest = el('p', null, 'The rest (config.toml, the variables, approving the hooks) is in the ');
      const guide = windowsGuideLink();
      guide.dataset.focus = 'agent-win-codex-guide';  // "Copied" running out redraws the card under it
      rest.append(guide, '.');
      body.append(rest);
    }));
    box.append(codex);
    const opencode = el('div', 'agent-connect-step');
    opencode.id = 'agent-connect-opencode';
    opencode.append(el('p', null, 'OpenCode V2 (2.1.4 or newer): copy plugins/opencode/ from this switchboard'
      + ' release into your project as .opencode-switchboard/. Add this to opencode.json, then set the'
      + ' environment before starting OpenCode. The plugin reports status and listens while idle.'));
    opencode.append(copyLine('agent-connect-opencode-config', JSON.stringify({
      plugins: ['./.opencode-switchboard'],
      mcp: { servers: { switchboard: { type: 'remote', url: location.origin + '/mcp', oauth: false,
        headers: { Authorization: 'Bearer {env:SWITCHBOARD_AGENT_TOKEN}' } } } },
    }, null, 2), 'agent-connect-opencode-config'));
    opencode.append(copyLine('agent-connect-opencode-env', 'export SWITCHBOARD_URL=' + location.origin
      + '\nexport SWITCHBOARD_AGENT_TOKEN=' + t.token, 'agent-connect-opencode-env'));
    box.append(opencode);
    const devin = el('div', 'agent-connect-step');
    devin.id = 'agent-connect-devin';
    devin.append(el('p', null, 'Devin: copy the project config from plugins/devin/ in this switchboard release.'
      + ' Follow its README to set the broker address, token and hooks before starting Devin. It listens only'
      + ' while the model keeps wait() open. After its capped Stop reminders run out, later mentions need'
      + ' a prompt in Devin, for example: read #build and go back to wait().'));
    box.append(devin);
    return box;
  }

  const DEVICE_NAME = /^[a-z][a-z0-9-]{0,23}$/;  // models.HOST_RE: a device is a host

  async function makeAgentToken(raw, cloud) {
    const device = String(raw || '').trim().toLowerCase();
    if (!DEVICE_NAME.test(device)) {
      state.agentTokenMsg = { text: 'A device’s name looks like work-laptop: a letter first, then letters, digits or dashes, at most 24.', bad: true };
      state.focusAfter = 'agent-token-device';
      renderSettingsAgents();
      return;
    }
    if (state.agentTokenBusy) return;
    state.agentTokenBusy = true;
    state.agentTokenMsg = null;
    renderSettingsAgents();
    const body = cloud ? { device: device, cloud: true } : { device: device };
    const call = function () { return api('POST', '/api/agent-tokens', body); };
    try {
      const res = await ((state.me || {}).hosted ? withFreshCheck(call) : call());
      state.agentTokenBusy = false;
      state.agentTokenDraft = '';
      state.agentTokenCloud = false;
      state.winSteps = {};
      state.newAgentToken = { device: res.device, token: res.token, cloud: res.cloud === true };
      state.copiedCmd = null;
      state.focusAfter = 'agent-token-copy';
      await loadAgentTokens();
    } catch (e) {
      state.agentTokenBusy = false;
      state.agentTokenMsg = e.message === 'cancelled' ? null : { text: String(e.message || e), bad: true };
      state.focusAfter = 'agent-token-device';
      renderSettingsAgents();
    }
  }

  async function revokeAgentToken(t) {
    if (state.agentTokenBusy) return;
    state.agentTokenBusy = t.id;
    renderSettingsAgents();
    try {
      await api('POST', '/api/agent-tokens/' + encodeURIComponent(t.id) + '/revoke', {});
      if (state.newAgentToken && state.newAgentToken.device === t.device) state.newAgentToken = null;
      state.agentTokenMsg = { text: 'Revoked the ' + (t.via === 'oauth' ? 'sign-in' : 'token') + ' for ' + t.device + '.', bad: false };
    } catch (e) {
      state.agentTokenMsg = { text: String(e.message || e), bad: true };
    }
    state.agentTokenBusy = false;
    state.agentTokenArmed = null;
    state.focusAfter = 'agent-token-device';
    await loadAgentTokens();
  }

  // Settings → Files (#544): how long a room keeps a file. Admins only (the owner, on a desktop
  // broker). Shortening asks first, with the shared confirm dialog, because the next sweep deletes
  // what is now past the new number. The size limits stay in config.toml.
  function buildSettingsFiles(panel) {
    panel.append(el('h3', null, 'Files'),
      el('p', 'fine', 'How long switchboard keeps an uploaded file. The largest file and the most a room'
        + ' holds are set in config.toml.'));
    const row = el('div', 'settings-files');
    const label = el('label', 'settings-label', 'Keep files for');
    label.setAttribute('for', 'settings-files-days');
    const days = el('input');
    days.type = 'number';
    days.id = 'settings-files-days';
    days.min = '1';
    days.max = '365';
    // Empty and disabled, with the checkbox, until the broker says what is saved: a Save before then
    // skipped the check for fewer days, and the answer, landing later, overwrote what had been typed.
    days.disabled = true;
    const unit = el('span', null, 'days');
    const neverRow = el('label', 'check-row');
    const never = el('input');
    never.type = 'checkbox';
    never.id = 'settings-files-never';
    never.disabled = true;
    neverRow.append(never, el('span', null, 'Never delete files on a schedule'));
    const neverHint = el('p', 'fine', 'A file then stays until its room is deleted.');
    const status = el('span', 'fine');
    status.id = 'settings-files-status';
    status.setAttribute('role', 'status');
    const save = btn('btn-primary', 'Save');
    save.id = 'settings-files-save';
    row.append(label, days, unit);
    panel.append(row, settingsField(neverRow, neverHint));
    const bar = settingsSaveBar(panel, 'files', [days, never], save, status,
      function () { days.disabled = never.checked; });
    let current = null;
    function apply(n) {
      current = n;
      state.fileDays = n;
      never.checked = n === 0;
      never.disabled = false;
      days.disabled = n === 0;
      if (n !== 0) days.value = String(n);
      else if (!days.value) days.value = '30';  // what unticking never starts from, as before
      bar.saved();
    }
    never.addEventListener('change', function () { days.disabled = never.checked; });
    api('GET', '/api/settings/files').then(function (res) {
      apply(res.days);
    }, function (e) {
      status.textContent = String(e.message || e);
      status.classList.add('bad');
    });
    save.addEventListener('click', async function () {
      const next = never.checked ? 0 : Number(days.value);
      if (next !== 0 && (!Number.isInteger(next) || next < 1 || next > 365)) {
        status.textContent = 'Choose 1 to 365 days, or never.';
        status.classList.add('bad');
        return;
      }
      const shortening = current !== null && next !== current && (current === 0 || (next !== 0 && next < current));
      if (shortening) {
        if ($('app-dialog').open) $('app-dialog').close('cancel');
        const ok = await confirmDialog('Keep files for fewer days?',
          'Files older than ' + next + ' days will be deleted at the next cleanup.', 'Save');
        if (!ok) { openSettings('files'); return; }
      }
      status.classList.remove('bad');
      bar.saving(true);
      try {
        const res = await api('PUT', '/api/settings/files', { days: next });
        apply(res.days);
        status.textContent = 'Saved.';
      } catch (e) {
        status.textContent = String(e.message || e);
        status.classList.add('bad');
      } finally { bar.saving(false); }
      if (shortening && !$('app-dialog').open) openSettings('files');
    });
  }

  // Settings → Links (§60): rules that turn a reference such as !42 or ABC-123 in a message into a link.
  // Admins only (the owner, on a desktop broker). Each rule is a pattern with one group and an address
  // whose $1 stands for what the group matched. The server decides what may be saved and says why when
  // it refuses; the page only collects the text and shows the answer. A save replaces the whole list.
  function buildSettingsLinks(panel) {
    panel.append(el('h3', null, 'Links'),
      el('p', 'fine', 'Turn references in messages into links. Only an admin sets these; a message can\u2019t.'));
    const list = el('div', 'settings-links');
    list.id = 'settings-links-list';
    const status = el('span', 'fine');
    status.id = 'settings-links-status';
    status.setAttribute('role', 'status');
    const add = btn('btn', 'Add a rule');
    add.id = 'settings-links-add';
    // off until the saved rules arrive: their fill() removes every row, so a row added before then was
    // wiped (#1165, as #1160 and #1162); a failed GET leaves it off, with the error shown
    let loaded = false;
    const save = btn('btn-primary', 'Save');
    save.id = 'settings-links-save';
    let bar = null;
    function changed() { if (bar) bar.changed(); }
    function draft() {
      return JSON.stringify(rows().map(function (r) {
        return [r.querySelector('.settings-link-pattern').value, r.querySelector('.settings-link-url').value];
      }));
    }
    let max = 8;
    function rows() { return Array.from(list.querySelectorAll('.settings-link-row')); }
    function refresh() {
      add.disabled = !loaded || rows().length >= max;
      const none = list.querySelector('.settings-links-none');
      if (rows().length && none) none.remove();
      else if (!rows().length && !none) list.append(el('p', 'fine settings-links-none', 'No rules yet: nothing in a message becomes a link.'));
    }
    function addRow(rule) {
      const row = el('div', 'settings-link-row');
      const n = rows().length + 1;
      const pat = el('input');
      pat.type = 'text';
      pat.className = 'settings-link-pattern';
      pat.maxLength = 60;
      pat.placeholder = 'Pattern, like !(\\d+)';
      pat.setAttribute('aria-label', 'Pattern of rule ' + n);
      pat.setAttribute('autocomplete', 'off');
      pat.setAttribute('spellcheck', 'false');
      pat.value = rule ? rule.pattern : '';
      const url = el('input');
      url.type = 'text';
      url.className = 'settings-link-url';
      url.maxLength = 100;
      url.placeholder = 'Address, like https://example.com/issues/$1';
      url.setAttribute('aria-label', 'Address of rule ' + n);
      url.setAttribute('autocomplete', 'off');
      url.setAttribute('spellcheck', 'false');
      url.value = rule ? rule.url : '';
      const del = btn('btn', 'Remove');
      del.setAttribute('aria-label', 'Remove rule ' + n);
      del.addEventListener('click', function () {
        row.remove();
        refresh();
        status.textContent = '';
        changed();
        add.focus();  // a removed row always leaves room under the limit, so Add is enabled
      });
      pat.addEventListener('input', function () { status.textContent = ''; changed(); });
      url.addEventListener('input', function () { status.textContent = ''; changed(); });
      row.append(pat, url, del);
      for (const n2 of list.querySelectorAll('.settings-links-none')) n2.remove();
      list.append(row);
      refresh();
      return pat;
    }
    function fill(rules) {
      for (const r of rows()) r.remove();
      for (const r of rules) addRow(r);
      refresh();
    }
    add.addEventListener('click', function () { addRow(null).focus(); status.textContent = ''; changed(); });
    api('GET', '/api/settings/links').then(function (res) {
      max = res.max || 8;
      loaded = true;
      fill(res.rules || []);
      if (bar) bar.saved();
    }, function (e) {
      status.textContent = String(e.message || e);
      status.classList.add('bad');
    });
    save.addEventListener('click', async function () {
      const rules = [];
      for (const r of rows()) {
        const pattern = r.querySelector('.settings-link-pattern').value.trim();
        const url = r.querySelector('.settings-link-url').value.trim();
        if (pattern || url) rules.push({ pattern: pattern, url: url });
      }
      status.classList.remove('bad');
      bar.saving(true);
      try {
        const res = await api('PUT', '/api/settings/links', { rules: rules });
        fill(res.rules || []);
        bar.saved();
        if (state.me) state.me.ref_links = res.rules || [];
        window.SBMarkdown.setRefLinks(res.rules || []);
        renderLog();
        status.textContent = 'Saved.';
      } catch (e) {
        status.textContent = String(e.message || e);
        status.classList.add('bad');
      } finally { bar.saving(false); }
    });
    // Add a rule acts on the list at once: it sits under the rows like the other immediate actions, never as a
    // full-width bar (UI.md, "Buttons")
    const adds = el('div', 'settings-actions');
    adds.append(add);
    panel.append(list, adds, settingsField(el('p', 'fine', 'A rule has a pattern with one group in'
      + ' parentheses, and an address that starts with https://, where $1 is what the group matched.'
      + ' For example, the pattern !(\\d+) with https://gitlab.example.com/group/project/-/merge_requests/$1'
      + ' makes !42 a link.')));
    bar = settingsSaveBar(panel, 'links', [], save, status, null, {
      read: draft,
      write: function (text) { fill(JSON.parse(text).map(function (r) { return { pattern: r[0], url: r[1] }; })); },
      focus: add,
    });
    refresh();
  }

  // Settings → Backups (§57.1): JSON checks precede native downloads, so large archives
  // never enter JavaScript memory. Creation and the actual GET both require fresh identity.
  function backupLink(job) {
    // A button, not an anchor: no script sets a link target but md.js (test_one_vetted_link_path).
    // The path is fixed text plus a job id of 32 hex digits, and the answer is an attachment, so
    // the page stays where it is while the browser streams the file to disk.
    const b = btn('btn', 'Download archive');
    b.addEventListener('click', async function () {
      b.setAttribute('aria-busy', 'true');
      try {
        await withFreshCheck(function () { return api('GET', '/api/backups/' + job.id); });
        window.location.assign('/api/backups/' + job.id + '/download');
      } catch (e) {
        renderBackupNotice({ id: job.id, state: 'expired' }, String(e.message || e));
      } finally { b.removeAttribute('aria-busy'); }
    });
    return b;
  }

  function renderBackupNotice(job, text) {
    if (!(state.me || {}).can_backup || !job || !/^[0-9a-f]{32}$/.test(job.id || '')) return;
    const band = $('banner-backup');
    band.replaceChildren(icon('clip'), el('span', 'backup-notice-text', text || 'Backup ready.'));
    if (job.state === 'ready' && job.download === true) band.append(backupLink(job));
    const dismiss = btn('btn', 'Dismiss');
    dismiss.setAttribute('aria-label', 'Dismiss backup notice');
    dismiss.addEventListener('click', function () {
      band.classList.add('hidden');
      if (phone() && tryFocus($('rooms-toggle'))) return;
      if (!tryFocus($('me-settings'))) tryFocus($('input'));
    });
    band.append(dismiss);
    band.classList.remove('hidden');
  }

  async function loadBackupStatus(showNotice) {
    if (!(state.me || {}).can_backup) return;
    const generation = (state.backupGeneration || 0) + 1;
    state.backupGeneration = generation;
    const data = await api('GET', '/api/backups');
    // An older status read cannot replace a response requested after a ready notice.
    if (generation !== state.backupGeneration || !(state.me || {}).can_backup) return;
    state.backupInfo = data;
    paintBackupSettings();
    if (showNotice !== false && data.job && data.job.state === 'ready' && data.job.download) {
      renderBackupNotice(data.job, 'Your backup is ready. Its link expires ten minutes after completion.');
    }
  }

  function paintBackupSettings() {
    const button = document.getElementById('backup-start');
    const status = document.getElementById('backup-status');
    const links = document.getElementById('backup-download');
    if (!button || !status || !links || !state.backupInfo) return;
    const data = state.backupInfo;
    const me = state.me || {};
    const reauth = me.signin || me.password || me.passkeys || me.fresh;
    const retry = Math.max(0, Math.min(300, Number(data.retry_after) || 0));
    button.disabled = !reauth || !!data.running || retry > 0;
    links.replaceChildren();
    if (!reauth) {
      status.textContent = 'Web backup needs a password or passkey. On this desktop, use switchboard backup <archive>.';
    } else if (data.running) {
      status.textContent = 'Backup running. Rooms and agents can keep working.';
    } else {
      const job = data.job;
      if (job && job.state === 'ready' && job.download && /^[0-9a-f]{32}$/.test(job.id || '')) {
        status.textContent = 'Backup ready. The download link expires ten minutes after completion.';
        links.append(backupLink(job));
      } else if (job && job.state === 'failed') {
        status.textContent = 'Backup failed. Check free space and stored files.';
      } else if (job && job.state === 'expired') {
        status.textContent = 'The download link expired. Make another backup when you need one.';
      } else status.textContent = 'Ready to back up.';
      if (retry > 0) status.textContent += ' Another backup is available in ' + Math.ceil(retry / 60) + ' min.';
    }
    if (state.backupTimer) clearTimeout(state.backupTimer);
    if (retry > 0) state.backupTimer = setTimeout(function () {
      loadBackupStatus(false).catch(function () {});
    }, retry * 1000 + 100);
  }

  function buildSettingsBackups(panel) {
    panel.append(el('h3', null, 'Backups'),
      el('p', 'fine', 'Save every room, private history, people and stored files in one archive. '
        + 'It includes password and token hashes, sessions and passkeys. Keep the download private. '
        + 'Deployment configuration stays with the deployment.'),
      el('p', 'fine', 'A backup runs in the background while rooms and agents carry on. '
        + 'Confirm it’s you first. One backup every five minutes; the last three archives are kept. '
        + 'Restoring an archive needs a restart.'));
    const actions = el('div', 'settings-actions');
    const start = btn('btn primary', 'Back up now');
    start.id = 'backup-start';
    start.disabled = true;
    const links = el('div');
    links.id = 'backup-download';
    actions.append(start, links);
    const status = el('p', 'fine', 'Checking backup status…');
    status.id = 'backup-status';
    status.setAttribute('role', 'status');
    panel.append(actions, status);
    start.addEventListener('click', async function () {
      start.disabled = true;
      try {
        await withFreshCheck(function () { return api('POST', '/api/backups', {}); });
        await loadBackupStatus();
      } catch (e) {
        status.textContent = String(e.message || e);
        start.disabled = false;
      }
    });
    loadBackupStatus().catch(function (e) { status.textContent = String(e.message || e); });
  }

  const SETTINGS_BUILDERS = {
    profile: buildSettingsProfile, appearance: buildSettingsAppearance,
    rooms: buildSettingsRooms, agents: buildSettingsAgents, files: buildSettingsFiles, links: buildSettingsLinks,
    security: buildSettingsSecurity, backups: buildSettingsBackups,
  };

  // The phone list's one-line summary for a group, from the current (possibly just-typed) state.
  function settingsGroupSummary(key) {
    const me = state.me || {};
    const prefs = me.preferences || {};
    const wakeDefaults = me.wake_defaults || {};
    if (key === 'profile') {
      const full = [me.first_name, me.last_name].filter(Boolean).join(' ');
      return (full ? full + ' · ' : '') + '@' + (me.human || '');
    }
    if (key === 'appearance') {
      const THEME_WORD = { system: 'System', light: 'Light', dark: 'Dark' };
      const SIZE_WORD = { small: 'Small', default: 'Default', large: 'Large', larger: 'Larger' };
      return (THEME_WORD[prefs.theme] || 'System') + ' theme · ' + (SIZE_WORD[prefs.text_size] || 'Default') + ' text';
    }
    if (key === 'rooms') {
      const rules = (prefs.room_rules || '').trim();
      const rulesPart = rules ? firstLine(rules, 40) : 'No default rules';
      const budget = has(prefs.budget_per_hour) ? prefs.budget_per_hour : (wakeDefaults.budget_per_hour || {}).value;
      const hops = has(prefs.hop_limit) ? prefs.hop_limit : (wakeDefaults.hop_limit || {}).value;
      return rulesPart + ' · ' + (Number(budget) > 0 ? budget + ' wakes an hour' : 'no wake limit')
        + ' · ' + (Number(hops) > 0 ? hops + ' hops' : 'no hop limit');
    }
    if (key === 'agents') {
      const list = state.agentTokens;
      if (!list) return 'Tokens for your agents';
      return list.tokens.length ? plural(list.tokens.length, 'device', 'devices') : 'No agent tokens yet';
    }
    if (key === 'links') {
      const n = (me.ref_links || []).length;
      return n ? plural(n, 'rule', 'rules') : 'No reference links yet';
    }
    if (key === 'files') {
      const days = state.fileDays;
      if (days === 0) return 'Kept until the room is deleted';
      if (typeof days === 'number') return 'Kept for ' + days + ' days';
      return 'How long files are kept';
    }
    return (me.password ? 'Password set' : 'No password set') + ' · '
      + (me.passkeys ? plural(me.passkeys, 'passkey', 'passkeys') : 'no passkeys yet');
  }

  // Builds the whole sheet: the fixed header (title, phone back button, ×), the desktop rail
  // (a WAI-ARIA vertical tablist) beside the always-present panels, the phone list (its own
  // plain buttons, not tabs: the rail is wide-only chrome) and the rail/list-foot (Sign out,
  // the version). Every panel stays in the DOM; only `hidden` toggles which one shows, so a
  // draft in one survives a switch to another (#232) and openSettings' own `/api/me` refresh.
  function buildSettings(form, head, title, close, requestedGroup) {
    const me = state.me || {};
    const hasSecurity = !!(me.signin || me.hosted);
    const groups = SETTINGS_GROUPS.filter(function (g) {
      if (g.key === 'security') return hasSecurity;
      if (g.key === 'files') return !!me.can_set_icons;
      if (g.key === 'links') return !!me.can_set_links;
      if (g.key === 'backups') return !!me.can_backup;
      return true;
    });
    const initial = groups.some(function (g) { return g.key === requestedGroup; }) ? requestedGroup : 'profile';
    const jumpToGroup = !!requestedGroup;  // a caller that named a group skips the phone list too
    let currentGroup = initial;

    const back = btn('back-btn settings-back narrow-only', null);
    back.id = 'settings-back';
    back.classList.add('hidden');
    back.append(icon('chev-left'), el('span', null, 'Settings'));
    back.addEventListener('click', function () { backToList(); });
    const titleWrap = el('div', 'settings-title-wrap');
    titleWrap.append(back, title);
    head.append(titleWrap, close);

    // Looked up here, not by id: the tabs and panels aren't attached to the document until this
    // whole sheet is (openDialog's dlg.replaceChildren after build returns), so getElementById
    // can't find them yet when the initial focus and selection are set up below.
    const tabsByKey = {};
    const panelsByKey = {};
    const rail = el('div', 'settings-rail wide-only');
    rail.id = 'settings-rail';
    rail.setAttribute('role', 'tablist');
    rail.setAttribute('aria-orientation', 'vertical');
    rail.setAttribute('aria-label', 'Settings groups');
    groups.forEach(function (g) {
      const tab = btn('settings-tab', null);
      tab.id = 'settings-tab-' + g.key;
      tab.dataset.group = g.key;
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-controls', 'settings-panel-' + g.key);
      tab.setAttribute('aria-selected', 'false');
      tab.tabIndex = -1;
      tab.append(icon(g.icon), el('span', null, g.label));
      tab.addEventListener('click', function () { selectTab(g.key); });
      rail.append(tab);
      tabsByKey[g.key] = tab;
    });
    rail.addEventListener('keydown', function (ev) {
      const dir = { ArrowDown: 1, ArrowUp: -1 }[ev.key];
      const jump = { Home: 'first', End: 'last' }[ev.key];
      if (!dir && !jump) return;
      ev.preventDefault();
      const tabs = Array.prototype.slice.call(rail.children);
      const i = tabs.findIndex(function (t) { return t.getAttribute('aria-selected') === 'true'; });
      const next = jump === 'first' ? tabs[0] : jump === 'last' ? tabs[tabs.length - 1]
        : tabs[(i + dir + tabs.length) % tabs.length];
      selectTab(next.dataset.group);
      next.focus();
    });

    const panelsWrap = el('div', 'settings-panels');
    panelsWrap.id = 'settings-panels';
    groups.forEach(function (g) {
      const panelEl = el('div', 'settings-panel');
      panelEl.id = 'settings-panel-' + g.key;
      panelEl.setAttribute('role', 'tabpanel');
      panelEl.setAttribute('aria-labelledby', 'settings-tab-' + g.key);
      panelEl.classList.add('hidden');
      SETTINGS_BUILDERS[g.key](panelEl);
      // a group without a save bar (Appearance, Sign-in & security) scrolls in the same padded
      // box as one with a bar, which settingsSaveBar builds
      if (!panelEl.querySelector('.settings-panel-content')) {
        const content = el('div', 'settings-panel-content');
        while (panelEl.firstChild) content.append(panelEl.firstChild);
        panelEl.append(content);
      }
      panelsWrap.append(panelEl);
      panelsByKey[g.key] = panelEl;
    });

    const list = el('div', 'settings-list narrow-only');
    list.id = 'settings-list';

    const foot = el('div', 'settings-foot');
    foot.id = 'settings-foot';
    const signOut = btn('btn', 'Sign out');
    signOut.id = 'settings-sign-out';
    signOut.addEventListener('click', async function () {
      try { await api('POST', '/logout', {}); } catch (e) { /* already signed out */ }
      location.replace('/');
    });
    const versionLine = el('p', 'settings-version fine');
    versionLine.id = 'settings-version';
    if (me.version) {
      versionLine.textContent = 'switchboard ' + me.version;
      if (me.commit) versionLine.title = 'Git commit ' + me.commit;
    }
    foot.append(signOut, versionLine);

    // DOM order (not visual order, which the grid in style.css controls): rail, panels, list,
    // foot. That makes Tab from the selected rail tab land in the panel, as the keyboard spec
    // asks, and on a phone's list screen Tab reaches the foot's Sign out after the rows.
    const body = el('div', 'settings-body');
    body.append(rail, panelsWrap, list, foot);
    form.append(body);

    function groupByKey(key) { return groups.find(function (g) { return g.key === key; }) || groups[0]; }

    function renderList() {
      list.replaceChildren();
      groups.forEach(function (g) {
        const row = btn('settings-row', null);
        row.id = 'settings-row-' + g.key;
        const left = el('span', 'settings-row-icon');
        left.append(icon(g.icon));
        const main = el('span', 'settings-row-main');
        main.append(el('span', 'settings-row-name', g.label), el('span', 'settings-row-sub', settingsGroupSummary(g.key)));
        row.append(left, main, icon('chev-right'));
        row.addEventListener('click', function () { openGroupPage(g.key); });
        list.append(row);
      });
    }

    function setActiveGroup(key) {
      currentGroup = key;
      groups.forEach(function (g) {
        const tab = tabsByKey[g.key];
        const panelEl = panelsByKey[g.key];
        const active = g.key === key;
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
        panelEl.classList.toggle('hidden', !active);
      });
    }

    // Only the phone screens need toggling: on a desktop the rail and foot stay visible (the
    // panels container never hides), and the list and back button stay CSS-hidden (`wide-only`).
    function applyPhoneView(groupOpen) {
      const onPhone = phone();
      list.classList.toggle('hidden', !onPhone || groupOpen);
      back.classList.toggle('hidden', !onPhone || !groupOpen);
      panelsWrap.classList.toggle('hidden', onPhone && !groupOpen);
      foot.classList.toggle('hidden', onPhone && groupOpen);
    }

    function selectTab(key) { setActiveGroup(key); }

    function openGroupPage(key) {
      setActiveGroup(key);
      title.textContent = groupByKey(key).label;
      applyPhoneView(true);
      back.focus();
    }

    function backToList() {
      const prevGroup = currentGroup;
      title.textContent = 'Settings';
      renderList();
      applyPhoneView(false);
      const row = list.querySelector('#settings-row-' + prevGroup);
      if (row) row.focus();
    }

    setActiveGroup(initial);
    let focusTarget;
    if (phone()) {
      if (jumpToGroup) {
        title.textContent = groupByKey(initial).label;
        applyPhoneView(true);
        focusTarget = back;
      } else {
        title.textContent = 'Settings';
        renderList();
        applyPhoneView(false);
        focusTarget = list.querySelector('#settings-row-' + initial);
      }
    } else {
      title.textContent = 'Settings';
      focusTarget = tabsByKey[initial];
    }
    return focusTarget;
  }

  function openSettings(group) {
    const themeAtOpen = (((state.me || {}).preferences || {}).theme || 'system');
    const sizeAtOpen = (((state.me || {}).preferences || {}).text_size || 'default');
    const rulesAtOpen = (((state.me || {}).preferences || {}).room_rules || '');
    const budgetAtOpen = ((state.me || {}).preferences || {}).budget_per_hour;
    const hopsAtOpen = ((state.me || {}).preferences || {}).hop_limit;
    const aloudAtOpen = readsAloud();
    if (phone()) setNav(false);
    openDialog({ kind: 'settings', title: 'Settings', group: group, build: buildSettings }).then(function () {
      // a new agent token is shown on this sheet only: closed, it's gone from the page too
      state.newAgentToken = null;
      state.agentTokens = null;
    });
    // A fresh count and check status may have changed in another tab.
    const meAtOpen = Object.assign({}, state.me || {});
    api('GET', '/api/me').then(function (me) {
      // What this page changed while the GET was in flight is newer than its answer (a webhook saved, a toggle
      // turned, a passkey added): applied, the older answer undid it on the page. preferences go field by field.
      for (const key of Object.keys(state.me || {})) {
        if (key !== 'preferences' && state.me[key] !== meAtOpen[key]) me[key] = state.me[key];
      }
      // A selection made while GET was in flight is newer than its response.
      if ((((state.me || {}).preferences || {}).theme || 'system') !== themeAtOpen) {
        me.preferences.theme = state.me.preferences.theme;
      } else if (me.preferences.theme !== themeAtOpen) {
        document.documentElement.dataset.theme = me.preferences.theme;
        if (whiteboard) whiteboard.theme();
        window.dispatchEvent(new Event('switchboard-theme-change'));
        for (const button of document.querySelectorAll('.settings-theme-option')) {
          button.setAttribute('aria-pressed', String(button.id === 'settings-theme-' + me.preferences.theme));
        }
      }
      if ((((state.me || {}).preferences || {}).text_size || 'default') !== sizeAtOpen) {
        me.preferences.text_size = state.me.preferences.text_size;
      } else if (me.preferences.text_size !== sizeAtOpen) {
        document.documentElement.dataset.textSize = me.preferences.text_size;
        for (const button of document.querySelectorAll('.settings-text-options button')) {
          button.setAttribute('aria-pressed', String(button.id === 'settings-text-' + me.preferences.text_size));
        }
      }
      if ((((state.me || {}).preferences || {}).room_rules || '') !== rulesAtOpen) {
        me.preferences.room_rules = state.me.preferences.room_rules;
      } else if (me.preferences.room_rules !== rulesAtOpen) {
        const input = $('settings-room-rules');
        if (input && input.value === rulesAtOpen) {
          input.value = me.preferences.room_rules;
          $('settings-rules-count').textContent = input.value.length + ' / 2000';
        }
      }
      const numStr = function (v) { return has(v) ? String(v) : ''; };
      if (((state.me || {}).preferences || {}).budget_per_hour !== budgetAtOpen) {
        me.preferences.budget_per_hour = state.me.preferences.budget_per_hour;
      } else if (me.preferences.budget_per_hour !== budgetAtOpen) {
        const input = $('settings-budget');
        if (input && input.value === numStr(budgetAtOpen)) input.value = numStr(me.preferences.budget_per_hour);
      }
      if (((state.me || {}).preferences || {}).hop_limit !== hopsAtOpen) {
        me.preferences.hop_limit = state.me.preferences.hop_limit;
      } else if (me.preferences.hop_limit !== hopsAtOpen) {
        const input = $('settings-hops');
        if (input && input.value === numStr(hopsAtOpen)) input.value = numStr(me.preferences.hop_limit);
      }
      if (readsAloud() !== aloudAtOpen) me.preferences.read_aloud = readsAloud();
      if ($('settings-budget')) {
        $('settings-budget-source').textContent =
          wakeSourceText($('settings-budget').value, me.wake_defaults.budget_per_hour, '/hour');
        $('settings-hops-source').textContent =
          wakeSourceText($('settings-hops').value, me.wake_defaults.hop_limit, '');
      }
      state.me = me;
      markReadAloud();
      renderSettingsAccount();
    }, function () {});
    // openDialog starts on the next microtask, after the preceding modal closed.
    Promise.resolve().then(renderSettingsAccount);
  }

  // --------------------------------------------------------------- people
  // The admin section (DESIGN.md §32.3), for the admin on a hosted broker: Add someone (a name:
  // a one-time password to send them, shown once, with the invite text and a Copy button), and
  // everyone here with how they sign in, a New one-time password (a reset) and Remove.
  const PERSON_NAME = /^[a-z][a-z0-9_-]{0,23}$/;
  const SIGN_IN_TEXT = {
    admin: 'the owner', password: 'signs in with a password', passkey: 'signs in with a passkey',
    google: 'signs in with Google',
    'one-time': 'hasn\'t signed in yet: one-time password', expired: 'one-time password expired',
  };

  async function loadPeople(render) {
    const data = await api('GET', '/api/people');
    state.people = data.people || [];
    // every private room's name and people, for an admin (§44.4, §51); never its contents
    try { state.privateRooms = (await api('GET', '/api/private-rooms')).rooms || []; } catch (e) { state.privateRooms = []; }
    if (render !== false) renderPeoplePanel();
    renderComposerMentions();  // a newly added (or removed) person changed who can be @mentioned
  }

  // The admin's view of private rooms (§44.4): their names and people, never what's in them.
  // Privacy is from other people, not from whoever runs the server, who can read the database.
  function privateRoomsCard(rooms) {
    const card = el('div', 'info-card private-rooms-card');
    card.id = 'private-rooms';
    const head = el('div', 'card-head');
    head.append(icon('lock'), el('span', 'card-name', 'Private rooms'));
    card.append(head, el('p', 'fine', 'Only their people see them. You see their names and people here, not what’s in them.'));
    const list = el('ul', 'private-rooms-list');
    for (const r of rooms) {
      const li = el('li');
      li.dataset.room = r.name;
      li.append(el('strong', null, r.name), document.createTextNode(' · ' + (r.people.length ? r.people.join(', ') : 'nobody')));
      list.append(li);
    }
    card.append(list);
    return card;
  }

  // Who can't sign in (#240, DESIGN.md §39.3): a person with no email, since only an email (or
  // `admin`) signs anyone in. An admin is told how many there are, and who, so they can set the
  // emails. The owner isn't counted: `admin` signs them in whatever happens. Another admin with
  // no email still can't. This follows the broker's rule (people.account).
  function peopleWithoutEmail() {
    return state.people.filter(function (p) { return !p.owner && !p.email; });
  }

  function personLabel(p) {
    return [p.first_name, p.last_name].filter(Boolean).join(' ') || p.name;
  }

  // Each name goes to that person's Email field, where the admin sets it: their cards are further
  // down, and focus lands in the field, not on a button that is about to disappear.
  function noEmailNote(who) {
    const one = who.length === 1;
    const list = el('ul', 'no-email-list');
    for (const p of who) {
      const b = btn('btn btn-ghost-sm', personLabel(p));
      b.dataset.focus = 'no-email:' + p.id;
      b.title = 'Go to the Email field of ' + p.name;
      b.setAttribute('aria-label', 'Set an email for ' + personLabel(p));
      b.addEventListener('click', function () {
        const input = document.getElementById('email-' + p.id);
        if (!input) return;
        const card = input.closest('.person-card');
        if (card) card.scrollIntoView({ block: 'start' });
        tryFocus(input);
      });
      const li = el('li');
      li.append(b);
      list.append(li);
    }
    const title = one ? '1 person can’t sign in' : who.length + ' people can’t sign in';
    const n = note('amber', 'info', title, [
      el('p', null, 'They have no email, and only an email signs someone in.'
        + ' Set one for ' + (one ? 'them' : 'each of them') + '.'),
      list,
    ]);
    n.id = 'no-email-note';
    return n;
  }

  function peopleResult(id, text, bad) {
    const n = document.getElementById('people-result-' + id);
    if (n) {
      n.textContent = text;
      n.classList.toggle('bad', !!bad);
    }
  }

  function inviteCard(inv) {
    const card = el('div', 'info-card invite-card');
    card.tabIndex = -1;
    card.dataset.focus = 'invite';
    const head = el('div', 'card-head');
    head.append(icon('check'), el('span', 'card-name', 'Send this to ' + inv.name));
    card.append(head);
    card.append(el('p', 'info-step', 'It\'s the only time you\'ll see this one-time password. It works for 7 days,'
      + ' and only until ' + inv.name + ' chooses their own password or passkey.'));
    const box = el('div', 'info-cmd invite-text');
    const code = el('code', null, inv.invite);
    code.id = 'invite-text';
    const copy = btn('copy-btn');
    copy.id = 'copy-invite';
    copy.dataset.focus = 'copy:invite';
    const lbl = state.copiedInvite ? 'Copied' : 'Copy the invite';
    copy.setAttribute('aria-label', lbl);
    copy.title = lbl;
    copy.append(icon(state.copiedInvite ? 'check' : 'copy'));
    copy.addEventListener('click', function () {
      clipboardWrite(inv.invite).then(function () {
        state.copiedInvite = true;
        renderPeoplePanel();
        setTimeout(function () {
          state.copiedInvite = false;
          renderPeoplePanel();
        }, COPIED_MS);
      }, function () { copyFailed(copy, code); });
    });
    box.append(code, copy);
    card.append(box);
    const btns = el('div', 'dialog-buttons');
    const done = btn('btn', 'Done');
    done.id = 'invite-done';
    done.addEventListener('click', function () {
      state.invite = null;
      state.copiedInvite = false;
      renderPeoplePanel(true);
      tryFocus(document.getElementById('person-first'));
    });
    btns.append(done);
    card.append(btns);
    return card;
  }

  // a screen name, as the broker makes it (people._slug): accents
  // dropped, lowercase, spaces and . + as -, a letter first, at most 24
  function slugName(text) {
    let t = String(text || '').normalize('NFKD').replace(/[̀-ͯ]/g, '').toLowerCase();
    t = t.replace(/[\s.+]+/g, '-').replace(/[^a-z0-9_-]/g, '').replace(/^[^a-z]+/, '').replace(/-{2,}/g, '-');
    return t.slice(0, 24).replace(/-+$/, '');
  }

  // the username Add someone suggests (people.name_for, when there is an email, #563): the
  // local part, then a digit, the first nobody here has. No last-initial try: that was only
  // for a first-name base, which the page no longer suggests.
  function suggestName(email) {
    const raw = String(email || '');
    const at = raw.indexOf('@');
    const base = slugName(at < 0 ? raw : raw.slice(0, at));
    if (!base) return '';
    const taken = new Set(state.people.map(function (p) { return p.name; }));
    const tries = [base];
    for (let n = 2; n <= 9; n++) tries.push(base.slice(0, 23) + n);
    return tries.find(function (t) { return !taken.has(t); }) || base;
  }

  function addPersonCard() {
    const d = state.peopleDraft;
    const card = el('div', 'info-card');
    const head = el('div', 'card-head');
    head.append(icon('plus'), el('span', 'card-name', 'Add someone'));
    card.append(head);
    const form = el('form', 'info-add person-add-form');
    form.setAttribute('autocomplete', 'off');
    function field(key, id, labelText, type, placeholder, maxLength) {
      const wrap = el('div', 'person-field');
      const label = el('label', null, labelText);
      label.htmlFor = id;
      const input = el('input');
      input.type = type;
      input.id = id;
      input.dataset.focus = 'add:' + key;
      input.maxLength = maxLength;
      input.spellcheck = false;
      input.placeholder = placeholder;
      input.value = d[key];
      wrap.append(label, input);
      return { wrap: wrap, input: input };
    }
    const first = field('first', 'person-first', 'First name', 'text', 'Sam', 64);
    const last = field('last', 'person-last', 'Last name', 'text', 'Lee', 64);
    const email = field('email', 'person-email', 'Email', 'email', 'sam.lee@example.com', 254);
    email.input.autocapitalize = 'none';
    const name = field('name', 'person-name', 'Their name in the rooms', 'text', 'sam-lee', 24);
    name.input.autocapitalize = 'none';
    const names = el('div', 'person-names');
    names.append(first.wrap, last.wrap);
    function follow() {  // the username follows the email until the admin types a name (#563)
      if (d.nameTyped) return;
      d.name = suggestName(d.email);
      name.input.value = d.name;
    }
    first.input.addEventListener('input', function () { d.first = first.input.value; });
    last.input.addEventListener('input', function () { d.last = last.input.value; });
    email.input.addEventListener('input', function () { d.email = email.input.value; follow(); });
    name.input.addEventListener('input', function () { d.name = name.input.value; d.nameTyped = !!name.input.value; });
    const row = el('div', 'info-row');
    const busy = state.peopleBusy.get('add');
    const add = btn('btn btn-primary', busy ? 'Adding…' : 'Add');
    add.type = 'submit';
    add.id = 'person-add';
    add.disabled = !!busy;
    add.title = state.me && state.me.fresh ? 'makes a one-time password to send them'
      : 'asks you to confirm it\'s you first, then makes a one-time password to send them';
    row.append(name.input, add);
    form.append(names, email.wrap, name.wrap.firstChild, row);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      addPerson();
    });
    card.append(form);
    card.append(el('p', 'info-step', 'They sign in with that email and a one-time password you send them, then'
      + ' choose their own password or a passkey. Their name in the rooms fills in from the email,'
      + ' and it is what others @mention.'));
    const out = el('div', 'fine info-result');
    out.id = 'people-result-add';
    card.append(out);
    return card;
  }

  // Who this person is (#192, §39): the email they sign in with, set by the admin. It is also
  // the only Google account that signs them in, when Google sign-in is on.
  // The admin renames someone, or themselves, from their card (#114, §41): their name in the
  // rooms. Their messages keep the name they were sent under; every room gets a notice.
  // First and last name are the next row (#566, §39.6): the same route, without `name`, so
  // saving them posts no rename notice. The username lock does not apply to that row.
  function nameRow(p) {
    const key = p.id === null ? 'owner' : String(p.id);
    const row = el('form', 'name-row');
    row.noValidate = true;
    const label = el('label', null, 'Name');
    const input = el('input');
    input.type = 'text';
    input.id = 'name-' + key;
    input.maxLength = 24;
    input.autocomplete = 'off';
    input.autocapitalize = 'none';
    input.spellcheck = false;
    input.value = state.nameDrafts.has(key) ? state.nameDrafts.get(key) : p.name;
    input.dataset.focus = 'name:' + key;
    input.addEventListener('input', function () { state.nameDrafts.set(key, input.value); });
    const locked = p.id === null && state.me && state.me.name_locked;
    input.readOnly = !!locked;
    if (locked) input.title = 'Set when switchboard starts (SWITCHBOARD_HUMAN_NAME)';
    label.setAttribute('for', input.id);
    const save = btn('btn', 'Rename');
    save.type = 'submit';
    save.id = 'name-save-' + key;
    save.dataset.focus = 'name-save:' + key;
    save.disabled = !!locked;
    const note = state.nameNotes.get(key);
    const out = el('span', 'fine name-result' + (note && note.bad ? ' bad' : ''), note ? note.text : '');
    out.id = 'name-result-' + key;
    out.setAttribute('role', 'status');
    row.append(label, input, save, out);
    row.addEventListener('submit', async function (ev) {
      ev.preventDefault();
      const name = String(input.value || '').trim().toLowerCase();
      if (name === p.name) return;
      if (!PERSON_NAME.test(name)) {
        state.nameNotes.set(key, { text: 'A name looks like bob or bob-k: a letter first, then letters, digits, _ or -, at most 24.', bad: true });
        renderPeoplePanel(true);
        return;
      }
      save.disabled = true;
      try {
        await withFreshCheck(function () { return api('POST', '/api/people/' + key + '/name', { name: name }); });
        state.nameDrafts.delete(key);
        state.nameNotes.set(key, { text: 'Renamed' });
        if (p.id === null) state.me = await api('GET', '/api/me');
        await loadPeople().catch(function () {});
        renderBuddies();
        updateTitle();
      } catch (e) {
        state.nameNotes.set(key, { text: String(e.message || e), bad: true });
      } finally {
        save.disabled = false;
        renderPeoplePanel(true);
      }
    });
    return row;
  }

  function namesRow(p) {
    const key = p.id === null ? 'owner' : String(p.id);
    const row = el('form', 'names-row');
    row.noValidate = true;
    const draft = state.namesDrafts.get(key);
    function part(which, labelText, value) {
      const wrap = el('div', 'person-field');
      const input = el('input');
      input.type = 'text';
      input.id = which + '-' + key;
      input.maxLength = 64;  // people.MAX_NAME_PART
      input.size = 12;  // the value must not set the field's min-content width (#566)
      input.autocomplete = 'off';
      input.spellcheck = false;
      input.value = draft ? draft[which] : (value || '');
      input.dataset.focus = which + ':' + key;
      const label = el('label', null, labelText);
      label.setAttribute('for', input.id);
      wrap.append(label, input);
      return { wrap: wrap, input: input };
    }
    const first = part('first', 'First name', p.first_name);
    const last = part('last', 'Last name', p.last_name);
    const firstInput = first.input;
    const lastInput = last.input;
    function keep() {
      state.namesDrafts.set(key, { first: firstInput.value, last: lastInput.value });
    }
    firstInput.addEventListener('input', keep);
    lastInput.addEventListener('input', keep);
    const names = el('div', 'person-names');
    names.append(first.wrap, last.wrap);
    const save = btn('btn', 'Save');
    save.type = 'submit';
    save.id = 'names-save-' + key;
    save.dataset.focus = 'names-save:' + key;
    const note = state.namesNotes.get(key);
    const out = el('span', 'fine names-result' + (note && note.bad ? ' bad' : ''), note ? note.text : '');
    out.id = 'names-result-' + key;
    out.setAttribute('role', 'status');
    row.append(names, save, out);
    row.addEventListener('submit', async function (ev) {
      ev.preventDefault();
      const firstName = String(firstInput.value || '').trim();
      const lastName = String(lastInput.value || '').trim();
      if (firstName === (p.first_name || '') && lastName === (p.last_name || '')) return;
      save.disabled = true;
      try {
        const res = await withFreshCheck(function () {
          return api('POST', '/api/people/' + key + '/name', {
            first_name: firstName || null, last_name: lastName || null,
          });
        });
        // the people frame may have painted this already, between the post and here
        const full = [res.first_name, res.last_name].filter(Boolean).join(' ');
        const painted = (fullNameOf(res.name) || '') === full;
        state.namesDrafts.delete(key);
        state.namesNotes.set(key, { text: 'Saved' });
        if (p.id === null) state.me = await api('GET', '/api/me');
        else if (!painted && state.me) {
          const next = Object.assign({}, state.me.full_names || {});
          if (full) next[res.name] = full;
          else delete next[res.name];
          state.me.full_names = next;
        }
        await loadPeople().catch(function () {});
        renderBuddies();
        updateTitle();
        if (!painted) {
          renderPins();
          const log = $('log');
          const stick = nearBottom(log);
          renderRows(activeRoom());
          if (stick) log.scrollTop = log.scrollHeight;
          renderComposerMentions();
          if (state.pop && state.pop.kind === 'mentions') updatePopover();
        }
      } catch (e) {
        state.namesNotes.set(key, { text: String(e.message || e), bad: true });
      } finally {
        save.disabled = false;
        renderPeoplePanel(true);
      }
    });
    return row;
  }

  function emailRow(p) {
    const key = p.id === null ? 'owner' : String(p.id);
    const row = el('form', 'email-row');
    row.noValidate = true;
    const label = el('label', null, 'Email');
    const input = el('input');
    input.type = 'email';
    input.id = 'email-' + key;
    input.placeholder = 'name@example.com';
    input.maxLength = 254;
    input.autocomplete = 'off';
    // a render (the invite's Copied fading, a save on another card) mustn't wipe what's typed
    input.value = state.emailDrafts.has(key) ? state.emailDrafts.get(key) : (p.email || '');
    input.dataset.focus = 'email:' + key;
    input.addEventListener('input', function () { state.emailDrafts.set(key, input.value); });
    label.setAttribute('for', input.id);
    const save = btn('btn', p.email ? 'Change' : 'Set');
    save.type = 'submit';
    save.id = 'email-save-' + key;
    save.dataset.focus = 'email-save:' + key;
    const note = state.emailNotes.get(key);
    const out = el('span', 'fine email-result' + (note && note.bad ? ' bad' : ''), note ? note.text : '');
    out.id = 'email-result-' + key;
    out.setAttribute('role', 'status');
    row.append(label, input, save, out);
    row.addEventListener('submit', async function (ev) {
      ev.preventDefault();
      const email = String(input.value || '').trim();
      save.disabled = true;
      try {
        const res = await withFreshCheck(function () {
          return api('POST', '/api/people/' + key + '/email', { email: email || null });
        });
        if (!res) return;
        const i = state.people.findIndex(function (x) { return x.id === p.id; });
        if (i >= 0) state.people[i] = res.person;
        state.emailDrafts.delete(key);
        state.emailNotes.set(key, { text: email ? 'Saved' : 'Removed' });
      } catch (e) {
        state.emailNotes.set(key, { text: String(e.message || e), bad: true });
      } finally {
        save.disabled = false;
        renderPeoplePanel(true);
      }
    });
    return row;
  }

  function personCard(p) {
    const card = el('div', 'info-card person-card');
    card.tabIndex = -1;
    card.dataset.focus = 'person:' + (p.id === null ? 'admin' : p.id);
    const head = el('div', 'card-head');
    const av = el('span', 'avatar human sm', (p.name || '?').charAt(0).toUpperCase());
    av.setAttribute('aria-hidden', 'true');
    const full = [p.first_name, p.last_name].filter(Boolean).join(' ');
    head.append(av, el('span', 'card-name', full || p.name));
    if (full) head.append(el('span', 'person-handle', '@' + p.name));
    if (p.owner) head.append(el('span', 'chip person-chip', 'Owner'));
    else if (p.admin) head.append(el('span', 'chip person-chip', 'Admin'));
    else if (p.sign_in === 'one-time' || p.sign_in === 'expired') {
      head.append(el('span', 'chip person-chip' + (p.sign_in === 'expired' ? ' bad' : ' pending'),
        p.sign_in === 'expired' ? 'expired' : 'invited'));
    }
    card.append(head);
    const bits = [SIGN_IN_TEXT[p.sign_in] || p.sign_in];
    if (!p.owner && p.passkeys && p.sign_in !== 'passkey') bits.push(plural(p.passkeys, 'passkey', 'passkeys'));
    if (p.owner) bits.push(p.password ? 'password' : 'no password', plural(p.passkeys || 0, 'passkey', 'passkeys'));
    if (!p.email) {
      bits.push(p.owner ? 'no email yet: you sign in as admin'
        : 'no email yet: can’t sign in until you set one');
    }
    card.append(el('p', 'info-step', bits.join(' · ')));
    card.append(nameRow(p), namesRow(p), emailRow(p));
    if (!p.owner) {
      const btns = el('div', 'dialog-buttons');
      const busy = state.peopleBusy.get(p.id);
      const key = String(p.id);
      const adminLabel = busy === 'admin' ? 'Making admin…' : busy === 'unadmin' ? 'Removing admin…'
        : (p.admin ? 'Remove admin' : 'Make admin');
      const adminBtn = btn('btn', adminLabel);
      adminBtn.id = 'admin-toggle-' + key;
      adminBtn.dataset.focus = 'admin:' + key;
      adminBtn.disabled = !!busy;
      adminBtn.title = p.admin ? 'takes ' + p.name + '’s admin away'
        : 'asks you to confirm it’s you first, then makes ' + p.name + ' an admin';
      adminBtn.addEventListener('click', function () { setPersonAdmin(p, !p.admin); });
      const again = btn('btn', busy === 'reset' ? 'Making one…' : 'New one-time password');
      again.disabled = !!busy;
      again.title = 'signs ' + p.name + ' out everywhere, and makes a one-time password to send them';
      again.addEventListener('click', function () { resetPerson(p); });
      const rm = btn('btn', busy === 'remove' ? 'Removing…' : 'Remove');
      rm.disabled = !!busy;
      rm.addEventListener('click', function () { removePerson(p); });
      // An admin's own card: no Remove and no New one-time password, which would sign them out
      // with no way back in (their own password is in Settings). Giving up admin stays (§51).
      const self = !!state.me && p.name === state.me.human;
      if (self) btns.append(adminBtn);
      else btns.append(adminBtn, again, rm);
      card.append(btns);
      const noted = state.adminNotes.get(key);
      const out = el('div', 'fine info-result' + (noted && noted.bad ? ' bad' : ''), noted ? noted.text : '');
      out.id = 'people-result-' + p.id;
      card.append(out);
    }
    return card;
  }

  let peopleRenderPending = false;
  // Whether a pointer is held down, and what waits for it to be let go. A press on a panel
  // button blurs the focused input; a render then would swap the button out before the release,
  // and the click (press and release on one element) would never be sent (#1200).
  let pointerHeld = false;
  let afterPointer = null;
  document.addEventListener('pointerdown', function () { pointerHeld = true; }, true);
  function pointerEnded() {
    pointerHeld = false;
    const run = afterPointer;
    afterPointer = null;
    if (run) run();
  }
  document.addEventListener('pointerup', pointerEnded, true);
  document.addEventListener('pointercancel', pointerEnded, true);
  // A release can miss the page (an alert or a context menu during the press, the window left).
  // Without these, the next blur from Tab would wait for some later press to end. Tab's
  // keydown comes before the blur it causes, so a Tab-out renders on the next frame.
  // Only Tab: another key (Shift or Ctrl held with a click, a letter) moves no focus, and a
  // press it ended would lose its click (#1201's review, F3).
  function pointerLost() { if (pointerHeld) pointerEnded(); }
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Tab') pointerLost(); }, true);
  document.addEventListener('contextmenu', pointerLost, true);
  document.addEventListener('pointermove', function (ev) { if (ev.buttons === 0) pointerLost(); }, true);
  if (typeof window.addEventListener === 'function') window.addEventListener('blur', pointerLost);
  // byUser: the redraw answers the person's own action (a submit, Add, Remove), so it runs at
  // once even from a focused field (Enter submits from the field): otherwise its "Saved" or its
  // error would wait for the field to lose focus. Every other redraw is in the background.
  function renderPeoplePanel(byUser) {
    const body = $('people-body');
    if ($('people-panel').classList.contains('hidden')) return;
    $('people-google-lead').classList.toggle('hidden', !(state.me && state.me.sso));
    const f = document.activeElement;
    if (!byUser && f && body.contains(f) && f.matches('input, textarea')) {
      // A Copy timer or a late fetch can arrive between selecting an input's text and typing.
      // Replacing the input at that point drops the selection, so wait until editing ends.
      if (!peopleRenderPending) {
        peopleRenderPending = true;
        f.addEventListener('blur', function () {
          const go = function () {
            if (!peopleRenderPending) return;
            peopleRenderPending = false;
            renderPeoplePanel();
          };
          // Held pointer: wait for its release, then one task, so the click reaches the
          // button it started on. Tab or a script's blur: the next frame, as before.
          if (pointerHeld) afterPointer = function () { setTimeout(go, 0); };
          else requestAnimationFrame(go);
        }, { once: true });
      }
      return;
    }
    peopleRenderPending = false;
    const focused = focusKey(body);
    const typing = f && f.id === 'person-name';
    body.replaceChildren();
    if (state.invite) body.append(inviteCard(state.invite));
    const noEmail = peopleWithoutEmail();
    if (noEmail.length) body.append(noEmailNote(noEmail));
    body.append(addPersonCard());
    for (const p of state.people) body.append(personCard(p));
    if (state.privateRooms && state.privateRooms.length) body.append(privateRoomsCard(state.privateRooms));
    if (typing) tryFocus(document.getElementById('person-name'));
    else if (focused) refocus(body, focused);
  }

  async function addPerson() {
    const d = state.peopleDraft;
    const first = d.first.trim();
    const last = d.last.trim();
    const email = d.email.trim().toLowerCase();
    const name = d.name.trim().toLowerCase();
    if (!first || !last) {
      peopleResult('add', 'Give their first and last name.', true);
      return;
    }
    if (!/^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s.]{2,63}$/.test(email)) {
      peopleResult('add', 'Give the email they\'ll sign in with.', true);
      return;
    }
    if (!PERSON_NAME.test(name)) {
      peopleResult('add', 'A name looks like bob or bob-k: a letter first, then letters, digits, _ or -, at most 24.', true);
      return;
    }
    if (state.peopleBusy.get('add')) return;
    state.peopleBusy.set('add', 'add');
    renderPeoplePanel(true);
    try {
      const res = await withFreshCheck(function () {
        return api('POST', '/api/people', { first_name: first, last_name: last, email: email, name: name });
      });
      state.peopleBusy.delete('add');
      state.peopleDraft = { first: '', last: '', email: '', name: '', nameTyped: false };
      state.invite = { id: res.person.id, name: res.person.name, password: res.password, invite: res.invite };
      await loadPeople().catch(function () {});
      renderPeoplePanel(true);
      tryFocus(document.getElementById('copy-invite'));
    } catch (e) {
      state.peopleBusy.delete('add');
      renderPeoplePanel(true);
      peopleResult('add', String(e.message || e), true);
    }
  }

  async function resetPerson(p) {
    if (!await confirmDialog('Give ' + p.name + ' a new one-time password?',
      'They are signed out everywhere, and their password stops working. Their passkeys still sign them in.',
      'Reset password', true)) return;
    state.peopleBusy.set(p.id, 'reset');
    renderPeoplePanel(true);
    try {
      const res = await withFreshCheck(function () { return api('POST', '/api/people/' + p.id + '/password', {}); });
      state.peopleBusy.delete(p.id);
      state.invite = { id: p.id, name: p.name, password: res.password, invite: res.invite };
      await loadPeople().catch(function () {});
      renderPeoplePanel(true);
      tryFocus(document.getElementById('copy-invite'));
    } catch (e) {
      state.peopleBusy.delete(p.id);
      renderPeoplePanel(true);
      peopleResult(p.id, String(e.message || e), true);
    }
  }

  async function setPersonAdmin(p, on) {
    state.peopleBusy.set(p.id, on ? 'admin' : 'unadmin');
    renderPeoplePanel(true);
    const key = String(p.id);
    try {
      const call = function () { return api('POST', '/api/people/' + p.id + '/admin', { admin: on }); };
      // granting access asks you to confirm it's you; taking it away does not (§32.3, §51)
      const res = await (on ? withFreshCheck(call) : call());
      if (!res) return;
      const i = state.people.findIndex(function (x) { return x.id === p.id; });
      if (i >= 0) state.people[i] = res.person;
      state.adminNotes.set(key, { text: on ? 'Made an admin' : 'Admin removed' });
      await loadPeople().catch(function () {});
    } catch (e) {
      state.adminNotes.set(key, { text: String(e.message || e), bad: true });
    } finally {
      state.peopleBusy.delete(p.id);
      renderPeoplePanel(true);
    }
  }

  async function removePerson(p) {
    if (!await confirmDialog('Remove ' + p.name + '?',
      'They are signed out everywhere at once, and their password and passkeys stop working. Their messages stay.',
      'Remove', true)) return;
    state.peopleBusy.set(p.id, 'remove');
    renderPeoplePanel(true);
    try {
      await api('POST', '/api/people/' + p.id + '/remove', {});
      state.peopleBusy.delete(p.id);
      if (state.invite && state.invite.id === p.id) state.invite = null;
      await loadPeople().catch(function () {});
      renderPeoplePanel(true);
      tryFocus($('people-close'));
    } catch (e) {
      state.peopleBusy.delete(p.id);
      renderPeoplePanel(true);
      peopleResult(p.id, String(e.message || e), true);
    }
  }

  function openPeople() {
    state.emailDrafts.clear();
    state.emailNotes.clear();
    state.nameDrafts.clear();
    state.nameNotes.clear();
    state.namesDrafts.clear();
    state.namesNotes.clear();
    state.adminNotes.clear();
    openSheet('people-panel');
    // Wait for the first refresh before mounting editable inputs. Replacing a form while a
    // person types can drop its selection and append their new text to the old value.
    $('people-body').replaceChildren(el('p', 'fine', 'Loading people…'));
    $('people-close').focus();
    loadPeople(false).catch(function () {}).then(function () {
      renderPeoplePanel();
      if (!$('people-panel').classList.contains('hidden')) tryFocus(document.getElementById('person-first'));
    });
  }

  // ------------------------------------------------------- closed rooms
  function renderClosedButton() {
    $('closed-label').textContent = 'Closed (' + state.closed + ')';
    $('closed-rooms').classList.toggle('hidden', state.closed === 0);
    $('empty-title').textContent = state.closed > 0 ? 'No open rooms.' : 'No rooms yet.';
  }

  function closedCard(c) {
    const card = el('div', 'closed-card');
    const head = el('div', 'closed-head');
    head.append(icon('hash'), el('span', 'closed-name', String(c.display).replace(/^#/, '')));
    card.append(head);
    const facts = el('div', 'fine');
    facts.append('closed' + (c.closed_at ? ' ' + stamp(c.closed_at) : '') + (c.closed_by ? ' by ' + c.closed_by : '') +
      ' · ' + plural(c.messages, 'message', 'messages') + ' · ', el('code', null, c.name));
    card.append(facts);
    const out = el('div', 'fine closed-result');
    const btns = el('div', 'dialog-buttons');
    const b = btn('btn btn-primary', 'Reopen');
    b.disabled = !c.reopenable;
    b.title = c.reopenable
      ? 'bring ' + c.display + ' back under its name; agents join() it again'
      : c.display + ' is taken by an open room: close or delete that one first';
    b.addEventListener('click', function () { reopenRoom(c, b, out); });
    btns.append(b, el('span', 'fine', c.reopenable ? 'Agents join() it again.' : 'The name is taken by an open room.'));
    card.append(btns);
    const del = el('div', 'fine');
    del.className = 'fine closed-delete';
    del.append('Delete for good, from your own terminal:', el('code', 'cmd-block', "switchboard rooms delete '" + c.name + "'"));
    card.append(del, out);
    return card;
  }

  function renderClosedPanel() {
    const body = $('closed-body');
    body.replaceChildren();
    if (!state.closedRooms.length) body.append(el('p', null, 'No closed rooms.'));
    for (const c of state.closedRooms) body.append(closedCard(c));
  }

  async function loadClosed() {
    const data = await api('GET', '/api/closed-rooms');
    state.closedRooms = data.rooms || [];
    renderClosedPanel();
  }

  function openClosed() {
    openSheet('closed-panel');
    renderClosedPanel();
    loadClosed().catch(function (e) {
      $('closed-body').replaceChildren(el('p', 'card-error', String(e.message || e)));
    });
    $('closed-close').focus();
  }

  async function reopenRoom(c, b, out) {
    b.disabled = true;
    out.classList.remove('bad');
    out.textContent = 'reopening ' + c.display + '…';
    try {
      const res = await api('POST', '/api/closed-rooms/' + encodeURIComponent(String(c.id)) + '/reopen', {});
      await loadRooms();
      selectRoom(res.room.name);
      $('closed-panel').classList.add('hidden');
    } catch (e) {
      b.disabled = !c.reopenable;
      out.textContent = String(e.message || e);
      out.classList.add('bad');
    }
  }

  // -------------------------------------------------------------- input
  const CATCHUP_HINT = 'Commands run only at the start of a message, and agents can’t run them. ' +
    'To catch an agent up, send: /catchup <agent> on <member> (or on "<topic>"; /help lists every form).';
  const REVIEW_HINT = 'Commands run only at the start of a message, and agents can’t run them. ' +
    'To start a review board, send: /review <url of the pull request or merge request> [note].';

  // opts.confirmed: the Inspector already asked about a /remove
  async function send(text, opts) {
    // the room it was sent in: a file ahead of it in the queue can take long enough to look at another room
    const r = opts && opts.room || activeRoom();
    if (!r || state.rooms.get(r.name) !== r) {
      $('create-build').focus();
      return false;
    }
    if (r.name === state.active) {
      if (state.around) exitAround(false);  // what is posted belongs to the live log
      if (state.filter) leaveFilter(false);  // so does the room under a filter (#914)
    }
    // /close removes every agent and the room row: ask first (false gives the text back)
    if (text.split(/\s+/)[0].toLowerCase() === '/close' &&
        !await confirmDialog('Close ' + r.name + '?',
          plural(r.members.length, 'agent', 'agents') + ' leave it and its tab goes away. You can reopen it from Closed.',
          'Close room', true)) return false;
    // /remove takes an agent out of the room, or out of every room when it is not connected: ask first too
    const words = text.split(/\s+/);
    if (words[0].toLowerCase() === '/remove' && words[1] && !(opts && opts.confirmed)) {
      const target = words[1].replace(/^@/, '').toLowerCase();
      const tm = r.members.find(function (m) { return m.name.toLowerCase() === target; });
      if (!await confirmRemove(words[1], r.name, tm)) return false;
    }
    const path = '/api/rooms/' + encodeURIComponent(r.slug);
    try {
      if (text.startsWith('//')) {
        noteRedacted(await postSay(path, { text: text.slice(1) }, opts));
      } else if (text.startsWith('/')) {
        const verb = text.split(/\s+/)[0];
        const res = await api('POST', path + '/command', { text: text });
        // a done /close prunes this room, and the new view would wipe the reply: prune first
        if (res.ok && (verb.toLowerCase() === '/close' || verb.toLowerCase() === '/rename'))
          await loadRooms().catch(function () {});
        renderLocal(verb, !res.ok, res.text);
        // a person's /review opened the room's board (#248): show it, in this page only
        if (res.ok && verb.toLowerCase() === '/review' && r.name === state.active) {
          state.pastBoards = null;
          state.boardOpen = true;
          r.boardWanted = true;  // kept open until the room's board arrives, whatever renders first
          r.boardUrl = text.split(/\s+/)[1];  // the board it opened, or brought back, is the one on show
          loadBoard(r);
        }
      } else {
        const body = { text: text };
        if (opts && opts.reply_to !== undefined) body.reply_to = opts.reply_to;
        noteRedacted(await postSay(path, body, opts));
        // "/catchup" or "/review" inside a sentence is only text to the agents: say how to run it
        const inline = /(^|\s)\/(catchup|review)\b/i.exec(text);
        if (inline && inline[2].toLowerCase() === 'review') renderLocal('/review', false, REVIEW_HINT);
        else if (inline) renderLocal('/catchup', false, CATCHUP_HINT);
      }
      return true;
    } catch (e) {
      renderLocal(String(e.message || e), true);
      return false;
    }
  }

  // #819: the broker cut an obvious secret out of what was just posted; say so under it (the kinds, never the value)
  function noteRedacted(res) {
    if (res && Array.isArray(res.redacted) && res.redacted.length && typeof res.note === 'string')
      renderLocal('Posted, with a secret removed', false, res.note);
  }

  // queue a send behind the ones in flight; resolves to whether it went out
  function submitText(text, opts) {
    const p = state.sendQueue.then(function () { return send(text, opts); });
    state.sendQueue = p.then(function () {}, function () {});
    return p;
  }

  async function createRoom(name, isPrivate) {
    try {
      const res = await api('POST', '/api/rooms', isPrivate ? { name: name, private: true } : { name: name });
      await loadRooms();
      selectRoom(res.room.name);
      $('input').focus();
    } catch (e) {
      if (state.rooms.size) renderLocal(String(e.message || e), true);
      else await openDialog({ kind: 'notice', title: 'Room not created',
        body: String(e.message || e), action: 'Close' });
    }
  }

  async function openRoomRename() {
    const r = activeRoom();
    if (!r) return;
    const answer = await openDialog({ kind: 'rename', title: 'Rename ' + r.name,
      initial: r.name, action: 'Rename' });
    if (!answer) return;
    try {
      await api('PUT', '/api/rooms/' + encodeURIComponent(r.slug) + '/name', { name: answer });
      await loadRooms();
    } catch (e) {
      await openDialog({ kind: 'notice', title: 'Room not renamed',
        body: String(e.message || e), action: 'Close' });
    }
  }

  // ------------------------------------------------------------ review board (#80, DESIGN.md §37.5)
  // The agents move items through their `review` tool; a person answers the questions, rules on
  // a contested finding, drops anything and closes the board. Every string here is the agents'
  // text, so it goes in through textContent, or md.js for an item's detail (the one link path).
  // Three lanes in one row, read as the life of a finding (#250): the agents' work, what only a
  // person can decide, and what's done. Dropped items are settled too: muted, with their reason.
  const BOARD_LANES = [
    // a contested finding is its raiser's to drop or insist on (#424): it is here until insisted on
    // (or its raiser has left), when the broker's needs_person puts it in Needs you
    { key: 'working', title: 'Agents working', empty: 'Nothing in progress',
      test: function (i) { return !i.needs_person && (i.state === 'raised' || i.state === 'conceded' ||
        i.state === 'contested' || (i.state === 'fixed' && !i.confirmed_by)); } },
    { key: 'you', title: 'Needs you', empty: 'Nothing needs you', test: function (i) { return i.needs_person; } },
    { key: 'settled', title: 'Settled', empty: 'Nothing settled yet',
      test: function (i) { return (i.state === 'fixed' && !!i.confirmed_by) || i.state === 'answered' || i.state === 'dropped'; } },
  ];
  const BOARD_STATE = {
    raised: 'Raised', contested: 'Contested', conceded: 'Being fixed', fixed: 'Fixed', dropped: 'Dropped',
    open: 'Waiting for you', answered: 'Answered',
  };
  // a dropped finding deferred to a follow-up ticket (#371) reads as that, not as withdrawn
  function boardStateWord(i) { return i.deferred_to ? 'Deferred' : BOARD_STATE[i.state] || i.state; }
  function boardStateClass(i) { return 'board-state s-' + (i.deferred_to ? 'deferred' : i.state); }

  async function loadBoard(r) {
    if (!r) return;
    // Only the latest read may apply; a newer read or live frame makes this response stale.
    const generation = r.boardGeneration = (r.boardGeneration || 0) + 1;
    try {
      const res = await api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/review');
      if (r.boardGeneration !== generation) return;
      setBoards(r, res.boards);
    } catch (e) {
      if (r.boardGeneration !== generation) return;
      setBoards(r, r.boards);
    }
    if (r.name === state.active) renderBoard();
  }

  // A room's open review boards (§37.14), as the broker sends them: all of them, every time. The
  // page shows one, r.board: the one chosen (r.boardUrl, from a tab or /review), else the first. A
  // board that has closed falls back to the first, and a card chosen on another board is let go.
  function setBoards(r, boards) {
    const before = r.board ? r.board.url : null;
    r.boards = Array.isArray(boards) ? boards.filter(function (x) {
      return x && typeof x === 'object' && typeof x.url === 'string' && Array.isArray(x.items);
    }) : [];
    r.board = r.boards.find(function (x) { return x.url === r.boardUrl; }) || r.boards[0] || null;
    r.boardUrl = r.board ? r.board.url : null;
    if (r.board) r.boardWanted = false;
    if (r.name === state.active && !state.pastBoards && r.boardUrl !== before) state.boardSel = null;
  }

  function selectBoard(r, url) {
    r.boardUrl = url;
    setBoards(r, r.boards);
    boardDetailCache = null;
    renderBoard();
  }

  // The tab's name for a board: the repository's last segment and the number for a pull or merge
  // request, else the URL without its scheme, cut. The whole URL is its title.
  function boardTabLabel(x) {
    const f = x.forge;
    if (f && FORGE_NAME[f.kind]) return String(f.repo).split('/').pop() + ' ' + (f.kind === 'gitlab' ? '!' : '#') + f.number;
    const bare = String(x.url).replace(/^https?:\/\//, '');
    return bare.length > 28 ? bare.slice(0, 27) + '…' : bare;
  }

  // The room's open boards as tabs, when there are two or more: the page shows one at a time, with
  // its own lanes and Hand off. A tab names the pull request and counts what needs a person on it.
  // Arrow keys, Home and End move between tabs, as in any tab list; the selected tab is the only
  // one in the Tab order.
  let boardTabEls = {};       // board id -> its tab in the header now on the page
  let boardTabFocus = null;   // the tab that should hold keyboard focus after the next draw
  function boardTabs(r) {
    boardTabEls = {};
    const bar = el('div', 'board-tabs');
    bar.setAttribute('role', 'tablist');
    bar.setAttribute('aria-label', 'Review boards in this room');
    r.boards.forEach(function (x, n) {
      const on = x === r.board;
      const need = (x.counts && x.counts.needs_person) || 0;
      const tab = btn('board-tab' + (on ? ' selected' : ''));
      tab.dataset.board = String(x.id);
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-selected', String(on));
      tab.setAttribute('aria-label', boardTabLabel(x) + (need ? ', ' + need + ' need' + (need === 1 ? 's' : '') + ' you' : ''));
      tab.tabIndex = on ? 0 : -1;
      tab.title = x.url;
      if (x.forge && FORGE_NAME[x.forge.kind]) tab.append(mark(x.forge.kind));
      tab.append(el('span', 'board-tab-label', boardTabLabel(x)));
      if (need) tab.append(el('span', 'board-tab-need', String(need)));
      tab.addEventListener('click', function () {
        boardTabFocus = String(x.id);
        selectBoard(r, x.url);
      });
      tab.addEventListener('keydown', function (ev) {
        const to = ev.key === 'ArrowRight' ? (n + 1) % r.boards.length
          : ev.key === 'ArrowLeft' ? (n + r.boards.length - 1) % r.boards.length
            : ev.key === 'Home' ? 0 : ev.key === 'End' ? r.boards.length - 1 : -1;
        if (to < 0) return;
        ev.preventDefault();
        boardTabFocus = String(r.boards[to].id);
        selectBoard(r, r.boards[to].url);
      });
      boardTabEls[x.id] = tab;
      bar.append(tab);
    });
    return bar;
  }

  function boardWhere(i) {
    return i.file ? i.file + (i.lines ? ':' + i.lines : '') : '';
  }

  // Whose move a card waits on (#407): the owner of a finding being fixed, or the raiser of a fix
  // awaiting confirmation, or of a contested finding (#424). A raised finding is the other agents'
  // (any of them) and a question or an insisted one is yours, so those get no dot.
  function boardNext(i) {
    if (i.kind === 'question' || i.needs_person) return null;
    if (i.state === 'conceded') return i.owner || null;
    if (i.state === 'fixed' && !i.confirmed_by) return i.raised_by || null;
    if (i.state === 'contested') return i.raised_by || null;
    return null;
  }

  // That agent's live status on its card: the Members dot, pulsing and saying "working" while it
  // is busy. switchboard knows an agent is busy, not what it is busy with, and says so.
  function boardPulse(who, m) {
    const key = m ? statusKey(m) : 'offline';
    const busy = key === 'busy';
    // its person has a permission prompt open (#472): the agent isn't working, and it won't answer
    // until they act, which is worth knowing before waiting on it
    const asking = key === 'waiting-approval';
    const word = !m ? who + ' has left the room'
      : busy ? who + ' is working (on this or something else)'
      : asking ? who + ' is waiting for approval: its person has a permission prompt open'
      : who + ' is ' + statusWord(m).toLowerCase();
    const s = el('span', 'board-pulse s-' + key + (busy ? ' working' : ''));
    s.dataset.member = who;
    s.title = word;
    s.setAttribute('role', 'img');
    s.setAttribute('aria-label', word);
    if (busy) s.append(el('span', 'board-pulse-word', 'working'));
    if (asking) s.append(el('span', 'board-pulse-word', 'waiting for approval'));
    return s;
  }

  function boardWho(i) {
    if (i.kind === 'question') return i.state === 'answered' ? 'answered by ' + i.answered_by : 'asked by ' + i.raised_by;
    if (i.state === 'fixed') return i.confirmed_by ? 'confirmed by ' + i.confirmed_by : 'owner ' + i.owner + ' · awaiting confirmation';
    if (i.state === 'conceded') return 'owner ' + i.owner;
    if (i.state === 'contested') {
      // both sides have made their case once only when the raiser insisted (#424)
      if (i.insisted) return 'raised by ' + i.raised_by + ' · insisted: yours to decide';
      if (!i.needs_person) return 'raised by ' + i.raised_by + ' · waiting for ' + i.raised_by + ' to drop it or insist';
      return 'raised by ' + i.raised_by + ' · ' + i.raised_by + ' is not here: yours to decide';
    }
    return 'raised by ' + i.raised_by;
  }

  async function loadPastBoards(view, focus) {
    if (focus) view.focus = focus;
    const generation = ++view.generation;
    const path = '/api/rooms/' + encodeURIComponent(view.room.slug) + '/review/past';
    try {
      const res = await api('GET', path + (view.url ? '?url=' + encodeURIComponent(view.url) : ''));
      if (state.pastBoards !== view || generation !== view.generation) return;
      view.error = '';
      view.board = res.board || null;
      view.boards = res.boards || view.boards;
    } catch (e) {
      if (state.pastBoards !== view || generation !== view.generation) return;
      view.error = view.url ? 'Could not load this past board.' : 'Could not load past boards.';
      view.board = null;
      view.boards = null;
    }
    renderBoard();
    const after = view.focus;
    view.focus = null;
    if (after) after();
  }

  function pastBoardList(box, view) {
    boardParts = null;
    boardDetailCache = null;
    const focused = document.activeElement;
    const focusedId = focused && focused.dataset && focused.dataset.pastBoard;
    const head = el('div', 'board-head');
    head.append(el('h2', 'past-boards-title', 'Past boards'));
    if (view.url) head.append(pastBoardsBack(view));
    const list = el('ul', 'past-boards-list');
    list.setAttribute('aria-label', 'Past boards');
    let restore = null;
    for (const b of view.url ? [] : view.boards || []) {
      const row = el('li', 'past-board-row');
      const f = b.forge;
      const label = f && FORGE_NAME[f.kind] ? f.repo + ' ' + (f.kind === 'gitlab' ? '!' : '#') + f.number : b.url;
      const open = btn('btn past-board-link', label);
      open.dataset.pastBoard = String(b.id);
      open.title = b.url;
      open.addEventListener('click', function () {
        view.url = b.url;
        view.selected = String(b.id);
        loadPastBoards(view, function () { tryFocus($('past-boards-back')); });
      });
      if (focusedId === String(b.id)) restore = open;
      const merged = b.outcome === 'merged';
      const outcome = el('span', 'chip' + (merged ? ' chip-ok' : ''),
        merged ? 'Merged' : b.outcome === 'closed' ? 'Closed' : 'Unknown');
      const dates = el('dl', 'past-board-dates');
      for (const [label, ts] of [['Opened', b.opened_at], ['Settled', b.settled_at], ['Closed', b.closed_at]]) {
        const value = el('dd');
        if (typeof ts !== 'number') value.textContent = '—';
        else {
          const day = new Date(ts * 1000);
          const time = el('time', null, day.toLocaleString());
          time.dateTime = day.toISOString();
          value.append(time);
        }
        dates.append(el('dt', null, label), value);
      }
      row.append(open, outcome, dates);
      list.append(row);
    }
    const message = view.error || (view.boards ? 'No past boards in this room.' : 'Loading past boards…');
    box.replaceChildren(head, list.childNodes.length ? list : el('p', 'board-empty', message));
    if (restore) tryFocus(restore);
    else if (focused && focused.id === 'past-boards-back') tryFocus($('past-boards-back'));
  }

  function pastBoardsBack(view) {
    const back = btn('btn', 'Back to past boards');
    back.id = 'past-boards-back';
    back.addEventListener('click', function () {
      view.url = null;
      view.board = null;
      state.boardSel = null;
      loadPastBoards(view, function () {
        const row = Array.from(document.querySelectorAll('.past-board-link')).find(function (button) {
          return button.dataset.pastBoard === view.selected;
        });
        tryFocus(row) || tryFocus($('past-boards-toggle')) || tryFocus($('room-more'));
      });
    });
    return back;
  }

  function renderBoard() {
    // Hand off is in the header (#425); its button, or the line that replaced it, keeps the focus
    const handoffFocus = document.activeElement && (document.activeElement.id === 'board-handoff'
      || document.activeElement.id === 'board-handoff-status') ? document.activeElement.id : null;
    const dividerFocused = document.activeElement && document.activeElement.id === 'board-divider';
    // Close board is rebuilt with the rest of the header (#430): a keyboard user who tabbed to it
    // would otherwise be dropped to the top of the page by the next members or review frame
    const closeFocused = !!document.activeElement && document.activeElement.id === 'board-close';
    const focusedBack = !!document.activeElement && document.activeElement.id === 'past-boards-back';
    // the header's link to the pull request is rebuilt with it too: Shift+Tab from Close board lands here
    // (#1059), and a frame that arrived after it must not drop the keyboard user to the top of the page
    const urlFocused = !!document.activeElement && !!document.activeElement.classList
      && document.activeElement.classList.contains('board-url') && !!document.activeElement.closest('#board');
    // a card with keyboard focus keeps it through the rebuild: a members frame rebuilds the board on
    // every busy/idle change (#407), and a keyboard or screen-reader user would lose their place
    const focusedCard = document.activeElement && document.activeElement.closest
      ? document.activeElement.closest('#board .board-card') : null;
    const focusedItem = focusedCard ? focusedCard.dataset.item : null;
    // so does a board tab (§37.14)
    const focusedTab = document.activeElement && document.activeElement.closest
      ? document.activeElement.closest('#board .board-tab') : null;
    const focusedBoard = focusedTab ? focusedTab.dataset.board : null;
    const room = activeRoom();
    const past = state.pastBoards;
    const r = past ? Object.assign({}, room, { board: past.board }) : room;
    const b = r ? r.board : null;
    const toggle = $('board-toggle');
    toggle.classList.toggle('hidden', !(room && room.board));
    const pastToggle = $('past-boards-toggle');
    pastToggle.classList.toggle('hidden', !room);
    pastToggle.setAttribute('aria-pressed', String(!!past));
    if (!room || (!room.board && !room.boardWanted)) state.boardOpen = false;
    const open = !!(b && (state.boardOpen || past));
    // keyboard focus inside the open card (a drawn diagram's button, the drop reason) survives the
    // rebuild below along with the card itself (boardDetailFor)
    const detailFocus = open && boardDetailCache && document.activeElement && boardDetailCache.el.contains
      && boardDetailCache.el.contains(document.activeElement) ? document.activeElement : null;
    // a rebuilt card gets a new node: the caret is read now, before the old one goes
    const detailSel = detailFocus && typeof detailFocus.selectionStart === 'number'
      ? [detailFocus.selectionStart, detailFocus.selectionEnd] : [0, 0];
    toggle.setAttribute('aria-pressed', String(open && !past));
    toggle.title = open && !past ? 'Back to the conversation' : "Show this room's review board";
    $('main').classList.toggle('board-open', open || !!past);
    const box = $('board');
    box.classList.toggle('hidden', !open && !past);
    if (past && !b) {
      box.classList.remove('has-tabs');
      pastBoardList(box, past);
      return;
    }
    if (!open) {
      boardParts = null;
      boardDetailCache = null;
      if (r) r.handoffWas = null;  // reopening the board is not a board that just settled
      box.replaceChildren();
      return;
    }
    const head = el('div', 'board-head');
    const title = el('div', 'board-title');
    const name = el('h2', null, 'Review');
    const link = window.SBMarkdown && window.SBMarkdown.externalLink
      ? window.SBMarkdown.externalLink(b.url, b.url, location.hostname) : el('span', null, b.url);
    link.classList.add('board-url');
    // a GitHub pull request or a GitLab merge request (the broker reads it from the URL's shape,
    // #247): the forge's mark, the repository and the number, in the same checked link
    const f = b.forge;
    if (f && FORGE_NAME[f.kind] && String(link.tagName || '').toUpperCase() === 'A') {
      const ref = (f.kind === 'gitlab' ? '!' : '#') + f.number;
      link.classList.add('board-pr', 'forge-' + f.kind);
      link.setAttribute('aria-label', FORGE_NAME[f.kind] + (f.kind === 'gitlab' ? ' merge request ' : ' pull request ')
        + f.repo + ' ' + ref);
      link.replaceChildren(mark(f.kind), el('span', 'board-pr-repo', f.repo), el('span', 'board-pr-num', ref));
    }
    title.append(name, link);
    // the newest commit an open, a fix or a report named (#906). ``head`` stays the one the
    // board was opened or moved to: the outdated mark and a GitLab line link keep using it.
    // A note is one of two fixed strings; anything else is dropped.
    const shown = typeof b.head_sha === 'string' && b.head_sha ? b.head_sha : (b.head || '');
    const note = b.head_note === 'last fix' || b.head_note === 'reported' || b.head_note === 'merged'
      ? b.head_note : '';
    if (shown) {
      // one phrase, so the note stays with the commit instead of wrapping under the title
      const commit = el('span', 'board-head-commit');
      const sha = el('code', 'board-head-sha', shown.slice(0, 7));
      sha.title = note ? shown + ' (' + note + ')' : shown;
      commit.append(sha);
      if (note) commit.append(el('span', 'board-head-note', '(' + note + ')'));
      title.append(commit);
    }
    // what an agent last read off the pull request (#291): its claim, named as its, never checked
    if (b.report) {
      const rep = el('span', 'board-report' + (b.pr_ci === 'blocked' ? ' conflict' : ''), b.report);
      rep.id = 'board-report';
      rep.title = b.reported_by + ' read this off the pull request with its own tools; switchboard fetches nothing';
      title.append(rep);
    }
    const c = b.counts || {};
    // a board a person just started with /review (#248) has nothing on it: not settled, waiting
    const empty = !b.items.length;
    const status = el('span', 'chip' + (empty ? '' : b.settled ? ' chip-ok' : c.needs_person ? ' chip-danger' : ''),
      b.posted_by ? 'Handed off to ' + b.posted_by
        : empty ? 'No findings yet'
          : b.settled ? 'Settled' : c.needs_person ? c.needs_person + ' need' + (c.needs_person === 1 ? 's' : '') + ' you'
            : c.open + ' open');
    status.id = 'board-status';
    const close = btn('btn', 'Close board');
    close.id = 'board-close';
    close.addEventListener('click', async function () {
      const ok = await confirmDialog('Close this review board?',
        'The board for ' + b.url + ' is kept with its findings and history. An agent, or /review, opens it again.',
        'Close board');
      if (ok) boardMove({ action: 'close', url: b.url });
    });
    // two or more open boards: tabs, on the header's first row (§37.14)
    const tabbed = !past && (r.boards || []).length > 1;
    if (tabbed) head.append(boardTabs(r));
    if (past) {
      head.append(pastBoardsBack(past), title, el('span', 'chip', 'Read-only'),
        el('span', 'chip' + (b.pr_state === 'merged' ? ' chip-ok' : ''),
          b.pr_state === 'merged' ? 'Merged' : b.pr_state === 'closed' ? 'Closed' : 'Unknown'));
    } else {
      head.append(title, status, boardHandoff(r, b), close);
    }
    box.classList.toggle('has-tabs', tabbed);

    const lanes = el('div', 'board-lanes');
    for (const lane of BOARD_LANES) {
      const items = b.items.filter(lane.test);
      // the dropped ones last in Settled: finished, and never posted
      if (lane.key === 'settled') {
        items.sort(function (x, y) { return (x.state === 'dropped') - (y.state === 'dropped'); });
      }
      const col = el('section', 'board-lane lane-' + lane.key + (items.length ? '' : ' lane-clear'));
      col.setAttribute('aria-label', lane.title);
      const h = el('h3', 'board-lane-title', lane.title);
      h.append(el('span', 'board-count', String(items.length)));
      col.append(h);
      for (const i of items) {
        const card = btn('board-card' + (state.boardSel === i.label ? ' selected' : ''));
        card.dataset.item = i.label;
        card.setAttribute('aria-pressed', String(state.boardSel === i.label));
        const top = el('span', 'board-card-top');
        top.append(el('span', 'board-label', i.label), el('span', boardStateClass(i), boardStateWord(i)));
        const next = !past && boardNext(i);
        if (next) top.append(boardPulse(next, (r.members || []).find(function (m) { return m.name === next; })));
        // a settled fix reads as done (#427): the check sits in the corner, only once someone has
        // confirmed it. icon() hides it from a screen reader; the card says "Fixed" and "confirmed by".
        if (i.state === 'fixed' && i.confirmed_by) {
          const check = icon('check');
          check.classList.add('board-confirmed');
          top.append(check);
        }
        card.append(top, el('span', 'board-card-title', i.title));
        const meta = i.deferred_to ? 'Deferred to ' + i.deferred_to
          : i.state === 'dropped' && i.reason ? i.reason : [boardWhere(i), boardWho(i)].filter(Boolean).join(' · ');
        card.append(el('span', 'board-card-meta', meta));
        if (i.outdated_head) card.append(outdatedMark('span', i));
        if (i.state === 'dropped') card.classList.add(i.deferred_to ? 'deferred' : 'dropped');
        card.addEventListener('click', function () {
          state.boardSel = state.boardSel === i.label ? null : i.label;
          renderBoard();
          const again = document.querySelector('#board .board-card[data-item="' + i.label + '"]');
          if (again) again.focus();
        });
        col.append(card);
      }
      if (!items.length) col.append(el('p', 'board-empty', lane.empty));
      lanes.append(col);
    }
    const body = el('div', 'board-body');
    body.append(lanes);
    const sel = state.boardSel ? b.items.find(function (i) { return i.label === state.boardSel; }) : null;
    boardParts = null;
    if (sel) {
      // the card beside the lanes, with the divider that trades width between them (#343)
      const divider = boardDivider();
      const detail = boardDetailFor(r, sel);
      body.classList.add('has-detail');
      body.append(divider, detail);
      boardParts = { body: body, divider: divider, detail: detail, rung: null };
      applyBoardDetailW();
    } else {
      state.boardSel = null;
      boardDetailCache = null;
    }
    // the line under the header (#985): ready at the newest commit, or what is missing. The broker sends
    // it only for a room with a coordinator, and only for an open board. Information only; text, never HTML.
    const under = [];
    if (b.ready && !past) {
      const line = el('div', 'board-ready' + (b.ready_ok ? ' ok' : ''), b.ready);
      line.id = 'board-ready';
      under.push(line);
    }
    if (Array.isArray(b.verdicts) && b.verdicts.length) {
      const said = b.verdicts.map(function (v) { return v.by + ' at ' + String(v.head).slice(0, 7); });
      const vd = el('div', 'board-verdicts', 'Verdicts: ' + said.join(', '));
      vd.id = 'board-verdicts';
      vd.title = 'Each reviewer\u2019s latest verdict: it reviewed that commit and has nothing more to raise';
      under.push(vd);
    }
    box.replaceChildren(head, ...under, body);
    syncBoardDivider();
    if (handoffFocus) {
      // a button that is now disabled or gone can't take it: the line beside it does
      const handoff = $('board-handoff');
      const again = handoffFocus === 'board-handoff' && handoff && !handoff.disabled ? handoff
        : $('board-handoff-status');
      if (again) again.focus();
    }
    // every board event redraws the board: the divider and Close board keep the focus they had
    if (dividerFocused && boardParts) boardParts.divider.focus();
    if (past && focusedBack) tryFocus($('past-boards-back'));
    if (closeFocused) {
      const again = $('board-close');
      if (again) again.focus();
    }
    if (urlFocused) {
      const again = box.querySelector('.board-head a.board-url');
      if (again) again.focus();
    }
    if (focusedItem) {
      const again = box.querySelector('.board-card[data-item="' + focusedItem + '"]');
      if (again) again.focus();
    }
    // a tab keeps keyboard focus through a redraw (§37.14); a switch by keyboard moves it to the new one
    const wantTab = boardTabFocus || focusedBoard;
    boardTabFocus = null;
    if (wantTab && boardTabEls[wantTab]) boardTabEls[wantTab].focus();
    if (detailFocus && detailFocus.isConnected && document.activeElement !== detailFocus) {
      detailFocus.focus({ preventScroll: true });
    } else if (detailFocus && !detailFocus.isConnected && detailFocus.id && boardDetailCache) {
      // the card was built again for the same item: the field they were typing in is a new node
      const again = boardDetailCache.el.querySelector('#' + detailFocus.id);
      if (again) {
        again.focus({ preventScroll: true });
        try { again.setSelectionRange(detailSel[0], detailSel[1]); } catch (e) { /* not a text field */ }
      }
    }
  }

  // The open card's page is built again only when something it shows changed. Every members frame
  // (a busy or idle flip) rebuilds the board (#407), and a card rebuilt each time would put a
  // drawn diagram back to its code, and lose the reason a person was typing (#423). The key is
  // what the card reads: its item (the consensus included), the room's agent names (the owner
  // picker) and the board's forge; a status change alone leaves it as it was.
  //
  // A rebuild for the same item keeps what the person had typed and not yet sent. An agent
  // going offline or coming back makes the hub publish the room's boards again (§37.13) and
  // changes the item's needs_person, so the key changes while a person is mid-edit. The new
  // card used to start with its edit form shut and the item's old values: the title they typed
  // was gone, and the Save they were about to press was a detached node (board-card-draft). So
  // every field the person changed carries over, the edit form stays open, and focus and the
  // caret stay in the field; a field they did not touch shows the new item's value.
  let boardDetailSeq = 0;       // the last id given to an opening of a card
  let boardDetailCache = null;  // { key, el, item, url, board, id } of the card on show, or null
  const BOARD_DRAFT_FIELDS = [  // id -> what the old card showed in it, when untouched
    ['board-edit-title', function (i) { return i.title || ''; }],
    ['board-edit-detail', function (i) { return i.detail || ''; }],
    ['board-edit-file', function (i) { return i.file || ''; }],
    ['board-edit-lines', function (i) { return i.lines || ''; }],
    ['board-ticket', function () { return ''; }],
    ['board-reason', function () { return ''; }],
  ];
  const BOARD_OWNER_IDS = ['board-owner', 'board-reassign-owner'];

  function boardDraftOf(old) {
    const draft = { fields: {}, owners: {}, edit: false };
    for (const f of BOARD_DRAFT_FIELDS) {
      const node = old.el.querySelector('#' + f[0]);
      if (node && node.value !== f[1](old.item)) draft.fields[f[0]] = node.value;
    }
    for (const id of BOARD_OWNER_IDS) {
      const node = old.el.querySelector('#' + id);
      if (node && node.options.length && node.value !== node.options[0].value) draft.owners[id] = node.value;
    }
    const form = old.el.querySelector('.board-edit');
    draft.edit = !!form && !form.hidden;
    return draft;
  }

  function boardDraftApply(card, draft) {
    for (const id of Object.keys(draft.fields)) {
      const node = card.querySelector('#' + id);
      if (node) node.value = draft.fields[id];
    }
    for (const id of Object.keys(draft.owners)) {
      const node = card.querySelector('#' + id);
      if (node && Array.prototype.some.call(node.options, function (o) { return o.value === draft.owners[id]; })) {
        node.value = draft.owners[id];
      }
    }
    const form = card.querySelector('.board-edit');
    if (form && draft.edit) form.hidden = false;
  }

  function boardDetailFor(r, i) {
    const key = JSON.stringify([i, (r.members || []).map(function (m) { return m.name; }), r.board.url,
      r.board.forge, r.board.closed_at]);
    if (boardDetailCache && boardDetailCache.key === key) return boardDetailCache.el;
    const old = boardDetailCache;
    const card = boardDetail(r, i);
    // one id per opening of a card: kept when the same card is rebuilt, new when another is opened
    // F5: a reset gives the URL a new board, so the URL and the label can match a card of the old one.
    // A page that missed the reset's empty snapshot would carry that card's draft into an unrelated
    // finding: the board's id is part of what makes a card the same card.
    const same = !!(old && old.item.label === i.label && old.url === r.board.url && old.board === r.board.id);
    if (same) boardDraftApply(card, boardDraftOf(old));
    const id = same ? old.id : ++boardDetailSeq;
    boardDetailCache = { key: key, el: card, item: i, url: r.board.url, board: r.board.id, id: id };
    return card;
  }

  // The open card's width (#343). It was a fixed 340 px, cramped on a wide window. The card now
  // takes a share of the board, and the divider between it and the lanes is dragged, or moved
  // with the arrow keys, to trade width between the two. This page never writes a style (the
  // CSP, and the static test that keeps it honest), so the width is one of a ladder of classes
  // on the board's body, dw-0 (340 px) to dw-60 in steps of 24 px, or dw-max for all the lanes
  // can spare; style.css has the ladder and the same numbers. It is kept in state, so a redraw
  // and the next card open at it, and it lasts while the page is open.
  const BOARD_DETAIL_MIN = 340;  // the card's old fixed width, and dw-0
  const BOARD_LANES_MIN = 420;   // three lanes, each wide enough for a title to read a word at a time
  const BOARD_DIVIDER = 18;      // the divider's track and the gap on each side of it
  const BOARD_STEP = 24;         // one rung of the ladder, and one press of an arrow key
  const BOARD_STEPS = 60;        // the top rung, 1780 px
  let boardParts = null;         // { body, divider, detail, rung } while a card is open

  // What the card's width may be now, or null when there is nothing to resize: no card is
  // open, or the board is too narrow and the card sits under the lanes.
  function boardDetailRange() {
    const parts = boardParts;
    if (!parts || typeof parts.body.getBoundingClientRect !== 'function') return null;
    const whole = parts.body.getBoundingClientRect();
    const max = Math.floor(whole.width) - BOARD_DIVIDER - BOARD_LANES_MIN;
    if (max < BOARD_DETAIL_MIN) return null;
    const card = parts.detail.getBoundingClientRect();
    return { min: BOARD_DETAIL_MIN, max: max, now: Math.round(card.width), left: card.left, right: whole.right };
  }

  function applyBoardDetailW() {
    const parts = boardParts;
    if (!parts) return;
    if (parts.rung) parts.body.classList.remove(parts.rung);
    parts.rung = state.boardDetailW === null ? null : 'dw-' + state.boardDetailW;
    if (parts.rung) parts.body.classList.add(parts.rung);
  }

  // px goes to the nearest rung within the range; null goes back to the card's share of the board
  function setBoardDetailW(px) {
    const range = boardDetailRange();
    if (!range) return;
    if (px === null) state.boardDetailW = null;
    else if (px >= range.max) state.boardDetailW = 'max';
    else {
      const rung = Math.round((Math.max(range.min, px) - BOARD_DETAIL_MIN) / BOARD_STEP);
      state.boardDetailW = Math.min(BOARD_STEPS, rung);
    }
    applyBoardDetailW();
    syncBoardDivider();
  }

  // a separator that takes focus says where it is and how far it can go
  function syncBoardDivider() {
    const range = boardDetailRange();
    if (!range) return;
    const d = boardParts.divider;
    d.setAttribute('aria-valuemin', String(range.min));
    d.setAttribute('aria-valuemax', String(range.max));
    d.setAttribute('aria-valuenow', String(range.now));
    d.setAttribute('aria-valuetext', 'The open card is ' + range.now + ' pixels wide');
  }

  function boardDivider() {
    const d = el('div', 'board-divider');
    d.id = 'board-divider';
    d.tabIndex = 0;
    d.setAttribute('role', 'separator');
    d.setAttribute('aria-orientation', 'vertical');
    d.setAttribute('aria-label', 'Resize the open card');
    d.title = 'Drag to resize the open card. Double-click to reset.';
    d.addEventListener('pointerdown', function (e) {
      const from = boardDetailRange();
      if (!from || (e.button !== undefined && e.button !== 0)) return;
      e.preventDefault();  // no text selection while dragging
      d.focus();
      // The listeners are on the window, not the divider: a board event redraws the board
      // mid-drag, and the divider under the pointer is then a new element.
      const grab = from.left - e.clientX;  // the pointer stays this far from the card's edge
      const move = function (ev) {
        const range = boardDetailRange();
        if (range) setBoardDetailW(range.right - ev.clientX - grab);
      };
      const stop = function () {
        window.removeEventListener('pointermove', move);
        window.removeEventListener('pointerup', stop);
        window.removeEventListener('pointercancel', stop);
        document.documentElement.classList.remove('board-resizing');
      };
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', stop);
      window.addEventListener('pointercancel', stop);
      document.documentElement.classList.add('board-resizing');
    });
    d.addEventListener('keydown', function (e) {
      const range = boardDetailRange();
      if (!range) return;
      // Left moves the divider left, which widens the card; Home and End are its limits
      const to = e.key === 'ArrowLeft' ? range.now + BOARD_STEP
        : e.key === 'ArrowRight' ? range.now - BOARD_STEP
          : e.key === 'Home' ? range.min : e.key === 'End' ? range.max : null;
      if (to === null) return;
      e.preventDefault();
      setBoardDetailW(to);
    });
    d.addEventListener('dblclick', function () { setBoardDetailW(null); });
    return d;
  }

  // What stands between this board and Hand off, in plain words (#425): a count for each kind of
  // item that is left. A person's own calls come first (a question, a contested finding), then
  // the fixes waiting to be checked, then the findings the agents are still working on.
  function boardLeft(items) {
    let questions = 0;
    let contested = 0;
    let fixes = 0;
    let working = 0;
    for (const i of items) {
      if (i.kind === 'question' && i.state === 'open') questions++;
      else if (i.state === 'contested') contested++;
      else if (i.state === 'fixed' && !i.confirmed_by) fixes++;
      else if (i.state === 'raised' || i.state === 'conceded') working++;
    }
    const left = [];
    if (questions) left.push(plural(questions, 'question', 'questions') + ' to answer');
    if (contested) left.push(plural(contested, 'finding', 'findings') + ' to decide');
    if (fixes) left.push(plural(fixes, 'fix', 'fixes') + ' to confirm');
    if (working) left.push(plural(working, 'finding', 'findings') + ' in progress');
    return left;
  }

  // "at 09:40" on the day it happened, "on Sat, Oct 17 at 09:40" after that
  function boardHandoffWhen(ts) {
    if (!ts) return '';
    const day = dayLabel(ts) === 'Today' ? '' : ' on ' + new Date(ts * 1000).toLocaleDateString(undefined,
      { weekday: 'short', month: 'short', day: 'numeric' });
    return day + ' at ' + hhmm(ts);
  }

  // The three states of Hand off (§37.6): done, ready, and blocked, with what the line beside the
  // button says. Blocked follows the rules the button always had: the board has items, all of
  // them settled, and one of the clicking person's agents is in the room to post the review.
  function boardHandoffState(b, mine) {
    if (b.posted_by) return { kind: 'done', text: 'Handed off by ' + b.posted_by + boardHandoffWhen(b.posted_at) };
    if (!b.items.length) return { kind: 'blocked', text: 'No items yet' };
    if (!b.settled) return { kind: 'blocked', text: boardLeft(b.items).join(', ') || 'Not every item is settled' };
    if (!mine.length) return { kind: 'blocked', text: 'None of your agents is in this room' };
    const settled = BOARD_LANES.find(function (lane) { return lane.key === 'settled'; }).test;
    return { kind: 'ready', text: b.items.filter(settled).length + ' of ' + b.items.length + ' settled' };
  }

  const BOARD_NUDGE_MS = 1800;  // how long the highlight lasts: the length of style.css's animation

  // Hand off, in the board's header (#425): an action on the whole board, not one of its items.
  // One agent posts the reviewed summary and each person-decided line (§37.6).
  function boardHandoff(r, b) {
    const mine = (b.agents || []).filter(function (agent) {
      return b.agent_people[agent] === state.me.person_id;
    });
    const defaultAgent = mine.includes(b.opened_by) ? b.opened_by : mine[0];
    const s = boardHandoffState(b, mine);
    // The nudge: a brief highlight when the last item settles, never for a board that opened
    // ready. A person's own move redraws the board twice (the reply and the live frame), so the
    // highlight lasts BOARD_NUDGE_MS, not one render.
    const was = r.handoffWas && r.handoffWas.id === b.id ? r.handoffWas : null;
    const ready = s.kind === 'ready';
    let until = ready && was && was.ready ? was.until : 0;
    if (ready && was && !was.ready) until = Date.now() + BOARD_NUDGE_MS;
    const nudge = ready && Date.now() < until;
    r.handoffWas = { id: b.id, ready: ready, until: until };
    const g = el('div', 'board-handoff is-' + s.kind);
    g.setAttribute('role', 'group');
    g.setAttribute('aria-label', 'Hand off review');
    const note = el('span', 'board-handoff-note', s.text);
    note.id = 'board-handoff-status';
    note.tabIndex = -1;
    if (s.kind === 'done' && b.posted_at) note.title = new Date(b.posted_at * 1000).toLocaleString();
    g.append(note);
    if (s.kind !== 'done') {
      const handoff = btn('btn-primary' + (nudge ? ' nudge' : ''), 'Hand off');
      handoff.id = 'board-handoff';
      handoff.disabled = s.kind !== 'ready';
      handoff.setAttribute('aria-describedby', 'board-handoff-status');
      handoff.addEventListener('click', async function () {
        const agent = await openDialog({ kind: 'handoff', title: 'Hand off this review',
          body: 'One agent will post this review to ' + b.url + '. The line conversations stay open.',
          action: 'Hand off', agents: mine, initial: defaultAgent, plan: b.plan });
        if (agent && await boardMove({ action: 'handoff', agent: agent, url: b.url })) {
          const status = $('board-handoff-status');
          if (status) status.focus();
        }
      });
      g.append(handoff);
    }
    return g;
  }

  // A link to the PR or MR (#250): the one checked link path (§29.4), with the forge's mark
  function forgeLink(b, url, text) {
    const f = b.forge;
    const a = window.SBMarkdown && window.SBMarkdown.externalLink
      ? window.SBMarkdown.externalLink(text, url, location.hostname) : el('span', null, text);
    if (f && FORGE_NAME[f.kind] && String(a.tagName || '').toUpperCase() === 'A') {
      a.classList.add('board-link', 'forge-' + f.kind);
      a.replaceChildren(mark(f.kind), el('span', null, text));
    }
    return a;
  }

  // What GitLab's link to a finding's lines opens (#442): "lines 40–58 at abc1234", "line 40 at
  // abc1234", or "file at abc1234" for a finding with a file and no lines.
  function boardLinesLabel(i, b) {
    const lines = String(i.lines || '');
    const what = !lines ? 'file' : lines.indexOf('-') >= 0 ? 'lines ' + lines.replace('-', '–') : 'line ' + lines;
    return what + ' at ' + String(b.head || '').slice(0, 7);
  }

  function boardRow(dl, label, value) {
    const dd = el('dd');
    dd.append(value);
    dl.append(el('dt', null, label), dd);
  }

  // A finding the board moved past (#291). The commit is cut to seven characters, as the board's
  // header shows its head: an agent may give all forty, which wrapped over three lines of a card.
  // The whole of it is in the title.
  function outdatedMark(tag, i) {
    const m = el(tag, 'board-outdated', 'Outdated at ' + i.outdated_head.slice(0, 7));
    m.title = 'The board moved to ' + i.outdated_head + ' after this was raised: check it again';
    return m;
  }

  // An item's options (#423, DESIGN.md §37.12) as the broker orders them: the recommended one first,
  // otherwise as asked. The broker's `consensus` is the one place that says who is behind which
  // option; this reads it, never works it out. A value that isn't a permutation of the options is
  // ignored, so the options always all show, in the order they were asked.
  function boardOptionOrder(i) {
    const count = (i.options || []).length;
    const order = i.consensus && Array.isArray(i.consensus.order) ? i.consensus.order : [];
    const valid = order.length === count && order.every(function (x, k) {
      return Number.isInteger(x) && x >= 0 && x < count && order.indexOf(x) === k;
    });
    return valid ? order : (i.options || []).map(function (_, k) { return k; });
  }

  // " (recommended by claude-1 and codex-1)", " (claude-1 recommends this)" or " (picked by claude-1)":
  // the broker's words for the option's note, in parentheses. Nothing when no one is behind it.
  function boardOptionNote(i, n) {
    const notes = i.consensus && Array.isArray(i.consensus.notes) ? i.consensus.notes : [];
    return typeof notes[n] === 'string' && notes[n] ? ' (' + notes[n] + ')' : '';
  }

  function boardNames(list) {
    const names = (list || []).map(String);
    return names.length < 2 ? names.join('') : names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1];
  }

  // What the options still lack: the agents in the room who haven't picked, a split, where
  // two picks differ and none is recommended, and who abstained (#785). The broker's words;
  // a value that isn't a list of names is ignored.
  function boardConsensusLine(i) {
    const c = i.consensus;
    if (!c) return null;
    const bits = [];
    if (c.state === 'split') bits.push('The agents are split: no option is recommended.');
    if (Array.isArray(c.waiting) && c.waiting.length) {
      bits.push('Waiting for ' + boardNames(c.waiting) + ' to agree or pick another.');
    }
    if (Array.isArray(c.abstained) && c.abstained.length && c.abstained.every(function (n) {
      return typeof n === 'string';
    })) {
      bits.push('abstained: ' + boardNames(c.abstained) + '.');
    }
    if (!bits.length) return null;
    const p = el('p', 'board-consensus', bits.join(' '));
    p.dataset.state = String(c.state || '');
    return p;
  }

  // A finding's fix options: a list, since a person doesn't choose among them here (the finding's
  // owner does), with the same notes a question's buttons carry.
  function boardFixOptions(i) {
    const box = el('div', 'board-fix-options');
    box.append(el('h4', null, 'Fix options'));
    const ul = el('ul', 'board-option-list');
    for (const n of boardOptionOrder(i)) ul.append(el('li', null, i.options[n] + boardOptionNote(i, n)));
    box.append(ul);
    const line = ['raised', 'contested', 'conceded'].indexOf(i.state) >= 0 ? boardConsensusLine(i) : null;
    if (line) box.append(line);
    return box;
  }

  // A card's detail is short and links out (#250): one line on what's wrong, its lines on the
  // PR or MR where the forge draws the colored diff, the fix's commit, and who did what. A
  // contested finding shows both sides side by side, above the person's choice.
  function boardDetail(r, i) {
    const b = r.board;
    const forge = b.forge && FORGE_NAME[b.forge.kind];
    const d = el('aside', 'board-detail');
    d.setAttribute('aria-label', i.label + ' detail');
    const top = el('div', 'board-detail-top');
    top.append(el('span', boardStateClass(i), boardStateWord(i)), el('h3', null, i.label + ' · ' + i.title));
    d.append(top, el('p', 'board-detail-state', boardWho(i)));
    if (i.outdated_head) d.append(outdatedMark('p', i));
    const contested = i.state === 'contested';
    if (i.detail && !contested) d.append(mdBody(i.detail, []));
    const rows = el('dl', 'board-rows');
    const where = boardWhere(i);
    if (where) {
      if (forge && b.forge.kind === 'gitlab' && (i.lines_url || i.diff_url)) {
        // GitLab (#442): the lines at the board's head commit, highlighted, and the file in the MR's
        // diff, each labelled for what it opens. The path is the link's tooltip.
        const links = el('span', 'board-lines-links');
        if (i.lines_url) {
          const lines = forgeLink(b, i.lines_url, boardLinesLabel(i, b));
          lines.title = where;
          links.append(lines);
        }
        if (i.diff_url) {
          const diff = forgeLink(b, i.diff_url, 'file in the MR diff');
          diff.title = i.file;
          links.append(diff);
        }
        boardRow(rows, 'Lines', links);
      } else {
        boardRow(rows, 'Lines', i.lines_url && forge
          ? forgeLink(b, i.lines_url, 'View ' + where + ' on ' + forge) : el('code', 'board-where', where));
      }
    }
    if (i.commit) {
      boardRow(rows, 'Fix', i.commit_url && forge
        ? forgeLink(b, i.commit_url, i.commit.slice(0, 7) + ' on ' + forge) : el('code', null, i.commit.slice(0, 12)));
    }
    if (i.proof) {
      const link = /^https?:\/\//i.test(i.proof) && window.SBMarkdown && window.SBMarkdown.externalLink;
      boardRow(rows, 'Proof', link
        ? window.SBMarkdown.externalLink('Open proof', i.proof, location.hostname) : el('code', null, i.proof));
    }
    if (rows.childNodes.length) d.append(rows);
    if (i.kind === 'finding' && (i.options || []).length) d.append(boardFixOptions(i));
    if (contested) {
      const by = (i.history || []).filter(function (h) { return h.did === 'contested it'; }).pop();
      const sides = el('div', 'board-sides');
      const raised = el('div', 'board-side');
      raised.append(el('p', 'board-side-who', i.raised_by + (i.insisted ? ' · raised it, and insists' : ' · raised it')));
      raised.append(i.detail ? mdBody(i.detail, []) : el('p', null, i.title));
      // the raiser's answer to the contest (#424), set beside the contest's reason
      if (i.insisted) raised.append(el('p', 'board-insist', i.insist_line || 'Insists: ' + i.insisted));
      const against = el('div', 'board-side');
      against.append(el('p', 'board-side-who', (by ? by.by : 'the other side') + ' · contests it'), el('p', null, i.reason));
      sides.append(raised, against);
      d.append(sides);
    }
    if (i.answer) d.append(el('p', 'board-answer', 'Answer: ' + i.answer));
    if (i.deferred_to) d.append(el('p', 'board-reason', 'Deferred to ' + i.deferred_to));
    else if (i.reason && i.state === 'dropped') d.append(el('p', 'board-reason', 'Dropped: ' + i.reason));
    if (i.history && i.history.length) {
      const ol = el('ol', 'board-history');
      ol.setAttribute('aria-label', 'History');
      for (const h of i.history) {
        const li = el('li');
        li.append(el('strong', null, h.by), document.createTextNode(' ' + h.did));
        if (h.at) li.append(el('span', 'board-history-at', hhmm(h.at)));
        ol.append(li);
      }
      d.append(ol);
    }
    if (typeof b.closed_at === 'number') {
      if (i.kind === 'question' && i.state === 'open') {
        const options = el('ul', 'board-readonly-options');
        for (const n of boardOptionOrder(i)) options.append(el('li', null, i.options[n] + boardOptionNote(i, n)));
        d.append(options);
        const consensus = boardConsensusLine(i);
        if (consensus) d.append(consensus);
      }
      return d;
    }
    const acts = el('div', 'board-actions');
    if (i.kind === 'question' && i.state === 'open') {
      // each option says what it is, the agreed one first and in the primary color (#423): an
      // option only one agent picked is listed first too, but reads as that agent's, not the board's
      const agreed = i.consensus && i.consensus.state === 'agreed' ? i.consensus.option : null;
      for (const n of boardOptionOrder(i)) {
        const b = btn(n === agreed ? 'btn-primary' : 'btn', i.options[n] + boardOptionNote(i, n));
        b.dataset.option = String(n);
        b.addEventListener('click', function () { boardMove({ action: 'answer', item: i.label, option: n + 1 }); });
        acts.append(b);
      }
      const line = boardConsensusLine(i);
      if (line) acts.append(line);
    }
    // the agents a finding can go to, the first preselected: not its raiser, whose finding it is,
    // nor (on a reassign) its current owner (#371: the raiser was preselected, so a person's
    // concede gave the fix to the agent that asked for it)
    function ownerPick(id, skip) {
      const agents = (r.members || []).map(function (m) { return m.name; });
      const pick = el('select');
      pick.id = id;
      const order = agents.filter(function (n) { return skip.indexOf(n) < 0; })
        .concat(agents.filter(function (n) { return skip.indexOf(n) >= 0; }));
      for (const n of order) {
        const o = el('option', null, n);
        o.value = n;
        pick.append(o);
      }
      return pick;
    }
    if (i.state === 'contested') {
      const label = el('label', 'board-field', 'Owner');
      const pick = ownerPick('board-owner', [i.raised_by]);
      label.append(pick);
      const concede = btn('btn-primary', 'Concede');
      concede.id = 'board-concede';
      concede.disabled = !pick.options.length;
      concede.addEventListener('click', function () { boardMove({ action: 'concede', item: i.label, owner: pick.value }); });
      acts.append(label, concede);
    }
    if (i.state === 'conceded') {
      // a person reassigns it (its owner left, or should hand over), or rules it fixed (#371)
      const label = el('label', 'board-field', 'Owner');
      const pick = ownerPick('board-reassign-owner', [i.owner, i.raised_by]);
      label.append(pick);
      const reassign = btn('btn', 'Reassign');
      reassign.id = 'board-reassign';
      reassign.disabled = !pick.options.length;
      reassign.title = 'Give ' + i.label + ' to another agent to fix';
      reassign.addEventListener('click', function () {
        if (pick.value === i.owner) { pick.focus(); return; }
        boardMove({ action: 'concede', item: i.label, owner: pick.value });
      });
      const fixed = btn('btn', 'Mark fixed');
      fixed.id = 'board-mark-fixed';
      fixed.title = 'Settle ' + i.label + ' as fixed, on your say: no agent needs to confirm it';
      fixed.addEventListener('click', function () { boardMove({ action: 'fix', item: i.label }); });
      // one set, so on a phone Mark fixed wraps with Reassign, not beside Drop's reason
      const set = el('div', 'board-action-set');
      set.append(label, reassign, fixed);
      acts.append(set);
    }
    if (i.state === 'fixed' && !i.confirmed_by) {
      // any fix: when its raiser can't check it (needs_person), or as a person's own ruling (#371)
      const confirm = btn(i.needs_person ? 'btn-primary' : 'btn', 'Confirm fix');
      confirm.id = 'board-confirm';
      confirm.addEventListener('click', function () { boardMove({ action: 'confirm', item: i.label }); });
      acts.append(confirm);
    }
    if (i.kind === 'finding' && ['raised', 'contested', 'conceded'].indexOf(i.state) >= 0) {
      // settled for this pull request, to be done in a follow-up ticket (#371): not withdrawn
      const tlabel = el('label', 'board-field', 'Follow-up ticket');
      const ticket = el('input');
      ticket.id = 'board-ticket';
      ticket.type = 'text';
      ticket.maxLength = 200;
      ticket.placeholder = 'SHOP-123 or a link';
      tlabel.append(ticket);
      const defer = btn('btn', 'Defer');
      defer.id = 'board-defer';
      defer.title = 'Settle ' + i.label + ' for this pull request: it goes to that follow-up ticket';
      defer.addEventListener('click', function () {
        const key = String(ticket.value || '').trim();
        if (!key) { ticket.focus(); return; }
        boardMove({ action: 'defer', item: i.label, reason: key });  // the ticket, as the reason
      });
      const set = el('div', 'board-action-set');
      set.append(tlabel, defer);
      acts.append(set);
    }
    if (['raised', 'contested', 'conceded', 'open'].indexOf(i.state) >= 0) {
      const label = el('label', 'board-field', 'Reason to drop');
      const reason = el('input');
      reason.id = 'board-reason';
      reason.type = 'text';
      reason.maxLength = 500;
      label.append(reason);
      const drop = btn('btn-danger-ghost', 'Drop');
      drop.id = 'board-drop';
      drop.addEventListener('click', function () {
        const why = String(reason.value || '').trim();
        if (!why) { reason.focus(); return; }
        boardMove({ action: 'drop', item: i.label, reason: why });
      });
      acts.append(label, drop);
    }
    acts.append(boardEdit(i));
    if (acts.childNodes.length) d.append(acts);
    return d;
  }

  // The location a card already shows, in the `where` shape raise and edit take.
  function boardWhereValue(i) {
    if (i.file && i.lines) return i.file + ':' + i.lines;
    if (i.file) return i.file;
    if (i.lines) return ':' + i.lines;
    return '';
  }

  // A person corrects any card's title, detail, file and lines (#786). The form starts closed;
  // Save sends only the fields that differ, and an empty title is refused here before the request.
  function boardEdit(i) {
    const box = el('div', 'board-edit');
    box.hidden = true;
    function labeled(id, labelText, value, max) {
      const label = el('label', 'board-field', labelText);
      const input = el('input');
      input.id = id;
      input.type = 'text';
      input.maxLength = max;
      input.value = value;
      label.append(input);
      return label;
    }
    const title = labeled('board-edit-title', 'Title', i.title || '', 200);
    const detailLabel = el('label', 'board-field', 'Detail');
    const detail = el('textarea');
    detail.id = 'board-edit-detail';
    detail.maxLength = 4000;
    detail.value = i.detail || '';
    detailLabel.append(detail);
    const file = labeled('board-edit-file', 'File', i.file || '', 300);
    const lines = labeled('board-edit-lines', 'Lines', i.lines || '', 40);
    const save = btn('btn', 'Save');
    save.id = 'board-edit-save';
    save.addEventListener('click', function () {
      const body = { action: 'edit', item: i.label };
      const nextTitle = title.querySelector('input').value.trim();
      if (!nextTitle) { title.querySelector('input').focus(); return; }
      if (nextTitle !== i.title) body.title = nextTitle;
      const nextDetail = detail.value.trim();
      if (nextDetail !== (i.detail || '')) body.detail = nextDetail;
      const f = file.querySelector('input').value.trim();
      const ln = lines.querySelector('input').value.trim();
      const where = f ? (ln ? f + ':' + ln : f) : (ln ? ':' + ln : '');
      if (where !== boardWhereValue(i)) body.where = where;
      if (body.title === undefined && body.detail === undefined && body.where === undefined) {
        box.hidden = true;
        return;
      }
      boardMove(body);
    });
    box.append(title, detailLabel, file, lines, save);
    const edit = btn('btn', 'Edit');
    edit.id = 'board-edit';
    edit.addEventListener('click', function () {
      box.hidden = false;
      const input = title.querySelector('input');
      if (!input) return;
      input.focus();
      // the composer covers the bottom of the page, so the field has to come up into view
      input.scrollIntoView({ block: 'center', inline: 'nearest' });
    });
    const wrap = el('div', 'board-edit-wrap');
    wrap.append(edit, box);
    return wrap;
  }

  // A person's move on the board on show: its url says which, since the room may have several.
  async function boardMove(body) {
    const r = activeRoom();
    if (!r) return;
    if (!body.url && r.board) body = Object.assign({ url: r.board.url }, body);
    const opening = boardDetailCache ? boardDetailCache.id : null;
    try {
      const res = await api('POST', '/api/rooms/' + encodeURIComponent(r.slug) + '/review', body);
      r.boardGeneration = (r.boardGeneration || 0) + 1;
      setBoards(r, res.boards);
      if (!r.board) state.boardOpen = false;
      // the move was sent, so what was typed for it is spent: the card is built fresh, not from its
      // draft (boardDetailFor), and Save closes the edit form as it always did. Only if the card on
      // show is still the opening the move was made from: the page stays live while the POST is
      // pending, and typing in another card (F2), or in this one closed and opened again (F4), is
      // a draft this move never sent. A members frame that rebuilt the card keeps its id.
      if (opening !== null && boardDetailCache && boardDetailCache.id === opening) boardDetailCache = null;
      renderBoard();
      return true;
    } catch (e) {
      await openDialog({ kind: 'notice', title: 'Board not changed', body: String(e.message || e), action: 'Close' });
      return false;
    }
  }

  // ------------------------------------------------------------ home (#626, DESIGN.md §55)
  // The first screen: what waits on this person across their rooms, what got done since they
  // last looked, what is live, then the rooms. The broker answers GET /api/home (a read of what
  // it stores, for this person); this draws it. A card answers through the routes a room has
  // (say, the review board's person moves), so the room shows the same result. Nothing here
  // approves anything for an agent, and nothing is kept in the page except a half-typed reply.
  const HOME_REFRESH_MS = 750;       // after a frame, while Home is shown (the node harness holds this delay and the next one)
  const HOME_BADGE_MS = 10100;       // after a frame, while a room is shown: only the Home count
  const HOME_AGE_MS = 30000;         // "12 min" is redrawn this often
  let homeRefs = null;               // { root, status, ages: [[node, ts, suffix]], seen }
  let homeSig = '';
  let homeAgeTimer = null;

  function homeNow() { return Date.now() / 1000 + state.homeSkew; }

  // how long ago, in the short words the mockups use: "now", "12 min", "3 h", "2 d"
  function waited(ts) {
    const s = Math.max(0, homeNow() - ts);
    if (s < 45) return 'just now';
    if (s < 5400) return Math.max(1, Math.round(s / 60)) + ' min';
    if (s < 129600) return Math.round(s / 3600) + ' h';
    return Math.round(s / 86400) + ' d';
  }

  function homeAge(ts, suffix) {
    const t = el('span', 'hc-age', waited(ts) + (suffix && homeNow() - ts >= 45 ? suffix : ''));
    if (homeRefs) homeRefs.ages.push([t, ts, suffix || '']);
    return t;
  }

  function homeForm(key) {
    let f = state.homeForms.get(key);
    if (!f) {
      f = { open: false, text: '', focus: false, error: '' };
      state.homeForms.set(key, f);
    }
    return f;
  }

  function showHome() {
    if (!state.rooms.size) return;
    if (state.usage) leaveUsage();
    if (state.searchOn) closeSearch(false);
    if (state.around) { state.around = null; resetSearch(); }
    const was = state.home;
    if (state.inspect) closeInspector(false);
    closePop();
    if (state.active) markRoomSeen(state.rooms.get(state.active), false);  // what came while it was open was seen
    state.home = true;
    talkOver();
    { const left = activeRoom(); if (left) left.boardWanted = false; }
    closeWhiteboard();
    state.active = null;
    syncWhiteboardButton();
    state.pastBoards = null;
    state.boardOpen = false;
    state.boardSel = null;
    $('app').classList.add('home-open');
    $('app').classList.remove('sheet-open');
    $('home').classList.remove('hidden');
    if (location.hash) history.replaceState(null, '', location.pathname);
    renderTabs();
    renderLog();
    renderBuddies();
    renderStatus();
    renderBoard();
    updateTitle();
    $('home-nav').setAttribute('aria-current', 'page');
    renderHome();
    if (!was) loadHome();
    clearInterval(homeAgeTimer);
    homeAgeTimer = setInterval(tickHomeAges, HOME_AGE_MS);
  }

  // Tell the broker how far this person has read a room: the newest message its live log has shown them
  // (r.shownId, noteShown; #663, §55.8, §64.4), never one a filter, Search or the whiteboard kept off screen.
  // The broker keeps it per person, so it holds across browsers; it only moves forward and is cut to what the room
  // has, so a stale or repeated post does nothing. A question card counts only messages after it. `refresh`: ask
  // for Home again once it is stored, so the sidebar's count drops (Home itself waits for it in loadHome).
  function markRoomSeen(r, refresh) {
    // "joined with <agent>" (§63) is seen once the room is opened, even with nothing new in it to mark
    const note = !!(r && r.joinedWith);
    if (!r) return;
    const upto = Math.min(r.lastId || 0, r.shownId || 0);
    // capped short of the newest: noteShown sends the rest once a painted frame shows the log on screen
    if ((r.shownId || 0) < (r.lastId || 0)) r.seenWanted = !!(refresh || r.seenWanted);
    else r.seenWanted = undefined;
    if (!note && (!upto || (r.seenSent || 0) >= upto)) return;
    r.seenSent = Math.max(r.seenSent || 0, upto);
    r.joinedWith = '';
    const p = api('POST', '/api/rooms/' + encodeURIComponent(r.slug) + '/seen', { id: upto });
    state.seenWait.add(p);
    p.then(function () { r.seenId = Math.max(r.seenId || 0, upto); }, function () { if (r.seenSent === upto) r.seenSent = 0; }).then(function () {
      state.seenWait.delete(p);
      if (refresh && state.homeData && !state.home) loadHome();
    });
  }

  // Called by selectRoom: what was on Home has been looked at, so "since you last looked" moves
  // forward to what this page last showed. The next open starts after it.
  function leaveHome() {
    state.home = false;
    clearInterval(homeAgeTimer);
    homeAgeTimer = null;
    $('app').classList.remove('home-open');
    $('home').classList.add('hidden');
    unsetAttr($('home-nav'), 'aria-current');
    const d = state.homeData;
    if (d && d.done && d.done.length) {
      api('POST', '/api/home/seen', { at: d.now }).catch(function () {});
      d.done = [];
    }
  }

  // Whether a frame can change what Home shows while a room is on screen, where only the sidebar's count of
  // what waits on this person is on view: a message addressed to them (the page's own test) or from them (it may
  // answer a card), or a board's move. Members, settings and the rest of the room's chatter cannot change it.
  function homeFrameMatters(f, r) {
    if (f.t === 'review' || f.t === 'rooms') return true;
    if (f.t !== 'msg' || !f.msg || !r) return false;
    const m = f.msg;
    if (m.kind !== 'chat') return false;
    if (m.sender_kind === 'human' && state.me && m.from === state.me.human) return true;
    return addressedToMe(r, m);
  }

  // While Home is shown, a frame asks again after HOME_REFRESH_MS. While a room is shown, only a frame that can
  // change the Home count does, and no more than once in HOME_BADGE_MS, so a busy room does not make the broker
  // build Home for every open tab all the time. Opening Home with a slow one waiting replaces it with a quick one.
  function scheduleHome(matters) {
    if (!state.me) return;
    const quick = state.home;
    if (!quick && !matters) return;
    if (state.homeTimer) {
      if (!quick || state.homeTimerMs <= HOME_REFRESH_MS) return;
      clearTimeout(state.homeTimer);
    }
    state.homeTimerMs = quick ? HOME_REFRESH_MS : HOME_BADGE_MS;
    state.homeTimer = setTimeout(function () {
      state.homeTimer = null;
      loadHome();
    }, state.homeTimerMs);
  }

  // ---------------------------------------------------- browser notifications (#723, level 1; #837)
  // When something needs this person and switchboard is not what they are looking at (the tab is hidden, or the
  // page is open but another window has the focus: a call, an editor), the browser shows its own notification. It
  // is local: the page already holds what waits on the person (Home) and each room's members, and the browser
  // draws the notification itself, so nothing is sent to anyone. The permission is asked only from a click in
  // Settings. The on/off and "show message text" are per person and kept by the broker (`notify` and `notify_text`
  // in /api/me; the page keeps no storage of its own); the permission stays the browser's, so on a browser that
  // never granted it nothing shows. A notification names who and where, says the message's first line unless the
  // person turned that off, wears the sender's avatar, and clicking it opens the item.
  const NOTIFY_TITLE_MAX = 120;  // a notification line is cut: what an agent wrote is untrusted text
  const NOTIFY_BODY_MAX = 100;
  const notified = new Set();  // what this page has already shown or has taken as the starting point
  let notifyPrimed = false;
  let notifyIcons = null;  // the uploaded avatars (GET /api/agent-icons), fetched once and dropped when one changes

  function notifyOn() { return !!(state.me && state.me.notify === true); }

  // anything but a plain true hides the text: an unknown value fails closed
  function notifyTextOn() { return !!(state.me && state.me.notify_text === true); }

  function notifySupported() { return typeof Notification === 'function'; }

  function notifyReady() { return notifySupported() && Notification.permission === 'granted' && notifyOn(); }

  // Not in front: the tab is hidden, or the page is visible but does not have the focus. A focused page is the
  // notification itself.
  function notifyAway() { return document.hidden || !document.hasFocus(); }

  // What a notification may say of a message: one line of plain text, cut. A Notification body is plain text and
  // the browser draws it, so nothing here is HTML; the Markdown marks the broker's first line may still hold go.
  function notifyLine(text, max) {
    let t = Array.from(String(text || '')).map(function (ch) {
      const n = ch.charCodeAt(0);
      return n < 32 || n === 127 ? ' ' : ch;  // a control character is a space
    }).join('').replace(/[`*]+|__|~~/g, '').replace(/\s+/g, ' ').trim().replace(/^(#{1,6}\s+|>\s*)/, '');
    if (t.length > max) t = t.slice(0, max - 1).trimEnd() + '\u2026';
    return t;
  }

  async function notifyIconList() {
    if (notifyIcons) return notifyIcons;
    try {
      const res = await api('GET', '/api/agent-icons');
      notifyIcons = Array.isArray(res.icons) ? res.icons : [];
    } catch (e) { return []; }
    return notifyIcons;
  }

  // The sender's avatar, from this page's own origin: an uploaded one (§29.11), or the built-in image of Codex, Cursor,
  // Devin, Grok Build (in the scheme the page is showing) and Antigravity (one for both); for the rest (Claude Code, OpenCode, a person) a tile
  // the page draws itself, the harness's color and its letters. No address but the broker's own.
  async function notifyIconFor(who) {
    if (!who) return undefined;
    const theme = document.documentElement.getAttribute('data-theme');
    const dark = theme === 'dark' || (theme !== 'light' && !!window.matchMedia
      && window.matchMedia('(prefers-color-scheme: dark)').matches);
    const want = dark ? 'dark' : 'light';
    const look = avatarOf(who);  // a cloud agent's is the one its messages wear (§29.11)
    const harness = who.kind === 'human' || !HARNESS[look] ? null : look;
    if (harness) {
      const mine = (await notifyIconList()).filter(function (i) { return i.harness === harness; });
      const pick = mine.find(function (i) { return i.scheme === want; }) || mine[0];
      if (pick) return '/api/agent-icons/' + harness + '/' + pick.scheme + '?v=' + encodeURIComponent(pick.v);
      if (harness === 'codex' || harness === 'cursor' || harness === 'devin' || harness === 'grok') {
        return '/static/agents/' + harness + '-' + want + '.png';
      }
      if (harness === 'antigravity') return '/static/agents/antigravity.png';
    }
    try {
      const c = document.createElement('canvas');
      c.width = c.height = 128;
      const g = c.getContext('2d');
      const css = getComputedStyle(document.documentElement);
      const bg = harness ? css.getPropertyValue('--h-' + harness + '-bg').trim() : '';
      g.fillStyle = bg || '#5b6472';
      g.fillRect(0, 0, 128, 128);
      g.fillStyle = (harness && css.getPropertyValue('--h-' + harness + '-fg').trim()) || '#ffffff';
      g.font = 'bold 64px sans-serif';
      g.textAlign = 'center';
      g.textBaseline = 'middle';
      g.fillText(harness ? HARNESS[harness][0] : String(who.name || '?').charAt(0).toUpperCase(), 64, 68);
      return c.toDataURL('image/png');
    } catch (e) { return undefined; }
  }

  // `who` is the sender ({ harness, avatar, kind, name }) for the avatar; nothing for an item with no one behind it.
  async function notifyShow(key, title, body, go, live, who) {
    if (notified.has(key)) return;
    notified.add(key);
    if ((!live && !notifyPrimed) || !notifyAway() || !notifyReady()) return;
    const opts = { body: notifyLine(body, NOTIFY_BODY_MAX), tag: key };
    const icon = await notifyIconFor(who);
    if (icon) opts.icon = icon;
    if (!notifyAway() || !notifyReady()) return;  // the person came back while the avatar was fetched
    let n;
    try {
      n = new Notification(notifyLine(title, NOTIFY_TITLE_MAX), opts);
    } catch (e) { return; }
    n.onclick = function () {
      try { window.focus(); } catch (e) { /* ignore */ }
      n.close();
      go();
    };
  }

  // Home's waiting list: a question or @mention to this person, a review board that needs their call. The first
  // list the page gets is the starting point (what already waited is not news), later ones notify once per item.
  function notifyHome(waiting) {
    const list = Array.isArray(waiting) ? waiting : [];
    const showText = notifyTextOn();
    for (const c of list) {
      if (c.kind === 'question') {
        const text = notifyLine(c.text, NOTIFY_BODY_MAX);
        const go = function () { goToRoom(c.room, function () { setTimeout(function () { jumpTo(c.id); }, 0); }); };
        const who = { harness: c.harness, avatar: c.avatar, kind: c.from_kind, name: c.from };
        if (showText && text) notifyShow('q:' + c.slug + ':' + c.id, (c.from || 'Someone') + ' in ' + c.room, text, go, false, who);
        else notifyShow('q:' + c.slug + ':' + c.id, (c.from || 'Someone') + ' needs you in ' + c.room, 'A message for you', go, false, who);
      } else if (c.kind === 'board') {
        const first = Array.isArray(c.items) && c.items[0] ? c.items[0] : null;
        const detail = showText && first ? plural(c.need || 1, 'item needs', 'items need') + ' your call: ' + first.title
          : plural(c.need || 1, 'item', 'items') + ' on the board';
        notifyShow('b:' + c.url + ':' + c.ts, 'A review needs your call in ' + c.room, detail,
          function () { goToRoom(c.room); });
      }
    }
    notifyPrimed = true;
  }

  // An agent of this person that has just started waiting on an approval prompt: only the page's members frames
  // know it. News is a change, so it is judged against the members this page held before the frame: one already
  // waiting then (a tab reloaded while a prompt is open) is not news, and neither is a room whose members the
  // page did not have yet. Its owner is this person, or unknown on a broker with one person.
  let notifyApprovalSeq = 0;  // each new prompt is its own item, so the next one is news

  function notifyApprovals(r, before, members) {
    if (!before.length) return;
    const alone = !state.everyone || state.everyone.length <= 1;
    for (const m of members) {
      if (m.status !== 'waiting-approval') continue;
      const was = before.find(function (x) { return x.name === m.name && (x.host || '') === (m.host || ''); });
      if (!was || was.status === 'waiting-approval') continue;
      const mine = m.owner ? m.owner === (state.me || {}).human : alone;
      if (!mine) continue;
      notifyShow('a:' + r.name + ':' + m.name + ':' + (m.host || '') + ':' + notifyApprovalSeq++,
        m.name + ' is waiting for your approval in ' + r.name,
        'Approve it in its own window', function () { goToRoom(r.name); }, true,
        { harness: m.harness, kind: 'agent', name: m.name });
    }
  }
  async function loadHome() {
    const seq = ++state.homeSeq;
    if (state.seenWait.size) await Promise.allSettled(Array.from(state.seenWait));  // a room just opened is read first
    let data;
    try {
      data = await api('GET', '/api/home');
    } catch (e) {
      if (state.home && !state.homeData) renderHome(e);
      return;
    }
    if (seq !== state.homeSeq) return;
    state.homeData = data;
    notifyHome(data.waiting);
    state.homeSkew = typeof data.now === 'number' ? data.now - Date.now() / 1000 : 0;
    renderHomeNav();
    if (state.home) renderHome();
  }

  // the sidebar's Home row: its count is what waits on this person, as the page last heard
  function renderHomeNav() {
    const d = state.homeData;
    const n = d && d.waiting ? d.waiting.length : 0;
    const b = $('home-badge');
    b.textContent = n > 99 ? '99+' : String(n);
    b.classList.toggle('hidden', n === 0);
    $('home-nav').setAttribute('aria-label', n ? 'Home, ' + plural(n, 'thing waiting on you', 'things waiting on you') : 'Home');
  }

  function tickHomeAges() {
    if (!homeRefs) return;
    for (const a of homeRefs.ages) a[0].textContent = waited(a[1]) + (a[1] && homeNow() - a[1] < 45 ? '' : a[2]);
  }

  function homeSay(text) {
    if (homeRefs && homeRefs.status) homeRefs.status.textContent = text;
  }

  // a harness's avatar for a card; a person's initial; a call's platform logo
  function homeAvatar(c) {
    if (c.kind === 'call') return callAvatar(c.platform, 'home-av', c.state === 'live');
    if (c.kind === 'board') {
      const a = el('span', 'avatar sys home-av');
      a.append(icon('board'));
      a.setAttribute('aria-hidden', 'true');
      return a;
    }
    return agentAvatar(c.from_kind === 'human' ? null : c, c.from_kind === 'human' ? 'human' : 'agent',
      c.from || c.agent || c.who, 'home-av');
  }

  function homeGo(label, run) {
    const b = btn('btn home-go', null);
    b.append(icon('chev-right'), el('span', null, 'Go'));
    b.setAttribute('aria-label', label);
    b.addEventListener('click', run);
    return b;
  }

  function goToRoom(name, after) {
    if (!state.rooms.has(name)) return;
    selectRoom(name);
    if (after) after();
  }

  function homeSection(refs, id, title, count, danger) {
    const sec = el('section', 'home-sec');
    sec.setAttribute('aria-labelledby', 'home-h-' + id);
    const h = el('h2', 'home-h');
    h.id = 'home-h-' + id;
    h.append(el('span', null, title));
    if (count !== null && count !== undefined) {
      h.append(el('span', danger ? 'badge danger' : 'home-count', danger ? String(count) : '· ' + count));
    }
    sec.append(h);
    return sec;
  }

  function homeEmpty(text) { return el('p', 'home-none', text); }

  // ---- Waiting on you
  function questionCard(c) {
    const key = 'q:' + c.room;
    const f = homeForm(key);
    const li = el('li', 'home-card waiting');
    const row = el('div', 'hc-row');
    const asks = /\?\s*$/.test(c.text) ? 'asked you a question' : (c.from_kind === 'human' ? 'mentioned you' : 'wrote to you');
    const body = el('div', 'hc-body');
    const t = el('div', 'hc-title');
    t.append(el('b', null, c.from), ' ' + asks + ' in ' + c.room);
    body.append(t, el('div', 'hc-sub', c.text + (c.more ? ' (and ' + plural(c.more, 'more', 'more') + ' in this room)' : '')));
    const side = el('div', 'hc-side');
    const reply = btn('btn home-act', f.open ? 'Cancel' : 'Reply');
    reply.setAttribute('aria-expanded', String(f.open));
    reply.setAttribute('aria-label', (f.open ? 'Cancel the reply to ' : 'Reply to ') + c.from + ' in ' + c.room);
    reply.dataset.focus = 'reply-' + key;
    reply.addEventListener('click', function () {
      f.open = !f.open;
      f.focus = f.open;
      f.error = '';
      renderHome(null, true, reply.dataset.focus);
    });
    side.append(homeAge(c.ts), reply, homeGo('Open ' + c.room + ' at this message', function () {
      goToRoom(c.room, function () { jumpTo(c.id); });
    }));
    row.append(homeAvatar(c), body, side);
    li.append(row);
    if (f.open) li.append(replyForm(c, key, f, reply));
    return li;
  }

  function replyForm(c, key, f, opener) {
    const form = el('form', 'home-form');
    const lab = el('label', 'sr-only', 'Reply to ' + c.from + ' in ' + c.room);
    const ta = el('textarea', 'home-input');
    ta.id = 'home-reply-' + c.room.replace(/[^a-z0-9]/gi, '-');
    lab.setAttribute('for', ta.id);
    ta.rows = 2;
    ta.maxLength = 4000;
    ta.value = f.text;
    ta.placeholder = 'Reply in ' + c.room;
    ta.dataset.focus = 'text-' + key;
    const send = btn('btn-primary home-send', 'Send');
    send.type = 'submit';
    const err = el('p', 'home-err', f.error);
    err.setAttribute('role', 'alert');
    ta.addEventListener('input', function () { f.text = ta.value; });
    ta.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        ev.stopPropagation();
        f.open = false;
        renderHome(null, true, opener.dataset.focus);
      } else if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        form.requestSubmit();
      }
    });
    form.addEventListener('submit', async function (ev) {
      ev.preventDefault();
      const text = ta.value.trim();
      if (!text) return;
      send.disabled = true;
      try {
        await api('POST', '/api/rooms/' + encodeURIComponent(c.room.replace(/^#/, '')) + '/say',
          { text: text, reply_to: c.id });
        state.homeForms.delete(key);
        homeSay('Sent to ' + c.room + '.');
        await loadHome();
        focusAfterAnswer();
      } catch (e) {
        f.error = String(e.message || e);
        send.disabled = false;
        err.textContent = f.error;
      }
    });
    const bar = el('div', 'home-form-bar');
    bar.append(send, el('span', 'hint', 'Ctrl+Enter sends. Esc closes.'));
    form.append(lab, ta, bar, err);
    if (f.focus) {
      // focused as soon as the page is drawn, not a tick later: a person types straight after Enter
      f.focus = false;
      if (homeRefs) homeRefs.focusNow = ta;
    }
    return form;
  }

  // After a card is answered it is gone: focus goes to the first thing still waiting, or the heading
  function focusAfterAnswer() {
    if (!homeRefs) return;
    const next = homeRefs.firstAction;
    if (next && typeof next.focus === 'function') next.focus();
    else if (homeRefs.root) homeRefs.root.focus();
  }

  function boardCard(c) {
    const key = 'b:' + c.room + ':' + c.url;
    const f = homeForm(key);
    const li = el('li', 'home-card waiting');
    const row = el('div', 'hc-row');
    const body = el('div', 'hc-body');
    const t = el('div', 'hc-title');
    t.append(el('b', null, plural(c.need, 'item', 'items')), ' to call on the review board in ' + c.room);
    body.append(t, el('div', 'hc-sub', c.items[0].label + ': ' + c.items[0].title));
    const side = el('div', 'hc-side');
    const open = btn('btn home-act', f.open ? 'Close' : 'Decide');
    open.setAttribute('aria-expanded', String(f.open));
    open.setAttribute('aria-label', (f.open ? 'Close the calls on ' : 'Decide on ') + c.room + "'s review board");
    open.dataset.focus = 'decide-' + key;
    open.addEventListener('click', function () {
      f.open = !f.open;
      renderHome(null, true, open.dataset.focus);
    });
    const later = btn('btn home-act home-later', 'Not now');
    later.setAttribute('aria-label', 'Not now: hide the calls on ' + c.room + "'s review board until it changes");
    later.title = 'Hide this until something on the board changes';
    later.dataset.focus = 'later-' + key;
    later.addEventListener('click', async function () {
      later.disabled = true;
      try {
        await api('POST', '/api/rooms/' + encodeURIComponent(c.slug) + '/home-snooze', { url: c.url });
        state.homeForms.delete(key);
        homeSay('Hidden until the review board in ' + c.room + ' changes.');
        await loadHome();
        focusAfterAnswer();
      } catch (e) {
        later.disabled = false;
        homeSay('Could not hide it: ' + String(e.message || e));
      }
    });
    side.append(homeAge(c.ts), open, later, homeGo('Open the review board in ' + c.room, function () {
      goToRoom(c.room, function () {
        const r = state.rooms.get(c.room);
        if (r && r.board) { state.boardOpen = true; renderBoard(); }
      });
    }));
    row.append(homeAvatar(c), body, side);
    li.append(row);
    if (f.open) {
      const list = el('ul', 'home-items');
      for (const it of c.items) list.append(boardItem(c, it, key));
      li.append(list);
    }
    return li;
  }

  async function homeBoardMove(c, body) {
    try {
      await api('POST', '/api/rooms/' + encodeURIComponent(c.room.replace(/^#/, '')) + '/review',
        Object.assign({ url: c.url }, body));
      homeSay(body.item + ' ' + (body.action === 'answer' ? 'answered' : body.action + ' done') + ' in ' + c.room + '.');
      await loadHome();
      focusAfterAnswer();
      return '';
    } catch (e) {
      return String(e.message || e);
    }
  }

  function boardItem(c, it, key) {
    const li = el('li', 'home-item');
    const head = el('div', 'hi-head');
    head.append(el('b', null, it.label), ' ' + it.title);
    li.append(head);
    const meta = it.kind === 'question' ? 'Asked by ' + it.raised_by
      : it.state === 'contested' ? 'Raised by ' + it.raised_by + ', contested' + (it.insist_line ? '. ' + it.insist_line : '')
        : 'Fixed by ' + (it.owner || 'an agent') + ', waiting for a check';
    li.append(el('div', 'hi-meta', meta));
    const err = el('p', 'home-err', '');
    err.setAttribute('role', 'alert');
    const run = async function (button, body) {
      button.disabled = true;
      const bad = await homeBoardMove(c, Object.assign({ item: it.label }, body));
      if (bad) { err.textContent = bad; button.disabled = false; }
    };
    const bar = el('div', 'hi-bar');
    if (it.moves.indexOf('answer') >= 0) {
      it.options.forEach(function (o, i) {
        const b = btn('btn home-opt', o + (it.recommend === i ? ' (recommended)' : ''));
        b.addEventListener('click', function () { run(b, { action: 'answer', option: i + 1 }); });
        bar.append(b);
      });
    }
    if (it.moves.indexOf('confirm') >= 0) {
      const b = btn('btn home-opt', 'Confirm the fix');
      b.addEventListener('click', function () { run(b, { action: 'confirm' }); });
      bar.append(b);
    }
    li.append(bar);
    if (it.moves.indexOf('concede') >= 0) {
      const f = homeForm(key + ':' + it.label);
      const row = el('div', 'hi-bar');
      const sel = el('select', 'home-select');
      const id = 'home-own-' + key.replace(/[^a-z0-9]/gi, '-') + it.label;
      sel.id = id;
      const lab = el('label', 'sr-only', 'Owner of ' + it.label);
      lab.setAttribute('for', id);
      for (const a of c.agents) {
        if (a === it.raised_by && c.agents.length > 1) continue;
        const o = el('option', null, a);
        o.value = a;
        sel.append(o);
      }
      if (f.owner) sel.value = f.owner;
      sel.addEventListener('change', function () { f.owner = sel.value; });
      const b = btn('btn home-opt', 'Concede to');
      b.addEventListener('click', function () { run(b, { action: 'concede', owner: sel.value }); });
      row.append(b, lab, sel);
      li.append(row);
    }
    if (it.moves.indexOf('drop') >= 0) {
      const f = homeForm(key + ':' + it.label);
      const row = el('div', 'hi-bar');
      const id = 'home-why-' + key.replace(/[^a-z0-9]/gi, '-') + it.label;
      const lab = el('label', 'sr-only', 'Why drop ' + it.label);
      lab.setAttribute('for', id);
      const inp = el('input', 'home-input line');
      inp.id = id;
      inp.type = 'text';
      inp.maxLength = 300;
      inp.placeholder = 'Why drop it?';
      inp.value = f.reason || '';
      inp.addEventListener('input', function () { f.reason = inp.value; });
      const b = btn('btn home-opt', 'Drop');
      b.addEventListener('click', function () {
        if (!inp.value.trim()) { err.textContent = 'Say why: dropping needs a reason.'; return; }
        run(b, { action: 'drop', reason: inp.value.trim() });
      });
      row.append(lab, inp, b);
      li.append(row);
    }
    li.append(err);
    return li;
  }

  // ---- Done since you last looked
  const DONE_ICON = { turn: 'check', board: 'board', review: 'check', call: 'call' };

  function doneRow(d) {
    const li = el('li', 'home-row');
    const b = btn('home-rowbtn', null);
    const tile = el('span', 'hc-tile');
    tile.append(icon(DONE_ICON[d.kind] || 'check'));
    tile.setAttribute('aria-hidden', 'true');
    const body = el('span', 'hc-body');
    const t = el('span', 'hc-title');
    if (d.kind === 'call') {
      t.append('A call in ' + d.room + ' ended: ' + plural(d.lines, 'line', 'lines'));
      if (d.woke.length) t.append(', woke ', el('b', null, d.woke.join(', ')));
    } else if (d.kind === 'board') {
      t.append(d.text);
    } else if (d.kind === 'review') {
      t.append(el('b', null, d.who), ' ' + d.text);
    } else {
      t.append(el('b', null, d.who), ' ' + d.text);
    }
    body.append(t, el('span', 'hc-sub', d.room));
    b.append(tile, body, homeAge(d.ts, ' ago'), icon('chev-right'));
    b.setAttribute('aria-label', (d.kind === 'call' ? 'A call in ' + d.room + ' ended' : (d.who ? d.who + ' ' : '') + d.text) + ', in ' + d.room);
    b.addEventListener('click', function () {
      goToRoom(d.room, function () { if (d.id) jumpTo(d.id); });
    });
    li.append(b);
    return li;
  }

  // ---- Live now
  function liveRow(x) {
    const li = el('li', 'home-row live');
    const row = el('div', 'hc-row');
    const body = el('div', 'hc-body');
    const t = el('div', 'hc-title');
    const sub = [];
    if (x.kind === 'call') {
      t.append('A ' + (meetingLabel(x.platform) ? meetingLabel(x.platform) + ' ' : '') + 'call in ' + x.room);
      sub.push(plural(x.agents, 'agent', 'agents') + ' in the room');
      sub.push(x.state === 'live' ? 'live' : 'joining');
      if (x.source === 'hosted') sub.push(x.started_by ? "on " + x.started_by + "'s machine" : 'on a person\'s machine');
      else sub.push("by the server's bot");
    } else {
      t.append(el('b', null, x.agent), x.busy ? ' is working in ' + x.room : ' holds a claim in ' + x.room);
      if (x.note) sub.push(x.note);
      if (x.claim) {
        const until = new Date(x.claim.expires_at * 1000);
        sub.push('claim held until ' + pad2(until.getHours()) + ':' + pad2(until.getMinutes()) +
          (x.claim.note && x.claim.note !== x.note ? ' (' + x.claim.note + ')' : ''));
      }
    }
    body.append(t, el('div', 'hc-sub', sub.join(' · ')));
    const side = el('div', 'hc-side');
    side.append(homeGo('Open ' + x.room, function () { goToRoom(x.room); }));
    row.append(homeAvatar(x), body, side);
    li.append(row);
    return li;
  }

  // ---- Agents (#815): every agent session the person can see, once, with the rooms they see it in
  const AGENT_STATE = {
    working: 'Working', idle: 'Idle', waiting: 'Waiting for approval', offline: 'Offline',
    not_connected: 'Not connected',
  };

  function agentRow(a) {
    const li = el('li', 'home-row agent-row ' + a.state + (a.stuck ? ' stuck' : ''));
    li.dataset.agent = String(a.id);
    const row = el('div', 'hc-row');
    const body = el('div', 'hc-body');
    const t = el('div', 'hc-title');
    t.append(el('b', null, a.name), el('span', 'agent-harness', harnessOf(a.harness)[1]));
    const where = [];
    if (a.owner) where.push(a.owner + '’s');
    where.push(a.host ? a.host : 'this machine');
    const st = el('div', 'agent-state');
    st.append(el('span', 'agent-chip ' + a.state, AGENT_STATE[a.state] || 'Idle'));
    if (a.since && a.state === 'not_connected') st.append(el('span', 'hc-age', 'last heard'), homeAge(a.since, ' ago'));
    else if (a.since) st.append(homeAge(a.since, ' in this state'));
    if (a.stuck) st.append(el('span', 'agent-stuck', 'Possibly stuck: nothing heard for ' + waited(a.active_at)));
    const sub = el('div', 'hc-sub', where.join(' · '));
    body.append(t, st);
    if (a.line) body.append(el('div', 'agent-line', a.line));
    body.append(sub);
    const rooms = el('div', 'agent-rooms');
    for (const r of a.rooms) {
      const go = btn('agent-room', null);
      go.append(icon('chev-right'), el('span', null, r.room + (r.as ? ' (as ' + r.as + ')' : '')));
      go.setAttribute('aria-label', 'Open ' + r.room);
      go.addEventListener('click', function () { goToRoom(r.room); });
      rooms.append(go);
    }
    body.append(rooms);
    row.append(agentAvatar(a, 'agent', a.name, 'home-av'), body);
    li.append(row);
    return li;
  }

  function agentSummary(c) {
    const parts = [];
    if (c.waiting) parts.push(c.waiting + ' waiting for approval');
    if (c.stuck) parts.push(c.stuck + ' possibly stuck');
    parts.push(c.working + ' working', c.idle + ' idle');
    if (c.offline) parts.push(c.offline + ' offline');
    if (c.not_connected) parts.push(c.not_connected + ' not connected');
    return parts.join(' · ');
  }

  // ---- Rooms
  function roomSummary(r) {
    let last = null;
    for (let i = r.msgs.length - 1; i >= 0; i--) {
      if (r.msgs[i].kind === 'chat') { last = r.msgs[i]; break; }
    }
    return last;
  }

  function roomRow(r, last) {
    const li = el('li', 'home-row');
    const b = btn('home-rowbtn', null);
    const tile = el('span', 'hc-tile');
    tile.append(icon(r.private ? 'lock' : 'hash'));
    tile.setAttribute('aria-hidden', 'true');
    const body = el('span', 'hc-body');
    body.append(el('span', 'hc-title room-t', r.name.replace(/^#/, '')),
      el('span', 'hc-sub', last ? last.from + ': ' + firstLine(last.text, 140) : 'No messages yet'));
    b.append(tile, body);
    if (last) b.append(homeAge(last.ts));
    if (r.unread > 0) {
      const badge = el('span', 'badge danger', r.unread > 99 ? '99+' : r.unread);
      badge.setAttribute('aria-label', plural(r.unread, 'message', 'messages') + ' for you');
      b.append(badge);
    } else if (r.quiet) {
      const dot = el('span', 'dot quiet');
      dot.setAttribute('aria-label', 'new activity');
      b.append(dot);
    }
    b.setAttribute('aria-label', r.name + (r.unread ? ', ' + plural(r.unread, 'message', 'messages') + ' for you' : ''));
    b.addEventListener('click', function () { selectRoom(r.name); });
    li.append(b);
    return li;
  }

  // Draw Home. `again`: a card opened or closed, so draw even if the data is the same. `focusKey`:
  // the control (by data-focus) that has the keyboard, which is found again in the new drawing.
  function renderHome(error, again, focusKey) {
    const root = $('home');
    const d = state.homeData;
    // the rooms the sidebar lists as theirs (§63): Other rooms are not on Home
    const rooms = Array.from(state.rooms.values()).filter(isMember).map(function (r) {
      const last = roomSummary(r);
      return { r: r, last: last, ts: last ? last.ts : 0 };
    }).sort(function (a, b) { return b.ts - a.ts || (a.r.name < b.r.name ? -1 : 1); });
    const sig = JSON.stringify([d && { w: d.waiting, d: d.done, l: d.live, a: d.agents },
      rooms.map(function (x) { return [x.r.name, x.r.unread, x.r.quiet, x.last && x.last.id]; }), !!error]);
    if (!again && sig === homeSig && homeRefs) return;
    homeSig = sig;
    const focused = focusKey || (document.activeElement && document.activeElement.dataset
      && root.contains && root.contains(document.activeElement) ? document.activeElement.dataset.focus : null);
    const refs = { root: root, ages: [], status: null, firstAction: null };
    homeRefs = refs;
    const frag = document.createDocumentFragment();
    const status = el('p', 'sr-only');
    status.setAttribute('role', 'status');
    refs.status = status;
    frag.append(status);
    if (!d) {
      frag.append(homeEmpty(error ? 'Home could not be loaded: ' + String(error.message || error) : 'Loading…'));
    } else {
      const w = homeSection(refs, 'waiting', 'Waiting on you', d.waiting.length || null, true);
      if (!d.waiting.length) w.append(homeEmpty('Nothing is waiting on you.'));
      else {
        const ul = el('ul', 'home-list cards');
        for (const c of d.waiting) ul.append(c.kind === 'board' ? boardCard(c) : questionCard(c));
        w.append(ul);
        if (d.waiting_total > d.waiting.length) w.append(homeEmpty('And ' + (d.waiting_total - d.waiting.length) + ' more in your rooms.'));
      }
      frag.append(w);

      const ag = homeSection(refs, 'agents', 'Agents', d.agents_total ? d.agents_total : null, false);
      if (!d.agents || !d.agents.length) ag.append(homeEmpty('No agents in your rooms yet.'));
      else {
        ag.append(el('p', 'home-none agent-summary', agentSummary(d.agent_counts)));
        const ul = el('ul', 'home-list rows');
        for (const a of d.agents) ul.append(agentRow(a));
        ag.append(ul);
        if (d.agents_total > d.agents.length) ag.append(homeEmpty('And ' + (d.agents_total - d.agents.length) + ' more.'));
      }
      frag.append(ag);

      const dn = homeSection(refs, 'done', 'Done since you last looked', d.done.length ? d.done.length : null, false);
      if (d.done.length) {
        const seen = btn('btn home-act home-seen', 'Mark as seen');
        seen.addEventListener('click', async function () {
          try {
            await api('POST', '/api/home/seen', { at: d.now });
            d.done = [];
            homeSay('Marked as seen.');
            renderHome(null, true, 'seen-done');
          } catch (e) { homeSay('Could not mark as seen: ' + String(e.message || e)); }
        });
        seen.dataset.focus = 'seen-done';
        dn.firstChild.append(seen);
      }
      if (!d.done.length) dn.append(homeEmpty('Nothing new since you last looked.'));
      else {
        const ul = el('ul', 'home-list rows');
        for (const x of d.done) ul.append(doneRow(x));
        dn.append(ul);
      }
      frag.append(dn);

      const lv = homeSection(refs, 'live', 'Live now', d.live.length ? d.live.length : null, false);
      if (!d.live.length) lv.append(homeEmpty('No calls and no agents at work right now.'));
      else {
        const ul = el('ul', 'home-list rows');
        for (const x of d.live) ul.append(liveRow(x));
        lv.append(ul);
      }
      frag.append(lv);
    }
    const rm = homeSection(refs, 'rooms', 'Rooms', rooms.length, false);
    const ul = el('ul', 'home-list rows');
    for (const x of rooms) ul.append(roomRow(x.r, x.last));
    rm.append(ul);
    frag.append(rm);
    root.replaceChildren(frag);
    // the first control that answers a card, for where the keyboard goes when one is gone
    const first = root.querySelector ? root.querySelector('.home-card .home-act') : null;
    refs.firstAction = first;
    if (refs.focusNow) { refs.focusNow.focus(); return; }
    if (focused && root.querySelectorAll) {
      for (const n of root.querySelectorAll('[data-focus]')) {
        if (n.dataset.focus === focused) { n.focus(); break; }
      }
    }
  }

  async function openRoomRules() {
    const r = activeRoom();
    if (!r) return;
    const text = await openDialog({ kind: 'rules', title: 'Rules for ' + r.name,
      body: 'These add to switchboard’s seven fixed rules. Agents see them when they join, and once more after each edit.',
      initial: r.rules, action: 'Save rules' });
    if (text === null) return;
    try {
      const result = await api('PUT', '/api/rooms/' + encodeURIComponent(r.slug) + '/rules', { text: text });
      r.rules = result.rules;
    } catch (e) {
      await openDialog({ kind: 'notice', title: 'Rules not saved', body: String(e.message || e), action: 'Close' });
    }
  }

  // the room's own wake budget and hop limit (#131): the header's rate and loop-guard
  // limit, applied live; a /budget- or /hops-style notice and the updated chips arrive
  // over the websocket once the PUT succeeds (the same "room" frame those commands push)
  async function openRoomWake() {
    const r = activeRoom();
    if (!r) return;
    const s = r.settings || {};
    const answer = await openDialog({
      kind: 'wake', title: 'Wake settings for ' + r.name,
      body: 'What wakes the agents in this room. Both limits are off at 0.',
      initial: Object.assign({ budget_per_hour: s.budget_per_hour || 0, hop_limit: s.hop_limit || 0, quiet: s.quiet === true },
        // the room's cloud-agents switch, offered only while an admin has cloud agents on (§49.16)
        state.me && state.me.cloud_agents === true ? { cloud: s.cloud_agents === true } : {}),
      action: 'Save',
    });
    if (!answer) return;
    try {
      await api('PUT', '/api/rooms/' + encodeURIComponent(r.slug) + '/wake',
        { budget_per_hour: answer.budget_per_hour, hop_limit: answer.hop_limit });
      // only a change is sent, as the command a person would type, so the broker checks the role (§50.1)
      if (answer.quiet !== (s.quiet === true)) await submitText('/room quiet ' + (answer.quiet ? 'on' : 'off'));
      if (typeof answer.cloud === 'boolean' && answer.cloud !== (s.cloud_agents === true)) {
        await submitText('/room cloud ' + (answer.cloud ? 'on' : 'off'));
      }
    } catch (e) {
      await openDialog({ kind: 'notice', title: 'Wake settings not saved', body: String(e.message || e), action: 'Close' });
    }
  }

  // The six room actions a person may tick for the room's coordinator (§50.2, #976), in the broker's order
  // (``commands.COORDINATOR_ACTIONS``). Every box starts unticked; what each allows is said under it.
  const COORDINATOR_ACTIONS = [
    { key: 'quiet', label: 'Quiet', hint: 'Turn the room quiet or not, and quiet or unquiet one agent: /room quiet, /quiet, /unquiet.' },
    { key: 'boards', label: 'Boards', hint: 'Close any review board in this room, not only the ones it opened.' },
    { key: 'pins', label: 'Pins', hint: 'Pin and unpin messages that every agent that joins is shown: /pin, /unpin.' },
    { key: 'calls', label: 'Calls', hint: 'Start or leave this room’s call, and let agents speak in it: /meeting <link>, leave, voice on|off.' },
    { key: 'budget', label: 'Budget', hint: 'Set the wake budget and the loop guard, or turn them off: /budget, /hops.' },
    { key: 'members', label: 'Members', hint: 'Remove an agent that is not connected, so its seat is free: /remove. Never a person or a connected agent.' },
  ];

  // Name an agent the room's coordinator, change what it may do, or remove it. Typed as the command a person
  // would type, so the broker checks the role: only this signed-in browser can (§50.2).
  async function openCoordinator(m) {
    const r = activeRoom();
    if (!r) return;
    const answer = await openDialog({
      kind: 'coordinator', title: 'Coordinator: ' + m.name,
      body: 'Let ' + m.name + ' run the room actions you tick, with its own command tool. Each use shows in the room as “' +
        m.name + ' for you”. It can never touch approvals, permissions, tokens, admin settings or another room, and only you can change this.',
      actions: COORDINATOR_ACTIONS,
      initial: { actions: Array.isArray(m.coordinator) ? m.coordinator : [], current: Array.isArray(m.coordinator) },
      action: 'Save',
    });
    if (!answer) return;
    if (answer.remove) await submitText('/coordinator off');
    else await submitText('/coordinator ' + m.name + ' ' + (answer.actions.length ? answer.actions.join(',') : 'none'));
  }

  // Change picture (#1281, §29.12): the light and dark images of one agent, set from this room for all of them. Each
  // file is sent as soon as it is chosen, as in Settings; the dialog stays open, and the members and icons frames that
  // follow draw the change. An answer that comes after the dialog is gone touches no other dialog.
  async function openPicture(m) {
    const r = activeRoom();
    if (!r) return;
    const member = '/api/rooms/' + encodeURIComponent(r.slug) + '/members/' + encodeURIComponent(m.name);
    let detail, limits;
    try {
      [detail, limits] = await Promise.all([api('GET', member), api('GET', '/api/agent-icons').then(function (x) { return x.limits; })]);
    } catch (e) {
      pictureNotChanged(String(e.message || e));
      return;
    }
    function pictureNotChanged(why) {
      lookNotSaved('Picture of ' + m.name + ' in ' + r.name + ' not changed: ' + why, 'Picture not changed');
    }
    await openDialog({
      kind: 'picture', title: 'A picture for ' + m.name,
      body: 'Shown in every room this agent is in, instead of its colour and letters.'
        + (m.harness === 'cloud' ? ' A new agent on the same connection starts with it.' : ''),
      action: 'Close',
      build: function (form, stillHere) {
        const slots = el('div');
        const status = el('p', 'fine agent-icons-status');
        status.id = 'agent-picture-status';
        status.setAttribute('role', 'status');
        const error = el('p', 'app-dialog-error agent-icons-error');
        error.id = 'agent-picture-error';
        error.setAttribute('role', 'alert');
        const remove = btn('btn-danger', 'Remove picture');
        remove.id = 'app-dialog-picture-remove';
        let busy = false;
        const draw = function () {
          const look = lookOf(detail.member);
          const have = {};
          for (const i of detail.pictures || []) have[i.scheme] = i;
          slots.replaceChildren(iconSlots({
            have: have, name: m.name, busy: busy, ids: 'agent-picture', key: '',
            slot: look && look.picture ? 'p-' + look.picture : '', upload: upload,
          }));
          remove.disabled = busy || !(have.light || have.dark);
        };
        // one request at a time; focus ends on the button used, or on `then` when that one is off by now
        const run = async function (request, done, used, then) {
          busy = true;
          status.textContent = '';
          error.textContent = '';
          draw();
          try {
            await request();
            const now = await api('GET', member);
            await refreshAgentIcons();
            if (!stillHere()) return;
            detail = now;
            status.textContent = done;
          } catch (e) {
            const why = String(e.message || e);
            if (!stillHere()) { pictureNotChanged(why); return; }
            error.textContent = iconSentence(why);
          }
          busy = false;
          draw();
          const back = used();
          if (back && !back.disabled) back.focus();
          else then().focus();
        };
        const pick = function (scheme) { return form.querySelector('#agent-picture-upload-' + scheme); };
        function upload(scheme, input) {
          const file = input.files && input.files[0];
          input.value = '';  // the same file may be chosen again
          if (!file || busy) return;
          const big = tooBig(file, limits.bytes);
          if (big) { status.textContent = ''; error.textContent = big; return; }
          run(function () { return api('PUT', member + '/picture/' + scheme, null, file); },
            'Set the ' + scheme + ' image for ' + m.name + '.', function () { return pick(scheme); },
            function () { return pick('light'); });
        }
        remove.addEventListener('click', function () {
          if (busy) return;
          run(function () { return api('DELETE', member + '/picture'); },
            'Removed the picture of ' + m.name + '.', function () { return remove; },
            function () { return pick('light'); });
        });
        remove.type = 'button';
        draw();
        form.append(slots, status, error);
        return remove;
      },
    });
  }

  // Change look (#1281, §29.12): the colour and letters of one agent, set from this room for all of them. The dialog
  // saves for itself, so a refusal stays in it; the members frames that follow draw the change.
  async function openLook(m) {
    const r = activeRoom();
    if (!r) return;
    const member = '/api/rooms/' + encodeURIComponent(r.slug) + '/members/' + encodeURIComponent(m.name);
    const path = member + '/look';
    const shown = lookOf(m);
    const pictured = !!(shown && shown.picture);
    let current = shown;
    if (pictured) {  // the frames carry the picture in the look's place: the detail says what is under it
      try {
        current = lookOf({ look: (await api('GET', member)).own_look });
      } catch (e) {
        lookNotSaved('Look of ' + m.name + ' in ' + r.name + ' not opened: ' + String(e.message || e));
        return;
      }
    }
    const used = r.members.filter(function (x) { return x.name !== m.name; }).map(function (x) { return (lookOf(x) || {}).color; });
    await openDialog({
      kind: 'look', title: 'Look of ' + m.name, body: 'A colour and letters for its tile.',
      note: 'Shown in every room this agent is in.',
      agent: m,
      pictured: pictured,
      initial: current || { color: LOOK_COLORS.find(function (c) { return used.indexOf(c) < 0; }) || LOOK_COLORS[0], letters: lettersFor(m.name) },
      clearLabel: current ? 'Use the ' + harnessOf(avatarOf(m))[1] + ' icon' : null,
      save: function (look) { return look ? api('PUT', path, look) : api('DELETE', path); },
      lost: function (why) { lookNotSaved('Look of ' + m.name + ' in ' + r.name + ' not saved: ' + why); },
      action: 'Save',
    });
  }

  // A refusal that came after its dialog was closed: a line in the log, as other actions say theirs, or a
  // notice where no log is on screen (Home, Usage, a board).
  function lookNotSaved(text, title) {
    if ($('log').offsetParent !== null) renderLocal(text, true);
    else openDialog({ kind: 'notice', title: title || 'Look not changed', body: text, action: 'Close' });
  }

  // The room's hands-free call settings (§52.3). Only what changed is sent, as the commands a person would type.
  async function openRoomCalls() {
    const r = activeRoom();
    if (!r) return;
    const now = (r.settings && r.settings.hands_free) || {};
    const answer = await openDialog({
      kind: 'calls', title: 'Calls in ' + r.name,
      body: 'What every call in this room starts with, even when no call is live. Only a person can change this: an agent cannot.',
      initial: { voice: now.voice === true, listen: now.listen === true },
      action: 'Save',
    });
    if (!answer) return;
    for (const k of ['voice', 'listen']) {
      if (answer[k] !== (now[k] === true)) await submitText('/room ' + k + (answer[k] ? ' on' : ' off'));
    }
  }

  // the Welcome form's room name, without a leading '#'
  function welcomeName() {
    return String($('new-room-name').value || '').trim().replace(/^#+/, '');
  }

  function updateWelcome() {
    const name = welcomeName() || 'build';
    $('create-build').textContent = 'Create #' + name;
    $('join-preview').textContent = 'join switchboard room #' + name;
  }

  // Esc closes the topmost thing: a native dialog, catch-up menu, composer popover, a sheet,
  // the narrow drawer or sheet, then the Inspector. Focus goes back to what opened it.
  function onEscape() {
    if ($('app-dialog').open || $('confirm-dialog').open || document.querySelector('.picture-view[open]')) return;
    if (state.searchOn) {  // Esc clears the box and goes back to the page under it
      closeSearch(false);
      noteShown();  // the page under it is on screen again: the room's log, unless the whiteboard covers it
      updateTitle();
      searchFocusBack();
      return;
    }
    if (moreOpen()) {  // the phone's More sheet: closed, and the keyboard back on its button
      setMore(false);
      $('room-more').focus();
      return;
    }
    if (roomMenuOpen()) {  // the room's menu (§63): closed, and the keyboard back on its button
      setRoomMenu(false);
      $('room-menu-btn').focus();
      return;
    }
    const ui = state.inspUi;
    if (state.inspect && ui && ui.menu) return setMenu(false);
    if (state.pop) {
      closePop();
      $('input').focus();
      return;
    }
    if (talk && talk.stop()) return;  // the microphone, the writing or the reading ends
    // in the composer, with a draft a catch-up entry replaced: Esc puts the draft back
    if (state.draft && document.activeElement === $('input') && restoreDraft()) return;
    for (const id of SHEETS) {
      if (!$(id).classList.contains('hidden')) return closeSheet(id);
    }
    const app = $('app');
    if (app.classList.contains('nav-open')) {
      setNav(false);
      $('rooms-toggle').focus();
      return;
    }
    if (app.classList.contains('sheet-open')) {
      setSheet(false);
      (phone() ? $('buddy-toggle') : $('pane-toggle')).focus();
      return;
    }
    if (state.inspect) closeInspector(true);
  }

  // ------------------------------------------------------- files waiting to be sent (§53, #1266)
  // A pasted, picked or dropped file waits in the box until Send, a picture as itself. Nothing leaves this
  // device before that. The words and the files are one message, so an agent is woken once, with both.
  const HELD_MAX = 10;  // files.py, MESSAGE_FILES_MAX

  function holdFiles(files) {
    if (!activeRoom()) return;
    for (const file of files) {
      if (state.held.length >= HELD_MAX) {
        renderLocal('A message takes at most ' + HELD_MAX + ' files.', true);
        break;
      }
      const h = { file: file, name: file.name, node: null, up: null, path: '', sending: false };
      h.node = heldItem(h);
      state.held.push(h);
      $('held').append(h.node);
    }
    syncHeld();
    $('input').focus();
  }

  function heldItem(h) {
    const li = el('li', 'held-item');
    const chip = el('span', 'held-file');
    const size = window.SBMarkdown.shownSize(String(h.file.size));
    chip.append(el('span', 'held-name', h.name), el('span', 'held-size', size));
    chip.title = h.name;
    const drop = btn('icon-btn held-drop', null);
    drop.title = 'Remove';
    drop.setAttribute('aria-label', 'Remove ' + h.name);
    drop.append(icon('close'));
    drop.addEventListener('click', function () {
      if (h.sending) return;
      dropHeld([h]);
      $('input').focus();
    });
    li.append(chip, drop);
    if (pictures && /^image\//.test(h.file.type)) {
      pictures.preview(h.file, h.name).then(function (b) { chip.replaceWith(b); }, function () {});  // or its name
    }
    return li;
  }

  function dropHeld(gone) {
    state.held = state.held.filter(function (h) { return !gone.includes(h); });
    for (const h of gone) h.node.remove();
    syncHeld();
  }

  function markSending(items, on) {
    for (const h of items) {
      h.sending = on;
      h.node.classList.toggle('sending', on);
      h.node.querySelector('.held-drop').disabled = on;
    }
    syncHeld();
  }

  function syncHeld() {
    $('held').classList.toggle('hidden', !state.held.length);
    syncSend();
  }

  // The files go up when their message's turn comes. One that is up already is not sent twice: a message
  // that failed is tried again with the same upload. A conflict is an upload that is gone, or that was sent
  // (the reply was lost, and the error names the message): the next Send, if there is one, uploads it anew.
  async function postSay(path, body, opts) {
    const items = opts && opts.files || [];
    for (const h of items) {
      if (h.up && h.path === path) continue;
      h.up = await api('POST', path + '/files', null, h.file);
      h.path = path;
    }
    if (items.length) body.files = items.map(function (h) { return h.up.id; });
    try {
      return await api('POST', path + '/say', body);
    } catch (e) {
      if (e.status === 409) for (const h of items) h.up = null;
      throw e;
    }
  }

  // A browser names a screenshot or a copied picture image.png: those get a name that tells them
  // apart (local time). A picture file copied from a folder keeps its own name,
  // unless that is image.png too: the two look the same here.
  function pastedName(file) {
    const m = /^image\.([a-z0-9]+)$/i.exec(file.name);
    if (file.name && !m) return file.name;
    const d = new Date();
    const p = function (n) { return String(n).padStart(2, '0'); };
    return 'pasted-' + d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate())
      + '-' + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()) + '.' + (m ? m[1].toLowerCase() : 'png');
  }

  function bindInput() {
    const input = $('input');
    state.sendQueue = Promise.resolve();  // sends go out one at a time, in order
    $('composer').addEventListener('submit', function (ev) {
      ev.preventDefault();
      const text = input.value.replace(/\s+$/, '');
      const command = text[0] === '/' && text[1] !== '/';  // a command takes no file: they wait for a message
      const files = command ? [] : state.held.filter(function (h) { return !h.sending; });
      if (!text.trim() && !files.length) return;
      input.value = '';
      input.rows = 1;
      markSending(files, true);
      renderComposerMentions();
      closePop();
      // a draft that a catch-up entry replaced comes back once this command has gone out
      const draft = text[0] === '/' ? state.draft : null;
      if (draft) state.draft = null;
      const spoken = state.spoken;
      state.spoken = false;
      const prefs = (state.me || {}).preferences || {};
      state.aloud = spoken && prefs.read_aloud !== false ? state.active : null;
      if (talk && state.aloud) talk.unlock();  // in the tap itself: an iPhone lets a page speak only after one
      else if (talk) talk.hush();
      submitText(text, { files: files, room: activeRoom() }).then(function (ok) {
        if (ok) dropHeld(files);
        else markSending(files, false);  // a failed message gives its files back too
        // Give a failed message back. The next one may be half written by now: the words of files go above it,
        // or the files would go out with words that aren't theirs.
        const next = input.value;
        if (!ok && (!next || files.length)) {
          const after = next.length - input.selectionEnd;
          input.value = text && next ? text + '\n' + next : text || next;
          if (next) input.setSelectionRange(input.value.length - after, input.value.length - after);
          else state.spoken = spoken;
          autoGrow();
          renderComposerMentions();
          if (draft && !state.draft) state.draft = draft;  // and keep the draft for the retry
        } else if (draft && !state.draft) {
          state.draft = draft;
          // back in the composer, unless something new was typed meanwhile: then it waits for
          // Esc or the next command
          if (!input.value) restoreDraft();
        }
      });
      // after a spoken message a phone's keyboard would only cover the reply: the next tap is to talk again
      (spoken && talk && byTouch() ? $('talk-btn') : input).focus();
    });
    input.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') state.mentionIntent = false;
      // the popover (palette or mentions) takes the keys first
      if (state.pop) {
        if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
          ev.preventDefault();
          movePop(ev.key === 'ArrowDown' ? 1 : -1);
          return;
        }
        if (ev.key === 'Tab' || (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing)) {
          ev.preventDefault();
          choosePop();
          return;
        }
        if (ev.key === 'Escape') {
          ev.preventDefault();
          if (typeof ev.stopPropagation === 'function') ev.stopPropagation();
          closePop();
          return;
        }
      }
      if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        $('composer').requestSubmit();
      }
    });
    input.addEventListener('input', function () {
      if (!input.value) state.spoken = false;
      autoGrow();
      updatePopover();
      renderComposerMentions();
    });
    // While composing with an IME, #input.composing (style.css) shows the real (native) text
    // instead of the transparent one, since the mirror won't be rebuilt until it's final; the
    // 'input' events most browsers fire mid-composition still keep autoGrow and the popover
    // current either way.
    input.addEventListener('compositionstart', function () { input.classList.add('composing'); });
    input.addEventListener('compositionend', function () {
      input.classList.remove('composing');
      renderComposerMentions();
    });
    // The mirror has no scrollbar of its own (style.css: overflow: hidden) so it never drifts
    // out of sync on its own; it only needs to follow #input's when that one scrolls.
    input.addEventListener('scroll', function () { $('input-mirror').scrollTop = input.scrollTop; });
    input.addEventListener('click', updatePopover);
    input.addEventListener('blur', function () { state.mentionIntent = false; closePop(); });
    $('cmd-btn').addEventListener('click', function () {
      if (!input.value) input.value = '/';
      input.focus();
      updatePopover();
      renderComposerMentions();
    });
    if (talk) talk.bind({
      text: saidWords,
      fail: function (why) { renderLocal(why, true); },
      stopped: function () { state.aloud = null; },
    });
    $('attach-btn').addEventListener('click', function () { $('attach-file').click(); });
    $('attach-file').addEventListener('change', function () {
      const picked = Array.from($('attach-file').files || []);
      $('attach-file').value = '';
      if (picked.length) holdFiles(picked);
    });
    // A picture on the clipboard waits in the box like a dropped file (#1225, #1266). Text wins: a
    // spreadsheet's cells carry a picture of themselves, and the text is what was meant. Text that is only
    // the picture file's own name (a file copied from a folder) is not text. Other files are left
    // alone. The draft in the box is not touched.
    input.addEventListener('paste', function (ev) {
      const cd = ev.clipboardData;
      const pics = cd ? Array.from(cd.files).filter(function (f) { return /^image\//.test(f.type); }) : [];
      if (!pics.length) return;
      const text = cd.getData('text/plain');
      if (text && text !== pics[0].name) return;
      ev.preventDefault();
      holdFiles(pics.map(function (pic) { return new File([pic], pastedName(pic), { type: pic.type }); }));
    });
    ['log', 'composer'].forEach(function (id) {
      const zone = $(id);
      zone.addEventListener('dragover', function (ev) {
        const types = ev.dataTransfer && ev.dataTransfer.types;
        if (!types || !Array.prototype.includes.call(types, 'Files')) return;
        ev.preventDefault();
        zone.classList.add('drop-target');
      });
      zone.addEventListener('dragleave', function () { zone.classList.remove('drop-target'); });
      zone.addEventListener('drop', function (ev) {
        ev.preventDefault();
        zone.classList.remove('drop-target');
        const dropped = Array.from(ev.dataTransfer && ev.dataTransfer.files || []);
        if (dropped.length) holdFiles(dropped);
      });
    });
    $('mention-btn').addEventListener('click', function () {
      const v = String(input.value);
      const at = typeof input.selectionStart === 'number' ? input.selectionStart : v.length;
      const before = v.slice(0, at);
      const ins = (before && !/[\s(]$/.test(before) ? ' ' : '') + '@';
      input.value = before + ins + v.slice(at);
      input.focus();
      if (typeof input.setSelectionRange === 'function') input.setSelectionRange(at + ins.length, at + ins.length);
      updatePopover();
      renderComposerMentions();
    });

    $('new-room').addEventListener('click', async function () {
      const answer = await openDialog({ kind: 'room', title: 'New room', action: 'Create room' });
      if (answer && typeof answer === 'object') createRoom(answer.name, answer.private);
      else if (answer) createRoom(answer);
    });
    // first run: the Welcome form creates the room named in its field ("Create #build" by default)
    $('create-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      const name = welcomeName();
      if (!name) {
        $('new-room-name').focus();
        return;
      }
      createRoom('#' + name);
    });
    $('new-room-name').addEventListener('input', updateWelcome);
    $('copy-join').addEventListener('click', function () {
      // only the label changes: textContent on the button itself would drop its copy icon
      const b = $('copy-join');
      const lbl = b.querySelector('span');
      clipboardWrite($('join-line').textContent).then(function () {
        lbl.textContent = 'Copied';
        setTimeout(function () { lbl.textContent = 'Copy'; }, COPIED_MS);
      }, function () {
        copyFailed(b, $('join-line'), lbl);
        setTimeout(function () {
          lbl.textContent = 'Copy';
          b.classList.remove('copy-failed');
          unsetAttr(b, 'aria-label');
          b.title = '';
        }, 2 * COPIED_MS);
      });
    });

    $('me-settings').addEventListener('click', function () { openSettings(); });
    $('open-people').addEventListener('click', openPeople);
    $('people-close').addEventListener('click', function () { closeSheet('people-panel'); });
    $('closed-rooms').addEventListener('click', openClosed);
    $('closed-close').addEventListener('click', function () { closeSheet('closed-panel'); });

    $('pause-toggle').addEventListener('click', function () {
      const r = activeRoom();
      if (r) submitText(r.settings && r.settings.paused ? '/resume' : '/pause');
    });
    $('meeting-leave').addEventListener('click', function () {
      submitText('/meeting leave');
      $('input').focus();
    });
    // the same commands a person can type, so the broker checks them the same way (§52)
    $('meeting-voice').addEventListener('click', function () {
      const on = this.getAttribute('aria-checked') === 'true';
      submitText('/meeting voice ' + (on ? 'off' : 'on'));
    });
    $('meeting-snapshot').addEventListener('click', function () {
      submitText('/meeting snapshot');
    });
    $('meeting-share-stop').addEventListener('click', function () {
      submitText('/meeting share stop');
    });
    $('room-rules').addEventListener('click', openRoomRules);
    $('room-more').addEventListener('click', function () { setMore(!moreOpen()); });
    $('more-list').addEventListener('keydown', moreKey);
    $('room-menu-btn').addEventListener('click', function () { setRoomMenu(!roomMenuOpen()); });
    $('preview-join').addEventListener('click', joinRoom);
    $('room-wake').addEventListener('click', openRoomWake);
    $('room-calls').addEventListener('click', openRoomCalls);
    if (roomTitleButton) roomTitleButton.addEventListener('click', openRoomRename);
    $('past-boards-toggle').addEventListener('click', function () {
      const room = activeRoom();
      if (!room) return;
      closeWhiteboard();
      state.boardOpen = false;
      state.boardSel = null;
      state.pastBoards = state.pastBoards ? null : { room: room, generation: 0 };
      renderBoard();
      if (state.pastBoards) loadPastBoards(state.pastBoards);
    });
    $('board-toggle').addEventListener('click', function () {
      closeWhiteboard();
      state.pastBoards = null;
      state.boardOpen = !state.boardOpen;
      if (!state.boardOpen && activeRoom()) activeRoom().boardWanted = false;
      state.boardSel = null;
      renderBoard();
      if (state.boardOpen) loadBoard(activeRoom());  // recheck a fix's 24-hour deadline
    });
    $('focus-toggle').addEventListener('click', function () { setFocusMode(!state.focusMode); });
    $('pane-toggle').addEventListener('click', togglePane);
    $('st-approvals').addEventListener('click', function () {
      const r = activeRoom();
      if (!r) return;
      const flagged = r.members.find(function (m) { return m.approval_mode === 'bypass' || m.approval_mode === 'unknown'; });
      if (!flagged) return;
      if (state.inspect) closeInspector(false);
      showPane();
      const row = state.rowRefs.get(flagged.name);
      if (row) { row.scrollIntoView({ block: 'center' }); row.focus(); }
    });
    $('buddy-toggle').addEventListener('click', function () {
      const open = !$('app').classList.contains('sheet-open');
      setSheet(open);
      // at 760 px and below the sheet is a modal dialog: focus moves into it (setOverlay makes
      // the page behind inert, so focus left on the pill would have nowhere to go)
      if (open) focusPaneStart();
    });
    $('rooms-toggle').addEventListener('click', function () { setNav(!$('app').classList.contains('nav-open')); });
    // The scrim closes the drawer or sheet it covers for. Clicking it already moved focus to
    // <body>, so focus goes to the toggle that opens what was closed, as Esc does.
    $('scrim').addEventListener('click', function () {
      const app = $('app');
      const nav = app.classList.contains('nav-open');
      const sheet = app.classList.contains('sheet-open');
      const more = moreOpen();
      setMore(false);
      setNav(false);
      setSheet(false);
      if (more) $('room-more').focus();
      else if (nav) $('rooms-toggle').focus();
      else if (sheet) (phone() ? $('buddy-toggle') : $('pane-toggle')).focus();
    });
    $('insp-back').addEventListener('click', function () { closeInspector(true); });

    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') onEscape();
      else if (ev.key === '/' && !ev.ctrlKey && !ev.metaKey && !ev.altKey && !ev.isComposing &&
          !typingTarget(ev.target) && !$('app-dialog').open && !$('confirm-dialog').open) {
        ev.preventDefault();  // "/" focuses the search box, unless a field has it (the composer's own "/" is a command)
        focusSearch();
      }
    });
    // a click outside the room's menu closes it (§63)
    document.addEventListener('click', function (ev) {
      const t = ev.target;
      if (!roomMenuOpen() || (t && typeof t.closest === 'function' && t.closest('#room-menu-wrap'))) return;
      setRoomMenu(false);
    });
    // a click outside the catch-up menu closes it (click-driven: closest is fine here)
    document.addEventListener('click', function (ev) {
      const ui = state.inspUi;
      if (!state.inspect || !ui || !ui.menu) return;
      const t = ev.target;
      if (t && typeof t.closest === 'function' && t.closest('#catchup-menu, #insp-catchup')) return;
      ui.menu = false;
      renderInspector();
    });
    if (typeof window.addEventListener === 'function') window.addEventListener('resize', setOverlay);
    // the line under the room's name and the message box's hint are shorter on a phone: redraw both when the
    // window crosses 760 px, as turning a phone does
    let wasPhone = phone();
    if (typeof window.addEventListener === 'function') {
      window.addEventListener('resize', function () {
        if (phone() !== wasPhone) { wasPhone = phone(); updateTitle(); composerPlaceholder(); }
      });
    }
    // the divider's limits follow the window (#343)
    if (typeof window.addEventListener === 'function') window.addEventListener('resize', syncBoardDivider);
    setPaneView(false);
    setOverlay();
    updateWelcome();
  }

  // ------------------------------------------------------------ search (#724, DESIGN.md §58)
  // A box at the top of the sidebar, and a page of results in place of the log (#app.search-open, as Home
  // is). The broker searches only the rooms this person can see and answers each hit with a snippet and
  // highlight offsets; this draws the snippet with textContent and <mark> elements it makes itself. Opening a
  // hit loads the messages around it (GET /api/rooms/{slug}/messages?around=) and shows them in the room, with
  // a banner to go back to the results or jump to the latest. A closed hit first asks to Reopen (#736).
  const SEARCH_WAIT_MS = 250;        // after the last key, before asking
  const SEARCH_GROUP_SHOW = 2;       // hits a room's group shows before "N more in #room"
  const SEARCH_PATH = 'M7 2.5a4.5 4.5 0 1 1 0 9 4.5 4.5 0 0 1 0-9ZM10.5 10.5 14 14';
  const SEARCH_TIMES = [['any', 'Any time'], ['today', 'Today'], ['week', 'This week'], ['month', 'This month']];

  function freshSearch() {
    return {
      q: '', room: '', from: '', time: 'any', calls: true,
      hits: [], total: null, capped: false, next: null, rooms: null,   // the last answer
      ran: null,         // the query string that answer was for
      loading: false, error: '', seq: 0, timer: null, retry: null,
      sel: 0,            // the hit Enter opens, in the page's order
      expanded: new Set(),  // groups shown whole
      chips: null,       // { room, from, time, calls } nodes, built once
    };
  }
  state.search = freshSearch();
  state.searchOn = false;
  state.searchKept = false;   // the results are kept while a hit's room is open, for "Back to results"
  state.around = null;        // { room, id, msgs }: the active room shown around a search result

  function searchBoxes() { return [$('search-input'), $('search-page-input')]; }

  // A time filter as the broker's `since`: calendar day, week (from Monday) or month, in this browser's time.
  function searchSince(time) {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    if (time === 'today') return d.getTime() / 1000;
    if (time === 'week') { d.setDate(d.getDate() - ((d.getDay() + 6) % 7)); return d.getTime() / 1000; }
    if (time === 'month') { d.setDate(1); return d.getTime() / 1000; }
    return null;
  }

  function searchStatusText() {
    const s = state.search;
    const q = s.q.trim();
    if (!q) return 'Type to search your rooms';
    if (s.error) return s.error;
    if (s.loading && s.ran === null) return 'Searching…';
    if (s.total === null) return '';
    if (s.total === 0) return 'No messages match “' + q + '”';
    return (s.capped ? s.total + '+ messages' : plural(s.total, 'message', 'messages')) +
      (s.total === 1 && !s.capped ? ' matches “' : ' match “') + q + '”';
  }

  function openSearch() {
    if (state.searchOn) return;
    closePop();
    if (state.inspect) closeInspector(false);
    // Search lies over the log first, so the All drawn under it is not on screen (§64.4)
    state.searchOn = true;
    if (state.filter) leaveFilter(false);  // Search returns to All, not to a filtered log (#914, §64.4)
    $('app').classList.add('search-open');
    $('app').classList.remove('sheet-open');
    $('search').classList.remove('hidden');
    buildSearchChips();
    renderSearch();
  }

  // Leave the Search page. The box is emptied (it only ever shows what the page shows); `keep` holds the results
  // for "Back to results" and otherwise they are dropped, filters and all.
  function closeSearch(keep) {
    if (!state.searchOn && !state.searchKept) return;
    const was = state.searchOn;
    state.searchOn = false;
    $('app').classList.remove('search-open');
    $('search').classList.add('hidden');
    clearTimeout(state.search.timer);
    state.search.timer = null;
    state.search.seq += 1;  // an answer still on its way is not drawn
    for (const b of searchBoxes()) b.value = '';
    if (keep) state.searchKept = true;
    else resetSearch();
    if (was) updateTitle();
  }

  function resetSearch() {
    const old = state.search;
    clearTimeout(old.timer);
    clearTimeout(old.retry);
    const next = freshSearch();
    next.chips = old.chips;  // the filter controls stay built
    next.seq = old.seq + 1;
    state.search = next;
    state.searchKept = false;
    if (next.chips) syncSearchChips();
  }

  function searchFocusBack() {
    if (state.active) $('input').focus();
    else if (state.usage) $('usage').focus();
    else if (state.home) $('home').focus();
  }

  function scheduleSearch(now) {
    const s = state.search;
    clearTimeout(s.timer);
    clearTimeout(s.retry);
    s.timer = null;
    if (now) runSearch(false);
    else s.timer = setTimeout(function () { s.timer = null; runSearch(false); }, SEARCH_WAIT_MS);
  }

  async function runSearch(more) {
    const s = state.search;
    const q = s.q.trim();
    const seq = ++s.seq;
    s.error = '';
    if (!q) {
      s.hits = []; s.total = null; s.next = null; s.ran = null; s.loading = false;
      renderSearch();
      return;
    }
    s.loading = true;
    renderSearch();
    const p = new URLSearchParams();
    p.set('q', q);
    if (s.room) p.set('room', s.room);
    if (s.from) p.set('from', s.from);
    const since = searchSince(s.time);
    if (since !== null) p.set('since', String(since));
    if (!s.calls) p.set('calls', '0');
    if (more && s.next) p.set('before', String(s.next));
    let data;
    try {
      data = await api('GET', '/api/search?' + p.toString());
    } catch (e) {
      if (seq !== s.seq) return;
      s.loading = false;
      s.error = e.status === 429 ? 'Searching too fast: trying again in a moment' : 'Search failed: ' + String(e.message || e);
      if (e.status === 429) s.retry = setTimeout(function () { runSearch(false); }, 4000);
      renderSearch();
      return;
    }
    if (seq !== s.seq) return;
    s.loading = false;
    s.hits = more ? s.hits.concat(data.hits) : data.hits;
    if (!more) {
      s.total = data.total;
      s.capped = !!data.capped;
      s.sel = 0;
      s.expanded = new Set();
    }
    s.rooms = data.rooms;
    s.next = data.next || null;
    s.ran = q;
    renderSearch();
    const live = $('search-live');
    live.textContent = searchStatusText();
  }

  // ---- the filter chips: native selects, so the keyboard, a phone's picker and a screen reader work as
  // they do everywhere, and one toggle for calls
  function searchNames() {
    const seen = new Map();
    const add = function (n) { if (typeof n === 'string' && n) seen.set(n.toLowerCase(), n); };
    if (state.me) add(state.me.human);
    for (const n of state.everyone) add(n);
    for (const r of state.rooms.values()) for (const m of r.members) add(m.name);
    for (const h of state.search.hits) add(h.from);
    return Array.from(seen.values()).sort(function (a, b) { return a.toLowerCase() < b.toLowerCase() ? -1 : 1; });
  }

  function fillSelect(sel, options, value) {
    const sig = JSON.stringify(options);
    if (sel.dataset.sig !== sig && !(document.activeElement === sel)) {
      sel.replaceChildren();
      for (const o of options) {
        const opt = el('option', null, o[1]);
        opt.value = o[0];
        sel.append(opt);
      }
      sel.dataset.sig = sig;
    }
    sel.value = value;
    if (sel.value !== value && !options.some(function (o) { return o[0] === value; })) sel.value = options[0][0];
  }

  function buildSearchChips() {
    const s = state.search;
    if (!s.chips) {
      const box = $('search-chips');
      const make = function (label, key) {
        const wrap = el('label', 'search-chip');
        wrap.append(el('span', 'sr-only', label));
        const sel = el('select');
        sel.dataset.focus = 'search-' + key;
        sel.addEventListener('change', function () {
          const st = state.search;
          st[key] = sel.value;
          syncSearchChips();
          scheduleSearch(true);
        });
        wrap.append(sel);
        box.append(wrap);
        return sel;
      };
      const calls = btn('search-chip search-chip-toggle');
      calls.dataset.focus = 'search-calls';
      calls.addEventListener('click', function () {
        state.search.calls = !state.search.calls;
        syncSearchChips();
        scheduleSearch(true);
      });
      s.chips = { room: make('Room', 'room'), from: make('From', 'from'), time: make('Time', 'time'), calls: calls };
      box.append(calls);
    }
    syncSearchChips();
  }

  function syncSearchChips() {
    const s = state.search;
    const c = s.chips;
    if (!c) return;
    const rooms = s.rooms || Array.from(state.rooms.values()).sort(function (a, b) { return a.name < b.name ? -1 : 1; });
    fillSelect(c.room, [['', 'Any room']].concat(rooms.map(function (r) {
      return [r.slug, r.name.replace(/^#/, '') + (r.closed ? ' (closed)' : '')];
    })), s.room);
    fillSelect(c.from, [['', 'Anyone']].concat(searchNames().map(function (n) { return [n, n]; })), s.from);
    fillSelect(c.time, SEARCH_TIMES, s.time);
    c.calls.textContent = s.calls ? 'Calls too ✓' : 'Calls off';
    c.calls.setAttribute('aria-pressed', String(s.calls));
    c.room.parentNode.classList.toggle('on', !!s.room);
    c.from.parentNode.classList.toggle('on', !!s.from);
    c.time.parentNode.classList.toggle('on', s.time !== 'any');
    c.calls.classList.toggle('on', !s.calls);
  }

  // ---- the results
  function hitTime(ts) {
    return new Date(ts * 1000).toLocaleString(undefined,
      { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  }

  // The snippet's text with its highlight ranges (UTF-16 offsets, so string slices land right). A range that is
  // out of order or past the end is skipped: the broker's answer is a claim, and the worst a bad one does here
  // is highlight nothing.
  function snippetNode(sn) {
    const out = el('span', 'search-hit-text');
    const text = String((sn && sn.text) || '');
    let pos = 0;
    for (const r of (sn && Array.isArray(sn.marks) ? sn.marks : [])) {
      const a = r[0];
      const b = r[1];
      if (!Number.isInteger(a) || !Number.isInteger(b) || a < pos || b <= a || b > text.length) continue;
      if (a > pos) out.append(text.slice(pos, a));
      out.append(el('mark', null, text.slice(a, b)));
      pos = b;
    }
    if (pos < text.length) out.append(text.slice(pos));
    return out;
  }

  function hitButton(h, index) {
    const b = btn('search-hit');
    b.dataset.index = String(index);
    b.dataset.id = String(h.id);
    b.dataset.focus = 'hit-' + h.id;
    const head = el('span', 'search-hit-head');
    head.append(el('span', 'search-hit-name', h.from));
    head.append(el('span', 'search-hit-kind',
      h.call ? 'on the call' : h.kind === 'agent' ? 'agent' + (h.harness ? ' · ' + h.harness : '') : 'person'));
    const t = el('span', 'search-hit-time', hitTime(h.ts));
    t.title = new Date(h.ts * 1000).toLocaleString();
    if (h.closed) head.append(el('span', 'search-closed', 'closed'));
    head.append(t);
    b.append(head, snippetNode(h.snippet));
    b.setAttribute('aria-label', h.from + ' in ' + h.room + (h.closed ? ' (closed)' : '') + (h.call ? ' (call)' : '') + ', ' + hitTime(h.ts));
    b.addEventListener('click', function () { openHit(index); });
    return b;
  }

  function renderSearch() {
    if (!state.searchOn) return;
    const s = state.search;
    const root = $('search-results');
    const focused = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.focus : null;
    root.replaceChildren();
    syncSearchChips();
    $('search-live').textContent = '';
    updateTitle();
    const note = function (text, cls) {
      const p = el('p', 'search-none' + (cls ? ' ' + cls : ''), text);
      root.append(p);
    };
    if (!s.q.trim()) note('Type a word or a “quoted phrase” to search what was said in your rooms and on their calls.');
    else if (s.error && !s.hits.length) note(s.error, 'error');
    else if (s.loading && s.ran === null) note('Searching…');
    else if (s.ran !== null && !s.hits.length) note('No messages match “' + s.ran + '”. Try fewer words, or widen the filters.');
    const groups = new Map();
    s.hits.forEach(function (h, i) {
      const key = h.slug + (h.call ? '|call' : '');
      if (!groups.has(key)) groups.set(key, { key: key, hit: h, items: [] });
      groups.get(key).items.push([h, i]);
    });
    for (const g of groups.values()) {
      const head = el('h3', 'search-group-h', '# ' + g.hit.room.replace(/^#/, ''));
      if (g.hit.call) head.append(el('span', 'search-call', ' · call'));
      root.append(head);
      const ul = el('ul', 'search-list');
      const whole = g.items.length <= SEARCH_GROUP_SHOW + 1 || s.expanded.has(g.key);
      const shown = whole ? g.items : g.items.slice(0, SEARCH_GROUP_SHOW);
      for (const pair of shown) {
        const li = el('li');
        li.append(hitButton(pair[0], pair[1]));
        ul.append(li);
      }
      root.append(ul);
      if (!whole) {
        const more = btn('search-more', (g.items.length - shown.length) + ' more in ' + g.hit.room + (g.hit.call ? ' (call)' : ''));
        more.dataset.focus = 'more-' + g.key;
        more.addEventListener('click', function () {
          s.expanded.add(g.key);
          renderSearch();
        });
        root.append(more);
      }
    }
    if (s.next) {
      const load = btn('search-load', s.loading ? 'Loading…' : 'Show older matches');
      load.dataset.focus = 'search-load';
      load.disabled = s.loading;
      load.addEventListener('click', function () { runSearch(true); });
      root.append(load);
    }
    markSearchSel();
    if (focused) {
      const again = Array.from(root.querySelectorAll('[data-focus]')).find(function (n) { return n.dataset.focus === focused; });
      if (again) again.focus();
    }
  }

  function hitButtons() { return Array.from($('search-results').querySelectorAll('.search-hit')); }

  // the hit Enter would open rings while a search box has the focus
  function markSearchSel() {
    const inBox = searchBoxes().indexOf(document.activeElement) >= 0;
    const btns = hitButtons();
    btns.forEach(function (b) { b.classList.toggle('sel', inBox && Number(b.dataset.index) === state.search.sel); });
  }

  function moveSearchSel(delta, fromHit) {
    const btns = hitButtons();
    if (!btns.length) return;
    const s = state.search;
    let at = btns.findIndex(function (b) { return Number(b.dataset.index) === s.sel; });
    if (at < 0) at = 0;
    if (fromHit && at + delta < 0) {  // up from the first hit: back to the box
      (searchBoxes().find(function (b) { return b.offsetParent !== null; }) || $('search-input')).focus();
      return;
    }
    at = Math.max(0, Math.min(btns.length - 1, at + delta));
    s.sel = Number(btns[at].dataset.index);
    markSearchSel();
    if (fromHit) btns[at].focus();  // arrows on a hit move the focus; from the box they move the ring only
    else if (typeof btns[at].scrollIntoView === 'function') btns[at].scrollIntoView({ block: 'nearest' });
  }

  // ---- opening a result: the room around it, with a way back
  async function openHit(index) {
    const s = state.search;
    const h = s.hits[index];
    if (!h) return;
    if (h.closed) {
      if (!await confirmDialog('Reopen ' + h.room + '?',
        'This room is closed. Reopen it to read the conversation around this message. Its agents are not brought back: each joins again only when its person asks.',
        'Reopen', false)) return;
      if (state.search !== s || !state.searchOn) return;
      try {
        const res = await api('POST', '/api/closed-rooms/' + encodeURIComponent(String(h.room_id)) + '/reopen', {});
        await loadRooms();
        // Back to results keeps this page, so update every hit and the selected filter for this room.
        const oldSlug = h.slug;
        for (const hit of s.hits) {
          if (hit.room_id === h.room_id) { hit.closed = false; hit.slug = res.room.slug; hit.room = res.room.name; }
        }
        for (const room of s.rooms || []) {
          if (room.id === h.room_id) { room.closed = false; room.slug = res.room.slug; room.name = res.room.name; }
        }
        if (s.rooms) s.rooms.sort(function (a, b) { return Number(a.closed) - Number(b.closed) || a.name.localeCompare(b.name); });
        if (s.room === oldSlug) s.room = res.room.slug;
      } catch (e) {
        s.error = 'Could not reopen that room: ' + String(e.message || e);
        renderSearch();
        return;
      }
    }
    const r = state.rooms.get(h.room);
    if (!r || (h.room_id && r.id !== h.room_id)) {
      s.error = h.room + ' is not open any more';
      renderSearch();
      return;
    }
    let data;
    try {
      data = await api('GET', '/api/rooms/' + encodeURIComponent(h.slug) + '/messages?around=' + h.id);
    } catch (e) {
      s.error = 'Could not open that message: ' + String(e.message || e);
      renderSearch();
      return;
    }
    s.sel = index;
    if (state.home) leaveHome();
    closeSearch(true);
    selectRoom(h.room, { room: h.room, id: h.id, msgs: data.messages });
    focusAroundTarget();
  }

  function focusAroundTarget() {
    const a = state.around;
    if (!a) return;
    const row = $('log').querySelector('[data-id="' + String(Number(a.id)) + '"]');
    if (!row) return;
    row.classList.add('search-target');
    row.tabIndex = -1;
    if (typeof row.scrollIntoView === 'function') row.scrollIntoView({ block: 'center' });
    row.focus({ preventScroll: true });
  }

  // Called by renderLog: the banner shows while the active room is the one shown around a result
  function syncAround() {
    const a = state.around;
    if (a && a.room !== state.active) state.around = null;
    const on = !!state.around;
    $('banner-around').classList.toggle('hidden', !on);
    $('around-back').classList.toggle('hidden', !state.searchKept);
  }

  // Back to the live log of the active room (the person asked for the latest, or posted, or left)
  function exitAround(keepResults) {
    if (!state.around) return;
    state.around = null;
    if (!keepResults) resetSearch();
    renderLog();
    const r = activeRoom();
    if (r) {
      r.unread = 0;
      r.quiet = false;
      markRoomSeen(r, true);
      renderTabs();
    }
  }

  function backToResults() {
    if (!state.around) return;
    const s = state.search;
    exitAround(true);
    state.searchKept = false;
    for (const b of searchBoxes()) b.value = s.q;
    openSearch();
    const b = hitButtons().find(function (n) { return Number(n.dataset.index) === s.sel; });
    if (b) b.focus();
    else (searchBoxes().find(function (n) { return n.offsetParent !== null; }) || $('search-input')).focus();
  }

  // ---- wiring
  function typingTarget(t) {
    if (!t || !t.tagName) return false;
    const tag = String(t.tagName).toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!t.isContentEditable;
  }

  function focusSearch() {
    if (phone()) {
      openSearch();
      setNav(false);
      $('search-page-input').focus();
    } else {
      setNav(false);
      const box = $('search-input');
      box.focus();
      if (typeof box.select === 'function') box.select();
    }
  }

  function onSearchInput(ev) {
    const v = ev.target.value;
    for (const b of searchBoxes()) if (b !== ev.target) b.value = v;
    state.search.q = v;
    if (state.around) exitAround(false);
    openSearch();
    scheduleSearch(!v.trim());
  }

  function onSearchEnter(ev) {
    ev.preventDefault();
    const s = state.search;
    if (!s.q.trim()) return;
    openSearch();
    if (s.timer === null && s.ran === s.q.trim() && s.hits.length && !s.loading) openHit(s.sel);
    else scheduleSearch(true);
  }

  function bindSearch() {
    for (const form of [$('search-form'), $('search-page-form')]) form.addEventListener('submit', onSearchEnter);
    for (const box of searchBoxes()) {
      box.addEventListener('input', onSearchInput);
      box.addEventListener('focus', markSearchSel);
      box.addEventListener('blur', markSearchSel);
      box.addEventListener('keydown', function (ev) {
        if (ev.key === 'ArrowDown') { ev.preventDefault(); moveSearchSel(1, false); }
        else if (ev.key === 'ArrowUp') { ev.preventDefault(); moveSearchSel(-1, false); }
      });
    }
    // on a phone the sidebar is a drawer: its box hands over to the page's own
    $('search-input').addEventListener('focus', function () {
      if (!phone()) return;
      openSearch();
      setNav(false);
      $('search-page-input').focus();
    });
    $('search-results').addEventListener('keydown', function (ev) {
      const t = ev.target;
      if (!t || !t.classList || !t.classList.contains('search-hit')) return;
      if (ev.key === 'ArrowDown') { ev.preventDefault(); state.search.sel = Number(t.dataset.index); moveSearchSel(1, true); }
      else if (ev.key === 'ArrowUp') { ev.preventDefault(); state.search.sel = Number(t.dataset.index); moveSearchSel(-1, true); }
    });
    $('around-back').addEventListener('click', backToResults);
    $('around-latest').addEventListener('click', function () {
      exitAround(false);
      $('input').focus();
    });
  }

  // ----------------------------------------------- a room's filters (#914, DESIGN.md §64)
  // All is the live log. Mentions (what is addressed to this person) and Files (messages with a stored file)
  // are the broker's answer, GET /api/rooms/{slug}/filter, so a message older than the loaded history is
  // found too; "Show older" asks for the page before. The room stays open under a filter: posting, opening
  // another room or a search result, or All, goes back to the live log.
  state.filter = null;  // { room, show, msgs, next, busy, failed }: the active room under a filter

  // The one rule of the seen mark (§64.4, §55.8): it goes only as far as the person could have seen the room's
  // live log. r.shownId is the newest line All held in a painted frame where the log was on screen; markRoomSeen
  // goes no further. Which views cover the log is read from the page itself (logOnScreen), not from a list of app
  // states: every list so far missed one (a review board, a phone sheet, Search over a click that drew the log).
  // The check runs in the next animation frame, so a view a click opens after drawing the log (Back to results
  // opens Search) has already covered it. What the log holds is still the app's to say: a filter or the window
  // around a search result draws into the same #log, but neither is the live log.
  function liveLogOf(r) {
    return !!r && state.active === r.name && !state.around && !filterOf(r);
  }

  // Is #log rendered, visible, uncovered at its middle, in a visible document? Any check that can't run fails
  // closed (false): the mark then waits for a frame that can show it was seen.
  function logOnScreen() {
    const log = $('log');
    if (!log || document.visibilityState !== 'visible') return false;
    if (typeof log.getBoundingClientRect !== 'function' || typeof document.elementFromPoint !== 'function' ||
        typeof log.contains !== 'function') return false;
    if (typeof log.checkVisibility === 'function') {
      if (!log.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true, opacityProperty: true,
                                 visibilityProperty: true })) return false;
    } else if (typeof window.getComputedStyle === 'function') {
      for (let n = log; n && n.nodeType === 1; n = n.parentElement) {
        const cs = window.getComputedStyle(n);
        if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse' ||
            Number(cs.opacity) === 0) return false;
      }
    } else {
      return false;
    }
    for (let n = log; n && n.nodeType === 1; n = n.parentElement) if (n.hidden || n.inert) return false;
    const b = log.getBoundingClientRect();
    const vw = window.innerWidth, vh = window.innerHeight;
    if (!(vw > 0) || !(vh > 0)) return false;
    const left = Math.max(b.left, 0), right = Math.min(b.right, vw);
    const top = Math.max(b.top, 0), bottom = Math.min(b.bottom, vh);
    if (!(right > left) || !(bottom > top)) return false;
    const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
    return !!hit && (hit === log || log.contains(hit));
  }

  // Called wherever the live log was drawn or uncovered. In the next painted frame, if the active room's live log
  // is on screen, what it holds was seen; a mark asked for meanwhile (markRoomSeen, capped then) is sent on.
  let shownFrame = false;
  function noteShown() {
    if (shownFrame) return;
    if (typeof window.requestAnimationFrame !== 'function') return;  // no frames to check: fail closed
    shownFrame = true;
    window.requestAnimationFrame(function () {
      shownFrame = false;
      const room = activeRoom();
      if (!liveLogOf(room) || !logOnScreen()) return;
      room.shownId = Math.max(room.shownId || 0, room.lastId || 0);
      if (room.seenWanted !== undefined) markRoomSeen(room, room.seenWanted);
    });
  }

  // The general trigger of that check (§64.4): a view that covers or reveals the log without drawing it (Back to
  // the conversation from a review board, a sheet or a dialog closing, the tab coming back) changes a class, the
  // hidden or inert attribute of #log, one of its ancestors, #app or #main, or the document's visibility. Each
  // such change asks for the same painted-frame check; noteShown coalesces them to one frame. Without a
  // MutationObserver nothing is watched, and the mark waits for a draw: closed, never open.
  // A cover can also go with none of those nodes changing: a modal <dialog> (Rename room) closing changes only
  // the dialog's own open state. So the events that end something drawn over the page ask too, caught on the
  // document in the capture phase since close and toggle do not bubble: close and cancel (dialogs), toggle
  // (popovers, details), and transitionend, a cover that slides away (the phone's Rooms drawer, whose class
  // changes 260 ms before it has gone, so the frame that class change asks for still finds the log covered, #941),
  // and, as a backstop for any cover not named here, focusin, pointerup and keyup. Each only schedules the one
  // coalesced check, which still fails closed.
  const COVER_ENDS = ['close', 'cancel', 'toggle', 'transitionend', 'focusin', 'pointerup', 'keyup'];
  function watchLogCover() {
    document.addEventListener('visibilitychange', noteShown);
    for (const t of COVER_ENDS) document.addEventListener(t, function () { noteShown(); }, true);
    if (typeof window.MutationObserver !== 'function') return;
    const watched = new Set();
    for (let n = $('log'); n && n.nodeType === 1; n = n.parentElement) watched.add(n);
    for (const id of ['app', 'main']) if ($(id)) watched.add($(id));
    const obs = new window.MutationObserver(noteShown);
    watched.forEach(function (n) {
      obs.observe(n, { attributes: true, attributeFilter: ['class', 'hidden', 'inert'] });
    });
  }

  const FILTER_SHOWS = ['all', 'mentions', 'files'];  // each button's id is filter-<show>
  const FILTER_EMPTY = {
    mentions: 'Nothing in this room is addressed to you yet.',
    files: 'No files in this room yet.',
  };

  function filterOf(r) {
    const f = state.filter;
    return f && r && f.room === r.name ? f : null;
  }

  // The test of the unread count (#109, #418), which is the broker's home.addressed_to too: an @mention of this
  // person, @humans, or an agent's reply to something they said, and never their own message.
  function forMe(r, m) {
    return m.kind === 'chat' && (m.sender_kind !== 'human' || mentionsMe(m) || addressesHumans(m)) && addressedToMe(r, m);
  }

  function filterNote(f) {
    if (f.busy && !f.msgs.length) return 'Loading…';
    if (f.failed) return 'Could not load this filter. Choose it again to retry.';
    const n = f.msgs.length;
    if (!n) return FILTER_EMPTY[f.show];
    const what = f.show === 'mentions'
      ? (n === 1 ? ' message addressed to you' : ' messages addressed to you')
      : (n === 1 ? ' message with a file' : ' messages with files');
    if (!f.next) return n + what;
    // a stored file can bring in a message older than the pages loaded (before the cursor): what is shown is then
    // not the newest n, so it is only counted
    const cut = Number(f.next);
    if (f.msgs.some(function (m) { return m.id < cut; })) return n + what + ' shown';
    return 'The newest ' + n + what;
  }

  // The row above the log: which button is pressed, and what the filter shows.
  function renderFilters() {
    const r = activeRoom();
    const row = $('room-filters');
    row.classList.toggle('hidden', !r || state.rooms.size === 0);
    if (state.filter && (!r || state.filter.room !== r.name)) state.filter = null;
    const f = filterOf(r);
    const show = f ? f.show : 'all';
    for (const s of FILTER_SHOWS) $('filter-' + s).setAttribute('aria-pressed', String(s === show));
    const note = $('room-filter-note');
    const text = f ? filterNote(f) : '';
    if (note.textContent !== text) note.textContent = text;
  }

  // The log's first row under a filter: "Show older" while the broker has more, or what an empty one means.
  function filterHead(f) {
    if (f.next) {
      const box = el('div', 'filter-more');
      const b = el('button', 'btn filter-older', f.busy ? 'Loading…' : 'Show older');
      b.type = 'button';
      b.dataset.focus = 'filter-older';
      b.disabled = f.busy;
      b.addEventListener('click', function () { loadFilter(f, true); });
      box.append(b);
      return box;
    }
    if (!f.msgs.length && !f.busy && !f.failed) return el('div', 'filter-empty', FILTER_EMPTY[f.show]);
    return document.createDocumentFragment();
  }

  async function loadFilter(f, older) {
    const r = state.rooms.get(f.room);
    if (!r || f.busy && older) return;
    f.busy = true;
    f.failed = false;
    const log = $('log');
    const fromBottom = log.scrollHeight - log.scrollTop;
    if (older) renderRows(r);
    let data;
    try {
      const q = '?show=' + f.show + (older && f.next ? '&before=' + String(Number(f.next)) : '');
      data = await api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/filter' + q);
    } catch (e) {
      data = null;
    }
    if (state.filter !== f) return;  // the person moved on meanwhile
    f.busy = false;
    if (!data) f.failed = true;
    else {
      filterMerge(f, data.messages);
      f.next = data.next;
    }
    // a row drawn while the page was on its way (a live line) may have the keyboard: it gets it back, as in
    // filterAdd, on the same control
    const key = older ? null : focusKey(log);
    const spot = older || key ? null : rowFocusSpot(log);
    renderFilters();
    renderRows(r);
    if (key) refocus(log, key);
    else if (spot) rowFocusBack(log, spot);
    // older lines go above: what the person was reading stays where it was; a first page opens at its newest
    log.scrollTop = older ? log.scrollHeight - fromBottom : log.scrollHeight;
    if (older && !refocus(log, 'filter-older')) {
      const first = log.querySelector('[data-id]');
      if (first) { first.tabIndex = -1; first.focus({ preventScroll: true }); }
    }
  }

  function setFilter(show) {
    const r = activeRoom();
    if (!r) return;
    if (show === 'all' || !FILTER_EMPTY[show]) { leaveFilter(true); return; }
    const was = filterOf(r);
    if (was && was.show === show && !was.failed) return;
    if (state.around) { state.around = null; resetSearch(); }  // a filter replaces a window around a result
    const f = { room: r.name, show: show, msgs: [], next: null, busy: false, failed: false };
    state.filter = f;
    renderLog();
    loadFilter(f, false);
  }

  // Back to the live log (All). `stay`: the person chose All, so the keyboard stays on the row.
  function leaveFilter(stay) {
    if (!state.filter) { renderFilters(); return; }
    state.filter = null;
    renderLog();
    if (stay) $('filter-all').focus();
  }

  // What the broker answered and what the socket brought, as one list in id order: a message is kept once, as
  // it first arrived, whichever source that was, so a live line that came before the page holding it is neither
  // moved after newer ones nor lost. Its files are the exception: a file is stored after its message, so two
  // copies of one message can each hold files the other lacks (an answer read before a second upload ended, and
  // the one asked for after it), and the row keeps every file of both, the later copy's winning by file id.
  // True when something was added or a held row gained a file.
  function filterMerge(f, list) {
    const byId = new Map(f.msgs.map(function (m) { return [m.id, m]; }));
    let added = false;
    let grew = false;
    for (const m of list) {
      const had = byId.get(m.id);
      if (had) {
        if (filterFilesInto(had, m.files)) grew = true;
        continue;
      }
      byId.set(m.id, m);
      added = true;
    }
    if (added) f.msgs = Array.from(byId.values()).sort(function (a, b) { return a.id - b.id; });
    return added || grew;
  }

  // Put `files` into the held row `had`, each replacing the one of its id. True when the row changed.
  function filterFilesInto(had, files) {
    if (!Array.isArray(files) || !files.length) return false;
    const mine = Array.isArray(had.files) ? had.files : [];
    const ids = new Set(files.map(function (x) { return x && x.id; }));
    const next = mine.filter(function (x) { return !ids.has(x && x.id); }).concat(files);
    const same = next.length === mine.length && next.every(function (x) {
      const old = mine.find(function (y) { return y && x && y.id === x.id; });
      return old && JSON.stringify(old) === JSON.stringify(x);
    });
    if (same) return false;
    had.files = next;
    return true;
  }

  // Draw what a filter gained while it is on screen. The log is drawn again, so whatever in it had the keyboard
  // (Show older, a message row, or a control inside a row: a download link, a Message button) gets it back on
  // its new node: a live line never drops the focus to the page.
  function filterAdd(r, f, list) {
    if (state.filter !== f || !filterMerge(f, list)) return;
    const log = $('log');
    const stick = nearBottom(log);
    const key = focusKey(log);
    const spot = key ? null : rowFocusSpot(log);
    renderFilters();
    renderRows(r);
    if (key) refocus(log, key);
    else if (spot) rowFocusBack(log, spot);
    if (stick) log.scrollTop = log.scrollHeight;
  }

  // What can take the keyboard inside a log row, in document order: the same row drawn again gives the same list.
  const ROW_FOCUSABLE = 'a[href], button, input, select, textarea, summary, [tabindex]';

  const FILE_HREF = /^\/api\/files\/([0-9a-f]{32})$/;  // md.js's fileLink: the only href a download link has

  // What a control in a row is, the same however often the row is drawn: a download link by its file id, then
  // its data-focus, its href, or its kind, class and label. Never its place: a file stored above a focused link
  // adds a link before it, and the place would then name the wrong file.
  function controlKey(c) {
    const href = typeof c.getAttribute === 'function' ? c.getAttribute('href') : null;
    const file = href ? FILE_HREF.exec(href) : null;
    if (file) return 'file:' + file[1];
    if (c.dataset && c.dataset.focus) return 'focus:' + c.dataset.focus;
    if (href) return 'href:' + href;
    const name = (typeof c.getAttribute === 'function' && c.getAttribute('aria-label')) || c.textContent || '';
    return String(c.tagName) + '|' + String(c.className || '') + '|' + name;
  }

  // Where the keyboard is in the log, by row: { id, key, nth }, the message row holding the focused element, the
  // element's identity (controlKey; null: the row itself) and which of the row's controls with that identity it
  // is. Null when the focus is not in a row.
  function rowFocusSpot(log) {
    const had = document.activeElement;
    if (!had || had === log || !log.contains(had) || typeof had.closest !== 'function') return null;
    const row = had.closest('[data-id]');
    if (!row || !log.contains(row)) return null;
    const id = String(Number(row.dataset.id));
    if (row === had) return { id: id, key: null, nth: 0 };
    const key = controlKey(had);
    const same = Array.from(row.querySelectorAll(ROW_FOCUSABLE))
      .filter(function (c) { return controlKey(c) === key; });
    return { id: id, key: key, nth: Math.max(0, same.indexOf(had)) };
  }

  // Focus the control `spot` names in its row as drawn now, else the row itself.
  function rowFocusBack(log, spot) {
    const n = log.querySelector('[data-id="' + spot.id + '"]');
    if (!n) return;
    const same = spot.key === null ? [] :
      Array.from(n.querySelectorAll(ROW_FOCUSABLE)).filter(function (c) { return controlKey(c) === spot.key; });
    const t = same[Math.min(spot.nth, same.length - 1)] || null;
    if (t && tryFocusQuiet(t)) return;
    n.tabIndex = -1;
    n.focus({ preventScroll: true });
  }

  function tryFocusQuiet(n) {
    n.focus({ preventScroll: true });
    return document.activeElement === n;
  }

  // A message that arrives while the room is filtered: drawn when the filter would have answered with it. A reply
  // whose parent this page does not hold (older than its history) cannot be judged here, so the broker is asked
  // about that one message, with its own rule (home.addressed_to): no second copy of the rule.
  function filterTake(r, m) {
    const f = filterOf(r);
    if (f.show !== 'mentions') {
      if (Array.isArray(m.files) && m.files.length > 0) filterAdd(r, f, [m]);
      return;
    }
    if (forMe(r, m)) filterAdd(r, f, [m]);
    else if (m.kind === 'chat' && m.reply_to && !r.msgs.some(function (x) { return x.id === m.reply_to; })) {
      filterAsk(r, f, m.id);
    }
  }

  // A file of message `id` was stored (an agent's upload ends after its message arrived, §53). A filtered log
  // holds the broker's copies of its rows, so the row there is brought up to date; under Files, a message that
  // came while its upload was pending now has a stored file and is taken (or, when this page does not hold it,
  // asked for). `m` is the page's own copy, if it has one. Returns the filter's copy of the row when it holds one,
  // for the caller to draw (once, after both copies are merged); null otherwise.
  function filterFile(r, id, file, m) {
    const f = filterOf(r);
    if (!f) return null;
    const had = f.msgs.find(function (x) { return x.id === id; });
    if (had) {
      if (had !== m) filterFilesInto(had, [file]);
      return had;
    }
    if (f.show === 'files') {
      if (m) filterAdd(r, f, [m]);
      else filterAsk(r, f, id);
    }
    return null;
  }

  // Ask the filter route whether the one message `id` is in this filter, and draw the broker's answer if it is.
  async function filterAsk(r, f, id) {
    let data;
    try {
      const q = '?show=' + f.show + '&before=' + String(Number(id) + 1) + '&limit=1';
      data = await api('GET', '/api/rooms/' + encodeURIComponent(r.slug) + '/filter' + q);
    } catch (e) {
      return;  // the line is still in the room's history, and All shows it
    }
    const list = data && Array.isArray(data.messages) ? data.messages : [];
    const got = list.filter(function (x) { return x.id === id; });
    if (got.length) filterAdd(r, f, got);
  }

  function bindRoomFilters() {
    for (const s of FILTER_SHOWS) $('filter-' + s).addEventListener('click', function () { setFilter(s); });
  }

  // --------------------------------------------------------------- boot
  // The open rooms, from the broker. A room whose room is gone, or was replaced under the same
  // name (another id, or the same id reused after a delete: another created_at), is dropped;
  // a replaced room starts over at lastId 0. helloAll (a reconnect, a rooms frame) subscribes
  // every room again from its lastId. The log is redrawn only when the active room changed,
  // so local lines (a command's reply) survive a listing that changed nothing on screen.
  async function loadRooms(helloAll) {
    // Listings can land out of order. The one the socket asks for as it opens could land after a room made
    // since had been listed and opened: applied, it dropped that room and sent the page Home. So a listing
    // older than one already applied is dropped, and its hello still goes to every room the page has.
    const seq = ++state.roomsAsked;
    const data = await api('GET', '/api/rooms');
    if (seq < state.roomsApplied) {
      if (helloAll) hello(Array.from(state.rooms.keys()));
      return;
    }
    state.roomsApplied = seq;
    state.closed = data.closed || 0;
    const listed = new Map();
    for (const r of data.rooms) listed.set(r.name, r);
    // A rename keeps the id and creation time. Move the existing view instead of treating its
    // old name as a closed room: keep history, unread state, board and the active tab.
    for (const l of data.rooms) {
      if (state.rooms.has(l.name)) continue;
      for (const [old, r] of state.rooms) {
        if (r.id !== l.id || r.createdAt !== l.created_at) continue;
        state.rooms.delete(old);
        if (state.filter && state.filter.room === old) state.filter.room = l.name;
        r.name = l.name;
        r.slug = l.slug;
        state.rooms.set(l.name, r);
        if (whiteboard) whiteboard.rename(old, l.name);  // a rename keeps what the room holds (#1103)
        if (state.active === old) {
          closeWhiteboard();
          state.active = l.name;
          history.replaceState(null, '', '#' + l.slug);
          composerPlaceholder();
        }
        if (state.inspect && state.inspect.room === old) state.inspect.room = l.name;
        break;
      }
    }
    const gone = new Set();
    for (const [name, r] of Array.from(state.rooms)) {
      const l = listed.get(name);
      if (!l || l.id !== r.id || l.created_at !== r.createdAt) {
        state.rooms.delete(name);
        gone.add(name);
        forgetBoard(name);
      }
    }
    const fresh = [];
    for (const l of data.rooms) {
      if (!state.rooms.has(l.name)) fresh.push(l.name);
      const r = room(l.name);
      r.id = l.id;
      r.createdAt = l.created_at;
      r.settings = l.settings || {};
      r.rules = l.rules || '';
      r.pins = Array.isArray(l.pins) ? l.pins : [];  // the room's pinned messages (#292)
      r.private = !!l.private;  // seen only by its people (§44)
      r.people = Array.isArray(l.people) ? l.people : null;
      // whether this person is a member, pinged here, and the agent that made them one until they open it (§63)
      r.member = l.member !== false;
      r.joinedWith = r.member && typeof l.joined_with === 'string' ? l.joined_with : '';
      if (!r.member) { r.unread = 0; r.quiet = false; forgetBoard(l.name); }  // a room they left, or never joined, counts nothing, and they can't write there
      // how far this person has read the room, on any browser (§55.8): older messages the history replays
      // don't count toward the badge again, and the page doesn't post a mark it already has
      const seen = typeof l.seen === 'number' && l.seen > 0 ? l.seen : 0;
      r.seenId = Math.max(r.seenId || 0, seen);
      r.seenSent = Math.max(r.seenSent || 0, seen);
    }
    const was = state.active;
    const pruned = was !== null && gone.has(was);  // a replaced active room counts as pruned
    if (pruned) { closeWhiteboard(); state.active = null; syncWhiteboardButton(); }
    if (state.inspect && gone.has(state.inspect.room)) closeInspector(false);
    renderTabs();
    renderClosedButton();
    const names = helloAll ? Array.from(state.rooms.keys()) : fresh;
    if (names.length) hello(names);
    if (!state.active && !state.home && state.rooms.size) {
      // a link to a room (#build) opens that room; opening switchboard itself opens Home (#626)
      // #/usage is the usage page. A room may be named #usage (its link is #usage), so the page
      // takes the slash and a room of that name still opens.
      const raw = decodeURIComponent(location.hash.replace(/^#/, ''));
      const want = '#' + raw;
      if (state.rooms.has(want)) selectRoom(want);
      else if (raw === '/usage') showUsage();
      else showHome();
    } else {
      if (pruned) history.replaceState(null, '', location.pathname);  // nothing left to point at
      // redraw only a view that is out of date: local lines (a command's reply) stay
      if (pruned || $('empty').classList.contains('hidden') === (state.rooms.size === 0)) renderLog();
      renderBuddies();
      renderStatus();
      renderPins();  // the listing is the truth about the pins too, after a reconnect (#292)
      if (activeRoom()) markPinned(activeRoom());
    }
    if (pruned) renderLocal(was + ' is no longer open (closed or deleted); Closed rooms can reopen a closed room');
    syncRoomActions();  // joined or left (§63): the composer or the Join bar, and the menu
    return fresh;
  }

  // ----------------------------------------------------------- usage (#818, §61)
  // A read of stored rows when the page is opened. Clicking Usage again asks once more.
  // Nothing here refetches on a room frame: the numbers are a window, not a live meter.
  function leaveUsage() {
    if (!state.usage) return;
    state.usage = false;
    state.usageSeq += 1;  // an answer still on its way is not drawn
    $('app').classList.remove('usage-open');
    $('usage').classList.add('hidden');
    unsetAttr($('usage-nav'), 'aria-current');
  }

  function zoneOffset() {
    // minutes east of UTC. A value the page cannot read is UTC, which the broker also
    // uses for an offset it does not recognize.
    try {
      if (typeof Date !== 'function') return 0;
      const m = new Date().getTimezoneOffset();
      if (typeof m !== 'number' || !Number.isFinite(m)) return 0;
      const east = -Math.trunc(m);
      if (east < -840 || east > 840) return 0;
      return east;
    } catch (e) {
      return 0;
    }
  }

  function whole(v) {
    const n = Number(v);
    if (!Number.isFinite(n) || n < 0) return 0;
    return Math.floor(n);
  }

  function usageJump(name) {
    const shown = String(name).replace(/^#/, '');
    if (!state.rooms.has(name)) return el('span', 'usage-name', shown);
    const b = btn('usage-jump', shown);
    b.setAttribute('data-room', name);
    b.setAttribute('aria-label', 'Open ' + name);
    b.addEventListener('click', function () {
      setNav(false);
      selectRoom(name);
    });
    return b;
  }

  // The page (§61.6, #995): two periods, one switch. The chart is always the last 7 days; everything else is
  // the period the switch says. Bars are plain elements sized by a pct-N class (style.css): no inline styling, which the CSP and the lint ban.
  const USAGE_DAY_NAMES = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const USAGE_MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  // The share as a whole percent, 0 to 100; a part that is more than nothing is at least 1, so it shows.
  function pct(part, total) {
    if (!(total > 0) || !(part > 0)) return 0;
    return Math.max(1, Math.min(100, Math.round((part / total) * 100)));
  }

  function sized(node, part, total) {
    node.classList.add('pct-' + pct(part, total));
    return node;
  }

  // The local day a bar stands for, from its local midnight (a unix time) and the page's offset in minutes.
  function usageDay(start, offsetMin) {
    const off = Number.isFinite(Number(offsetMin)) ? Math.trunc(Number(offsetMin)) : 0;
    const d = new Date((whole(start) + off * 60) * 1000);
    return { short: USAGE_DAY_NAMES[d.getUTCDay()],
      long: USAGE_DAY_NAMES[d.getUTCDay()] + ' ' + d.getUTCDate() + ' ' + USAGE_MONTH_NAMES[d.getUTCMonth()] };
  }

  function usageKey(period, kind) {
    return kind + '_' + (period === 'week' ? 'week' : 'today');
  }

  // One row per agent, its rooms folded together, for the period; busiest first, and an agent with nothing in
  // the period is left out.
  function usageAgentRows(data, period) {
    const byKey = new Map();
    for (const a of Array.isArray(data.agents) ? data.agents : []) {
      const wakes = whole(a[usageKey(period, 'wakes')]), posts = whole(a[usageKey(period, 'posts')]);
      if (!wakes && !posts) continue;
      const key = [String(a.name || '').toLowerCase(), a.harness || '', a.host || ''].join('\u0000');
      let row = byKey.get(key);
      if (!row) {
        // a row is one name, harness and device, which is one agent: every room's row of it has its look (#1281)
        row = { name: String(a.name || ''), host: a.host || '', harness: a.harness || '', look: a.look, wakes: 0, posts: 0, rooms: [] };
        byKey.set(key, row);
      }
      row.wakes += wakes;
      row.posts += posts;
      if (typeof a.room === 'string' && !row.rooms.includes(a.room)) row.rooms.push(a.room);
    }
    return Array.from(byKey.values()).sort(function (x, y) {
      return (y.wakes - x.wakes) || (y.posts - x.posts) || label(x.name, x.host).localeCompare(label(y.name, y.host));
    });
  }

  // One row per reviewer who raised a finding in the period, their rooms folded together.
  function usageReviewRows(data, period) {
    const reviews = data.reviews && Array.isArray(data.reviews.agents) ? data.reviews.agents : [];
    const byKey = new Map();
    for (const a of reviews) {
      const w = (a && a[period === 'week' ? 'week' : 'today']) || {};
      const raised = whole(w.raised);
      if (!raised) continue;
      const key = [String(a.name || '').toLowerCase(), a.harness || '', a.host || ''].join('\u0000');
      let row = byKey.get(key);
      if (!row) {
        // one agent, as above: its look is the same on each of its rooms' rows
        row = { name: String(a.name || ''), host: a.host || '', harness: a.harness || '', look: a.look, raised: 0, confirmed: 0, dropped: 0 };
        byKey.set(key, row);
      }
      row.raised += raised;
      row.confirmed += whole(w.confirmed);
      row.dropped += whole(w.dropped);
    }
    return Array.from(byKey.values()).sort(function (x, y) {
      return (y.raised - x.raised) || label(x.name, x.host).localeCompare(label(y.name, y.host));
    });
  }

  function usageTile(id, name, value, note, extra) {
    const tile = el('div', 'usage-tile');
    tile.id = id;
    tile.append(el('span', 'usage-tile-label', name), el('strong', 'usage-tile-value', value),
      el('span', 'usage-tile-note', note));
    tile.append(el('span', 'usage-tile-extra', extra || ' '));
    return tile;
  }

  // "↑ 12 on yesterday". No change is said in words, not as "↑ 0".
  function usageChange(now, before, then) {
    if (!before) return '';
    const diff = whole(now) - whole(before.n);
    if (diff === 0) return 'Same as ' + then;
    return (diff > 0 ? '↑ ' : '↓ ') + Math.abs(diff) + ' on ' + then;
  }

  // The rooms with a limit that are at or under a quarter of it this hour, tightest first.
  function usageNearLimit(rooms) {
    return rooms.filter(function (r) {
      const per = whole(r.budget_per_hour);
      return per > 0 && whole(r.budget_remaining) * 4 <= per;
    }).sort(function (x, y) {
      return (whole(x.budget_remaining) / whole(x.budget_per_hour)) - (whole(y.budget_remaining) / whole(y.budget_per_hour));
    });
  }

  function renderUsageTiles(root, data, period) {
    const week = period === 'week';
    const then = week ? 'the 7 days before' : 'yesterday';
    const totals = data.totals || {};
    const before = data.before && data.before[period] ? data.before[period] : null;
    const wakes = whole(totals[usageKey(period, 'wakes')]), posts = whole(totals[usageKey(period, 'posts')]);
    const tiles = el('div', 'usage-tiles');
    tiles.append(
      usageTile('usage-tile-wakes', 'Wake-ups', wakes, 'Each one starts a paid model turn',
        usageChange(wakes, before && { n: before.wakes }, then)),
      usageTile('usage-tile-posts', 'Agent messages', posts, 'Posted in your rooms',
        usageChange(posts, before && { n: before.posts }, then)));
    const top = usageAgentRows(data, period)[0];
    if (top) {
      const shown = top.rooms.slice(0, 3).join(', ') + (top.rooms.length > 3 ? ' +' + (top.rooms.length - 3) + ' more' : '');
      tiles.append(usageTile('usage-tile-busiest', 'Busiest agent', label(top.name, top.host),
        plural(top.wakes, 'wake-up', 'wake-ups') + ', ' + plural(top.posts, 'message', 'messages'), shown));
    } else {
      tiles.append(usageTile('usage-tile-busiest', 'Busiest agent', 'None yet', 'No agent was woken or posted', ''));
    }
    const rooms = Array.isArray(data.rooms) ? data.rooms : [];
    const near = usageNearLimit(rooms);
    if (near.length) {
      const r = near[0];
      tiles.append(usageTile('usage-tile-limit', 'Wake limit', plural(near.length, 'room', 'rooms'),
        'Near its wake limit',
        r.name + ': ' + whole(r.budget_remaining) + ' of ' + whole(r.budget_per_hour) + ' left this hour'));
      tiles.lastChild.classList.add('near');
    } else {
      const off = rooms.filter(function (r) { return !whole(r.budget_per_hour); }).length;
      tiles.append(usageTile('usage-tile-limit', 'Wake limit', 'No limit near',
        off ? 'Limits are off in ' + plural(off, 'room', 'rooms') : 'All rooms under their limits', ''));
    }
    root.append(tiles);
  }

  function renderUsageChart(root, data) {
    const days = Array.isArray(data.days) ? data.days : [];
    const section = el('section', 'usage-section');
    section.append(el('h3', 'usage-h', 'Wake-ups by day'), el('p', 'usage-note', 'The last 7 days, whichever period is chosen.'));
    if (!days.length) {
      section.append(el('p', 'usage-none', 'No days to show.'));
      root.append(section);
      return;
    }
    const most = Math.max(1, ...days.map(function (d) { return whole(d.wakes); }));
    const chart = el('div', 'usage-chart');
    chart.id = 'usage-chart';
    const table = el('table', 'sr-only');
    table.id = 'usage-days-table';
    table.append(el('caption', '', 'Wake-ups by day, the last 7 days'));
    const head = el('tr');
    head.append(el('th', '', 'Day'), el('th', '', 'Wake-ups'));
    table.append(head);
    days.forEach(function (d, i) {
      const n = whole(d.wakes);
      const isToday = i === days.length - 1;
      const named = usageDay(d.start, data.offset_min);
      const day = isToday ? 'Today' : named.long;
      const text = day + ': ' + plural(n, 'wake-up', 'wake-ups');
      const col = el('div', 'usage-col');
      const bar = el('span', 'usage-bar' + (isToday ? ' today' : ''));
      sized(bar, n, most);
      bar.setAttribute('role', 'img');
      bar.setAttribute('aria-label', text);
      bar.title = text;
      const track = el('span', 'usage-bar-track');
      track.append(bar);
      const count = el('span', 'usage-col-count', n);
      count.setAttribute('aria-hidden', 'true');
      const name = el('span', 'usage-col-day', isToday ? 'Today' : named.short);
      name.setAttribute('aria-hidden', 'true');
      col.append(count, track, name);
      chart.append(col);
      const row = el('tr');
      row.append(el('td', '', day), el('td', '', n));
      table.append(row);
    });
    section.append(chart, table);
    root.append(section);
  }

  function usageRoomMeter(room) {
    const per = whole(room.budget_per_hour), left = whole(room.budget_remaining);
    const cell = el('span', 'usage-limit');
    if (!per) {
      cell.append(el('span', 'usage-limit-text', 'No limit'));
      return cell;
    }
    const low = left * 4 <= per;
    const meter = el('span', 'usage-meter' + (low ? ' low' : ''));
    meter.setAttribute('aria-hidden', 'true');
    const fill = el('span', 'usage-meter-fill');
    sized(fill, left, per);
    meter.append(fill);
    cell.append(meter, el('span', 'usage-limit-text' + (low ? ' low' : ''), left + ' of ' + per + ' left'));
    return cell;
  }

  function renderUsageRooms(root, data, period) {
    const section = el('section', 'usage-section');
    section.append(el('h3', 'usage-h', 'Rooms'));
    const rooms = (Array.isArray(data.rooms) ? data.rooms : []).slice().sort(function (x, y) {
      return (whole(y[usageKey(period, 'wakes')]) - whole(x[usageKey(period, 'wakes')]))
        || (whole(y[usageKey(period, 'posts')]) - whole(x[usageKey(period, 'posts')]))
        || String(x.name).localeCompare(String(y.name));
    });
    if (!rooms.length) {
      section.append(el('p', 'usage-none', 'No open rooms.'));
      root.append(section);
      return;
    }
    const table = el('table', 'usage-table');
    table.id = 'usage-rooms';
    const head = el('tr');
    for (const t of ['Room', 'Wake-ups', 'Messages', 'Wake limit this hour']) head.append(el('th', '', t));
    const thead = el('thead');
    thead.append(head);
    table.append(thead);
    const body = el('tbody');
    for (const room of rooms) {
      const tr = el('tr');
      const name = el('th', 'usage-room');
      name.scope = 'row';
      name.append(usageJump(typeof room.name === 'string' ? room.name : ''));
      const wakes = el('td', 'usage-num', whole(room[usageKey(period, 'wakes')]));
      wakes.setAttribute('data-label', 'Wake-ups');
      const posts = el('td', 'usage-num', whole(room[usageKey(period, 'posts')]));
      posts.setAttribute('data-label', 'Messages');
      const limit = el('td', 'usage-limit-cell');
      limit.setAttribute('data-label', 'Wake limit this hour');
      limit.append(usageRoomMeter(room));
      tr.append(name, wakes, posts, limit);
      body.append(tr);
    }
    table.append(body);
    section.append(table);
    root.append(section);
  }

  function renderUsageAgents(root, data, period) {
    const section = el('section', 'usage-section');
    section.append(el('h3', 'usage-h', 'Agents'));
    const agents = usageAgentRows(data, period);
    if (!agents.length) {
      section.append(el('p', 'usage-none', period === 'week'
        ? 'No agent was woken, and none posted, in the last 7 days.' : 'No agent was woken, and none posted, today.'));
      root.append(section);
      return;
    }
    const most = Math.max(1, ...agents.map(function (a) { return a.wakes; }));
    const list = el('ol', 'usage-list');
    list.id = 'usage-agents';
    for (const a of agents) {
      const li = el('li', 'usage-agent');
      const who = el('div', 'usage-agent-who');
      const text = el('div', 'usage-agent-text');
      text.append(el('span', 'usage-agent-name', label(a.name, a.host) + ' · ' + harnessOf(a.harness)[1]));
      const rooms = el('span', 'usage-agent-rooms');
      a.rooms.forEach(function (r, i) {
        if (i) rooms.append(document.createTextNode(' '));
        rooms.append(usageJump(r));
      });
      text.append(rooms);
      who.append(agentAvatar(a, 'agent', a.name), text);
      const track = el('span', 'usage-hbar');
      track.setAttribute('aria-hidden', 'true');
      const fill = el('span', 'usage-hbar-fill');
      sized(fill, a.wakes, most);
      track.append(fill);
      const nums = el('div', 'usage-agent-nums');
      nums.append(el('strong', '', plural(a.wakes, 'wake-up', 'wake-ups')),
        el('span', 'usage-muted', plural(a.posts, 'message', 'messages')));
      li.append(who, track, nums);
      list.append(li);
    }
    section.append(list);
    root.append(section);
  }

  function renderUsageReviews(root, data, period) {
    const section = el('section', 'usage-section');
    section.append(el('h3', 'usage-h', 'Reviews'));
    const rows = usageReviewRows(data, period);
    if (!rows.length) {
      section.append(el('p', 'usage-none', period === 'week'
        ? 'No reviewer raised a finding in the last 7 days.' : 'No reviewer raised a finding today.'));
      root.append(section);
      return;
    }
    const key = el('p', 'usage-key');
    for (const [cls, text] of [['held', 'Held up'], ['dropped', 'Dropped'], ['open', 'Still open']]) {
      const item = el('span', 'usage-key-item');
      const swatch = el('span', 'usage-swatch ' + cls);
      swatch.setAttribute('aria-hidden', 'true');
      item.append(swatch, document.createTextNode(text));
      key.append(item);
    }
    section.append(key);
    const list = el('ol', 'usage-list');
    list.id = 'usage-reviews';
    for (const r of rows) {
      const settled = r.confirmed + r.dropped;
      const open = Math.max(0, r.raised - settled);
      const li = el('li', 'usage-review-item');
      const who = el('div', 'usage-agent-who');
      const text = el('div', 'usage-agent-text');
      text.append(el('span', 'usage-agent-name', label(r.name, r.host) + ' · ' + harnessOf(r.harness)[1]),
        el('span', 'usage-muted', plural(r.raised, 'finding', 'findings')));
      who.append(agentAvatar(r, 'agent', r.name), text);
      const stack = el('span', 'usage-stack');
      const words = r.confirmed + ' held up, ' + r.dropped + ' dropped, ' + open + ' still open';
      stack.setAttribute('role', 'img');
      stack.setAttribute('aria-label', words);
      stack.title = words;
      for (const [cls, n] of [['held', r.confirmed], ['dropped', r.dropped], ['open', open]]) {
        if (!n) continue;
        const seg = el('span', 'usage-seg ' + cls);
        sized(seg, n, r.raised);
        stack.append(seg);
      }
      const nums = el('div', 'usage-agent-nums');
      if (settled) {
        nums.append(el('strong', '', Math.round((r.confirmed / settled) * 100) + '% held up'),
          el('span', 'usage-muted', r.confirmed + ' of ' + settled + ' settled'));
      } else {
        nums.append(el('strong', '', 'Nothing settled yet'), el('span', 'usage-muted', '0 of 0 settled'));
      }
      li.append(who, stack, nums);
      list.append(li);
    }
    section.append(list);
    root.append(section);
  }

  function renderUsageSwitch(period) {
    const group = el('div', 'usage-switch');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', 'Period');
    for (const [value, text] of [['today', 'Today'], ['week', 'Last 7 days']]) {
      const b = btn('usage-switch-btn', text);
      b.setAttribute('data-period', value);
      b.setAttribute('aria-pressed', String(value === period));
      b.addEventListener('click', function () {
        if (state.usagePeriod === value) return;
        state.usagePeriod = value;
        renderUsage();
        const again = $('usage').querySelector('.usage-switch-btn[data-period="' + value + '"]');
        if (again) again.focus();
      });
      group.append(b);
    }
    return group;
  }

  function renderUsage() {
    const root = $('usage');
    root.replaceChildren();
    const period = state.usagePeriod === 'week' ? 'week' : 'today';
    const top = el('div', 'usage-top');
    top.append(renderUsageSwitch(period));  // the page's header already says Usage: no second title
    root.append(top);
    const data = state.usageData;
    if (!data) {
      const p = el('p', 'usage-none', state.usageError || 'Loading…');
      p.setAttribute('role', 'status');
      root.append(p);
      return;
    }
    if (state.usageError) {
      const p = el('p', 'usage-none', state.usageError);
      p.setAttribute('role', 'status');
      root.append(p);
    }
    renderUsageTiles(root, data, period);
    renderUsageChart(root, data);
    renderUsageRooms(root, data, period);
    renderUsageAgents(root, data, period);
    renderUsageReviews(root, data, period);
    root.append(el('p', 'usage-foot', 'Counts come from switchboard’s own records: wake-ups it sent and messages '
      + 'posted. It doesn’t see tokens or dollars.'));
  }

  function showUsage() {
    if (!state.rooms.size) return;
    if (state.searchOn) closeSearch(false);
    if (state.around) { state.around = null; resetSearch(); }
    if (state.inspect) closeInspector(false);
    closePop();
    if (state.home) leaveHome();
    if (state.active) markRoomSeen(state.rooms.get(state.active), false);
    state.usage = true;
    talkOver();
    { const left = activeRoom(); if (left) left.boardWanted = false; }
    closeWhiteboard();
    state.active = null;
    syncWhiteboardButton();
    state.pastBoards = null;
    state.boardOpen = false;
    state.boardSel = null;
    $('app').classList.add('usage-open');
    $('app').classList.remove('sheet-open');
    $('app').classList.remove('home-open');
    $('usage').classList.remove('hidden');
    if (location.hash !== '#/usage') history.replaceState(null, '', '#/usage');
    renderTabs();
    renderLog();
    renderBuddies();
    renderStatus();
    renderBoard();
    updateTitle();
    unsetAttr($('home-nav'), 'aria-current');
    $('usage-nav').setAttribute('aria-current', 'page');
    renderUsage();
    loadUsage();
    setNav(false);
  }

  async function loadUsage() {
    const seq = ++state.usageSeq;
    let data;
    try {
      data = await api('GET', '/api/usage?offset=' + encodeURIComponent(String(zoneOffset())));
    } catch (e) {
      if (seq !== state.usageSeq || !state.usage) return;
      state.usageError = String((e && e.message) || 'Could not load usage');
      renderUsage();
      return;
    }
    if (seq !== state.usageSeq || !state.usage) return;
    state.usageData = data;
    state.usageError = null;
    renderUsage();
  }

  async function boot() {
    bindInput();
    bindSearch();
    bindRoomFilters();
    $('pins-toggle').addEventListener('click', function () {
      state.pinsOpen = !state.pinsOpen;
      renderPins();
    });
    $('claim-board-toggle').addEventListener('click', function () {
      state.claimsOpen = !state.claimsOpen;
      renderClaimBoard();
    });
    $('home-nav').addEventListener('click', function () {
      setNav(false);
      showHome();
      $('home').focus();
    });
    $('usage-nav').addEventListener('click', function () {
      setNav(false);
      showUsage();
      $('usage').focus();
    });
    keepLogPinned();
    if (pictures) pictures.bind({ around: pictureDrawn });
    watchLogCover();
    try {
      state.me = await api('GET', '/api/me');
    } catch (e) {
      return;
    }
    window.SBMarkdown.setRefLinks(state.me.ref_links || []);  // an admin's reference-link rules (§60)
    document.documentElement.dataset.theme = (state.me.preferences || {}).theme || 'system';
    if (whiteboard) whiteboard.theme();
    document.documentElement.dataset.textSize = (state.me.preferences || {}).text_size || 'default';
    // Show the broker's build, with a release link and the full revision in the tooltip (§1.1).
    if (state.me && state.me.version) {
      const revision = state.me.commit;
      const label = 'switchboard ' + state.me.version + (revision ? ' (' + revision.slice(0, 7) + ')' : '');
      const url = 'https://github.com/amahpour/switchboard/releases/tag/v' + encodeURIComponent(state.me.version);
      const release = window.SBMarkdown.externalLink(label, url, location.hostname);
      release.id = 'running-release';
      release.title = revision ? 'Git commit ' + revision : label;
      $('running-release-foot').replaceChildren(release);
      $('brand-name').setAttribute('title', label);
    }
    // Sign-in controls live in Settings. The admin section: an admin (§32.3, §51)
    $('admin-section').classList.toggle('hidden', !(state.me && state.me.admin));
    renderBuddies();
    await loadRooms();
    renderStatus();
    if (state.me.can_backup) loadBackupStatus().catch(function () {});
    connect();
    // Keep the sliding session (and its cookie) fresh while the page is open.
    setInterval(function () { api('GET', '/api/me').catch(function () {}); }, 30 * 60 * 1000);
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
