const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {harness, between, source, root} = require('./fixtures/uiv4_frontend.cjs');

test('D03 reason submission, required guard, and escaped document notes', async () => {
  const {c, dom, calls, notices} = harness();
  c.run(between('function _docReviewNote(d){', 'function _docVerifyBadge(d){'));
  c.load('aud-docproc.js');
  c.RS.auddDocs = {};
  c.App.closeModal = () => {};
  c.apiFetch = async (url, options) => {
    if(options?.method === 'PATCH') calls.push(JSON.parse(options.body));
    return {ok:true, json:async()=>[]};
  };
  dom['audd-reason'] = {value:' \n '};
  await c.App.auddReviewReasonOk('c1','d1','rejected');
  assert.equal(calls.length, 0);
  assert.match(notices[0], /반려 사유/);
  dom['audd-reason'].value = '  공정도 <script>alert(1)</script> 보완  ';
  await c.App.auddReviewReasonOk('c1','d1','rejected');
  assert.deepEqual(calls[0], {review_status:'rejected', reason:'공정도 <script>alert(1)</script> 보완'});
  dom['audd-reason'].value = '';
  await c.App.auddReviewReasonOk('c1','d1','rework');
  assert.deepEqual(calls[1], {review_status:'rework', reason:''});
  for(const status of ['rejected','rework']){
    const note = c._docReviewNote({review_status:status, review_note:calls[0].reason});
    assert.match(note, /&lt;script&gt;/);
    assert.doesNotMatch(note, /<script>/);
    assert.match(note, /font-size:12px/);
    assert.match(note, /data-noi18n/);
  }
  for(const status of ['approved','pending']) assert.equal(c._docReviewNote({review_status:status,review_note:'old'}), '');
  const rows = source.split('\n').filter(line=>line.includes('RVW[d.review_status]'));
  assert.equal(rows.length, 3);
  for(const row of rows) assert.ok(row.includes('${_docReviewNote(d)}'));
  const audit = c.AUDD_docTable('c1', [{document_id:'d1',review_status:'rejected',review_note:calls[0].reason}], 'pre');
  assert.match(audit, /&lt;script&gt;/);
});

test('D12 staff role updates translated title and submit without clearing inputs', () => {
  for(const lang of ['ko','en','id']){
    const {c, dom} = harness(lang);
    c.run(between('function consSignup(){', '/* =========================================================\n   APP SHELL'));
    const users = fs.readFileSync(path.join(root,'js/users.js'),'utf8');
    c.run(users.slice(0, users.indexOf('// ── 가입 승인: 역할 지정')));
    for(const id of ['cs-signup-role','cs-signup-title','cs-signup-submit']) dom[id] = {textContent:''};
    dom['cs-name'] = {value:'작성 중인 이름'};
    c.render = () => assert.fail('role changes must preserve the entered form');
    for(const role of ['consultant','auditor','fatwa_liaison','admin']){
      c.App.staffSignupRole(role);
      const label = c.run(`t('role.${role}')`);
      assert.equal(c.S.staffRole, role);
      assert.equal(dom['cs-signup-role'].textContent, label);
      assert.ok(dom['cs-signup-title'].textContent.includes(label));
      assert.ok(dom['cs-signup-submit'].textContent.includes(label));
      assert.doesNotMatch(dom['cs-signup-title'].textContent, /signup\.|\{role\}/);
      const html = c.consSignup();
      assert.ok(html.includes(dom['cs-signup-title'].textContent));
      assert.ok(html.includes(dom['cs-signup-submit'].textContent));
      assert.match(html, /onchange="App.staffSignupRole\(this.value\)"/);
      assert.equal(dom['cs-name'].value, '작성 중인 이름');
    }
  }
});

test('D09 pathway determination waits for consultant in all languages', async () => {
  for(const lang of ['ko','en','id']){
    const {c, notices} = harness(lang);
    c.I18N_DOM = {en:{},id:{}};
    c.I18D_RE_CACHE = {};
    c.load('uiv4-audit-i18n.js');
    assert.equal(c.UIV4_systemText('컨설턴트 경로 확정 대기'), c.run("t('preassess.pathway_wait')"));
    c.RS.cases[0].status = 'pathway_determination';
    c.RS.entPre = {c1:{review:{verdict:'ready',note:'이전 심사 결과'}}};
    c.run(between("VIEWS['ent-pre'] = () => {", 'App.entResubmit = function'));
    const html = c.VIEWS['ent-pre']();
    assert.ok(html.includes(c.run("t('preassess.pathway_wait')")));
    assert.doesNotMatch(html, /오디터 검토 대기|이전 심사 결과/);
    c.run(between('App.entSubmitApp = async function', '/* ===== P6 샤리아'));
    await c.App.entSubmitApp('c1');
    assert.ok(notices.at(-1).includes(c.run("t('preassess.pathway_wait')")));
    c.RS.cases[0].status = 'supplementation_submitted';
    c.RS.entPre.c1 = {};
    assert.match(c.VIEWS['ent-pre'](), /오디터 검토 대기/);
  }
});

test('D10 applicants select real ingredients with unchanged apply access', () => {
  for(const lang of ['ko','en','id']){
    const {c} = harness(lang);
    c.INTAKE_conflicts = () => '';
    c.load('package-check.js');
    const state = {cid:'c1',pending:[{value:'Water',name:'Water',filename:'recipe.pdf'}]};
    const html = c.PKG_pendingTable(state,'material');
    const notice = c.run("t('intake.material_select_notice')");
    assert.ok(html.includes(notice));
    assert.match(notice, /원재료|ingredients|bahan baku/);
    assert.match(notice, /원산지|origins|negara asal/);
    assert.match(notice, /공급사명|supplier names|nama pemasok/);
    assert.doesNotMatch(html, /검토자가 확인합니다|A reviewer will check|Peninjau akan memeriksa/);
    assert.match(html, /onclick="App.pkgMaterialApply\(\)"/);
    assert.doesNotMatch(html.match(/<input type="checkbox"[^>]+>/)[0], /disabled/);
    assert.ok(c.PKG_pendingTable(state,'product').includes(c.run("t('intake.reviewer_notice')")));
  }
});

test('D11 saved training and expiry render escaped in supervisor columns', () => {
  const {c} = harness();
  const script = fs.readFileSync(path.join(root,'js/ent-profile.js'),'utf8');
  c.run(script.slice(script.indexOf('function ENTP_penHtml(){'), script.indexOf('function ENTP_section(){')));
  c.RS.entpPen = {active_count:1,items:[{penyelia_id:'p1',name:'감독자',status:'active',
    training_cert:'SJPH <교육> 이수',cert_expiry:'2027-11-30'}]};
  const html = c.ENTP_penHtml();
  assert.match(html, /<td>SJPH &lt;교육&gt; 이수<\/td>/);
  assert.match(html, /<td>2027-11-30<\/td>/);
  assert.doesNotMatch(html, /<교육>/);
});
