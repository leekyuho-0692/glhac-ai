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
  for (const key of ['_parse_error', '_llm_error', '_empty']) {
    assert.equal(PE.analysisPending([{confidence: null, fields: {[key]: 'failed'}}]), false);
  }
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
    constructor(tag) {
      this.tagName = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.value = ''; this._text = ''; this.disabled = false;
      const classes = () => new Set((this.className || '').split(/\s+/).filter(Boolean));
      this.classList = {
        contains: name => classes().has(name),
        add: (...names) => {this.className = [...new Set([...classes(), ...names])].join(' ');},
        remove: (...names) => {this.className = [...classes()].filter(name => !names.includes(name)).join(' ');},
        toggle: (name, force) => {
          const enabled = force ?? !this.classList.contains(name);
          this.classList[enabled ? 'add' : 'remove'](name); return enabled;
        }
      };
    }
    set textContent(value) {this._text = String(value); this.children = [];}
    get textContent() {return this._text + this.children.map(c => c.textContent).join('');}
    append(...children) {for (const c of children) {c.parent = this; this.children.push(c);}}
    replaceChildren(...children) {this.children = []; this._text = ''; this.append(...children);}
    insertBefore(child, before) {child.parent = this; this.children.splice(this.children.indexOf(before), 0, child);}
    querySelectorAll(selector) {
      const tags = selector.split(',').map(tag => tag.trim()), found = [];
      const walk = node => {for (const child of node.children) {if (tags.includes(child.tagName)) found.push(child); walk(child);}};
      walk(this); return found;
    }
    reset() {for (const node of this.querySelectorAll('input, textarea')) {
      if (['checkbox', 'radio'].includes(node.type)) node.checked = false; else node.value = '';
    }}
    focus() {this.focused = true;}
    click() {this.clicked = true; return this.fire('click');}
    scrollIntoView() {}
    setAttribute(key, value) {this.attributes[key] = value;}
    addEventListener(key, listener) {(this.listeners[key] ||= []).push(listener);}
    async fire(key, event = {}) {
      const dispatched = {preventDefault() {}, stopPropagation() {this.cancelBubble = true;},
        dataTransfer: {files: []}, ...event};
      for (const listener of this.listeners[key] || []) await listener(dispatched);
      if (dispatched.bubbles && !dispatched.cancelBubble && this.parent) await this.parent.fire(key, dispatched);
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
  const calls = [], xhrs = [], timers = [], intervals = [], retryTimers = [], readers = [], windowListeners = {};
  const responses = new Map(options.responses || []);
  let docs = [];
  const fetch = async (url, options = {}) => {
    calls.push({url, method: options.method, body: options.body ? JSON.parse(options.body) : null});
    if (responses.has(url)) {
      const configured = responses.get(url);
      const response = typeof configured === 'function' ? await configured() : configured;
      return new Response(response.body, {status: response.status});
    }
    let data;
    if (url === '/pe/config') data = {upload_max_mb: uploadMaxMb, org_name: company, default_lang: 'en', reviewer_configured: true, timezone: 'Asia/Seoul', doc_types: {ko: {nib_business_license: '사업자등록증', factory_registration: dict.ko.production_facility_evidence, material_list: '원재료 목록', halal_certificate: '할랄 인증서'}, en: {nib_business_license: 'Business registration', factory_registration: dict.en.production_facility_evidence, material_list: 'Material list', halal_certificate: 'Halal certificate'}, id: {nib_business_license: 'NIB', factory_registration: dict.id.production_facility_evidence, material_list: 'Daftar bahan', halal_certificate: 'Sertifikat halal'}}};
    else if (url === '/pre/i18n.json') data = dict;
    else if (url === '/auth/me') data = {role, username: 'test'};
    else if (url === '/auth/register') data = {role: 'applicant', username: 'new-company', token: 'new-token'};
    else if (url === '/pe/cases' && options.method === 'POST') data = model;
    else if (url === '/pe/cases') data = {items: role ? [model] : []};
    else if (url === '/pe/quick-checks') data = {total: 1, items: [{company: '<lead> Company', product: 'Product',
      category: 'food', category_other: '', counts: {none: 1, source_documents: 2, certificate: 3}, created_at: '2026-12-15T00:00:00Z'}]};
    else if (url === '/pe/quick-check') data = {id: 'quick1', mail_token: 'capability', mail_status: 'queued',
      result: {counts: {total: 1, none: 0, source_documents: 0, certificate: 1}, rows: [{input_name: '간장(대두, 젤라틴)',
        tier: 'certificate', document_key: 'intake_mail_halal_document', basis: [{key: 'qc_basis_risk', name: '젤라틴'}]}]}};
    else if (url === '/pe/quick-check/quick1/mail-status') data = {mail_status: 'sent'};
    else if (url.startsWith('/cases/case1/documents')) data = docs;
    else if (url === '/pe/cases/case1/submit') {model.status = 'in_review'; data = {ok: true};}
    else if (url === '/pe/cases/case1/documents/failed-doc/reprocess') {
      model.analysis_pending = true; model.documents[0].status = 'pending';
      model.documents[0].analysis_pending = true; data = {ok: true, autoparse_queued: true};
    }
    else if (url === '/pe/cases/case1/intake-notice/resend') {
      model.intake_notice = {...model.intake_notice, status: 'queued', event_id: 'retry'};
      data = {ok: true};
    }
    else if (url === '/pe/cases/case1/reviewer-report/resend') {
      model.reviewer_report = {...model.reviewer_report, status: 'queued', event_id: 'report-retry'};
      data = {ok: true};
    }
    else if (url === '/pe/cases/case1/close-duplicate') {
      model.status = model.stage = 'closed'; model.active = false;
      model.closure = JSON.parse(options.body); model.can_finalize = false; data = {ok: true};
    }
    else if (url === '/pe/cases/case1/reopen-duplicate') {
      model.status = 'in_review'; model.stage = 'review'; model.active = true;
      model.closure = null; model.can_reopen_duplicate = false; model.can_finalize = true; data = {ok: true};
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
    readAsDataURL() {
      this.result = options.fileDataURL ?? 'data:application/pdf;base64,cGRm'; readers.push(this);
      if (!options.deferFileRead) queueMicrotask(() => this.onload());
    }
  }
  const storage = new Map([['pe.lang', lang], ...(options.storage || [])]);
  const context = {PE, document: {createElement: tag => new Element(tag), getElementById: get, documentElement: {},
      body: new Element('body'), createElementNS: (ns, tag) => new Element(tag),
      createTextNode: text => {const node = new Element('#text'); node.textContent = text; return node;}},
    window: {addEventListener(key, listener) {(windowListeners[key] ||= []).push(listener);}},
    sessionStorage: {getItem: () => role ? 'token' : null, setItem() {}, removeItem() {}},
    localStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)}, matchMedia: () => ({matches: false}), fetch, AbortController, DOMException,
    FileReader: Reader, XMLHttpRequest: XHR, crypto: require('node:crypto').webcrypto,
    setInterval(callback) {intervals.push(callback);}, setTimeout(callback, ms) {
      if (ms === 2500) timers.push(callback); else retryTimers.push({callback, ms});
    }, clearTimeout() {}, URL, URLSearchParams, location: {search: options.search || ''}};
  const configOptions = options;
  await vm.runInNewContext(fs.readFileSync(path.join(root, 'app.js'), 'utf8'), context);
  const click = text => {const node = all().find(n => n.tagName === 'button' && n.textContent === text); assert.ok(node, text); return node.fire('click');};
  return {all, get, click, calls, xhrs, timers, retryTimers, intervals, model, company, responses, storage, readers, windowListeners,
    completeAnalysis() {docs.forEach(d => {d.confidence = .99;}); model.analysis_pending = false;
      model.documents.forEach(d => {d.analysis_pending = false;});}};
}
const tick = () => new Promise(resolve => setImmediate(resolve));

const quickFileKeys = ['drop', 'limits', 'limit', 'queued', 'reading', 'review', 'truncated',
  'type', 'too_large', 'invalid', 'no_text', 'busy', 'rate_limited', 'error', 'risk_outside', 'risk_note',
  'too_many_pages', 'timeout', 'remove', 'remove_name', 'read_as', 'ingredients_read', 'no_ingredients',
  'review_sentences', 'review_sentences_hint'];
const extractURL = '/pe/quick-check/extract';
const extractResponse = (ingredients_text = '돼지, 에탄올', changes = {}) => ({status: 200,
  body: JSON.stringify({ok: true, ingredients_text, risk_text: '', mode: 'section', truncated: false,
    kind: 'other', kind_key: 'qc_kind_other', company_name: null, product_name: null, category: null, ...changes})});
const chipNames = app => app.all().filter(node => node.className === 'qc-chip-name').map(node => node.textContent);
const fileStates = app => app.all().filter(node => node.classList.contains('qc-file-state'));
async function uploadQuickText(app, text, changes = {}, filename = 'ingredients.png') {
  const previous = app.responses.get(extractURL);
  app.responses.set(extractURL, extractResponse(text, changes));
  const input = app.get('qc-files-input'); input.files = [{name: filename, size: 100}];
  await input.fire('change');
  if (previous) app.responses.set(extractURL, previous); else app.responses.delete(extractURL);
}

