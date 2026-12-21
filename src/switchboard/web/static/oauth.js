// switchboard: the consent page for an agent that signs in through the browser (oauth.html;
// DESIGN.md §49.9, #386).
//
// The agent sent this browser to /oauth/authorize with its request in the address bar. This page
// sends that same query to the broker (GET /api/oauth/consent, which checks it again and says who
// is signed in), and shows one step: why the request can't continue; a way to sign in first (the
// broker brings a signed-out browser back here, and this page also notices a sign-in made in
// another tab); or the consent card. Approve and Deny are POSTs that carry the same query, so what
// the person saw is what the broker re-checks. The answer is the agent's own loopback address, with
// a one-time code or an access_denied, and the page opens it: that is how the agent hears. A
// connector's sign-in (#1055) answers instead at an https address an admin allows; the card names that
// site's host plainly, since the token goes there, and the page opens only an address on it. A hosted
// broker wants a password or passkey check in the last five minutes first (window.SBWebAuthn, as
// the app's Confirm it's you). No HTML is built from text: every string goes in through textContent.
(function () {
  'use strict';

  const W = window.SBWebAuthn;
  const QUERY = location.search.replace(/^\?/, '');
  // the only place the broker ever sends the browser on: the agent's own machine
  const LOOPBACK = /^http:\/\/(localhost|127\.0\.0\.1|\[::1\]):[0-9]{1,5}\/[^\s]*$/;
  const POLL_MS = 3000;
  const DEVICE_NAME = /^[a-z][a-z0-9-]{0,23}$/;  // models.HOST_RE: a device is a host, as in Settings → Agents

  let needsCheck = false;  // a hosted broker still wants a password or passkey check
  let deviceRule = '';     // what the broker says a device's name looks like
  let pollTimer = null;
  let site = null;         // an https sign-in: the host the broker checked against the admin's list

  function $(id) { return document.getElementById(id); }

  function show(step) {
    ['step-error', 'step-signin', 'step-consent'].forEach(function (id) {
      $(id).classList.toggle('hidden', id !== step);
    });
    $('oauth-loading').classList.add('hidden');
  }

  function title(text) { $('oauth-title').textContent = text; }

  function consentError(text) {
    const e = $('consent-error');
    e.textContent = text || '';
    e.classList.toggle('hidden', !text);
  }

  function busy(on) {
    $('consent-approve').disabled = on;
    $('consent-deny').disabled = on;
    $('consent-passkey').disabled = on;
    $('consent-approve').textContent = on ? 'Approving…' : 'Approve';
  }

  async function getJSON(path) {
    const r = await fetch(path, { credentials: 'same-origin', cache: 'no-store' });
    let data;
    try { data = await r.json(); } catch (e) { data = null; }
    return { status: r.status, data: data };
  }

  // Where the browser would go for an https address, as the broker's host_of names it: the browser's own
  // parse lower-cases the host and drops the default port, so a callback the broker matched after parsing
  // (`https://Claude.AI:443/...`) is the site the card named. None for anything else, or with user info.
  function httpsHost(url) {
    let u;
    try { u = new URL(url); } catch (e) { return null; }
    if (u.protocol !== 'https:' || u.username || u.password) return null;
    return u.port ? u.hostname + ':' + u.port : u.hostname;
  }

  function goBack(url) {
    // belt and braces: the broker only builds this from a redirect the agent registered, and an https one only
    // on the host the card named
    const ok = site ? httpsHost(url) === site : (typeof url === 'string' && LOOPBACK.test(url));
    if (!ok) throw new Error('the broker sent an address this page won’t open');
    title('Back to the agent');
    show('step-error');
    $('step-error').querySelector('.fine').textContent = 'You can close this tab.';
    $('error-text').textContent = 'The agent has its answer.';
    location.assign(url);
  }

  function showConsent(v) {
    needsCheck = !!(v.hosted && !v.fresh);
    deviceRule = v.device_rule || '';
    site = v.kind === 'https' && typeof v.redirect_to === 'string' ? v.redirect_to : null;
    title(site ? 'Sign in a cloud agent' : 'Sign in an agent');
    $('consent-lead').textContent = site
      ? 'A connector at ' + site + ' is asking to connect to this switchboard as a cloud agent.'
      : 'An agent is asking to connect to this switchboard.';
    $('consent-person').textContent = v.email ? v.person + ' (' + v.email + ')' : v.person;
    $('consent-client').textContent = v.client_name;
    $('consent-redirect').textContent = site
      ? site + ', a site on the internet, not this computer: the token goes there'
      : 'a program on this computer, at ' + v.redirect_to;
    // only a sign-in from this computer, while cloud agents are on, and never ticked to begin with (#1173)
    $('consent-as-cloud').checked = false;
    $('consent-cloud-choice').classList.toggle('hidden', !(v.cloud_choice === true && !site));
    kindCopy();
    const confirm = $('consent-confirm');
    confirm.classList.toggle('hidden', !needsCheck);
    $('consent-user').value = v.email || v.person;
    // a person with no password uses their passkey; one with no passkey (or a browser without them) a password
    const passkeys = !!(v.passkeys && W && W.supported());
    $('consent-passkey').classList.toggle('hidden', !passkeys);
    const usePassword = !!v.password || !passkeys;
    $('consent-password').classList.toggle('hidden', !usePassword);
    confirm.querySelector('label').classList.toggle('hidden', !usePassword);
    show('step-consent');
    $('consent-device').focus();
  }

  function showSignIn() {
    title('Sign in to approve');
    show('step-signin');
    // a hosted broker has its own sign-in page, which brings the browser back here; a desktop one
    // has `switchboard login` in a terminal (the page can't tell them apart without asking)
    getJSON('/api/auth/state').then(function (res) {
      const hosted = !!(res.data && res.data.hosted && res.data.password);
      $('signin-hosted').classList.toggle('hidden', !hosted);
      $('signin-desktop').classList.toggle('hidden', hosted);
    });
    schedule();
  }

  function schedule() {
    if (pollTimer !== null) return;
    pollTimer = setTimeout(function () {
      pollTimer = null;
      if (document.hidden) { schedule(); return; }
      load();
    }, POLL_MS);
  }

  async function load() {
    let res;
    try {
      res = await getJSON('/api/oauth/consent?' + QUERY);
    } catch (e) {
      title('Can’t reach switchboard');
      $('error-text').textContent = 'This page couldn’t reach switchboard. Is it running?';
      show('step-error');
      return;
    }
    if (res.status === 200) {
      if (res.data && res.data.signed_in) showConsent(res.data); else showSignIn();
      return;
    }
    title('This sign-in can’t continue');
    $('error-text').textContent = (res.data && res.data.message) || 'The request isn’t one switchboard can answer.';
    show('step-error');
  }

  // the box counts only while it is shown: the broker refuses as_cloud for anything but the choice it offered
  // what the card says the token can do follows the token it will make: a coding agent's, or a cloud
  // agent's for a connector or for a sign-in from this computer with the box ticked (#1173)
  function kindCopy() {
    const cloud = !!site || cloudChoice();
    $('consent-device-rule').classList.toggle('hidden', cloud);
    $('consent-device-rule-cloud').classList.toggle('hidden', !cloud);
    $('consent-device').setAttribute('aria-describedby', cloud ? 'consent-device-rule-cloud' : 'consent-device-rule');
    $('consent-grant').classList.toggle('hidden', cloud);
    const grant = $('consent-grant-cloud');
    grant.classList.toggle('hidden', !cloud);
    // the warning's first line says who must have started the sign-in; the rest says what the token can do
    const lead = $('consent-warning-lead');
    if (site) {
      lead.textContent = 'Approve only if you just added this switchboard as a connector at ' + site + ' yourself.';
      grant.textContent = 'Approving sends a token to ' + site + '. Whoever holds it there can act as your cloud agent'
        + ' on this device: join only the rooms that let cloud agents in, read them and post as an agent. It can’t'
        + ' sign in here, post as you or run a command. You can revoke it any time in Settings → Agents.';
    } else if (cloud) {
      lead.textContent = 'Approve only if you just started this sign-in yourself, from the app.';
      grant.textContent = 'Approving lets that program act as your cloud agent on this device: join only the rooms'
        + ' that let cloud agents in, read them and post as an agent, when it calls. It can’t sign in here, post as'
        + ' you or run a command. You can revoke it any time in Settings → Agents.';
    } else {
      lead.textContent = 'Approve only if you just started this sign-in yourself, from the agent.';
      grant.textContent = '';
    }
  }

  function cloudChoice() {
    return !$('consent-cloud-choice').classList.contains('hidden') && $('consent-as-cloud').checked;
  }

  async function approve(ev) {
    ev.preventDefault();
    consentError(null);
    const device = $('consent-device').value.trim().toLowerCase();
    if (!device || !DEVICE_NAME.test(device)) {
      consentError(device ? deviceRule : 'Name this device, for example work-laptop.');
      $('consent-device').focus();
      return;
    }
    busy(true);
    try {
      if (needsCheck) {
        const typed = $('consent-password').value;
        if (!typed) throw new Error('Type your password to confirm it’s you, or use a passkey.');
        await W.post('/api/signin/check', { password: typed });
        needsCheck = false;
      }
      goBack((await W.post('/api/oauth/approve', { query: QUERY, device: device, as_cloud: cloudChoice() })).redirect);
    } catch (e) {
      busy(false);
      if (e.code === 'reauth') {  // the five minutes ran out in between
        needsCheck = true;
        $('consent-confirm').classList.remove('hidden');
        $('consent-password').value = '';
        $('consent-password').focus();
        consentError('Confirm it’s you, then approve again.');
        return;
      }
      if (e.code === 'bad_password') $('consent-password').value = '';
      consentError(String(e.message || e));
    }
  }

  async function withPasskey() {
    consentError(null);
    busy(true);
    try {
      await W.signIn();
      needsCheck = false;
      $('consent-confirm').classList.add('hidden');
      busy(false);
      $('consent-form').requestSubmit();
    } catch (e) {
      busy(false);
      consentError(String(e.message || e));
    }
  }

  async function deny() {
    consentError(null);
    busy(true);
    try {
      goBack((await W.post('/api/oauth/deny', { query: QUERY })).redirect);
    } catch (e) {
      busy(false);
      consentError(String(e.message || e));
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('consent-form').addEventListener('submit', approve);
    $('consent-as-cloud').addEventListener('change', kindCopy);
    $('consent-deny').addEventListener('click', deny);
    $('consent-passkey').addEventListener('click', withPasskey);
    load();
  });
})();
