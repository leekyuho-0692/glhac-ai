'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '../app/static/preassess');
const PE = require(path.join(root, 'core.js'));
const dict = require(path.join(root, 'i18n.json'));

test('escape covers markup, quotes, ampersands and missing values', () => {
  assert.equal(PE.escape('<img src="x" onerror=\'alert(1)\'>&'), '&lt;img src=&quot;x&quot; onerror=&#39;alert(1)&#39;&gt;&amp;');
  assert.equal(PE.escape(null), '');
  assert.equal(PE.escape('한글 £ € Rp'), '한글 £ € Rp');
});

test('all three dictionaries have exactly the same nonempty keys', () => {
  assert.deepEqual(Object.keys(dict).sort(), ['en', 'id', 'ko']);
  const keys = Object.keys(dict.ko).sort();
  for (const lang of Object.keys(dict)) {
    assert.deepEqual(Object.keys(dict[lang]).sort(), keys);
    assert.ok(Object.values(dict[lang]).every(value => typeof value === 'string' && value.trim()));
    for (const key of [...PE.states, ...PE.sections]) assert.ok(dict[lang][key]);
  }
  const app = fs.readFileSync(path.join(root, 'app.js'), 'utf8');
  for (const match of app.matchAll(/\bt\('([^']+)'\)/g)) assert.ok(dict.ko[match[1]], match[1]);
  for (const key of ['approval_pending', 'approvals', 'approve', 'return', 'approval_reason', 'co_required']) {
    for (const lang of Object.keys(dict)) assert.equal(dict[lang][key], undefined);
  }
  assert.doesNotMatch(app, /approval|co_required/i);
});

test('applicant sees waiting until final, never sees a draft', () => {
  for (const state of PE.states) assert.equal(PE.statusView(state, 'applicant').showDraft, false);
  assert.equal(PE.statusView('in_review', 'applicant').waiting, true);
  assert.equal(PE.statusView('in_review', 'applicant').canDownload, false);
  assert.equal(PE.statusView('supplement', 'applicant').submitKey, 'resubmit');
  assert.equal(PE.statusView('supplement', 'applicant').canUpload, true);
  assert.equal(PE.statusView('ready', 'applicant').canDownload, true);
  assert.equal(PE.statusView('reject', 'applicant').canUpload, false);
  assert.equal(PE.statusView('<script>', 'applicant').key, 'in_review');
});

test('only reviewer and admin can see the draft presentation', () => {
  for (const role of ['auditor', 'admin']) {
    assert.equal(PE.statusView('in_review', role).showDraft, true);
    assert.equal(PE.statusView('in_review', role).canUpload, false);
  }
  assert.equal(PE.statusView('in_review', 'consultant').showDraft, false);
});

test('polling waits for queued, unparsed and verification-pending documents', () => {
  assert.equal(PE.analysisPending([{confidence: null}]), true);
  assert.equal(PE.analysisPending([{confidence: .99, autoparse_queued: true}]), true);
  assert.equal(PE.analysisPending([{analysis_pending: true}]), true);
  assert.equal(PE.analysisPending([{confidence: 0, fields: {_ocr_error: 'CORRUPT'}}]), false);
  assert.equal(PE.analysisPending([{confidence: null, fields: {_ocr_error: 'CORRUPT'}}]), false);
  assert.equal(PE.analysisPending([{confidence: .99}]), false);
});

test('supplement rows preserve custom names and emit only bounded public fields', () => {
  assert.deepEqual(PE.requestItems([{doc_type: 'material_list', note: ' Origin ', hidden: 'private'},
    {doc_type: 'other', custom: ' Custom document ', note: '<script>'}]), [
    {doc_type: 'material_list', note: 'Origin'}, {doc_type: 'other', custom: 'Custom document', note: '<script>'}
  ]);
  const items = PE.requestItems(Array(60).fill({doc_type: 'other', custom: 'x'.repeat(200), note: 'n'.repeat(1100)}));
  assert.equal(items.length, 50); assert.equal(items[0].custom.length, 100); assert.equal(items[0].note.length, 1000);
});

test('real renderer uses text nodes and no HTML or inline event sinks', () => {
  const source = fs.readFileSync(path.join(root, 'app.js'), 'utf8');
  assert.doesNotMatch(source, /innerHTML|outerHTML|insertAdjacentHTML|document\.write\(/);
  assert.doesNotMatch(source, /setAttribute\(['"]on/i);
  assert.match(source, /node\.textContent = String\(text\)/);
  assert.match(source, /await state\.uploadTask/);
  assert.match(source, /upload_id: item\.id/);
});

// Run the actual SPA against a minimal DOM and controlled transport. No browser
// installation is required in CI; async upload/analysis boundaries stay explicit.
async function appHarness(role = 'applicant', lang = 'en', uploadMaxMb = 20, options = {}) {
  const vm = require('node:vm');
  class Element {
    constructor(tag) {this.tagName = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.value = ''; this._text = ''; this.classList = {add() {}, remove() {}};}
    set textContent(value) {this._text = String(value); this.children = [];}
    get textContent() {return this._text + this.children.map(c => c.textContent).join('');}
    append(...children) {for (const c of children) {c.parent = this; this.children.push(c);}}
    replaceChildren(...children) {this.children = []; this._text = ''; this.append(...children);}
    setAttribute(key, value) {this.attributes[key] = value;}
    addEventListener(key, listener) {(this.listeners[key] ||= []).push(listener);}
    async fire(key, event = {}) {
      for (const listener of this.listeners[key] || []) await listener({preventDefault() {}, dataTransfer: {files: []}, ...event});
    }
    remove() {this.parent.children = this.parent.children.filter(c => c !== this);}
  }
  const nodes = ['header', 'main', 'message'].map(id => Object.assign(new Element('div'), {id}));
  const all = () => {const out = []; const walk = n => {out.push(n); n.children.forEach(walk);}; nodes.forEach(walk); return out;};
  const get = id => all().find(n => n.id === id);
  const company = '<img src=x onerror=alert(1)> Agency';
  const model = {case_id: 'case1', company_name: company, created_at: '2026-12-08', status: 'draft_pending',
    documents: [], analysis_pending: false, doc_request_history: [], result: null, can_finalize: true,
    scheme: 'product', request_doc_types: ['material_list', 'halal_certificate', 'other'],
    required_doc_types: ['nib_business_license', 'material_list', 'halal_certificate']};
  if (role && role !== 'applicant') {
    model.status = 'in_review'; model.draft = {event_id: 'draft1', recommendation: 'supplement',
      sections: Object.fromEntries(PE.sections.map(key => [key, {ok: false, verdict: 'supplement',
        grounds: [{text: '<script>alert(1)</script>'}], confirmation_needed: [{value: 'Korea'}]}]))};
  }
  const calls = [], xhrs = [], timers = [], intervals = [];
  const responses = new Map();
  let docs = [];
  const fetch = async (url, options = {}) => {
    calls.push({url, method: options.method, body: options.body ? JSON.parse(options.body) : null});
    if (responses.has(url)) {
      const response = responses.get(url);
      return new Response(response.body, {status: response.status});
    }
    let data;
    if (url === '/pe/config') data = {upload_max_mb: uploadMaxMb, org_name: company, default_lang: 'en', reviewer_configured: true, timezone: 'Asia/Seoul', doc_types: {ko: {nib_business_license: '사업자등록증', factory_registration: '공장등록증', material_list: '원재료 목록', halal_certificate: '할랄 인증서'}, en: {nib_business_license: 'Business registration', factory_registration: 'Factory registration', material_list: 'Material list', halal_certificate: 'Halal certificate'}, id: {nib_business_license: 'NIB', factory_registration: 'Registrasi pabrik', material_list: 'Daftar bahan', halal_certificate: 'Sertifikat halal'}}};
    else if (url === '/pre/i18n.json') data = dict;
    else if (url === '/auth/me') data = {role, username: 'test'};
    else if (url === '/auth/register') data = {role: 'applicant', username: 'new-company', token: 'new-token'};
    else if (url === '/pe/cases' && options.method === 'POST') data = model;
    else if (url === '/pe/cases') data = {items: [model]};
    else if (url.startsWith('/cases/case1/documents')) data = docs;
    else if (url === '/pe/cases/case1/submit') {model.status = 'in_review'; data = {ok: true};}
    else if (url === '/pe/cases/case1/intake-notice/resend') {
      model.intake_notice = {...model.intake_notice, status: 'queued', event_id: 'retry'};
      data = {ok: true};
    }
    else if (url === '/pe/cases/case1/finalize') {
      const body = JSON.parse(options.body); model.status = body.verdict;
      model.result = {...body, doc_request_items: body.doc_request_items.map(item => ({
        doc_type: item.doc_type === 'other' ? item.custom : item.doc_type, note: item.note})),
        finalized_by: 'reviewer', at: '2026-12-08'}; data = {ok: true};
    }
    else if (url === '/pe/cases/case1' || url.startsWith('/pe/cases/case1?lang=')) data = model;
    else throw new Error('Unexpected request: ' + url);
    if (url === '/pe/config') {
      if (configOptions.fail) throw new Error('Config unavailable');
      if (Object.hasOwn(configOptions, 'data')) data = configOptions.data;
    }
    return new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  };
  class XHR {
    constructor() {this.upload = {}; this.status = 200; this.responseText = '{}';}
    open(method, url) {this.url = url;}
    setRequestHeader() {}
    send(body) {this.body = JSON.parse(body); xhrs.push(this);}
    abort() {this.onabort();}
    finish() {
      const id = 'doc' + (docs.length + 1);
      docs.push({document_id: id, confidence: null, fields: {}});
      model.documents.push({document_id: id, filename: this.body.filename || 'archive-evidence.pdf',
        doc_type: 'other', recognized: false, analysis_pending: true});
      if (this.url.endsWith('/intake-zip-stream') && this.responseText === '{}') {
        this.responseText = 'data: {"type":"result","skipped_entries":0}\n\n';
      }
      model.analysis_pending = true; this.onload(); this.onloadend();
    }
  }
  class Reader {
    readAsDataURL() {this.result = 'data:application/pdf;base64,cGRm'; queueMicrotask(() => this.onload());}
  }
  const context = {PE, document: {createElement: tag => new Element(tag), getElementById: get, documentElement: {}},
    window: {addEventListener() {}}, sessionStorage: {getItem: () => role ? 'token' : null, setItem() {}, removeItem() {}},
    localStorage: {getItem: () => lang, setItem() {}}, fetch, AbortController, DOMException,
    FileReader: Reader, XMLHttpRequest: XHR, crypto: require('node:crypto').webcrypto,
    setInterval(callback) {intervals.push(callback);}, setTimeout(callback, ms) {if (ms === 2500) timers.push(callback);}, URL};
  const configOptions = options;
  await vm.runInNewContext(fs.readFileSync(path.join(root, 'app.js'), 'utf8'), context);
  const click = text => {const node = all().find(n => n.tagName === 'button' && n.textContent === text); assert.ok(node, text); return node.fire('click');};
  return {all, get, click, calls, xhrs, timers, intervals, model, company, responses,
    completeAnalysis() {docs.forEach(d => {d.confidence = .99;}); model.analysis_pending = false;
      model.documents.forEach(d => {d.analysis_pending = false;});}};
}
const tick = () => new Promise(resolve => setImmediate(resolve));

for (const lang of ['ko', 'en', 'id']) {
  for (const mb of [20, 200]) {
    test(`real ${lang} uploads and messages follow the ${mb}MB server limit`, async () => {
      const app = await appHarness('applicant', lang, mb); await app.click(app.company);
      assert.ok(app.get('main').textContent.includes(dict[lang].formats.replace('{mb}', mb)));
      assert.ok(!app.get('main').textContent.includes('{mb}'));
      const input = app.all().find(n => n.type === 'file');
      input.files = [{name: 'allowed.pdf', size: mb * 1024 * 1024},
        {name: 'too-large.pdf', size: (mb === 20 ? 25 : 201) * 1024 * 1024},
        {name: 'boundary.zip', size: mb * 1024 * 1024}];
      await input.fire('change'); await tick();
      assert.equal(app.xhrs.length, 1);
      assert.equal(app.xhrs[0].body.filename, 'allowed.pdf');
      app.xhrs[0].finish(); await tick();
      assert.equal(app.xhrs.length, 2);
      assert.equal(app.xhrs[1].url, '/cases/case1/intake-zip-stream');
      app.xhrs[1].finish(); await tick();
      assert.equal(app.get('message').textContent, dict[lang].too_large.replace('{mb}', mb));
      assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].retry));
    });
  }
  test(`real ${lang} server size errors use the configured limit`, async () => {
    for (const code of ['UPLOAD_TOO_LARGE', 'ZIP_TOO_LARGE']) {
      const app = await appHarness('applicant', lang, 200); await app.click(app.company);
      const input = app.all().find(n => n.type === 'file');
      input.files = [{name: 'evidence.pdf', size: 3}]; await input.fire('change'); await tick();
      app.xhrs[0].status = 413; app.xhrs[0].responseText = JSON.stringify({detail: {code}});
      app.xhrs[0].onload(); app.xhrs[0].onloadend(); await tick();
      assert.equal(app.get('message').textContent, dict[lang].too_large.replace('{mb}', 200));
    }
  });
}

for (const lang of ['ko', 'en', 'id']) {
  for (const [name, mb, options] of [
    ['missing', undefined, {data: {}}], ['null', null, {}], ['string', '200', {}],
    ['zero', 0, {}], ['over cap', 201, {}], ['1025', 1025, {}],
    ['null config', undefined, {data: null}], ['config failure', undefined, {fail: true}]
  ]) {
    test(`real ${lang} upload limit falls back to 20MB for ${name}`, async () => {
      const app = await appHarness('applicant', lang, mb, options); await app.click(app.company);
      assert.ok(app.get('main').textContent.includes(dict[lang].formats.replace('{mb}', 20)));
      const input = app.all().find(n => n.type === 'file');
      input.files = [{name: 'over.pdf', size: 21 * 1024 * 1024}];
      await input.fire('change'); await tick();
      assert.equal(app.xhrs.length, 0);
      assert.equal(app.get('message').textContent, dict[lang].too_large.replace('{mb}', 20));
      const freshInput = app.all().find(n => n.type === 'file');
      freshInput.files = [{name: 'allowed.pdf', size: 20 * 1024 * 1024}];
      await freshInput.fire('change'); await tick();
      assert.equal(app.xhrs.length, 1);
      app.xhrs[0].finish(); await tick();
    });
  }
  for (const [name, body, expected] of [
    ['server limit', JSON.stringify({detail: {code: 'UPLOAD_TOO_LARGE', max_bytes: 5 * 1024 * 1024}}), 5],
    ['unknown JSON code', JSON.stringify({detail: {code: 'PROXY_LIMIT'}}), 200],
    ['HTML proxy', '<html>Request Entity Too Large</html>', 200],
    ['null JSON', 'null', 200],
    ['invalid max_bytes', JSON.stringify({detail: {max_bytes: 0}}), 200]
  ]) {
    for (const transport of ['xhr', 'fetch']) {
      test(`real ${lang} ${transport} 413 uses too_large for ${name}`, async () => {
        const app = await appHarness('applicant', lang, 200); await app.click(app.company);
        if (transport === 'xhr') {
          const input = app.all().find(n => n.type === 'file');
          input.files = [{name: 'evidence.zip', size: 3}]; await input.fire('change'); await tick();
          app.xhrs[0].status = 413; app.xhrs[0].responseText = body;
          app.xhrs[0].onload(); app.xhrs[0].onloadend(); await tick();
        } else {
          app.responses.set('/notifications?lang=' + lang, {status: 413, body});
          await app.click(dict[lang].notification);
        }
        assert.equal(app.get('message').textContent, dict[lang].too_large.replace('{mb}', expected));
      });
    }
  }
  test(`real ${lang} busy uploads offer retry`, async () => {
    const app = await appHarness('applicant', lang, 200); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = [{name: 'evidence.pdf', size: 3}]; await input.fire('change'); await tick();
    app.xhrs[0].status = 429; app.xhrs[0].responseText = JSON.stringify({detail: {code: 'BUSY'}});
    app.xhrs[0].onload(); app.xhrs[0].onloadend(); await tick();
    assert.equal(app.get('message').textContent, dict[lang].busy);
    assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].retry));
  });
}

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} signup asks only for account, email, password and consent`, async () => {
    const app = await appHarness(null, lang);
    await app.click(dict[lang].signup);
    const fields = app.all().filter(n => n.tagName === 'input' && n.type !== 'checkbox');
    assert.deepEqual(fields.map(n => n.name).sort(), ['email', 'password', 'username']);
    assert.equal(fields.find(n => n.name === 'password').minLength, 8);
    const consent = app.all().find(n => n.type === 'checkbox');
    assert.equal(consent.required, true);
    assert.ok(app.get('main').textContent.includes(dict[lang].signup_documents_hint));
    fields.find(n => n.name === 'username').value = 'new-company';
    fields.find(n => n.name === 'email').value = 'office@example.com';
    fields.find(n => n.name === 'password').value = 'password-123'; consent.checked = true;
    await app.all().find(n => n.tagName === 'form').fire('submit');
    assert.deepEqual(app.calls.find(c => c.url === '/auth/register').body,
      {username: 'new-company', password: 'password-123', company_email: 'office@example.com', email_consent: true});
    assert.ok(!app.calls.some(c => /ocr-extract|documents|intake-zip-stream/.test(c.url)));
    await app.click(dict[lang].new_case);
    assert.equal(app.all().find(n => n.name === 'company_optional').required, false);
    await app.all().find(n => n.tagName === 'form').fire('submit');
    assert.deepEqual(app.calls.find(c => c.url === '/pe/cases' && c.method === 'POST').body, {company_name: ''});
  });

  test(`real ${lang} checklist distinguishes recognized, pending, missing and unknown documents`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.documents = [
      {filename: '<registration>.pdf', doc_type: 'nib_business_license', recognized: true, analysis_pending: false},
      {filename: 'materials.pdf', doc_type: 'material_list', recognized: false, analysis_pending: true},
      {filename: '<unknown>.pdf', doc_type: 'other', recognized: false, analysis_pending: false}];
    await app.click(app.company);
    const checklist = app.all().find(n => n.className === 'card document-checklist');
    const rows = checklist.children.find(n => n.tagName === 'ul').children;
    assert.equal(rows.length, 3);
    assert.ok(rows[0].textContent.includes(dict[lang].required));
    assert.ok(rows[0].textContent.includes(dict[lang].recognized));
    assert.ok(rows[0].textContent.includes(dict[lang].uploaded));
    assert.ok(rows[1].textContent.includes(dict[lang].analysis));
    assert.ok(rows[2].textContent.includes(dict[lang].not_uploaded));
    assert.ok(app.get('main').textContent.includes(dict[lang].unrecognized));
    assert.ok(app.get('main').textContent.includes(dict[lang].upload_hint));
    const drop = app.all().find(n => n.className === 'drop');
    assert.ok(app.get('main').children.indexOf(checklist) < app.get('main').children.indexOf(drop.parent));
    assert.ok(!app.all().find(n => n.type === 'file').disabled);
    assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
  });

  for (const role of ['applicant', 'auditor']) {
    test(`real ${lang} ${role} list and detail use the server pending-company flag`, async () => {
      const app = await appHarness(role, lang);
      app.model.company_name = null; app.model.company_name_pending = true;
      await app.click(dict[lang].refresh);
      assert.ok(app.get('main').textContent.includes(dict[lang].company_pending));
      assert.ok(!app.get('main').textContent.includes('My Company'));
      await app.click(dict[lang].company_pending);
      assert.equal(app.all().find(n => n.tagName === 'h1').textContent, dict[lang].company_pending);
    });
  }
}

test('checklist follows the server scheme requirements without adding product-only documents', async () => {
  const app = await appHarness(); app.model.scheme = 'logistics';
  app.model.required_doc_types = ['nib_business_license', 'vehicle_list'];
  await app.click(app.company);
  const list = app.all().find(n => n.className === 'card document-checklist').children.find(n => n.tagName === 'ul');
  assert.equal(list.children.length, 2);
  assert.ok(!list.textContent.includes('Material list'));
  assert.ok(!list.textContent.includes('Halal certificate'));
});

test('pre-assessment checklist keeps factory registration and omits the later SJPH manual', async () => {
  const app = await appHarness();
  app.model.required_doc_types = ['nib_business_license', 'factory_registration', 'material_list'];
  await app.click(app.company);
  const list = app.all().find(n => n.className === 'card document-checklist').children.find(n => n.tagName === 'ul');
  assert.equal(list.children.length, 3);
  assert.ok(list.children[1].textContent.includes('Factory registration'));
  assert.ok(list.children[1].textContent.includes(dict.en.not_uploaded));
  assert.doesNotMatch(list.textContent, /SJPH|sjph_manual/);
});

test('multiple mixed archives and files use supported endpoints and allow later single uploads and drops', async () => {
  const app = await appHarness(); await app.click(app.company);
  let input = app.all().find(n => n.type === 'file');
  assert.equal(input.multiple, true);
  for (const ext of ['.pdf', '.zip', '.rar', '.7z']) assert.ok(input.accept.split(',').includes(ext));
  for (const lang of ['ko', 'en', 'id']) assert.match(dict[lang].formats, /ZIP, RAR, 7z/);
  const files = ['first.pdf', 'batch.ZIP', 'batch.RAR', 'batch.7Z', 'last.pdf'];
  input.files = files.map(name => ({name, size: 3})); input.value = 'old-selection'; await input.fire('change');
  assert.equal(input.value, '');
  for (let i = 0; i < files.length; i++) {
    await tick(); assert.equal(app.xhrs.length, i + 1);
    const archive = i > 0 && i < 4;
    assert.equal(app.xhrs[i].url, '/cases/case1/' + (archive ? 'intake-zip-stream' : 'documents'));
    assert.equal(!!app.xhrs[i].body.zip_b64, archive);
    if (!archive) assert.equal(app.xhrs[i].body.filename, files[i]);
    app.xhrs[i].finish(); await tick();
  }
  input = app.all().find(n => n.type === 'file'); assert.ok(!input.disabled);
  input.files = [{name: 'extra.pdf', size: 3}]; await input.fire('change'); await tick();
  assert.equal(app.xhrs[5].body.filename, 'extra.pdf'); app.xhrs[5].finish(); await tick();
  const drop = app.all().find(n => n.className === 'drop');
  await drop.fire('drop', {dataTransfer: {files: [{name: 'dropped.pdf', size: 3}]}}); await tick();
  assert.equal(app.xhrs[6].body.filename, 'dropped.pdf'); app.xhrs[6].finish(); await tick();
  assert.equal(app.model.documents.length, 7);
  assert.ok(!app.get('message').textContent);
});

test('supported RAR/7z stream errors remain failed uploads with a retry action', async () => {
  for (const name of ['proof.rar', 'proof.7z']) {
    const app = await appHarness(); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = [{name, size: 3}]; await input.fire('change'); await tick();
    app.xhrs[0].responseText = 'data: {"type":"error","message":"invalid archive"}\n\n';
    app.xhrs[0].finish(); await tick();
    assert.equal(app.get('message').textContent, dict.en.archive_incomplete);
    assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict.en.retry));
  }
});

test('analysis completion updates the pending company name and checklist without a manual refresh', async () => {
  const app = await appHarness();
  app.model.company_name = null; app.model.company_name_pending = true;
  app.model.analysis_pending = true;
  app.model.documents = [{filename: 'registration.pdf', doc_type: 'other', analysis_pending: true, recognized: false}];
  await app.click(app.company);
  assert.equal(app.all().find(n => n.tagName === 'h1').textContent, dict.en.company_pending);
  app.model.company_name = 'Registered Company'; app.model.company_name_pending = false;
  app.model.analysis_pending = false;
  Object.assign(app.model.documents[0], {doc_type: 'nib_business_license', analysis_pending: false, recognized: true});
  await app.intervals[0]();
  assert.equal(app.all().find(n => n.tagName === 'h1').textContent, 'Registered Company');
  const checklist = app.all().find(n => n.className === 'card document-checklist');
  assert.ok(checklist.children.find(n => n.tagName === 'ul').children[0].textContent.includes(dict.en.recognized));
  const reads = app.calls.length; await app.intervals[0]();
  assert.equal(app.calls.length, reads, 'Completed draft preparation does not keep polling');
});

test('real applicant UI treats hostile strings as text and awaits upload AND analysis before submitting', async () => {
  const app = await appHarness();
  assert.ok(app.get('header').textContent.includes(app.company));
  assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
  await app.click(app.company);
  const input = app.all().find(n => n.type === 'file'); assert.ok(input);
  input.files = [{name: '<svg onload=x>.pdf', size: 3}];
  await input.fire('change');
  const submitting = app.click(dict.en.submit);
  await tick(); assert.equal(app.xhrs.length, 1);
  assert.ok(!app.calls.some(c => c.url.endsWith('/submit')));
  app.xhrs[0].finish(); await tick(); await tick();
  assert.ok(!app.calls.some(c => c.url.endsWith('/submit')));
  assert.equal(app.timers.length, 1);
  app.completeAnalysis(); app.timers.shift()(); await submitting;
  assert.equal(app.calls.filter(c => c.url.endsWith('/submit')).length, 1);
  assert.ok(app.get('main').textContent.includes(dict.en.waiting));
  assert.ok(!app.get('main').textContent.includes(dict.en.ai_draft));
});

test('attachments and unsupported formats can submit without waiting for text extraction', async () => {
  for (const [filename, status] of [['production.mp4', 'attached'], ['legacy.hwp', 'unsupported']]) {
    const app = await appHarness(); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = [{name: filename, size: 3}]; await input.fire('change');
    await tick(); app.xhrs[0].finish(); await tick(); await tick();
    app.model.analysis_pending = false;
    Object.assign(app.model.documents[0], {status, status_label: dict.en['intake_doc_' + status], analysis_pending: false});
    const submitting = app.click(dict.en.submit);
    await tick();
    assert.equal(app.calls.filter(c => c.url.endsWith('/submit')).length, 1);
    assert.equal(app.timers.length, 0);
    await submitting;
  }
});

test('real reviewer UI preserves edited sections and requires a rejection reason', async () => {
  const app = await appHarness('auditor'); await app.click(app.company);
  assert.ok(app.get('main').textContent.includes(dict.en.ai_draft));
  assert.ok(app.get('main').textContent.includes('<script>alert(1)</script>'));
  assert.equal(app.all().filter(n => n.tagName === 'script').length, 0);
  await app.click(dict.en.confirm_reject);
  assert.equal(app.get('message').textContent, dict.en.reason_required);
  assert.equal(app.calls.filter(c => c.url.endsWith('/finalize')).length, 0);
  const section = app.all().find(n => n.tagName === 'select' && n.attributes['aria-label'] === dict.en.documents);
  section.value = 'true'; section.onchange();
  const note = app.all().find(n => n.name === 'reason'); note.value = 'Source evidence missing'; note.oninput();
  await app.click(dict.en.confirm_reject);
  const body = app.calls.find(c => c.url.endsWith('/finalize')).body;
  assert.equal(body.verdict, 'reject'); assert.equal(body.sections.documents.ok, true);
  assert.equal(body.pe_draft_id, 'draft1'); assert.equal(body.note, 'Source evidence missing');
  assert.ok(app.get('main').textContent.includes(dict.en.result));
});

test('stale draft permits resubmission while final cases remain protected', () => {
  assert.equal(PE.statusView('in_review', 'applicant', {draft_outdated: true}).canUpload, true);
  assert.equal(PE.statusView('in_review', 'applicant', {draft_outdated: true}).submitKey, 'resubmit');
  for (const status of ['ready', 'reject']) assert.equal(PE.statusView(status, 'applicant', {draft_outdated: true}).canUpload, false);
});

test('dates use configured local time to minutes including fractional offsets and date rollover', () => {
  const raw = '2026-12-08T01:50:36.965138';
  assert.equal(PE.formatDate(raw, 'Asia/Seoul'), '2026-12-08 10:50 (UTC+9)');
  assert.equal(PE.formatDate(raw + 'Z', 'Asia/Jakarta'), '2026-12-08 08:50 (UTC+7)');
  assert.equal(PE.formatDate(raw, 'Asia/Kolkata'), '2026-12-08 07:20 (UTC+5:30)');
  assert.equal(PE.formatDate(raw, 'America/New_York'), '2026-12-07 20:50 (UTC-5)');
  assert.equal(PE.formatDate('invalid', 'UTC'), '');
  for (const zone of [undefined, null, '', ' ', 'Invalid/Zone', '/Asia/Seoul']) {
    assert.equal(PE.formatDate(raw, zone), '2026-12-08 10:50 (UTC+9)');
  }
});

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} UI prevents inconsistent ready then accepts all three corrected sections`, async () => {
    const app = await appHarness('auditor', lang); await app.click(app.company);
    await app.click(dict[lang].confirm_ready);
    assert.equal(app.get('message').textContent, dict[lang].sections_not_ok);
    assert.ok(!app.calls.some(c => c.url.endsWith('/finalize')));
    for (const key of PE.sections) {
      const select = app.all().find(n => n.tagName === 'select' && n.attributes['aria-label'] === dict[lang][key]);
      select.value = 'true'; select.onchange();
    }
    await app.click(dict[lang].confirm_ready);
    assert.equal(app.calls.find(c => c.url.endsWith('/finalize')).body.verdict, 'ready');
    assert.ok(!app.get('main').textContent.includes('T01:50'));
  });

  test(`real ${lang} request rows use labels, support custom names and publish labels`, async () => {
    const app = await appHarness('auditor', lang); await app.click(app.company);
    await app.click(dict[lang].add_item);
    let select = app.all().find(n => n.tagName === 'select' && n.attributes['aria-label'] === dict[lang].document_type);
    assert.ok(select.children.every(n => !n.textContent.includes('halal_certificate')));
    select.value = 'halal_certificate'; select.onchange();
    let note = app.all().find(n => n.name === 'request_note'); note.value = 'Certificate evidence'; note.oninput();
    await app.click(dict[lang].add_item);
    select = app.all().filter(n => n.tagName === 'select' && n.attributes['aria-label'] === dict[lang].document_type)[1];
    select.value = 'other'; select.onchange();
    const custom = app.all().find(n => n.name === 'custom_document');
    assert.equal(custom.required, true);
    for (const value of ['', '   ']) {
      custom.value = value; custom.oninput();
      await app.click(dict[lang].request_supplement);
      assert.equal(app.get('message').textContent, dict[lang].custom_required);
      assert.ok(!app.calls.some(c => c.url.endsWith('/finalize')));
    }
    custom.value = 'Custom <document>'; custom.oninput();
    note = app.all().filter(n => n.name === 'request_note')[1]; note.value = 'Extra evidence'; note.oninput();
    await app.click(dict[lang].request_supplement);
    const items = app.calls.find(c => c.url.endsWith('/finalize')).body.doc_request_items;
    assert.deepEqual(items, [{doc_type: 'halal_certificate', note: 'Certificate evidence'}, {doc_type: 'other', custom: 'Custom <document>', note: 'Extra evidence'}]);
    assert.ok(!app.get('main').textContent.includes('halal_certificate'));
    assert.ok(app.get('main').textContent.includes('Custom <document>'));
  });

  test(`real ${lang} file chooser uses a hidden native input and translated selection count`, async () => {
    const app = await appHarness('applicant', lang); await app.click(app.company);
    let input = app.all().find(n => n.type === 'file');
    assert.equal(input.hidden, true);
    assert.ok(app.get('main').textContent.includes(dict[lang].choose));
    assert.ok(app.get('main').textContent.includes(dict[lang].no_files_selected));
    input.files = [{name: 'proof.pdf', size: 3}]; await input.fire('change');
    assert.ok(app.get('main').textContent.includes(dict[lang].files_selected.replace('{count}', '1')));
  });
}