for (const lang of ['ko', 'en', 'id']) {
  for (const riskText of ['', 'contains pork gelatin\nNo animal ingredients <statement>']) {
    test(`quick-check AI labels render and restore chips, review and notice in ${lang}, risks=${!!riskText}`, async () => {
      const app = await appHarness(null, lang), tr = dict[lang];
      const names = ['Water', '1,2-Hexanediol', 'Brassica Oleracea Italica (Broccoli) Extract'];
      await uploadQuickText(app, names.join('\n'), {mode: 'ai_labeled', risk_text: riskText}, 'coa.pdf');
      assert.deepEqual(chipNames(app), names);
      assert.ok(tr.qc_file_ai_labeled?.trim());
      assert.ok(fileStates(app)[0].textContent.includes(tr.qc_file_ai_labeled));
      assert.equal(fileStates(app)[0].classList.contains('error'), false);
      assert.ok(!app.get('qc-chips').textContent.includes(tr.qc_file_risk_note));
      const row = app.get('qc-files').children[0];
      const review = row.children.find(node => node.className === 'qc-file-review');
      if (riskText) {
        assert.ok(review.textContent.includes(tr.qc_file_review_sentences));
        assert.deepEqual(review.children.at(-1).children.map(node => node.textContent), riskText.split('\n'));
      } else assert.equal(review, undefined);
      const saved = JSON.parse(app.storage.get('halal-pre-draft'));
      assert.deepEqual(saved.reviewFiles[0].reviewLines, riskText ? riskText.split('\n') : []);
      assert.ok(saved.reviewFiles[0].notices.includes('qc_file_ai_labeled'));
      assert.equal(saved.email, undefined); assert.equal(saved.phone, undefined);
      const restored = await appHarness(null, lang, 20, {storage: [['halal-pre-draft', JSON.stringify(saved)]]});
      assert.deepEqual(chipNames(restored), names);
      assert.equal(restored.get('qc-files').children[0].textContent, row.textContent);
      assert.equal(restored.calls.some(call => call.url === extractURL), false);
      // Shared chips keep their other file source when the restored AI file is removed.
      await uploadQuickText(restored, 'Water', {}, 'label.pdf');
      await restored.get('qc-files').children[0].children.find(node => node.tagName === 'button').fire('click');
      assert.deepEqual(chipNames(restored), ['Water']);
      assert.equal(restored.all().some(node => node.className === 'qc-file-review'), false);
      assert.equal(JSON.parse(restored.storage.get('halal-pre-draft')).reviewFiles, undefined);
      await row.children.find(node => node.tagName === 'button').fire('click');
      assert.deepEqual(chipNames(app), []);
      assert.equal(app.get('qc-files').children.length, 0);
    });
  }

  test(`quick-check has one accessible dropzone, removable chips and translations in ${lang}`, async () => {
    const app = await appHarness(null, lang, 20, {responses: [[extractURL, extractResponse()]]}), tr = dict[lang];
    for (const suffix of quickFileKeys) assert.ok(tr['qc_file_' + suffix]?.trim(), suffix);
    for (const kind of ['nib_business_license', 'manufacturing_report', 'cosmetics_registration',
      'product_specification', 'material_list', 'product_list', 'other']) assert.ok(tr['qc_kind_' + kind]);
    for (const key of ['qc_ingredients_placeholder', 'qc_ingredients_separators', 'qc_ingredients_hint',
      'qc_file_button', 'qc_file_no_label', 'qc_file_append_truncated']) assert.equal(tr[key], undefined);
    assert.equal(app.get('qc-ingredients'), undefined);
    assert.equal(app.all().some(node => node.tagName === 'textarea'), false);
    assert.doesNotMatch(app.get('main').textContent, /붙여 넣거나|쉼표\(,\)|성분표 파일로 채우기|예\) 소맥분/);
    const input = app.get('qc-files-input'), zone = app.get('qc-files-drop');
    assert.equal(zone.textContent, tr.qc_file_drop); assert.equal(zone.attributes.role, 'button');
    assert.equal(zone.tabIndex, 0); assert.equal(input.multiple, true); assert.equal(input.hidden, true);
    assert.equal(input.accept, '.jpg,.jpeg,.png,.pdf,.docx,.xlsx');
    assert.equal(app.get('qc-files').attributes['aria-live'], 'polite');
    assert.equal(app.get('qc-file-status').attributes.role, 'status');
    for (const key of ['Enter', ' ']) {
      input.clicked = false; let prevented = false;
      await zone.fire('keydown', {key, preventDefault() {prevented = true;}});
      assert.equal(prevented, true); assert.equal(input.clicked, true);
    }
    await zone.fire('dragenter'); assert.equal(zone.classList.contains('dragging'), true);
    await zone.fire('dragleave'); assert.equal(zone.classList.contains('dragging'), false);
    await zone.fire('dragenter');
    await zone.fire('drop', {dataTransfer: {files: [{name: '<label>.PNG', size: 100}]}});
    assert.equal(zone.classList.contains('dragging'), false);
    assert.deepEqual(chipNames(app), ['돼지', '에탄올']);
    assert.deepEqual(app.calls.find(call => call.url === extractURL), {
      url: extractURL, method: 'POST', body: {filename: '<label>.PNG', file_b64: 'cGRm'}});
    assert.equal(fileStates(app)[0].textContent, tr.qc_file_ingredients_read.replace('{count}', '2'));
    const chip = app.all().find(node => node.className === 'qc-chip');
    assert.equal(chip.title, '<label>.PNG'); assert.ok(chip.textContent.includes('<label>.PNG'));
    assert.equal(app.all().some(node => node.tagName === 'label>'), false);
    const remove = chip.children.find(node => node.tagName === 'button');
    assert.equal(remove.textContent, '×'); assert.ok(remove.attributes['aria-label'].includes('돼지'));
    await remove.fire('click'); assert.deepEqual(chipNames(app), ['에탄올']);
    const stored = JSON.parse(app.storage.get('halal-pre-draft'));
    assert.deepEqual(Object.keys(stored).sort(), ['chips', 'company', 'product']);
    assert.equal(stored.chips[0].value, '에탄올'); assert.ok(!JSON.stringify(stored).includes('cGRm'));
    assert.ok(!app.calls.some(call => call.url === '/pe/quick-check'));
    await app.click(tr.qc_reset);
    assert.deepEqual(chipNames(app), []); assert.equal(app.get('qc-files').children.length, 0);
    assert.equal(app.storage.has('halal-pre-draft'), false); assert.equal(input.value, '');
  });

  test(`quick-check fills only empty company/product/category fields and never contacts in ${lang}`, async () => {
    const app = await appHarness(null, lang), tr = dict[lang];
    await uploadQuickText(app, '', {mode: 'full_no_label', kind: 'nib_business_license',
      kind_key: 'qc_kind_nib_business_license', company_name: '합성회사', email: 'document@example.com', phone: '02-0000-0000'});
    assert.equal(app.get('qc-company').value, '합성회사');
    assert.equal(app.get('qc-email').value, ''); assert.equal(app.get('qc-phone').value, '');
    assert.ok(fileStates(app)[0].textContent.includes(tr.qc_kind_nib_business_license));
    assert.deepEqual(chipNames(app), []);
    const submit = app.all().find(node => node.type === 'submit');
    assert.equal(submit.hidden, true); assert.ok(app.get('main').textContent.includes(tr.qc_error_ingredients));
    const form = app.all().find(node => node.tagName === 'form');
    await form.fire('submit'); assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
    await uploadQuickText(app, '밀가루, 설탕', {kind: 'manufacturing_report', kind_key: 'qc_kind_manufacturing_report',
      company_name: '제조사', product_name: '쿠키', category: 'food'});
    assert.equal(app.get('qc-company').value, '합성회사'); assert.equal(app.get('qc-product').value, '쿠키');
    assert.equal(app.all().find(node => node.type === 'radio' && node.value === 'food').checked, true);
    app.get('qc-company').value = '수정 회사'; app.get('qc-product').value = '수정 제품';
    await uploadQuickText(app, '', {kind: 'nib_business_license', company_name: '덮기', product_name: '덮기', category: 'cosmetics'});
    assert.equal(app.get('qc-company').value, '수정 회사'); assert.equal(app.get('qc-product').value, '수정 제품');
    assert.equal(app.all().find(node => node.type === 'radio' && node.value === 'cosmetics').checked, false);
  });

  test(`quick-check preserves unlabelled risk lines and full outside-risk text in ${lang}`, async () => {
    const app = await appHarness(null, lang), tr = dict[lang];
    const lines = ['The product contains pork gelatin.', 'Extracted with ethyl alcohol <statement>.'];
    await uploadQuickText(app, '', {mode: 'full_no_label', risk_text: lines.join('\r\n') + '\n', truncated: true}, 'statement.pdf');
    assert.deepEqual(chipNames(app), []);
    const row = app.get('qc-files').children[0];
    const review = row.children.find(node => node.className === 'qc-file-review');
    assert.ok(review.textContent.includes(tr.qc_file_review_sentences));
    assert.ok(review.textContent.includes(tr.qc_file_review_sentences_hint));
    const terms = {ko: ['돼지', '알코올'], en: ['Pork', 'alcohol'], id: ['babi', 'alkohol']}[lang];
    for (const key of ['qc_file_review_sentences', 'qc_file_review_sentences_hint', 'qc_file_risk_read',
      'qc_file_risk_note', 'qc_file_risk_outside']) {
      for (const term of terms) assert.ok(tr[key].toLowerCase().includes(term.toLowerCase()), key);
    }
    assert.ok(!/직접 넣|add .*yourself|tambahkan .*langsung/i.test(tr.qc_file_review_sentences_hint));
    assert.ok(/올려|upload|unggah/i.test(tr.qc_file_review_sentences_hint));
    assert.deepEqual(review.children.at(-1).children.map(node => node.textContent), lines);
    assert.equal(review.attributes['aria-labelledby'], review.children[0].id);
    assert.ok(fileStates(app)[0].textContent.includes(tr.qc_file_risk_read.replace('{count}', '2')));
    assert.ok(!fileStates(app)[0].textContent.includes(tr.qc_file_ingredients_read.replace('{count}', '2')));
    assert.ok(app.get('qc-chips').textContent.includes(tr.qc_chips_count.replace('{count}', '0')));
    // Fill every other required field: review sentences alone cannot enable a request.
    for (const [key, value] of Object.entries({company: 'Company', email: 'contact@example.com',
      phone: '010-1234-5678', product: 'Product'})) app.get('qc-' + key).value = value;
    app.all().find(node => node.type === 'radio' && node.value === 'food').checked = true;
    app.get('qc-consent').checked = true;
    const form = app.all().find(node => node.tagName === 'form');
    await form.fire('input'); await form.fire('submit');
    assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
    assert.equal(app.all().find(node => node.type === 'submit').hidden, true);
    const saved = JSON.parse(app.storage.get('halal-pre-draft'));
    assert.deepEqual(saved.reviewFiles[0].reviewLines, lines);
    assert.equal(saved.reviewFiles[0].count, 0);
    assert.ok(!JSON.stringify(saved).includes('cGRm'));
    assert.equal(saved.email, undefined); assert.equal(saved.phone, undefined);
    const restored = await appHarness(null, lang, 20, {storage: [['halal-pre-draft', JSON.stringify(saved)]]});
    assert.deepEqual(chipNames(restored), []);
    assert.equal(restored.get('qc-files').children[0].textContent, row.textContent);
    assert.ok(fileStates(restored)[0].textContent.includes(tr.qc_file_truncated));
    assert.equal(restored.calls.some(call => call.url === extractURL), false);
    await restored.get('qc-files').children[0].children.find(node => node.tagName === 'button').fire('click');
    assert.equal(restored.get('qc-files').children.length, 0);
    assert.equal(JSON.parse(restored.storage.get('halal-pre-draft')).reviewFiles, undefined);
    await row.children.find(node => node.tagName === 'button').fire('click');
    assert.equal(app.get('qc-files').children.length, 0);
    await uploadQuickText(app, '돼지고기 75%\n원재료명: 소맥분', {mode: 'full_risk_outside', risk_text: '에탄올'});
    assert.deepEqual(chipNames(app), ['돼지고기 75%', '원재료명: 소맥분', '에탄올']);
    assert.ok(fileStates(app)[0].textContent.includes(tr.qc_file_risk_outside));
    assert.equal(app.all().some(node => node.className === 'qc-file-review'), false);
    await form.fire('submit');
    assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients,
      '돼지고기 75%\n원재료명: 소맥분\n에탄올');
  });

  test(`quick-check retains malformed OCR and truncation notices in ${lang}`, async () => {
    const app = await appHarness(null, lang);
    const text = '소금, 소스(\n돼지고기, 에탄올';
    await uploadQuickText(app, text, {truncated: true});
    assert.deepEqual(chipNames(app), ['소금', '소스(', '돼지고기', '에탄올']);
    for (const key of ['qc_file_review', 'qc_file_truncated']) assert.ok(fileStates(app)[0].textContent.includes(dict[lang][key]));
    assert.ok(app.get('main').textContent.includes(dict[lang].qc_error_parentheses));
  });

  for (const [code, status, key] of [['QC_FILE_TYPE', 422, 'type'], ['QC_FILE_TOO_LARGE', 413, 'too_large'],
    ['QC_FILE_INVALID', 422, 'invalid'], ['QC_NO_TEXT', 200, 'no_text'], ['QC_EXTRACT_BUSY', 429, 'busy'],
    ['QC_FILE_TOO_MANY_PAGES', 422, 'too_many_pages'], ['QC_TIMEOUT', 200, 'timeout'],
    ['RATE_LIMITED', 429, 'rate_limited'], ['REQUEST_TOO_LARGE', 413, 'too_large'], ['UNKNOWN', 500, 'error']]) {
    test(`quick-check file ${code} preserves chips and permits retry in ${lang}`, async () => {
      const body = status === 200 ? {ok: false, code} : {detail: {code}};
      const app = await appHarness(null, lang, 20, {responses: [[extractURL, {status, body: JSON.stringify(body)}]]});
      await uploadQuickText(app, '기존 성분');
      const input = app.get('qc-files-input'); input.files = [{name: 'label.pdf', size: 100}];
      await input.fire('change');
      assert.equal(fileStates(app)[1].textContent, dict[lang]['qc_file_' + key]);
      assert.deepEqual(chipNames(app), ['기존 성분']); assert.equal(input.disabled, false);
      assert.equal(app.all().find(node => node.type === 'submit').disabled, false);
      app.responses.set(extractURL, extractResponse()); await input.fire('change');
      assert.deepEqual(chipNames(app), ['기존 성분', '돼지', '에탄올']);
    });
  }
}

for (const outside of [false, true]) {
  for (const broken of ['판독 오류(', '()', '긴'.repeat(301)]) {
    test(`quick-check isolates a broken ${outside ? 'risk' : 'ingredient'} line (${broken.length})`, async () => {
      const app = await appHarness(null, 'ko');
      const form = await fillQuickCheck(app, '');
      const text = broken + '\n소금, 설탕\n돼지';
      await uploadQuickText(app, outside ? '' : text, outside ? {risk_text: text} : {});
      const display = broken.length > 300 ? broken.slice(0, 300) + '…' : broken;
      assert.deepEqual(chipNames(app), [display, '소금', '설탕', '돼지']);
      assert.equal(JSON.parse(app.storage.get('halal-pre-draft')).chips[0].value, broken);
      await form.fire('submit');
      assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
      assert.ok(app.get('qc-ingredients-error').textContent.includes(display));
      const badChip = app.all().find(node => node.classList.contains('qc-chip') && node.children[0].textContent === display);
      assert.equal(badChip.attributes['aria-invalid'], 'true');
      const remove = badChip.children.find(node => node.tagName === 'button');
      assert.equal(remove.focused, true);
      await remove.fire('click');
      assert.deepEqual(chipNames(app), ['소금', '설탕', '돼지']);
      assert.equal(app.get('qc-ingredients-error').textContent, '');
      await form.fire('submit');
      assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, '소금\n설탕\n돼지');
    });
  }
}

test('quick-check shows each file once when a chip is both an ingredient and outside risk', async () => {
  const app = await appHarness(null, 'ko');
  await uploadQuickText(app, '돼지', {risk_text: '돼지'}, 'same.png');
  assert.deepEqual(chipNames(app), ['돼지']);
  const source = app.all().find(node => node.className === 'qc-chip-source');
  assert.equal(source.textContent, 'same.png');
  assert.ok(app.get('qc-chips').textContent.includes(dict.ko.qc_file_risk_note));
  assert.equal(JSON.parse(app.storage.get('halal-pre-draft')).chips[0].sources.length, 1);
});

for (const separator of [', ', '; ', '. ']) {
  test(`quick-check separates long flat OCR risks and broken fragments with ${separator}`, async () => {
    const app = await appHarness(null, 'ko'), form = await fillQuickCheck(app, '');
    const text = ['일반 안내 '.repeat(100), '돼지', '판독 오류(', '정제수'].join(separator);
    assert.ok(text.length > 600);
    await uploadQuickText(app, text, {mode: 'full_risk_outside'}, 'scan.pdf');
    const names = chipNames(app);
    assert.ok(names.length > 4);
    assert.ok(names.includes('돼지')); assert.ok(names.includes('정제수'));
    assert.ok(names.every(name => [...name].length <= 200));
    const invalid = app.all().filter(node => node.classList.contains('qc-chip') && node.attributes['aria-invalid'] === 'true');
    assert.deepEqual(invalid.map(node => node.children[0].textContent), ['판독 오류(']);
    await form.fire('submit'); assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
    await invalid[0].children.at(-1).fire('click');
    await form.fire('submit');
    const submitted = app.calls.find(call => call.url === '/pe/quick-check').body.ingredients.split('\n');
    assert.ok(submitted.includes('돼지')); assert.ok(submitted.includes('정제수'));
  });
}

test('quick-check keeps 201 parsed parts removable instead of one broken chip', async () => {
  const app = await appHarness(null, 'ko'), form = await fillQuickCheck(app, '');
  const names = Array.from({length: 201}, (_, index) => '원료' + index);
  await uploadQuickText(app, names.join(', '));
  assert.deepEqual(chipNames(app), names);
  await form.fire('submit'); assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
  await app.all().find(node => node.classList.contains('qc-chip')).children.at(-1).fire('click');
  await form.fire('submit');
  assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients.split('\n').length, 200);
});

test('quick-check OCR fallback preserves balanced compounds and numeric commas beside a broken group', async () => {
  const app = await appHarness(null, 'ko');
  await uploadQuickText(app, '판독 오류(, 간장(대두, 돼지), 1,3-Butylene Glycol, 정제수');
  assert.deepEqual(chipNames(app), ['판독 오류(', '간장(대두, 돼지)', '1,3-Butylene Glycol', '정제수']);
});

for (const outside of [false, true]) {
  for (const expected of [['정제수', '()', '돼지고기'], ['소맥분', '(국산)(50%)', '에탄올'],
    ['일반안내', '[]', '상호: 돼지국밥 상사']]) {
    test(`quick-check separates same-line nameless groups from ${expected[2]} (${outside})`, async () => {
      const app = await appHarness(null, 'ko'), form = await fillQuickCheck(app, '');
      const text = expected.join(', ');
      await uploadQuickText(app, outside ? '' : text, outside ? {risk_text: text} : {}, 'scan.pdf');
      assert.deepEqual(chipNames(app), expected);
      const invalid = app.all().filter(node => node.classList.contains('qc-chip') && node.attributes['aria-invalid'] === 'true');
      assert.deepEqual(invalid.map(node => node.children[0].textContent), [expected[1]]);
      await form.fire('submit'); assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
      await invalid[0].children.at(-1).fire('click');
      assert.deepEqual(chipNames(app), [expected[0], expected[2]]);
      await form.fire('submit');
      assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, [expected[0], expected[2]].join('\n'));
    });
  }
}

const documentBoundaryGroups = ['(서울특별시 강남구 테헤란로 123)', '(주식회사 한빛식품)',
  '복합조미료(정제수 간장 돼지)', '（서울특별시 강남구 테헤란로 123）',
  '[서울특별시 강남구 테헤란로 123]', '{서울특별시 강남구 테헤란로 123}', '복합조미료(정제수 간장[대두 돼지])',
  ...[200, 201, 250, 300].map(size => '(' + '가 '.repeat(Math.floor((size - 3) / 2))
    + '나'.repeat(size - 2 - 2 * Math.floor((size - 3) / 2)) + ')')];
