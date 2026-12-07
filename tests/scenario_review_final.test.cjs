const test = require('node:test');
const assert = require('node:assert/strict');
const {harness, between} = require('./fixtures/uiv4_frontend.cjs');

test('C: normalized_result and event_kind drive UI even when legacy result contains pass', () => {
  for(const lang of ['ko','en','id']) {
    const {c} = harness(lang);
    c.I18N_DOM={en:{},id:{}}; c.I18D_RE_CACHE={}; c.load('uiv4-audit-i18n.js');
    c.run(between('function _mockEventLabel(event){', "VIEWS['aud-mock'] = () => {"));
    const evidence = {action:'mock_audit.evidence', event_kind:'evidence', result:'pass', normalized_result:null};
    const rejected = {action:'mock_audit.decision', event_kind:'decision', result:'reject', normalized_result:'fail'};
    const html = c._audMockDetail('c1', {detail:{}, meta:{decisions:[evidence,rejected], latest_decision:rejected}});
    assert.ok(html.includes(c.run("tf('mock.latest_decision',{result:t('mock.failed')})")));
    assert.equal(c._mockEventLabel(evidence), c.run("t('mock.evidence_review')"));
    const noDecision = c._audMockDetail('c1', {detail:{}, meta:{decisions:[evidence],latest_decision:null}});
    assert.ok(!noDecision.includes(c.run("tf('mock.latest_decision',{result:t('mock.passed')})")));
  }
});

test('B: unverified raw AI note is not rendered as report text', () => {
  const {c} = harness();
  c.run(between('function _mockEventLabel(event){', "VIEWS['aud-mock'] = () => {"));
  const html = c._audMockDetail('c1', {detail:{ai_report:{llm_note_raw:'<b>Evidence is sufficient.</b>'}},meta:{decisions:[]}});
  assert.doesNotMatch(html, /Evidence is sufficient/);
});

for(const [caseCurrency, quoteCurrency, expected] of [
  ['USD','KRW','USD'], ['IDR','KRW','IDR'], ['KRW','KRW','KRW'],
  [undefined,'USD','USD'], [undefined,undefined,'KRW'], [' idr ','KRW','IDR'],
]) {
  test(`D: quote preview uses case currency ${caseCurrency} with quote fallback ${quoteCurrency}`, async () => {
    const {c,dom} = harness();
    c.load('billing-adm.js');
    c._money=(value,currency)=>`${Number(value)||0} ${currency||'KRW'}`;
    c.RS.blaBoard={items:[{case_id:'c1',currency:caseCurrency}]};
    dom['bla-quote-result']={innerHTML:''};
    c.apiFetch=async()=>({ok:true,json:async()=>({currency:quoteCurrency,lines:[{label:'심사',qty:1,unit:100,amount:100}],subtotal:100,ppn:10,total:110})});
    await c.App.blaQuoteCalc(0);
    const html=dom['bla-quote-result'].innerHTML;
    assert.equal((html.match(new RegExp('100 '+expected,'g'))||[]).length,3);
    assert.ok(html.includes('10 '+expected));
    assert.ok(html.includes('110 '+expected));
    assert.doesNotMatch(html, / 원/);
  });
}