test('real stale-draft applicant UI exposes resubmit and reviewer UI waits for new draft', async () => {
  const applicant = await appHarness(); applicant.model.status = 'in_review'; applicant.model.draft_outdated = true;
  await applicant.click(applicant.company);
  assert.ok(applicant.get('main').textContent.includes(dict.en.resubmit_changed));
  assert.ok(applicant.all().some(n => n.tagName === 'button' && n.textContent === dict.en.resubmit));
  const reviewer = await appHarness('auditor'); reviewer.model.draft_outdated = true;
  await reviewer.click(reviewer.company);
  assert.ok(reviewer.get('main').textContent.includes(dict.en.awaiting_resubmission));
  assert.ok(!reviewer.all().some(n => n.tagName === 'button' && n.textContent === dict.en.confirm_ready));
});

test('reviewer list never requests approvals and finalize immediately shows the result', async () => {
  const app = await appHarness('auditor'); await app.click(app.company);
  const note = app.all().find(n => n.name === 'reason'); note.value = 'Reviewed'; note.oninput();
  await app.click(dict.en.confirm_reject);
  assert.equal(app.calls.filter(c => c.url.endsWith('/finalize')).length, 1);
  assert.ok(!app.calls.some(c => c.url.includes('approvals')));
  assert.equal(app.get('message').textContent, dict.en.saved);
  assert.ok(app.get('main').textContent.includes(dict.en.result));
});