for (const [index, group] of documentBoundaryGroups.entries()) {
  for (const character of ['가', '😀']) {
    test(`quick-check preserves bounded OCR group ${index} across a 200-character boundary (${character})`, async () => {
      const app = await appHarness(null, 'ko'), form = await fillQuickCheck(app, '');
      const prefix = character.repeat(199 - [...group.split(/\s+/)[0]].length), suffix = '후'.repeat(150);
      const text = `${prefix} ${group} ${suffix}, 돼지국밥 상사, 에탄올`;
      const expected = [prefix, ...([...group].length + 151 <= 200 ? [group + ' ' + suffix] : [group, suffix]),
        '돼지국밥 상사', '에탄올'];
      assert.ok([...text].length > 300);
      await uploadQuickText(app, text, {mode: 'full_risk_outside'}, 'scan.pdf');
      assert.deepEqual(chipNames(app), expected);
      assert.equal(app.all().some(node => node.classList.contains('qc-chip') && node.attributes['aria-invalid'] === 'true'), false);
      assert.equal(app.get('qc-ingredients-error').textContent, '');
      await form.fire('submit');
      assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, expected.join('\n'));
    });
  }
}

test('quick-check only cuts inside an oversized bracket group and preserves separate risks', async () => {
  const app = await appHarness(null, 'ko'), form = await fillQuickCheck(app, '');
  const group = '(' + '가 '.repeat(149) + '나)';
  assert.equal([...group].length, 301);
  await uploadQuickText(app, group + ', 돼지국밥 상사, 에탄올');
  const names = chipNames(app);
  assert.ok(names.length > 3); assert.deepEqual(names.slice(-2), ['돼지국밥 상사', '에탄올']);
  assert.equal(names.slice(0, -2).join(' '), group);
  assert.ok(names.every(name => [...name].length <= 200));
  const invalid = app.all().filter(node => node.classList.contains('qc-chip') && node.attributes['aria-invalid'] === 'true');
  await form.fire('submit'); assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
  for (const chip of invalid) await chip.children.at(-1).fire('click');
  await form.fire('submit');
  assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, '돼지국밥 상사\n에탄올');
});

test('quick-check deduplicates review notices and counts risk text separately', async () => {
  const app = await appHarness(null, 'ko');
  await uploadQuickText(app, '원료(', {risk_text: '위험('});
  assert.equal(fileStates(app)[0].textContent.split(dict.ko.qc_file_review).length - 1, 1);
  await uploadQuickText(app, '', {risk_text: '상호: 돼지국밥 상사', kind: 'nib_business_license',
    kind_key: 'qc_kind_nib_business_license', mode: 'full_no_label'});
  assert.ok(fileStates(app)[1].textContent.includes('돼지·알코올 관련 문장 1개'));
  assert.ok(!fileStates(app)[1].textContent.includes('원재료 1개 읽음'));
});

test('quick-check merges case and padding while preserving the first displayed name and file sources', async () => {
  const app = await appHarness(null, 'ko');
  await uploadQuickText(app, 'Ethanol', {risk_text: ' ethanol '}, 'first.png');
  await uploadQuickText(app, ' ETHANOL ', {}, 'second.png');
  assert.deepEqual(chipNames(app), ['Ethanol']);
  assert.equal(fileStates(app)[0].textContent.split('\n')[0], dict.ko.qc_file_ingredients_read.replace('{count}', '1'));
  const stored = JSON.parse(app.storage.get('halal-pre-draft')).chips;
  assert.equal(stored[0].sources.length, 2); assert.equal(stored[0].sources[0].outside, true);
  await app.get('qc-files').children[0].children.at(-1).fire('click');
  assert.deepEqual(chipNames(app), ['Ethanol']);
});

test('quick-check locks previous result buttons during resubmission and unlocks after failure', async () => {
  const app = await appHarness(null, 'ko'), form = await fillQuickCheck(app, '소금');
  await form.fire('submit'); await tick();
  const signup = app.all().find(node => node.tagName === 'button' && node.textContent === dict.ko.qc_signup);
  let finish;
  app.responses.set('/pe/quick-check', () => new Promise(resolve => {finish = resolve;}));
  const sending = form.fire('submit'); await tick();
  const locked = signup.disabled;
  finish({status: 500, body: '{}'}); await sending;
  assert.equal(locked, true); assert.equal(signup.disabled, false);
});

test('quick-check drops blank restored chips before display and saving', async () => {
  const draft = {chips: [{value: ''}, {value: '  \n '}, {value: '소금'}]};
  const app = await appHarness(null, 'ko', 20, {storage: [['halal-pre-draft', JSON.stringify(draft)]]});
  assert.deepEqual(chipNames(app), ['소금']);
  assert.deepEqual(JSON.parse(app.storage.get('halal-pre-draft')).chips.map(chip => chip.value), ['소금']);
});

test('quick-check sends files serially through the whole server response and keeps edits made while waiting', async () => {
  let finish;
  const app = await appHarness(null, 'ko', 20, {responses: [[extractURL, () => new Promise(resolve => {finish = resolve;})]]});
  const input = app.get('qc-files-input');
  input.files = [{name: 'business.png', size: 100}, {name: 'ingredients.pdf', size: 100}];
  const reading = input.fire('change'); await tick();
  assert.equal(app.calls.filter(call => call.url === extractURL).length, 1); assert.equal(app.readers.length, 1);
  assert.deepEqual(fileStates(app).map(node => node.textContent), [dict.ko.qc_file_reading, dict.ko.qc_file_queued]);
  assert.equal(app.get('qc-files-drop').attributes['aria-disabled'], 'true');
  const form = app.all().find(node => node.tagName === 'form');
  app.get('qc-company').value = '직접 쓴 회사'; app.get('qc-product').value = '직접 쓴 제품';
  await form.fire('input'); await form.fire('submit');
  assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
  app.responses.set(extractURL, extractResponse('소금, 설탕', {category: 'food'}));
  finish(extractResponse('', {mode: 'full_no_label', kind: 'nib_business_license',
    kind_key: 'qc_kind_nib_business_license', company_name: '사업자 회사', product_name: '서류 제품'}));
  await reading;
  assert.deepEqual(app.calls.filter(call => call.url === extractURL).map(call => call.body.filename), ['business.png', 'ingredients.pdf']);
  assert.equal(app.get('qc-company').value, '직접 쓴 회사'); assert.equal(app.get('qc-product').value, '직접 쓴 제품');
  assert.deepEqual(chipNames(app), ['소금', '설탕']); assert.equal(input.disabled, false);
  app.get('qc-email').value = 'contact@example.com'; app.get('qc-phone').value = '010-1234-5678'; app.get('qc-consent').checked = true;
  await form.fire('submit'); assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, '소금\n설탕');
});

test('quick-check removes queued/in-flight files without resurrecting chips and reset clears a pending batch', async () => {
  for (const reset of [false, true]) {
    let finish;
    const app = await appHarness(null, 'ko', 20, {responses: [[extractURL, () => new Promise(resolve => {finish = resolve;})]]});
    const input = app.get('qc-files-input'); input.files = [{name: 'a.png', size: 100}, {name: 'b.png', size: 100}];
    const reading = input.fire('change'); await tick();
    if (reset) await app.click(dict.ko.qc_reset);
    else {
      for (const row of [...app.get('qc-files').children]) await row.children.at(-1).fire('click');
    }
    finish(extractResponse()); await reading;
    assert.deepEqual(chipNames(app), []); assert.equal(app.get('qc-files').children.length, 0);
    assert.equal(app.calls.filter(call => call.url === extractURL).length, 1);
    assert.equal(input.disabled, false);
    if (reset) assert.equal(app.storage.has('halal-pre-draft'), false);
  }
});

test('quick-check removes a source file without losing duplicate ingredients from remaining files', async () => {
  const app = await appHarness(null, 'ko');
  await uploadQuickText(app, '소금, 설탕', {}, 'first.png');
  await uploadQuickText(app, '소금, 정제수', {}, 'second.pdf');
  assert.deepEqual(chipNames(app), ['소금', '설탕', '정제수']);
  await app.get('qc-files').children[0].children.at(-1).fire('click');
  assert.deepEqual(chipNames(app), ['소금', '정제수']);
  assert.ok(!app.get('qc-chips').textContent.includes('first.png'));
  await app.get('qc-files').children[0].children.at(-1).fire('click');
  assert.deepEqual(chipNames(app), []);
});

test('quick-check blocks a complete form with zero chips and leaves an ambiguous category unselected', async () => {
  const app = await appHarness(null, 'ko');
  await uploadQuickText(app, '', {mode: 'full_no_label', kind: 'product_specification',
    kind_key: 'qc_kind_product_specification', product_name: '합성제품', category: null});
  assert.equal(app.all().some(node => node.type === 'radio' && node.checked), false);
  for (const [name, value] of Object.entries({company: '합성회사', email: 'contact@example.com', phone: '010-1234-5678'})) {
    app.get('qc-' + name).value = value;
  }
  app.all().find(node => node.type === 'radio' && node.value === 'food').checked = true;
  app.get('qc-consent').checked = true;
  await app.all().find(node => node.tagName === 'form').fire('submit');
  assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
  assert.equal(app.get('qc-ingredients-error').textContent, dict.ko.qc_error_ingredients);
  assert.equal(app.get('qc-files-drop').focused, true);
});

for (const lang of ['ko', 'en', 'id']) {
  for (const [file, error] of [[{name: 'empty.png', size: 0}, 'invalid'],
    [{name: 'large.pdf', size: 20 * 1024 * 1024 + 1}, 'too_large'], [{name: 'file.exe', size: 100}, 'type']]) {
    test(`quick-check rejects ${file.name} before local reading in ${lang}`, async () => {
      const app = await appHarness(null, lang, 200), input = app.get('qc-files-input');
      input.files = [file]; let stopped = false;
      await input.fire('change', {bubbles: true, stopPropagation() {stopped = true; this.cancelBubble = true;}});
      assert.equal(stopped, true); assert.equal(fileStates(app)[0].textContent, dict[lang]['qc_file_' + error]);
      assert.equal(app.readers.length, 0); assert.equal(app.calls.some(call => call.url === extractURL), false);
      assert.equal(app.storage.has('halal-pre-draft'), false);
    });
  }
  for (const fileDataURL of ['data:', 'data:application/pdf;base64,']) {
    test(`quick-check rejects empty base64 in ${lang}: ${fileDataURL}`, async () => {
      const app = await appHarness(null, lang, 20, {fileDataURL}), input = app.get('qc-files-input');
      input.files = [{name: 'empty.pdf', size: 1}]; await input.fire('change');
      assert.equal(fileStates(app)[0].textContent, dict[lang].qc_file_invalid);
      assert.equal(input.disabled, false); assert.ok(!app.calls.some(call => call.url === extractURL));
    });
  }
}

test('quick-check enforces ten files across selections and accepts exactly 20MB', async () => {
  const app = await appHarness(null, 'ko', 200, {responses: [[extractURL, extractResponse('소금')]]});
  const input = app.get('qc-files-input'); input.files = Array.from({length: 11}, (_, i) => ({name: i + '.png', size: 100}));
  await input.fire('change'); assert.equal(app.readers.length, 0);
  assert.equal(app.get('qc-file-status').textContent, dict.ko.qc_file_limit);
  input.files = input.files.slice(0, 9); input.files[0].size = 20 * 1024 * 1024;
  await input.fire('change'); assert.equal(app.calls.filter(call => call.url === extractURL).length, 9);
  input.files = [{name: '10.png', size: 100}, {name: '11.png', size: 100}]; await input.fire('change');
  assert.equal(app.readers.length, 9); assert.equal(app.get('qc-file-status').classList.contains('error'), true);
  input.files = input.files.slice(0, 1); await input.fire('change');
  assert.equal(app.readers.length, 10); assert.equal(app.get('qc-file-status').textContent, '');
  await app.click(dict.ko.qc_reset); assert.equal(app.get('qc-file-status').classList.contains('error'), false);
});

test('quick-check file selection cancellation stops change propagation without creating a draft', async () => {
  const app = await appHarness(null, 'ko'), input = app.get('qc-files-input'); let stopped = false;
  Object.defineProperty(input, 'files', {get() {assert.equal(stopped, true); return [];}});
  await input.fire('change', {bubbles: true, stopPropagation() {stopped = true; this.cancelBubble = true;}});
  assert.equal(app.storage.has('halal-pre-draft'), false); assert.equal(app.readers.length, 0);
});

for (const extension of ['.JPG', '.jpeg', '.png', '.PDF', '.docx', '.XLSX']) {
  test(`quick-check bounds Unicode filenames while preserving ${extension}`, async () => {
    const app = await appHarness(null, 'ko', 20, {responses: [[extractURL, extractResponse()]]});
    const input = app.get('qc-files-input'); input.files = [{name: '📄가'.repeat(150) + extension, size: 100}];
    await input.fire('change');
    const filename = app.calls.find(call => call.url === extractURL).body.filename;
    assert.equal([...filename].length, 200); assert.ok(filename.endsWith(extension));
  });
}

for (const fail of [false, true]) {
  test(`quick-check extraction locks page departure and unlocks after ${fail ? 'failure' : 'success'}`, async () => {
    const app = await appHarness(null, 'ko', 20, {deferFileRead: true, responses: [[extractURL, extractResponse()]]});
    const departure = () => {
      const event = {preventDefault() {this.prevented = true;}};
      for (const listener of app.windowListeners.beforeunload) listener(event);
      return event;
    };
    assert.equal(departure().prevented, undefined);
    const input = app.get('qc-files-input'); input.files = [{name: 'file.png', size: 100}];
    const reading = input.fire('change');
    assert.equal(departure().prevented, true); assert.equal(departure().returnValue, '');
    app.readers[0][fail ? 'onerror' : 'onload'](); await reading;
    assert.equal(departure().prevented, undefined); assert.equal(input.disabled, false);
    if (fail) {
      assert.equal(fileStates(app)[0].textContent, dict.ko.qc_file_error);
      assert.equal(app.calls.some(call => call.url === extractURL), false);
    }
  });
}

test('quick-check restores only names and chips, purges legacy contacts and never restores files', async () => {
  const draft = {company: '저장 회사', product: '저장 제품', email: 'private@example.com', phone: '010-0000-0000',
    ingr: '이전 글자', cat: 'food', agree: true, file_b64: 'private', chips: [
      {value: '<소금>', sources: [{id: 'old', name: 'source.pdf', outside: true}]}]};
  const app = await appHarness(null, 'ko', 20, {storage: [['halal-pre-draft', JSON.stringify(draft)]]});
  assert.equal(app.get('qc-company').value, draft.company); assert.equal(app.get('qc-product').value, draft.product);
  assert.equal(app.get('qc-email').value, ''); assert.equal(app.get('qc-phone').value, '');
  assert.equal(app.get('qc-consent').checked, false); assert.equal(app.all().some(node => node.type === 'radio' && node.checked), false);
  assert.deepEqual(chipNames(app), ['<소금>']); assert.equal(app.get('qc-files').children.length, 0);
  assert.ok(app.get('qc-chips').textContent.includes(dict.ko.qc_file_risk_note));
  assert.deepEqual(Object.keys(JSON.parse(app.storage.get('halal-pre-draft'))).sort(), ['chips', 'company', 'product']);
});

