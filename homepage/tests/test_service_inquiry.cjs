/* Exercise the real public-page scripts with mocked fetch; no browser/network. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {JSDOM, VirtualConsole} = require('jsdom');

const home = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(home, 'layanan-kontak/index.html'), 'utf8');
const shared = fs.readFileSync(path.join(home, 'assets/glhac-sub.js'), 'utf8');
const script = fs.readFileSync(path.join(home, 'assets/glhac-service-inquiry.js'), 'utf8');
const boardHtml = fs.readFileSync(path.join(home, 'board/index.html'), 'utf8');
const fields = {f1: '테스트 회사', f2: '담당자', f3: 'contact@example.com', f4: '010-4928-1733',
  f5: 'packaging', f6: '2개 / 서울·부산', f7: '냉장 식품', f8: '포장 공정 인증 범위와 비용을 문의합니다.', password: 'glhac2026'};
const tick = () => new Promise(resolve => setImmediate(resolve));

function fixture(t, {language = 'ko', query = '', token = '', response, storageBlocked = false, apiBase} = {}) {
  const errors = [], calls = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', error => errors.push(error));
  const dom = new JSDOM(html, {url: 'https://glhac.com/layanan-kontak/' + query,
    runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole});
  const {window} = dom, {document} = window;
  t.after(() => { window.close(); assert.deepEqual(errors, []); });
  window.localStorage.setItem('glhac-language', language);
  if (token) window.localStorage.setItem('glhac_home_token', token);
  window.sessionStorage.setItem('glhac_ref', 'STALE-REF');
  window.localStorage.setItem('glhac_ref', 'STALE-LOCAL-REF');
  if (apiBase) window.GLHAC_API_BASE = apiBase;
  if (storageBlocked) Object.defineProperty(window, 'localStorage', {get() { throw new Error('Storage blocked'); }});
  window.fetch = async (url, options) => {
    calls.push({url, options});
    return response ? response(url, options) : {ok: true, json: async () => ({post_no: '20261216-00001', post_id: 'internal-id'})};
  };
  const form = document.querySelector('form');
  assert.equal(form.querySelector('[type=submit]').disabled, true, 'Do not POST to a static page before JS loads');
  window.eval(shared);
  window.eval(script);
  for (const [name, value] of Object.entries(fields)) form.elements.namedItem(name).value = value;
  return {window, document, form, calls, status: document.getElementById('service-inquiry-status'),
    dictionary: JSON.parse(document.getElementById('i18n').textContent),
    submit: async () => { form.dispatchEvent(new window.Event('submit', {bubbles: true, cancelable: true})); await tick(); }};
}

for (const language of ['ko', 'en', 'id']) {
  test('service inquiry uses board JSON and provides a translated receipt: ' + language, async t => {
    const {window, document, form, calls, status, dictionary, submit} = fixture(t, {language, query: '?ref=qa-123'});
    await submit();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, 'https://glhac.co.kr/board/posts');
    assert.equal(calls[0].options.method, 'POST');
    assert.equal(calls[0].options.headers['Content-Type'], 'application/json');
    assert.equal(calls[0].options.headers.Authorization, undefined);
    const payload = JSON.parse(calls[0].options.body);
    const boardCreate = boardHtml.match(/api\("\/board\/posts",[\s\S]*?JSON.stringify\(\{([\s\S]*?)\}\)/)[1];
    const boardFields = [...boardCreate.matchAll(/(\w+):/g)].map(match => match[1]).sort();
    assert.deepEqual(Object.keys(payload).sort(), boardFields);
    assert.equal(payload.title, '[물류·포장·프로세스 문의] 테스트 회사');
    assert.equal(payload.author_name, fields.f2);
    assert.equal(payload.contact, fields.f4);
    assert.equal(payload.password, fields.password);
    assert.equal(payload.ref, 'QA-123');
    assert.equal(payload.body, '분류: 물류·포장·프로세스 문의\n회사명: 테스트 회사\n담당자 이름: 담당자\n'
      + '이메일: contact@example.com\n전화번호: 010-4928-1733\n인증 분야: 포장\n'
      + '사업장 수·위치: 2개 / 서울·부산\n취급 품목: 냉장 식품\n문의 내용:\n' + fields.f8);
    assert.equal(status.hidden, false);
    assert.equal(status.querySelector('[data-inquiry-message]').textContent, dictionary.inquiry_success[language]);
    assert.equal(status.querySelector('[data-inquiry-post-number]').textContent, '20261216-00001');
    assert.equal(status.querySelector('[data-inquiry-board]').href, 'https://glhac.com/board/?ref=QA-123');
    assert.equal(form.elements.password.value, '');
    const remembered = JSON.parse(window.localStorage.getItem('glhac_my_posts'));
    assert.equal(remembered[0].id, '20261216-00001');
    assert.deepEqual(Object.keys(remembered[0]).sort(), ['at', 'id', 'title']);
    assert.equal(JSON.stringify(remembered).includes(fields.password), false);
    assert.equal(form.hasAttribute('aria-busy'), false);
    assert.equal(form.querySelector('[type=submit]').disabled, false);
    for (const next of ['en', 'id', 'ko']) {
      document.querySelector('.g-lang [data-lang="' + next + '"]').click();
      assert.equal(status.querySelector('[data-inquiry-message]').textContent, dictionary.inquiry_success[next]);
      assert.equal(status.querySelector('[data-inquiry-post-number]').textContent, '20261216-00001');
    }
  });

  for (const [httpStatus, key] of [[422, 'inquiry_invalid'], [429, 'inquiry_rate_limit'], [500, 'inquiry_failed']]) {
    test('translated HTTP failure keeps entries and permits retry: ' + language + '/' + httpStatus, async t => {
      const {form, calls, status, dictionary, submit} = fixture(t, {language,
        response: async () => ({ok: false, status: httpStatus, json: async () => ({detail: {message: '<script>bad</script>'}})})});
      await submit();
      assert.equal(calls.length, 1);
      assert.equal(status.querySelector('[data-inquiry-message]').textContent, dictionary[key][language]);
      assert.equal(status.querySelector('script'), null);
      for (const [name, value] of Object.entries(fields)) assert.equal(form.elements.namedItem(name).value, value);
      assert.equal(form.querySelector('[type=submit]').disabled, false);
      assert.equal(status.querySelector('[data-inquiry-receipt]').hidden, true);
    });
  }
}

test('auth headers, API override and URL-only ref match board without reviving storage', async t => {
  const {calls, submit} = fixture(t, {token: 'offline-token', apiBase: 'https://api.example.test///'});
  await submit();
  assert.equal(calls[0].url, 'https://api.example.test/board/posts');
  assert.equal(calls[0].options.headers.Authorization, 'Bearer offline-token');
  assert.equal(JSON.parse(calls[0].options.body).ref, null);
});

test('one request while pending; legacy post_id receipt works without storage', async t => {
  let finish;
  const {calls, form, status, submit} = fixture(t, {storageBlocked: true,
    response: () => new Promise(resolve => { finish = resolve; })});
  await submit();
  assert.equal(form.querySelector('[type=submit]').disabled, true);
  await submit();
  assert.equal(calls.length, 1);
  finish({ok: true, json: async () => ({post_id: 'legacy-post-id'})});
  await tick();
  assert.equal(status.querySelector('[data-inquiry-post-number]').textContent, 'legacy-post-id');
  assert.equal(form.querySelector('[type=submit]').disabled, false);
});

for (const response of [async () => { throw new TypeError('Network error'); }, async () => ({ok: true, json: async () => ({})})]) {
  test('unconfirmed receipt preserves entries and links to board without auto-retry', async t => {
    const {form, status, calls, dictionary, submit} = fixture(t, {response});
    await submit();
    assert.equal(calls.length, 1);
    assert.equal(status.querySelector('[data-inquiry-message]').textContent, dictionary.inquiry_unconfirmed.ko);
    assert.equal(status.querySelector('[data-inquiry-board]').hidden, false);
    assert.equal(form.elements.f8.value, fields.f8);
    assert.equal(form.querySelector('[type=submit]').disabled, false);
  });
}

test('required fields and board password rules block invalid requests', async t => {
  const {form, calls, submit} = fixture(t);
  form.elements.f3.value = '';
  await submit();
  assert.equal(calls.length, 0);
  form.elements.f3.value = fields.f3;
  for (const password of ['short', '01049281733', 'pw4928', '49-28-77']) {
    form.elements.password.value = password;
    await submit();
    assert.equal(calls.length, 0, password);
  }
});

test('all subpage menu destinations stay active after language changes', t => {
  const {document} = fixture(t, {query: '?ref=qa-123&lang=en'});
  const expected = ['keunggulan', 'struktur', 'auditor', 'kegiatan', 'halal-haram', 'regulasi',
    'prosedur', 'biaya', 'ketentuan-logo', 'cakupan', 'layanan-kontak', 'berita'].sort();
  for (const language of ['ko', 'en', 'id']) {
    document.querySelector('.g-lang [data-lang="' + language + '"]').click();
    const actual = new Set();
    for (const link of document.querySelectorAll('.g-sub a')) {
      assert.equal(link.hidden, false);
      const url = new URL(link.href), page = url.pathname.split('/').filter(Boolean)[0];
      if (page) actual.add(page);
      assert.equal(url.searchParams.get('ref'), 'QA-123');
    }
    assert.deepEqual([...actual].sort(), expected);
    assert.equal(document.documentElement.lang, language);
  }
});
