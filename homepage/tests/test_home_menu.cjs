/* Offline DOM regression checks; requires Node.js and jsdom. No browser/network. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {JSDOM, VirtualConsole} = require('jsdom');

const home = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(home, 'index.html'), 'utf8');
const bundlePath = html.match(/<script type="module"[^>]*src="([^"]+)"/)[1];
const bundle = fs.readFileSync(path.join(home, bundlePath), 'utf8');
const template = bundle.match(/\bWf=`([\s\S]*?)`,zs=/)[1];
const pending = new Set(['keunggulan', 'berita', 'cakupan', 'prosedur', 'auditor',
  'struktur', 'halal-haram', 'ketentuan-logo', 'biaya', 'regulasi', 'layanan-kontak', 'kegiatan']);
const anchors = {navAbout: '#about', navHalal: '#halal', navProcess: '#process', navServices: '#services'};

async function fixture(t, query = '') {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', error => errors.push(error));
  const dom = new JSDOM(html, {url: 'https://glhac.com/' + query,
    runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole});
  const {window} = dom;
  const {document} = window;
  t.after(() => { window.close(); assert.deepEqual(errors, []); });
  document.getElementById('root').innerHTML = template;
  // A stale saved ref must not be revived when the current URL has no ref.
  window.sessionStorage.setItem('glhac_ref', 'STALE-CODE');
  const originals = Object.fromEntries([...Object.keys(anchors), 'navContact'].map(key =>
    [key, document.querySelector('header a[data-i18n="' + key + '"]')]));
  const contactAdapter = [...document.scripts].find(script =>
    !script.id && script.textContent.includes('function addContactMenu()'));
  for (const script of [contactAdapter, document.getElementById('glhac-home-wire'),
    document.getElementById('glhac-kegiatan-menu')]) window.eval(script.textContent);
  const settle = async () => {
    for (let i = 0; i < 3; i++) await new Promise(resolve => window.requestAnimationFrame(resolve));
  };
  await settle();
  return {window, document, originals, settle};
}

function assertClosedPublication(document, originals, ref) {
  const menu = document.querySelector('#root header .menu');
  assert.equal(menu.dataset.homeDropdowns, 'false');
  assert.equal(menu.querySelectorAll('.submenu, .home-sub-toggle, [data-home-nav-group]').length, 0);
  assert.equal(menu.querySelectorAll('[data-i18n="nav_news"], [data-kegiatan-menu]').length, 0);
  for (const [key, href] of Object.entries(anchors)) {
    const link = menu.querySelector('[data-i18n="' + key + '"]');
    assert.equal(link, originals[key], 'Keep the original SPA link node');
    assert.equal(link.getAttribute('href'), href);
    assert.equal(link.hidden, false);
    assert.ok(document.querySelector(href), 'SPA section exists: ' + href);
  }
  const pre = menu.querySelector('[data-pre-assessment-menu]');
  assert.equal(menu.querySelectorAll('[data-pre-assessment-menu]').length, 1);
  assert.equal(pre.href, 'https://pre.glhac.co.kr/');
  assert.equal(pre.dataset.handoff, '1');
  assert.equal(pre.hasAttribute('target'), false);
  const contact = menu.querySelector('[data-contact-menu]');
  assert.equal(contact.getAttribute('href'), '#contact');
  assert.equal(contact.nextElementSibling, originals.navContact);
  assert.equal(menu.querySelector('a[data-board]'), originals.navContact);
  for (const link of [originals.navContact, document.querySelector('[data-i18n="heroConsultBtn"]')]) {
    const url = new URL(link.href);
    assert.equal(url.pathname, '/board/');
    assert.equal(url.searchParams.get('ref'), ref);
  }
  assert.equal(new URL(document.querySelector('header a.apply').href).searchParams.get('ref'), ref);
  // Stronger than visibility: no live link to any held page anywhere in the home.
  for (const link of document.querySelectorAll('a[href]')) {
    const url = new URL(link.href);
    if (/^(www\.)?glhac\.com$/.test(url.hostname)) {
      assert.equal(pending.has(url.pathname.split('/').filter(Boolean)[0]), false, link.outerHTML);
    }
  }
  for (const link of document.querySelectorAll('[data-home-more]')) {
    assert.equal(link.hidden, true);
    assert.equal(link.hasAttribute('href'), false);
    assert.equal(document.defaultView.getComputedStyle(link).display, 'none');
  }
}

for (const query of ['', '?ref=qa-123&preview=1']) {
  test('flat menus, live links and URL-only ref after language changes: ' + (query || 'no ref'), async t => {
    const {window, document, originals, settle} = await fixture(t, query);
    const labels = JSON.parse(document.getElementById('glhac-home-nav-i18n').textContent);
    for (const language of ['ko', 'en', 'id', 'ko']) {
      document.documentElement.lang = language;
      for (const button of document.querySelectorAll('.language-switcher [data-lang]')) {
        button.classList.toggle('active', button.dataset.lang === language);
        button.setAttribute('aria-pressed', String(button.dataset.lang === language));
      }
      await settle();
      assertClosedPublication(document, originals, query ? 'QA-123' : null);
      for (const key of ['nav_pre', 'nav_contact', 'navContact']) {
        assert.equal(document.querySelector('header [data-i18n="' + key + '"]').textContent, labels[language][key]);
      }
      const burger = document.querySelector('header .mobile-toggle');
      burger.click();
      assert.equal(burger.getAttribute('aria-expanded'), 'true');
      document.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
      assert.equal(burger.getAttribute('aria-expanded'), 'false');
    }
  });
}

test('old dropdowns and detail buttons cannot reappear after DOM updates', async t => {
  const {document, originals, settle} = await fixture(t);
  const menu = document.querySelector('header .menu');
  const group = document.createElement('div');
  group.dataset.homeNavGroup = 'navProcess';
  group.className = 'menu-item has-sub';
  originals.navProcess.dataset.homeNavTop = '1';
  originals.navProcess.href = '/prosedur/';
  menu.insertBefore(group, originals.navProcess);
  group.appendChild(originals.navProcess);
  group.insertAdjacentHTML('beforeend', '<button class="home-sub-toggle"></button><div class="submenu"><a href="/biaya/">Fee</a></div>');
  menu.insertAdjacentHTML('beforeend', '<a data-i18n="nav_news" href="/berita/">News</a>');
  for (const [section, key, href] of [['process', 'process_more', '/prosedur/'], ['services', 'scope_more', '/cakupan/']]) {
    document.querySelector('#' + section + ' .wrap').insertAdjacentHTML('beforeend',
      '<a data-home-more="' + key + '" href="' + href + '">More</a>');
  }
  await settle();
  assertClosedPublication(document, originals, null);
});

test('pre-assessment bypasses handoff and application retains its existing handoff', async t => {
  const {window, document, settle} = await fixture(t, '?ref=QA-123');
  const calls = [];
  window.localStorage.setItem('glhac_home_token', 'offline-test-token');
  window.fetch = async (url, options) => {
    calls.push({url, options});
    return {ok: true, json: async () => ({redirect: window.location.href + '#handoff-test'})};
  };
  const pre = document.querySelector('[data-pre-assessment-menu]');
  pre.addEventListener('click', event => event.preventDefault());
  pre.click();
  await settle();
  assert.equal(calls.length, 0);
  const click = new window.MouseEvent('click', {bubbles: true, cancelable: true});
  document.querySelector('header a.apply').dispatchEvent(click);
  await settle();
  assert.equal(click.defaultPrevented, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, 'https://glhac.co.kr/auth/handoff/issue');
  assert.equal(calls[0].options.method, 'POST');
  assert.equal(calls[0].options.headers.Authorization, 'Bearer offline-test-token');
  assert.equal(window.location.hash, '#handoff-test');
});
