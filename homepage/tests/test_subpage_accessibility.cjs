/* Subpage accessibility regressions; real page scripts, no network requests. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {JSDOM} = require('jsdom');

const home = path.resolve(__dirname, '..');
const pages = ['keunggulan', 'struktur', 'auditor', 'kegiatan', 'halal-haram', 'regulasi',
  'prosedur', 'biaya', 'ketentuan-logo', 'cakupan', 'layanan-kontak', 'berita'];
const css = fs.readFileSync(path.join(home, 'assets/glhac-sub.css'), 'utf8');
const shared = fs.readFileSync(path.join(home, 'assets/glhac-sub.js'), 'utf8');

function fixture(t, html) {
  const dom = new JSDOM(html, {url: 'https://glhac.com/', runScripts: 'outside-only',
    pretendToBeVisual: true});
  t.after(() => dom.window.close());
  const style = dom.window.document.createElement('style');
  style.textContent = css;
  dom.window.document.head.appendChild(style);
  return dom.window;
}

for (const page of pages) {
  test(page + ': translated headings never skip a level and the shared CSS clips root overflow', t => {
    const window = fixture(t, fs.readFileSync(path.join(home, page, 'index.html'), 'utf8'));
    const {document} = window;
    assert.ok([...document.querySelectorAll('link[rel="stylesheet"]')].some(link =>
      new URL(link.href).pathname === '/assets/glhac-sub.css'));
    for (const root of [document.documentElement, document.body]) {
      assert.equal(window.getComputedStyle(root).overflowX, 'clip');
    }
    assert.equal(window.getComputedStyle(document.querySelector('.g-head')).position, 'sticky');
    const dictionary = JSON.parse(document.getElementById('i18n').textContent);
    window.eval(shared);
    for (const language of ['ko', 'en', 'id']) {
      document.querySelector('.g-lang [data-lang="' + language + '"]').click();
      const headings = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6')];
      assert.equal(headings[0].tagName, 'H1');
      let previous = 0;
      for (const heading of headings) {
        const level = Number(heading.tagName[1]);
        assert.ok(level <= previous + 1, language + ': H' + previous + ' → ' + heading.tagName);
        previous = level;
        const translated = [...heading.querySelectorAll('[data-i18n]')];
        if (heading.hasAttribute('data-i18n')) translated.push(heading);
        for (const element of translated) {
          assert.equal(element.textContent, dictionary[element.dataset.i18n][language]);
        }
      }
    }
  });
}

test('every interactive element and tabindex target restores immediate focus indication', t => {
  const window = fixture(t, '');
  const rules = [...window.document.styleSheets[0].cssRules].filter(rule => rule.selectorText);
  // JSDOM cannot model browser pointer/keyboard modality; inspect the actual selectors.
  for (const target of ['a', 'button', 'summary', 'input', 'select', 'textarea', '[tabindex]']) {
    const rule = rules.find(rule => rule.selectorText.split(',').map(s => s.trim())
      .includes(target + ':focus-visible') && rule.style.getPropertyValue('outline'));
    assert.ok(rule, target + ' needs a focus-visible outline');
    assert.match(rule.style.getPropertyValue('outline'), /2px solid /);
    assert.equal(rule.style.getPropertyValue('outline-offset'), '2px');
    assert.equal(rule.style.getPropertyValue('transition'), 'none');
  }
  for (const rule of rules) {
    if (rule.style.getPropertyValue('outline')) {
      for (const selector of rule.selectorText.split(',')) {
        assert.ok(selector.includes(':focus-visible') || selector.includes('.g-preview'), selector);
      }
    }
  }
});

test('disabled form buttons change both colors and cursor without changing their dimensions', t => {
  const window = fixture(t, '<form class="g-form"><button class="g-btn">Send</button></form>');
  const button = window.document.querySelector('button');
  const rules = [...window.document.styleSheets[0].cssRules];
  const enabled = rules.find(rule => rule.selectorText === '.g-btn').style;
  const disabled = rules.find(rule => rule.selectorText === '.g-form button:disabled').style;
  // JSDOM does not resolve var() in background colors; check both color declarations.
  for (const property of ['background', 'color']) {
    assert.ok(disabled.getPropertyValue(property));
    assert.notEqual(disabled.getPropertyValue(property), enabled.getPropertyValue(property));
  }
  const before = window.getComputedStyle(button);
  button.disabled = true;
  const after = window.getComputedStyle(button);
  assert.equal(after.cursor, 'not-allowed');
  for (const property of ['fontSize', 'fontWeight', 'lineHeight', 'padding', 'borderWidth', 'borderStyle', 'borderRadius']) {
    assert.equal(after[property], before[property], property);
  }
});