for (const text of ['가'.repeat(19998), '가'.repeat(20000)]) {
  test(`quick-check preserves ${text.length} existing characters and blocks oversized combined submission`, async () => {
    const app = await appHarness(null, 'ko');
    await uploadQuickText(app, text); await uploadQuickText(app, '돼지, 에탄올');
    assert.deepEqual(chipNames(app), [text.slice(0, 300) + '…', '돼지', '에탄올']);
    assert.equal(JSON.parse(app.storage.get('halal-pre-draft')).chips[0].value, text);
    assert.ok(app.get('main').textContent.includes(dict.ko.qc_error_ingredients_length));
    await app.all().find(node => node.tagName === 'form').fire('submit');
    assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
  });
}

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} failed analysis can be retried by the applicant and reviewer`, async () => {
    for (const role of ['applicant', 'auditor']) {
      const app = await appHarness(role, lang);
      app.model.documents = [{document_id: 'failed-doc', filename: 'registration.pdf',
        doc_type: 'nib_business_license', status: 'failed', has_file: true, analysis_pending: false}];
      await app.click(app.company);
      assert.ok(app.get('main').textContent.includes(dict[lang].intake_doc_failed));
      const retry = app.all().find(n => n.tagName === 'button' && n.textContent === dict[lang].reprocess);
      assert.equal(!!retry, true);
      if (retry) {
        await app.click(dict[lang].reprocess); await tick();
        assert.ok(app.calls.some(c => c.url.endsWith('/documents/failed-doc/reprocess') && c.method === 'POST'));
        assert.ok(app.get('main').textContent.includes(dict[lang].file_pending));
        app.model.analysis_pending = false;
        app.model.documents[0].status = 'recognized'; app.model.documents[0].analysis_pending = false;
        app.model.documents[0].identity_check = true;
        await app.intervals[0]();
        assert.ok(app.get('main').textContent.includes(dict[lang].nib_check_required));
        assert.ok(!app.get('main').textContent.includes(dict[lang].intake_doc_failed));
      }
    }
  });
}

const hasClass = (node, name) => (node.className || '').split(' ').includes(name);
const uploadRows = app => app.all().filter(n => hasClass(n, 'upload-row'));
const uploadSummary = app => app.all().find(n => hasClass(n, 'upload-summary')).textContent;
const documentRows = app => app.all().filter(n => hasClass(n, 'file'));
const documentGroups = app => app.all().filter(n => hasClass(n, 'file-group'));
const fileSummary = app => app.all().find(n => hasClass(n, 'file-summary')).textContent;
const summaryText = (lang, total, recognized, unrecognized, pending) => dict[lang].files_summary
  .replace('{total}', total).replace('{recognized}', recognized).replace('{unrecognized}', unrecognized).replace('{pending}', pending);

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} saved submission survives an expired follow-up read`, async () => {
    const app = await appHarness('applicant', lang); await app.click(app.company);
    app.model.analysis_pending = true;
    app.responses.set('/pe/cases/case1/submit', {status: 200,
      body: JSON.stringify({ok: true, submit_requested: true, draft_status: 'analysis_pending'})});
    app.responses.set('/pe/cases/case1?lang=' + lang, {status: 401, body: '{}'});
    await app.click(dict[lang].submit);
    assert.equal(app.get('message').textContent, dict[lang].submit_requested);
    assert.equal(app.timers.length, 0);
    assert.equal(app.calls.filter(c => c.url.endsWith('/submit')).length, 1);
    assert.ok(app.all().some(n => n.textContent === dict[lang].submit_requested));
  });

  test(`real ${lang} duplicate files are labeled and counted separately`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.documents = [fileFixture('material_list', 1), fileFixture('material_list', 2, 'duplicate')];
    await app.click(app.company);
    assert.match(fileSummary(app), new RegExp(dict[lang].files_count_duplicate.replace('{count}', 1)));
    assert.ok(app.all().some(n => n.textContent === dict[lang].intake_doc_duplicate));
  });
}

test('reviewer sees contextual exclusion reason, filename and original sentence', async () => {
  const app = await appHarness('auditor', 'ko');
  app.model.draft.sections.materials.context_exclusions = [{name: 'Blood', filename: 'safety.pdf',
    disposition: 'context_excluded', reason: 'msds_safety_section', evidence: 'Medium: blood'}];
  await app.click(app.company);
  const list = app.all().find(n => hasClass(n, 'context_exclusions'));
  assert.ok(list.textContent.includes('safety.pdf') && list.textContent.includes('Medium: blood'));
  assert.ok(list.textContent.includes(dict.ko.context_msds_safety_section));
});

for (const lang of ['ko', 'en', 'id']) test(`reviewer sees excluded MSDS number and source in ${lang}`, async () => {
  const app = await appHarness('auditor', lang);
  app.model.draft.sections.materials.context_exclusions = [{kind: 'measurement', param_key: 'ethanol_pct', value: 95,
    name: 'ethanol_pct: 95 %', filename: '17-1 MSDS 자료.pdf', disposition: 'context_excluded',
    reason: 'msds_toxic_exposure', evidence: 'TWA 1000 ppm (에틸 알코올 95%기준)'}];
  await app.click(app.company);
  const list = app.all().find(n => hasClass(n, 'context_exclusions'));
  for (const text of ['ethanol_pct: 95 %', '17-1 MSDS 자료.pdf', 'TWA 1000 ppm (에틸 알코올 95%기준)',
    dict[lang].context_msds_toxic_exposure]) assert.ok(list.textContent.includes(text));
});