test('real material UI separates suspects, retains placeholder and presents translated risk badges', async () => {
  const app = await appHarness('auditor');
  Object.assign(app.model.draft.sections.materials, {
    materials: [{name: 'Gelatin', needs_confirmation: true, risk_reasons: ['animal', 'no_halal_cert']},
      {name: 'Gula Pasir', needs_confirmation: false, risk_reasons: []}], confirmation_needed: [],
    suspect_candidates: [{value: 'Germany', suspect: 'country'}, {value: 'PT Bogasari', suspect: 'company'},
      {value: 'ID00112345', suspect: 'certificate'}, {value: '-', suspect: 'empty'}]
  });
  app.model.draft.sections.process.process_steps = ['Penerimaan bahan'];
  await app.click(app.company);
  const materials = app.all().find(n => n.className === 'material-judgments');
  const suspects = app.all().find(n => n.className === 'suspect-candidates');
  assert.ok(materials.textContent.includes('Gelatin') && materials.textContent.includes('Gula Pasir'));
  assert.ok(materials.textContent.includes(dict.en.risk_animal) && materials.textContent.includes(dict.en.risk_no_halal_cert));
  assert.ok(!materials.textContent.includes('Germany'));
  assert.ok(suspects.textContent.includes('Germany') && suspects.textContent.includes('ID00112345'));
  assert.ok(suspects.textContent.includes('-') && suspects.textContent.includes(dict.en.suspect_empty));
  assert.ok(!app.get('main').textContent.includes('| Penerimaan'));
});

