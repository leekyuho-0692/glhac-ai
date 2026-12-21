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
const published = new Set(['keunggulan', 'berita', 'cakupan', 'prosedur', 'auditor',
  'struktur', 'halal-haram', 'ketentuan-logo', 'biaya', 'regulasi', 'layanan-kontak', 'kegiatan']);
const destinations = {navAbout: '#about', navHalal: '#halal', navProcess: '/prosedur/', navServices: '/cakupan/'};
// 사전심사 '메뉴'만 센다. 신청 계열 버튼은 2026-12-21부터 사전점검으로 간다(data-pre-cta).
const preAssessmentLinks = '[data-pre-assessment-menu], a[data-i18n="nav_pre"], a[href^="https://pre.glhac.co.kr"]:not([data-pre-cta])';
const PRE = 'https://pre.glhac.co.kr/';
const PRE_LABEL = {ko: '사전점검', en: 'Pre-assessment', id: 'Pra-penilaian'};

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
  const originals = Object.fromEntries([...Object.keys(destinations), 'navContact'].map(key =>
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

function assertOpenPublication(document, originals, ref) {
  const menu = document.querySelector('#root header .menu');
  assert.equal(menu.dataset.homeDropdowns, 'true');
  for (const selector of ['.submenu', '.home-sub-toggle', '[data-home-nav-group]']) {
    assert.equal(menu.querySelectorAll(selector).length, 5);
  }
  assert.equal(menu.querySelectorAll('[data-i18n="nav_news"]').length, 1);
  assert.equal(menu.querySelectorAll('[data-kegiatan-menu]').length, 0);
  for (const [key, href] of Object.entries(destinations)) {
    const link = menu.querySelector('[data-i18n="' + key + '"]');
    assert.equal(link, originals[key], 'Keep the original SPA link node');
    assert.equal(link.getAttribute('href'), href + (ref && href.startsWith('/') ? '?ref=' + ref : ''));
    assert.equal(link.hidden, false);
    if (href.startsWith('#')) assert.ok(document.querySelector(href), 'SPA section exists: ' + href);
  }
  assert.equal(document.querySelector('header').querySelectorAll(preAssessmentLinks).length, 0);
  const contact = menu.querySelector('[data-contact-menu]');
  assert.equal(contact.getAttribute('href'), '#contact');
  assert.equal(contact.nextElementSibling, originals.navContact);
  assert.equal(menu.querySelector('a[data-board]'), originals.navContact);
  const board = new URL(originals.navContact.href);
  assert.equal(board.pathname, '/board/');
  assert.equal(board.searchParams.get('ref'), ref);
  // 신청 계열 버튼은 모두 사전점검으로, 이름도 사전점검이다.
  const language = ['en', 'id'].includes(document.documentElement.lang) ? document.documentElement.lang : 'ko';
  for (const [selector, suffix] of [['header a.apply', ''], ['[data-i18n="heroConsultBtn"]', ''], ['[data-i18n="ctaBtn"]', ' →']]) {
    const link = document.querySelector(selector);
    assert.equal(link.getAttribute('href'), PRE, selector);
    assert.equal(link.hasAttribute('target'), false, selector);
    assert.equal(link.textContent, PRE_LABEL[language] + suffix, selector);
  }
  assert.equal(document.querySelector('[data-apply-cta]').getAttribute('href'), PRE);
  const actual = new Set();
  for (const link of menu.querySelectorAll('[data-page-href]')) {
    assert.equal(link.hidden, false);
    const url = new URL(link.href), page = url.pathname.split('/').filter(Boolean)[0];
    if (page) { actual.add(page); assert.equal(url.searchParams.get('ref'), ref); }
  }
  assert.deepEqual(actual, published);
  assert.equal(new URL(menu.querySelector('[data-i18n="nav_news_act"]').href).hash, '#kegiatan');
  for (const [key, href] of [['process_more', '/prosedur/'], ['scope_more', '/cakupan/']]) {
    const links = document.querySelectorAll('[data-home-more="' + key + '"]');
    assert.equal(links.length, 1);
    assert.equal(links[0].hidden, false);
    assert.equal(new URL(links[0].href).pathname, href);
    assert.equal(new URL(links[0].href).searchParams.get('ref'), ref);
  }
  const law = document.querySelector('[data-i18n="lawBtn"]');
  assert.equal(law.tagName, 'A');
  assert.equal(new URL(law.href).pathname, '/regulasi/');
  assert.equal(new URL(law.href).searchParams.get('ref'), ref);
  assert.equal(law.classList.contains('is-disabled'), false);
  assert.equal(law.hasAttribute('aria-disabled'), false);
  assert.equal(law.hasAttribute('tabindex'), false);
}

for (const query of ['', '?ref=qa-123&preview=1']) {
  test('all 12 pages, dropdowns and URL-only ref after language changes: ' + (query || 'no ref'), async t => {
    const {window, document, originals, settle} = await fixture(t, query);
    const labels = JSON.parse(document.getElementById('glhac-home-nav-i18n').textContent);
    for (const language of ['ko', 'en', 'id', 'ko']) {
      document.documentElement.lang = language;
      for (const button of document.querySelectorAll('.language-switcher [data-lang]')) {
        button.classList.toggle('active', button.dataset.lang === language);
        button.setAttribute('aria-pressed', String(button.dataset.lang === language));
      }
      await settle();
      assertOpenPublication(document, originals, query ? 'QA-123' : null);
      for (const key of Object.keys(labels[language]).filter(key => key.startsWith('nav') && key !== 'nav_pre')) {
        assert.equal(document.querySelector('header [data-i18n="' + key + '"]').textContent, labels[language][key]);
      }
      const burger = document.querySelector('header .mobile-toggle');
      burger.click();
      assert.equal(burger.getAttribute('aria-expanded'), 'true');
      assertOpenPublication(document, originals, query ? 'QA-123' : null);
      document.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
      assert.equal(burger.getAttribute('aria-expanded'), 'false');
    }
  });
}

test('publication survives SPA replacement and removes stale timeline and pre-assessment menus', async t => {
  const {document, originals, settle} = await fixture(t);
  const menu = document.querySelector('header .menu');
  menu.insertAdjacentHTML('beforeend', '<a data-kegiatan-menu="1" href="/kegiatan/">Old timeline</a>');
  menu.insertAdjacentHTML('beforeend', '<a data-pre-assessment-menu="1" href="https://pre.glhac.co.kr/">Pre-assessment</a><a data-i18n="nav_pre">사전심사</a><a href="https://pre.glhac.co.kr/">Pra-penilaian</a>');
  document.querySelector('main').insertAdjacentHTML('beforeend', '<a id="body-pre-link" href="https://pre.glhac.co.kr/">Body link</a>');
  await settle();
  assertOpenPublication(document, originals, null);
  assert.equal(document.getElementById('body-pre-link').getAttribute('href'), 'https://pre.glhac.co.kr/');
  document.getElementById('root').innerHTML = template;
  const replaced = Object.fromEntries([...Object.keys(destinations), 'navContact'].map(key =>
    [key, document.querySelector('header a[data-i18n="' + key + '"]')]));
  await settle();
  assertOpenPublication(document, replaced, null);
});

test('dropdown keyboard navigation and escape keep published links usable', async t => {
  const {window, document} = await fixture(t);
  window.innerWidth = 390;
  for (const group of document.querySelectorAll('[data-home-nav-group]')) {
    const top = group.querySelector('[data-home-nav-top]');
    const toggle = group.querySelector('.home-sub-toggle');
    const first = group.querySelector('.submenu a[href]');
    toggle.click();
    assert.equal(toggle.getAttribute('aria-expanded'), 'true');
    top.focus();
    top.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}));
    assert.equal(document.activeElement, first);
    first.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
    assert.equal(document.activeElement, top);
    assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  }
});

