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
async function appHarness(role = 'applicant', lang = 'en') {
  const vm = require('node:vm');
  class Element {
    constructor(tag) {this.tagName = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.value = ''; this._text = ''; this.classList = {add() {}, remove() {}};}
    set textContent(value) {this._text = String(value); this.children = [];}
    get textContent() {return this._text + this.children.map(c => c.textContent).join('');}
    append(...children) {for (const c of children) {c.parent = this; this.children.push(c);}}
    replaceChildren(...children) {this.children = []; this._text = ''; this.append(...children);}
    setAttribute(key, value) {this.attributes[key] = value;}
    addEventListener(key, listener) {(this.listeners[key] ||= []).push(listener);}
    async fire(key) {
      for (const listener of this.listeners[key] || []) await listener({preventDefault() {}, dataTransfer: {files: []}});
    }
    remove() {this.parent.children = this.parent.children.filter(c => c !== this);}
  }
  const nodes = ['header', 'main', 'message'].map(id => Object.assign(new Element('div'), {id}));
  const all = () => {const out = []; const walk = n => {out.push(n); n.children.forEach(walk);}; nodes.forEach(walk); return out;};
  const get = id => all().find(n => n.id === id);
  const company = '<img src=x onerror=alert(1)> Agency';
  const model = {case_id: 'case1', company_name: company, created_at: '2026-12-08', status: 'draft_pending',
    documents: [], analysis_pending: false, doc_request_history: [], result: null, can_finalize: true,
    scheme: 'product', request_doc_types: ['material_list', 'halal_certificate', 'other']};
  if (role !== 'applicant') {
    model.status = 'in_review'; model.draft = {event_id: 'draft1', recommendation: 'supplement',
      sections: Object.fromEntries(PE.sections.map(key => [key, {ok: false, verdict: 'supplement',
        grounds: [{text: '<script>alert(1)</script>'}], confirmation_needed: [{value: 'Korea'}]}]))};
  }
  const calls = [], xhrs = [], timers = [];
  let docs = [];
  const fetch = async (url, options = {}) => {
    calls.push({url, method: options.method, body: options.body ? JSON.parse(options.body) : null});
    let data;
    if (url === '/pe/config') data = {org_name: company, default_lang: 'en', reviewer_configured: true, timezone: 'Asia/Seoul', doc_types: {ko: {material_list: '원재료 목록', halal_certificate: '할랄 인증서'}, en: {material_list: 'Material list', halal_certificate: 'Halal certificate'}, id: {material_list: 'Daftar bahan', halal_certificate: 'Sertifikat halal'}}};
    else if (url === '/pre/i18n.json') data = dict;
    else if (url === '/auth/me') data = {role, username: 'test'};
    else if (url === '/pe/cases') data = {items: [model]};
    else if (url.startsWith('/cases/case1/documents')) data = docs;
    else if (url === '/pe/cases/case1/submit') {model.status = 'in_review'; data = {ok: true};}
    else if (url === '/pe/cases/case1/finalize') {
      const body = JSON.parse(options.body); model.status = body.verdict;
      model.result = {...body, doc_request_items: body.doc_request_items.map(item => ({
        doc_type: item.doc_type === 'other' ? item.custom : item.doc_type, note: item.note})),
        finalized_by: 'reviewer', at: '2026-12-08'}; data = {ok: true};
    }
    else if (url === '/pe/cases/case1') data = model;
    else throw new Error('Unexpected request: ' + url);
    return new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  };
  class XHR {
    constructor() {this.upload = {}; this.status = 200; this.responseText = '{}';}
    open(method, url) {this.url = url;}
    setRequestHeader() {}
    send(body) {this.body = JSON.parse(body); xhrs.push(this);}
    abort() {this.onabort();}
    finish() {
      docs = [{document_id: 'doc1', confidence: null, fields: {}}];
      model.documents = [{document_id: 'doc1', filename: '<svg onload=x>.pdf', analysis_pending: true}];
      model.analysis_pending = true; this.onload(); this.onloadend();
    }
  }
  class Reader {
    readAsDataURL() {this.result = 'data:application/pdf;base64,cGRm'; queueMicrotask(() => this.onload());}
  }
  const context = {PE, document: {createElement: tag => new Element(tag), getElementById: get, documentElement: {}},
    window: {addEventListener() {}}, sessionStorage: {getItem: () => 'token', setItem() {}, removeItem() {}},
    localStorage: {getItem: () => lang, setItem() {}}, fetch, AbortController, DOMException,
    FileReader: Reader, XMLHttpRequest: XHR, crypto: require('node:crypto').webcrypto,
    setInterval() {}, setTimeout(callback, ms) {if (ms === 2500) timers.push(callback);}, URL};
  await vm.runInNewContext(fs.readFileSync(path.join(root, 'app.js'), 'utf8'), context);
  const click = text => {const node = all().find(n => n.tagName === 'button' && n.textContent === text); assert.ok(node, text); return node.fire('click');};
  return {all, get, click, calls, xhrs, timers, model, company,
    completeAnalysis() {docs[0].confidence = .99; model.analysis_pending = false; model.documents[0].analysis_pending = false;}};
}
const tick = () => new Promise(resolve => setImmediate(resolve));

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