test('applicant result and history resolve document labels without exposing internal codes', async () => {
  const app = await appHarness();
  app.model.status = 'supplement'; app.model.result = {verdict: 'supplement', sections: {},
    finalized_by: 'reviewer', at: '2026-12-08T01:50:36.965138', doc_request_items: [{doc_type: 'halal_certificate', note: 'Supply proof'}]};
  app.model.doc_request_history = [{round: 1, items: [{doc_type: 'material_list', note: 'Origin'}]}];
  await app.click(app.company);
  const text = app.get('main').textContent;
  assert.ok(text.includes('Halal certificate') && text.includes('Material list'));
  assert.ok(!text.includes('halal_certificate') && !text.includes('material_list'));
  assert.ok(text.includes('2026-12-08 10:50 (UTC+9)') && !text.includes('965138'));
  assert.equal(PE.docLabel('internal_legacy_code', {}, 'Other'), 'Other');
  for (const lang of ['ko', 'en', 'id']) {
    assert.equal(PE.docLabel('other', {other: 'legacy'}, dict[lang].other), dict[lang].other);
  }
});

test('request choices follow case types and place Other last exactly once', async () => {
  assert.deepEqual(PE.requestTypes(['other', 'material_list', 'other', 'material_list']), ['material_list', 'other']);
  for (const types of [['material_list', 'halal_certificate', 'other'],
                       ['warehouse_layout', 'vehicle_list', 'other']]) {
    const app = await appHarness('auditor'); app.model.request_doc_types = types;
    await app.click(app.company); await app.click(dict.en.add_item);
    const select = app.all().find(n => n.tagName === 'select' && n.attributes['aria-label'] === dict.en.document_type);
    assert.deepEqual(select.children.map(n => n.value), types);
    assert.equal(select.children.at(-1).textContent, dict.en.other);
    assert.ok(types.includes(select.value));
  }
});

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} material UI shows unverified certificate mentions and retains suspects`, async () => {
    const app = await appHarness('auditor', lang);
    Object.assign(app.model.draft.sections.materials, {
      materials: [{name: 'Perisa Vanila', needs_confirmation: true, risk_reasons: ['cert_number_present'], certificate_numbers: ['LPPOM-0012']}],
      confirmation_needed: [{value: 'Pending Material', risk_reasons: ['cert_number_present'], certificate_numbers: ['ID00123']}],
      suspect_candidates: [{value: 'LPPOM-0012', suspect: 'certificate'}, {value: null, suspect: 'empty'}, {value: '', suspect: 'empty'}]
    });
    await app.click(app.company);
    const materials = app.all().find(n => n.className === 'material-judgments');
    assert.ok(materials.textContent.includes(dict[lang].risk_cert_number_present));
    assert.ok(materials.textContent.includes('LPPOM-0012') && materials.textContent.includes('ID00123'));
    assert.ok(!materials.textContent.includes(dict[lang].risk_no_halal_cert));
    const suspects = app.all().find(n => n.className === 'suspect-candidates');
    assert.ok(suspects.textContent.includes('LPPOM-0012'));
    assert.equal(suspects.children.filter(n => n.textContent.includes(dict[lang].empty_value)).length, 2);
  });
}

function intakeFixture(lang, ok = false) {
  const tr = dict[lang];
  return {lang, ok,
    documents: [{filename: '<script>alert(1)</script>.pdf', label: 'Registration',
      status: 'unreadable', status_label: tr.intake_doc_unreadable}],
    company: {filled: [{field: 'company_name', label: tr.intake_field_company_name, value: '<img src=x onerror=x>'}],
      empty: [{field: 'nib', label: tr.intake_field_nib, value: null}]},
    materials: {registered: [{name: '<svg onload=x>Water', certificate_linked: true, certificate_numbers: ['ID0012']}],
      needs_confirmation: [{name: 'New Material', reasons: [tr.intake_reason_name_confirmation]}],
      reviewer_confirmation_count: 7},
    missing: ok ? [] : [{doc_type: 'nib_business_license', label: 'Business registration'}],
    actions: ok ? [] : [{code: 'document_unreadable', text: tr.intake_action_unreadable.replace('{filename}', '<script>alert(1)</script>.pdf')}]};
}

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} receipt accepts photos and sends unidentified files to staff`, async () => {
    const app = await appHarness('applicant', lang), tr = dict[lang];
    app.model.status = 'in_review';
    app.model.documents = [
      {filename: 'unknown.pdf', doc_type: 'other', label: tr.other, status: 'unrecognized', status_label: tr.intake_doc_unrecognized},
      {filename: 'product.jpg', doc_type: 'product_photo', label: 'Product photo', status: 'attached', status_label: tr.intake_doc_photo_review}];
    app.model.intake_check = {...intakeFixture(lang, true), documents: app.model.documents};
    await app.click(app.company);
    const card = app.all().find(n => n.className === 'card intake-check');
    assert.ok(card.textContent.includes(tr.intake_doc_unrecognized));
    assert.ok(card.textContent.includes(tr.intake_doc_photo_review));
    assert.ok(!card.textContent.includes(tr.intake_action_unreadable.replace('{filename}', 'product.jpg')));
    assert.deepEqual(app.model.intake_check.actions, []);
  });

  test(`real ${lang} checklist, document list and receipt use the same reading statuses`, async () => {
    const app = await appHarness('applicant', lang), tr = dict[lang];
    app.model.status = 'in_review';
    app.model.required_doc_types = ['process_flow'];
    app.model.documents = ['recognized', 'unreadable', 'unsupported', 'attached'].map((status, index) => ({
      document_id: 'status-' + index, filename: ['valid.pdf', 'blank.pdf', '<legacy>.hwp', 'production.mp4'][index],
      doc_type: 'process_flow', label: 'Process flow', status, status_label: tr['intake_doc_' + status],
      recognized: status === 'recognized', analysis_pending: false}));
    app.model.intake_check = {...intakeFixture(lang), documents: app.model.documents};
    await app.click(app.company);
    const checklist = app.all().find(n => n.className === 'card document-checklist');
    const card = app.all().find(n => n.className === 'card intake-check');
    for (const doc of app.model.documents) {
      assert.ok(checklist.textContent.includes(doc.status_label));
      assert.ok(card.textContent.includes(doc.filename + ' · ' + doc.label + ' · ' + doc.status_label));
      const fileRow = app.all().find(n => n.className === 'file' && n.textContent.includes(doc.filename));
      assert.ok(fileRow && fileRow.textContent.includes(doc.status_label));
    }
    assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
  });

  test(`real ${lang} intake card renders receipt facts as text and allows correction before review`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.status = 'in_review';
    app.model.intake_check = intakeFixture(lang);
    app.model.intake_notice = {status: 'sent', action_count: 1, event_id: 'notice1'};
    await app.click(app.company);
    const card = app.all().find(n => n.className === 'card intake-check');
    assert.ok(card);
    for (const key of ['intake_title', 'intake_company', 'intake_empty', 'intake_registered',
      'intake_confirmation', 'intake_missing', 'intake_actions', 'intake_notice_sent', 'intake_resubmit']) {
      assert.ok(card.textContent.includes(dict[lang][key]), key);
    }
    assert.ok(card.textContent.includes('<script>alert(1)</script>.pdf'));
    assert.ok(card.textContent.includes('ID0012'));
    assert.ok(card.textContent.includes(dict[lang].intake_reason_name_confirmation));
    assert.ok(card.textContent.includes(dict[lang].intake_reviewer_values.replace('{count}', '7')));
    assert.ok(!card.textContent.includes('Korea'));
    assert.ok(!card.textContent.includes(dict[lang].intake_reason_country));
    assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
    assert.ok(app.all().some(n => n.type === 'file'));
    assert.ok(!card.textContent.includes(dict[lang].ai_draft));
    assert.ok(!app.get('main').textContent.includes(dict[lang].waiting));
    assert.ok(app.calls.some(c => c.url.endsWith('?lang=' + lang)));
    await app.click(dict[lang].resubmit);
    assert.deepEqual(app.calls.find(c => c.url.endsWith('/submit')).body, {lang});
    assert.ok(app.get('message').textContent.includes(dict[lang].intake_resubmit));
  });

  test(`real ${lang} successful intake card and reviewer notice show action count`, async () => {
    for (const role of ['applicant', 'auditor']) {
      const app = await appHarness(role, lang);
      app.model.status = 'in_review';
      app.model.intake_check = intakeFixture(lang, true);
      app.model.intake_notice = {status: 'sent', action_count: 0, event_id: 'notice1'};
      await app.click(app.company);
      const card = app.all().find(n => n.className === 'card intake-check');
      assert.ok(card.textContent.includes(dict[lang].intake_received));
      assert.ok(card.textContent.includes(dict[lang].intake_none));
      assert.ok(card.textContent.includes(role === 'applicant' ? dict[lang].intake_notice_sent :
        dict[lang].intake_reviewer_sent.replace('{count}', '0')));
      assert.ok(!app.all().some(n => n.type === 'file'));
    }
  });

  test(`real ${lang} email states include the reason and polling updates completed delivery`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.status = 'in_review'; app.model.intake_check = intakeFixture(lang);
    await app.click(app.company);
    assert.ok(app.get('main').textContent.includes(dict[lang].intake_notice_pending));
    for (const status of ['failed', 'skipped_no_smtp', 'skipped_no_email', 'sent', 'sending', 'queued']) {
      app.model.intake_notice = {status, action_count: 1, event_id: status};
      await app.intervals[0]();
      assert.ok(app.get('main').textContent.includes(dict[lang]['intake_notice_' + (['sending', 'queued'].includes(status) ? 'pending' : status)]));
    }
    app.model.intake_notice = null; // A newly submitted draft has no delivery event yet.
    await app.intervals[0]();
    assert.ok(app.get('main').textContent.includes(dict[lang].intake_notice_pending));
    assert.ok(!app.get('main').textContent.includes(dict[lang].intake_notice_sent));
  });
}