function fileFixture(doc_type, index, status = 'recognized') {
  return {document_id: 'file-' + index, filename: 'evidence-' + index + '.pdf', doc_type, status,
    recognized: status === 'recognized', analysis_pending: status === 'pending', has_file: true};
}

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} 24-file upload shows aggregate progress, folded active details and no completed rows`, async () => {
    const app = await appHarness('applicant', lang); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = Array.from({length: 24}, (_, i) => ({name: `batch-${i}.pdf`, size: 3}));
    await input.fire('change'); await tick();
    assert.equal(uploadSummary(app), dict[lang].uploads_progress.replace('{count}', 0).replace('{total}', 24));
    assert.equal(app.get('upload-details').tagName, 'details');
    assert.equal(app.get('upload-details').children[0].tagName, 'summary');
    assert.equal(app.get('upload-details').open, false);
    assert.ok(uploadRows(app).every(row => row.parent === app.get('upload-details')));
    app.get('upload-details').open = true;
    for (let i = 0; i < 24; i++) {
      const details = app.get('upload-details');
      app.xhrs[i].upload.onprogress({lengthComputable: true, loaded: 1, total: 2});
      assert.equal(app.get('upload-details'), details, 'Byte progress preserves the open disclosure and its focus');
      assert.equal(details.open, true);
      assert.equal(app.get('upload-total').max, 100);
      assert.equal(app.get('upload-total').attributes['aria-label'], dict[lang].uploads_overall_progress);
      assert.equal(app.get('upload-total').value, (100 * i + 47.5) / 24);
      app.xhrs[i].finish(); await tick();
      assert.equal(app.get('upload-' + i), undefined, 'Completed upload rows disappear immediately');
      assert.equal(uploadRows(app).length, 23 - i);
      if (i < 23) {
        assert.equal(uploadSummary(app), dict[lang].uploads_progress.replace('{count}', i + 1).replace('{total}', 24));
        assert.ok(uploadRows(app).every(row => row.parent === app.get('upload-details')));
      }
    }
    assert.equal(uploadSummary(app), dict[lang].uploads_complete.replace('{count}', 24));
    assert.equal(app.get('upload-progress').children.length, 1, 'Only a compact completion summary remains');
    assert.ok(hasClass(app.get('upload-progress').children[0], 'muted'));
    assert.equal(app.get('upload-details'), undefined);
    assert.equal(app.get('upload-total'), undefined);
    assert.equal(documentRows(app).length, 24);
    assert.equal(fileSummary(app), summaryText(lang, 24, 0, 0, 24));
  });

  test(`real ${lang} failed uploads remain visible and retry individually without duplicates or early submission`, async () => {
    const app = await appHarness('applicant', lang); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = ['good.pdf', '<svg onload=x>.pdf', 'retry-second.pdf'].map(name => ({name, size: 3}));
    await input.fire('change'); await tick(); app.xhrs[0].finish(); await tick();
    app.xhrs[1].onerror(); app.xhrs[1].onloadend(); await tick();
    const firstFailure = uploadRows(app).find(row => hasClass(row, 'failed'));
    assert.equal(firstFailure.parent, app.get('upload-progress'));
    assert.equal(firstFailure.children[0].textContent, '<svg onload=x>.pdf');
    assert.equal(firstFailure.children[2].disabled, true);
    await firstFailure.children[2].fire('click'); await tick();
    assert.equal(app.xhrs.length, 3, 'Retry cannot start a concurrent upload task');
    app.xhrs[2].onerror(); app.xhrs[2].onloadend(); await tick();
    assert.equal(app.get('upload-details'), undefined);
    const failures = uploadRows(app);
    assert.equal(failures.length, 2);
    assert.ok(failures.every(row => hasClass(row, 'failed') && row.parent === app.get('upload-progress')));
    assert.ok(failures.every(row => !row.children[2].disabled && row.children[2].textContent === dict[lang].upload_retry));
    assert.equal(failures[1].children[2].attributes['aria-label'], dict[lang].upload_retry + ': retry-second.pdf');
    assert.equal(uploadSummary(app), dict[lang].uploads_complete.replace('{count}', 1) + ' · ' +
      dict[lang].uploads_failed.replace('{count}', 2));
    await failures[1].children[2].fire('click'); await tick();
    assert.equal(app.xhrs[3].body.filename, 'retry-second.pdf');
    assert.equal(app.xhrs[3].body.upload_id, app.xhrs[2].body.upload_id);
    const submitting = app.click(dict[lang].submit); await tick();
    assert.ok(!app.calls.some(c => c.url.endsWith('/submit')));
    app.xhrs[3].finish(); await tick(); await submitting;
    assert.equal(app.get('message').textContent, dict[lang].upload_failed);
    assert.ok(!app.calls.some(c => c.url.endsWith('/submit')), 'Remaining failed files still block submission');
    assert.equal(uploadRows(app).length, 1);
    await uploadRows(app)[0].children[2].fire('click'); await tick();
    assert.equal(app.xhrs[4].body.filename, '<svg onload=x>.pdf');
    assert.equal(app.xhrs[4].body.upload_id, app.xhrs[1].body.upload_id);
    app.xhrs[4].finish(); await tick();
    assert.equal(app.xhrs.length, 5);
    assert.equal(uploadSummary(app), dict[lang].uploads_complete.replace('{count}', 3));
    assert.equal(uploadRows(app).length, 0);
    assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
  });

  test(`real ${lang} pending and unrecognized group badges match the summary through polling and filters`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.analysis_pending = true;
    app.model.documents = [
      ...Array.from({length: 5}, (_, i) => fileFixture('nib_business_license', i)),
      ...Array.from({length: 4}, (_, i) => fileFixture(i % 2 ? 'other' : 'material_list', 5 + i, 'unrecognized')),
      ...Array.from({length: 15}, (_, i) => fileFixture(i % 2 ? 'other' : 'material_list', 9 + i, 'pending'))];
    delete app.model.documents[23].status; // Legacy pending documents also get their own group, even with a known type.
    await app.click(app.company);
    const check = (recognized, unrecognized, pending, extra = '') => {
      assert.equal(fileSummary(app), summaryText(lang, 24, recognized, unrecognized, pending) + extra);
      const groups = documentGroups(app);
      assert.equal(groups.reduce((sum, group) => sum + Number(group.children[0].children[1].textContent), 0), 24);
      for (const [className, status, count] of [['analyzing', 'pending', pending], ['needs-attention', 'unrecognized', unrecognized]]) {
        const group = groups.find(g => hasClass(g, className));
        if (!count) {assert.equal(group, undefined); continue;}
        assert.equal(Number(group.children[0].children[1].textContent), count);
        assert.equal(group.children.length - 1, count);
        assert.ok(group.children.slice(1).every(row => hasClass(row.children[2], status)));
        assert.equal(documentRows(app).filter(row => hasClass(row.children[2], status)).length, count);
      }
      if (pending && unrecognized) assert.ok(groups.findIndex(g => hasClass(g, 'analyzing')) < groups.findIndex(g => hasClass(g, 'needs-attention')));
    };
    check(5, 4, 15);
    for (const [i, status] of ['recognized', 'unrecognized', 'attached', 'unsupported', 'unreadable'].entries()) {
      Object.assign(app.model.documents[9 + i], {status, doc_type: i < 2 ? 'material_list' : 'other'});
    }
    await app.intervals[0]();
    const extra = ' · ' + ['attached', 'unsupported', 'unreadable'].map(s => dict[lang]['files_count_' + s].replace('{count}', 1)).join(' · ');
    check(6, 5, 10, extra);
    const other = documentGroups(app).find(g => g.children[0].children[0].textContent === dict[lang].other);
    assert.equal(other.children[0].children[1].textContent, '3');
    assert.ok(!hasClass(other, 'needs-attention'));
    await app.click(dict[lang].files_filter_unrecognized);
    assert.equal(documentGroups(app).length, 1);
    assert.equal(documentGroups(app)[0].children[0].children[1].textContent, '5');
    assert.equal(documentRows(app).length, 5);
    assert.equal(fileSummary(app), summaryText(lang, 24, 6, 5, 10) + extra);
    await app.click(dict[lang].files_filter_all);
    app.model.documents.slice(14).forEach(doc => {doc.status = 'recognized'; doc.analysis_pending = false;});
    app.model.analysis_pending = false;
    await app.intervals[0]();
    check(16, 5, 0, extra);
  });

  test(`real ${lang} 44-file view groups by checklist order, counts once and collapses only large groups`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.required_doc_types = ['nib_business_license', 'material_list'];
    app.model.documents = [
      ...Array.from({length: 25}, (_, i) => fileFixture('halal_certificate', i)),
      ...Array.from({length: 7}, (_, i) => fileFixture('material_list', 25 + i)),
      ...Array.from({length: 4}, (_, i) => fileFixture('other', 32 + i, 'unrecognized')),
      ...Array.from({length: 6}, (_, i) => fileFixture('nib_business_license', 36 + i)),
      ...Array.from({length: 2}, (_, i) => fileFixture('other', 42 + i, 'pending'))];
    const original = JSON.stringify(app.model.documents);
    await app.click(app.company);
    assert.equal(fileSummary(app), summaryText(lang, 44, 38, 4, 2));
    const groups = documentGroups(app), names = groups.map(g => g.children[0].children[0].textContent);
    const expected = {ko: ['사업자등록증', '원재료 목록', '할랄 인증서'],
      en: ['Business registration', 'Material list', 'Halal certificate'], id: ['NIB', 'Daftar bahan', 'Sertifikat halal']}[lang];
    assert.deepEqual(names, [...expected, dict[lang].file_pending, dict[lang].other + ' · ' + dict[lang].files_unrecognized]);
    assert.deepEqual(groups.map(g => g.children[0].children[1].textContent), ['6', '7', '25', '2', '4']);
    assert.deepEqual(groups.map(g => g.open), [true, false, false, true, true]);
    assert.ok(groups.every(g => g.tagName === 'details' && g.children[0].tagName === 'summary'));
    assert.ok(hasClass(groups.at(-1), 'needs-attention'));
    assert.ok(hasClass(groups.at(-2), 'analyzing'));
    assert.equal(documentRows(app).length, 44);
    assert.equal(JSON.stringify(app.model.documents), original);
    assert.ok(documentRows(app).every(row => !row.textContent.includes(dict[lang].uploaded)));
    assert.ok(documentRows(app).every(row => row.children[3].title === dict[lang].preview &&
      row.children[3].children[0].textContent === dict[lang].file_preview_label));
    assert.ok(!app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].ai_draft));
    const progress = app.all().find(n => n.tagName === 'progress');
    assert.equal(progress.value, 2); assert.equal(progress.max, 2);
  });

  test(`real ${lang} unrecognized filter excludes analyzing and attachments, keeps totals and preserves upload controls`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.documents = [fileFixture('nib_business_license', 1),
      fileFixture('other', 2, 'unrecognized'), fileFixture('material_list', 3, 'unrecognized'),
      fileFixture('other', 4, 'pending'), fileFixture('other', 5, 'attached'),
      fileFixture('other', 6, 'unsupported'), fileFixture('material_list', 7, 'unreadable')];
    // The server's reading status wins over stale legacy booleans or a verdict-like label.
    Object.assign(app.model.documents[4], {recognized: true, analysis_pending: true, status_label: 'HALAL PASS'});
    await app.click(app.company);
    const originalSummary = summaryText(lang, 7, 1, 2, 1) + ' · ' +
      ['attached', 'unsupported', 'unreadable'].map(s => dict[lang]['files_count_' + s].replace('{count}', 1)).join(' · ');
    assert.equal(fileSummary(app), originalSummary);
    const drop = app.all().find(n => hasClass(n, 'drop'));
    const filter = app.all().find(n => n.tagName === 'button' && n.textContent === dict[lang].files_filter_unrecognized);
    assert.equal(filter.attributes['aria-pressed'], 'false');
    await filter.fire('click');
    assert.equal(filter.attributes['aria-pressed'], 'true');
    assert.equal(fileSummary(app), originalSummary);
    assert.deepEqual(documentRows(app).map(row => row.children[1].textContent), ['evidence-2.pdf', 'evidence-3.pdf']);
    assert.equal(app.all().find(n => hasClass(n, 'drop')), drop);
    await app.click(dict[lang].refresh);
    assert.equal(documentRows(app).length, 2);
    await app.click(dict[lang].files_filter_all);
    assert.equal(documentRows(app).length, 7);
    const files = app.all().find(n => hasClass(n, 'document-files'));
    for (const state of ['recognized', 'unrecognized', 'pending', 'attached', 'unsupported', 'unreadable']) {
      assert.ok(documentRows(app).some(row => row.children[2].className === 'file-status ' + state));
    }
    assert.ok(!files.textContent.includes('HALAL PASS'));
    app.model.documents = [fileFixture('material_list', 8)];
    await app.click(dict[lang].refresh); await app.click(dict[lang].files_filter_unrecognized);
    assert.equal(documentRows(app).length, 0);
    assert.ok(files !== app.all().find(n => hasClass(n, 'document-files')));
    assert.ok(app.get('main').textContent.includes(dict[lang].files_no_unrecognized));
    await app.click(dict[lang].back); await app.click(app.company);
    assert.equal(documentRows(app).length, 1); // New detail views start with all documents.
  });

  test(`real ${lang} title separates pending guidance and confirmed registration number`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.company_name_pending = true;
    await app.click(app.company);
    const title = () => app.all().find(n => n.tagName === 'h1').textContent;
    const subtitle = () => app.all().find(n => hasClass(n, 'case-subtitle')).textContent;
    assert.equal(title(), dict[lang].company_pending_short);
    assert.equal(subtitle(), dict[lang].company_pending_hint);
    const headline = app.all().find(n => hasClass(n, 'case-title'));
    assert.equal(headline.children[0].tagName, 'h1');
    assert.ok(hasClass(headline.children[1], 'badge'));
    assert.equal(headline.children[1].textContent, dict[lang].draft_pending);
    assert.ok(app.get('main').children[0].children.every(n => n.tagName === 'button'));
    app.model.company_name_pending = false;
    app.model.intake_check = intakeFixture(lang);
    app.model.intake_check.company.filled.push({field: 'nib', value: '123-45-67890'});
    await app.click(dict[lang].refresh);
    assert.equal(title(), app.company);
    assert.equal(subtitle(), dict[lang].intake_field_nib + ' · 123-45-67890');
    assert.ok(!app.get('main').textContent.includes(dict[lang].company_pending_hint));
    app.model.intake_check = null; app.model.nib = '9876543210';
    await app.click(dict[lang].refresh);
    assert.equal(subtitle(), dict[lang].intake_field_nib + ' · 9876543210');
    delete app.model.nib; await app.click(dict[lang].refresh);
    assert.equal(subtitle(), dict[lang].company_registration_pending);
    app.model.company_name = '  '; await app.click(dict[lang].refresh);
    assert.equal(title(), dict[lang].company_pending_short);
    assert.equal(subtitle(), dict[lang].company_pending_hint);
    assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
  });
}

test('unrecognized groups stay initially expanded above six files and preview buttons carry safe full names', async () => {
  const app = await appHarness();
  app.model.documents = Array.from({length: 8}, (_, i) => fileFixture('unknown_legacy_type', i, 'unrecognized'));
  const filename = '<img src=x onerror=alert(1)> ' + 'Long file name '.repeat(10) + '.PDF';
  app.model.documents[0].filename = filename;
  app.model.documents[1].filename = 'no-extension'; app.model.documents[1].has_file = false;
  await app.click(app.company);
  assert.equal(documentGroups(app).length, 1);
  assert.equal(documentGroups(app)[0].open, true);
  assert.ok(!app.get('main').textContent.includes('unknown_legacy_type'));
  const rows = documentRows(app);
  assert.equal(rows[0].children[0].textContent, 'PDF');
  assert.equal(rows[0].children[1].textContent, filename);
  assert.equal(rows[0].children[1].title, filename);
  assert.equal(rows[0].children[3].attributes['aria-label'], dict.en.preview + ': ' + filename);
  assert.equal(rows[0].children[3].title, dict.en.preview);
  assert.equal(rows[0].children[3].children[0].textContent, dict.en.file_preview_label);
  assert.ok(hasClass(rows[0].children[3].children[0], 'file-preview-label'));
  assert.equal(rows[0].children[3].children[1].attributes['aria-hidden'], 'true');
  assert.equal(rows[1].children[0].textContent, 'FILE');
  assert.equal(rows[1].children[3].disabled, true);
  assert.equal(rows[1].children[3].title, dict.en.file_preview_unavailable);
  assert.ok(rows[1].children[3].attributes['aria-label'].includes('no-extension'));
  assert.equal(app.all().filter(n => ['script', 'img', 'svg'].includes(n.tagName)).length, 0);
});

test('checklist and upload precede files, receipt details stay compact and staff drafts precede files', async () => {
  for (const role of ['applicant', 'auditor', 'admin']) {
    const app = await appHarness(role);
    app.model.intake_check = intakeFixture('en');
    app.model.intake_check.materials.groups = [{key: 'product', count: 1}];
    app.model.documents = [fileFixture('nib_business_license', 1)];
    await app.click(app.company);
    const children = app.get('main').children;
    const heading = children.findIndex(n => hasClass(n, 'case-heading'));
    const receipt = children.findIndex(n => hasClass(n, 'intake-check'));
    const checklist = children.findIndex(n => hasClass(n, 'document-checklist'));
    const files = children.findIndex(n => hasClass(n, 'document-files'));
    assert.ok(heading > 0 && heading < receipt && receipt < checklist && checklist < files);
    const details = app.all().find(n => hasClass(n, 'intake-details'));
    assert.equal(details.tagName, 'details'); assert.ok(!details.open);
    assert.ok(details.textContent.includes(dict.en.intake_actions));
    assert.ok(details.textContent.includes(dict.en.material_group_product + ' · 1'));
    const progress = children[checklist].children.find(n => n.tagName === 'progress');
    assert.equal(progress.value, 1); assert.equal(progress.max, 3);
    if (role === 'applicant') {
      const upload = app.all().find(n => hasClass(n, 'drop')).parent;
      assert.ok(checklist < children.indexOf(upload) && children.indexOf(upload) < files);
      assert.ok(!app.get('main').textContent.includes(dict.en.ai_draft));
      assert.ok(!app.get('main').textContent.includes('PASS'));
    } else {
      const draft = app.all().find(n => n.className === 'badge ai').parent;
      assert.ok(checklist < children.indexOf(draft) && children.indexOf(draft) < files);
    }
  }
});

test('empty document list has zero summary and missing checklist chips without empty groups', async () => {
  const app = await appHarness(); await app.click(app.company);
  assert.equal(fileSummary(app), summaryText('en', 0, 0, 0, 0));
  assert.equal(documentGroups(app).length, 0);
  assert.equal(app.all().filter(n => n.className === 'submission-chip missing').length, 3);
  const progress = app.all().find(n => n.tagName === 'progress');
  assert.equal(progress.value, 0); assert.equal(progress.max, 3);
  assert.ok(app.get('document-groups').textContent.includes(dict.en.no_files));
});

test('refresh preserves user-expanded receipt and document groups while a new detail resets defaults', async () => {
  const app = await appHarness();
  app.model.intake_check = intakeFixture('en');
  app.model.documents = Array.from({length: 7}, (_, i) => fileFixture('halal_certificate', i));
  await app.click(app.company);
  const receipt = app.all().find(n => hasClass(n, 'intake-details'));
  const group = documentGroups(app)[0];
  assert.equal(group.open, false); assert.equal(receipt.open, false);
  group.open = true; await group.fire('toggle');
  receipt.open = true; await receipt.fire('toggle');
  await app.click(dict.en.refresh);
  assert.equal(documentGroups(app)[0].open, true);
  assert.equal(app.all().find(n => hasClass(n, 'intake-details')).open, true);
  await app.click(dict.en.back); await app.click(app.company);
  assert.equal(documentGroups(app)[0].open, false);
  assert.equal(app.all().find(n => hasClass(n, 'intake-details')).open, false);
});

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
      assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].upload_retry));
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
  test(`real ${lang} busy uploads retry automatically before offering manual retry`, async () => {
    const app = await appHarness('applicant', lang, 200); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = [{name: 'evidence.pdf', size: 3}]; await input.fire('change'); await tick();
    for (let i = 0; i <= 5; i++) {
      app.xhrs[i].status = 429; app.xhrs[i].responseText = JSON.stringify({detail: {code: 'BUSY'}});
      app.xhrs[i].onload(); app.xhrs[i].onloadend(); await tick();
      if (i < 5) {const timer = app.retryTimers.shift(); assert.equal(timer.ms, 5000); timer.callback(); await tick();}
    }
    assert.equal(app.get('message').textContent, dict[lang].busy);
    assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].upload_retry));
  });
}

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} signup asks only for account, email, password and consent`, async () => {
    const app = await appHarness(null, lang);
    await app.click(dict[lang].qc_auth);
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
    assert.ok(checklist.textContent.includes(dict[lang].checklist_progress.replace('{count}', 2).replace('{total}', 3)));
    assert.ok(rows[0].textContent.includes(dict[lang].intake_doc_recognized));
    assert.ok(rows[0].textContent.includes('✓ ' + dict[lang].checklist_submitted));
    assert.ok(rows[1].textContent.includes(dict[lang].file_pending));
    assert.ok(rows[2].textContent.includes(dict[lang].checklist_missing));
    assert.ok(app.get('main').textContent.includes(dict[lang].intake_doc_unrecognized));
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
      assert.ok(app.get('main').textContent.includes(dict[lang].company_pending_short));
      assert.ok(!app.get('main').textContent.includes('My Company'));
      await app.click(dict[lang].company_pending_short);
      assert.equal(app.all().find(n => n.tagName === 'h1').textContent, dict[lang].company_pending_short);
      assert.equal(app.all().find(n => n.className === 'muted case-subtitle').textContent, dict[lang].company_pending_hint);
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

test('pre-assessment checklist shows production facility evidence and omits the later SJPH manual', async () => {
  const app = await appHarness();
  app.model.required_doc_types = ['nib_business_license', 'factory_registration', 'material_list'];
  await app.click(app.company);
  const list = app.all().find(n => n.className === 'card document-checklist').children.find(n => n.tagName === 'ul');
  assert.equal(list.children.length, 3);
  assert.ok(list.children[1].textContent.includes(dict.en.production_facility_evidence));
  assert.ok(list.children[1].textContent.includes(dict.en.checklist_missing));
  assert.doesNotMatch(list.textContent, /SJPH|sjph_manual/);
});

for (const lang of ['ko', 'en', 'id']) {
  test(`facility checklist uses live upload and deletion status instead of draft snapshots in ${lang}`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.required_doc_types = ['factory_registration'];
    app.model.intake_check = {facility_evidence: {status: 'missing'}, documents: [], company: {filled: [], empty: []},
      materials: {registered: [], needs_confirmation: []}, missing: [], actions: []};
    app.model.facility_evidence = {status: 'missing'};
    await app.click(app.company);
    const checklist = () => app.all().find(n => n.className === 'card document-checklist');
    assert.ok(checklist().textContent.includes(dict[lang].checklist_missing));
    app.model.documents = [fileFixture('factory_registration', 1)];
    app.model.facility_evidence = {status: 'submitted'};
    await app.click(dict[lang].refresh);
    assert.ok(checklist().textContent.includes('✓ ' + dict[lang].checklist_submitted));
    assert.ok(!checklist().textContent.includes(dict[lang].checklist_missing));
    assert.equal(checklist().children.find(n => n.tagName === 'progress').value, 1);
    for (const stale of ['submitted', 'alternative']) {
      app.model.intake_check.facility_evidence = {status: stale};
      app.model.documents = [];
      app.model.facility_evidence = {status: 'missing'};
      await app.click(dict[lang].refresh);
      assert.ok(checklist().textContent.includes(dict[lang].checklist_missing));
      assert.ok(!checklist().textContent.includes('✓ ' + dict[lang].checklist_submitted));
      assert.ok(!checklist().textContent.includes(dict[lang].checklist_alternative));
      assert.equal(checklist().children.find(n => n.tagName === 'progress').value, 0);
    }
    delete app.model.facility_evidence;
    await app.click(dict[lang].refresh);
    assert.ok(checklist().textContent.includes(dict[lang].checklist_missing));
    assert.ok(!checklist().textContent.includes(dict[lang].checklist_alternative));
  });

  test(`facility alternative is a separate checklist state in ${lang}`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.required_doc_types = ['nib_business_license', 'factory_registration'];
    app.model.documents = [fileFixture('nib_business_license', 1)];
    app.model.facility_evidence = {status: 'alternative'};
    await app.click(app.company);
    const checklist = app.all().find(n => n.className === 'card document-checklist');
    const rows = checklist.children.find(n => n.tagName === 'ul').children;
    assert.ok(rows[1].textContent.includes(dict[lang].production_facility_evidence));
    assert.ok(rows[1].textContent.includes(dict[lang].production_facility_requirement));
    assert.ok(rows[1].textContent.includes(dict[lang].checklist_alternative));
    assert.ok(!rows[1].textContent.includes(dict[lang].checklist_missing));
    assert.ok(!rows[1].textContent.includes('✓ ' + dict[lang].checklist_submitted));
    assert.equal(checklist.children.find(n => n.tagName === 'progress').value, 2);
  });

  test(`legacy receipt labels use the current facility name in ${lang}`, async () => {
    const app = await appHarness('applicant', lang);
    app.model.intake_check = {ok: false, documents: [{filename: 'facility.pdf', doc_type: 'factory_registration',
      label: 'OLD FACTORY LABEL', status_label: 'Recognized'}], company: {filled: [], empty: []},
      materials: {registered: [], needs_confirmation: []}, missing: [{doc_type: 'factory_registration', label: 'OLD FACTORY LABEL'}],
      actions: [{code: 'missing_document', doc_type: 'factory_registration', text: 'Upload OLD FACTORY LABEL'}]};
    await app.click(app.company);
    const receipt = app.all().find(n => n.className === 'card intake-check');
    assert.ok(receipt.textContent.includes(dict[lang].production_facility_evidence));
    assert.ok(receipt.textContent.includes(dict[lang].intake_action_facility_missing));
    assert.ok(!receipt.textContent.includes('OLD FACTORY LABEL'));
    assert.equal(app.model.intake_check.missing[0].label, 'OLD FACTORY LABEL');
  });
}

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
    assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict.en.upload_retry));
  }
});