test('application buttons go to pre-assessment without handoff', async t => {
  const {window, document, settle} = await fixture(t, '?ref=QA-123');
  const calls = [];
  window.localStorage.setItem('glhac_home_token', 'offline-test-token');
  window.fetch = async (url, options) => {
    calls.push({url, options});
    return {ok: true, json: async () => ({redirect: window.location.href + '#handoff-test'})};
  };
  assert.equal(document.querySelector('header').querySelectorAll(preAssessmentLinks).length, 0);
  assert.equal(calls.length, 0);
  for (const selector of ['header a.apply', '[data-i18n="heroConsultBtn"]', '[data-i18n="ctaBtn"]', '[data-apply-cta]']) {
    const link = document.querySelector(selector);
    link.addEventListener('click', event => event.preventDefault());  // 실제로 떠나지는 않게
    const click = new window.MouseEvent('click', {bubbles: true, cancelable: true});
    link.dispatchEvent(click);
    await settle();
    assert.equal(link.getAttribute('href'), PRE, selector);  // ?ref 도 붙이지 않는다(계정이 따로)
  }
  assert.equal(calls.length, 0);  // 사전점검은 계정이 따로라 인계코드를 받지 않는다
});

test('all 12 subpage headers keep pre-assessment removed on desktop, mobile and language changes', () => {
  const shared = fs.readFileSync(path.join(home, 'assets/glhac-sub.js'), 'utf8');
  for (const page of published) {
    for (const width of [1366, 390]) {
      const errors = [];
      const virtualConsole = new VirtualConsole();
      virtualConsole.on('jsdomError', error => errors.push(error));
      const dom = new JSDOM(fs.readFileSync(path.join(home, page, 'index.html'), 'utf8'), {
        url: 'https://glhac.com/' + page + '/', runScripts: 'outside-only', virtualConsole,
      });
      const {window} = dom;
      const {document} = window;
      try {
        window.innerWidth = width;
        window.eval(shared);
        for (const language of ['ko', 'en', 'id']) {
          document.querySelector('.g-lang button[data-lang="' + language + '"]').click();
          assert.equal(document.documentElement.lang, language);
          assert.equal(document.querySelector('header').querySelectorAll(preAssessmentLinks).length, 0,
            page + ' ' + width + ' ' + language);
          assert.equal([...document.querySelectorAll('[data-publish]')].filter(el => el.dataset.publish === 'hold').length, 0);
          if (width === 390) {
            const burger = document.querySelector('.g-burger');
            burger.click();
            assert.equal(burger.getAttribute('aria-expanded'), 'true');
            assert.equal(document.querySelector('.g-menu').querySelectorAll(preAssessmentLinks).length, 0);
            document.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
            assert.equal(burger.getAttribute('aria-expanded'), 'false');
          }
        }
      } finally {
        window.close();
      }
      assert.deepEqual(errors, [], page + ' ' + width);
    }
  }
});