test('intake corrections do not reopen terminal cases and switching language reloads the snapshot', async () => {
  for (const status of ['ready', 'reject']) {
    assert.equal(PE.statusView(status, 'applicant', {intake_check: {ok: false}}).canUpload, false);
  }
  const app = await appHarness('applicant', 'ko');
  app.model.status = 'in_review'; app.model.intake_check = intakeFixture('ko');
  await app.click(app.company);
  const language = app.get('header').children.flatMap(n => n.children).find(n => n.tagName === 'select');
  language.value = 'id'; app.model.intake_check = intakeFixture('id');
  await language.fire('change');
  assert.ok(app.calls.some(c => c.url.endsWith('?lang=id')));
  assert.ok(app.get('main').textContent.includes(dict.id.intake_title));
  assert.ok(app.get('main').textContent.includes(dict.id.intake_doc_unreadable));
});

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} resend is staff-only and queued delivery keeps polling until complete`, async () => {
    for (const role of ['applicant', 'auditor', 'admin']) {
      const app = await appHarness(role, lang);
      app.model.status = 'in_review'; app.model.intake_check = intakeFixture(lang, true);
      app.model.intake_notice = {status: 'sending', timed_out: true, action_count: 0, event_id: 'claim'};
      await app.click(app.company);
      assert.ok(app.get('main').textContent.includes(dict[lang].intake_notice_pending));
      app.model.intake_notice = {...app.model.intake_notice, status: 'failed', event_id: 'failed'};
      await app.intervals[0]();
      assert.ok(app.get('main').textContent.includes(dict[lang].intake_notice_failed));
      assert.equal(app.all().filter(n => n.tagName === 'button' && n.textContent === dict[lang].intake_notice_resend).length,
        role === 'applicant' ? 0 : 1);
      if (role === 'applicant') continue;
      await app.click(dict[lang].intake_notice_resend);
      assert.equal(app.calls.filter(c => c.url === '/pe/cases/case1/intake-notice/resend' && c.method === 'POST').length, 1);
      assert.ok(app.get('main').textContent.includes(dict[lang].intake_notice_pending));
      app.model.intake_notice = {status: 'sent', action_count: 0, event_id: 'completed'};
      await app.intervals[0]();
      assert.ok(app.get('main').textContent.includes(dict[lang].intake_reviewer_sent.replace('{count}', '0')));
      assert.ok(!app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].intake_notice_resend));
    }
  });
}

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} finalized cases hide resend for all terminal notice states`, async () => {
    for (const status of ['failed', 'skipped_no_email', 'skipped_no_smtp', 'skipped_finalized']) {
      const app = await appHarness('auditor', lang);
      app.model.status = 'supplement';
      app.model.result = {verdict: 'supplement', sections: {}, doc_request_items: [], finalized_by: 'staff', at: '2026-12-08'};
      app.model.intake_check = intakeFixture(lang);
      app.model.intake_notice = {status, event_id: status};
      await app.click(app.company);
      assert.ok(!app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].intake_notice_resend));
      const card = app.all().find(n => n.className === 'card intake-check');
      if (status === 'skipped_finalized') {
        const reason = {ko: '이메일 미발송(심사 확정)', en: 'Email not sent (review finalized)',
          id: 'Email tidak terkirim (penilaian sudah final)'};
        assert.ok(card.textContent.includes(reason[lang]));
        assert.ok(!card.textContent.includes(dict[lang].intake_notice_pending));
      }
    }
  });
}