test('analysis completion updates the pending company name and checklist without a manual refresh', async () => {
  const app = await appHarness();
  app.model.company_name = null; app.model.company_name_pending = true;
  app.model.analysis_pending = true;
  app.model.documents = [{filename: 'registration.pdf', doc_type: 'other', analysis_pending: true, recognized: false}];
  await app.click(app.company);
  assert.equal(app.all().find(n => n.tagName === 'h1').textContent, dict.en.company_pending_short);
  app.model.company_name = 'Registered Company'; app.model.company_name_pending = false;
  app.model.analysis_pending = false;
  Object.assign(app.model.documents[0], {doc_type: 'nib_business_license', analysis_pending: false, recognized: true});
  await app.intervals[0]();
  assert.equal(app.all().find(n => n.tagName === 'h1').textContent, 'Registered Company');
  const checklist = app.all().find(n => n.className === 'card document-checklist');
  assert.ok(checklist.children.find(n => n.tagName === 'ul').children[0].textContent.includes(dict.en.intake_doc_recognized));
  const reads = app.calls.length; await app.intervals[0]();
  assert.equal(app.calls.length, reads, 'Completed draft preparation does not keep polling');
});

test('real applicant UI saves submission after upload without waiting for analysis', async () => {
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
  await submitting;
  assert.equal(app.timers.length, 0);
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

test('intake preserves supplied folder paths for material usage grouping', async () => {
  const app = await appHarness(); await app.click(app.company);
  const input = app.all().find(n => n.type === 'file');
  input.files = [{name: 'Ethyl alcohol_MSDS.pdf', size: 3,
    webkitRelativePath: '제조 관련 물질/8.2 Cleaning Alcohol/Ethyl alcohol_MSDS.pdf'}];
  await input.fire('change'); await tick();
  assert.equal(app.xhrs[0].body.filename, input.files[0].webkitRelativePath);
});

for (const lang of ['ko', 'en', 'id']) test(`real ${lang} reviewer material row shows removed KMA exemption`, async () => {
  const app = await appHarness('auditor', lang), tr = dict[lang];
  Object.assign(app.model.draft.sections.materials, {
    material_groups: [{key: 'product', rows: [{name: 'Ectoin', status: 'needs_confirmation',
      evidence_tier: 'source_documents', kma1360_only: true, risk_reasons: ['source_check', 'kma1360_only']}]}]
  });
  await app.click(app.company);
  const materials = app.all().find(n => n.className === 'material-judgments');
  const row = materials.children.find(n => n.textContent.includes('Ectoin'));
  assert.ok(row.textContent.includes(tr.risk_kma1360_only));
  assert.ok(row.textContent.includes(tr.material_evidence_source_documents));
  assert.ok(!row.textContent.includes(tr.material_evidence_certificate));
  assert.equal(row.children.filter(n => n.textContent === tr.risk_kma1360_only).length, 1);
  if (lang === 'ko') assert.equal(tr.risk_kma1360_only, 'KMA 1360엔 있었으나 301/2026에서 빠짐 — 계도기간 확인');
});

for (const lang of ['ko', 'en', 'id']) test(`real ${lang} material groups keep aliases, evidence and folded measurements`, async () => {
  const app = await appHarness('auditor', lang);
  Object.assign(app.model.draft.sections.materials, {
    material_groups: [
      {key: 'product', rows: [{name: 'OLIGO-HA', status: 'certificate_linked', original_names: ['OLIGO-HA'],
        certificates: [{issuer: 'BPJPH', filename: '2. OLIGO-HA 등 MUI 할랄 인증서.pdf'}], certificate_numbers: ['ID00410028587300925']}]},
      {key: 'packaging', rows: [{name: 'Polyethylene', status: 'low_risk', original_names: ['Polyethylene', '폴리에틸렌', '에텐 단일중합체']},
        {name: 'EBS', status: 'needs_confirmation', original_names: ['EBS', '아크라왁스']}]},
      {key: 'processing_aid', rows: [{name: 'Ethanol', status: 'needs_confirmation', original_names: ['Ethanol', 'Ethyl alcohol']}]}
    ],
    risk_keywords: [{name: 'Alcoholic beverage', filename: '실린지 염료 MSDS.pdf', disposition: 'risk_keyword',
      evidence: ['Do not give alcoholic beverages.', '<img src=x onerror=alert(1)>']}],
    negative_declarations: [{declaration: 'pork free', filename: 'Pork Free Statement.pdf', evidence: 'Does not contain pork.'}],
    other_measurements: [{param_key: 'arsenic_ppm', value: null, unit: 'ppm'}],
    suspect_candidates: [{value: '※ 작성 시 참고사항', suspect: 'form_instruction', filename: 'Form 3-10.xlsx'}]
  });
  await app.click(app.company);
  const lists = app.all().filter(n => n.className === 'material-judgments');
  assert.equal(lists.length, 3);
  assert.ok(lists[0].textContent.includes('BPJPH') && lists[0].textContent.includes('ID00410028587300925'));
  assert.ok(lists[1].textContent.includes('폴리에틸렌') && lists[1].textContent.includes(dict[lang].material_status_low_risk));
  assert.ok(lists[2].textContent.includes('Ethyl alcohol') && lists[2].textContent.includes(dict[lang].material_status_needs_confirmation));
  assert.ok(lists.every(n => !n.textContent.includes('Alcoholic beverage') && !n.textContent.includes('arsenic_ppm')));
  const risk = app.all().find(n => n.className === 'risk_keywords');
  assert.ok(risk.textContent.includes('실린지 염료 MSDS.pdf') && risk.textContent.includes('Do not give'));
  assert.equal(app.all().filter(n => n.tagName === 'img').length, 0);
  const details = app.all().find(n => n.className === 'other-measurements');
  assert.equal(details.tagName, 'details');
  assert.ok(!details.open && details.textContent.includes('arsenic_ppm'));
  assert.ok(app.get('main').textContent.includes(dict[lang].negative_declarations));
  assert.ok(app.get('main').textContent.includes(dict[lang].suspect_form_instruction));
});

for (const lang of ['ko', 'en', 'id']) test(`real ${lang} alcohol review rows retain evidence as text`, async () => {
  const app = await appHarness('auditor', lang);
  const review = [{uid: 'ing.ethanol', category: 'alcohol'}];
  const filename = 'source_<img src=x>.pdf', evidence = 'Ethanol 70% <b> & sample';
  Object.assign(app.model.draft.sections.materials, {
    grounds: [{code: 'PROCESSING_AID_ALCOHOL_REVIEW', name: 'Ethanol', filename,
      text_by_lang: {[lang]: dict[lang].processing_aid_alcohol_review},
      review_restrictions: review, evidence: [evidence]}],
    material_groups: [{key: 'processing_aid', rows: [{name: 'Ethanol', preassessment_verdict: 'ready',
      review_restrictions: review, sources: [{filename}]}]}],
    risk_keywords: [{name: 'Ethanol', filename, evidence: [evidence], disposition: 'risk_keyword',
      review_restrictions: review}]
  });
  await app.click(app.company);
  for (const className of ['material-judgments', 'risk_keywords']) {
    const list = app.all().find(n => n.className === className);
    assert.ok(list.textContent.includes(dict[lang].processing_aid_alcohol_review));
    assert.ok(list.textContent.includes(filename));
  }
  const section = app.all().find(n => n.className === 'card material-section');
  const grounds = section.children.find(n => n.tagName === 'ul');
  assert.equal(grounds.children.length, 1);
  for (const value of ['Ethanol', filename, evidence]) assert.ok(grounds.textContent.includes(value));
  assert.equal(app.all().filter(n => n.tagName === 'img' || n.tagName === 'b').length, 0);
});

for (const lang of ['ko', 'en', 'id']) test(`final ${lang} alcohol block removes advisory badges everywhere`, async () => {
  const app = await appHarness('auditor', lang);
  const restrictions = [{uid: 'ing.ethanol', category: 'alcohol'}];
  Object.assign(app.model.draft.sections.materials, {
    verdict: 'supplement',
    grounds: [{code: 'PREASSESSMENT_RESTRICTED', text_by_lang: {[lang]: dict[lang].preassessment_supplement},
      restrictions, blocking: true}],
    material_groups: [{key: 'processing_aid', rows: [{name: 'Ethanol', preassessment_verdict: 'supplement',
      restrictions, review_restrictions: [], sources: [{filename: 'bundle.pdf'}]}]}],
    risk_keywords: [{name: 'Ethanol', filename: 'bundle.pdf', disposition: 'risk_keyword',
      evidence: ['Product Ingredients: Ethanol 15%'], restrictions, review_restrictions: []}]
  });
  await app.click(app.company);
  const row = app.all().find(n => n.className === 'material-judgments');
  assert.ok(row.textContent.includes('Ethanol'));
  assert.ok(row.textContent.includes(dict[lang].preassessment_supplement));
  assert.ok(!row.textContent.includes(dict[lang].preassessment_ready));
  const section = app.all().find(n => n.className === 'card material-section');
  assert.ok(!section.textContent.includes(dict[lang].processing_aid_alcohol_review));
  assert.ok(section.textContent.includes('Product Ingredients: Ethanol 15%'));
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
  test(`real ${lang} receipt distinguishes source documents and no evidence`, async () => {
    const app = await appHarness('applicant', lang), tr = dict[lang];
    app.model.status = 'in_review';
    app.model.intake_check = intakeFixture(lang);
    app.model.intake_check.materials = {registered: [{name: 'Water', evidence_tier: 'none', reason_codes: []}],
      needs_confirmation: [{name: 'Glycerin', evidence_tier: 'source_documents', reason_codes: ['source_documents_missing'],
        reasons: [tr.intake_reason_source_documents_missing]}]};
    await app.click(app.company);
    const details = app.all().find(n => hasClass(n, 'intake-details'));
    assert.ok(details.textContent.includes('Water · ' + tr.material_evidence_none));
    assert.ok(details.textContent.includes('Glycerin · ' + tr.intake_reason_source_documents_missing));
    assert.ok(!details.textContent.includes(tr.intake_reason_certificate_missing));
  });

  test(`real ${lang} source supplement uploads preserve selected acceptable type and item`, async () => {
    const kinds = ['supplier_declaration', 'coa_msds', 'origin_certificate', 'halal_certificate'];
    for (const kind of kinds) {
      const app = await appHarness('applicant', lang);
      Object.assign(app.model, {status: 'in_review', stage: 'intake', supplement_items: [{item_id: 'source-1',
        code: 'material_evidence', evidence_type: 'source_documents', doc_type: 'supplier_declaration',
        acceptable_doc_types: kinds, label: dict[lang].intake_mail_source_document,
        text: dict[lang].intake_action_source_documents.replace('{names}', 'Glycerin'), active: true, status: 'missing'}]});
      await app.click(app.company);
      const select = app.all().find(n => n.tagName === 'select' && n.attributes['aria-label'] === dict[lang].intake_mail_required);
      assert.deepEqual(select.children.map(n => n.value), kinds);
      select.value = kind;
      const input = app.all().find(n => n.type === 'file' && n.attributes['aria-label'].startsWith(dict[lang].supplement_upload));
      input.files = [{name: kind + '.pdf', size: 12}]; await input.fire('change'); await tick();
      assert.equal(app.xhrs[0].body.doc_type, kind);
      assert.equal(app.xhrs[0].body.supplement_item_id, 'source-1');
    }
  });
}

test('intake confirmation shows certificate status once and preserves other reasons and issuers', async () => {
  for (const lang of ['ko', 'en', 'id']) {
    const app = await appHarness('applicant', lang), tr = dict[lang];
    const missing = tr.intake_reason_certificate_missing, other = tr.intake_reason_name_confirmation;
    const linked = tr.intake_certificate_linked.replace('{numbers}', 'ID0012');
    app.model.status = 'in_review';
    app.model.intake_check = intakeFixture(lang);
    app.model.intake_check.materials.needs_confirmation = [
      {name: 'Unlinked', certificate_linked: false, certificate_numbers: [],
        reason_codes: ['certificate_missing'], reasons: [missing]},
      {name: 'Needs review', certificate_linked: false, certificate_numbers: [], reasons: [missing, other]},
      {name: 'Linked', certificate_linked: true, certificate_numbers: ['ID0012'],
        certificate_issuers: ['Test Issuer'], reasons: [linked, other]}];
    await app.click(app.company);
    const details = app.all().find(n => hasClass(n, 'intake-details'));
    const heading = details.children.findIndex(n => n.tagName === 'h3' && n.textContent === tr.intake_confirmation);
    assert.deepEqual(details.children[heading + 1].children.map(n => n.textContent), [
      'Unlinked · ' + missing,
      'Needs review · ' + missing + ' · ' + other,
      'Linked · ' + linked + ' · Test Issuer · ' + other]);
  }
});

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

  test(`real ${lang} checklist and document chips preserve receipt reading states`, async () => {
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
      const label = doc.status === 'unsupported' ? tr.file_unsupported : doc.status_label;
      assert.ok(checklist.textContent.includes(label));
      assert.ok(card.textContent.includes(doc.filename + ' · ' + doc.label + ' · ' + doc.status_label));
      const fileRow = app.all().find(n => n.className === 'file' && n.textContent.includes(doc.filename));
      assert.ok(fileRow && fileRow.textContent.includes(label));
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
    const sent = app.calls.find(c => c.url.endsWith('/submit')).body;
    assert.equal(sent.lang, lang); assert.ok(sent.request_id);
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

for (const archive of [false, true]) {
  test(`BUSY retries ${archive ? 'archive' : 'document'} upload at retry_after at most five times`, async () => {
    const app = await appHarness(); await app.click(app.company);
    const input = app.all().find(n => n.type === 'file');
    input.files = [{name: archive ? 'source.zip' : 'source.pdf', size: 100}];
    await input.fire('change'); await tick();
    for (let i = 0; i <= 5; i++) {
      assert.equal(app.xhrs.length, i + 1);
      const xhr = app.xhrs[i];
      xhr.status = 429; xhr.responseText = JSON.stringify({detail: {code: 'BUSY', retry_after: 3}});
      xhr.onload(); xhr.onloadend(); await tick();
      if (i < 5) {
        const timer = app.retryTimers.shift(); assert.ok(timer); assert.equal(timer.ms, 3000);
        timer.callback(); await tick();
        assert.deepEqual(app.xhrs[i + 1].body, app.xhrs[0].body);
      }
    }
    assert.equal(app.retryTimers.length, 0);
    assert.equal(app.xhrs.length, 6);
    assert.ok(uploadRows(app).some(row => row.textContent.includes(dict.en.failed)));
  });
}

test('one active case hides creation until terminal; search and sort include account and normalized number', async () => {
  const app = await appHarness('applicant');
  assert.ok(!app.all().some(n => n.tagName === 'button' && n.textContent === dict.en.new_case));
  app.model.status = 'ready'; await app.click(dict.en.refresh);
  assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict.en.new_case));
  assert.equal(PE.activeCase({status: 'supplement'}), true);
  assert.equal(PE.activeCase({status: 'closed'}), false);
  const values = [{case_id: 'a', company_name: 'Zed', nib: '123-45-67890', applicant_accounts: ['jil'], status: 'in_review', priority_count: 4, updated_at: '2026-12-01'},
    {case_id: 'b', company_name: null, applicant_accounts: ['amira'], status: 'ready', priority_count: 1, updated_at: '2026-12-02'}];
  assert.deepEqual(PE.caseRows(values, 'JIL').map(c => c.case_id), ['a']);
  assert.deepEqual(PE.caseRows(values, '1234567890').map(c => c.case_id), ['a']);
  assert.deepEqual(PE.caseRows(values, '', 'ready').map(c => c.case_id), ['b']);
  assert.deepEqual(PE.caseRows(values, '', '', 'priority').map(c => c.case_id), ['a', 'b']);
  assert.deepEqual(PE.caseRows(values).map(c => c.case_id), ['b', 'a']);
});

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} staff list is searchable table with summaries, account, duplicate and mail status`, async () => {
    const app = await appHarness('auditor', lang);
    Object.assign(app.model, {company_name_pending: true, applicant_accounts: ['applicant-01'], nib: '123-45-67890',
      recommendation: 'supplement', missing_required_count: 3, applicant_action_count: 4, priority_count: 2,
      reviewer_report: {status: 'sent'}, duplicate_cases: [{case_id: 'other'}]});
    await app.click(dict[lang].refresh);
    const table = app.all().find(n => n.tagName === 'table' && n.className === 'case-table');
    for (const value of [dict[lang].company_pending_short, 'applicant-01', '123-45-67890',
      dict[lang].reviewer_report_sent, dict[lang].duplicate_warning]) assert.ok(table.textContent.includes(value));
    const headings = table.children[0].children[0].children;
    assert.deepEqual(headings.map(n => n.textContent), ['company', 'intake_field_nib', 'status', 'recommendation',
      'list_missing', 'list_actions', 'reviewer_priority', 'reviewer_report', 'updated_at'].map(key => dict[lang][key]));
    const cells = table.children[1].children[0].children;
    assert.equal(cells.length, 9);
    assert.equal(cells[0].children[1].textContent, 'applicant-01');
    assert.equal(cells[0].children[2].className, 'badge supplement');
    assert.equal(cells[0].children[2].textContent, dict[lang].duplicate_warning);
    assert.ok(!cells.slice(1).some(n => n.textContent.includes(dict[lang].duplicate_warning)));
    const search = app.all().find(n => n.type === 'search');
    search.value = 'absent'; await search.fire('input');
    assert.ok(app.get('main').textContent.includes(dict[lang].empty));
    search.value = 'applicant-01'; await search.fire('input');
    assert.ok(app.get('main').textContent.includes('123-45-67890'));
    app.model.duplicate_cases = [];
    await app.click(dict[lang].refresh);
    assert.ok(!app.all().find(n => n.tagName === 'table').textContent.includes(dict[lang].duplicate_warning));
  });

  test(`real ${lang} applicant supplement section replaces the old intake card with a mail status line`, async () => {
    const app = await appHarness('applicant', lang);
    Object.assign(app.model, {status: 'in_review', intake_check: intakeFixture(lang),
      supplement_items: [{item_id: 'missing-1', label: 'Certificate', text: 'Upload evidence', active: true, status: 'missing'}]});
    await app.click(app.company);
    for (const status of [undefined, 'queued', 'sending', 'sent', 'failed', 'skipped_no_smtp', 'skipped_no_email', 'skipped_finalized']) {
      app.model.intake_notice = {status};
      await app.click(dict[lang].refresh);
      const card = app.all().find(n => hasClass(n, 'supplements'));
      const line = card.children.at(-1);
      const key = [undefined, 'queued', 'sending'].includes(status) ? 'pending' : status;
      assert.equal(line.textContent, dict[lang]['intake_notice_' + key]);
      assert.ok(hasClass(line, 'muted') && hasClass(line, 'supplement-notice'));
      assert.ok(!app.all().some(n => hasClass(n, 'intake-check') || hasClass(n, 'intake-details')));
      assert.ok(!app.get('main').textContent.includes(dict[lang].intake_resubmit));
      assert.equal(app.all().filter(n => hasClass(n, 'supplement-notice')).length, 1);
    }
    // A supplement verdict still shows the region when it has no item rows.
    app.model.status = 'supplement'; app.model.supplement_items = [];
    await app.click(dict[lang].refresh);
    assert.ok(app.all().some(n => hasClass(n, 'supplement-notice')));
    assert.ok(!app.all().some(n => hasClass(n, 'intake-check')));
    // With no supplement region, retain the full legacy receipt.
    app.model.status = 'in_review';
    await app.click(dict[lang].refresh);
    assert.ok(app.all().some(n => hasClass(n, 'intake-check')));
    assert.ok(!app.all().some(n => hasClass(n, 'supplement-notice')));
  });

  test(`real ${lang} staff intake cards remain visible with supplement items`, async () => {
    for (const role of ['admin', 'auditor']) {
      const app = await appHarness(role, lang);
      Object.assign(app.model, {intake_check: intakeFixture(lang), intake_notice: {status: 'failed'},
        supplement_items: [{item_id: 'missing-1', label: 'Certificate', active: true, status: 'missing'}]});
      await app.click(app.company);
      assert.ok(app.all().some(n => hasClass(n, 'intake-check')));
      assert.ok(!app.all().some(n => hasClass(n, 'supplement-notice')));
      assert.ok(app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].intake_notice_resend));
    }
  });

  test(`real ${lang} supplements are open, uploads carry item/type and submit waits for analysis`, async () => {
    const app = await appHarness('applicant', lang);
    Object.assign(app.model, {status: 'in_review', stage: 'intake', supplement_items: [{item_id: 'renewal-1',
      doc_type: 'halal_certificate', label: 'Certificate', text: 'Expired two documents <script>',
      status: 'missing', active: true, issue_count: 2}]});
    await app.click(app.company);
    const region = app.all().find(n => hasClass(n, 'supplements'));
    assert.ok(region && region.tagName === 'section' && region.textContent.includes('Expired two documents <script>'));
    assert.ok(app.get('main').textContent.includes(dict[lang].checklist_supplement.replace('{count}', 2)));
    const input = app.all().find(n => n.type === 'file' && n.attributes['aria-label'].startsWith(dict[lang].supplement_upload));
    input.files = [{name: 'renewal.pdf', size: 12}]; await input.fire('change'); await tick();
    assert.equal(app.xhrs[0].body.doc_type, 'halal_certificate');
    assert.equal(app.xhrs[0].body.supplement_item_id, 'renewal-1');
    const submitButton = () => app.all().find(n => n.tagName === 'button' && n.textContent === dict[lang].submit_supplement);
    assert.equal(submitButton().disabled, true);
    app.xhrs[0].finish(); await tick();
    assert.equal(submitButton().disabled, true);
    app.completeAnalysis(); await app.intervals[0]();
    assert.equal(submitButton().disabled, false);
    await app.click(dict[lang].submit_supplement);
    assert.ok(app.calls.some(c => c.url.endsWith('/submit')));
    assert.ok(!app.get('main').textContent.includes(dict[lang].ai_draft));
  });

  test(`real ${lang} current status shows only confirmed result and reviewer mail controls stay private`, async () => {
    const applicant = await appHarness('applicant', lang);
    applicant.model.draft = {recommendation: 'reject'};
    applicant.model.reviewer_report = {status: 'failed'};
    await applicant.click(applicant.company);
    assert.ok(applicant.all().some(n => n.attributes['aria-current'] === 'step'));
    assert.ok(!applicant.get('main').textContent.includes(dict[lang].reviewer_report));
    assert.ok(!applicant.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].pdf));
    Object.assign(applicant.model, {status: 'ready', stage: 'final', result: {verdict: 'ready', sections: {}, at: '2026-12-12'}});
    await applicant.click(dict[lang].refresh);
    const card = applicant.all().find(n => hasClass(n, 'current-state'));
    assert.ok(card.textContent.includes(dict[lang].ready));
    assert.ok(card.children.some(n => n.tagName === 'button' && n.textContent === dict[lang].pdf));
    const staff = await appHarness('auditor', lang);
    staff.model.reviewer_report = {status: 'failed', event_id: 'failed'};
    await staff.click(staff.company);
    assert.ok(staff.get('main').textContent.includes(dict[lang].reviewer_report_failed));
    await staff.click(dict[lang].reviewer_report_resend); await tick();
    assert.ok(staff.calls.some(c => c.url.endsWith('/reviewer-report/resend')));
    staff.model.reviewer_report = {status: 'sent', event_id: 'sent'};
    await staff.intervals[0]();
    assert.ok(staff.get('main').textContent.includes(dict[lang].reviewer_report_sent));
  });
}

test('duplicate closure requires an internal reason and posts to the staff endpoint', async () => {
  const app = await appHarness('admin');
  app.model.duplicate_cases = [{company_name: '<script>Company', case_id: 'peer', href: '/pre/?case=peer'}];
  await app.click(app.company);
  assert.ok(app.all().some(n => n.tagName === 'a' && n.href === '/pre/?case=peer'));
  await app.click(dict.en.close_duplicate);
  assert.equal(app.get('message').textContent, dict.en.reason_required);
  const reason = app.all().find(n => n.name === 'duplicate_close_reason'); reason.value = 'Checked duplicate';
  await app.click(dict.en.close_duplicate); await tick();
  assert.deepEqual(app.calls.find(c => c.url.endsWith('/close-duplicate')).body, {reason: 'Checked duplicate'});
  assert.ok(app.get('main').textContent.includes(dict.en.closed));
});

for (const lang of ['ko', 'en', 'id']) {
  test(`real ${lang} final and history cases never show duplicate closure`, async () => {
    for (const status of ['ready', 'reject', 'closed']) {
      const app = await appHarness('admin', lang);
      Object.assign(app.model, {status, active: false, duplicate_cases: [{case_id: 'peer', href: '/pre/?case=peer'}]});
      await app.click(app.company);
      assert.ok(!app.all().some(n => n.tagName === 'button' && n.textContent === dict[lang].close_duplicate));
    }
  });

  test(`real ${lang} only admin can reopen a duplicate closure with a reason`, async () => {
    for (const role of ['admin', 'auditor']) {
      const app = await appHarness(role, lang);
      Object.assign(app.model, {status: 'closed', active: false, can_reopen_duplicate: true, closure: {reason: 'Closed'}});
      await app.click(app.company);
      const button = app.all().find(n => n.tagName === 'button' && n.textContent === dict[lang].reopen_duplicate);
      assert.equal(!!button, role === 'admin');
      if (role === 'admin') {
        await app.click(dict[lang].reopen_duplicate);
        assert.equal(app.get('message').textContent, dict[lang].reason_required);
        app.all().find(n => n.name === 'duplicate_reopen_reason').value = 'Verified ownership';
        await app.click(dict[lang].reopen_duplicate); await tick();
        assert.deepEqual(app.calls.find(c => c.url.endsWith('/reopen-duplicate')).body, {reason: 'Verified ownership'});
        assert.equal(app.model.status, 'in_review');
      }
    }
  });

  test(`real ${lang} submitted request history closes upload and supplement controls`, async () => {
    const app = await appHarness('applicant', lang);
    Object.assign(app.model, {status: 'in_review', stage: 'review', draft_outdated: false,
      intake_check: {ok: true, documents: [], actions: [], missing: [], company: {filled: [], empty: []},
        materials: {registered: [], confirmation_needed: []}},
      supplement_items: [{item_id: 'request-1-0', code: 'doc_request', doc_type: 'halal_certificate',
        label: 'Certificate', text: 'Submitted evidence', active: false, status: 'submitted'}]});
    await app.click(app.company);
    assert.ok(app.get('main').textContent.includes(dict[lang].waiting));
    assert.ok(app.get('main').textContent.includes(dict[lang].supplement_submitted));
    assert.ok(!app.all().some(n => n.tagName === 'button' && [dict[lang].supplement_upload, dict[lang].submit_supplement].includes(n.textContent)));
    assert.equal(PE.supplementTypes(app.model).size, 0);
  });
}

test('unassigned duplicate is plain text, and forbidden deep links keep polling initialized', async () => {
  const app = await appHarness('auditor');
  app.model.duplicate_cases = [{case_id: 'peer', company_name: 'Other company', href: '/pre/?case=peer', can_open: false}];
  await app.click(app.company);
  assert.ok(app.get('main').textContent.includes('Other company'));
  assert.ok(!app.all().some(n => n.tagName === 'a' && n.href === '/pre/?case=peer'));
  const denied = await appHarness('auditor', 'en', 20, {search: '?case=denied',
    responses: [['/pe/cases/denied?lang=en', {status: 403, body: JSON.stringify({detail: {code: 'NOT_ASSIGNED'}})}]]});
  assert.equal(denied.intervals.length, 1);
  assert.ok(denied.get('message').textContent);
});

for (const lang of ['ko', 'en', 'id']) {
  test(`anonymous ${lang} quick check validates, restores, analyses and enters signup`, async () => {
    const app = await appHarness(null, lang), tr = dict[lang];
    assert.ok(app.get('header').textContent.includes(tr.qc_title));
    assert.equal(app.all().filter(node => node.type === 'radio').length, 6);
    let form = app.all().find(node => node.tagName === 'form');
    await form.fire('submit');
    assert.ok(app.get('main').textContent.includes(tr.qc_error_company));
    assert.ok(app.get('qc-company').focused);
    assert.ok(!app.calls.some(call => call.url === '/pe/quick-check'));
    for (const [key, value] of Object.entries({company: '<img src=x> Company', email: 'contact@example.com',
      phone: '01012345678', product: 'Product'})) app.get('qc-' + key).value = value;
    await uploadQuickText(app, '간장(대두, 젤라틴)');
    const phone = app.get('qc-phone'); await phone.fire('input', {target: phone});
    assert.equal(phone.value, '010-1234-5678');
    app.all().find(node => node.type === 'radio' && node.value === 'food').checked = true;
    app.get('qc-consent').checked = true;
    await form.fire('input');
    assert.ok(app.get('main').textContent.includes(tr.qc_chips_count.replace('{count}', '1')));
    assert.equal(JSON.parse(app.storage.get('halal-pre-draft')).company, '<img src=x> Company');
    assert.equal(JSON.parse(app.storage.get('halal-pre-draft')).agree, undefined);
    await app.click(tr.qc_auth); await app.click(tr.qc_back);
    assert.equal(app.get('qc-company').value, '<img src=x> Company');
    form = app.all().find(node => node.tagName === 'form');
    await form.fire('submit'); await tick();
    const request = app.calls.find(call => call.url === '/pe/quick-check');
    assert.equal(request.body.ingredients, '간장(대두, 젤라틴)');
    assert.equal(request.body.lang, lang); assert.equal(request.body.consent, true);
    assert.ok(app.get('main').textContent.includes(tr.qc_request_summary));
    assert.ok(app.get('main').textContent.includes(tr.qc_basis_risk.replace('{name}', '젤라틴')));
    assert.ok(app.get('main').textContent.includes(tr.qc_mail_sent));
    assert.ok(app.get('main').textContent.includes('<img src=x> Company'));
    assert.ok(!app.all().some(node => node.tagName === 'img'));
    await app.click(tr.qc_signup);
    assert.ok(app.all().some(node => node.name === 'password' && node.autocomplete === 'new-password'));
    await app.click(tr.qc_back); await app.click(tr.qc_reset);
    assert.equal(app.get('qc-company').value, '');
    assert.equal(app.storage.has('halal-pre-draft'), false);
    assert.equal(app.all().find(node => node.className === 'qc-result').hidden, true);
  });
}

test('quick-check staff section is only fetched and rendered for auditors and admins', async () => {
  for (const role of ['applicant', 'auditor', 'admin']) {
    const app = await appHarness(role, 'ko');
    assert.equal(app.calls.some(call => call.url === '/pe/quick-checks'), role !== 'applicant');
    assert.equal(app.get('main').textContent.includes(dict.ko.qc_requests.replace('{count}', '1')), role !== 'applicant');
    if (role !== 'applicant') assert.ok(app.get('main').textContent.includes('<lead> Company'));
  }
});

for (const lang of ['ko', 'en', 'id']) {
  for (const role of ['auditor', 'admin']) {
    for (const [name, verdict] of [['젤라틴', 'ready'], ['베이컨', 'supplement'], ['소금', null]]) {
      test(`recent quick checks show saved ${verdict || 'legacy'} proposal in ${lang} for ${role}`, async () => {
        const request = {company: name, product: 'Product', category: 'food', category_other: '',
          counts: {none: 1, source_documents: 2, certificate: 3}, created_at: '2026-12-16T00:00:00Z'};
        if (verdict) Object.assign(request, {recommendation: verdict, recommendation_key: 'preassessment_' + verdict});
        const app = await appHarness(role, lang, 20, {responses: [['/pe/quick-checks', {
          status: 200, body: JSON.stringify({total: 1, items: [request]})
        }]]});
        const section = app.all().find(node => node.className === 'qc qc-requests');
        const headers = section.querySelectorAll('th').map(node => node.textContent);
        assert.equal(headers[3], dict[lang].qc_judgment);
        const cells = section.querySelectorAll('td').map(node => node.textContent);
        assert.equal(cells[0], name);
        assert.equal(cells[3], verdict ? dict[lang]['preassessment_' + verdict] : '—');
        assert.deepEqual(cells.slice(4, 7), ['1', '2', '3']);
        if (verdict !== 'supplement') assert.ok(!section.textContent.includes(dict[lang].preassessment_supplement));
      });
    }
  }
}

for (const lang of ['ko', 'en', 'id']) {
  for (const [name, verdict] of [['소스(알코올)', 'supplement'], ['향료(알콜)', 'supplement'],
    ['가공식품(알코올 2%)', 'supplement'], ['혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))', 'supplement'],
    ['Sauce (Alcohol, Water)', 'supplement'], ['Benzyl (Alcohol)', 'ready'], ['Novelmodifier (Alcohol)', 'supplement']]) {
    test(`quick-check result keeps ${name} parent and child proposals consistent in ${lang}`, async () => {
      const tr = dict[lang], restricted = verdict === 'supplement';
      const child = {input_name: '알코올', tier: 'certificate', preassessment_verdict: 'supplement',
        document_key: 'intake_mail_halal_document', basis: []};
      const row = {input_name: name, tier: restricted ? 'certificate' : 'source_documents',
        preassessment_verdict: verdict, document_key: restricted ? 'intake_mail_halal_document' : 'intake_mail_source_document',
        basis: [], sub_results: restricted ? [child] : []};
      const app = await appHarness(null, lang, 20, {responses: [['/pe/quick-check', {status: 200,
        body: JSON.stringify({id: 'compound', mail_status: 'not_configured', result: {
          recommendation: verdict, recommendation_key: 'preassessment_' + verdict,
          counts: {total: 1, none: 0, source_documents: restricted ? 0 : 1, certificate: restricted ? 1 : 0}, rows: [row]
        }})}]]});
      await (await fillQuickCheck(app, name)).fire('submit'); await tick();
      const section = app.all().find(node => node.className === 'qc-result');
      assert.ok(section.textContent.includes(tr['preassessment_' + verdict]));
      assert.ok(!section.textContent.includes(tr['preassessment_' + (restricted ? 'ready' : 'supplement')]));
    });
  }
}

async function fillQuickCheck(app, ingredients, changes = {}) {
  await uploadQuickText(app, ingredients);
  for (const [key, value] of Object.entries({company: 'Company', email: 'contact@example.com',
    phone: '010-1234-5678', product: 'Product', ...changes})) app.get('qc-' + key).value = value;
  app.all().find(node => node.type === 'radio' && node.value === 'food').checked = true;
  app.get('qc-consent').checked = true;
  return app.all().find(node => node.tagName === 'form');
}

test('Office section submits only the restricted original line as a chip', async () => {
  const app = await appHarness(null, 'ko');
  const line = 'pork gelatin or ethyl alcohol in the finished product.';
  const form = await fillQuickCheck(app, 'Water');
  await uploadQuickText(app, 'Water', {mode: 'section', risk_text: line}, 'office.xlsx');
  assert.deepEqual(chipNames(app), ['Water', line]);
  assert.equal(app.all().some(node => node.className === 'qc-file-review'), false);
  await form.fire('submit');
  assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, 'Water\n' + line);
  assert.ok(!app.get('qc-chips').textContent.includes('contains no'));
});

for (const mode of ['full_no_label', 'ai_labeled']) {
  for (const [line, expression] of [
    ['P. O. R. K. gelatin (broken, ethanol', 'P. O. R. K.'],
    ['1) pork, ' + 'aaaa '.repeat(79) + 'ang ciu', 'ang ciu'],
    ['ethanol, ' + 'a '.repeat(90) + 'cannot guarantee free from pork ' + 'b '.repeat(59) + 'b', 'cannot guarantee free from pork'],
    ['1) pork, ' + 'aaaa '.repeat(79) + 'not free from pork', 'not free from pork'],
    ['pork, ' + 'a '.repeat(98) + 'ang ciu ' + 'b '.repeat(59) + 'b', 'ang ciu'],
  ]) {
    test(`${mode} displays the complete recovered boundary expression ${expression} (${line.length})`, async () => {
      const app = await appHarness(null, 'ko');
      await uploadQuickText(app, mode === 'ai_labeled' ? 'Water' : '', {mode, risk_text: line}, 'statement.pdf');
      const review = app.all().find(node => node.className === 'qc-file-review');
      assert.deepEqual(review.children.at(-1).children.map(node => node.textContent), [line]);
      assert.ok(review.textContent.includes(expression));
      assert.deepEqual(chipNames(app), mode === 'ai_labeled' ? ['Water'] : []);
    });
  }
}

test('mixed-width round bracket chips pass request validation and nested duplicate normalization', async () => {
  const app = await appHarness(null, 'ko');
  const ingredients = 'Chloride (Cl）\n铁（Fe)\nblend（sauce(water, salt）); blend(sauce（water,salt))';
  const form = await fillQuickCheck(app, ingredients);
  const expected = ['Chloride (Cl）', '铁（Fe)', 'blend（sauce(water, salt）)'];
  assert.deepEqual(chipNames(app), expected);
  assert.ok(app.all().filter(node => node.className === 'qc-chip').every(node => node.attributes['aria-invalid'] === 'false'));
  assert.ok(!app.get('main').textContent.includes(dict.ko.qc_error_parentheses));
  await form.fire('submit');
  assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, expected.join('\n'));
});

for (const lang of ['ko', 'en', 'id']) {
  for (const [ingredient, verdict] of [['젤라틴', 'ready'], ['베이컨', 'supplement']]) {
    test(`quick-check separates ${verdict} from certificate guidance in ${lang}`, async () => {
      const tr = dict[lang];
      const app = await appHarness(null, lang, 20, {responses: [['/pe/quick-check', {status: 200,
        body: JSON.stringify({id: 'policy', mail_status: 'not_configured', result: {
          recommendation: verdict, recommendation_key: 'preassessment_' + verdict,
          counts: {total: 1, none: 0, source_documents: 0, certificate: 1},
          rows: [{input_name: ingredient, tier: 'certificate', preassessment_verdict: verdict,
            document_key: 'intake_mail_halal_document', basis: [{key: 'qc_basis_risk', name: ingredient}]}]
        }})}]]});
      await (await fillQuickCheck(app, ingredient)).fire('submit'); await tick();
      const text = app.get('main').textContent;
      assert.ok(text.includes(tr['preassessment_' + verdict]));
      assert.ok(text.includes(tr.preassessment_evidence_hint));
      assert.ok(text.includes(tr.material_evidence_tier));
      assert.ok(text.includes(tr.qc_tier_certificate));
    });
  }
}

for (const ingredients of ['복합조미료(정제수, 포크엑기스)', '소시지(염화나트륨, 베이컨)', '막걸리(정제수)',
  '소스(알코올)', '향료(알콜)', '가공식품(알코올 2%)', '향미증진제(L-글루타민산나트륨)',
  '복합조미료(정제수; 포크엑기스)', '혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))', 'L-(+)-주석산',
  '복합원료(소듐벤조에이트, 알수없는원료xyz)', '간장(대두, 소맥)', '1,3-Butylene Glycol', '1,3-Butanediol',
  '1,2-헥산다이올', 'Poly(ethylene terephthalate)', '혼합제제(L-(+)-주석산, 정제수)',
  '식물성유지(팜유(말레이시아산) 100%)', '(소금)']) {
  test(`quick-check preserves the Gemini ingredient example: ${ingredients}`, async () => {
    const app = await appHarness(null, 'ko');
    const form = await fillQuickCheck(app, ingredients);
    await form.fire('input');
    const chips = app.all().find(node => node.className === 'chips');
    assert.equal(chips.children.length, 2);
    assert.deepEqual(chipNames(app), [ingredients]);
    assert.equal(chips.children[1].textContent, dict.ko.qc_chips_count.replace('{count}', '1'));
    await form.fire('submit');
    assert.equal(app.calls.find(call => call.url === '/pe/quick-check').body.ingredients, ingredients);
  });
}

test('quick-check chip boundaries retain numeric commas and nested components', async () => {
  const app = await appHarness(null, 'ko');
  const expected = ['1,3-Butylene Glycol', '1,2-헥산다이올', '혼합제제(L-(+)-주석산, 정제수)', '(소금)'];
  const form = await fillQuickCheck(app, expected.join(', ') + '; (소금)');
  await form.fire('input');
  const chips = app.all().find(node => node.className === 'chips');
  assert.deepEqual(chipNames(app), expected);
  assert.equal(chips.children.at(-1).textContent, dict.ko.qc_chips_count.replace('{count}', '4'));
});

for (const [ingredients, key] of [['소금)대두(', 'qc_error_parentheses'], ['간장(대두]', 'qc_error_parentheses'],
  ['간장(대두', 'qc_error_parentheses'], ['()', 'qc_error_ingredients'],
  ['소금' + ' '.repeat(299), 'qc_error_item_length'], ['소금' + ' '.repeat(19999), 'qc_error_ingredients_length']]) {
  test(`quick-check rejects malformed or padded ingredients: ${key} (${ingredients.length})`, async () => {
    const app = await appHarness(null, 'ko');
    await (await fillQuickCheck(app, ingredients)).fire('submit');
    assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
    assert.ok(app.get('main').textContent.includes(dict.ko[key]));
  });
}

for (const [field, value] of [['company', 'x' + ' '.repeat(200)], ['product', 'x' + ' '.repeat(200)],
  ['email', 'a@example.com' + ' '.repeat(242)], ['phone', '010-1234-5678' + ' '.repeat(8)]]) {
  test(`quick-check validates raw ${field} length before trimming`, async () => {
    const app = await appHarness(null, 'ko');
    await (await fillQuickCheck(app, '소금', {[field]: value})).fire('submit');
    assert.equal(app.calls.some(call => call.url === '/pe/quick-check'), false);
    assert.equal(app.get('qc-' + field).attributes['aria-invalid'], 'true');
  });
}

for (const lang of ['ko', 'en', 'id']) {
  test(`quick-check shows component judgments and the mail cap in ${lang}`, async () => {
    const tr = dict[lang];
    const app = await appHarness(null, lang, 20, {responses: [['/pe/quick-check', {status: 200,
      body: JSON.stringify({id: 'limited', mail_status: 'rate_limited', result: {
        counts: {total: 1, none: 0, source_documents: 1, certificate: 0}, rows: [{
          input_name: '복합조미료(정제수, 포크엑기스)', tier: 'source_documents',
          document_key: 'intake_mail_source_document', basis: [{key: 'qc_basis_unknown'}], sub_results: [
            {input_name: '정제수', tier: 'none', basis: [{key: 'qc_basis_exempt', name: 'Water'}]},
            {input_name: '<포크엑기스>', tier: 'source_documents', basis: [{key: 'qc_basis_unknown'}], sub_results: [
              {input_name: '젤라틴', tier: 'certificate', basis: [{key: 'qc_basis_risk', name: '젤라틴'}]}]}
          ]}]}})}]]});
    await (await fillQuickCheck(app, '복합조미료(정제수, 포크엑기스)')).fire('submit'); await tick();
    const main = app.get('main').textContent;
    assert.ok(main.includes('정제수: ' + tr.qc_tier_none));
    assert.ok(main.includes('<포크엑기스>: ' + tr.qc_tier_source_documents));
    assert.ok(main.includes('젤라틴: ' + tr.qc_tier_certificate));
    assert.ok(main.includes(tr.qc_mail_rate_limited));
    assert.ok(main.includes(tr.qc_result_title));
    assert.equal(app.calls.some(call => call.url.includes('/mail-status')), false);
    assert.equal(app.all().some(node => node.tagName === '포크엑기스'), false);
  });
}
