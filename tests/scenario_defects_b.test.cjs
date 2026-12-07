const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {harness, between, source, root} = require('./fixtures/uiv4_frontend.cjs');
const flush = async () => { for(let n=0;n<8;n++) await new Promise(resolve=>setImmediate(resolve)); };

function setup(lang='ko'){
  const h=harness(lang), {c}=h;
  c.I18N_DOM={en:{},id:{}}; c.I18D_RE_CACHE={};
  c.load('uiv4-audit-i18n.js');
  c._money=(value,currency)=>`${Number(value)||0} ${currency||'KRW'}`;
  c.closeModal=c.App.closeModal=()=>{};
  c.apiErr=async()=> 'error';
  c.loadCons=c.loadAdm=c.loadAdmPay=async()=>{};
  return h;
}

test('D03 legacy modal cancellation, empty rejection guard, and reason payload', async()=>{
  const {c,calls,notices}=setup();
  const legacy=fs.readFileSync(path.join(root,'../index.html'),'utf8');
  c.run(legacy.slice(legacy.indexOf('async function reviewDoc(docId,st){'),legacy.indexOf('async function bulkReclassify')));
  c.T=s=>s; c.EMSG=String; c.applyView=()=>{};
  c.API=async(url,options)=>calls.push({url,...JSON.parse(options.body)});
  c.dialog=async()=>null;
  await c.reviewDoc('d1','rejected');
  c.dialog=async()=>({reason:' \n '});
  await c.reviewDoc('d1','rejected');
  assert.equal(calls.length,0);
  assert.match(notices.at(-1),/사유/);
  c.dialog=async(title,fields)=>{
    assert.equal(fields[0].key,'reason');
    assert.equal(fields[0].required,true);
    return {reason:'  공정도 보완  '};
  };
  await c.reviewDoc('d1','rejected');
  assert.deepEqual(calls[0],{url:'/documents/d1/review',review_status:'rejected',reason:'공정도 보완'});
  c.dialog=async()=>({reason:' 재제출 요청 '});
  await c.reviewDoc('d1','rework');
  assert.equal(calls[1].reason,'재제출 요청');
  c.dialog=async()=>assert.fail('approvals do not ask for a reason');
  await c.reviewDoc('d1','approved');
  assert.equal(calls[2].review_status,'approved');
});

test('D04 invoices, payments, document totals, and labels use each row currency', async()=>{
  for(const lang of ['ko','en','id']){
    const {c}=setup(lang); c.load('invoice.js'); c.load('pay-docs.js'); c.load('billing-ent.js');
    const invoices=[{invoice_id:'i1',total:100,amount:90,ppn:10,currency:'KRW',status:'waiting_payment'},
      {invoice_id:'i2',total:200,amount:180,ppn:20,currency:'USD',status:'waiting_payment'}];
    c.RS.ivPay.c1={invoices,payments:[{amount:300,currency:'IDR',method:'manual',status:'pending'}]};
    const panel=c.IV_payPanel('c1','ent');
    assert.match(panel,/100 KRW/); assert.match(panel,/200 USD/); assert.match(panel,/300 IDR/);
    assert.match(panel,/'ent','USD'/);
    const docs=c.PAYD_invTable(invoices,true);
    assert.match(docs,/100 KRW/); assert.match(docs,/180 USD/); assert.match(docs,/20 USD/);
    assert.match(c.BLE_payPanel('c1',{invoices}),/200 USD/);
    let modal=''; c.openModal=(title,body)=>{modal=body;};
    c.App.ivPay('i2',200,'c1','ent','USD');
    assert.ok(modal.includes(c.run("tf('billing.payment_amount',{currency:'USD'})")));
    assert.doesNotMatch(modal,/IDR|billing\.payment_amount|\{currency\}/);
    assert.equal(c.IV_totals({by_currency:[{currency:'KRW',paid:100},{currency:'IDR',paid:200}]},'paid'),'100 KRW / 200 IDR');
  }
});

test('D04 issue modal and recalculation use contract currency; lookup errors stop issue', async()=>{
  const {c,dom,notices}=setup(); c.load('invoice.js');
  for(const key of ['iv-rows','iv-dpp','iv-ppn','iv-tot','iv-amt0']) dom[key]={innerHTML:'',textContent:''};
  let modal=''; c.openModal=(title,body)=>{modal=body;};
  c.apiFetch=async(url)=>({ok:true,json:async()=>url==='/billing/defaults'
    ? {rates:[{service_type:'pre_audit',amount:100}]} : {currency:'USD'}});
  await c.App.ivNew('c1');
  assert.match(modal,/100 USD/); assert.match(modal,/단가 \(USD\)/);
  assert.match(dom['iv-rows'].innerHTML,/100 USD/);
  assert.match(dom['iv-tot'].textContent,/USD$/);
  c.App.ivEdit(0,'unit_price',250);
  assert.equal(dom['iv-amt0'].textContent,'250 USD');
  modal=''; c.apiFetch=async()=>({ok:false,status:500});
  await c.App.ivNew('c2');
  assert.equal(modal,''); assert.equal(notices.at(-1),'error');
});

test('D05 non-decision history and latest actual verdict are translated and escaped',()=>{
  for(const lang of ['ko','en','id']){
    const {c}=setup(lang);
    c.run(between('function _mockEventLabel(event){',"VIEWS['aud-mock'] = () => {"));
    const events=[{action:'mock_audit.ai_report',event_kind:'ai_report',result:null,normalized_result:null},
      {action:'mock_audit.request',event_kind:'request',result:null,normalized_result:null},
      {action:'mock_audit.evidence',event_kind:'evidence',result:'pass',normalized_result:null},
      {action:'<unsafe>',event_kind:'<unsafe>',result:null,normalized_result:null}];
    let html=c._audMockDetail('c1',{detail:{},meta:{decisions:events}});
    assert.ok(html.includes(c.run("t('mock.requested')")));
    assert.ok(html.includes(c.run("t('mock.report_created')")));
    assert.ok(html.includes('&lt;unsafe&gt;'));
    assert.ok(!html.includes(c.run("tf('mock.latest_decision',{result:t('mock.failed')})")));
    const history=html.slice(html.indexOf(c.run("t('mock.history')")));
    assert.ok(!history.includes(c.run("t('mock.failed')")));
    for(const result of ['pass','fail','reject']){
      const decision={action:'mock_audit.decision',event_kind:'decision',result,
        normalized_result:result==='reject'?'fail':result,reason:'<check>'};
      html=c._audMockDetail('c1',{detail:{},meta:{decisions:[...events,decision]}});
      const label=c.run(`tf('mock.latest_decision',{result:t('mock.${result==='pass'?'passed':'failed'}')})`);
      assert.ok(html.includes(label)); assert.match(html,/&lt;check&gt;/);
    }
  }
});

test('D06 auditor panel starts one consent request and renders consent or errors',async()=>{
  for(const lang of ['ko','en','id']) for(const outcome of ['consented','403','500','network']){
    const {c,calls}=setup(lang);
    c.VIEWS['aud-mock']=()=>{c.S.selMock='c1';return '';};
    c.load('prep.js');
    c.RS.pr.c1={items:[],done:1,applicable:13};
    let resolve;
    const gate=new Promise(r=>{resolve=r;});
    c.apiFetch=async(url)=>{
      calls.push(url); await gate;
      if(outcome==='network') throw new Error('offline');
      return {ok:outcome==='consented',status:Number(outcome)||200,
        json:async()=>({consented:true,consented_at:'2026-12-06'})};
    };
    assert.ok(c.VIEWS['aud-mock']().includes(c.run("t('members.loading')")));
    c.VIEWS['aud-mock']();
    assert.deepEqual(calls,['/cases/c1/education-docs']);
    resolve(); await flush();
    const html=c.VIEWS['aud-mock']();
    assert.ok(!html.includes(c.run("t('members.loading')")));
    const key=outcome==='consented'?'prep.education_consented':outcome==='403'?'prep.education_forbidden':'prep.education_error';
    assert.ok(html.includes(c.run(`t('${key}')`)),html);
    assert.equal(calls.length,1,'errors must not start an endless fetch loop');
  }
});

function billingHarness(){
  const h=setup(),{c,dom,calls}=h;
  c.run(between('async function loadEntCt(cid){','const _money ='));
  c.run(between('App.entDoSign = async function','/* ===== P4 슬라이스4'));
  c.load('cons-contract-actions.js'); c.load('pay-docs.js'); c.load('invoice.js');
  c.load('billing-adm.js'); c.load('billing-ent.js');
  for(const key of ['ble-signer','ble-note','bla-signer','ec-name']) dom[key]={value:'Tester'};
  const old={old:true};
  for(const key of ['ivPay','entCt','bleCt','cca']) c.RS[key]={c1:old,c2:old};
  c.RS.payd_inv_c1=[old]; c.RS.payd_inv_c2=[old];
  c.RS.entaInv=[old]; c.RS.admPay=[old];
  c.RS.blaBoard={items:[{old:true,case_id:'c1',contract_id:'ct1'}]};
  c.S.paydInvoices=[old];
  c.apiFetch=async(url,options)=>{
    calls.push({url,method:options?.method||'GET'});
    return {ok:true,json:async()=>url.endsWith('/contract')?{exists:true,signed_a:true,signed_b:true,status:'confirmed',currency:'KRW'}:
      url.endsWith('/invoices')?[{invoice_id:'i1',status:'paid',total:100,currency:'KRW'}]:[]};
  };
  let renders=0; c.render=()=>{renders++;};
  return {...h,old,renders:()=>renders};
}

test('D14 successful signing and payment writes invalidate all sibling panels and rerender',async()=>{
  const actions=[c=>c.App.bleSignASubmit('c1','ct1'),c=>c.App.blePaidNoticeSubmit('c1','i1'),
    c=>c.App.blaSignBDo(0),c=>c.App.blaConfirmPaid(0,'i1'),c=>c.App.ccaConfirm('c1'),
    c=>c.App.ivConfirm('i1','c1'),c=>c.App.entDoSign('c1','ct1')];
  for(const action of actions){
    const {c,old,renders}=billingHarness();
    await action(c);
    for(const key of ['ivPay','entCt','bleCt','cca']){
      assert.notEqual(c.RS[key]?.c1,old,key);
      assert.equal(c.RS[key].c2,old,'unrelated case cache must survive');
    }
    assert.equal(c.RS.payd_inv_c1,undefined);
    assert.equal(c.RS.payd_inv_c2[0],old);
    assert.equal(c.RS.admPay,null); assert.equal(c.RS.entaInv,null);
    assert.equal(c.S.paydInvoices,null); assert.equal(c.RS.blaBoard,undefined);
    assert.ok(renders()>0);
  }
});

test('D14 sibling panels reload changed contract and invoices without a page refresh',async()=>{
  const {c,calls}=billingHarness();
  await c.App.bleSignASubmit('c1','ct1');
  c.IV_payPanel('c1','ent'); c.PAYD_invoicePanel('c1'); c.CCA_panel('c1',false);
  await c.loadEntCt('c1'); await flush();
  assert.equal(c.RS.bleCt.c1.contract.signed_a,true);
  assert.equal(c.RS.entCt.c1.contract.signed_a,true);
  assert.equal(c.RS.cca.c1.signed_a,true);
  assert.equal(c.RS.ivPay.c1.invoices[0].status,'paid');
  assert.equal(c.RS.payd_inv_c1[0].status,'paid');
  assert.ok(calls.some(x=>x.url==='/cases/c1/payments'));
  assert.ok(!c.IV_payPanel('c1','ent').includes("App.ivPay("));
  assert.ok(c.PAYD_invoicePanel('c1').includes('paid'));
});

test('D14 failed writes preserve cached data',async()=>{
  const {c,old,renders}=billingHarness();
  c.apiFetch=async()=>({ok:false,status:409,json:async()=>({detail:{code:'INVALID_STATE'}})});
  await c.App.bleSignASubmit('c1','ct1');
  await c.App.blaConfirmPaid(0,'i1');
  await c.App.ccaConfirm('c1');
  for(const key of ['ivPay','entCt','bleCt','cca']) assert.equal(c.RS[key].c1,old);
  assert.equal(renders(),0);
});

test('Review #7 adm-contract reloads invalidated invoices once and displays fresh rows',async()=>{
  const {c,calls}=setup();
  c.run(between('async function loadAdmPay(){',"VIEWS['adm-docs'] ="));
  c.load('invoice.js');
  c.RS.admPay=[{invoice_no:'OLD'}];
  let release;
  const gate=new Promise(resolve=>{release=resolve;});
  c.apiFetch=async url=>{
    calls.push(url); await gate;
    return {ok:true,json:async()=>({items:[{invoice_no:'FRESH',company:'New',total:110,currency:'USD',status:'paid'}]})};
  };
  c.IV_drop('c1');
  assert.match(c.VIEWS['adm-contract'](),/불러오는 중/);
  c.VIEWS['adm-contract']();
  assert.deepEqual(calls,['/admin/payments']);
  release(); await flush();
  const html=c.VIEWS['adm-contract']();
  assert.match(html,/FRESH/); assert.doesNotMatch(html,/OLD|해당 청구가 없습니다/);
  assert.equal(c.RS._admPayLoading,false);
});

test('Review #7 settlement and payment report caches are invalidated and reload',async()=>{
  const {c,calls}=setup();
  c.OPS_TABS=[];
  c.load('invoice.js'); c.load('ops-tenant.js'); c.load('ops-refund.js');
  const old={old:true};
  c.RS.opstSettle=old; c.RS.opsd={report:old,refunds:old};
  c.RS['opso.overview']={org1:old}; c.RS.payd_cm=old;
  c.RS.unrelated=old;
  c.IV_drop('c1');
  assert.ok(!c.RS.opstSettle);
  assert.ok(!c.RS.opsd.report);
  assert.ok(!c.RS['opso.overview']?.org1);
  assert.ok(!c.RS.payd_cm);
  assert.equal(c.RS.unrelated,old);
  c.apiFetch=async url=>{calls.push(url);return {ok:true,json:async()=>({by_currency:[{currency:'USD',paid:110}],rows:[]})};};
  c.OPST_settleView(); c.OPS_TABS.find(tab=>tab.key==='refund').render();
  await flush();
  assert.ok(calls.includes('/admin/settlement'));
  assert.ok(calls.includes('/admin/payments/report?group=month'));
});

test('Review #9-1 money validates currency in helpers and unescaped billing HTML',()=>{
  const {c}=setup();
  c.run(between('const _money =','const INV_ST ='));
  c.load('billing-ent.js');
  for(const currency of ['<img src=x onerror=alert(1)>','USD<script>','US','USDD','123','',null,undefined]){
    c.badCurrency=currency;
    assert.equal(c.run('_money(110,badCurrency)'),'110 KRW');
    const html=c.BLE_payPanel('c1',{invoices:[{invoice_id:'i1',total:110,currency,status:'paid'}]});
    assert.doesNotMatch(html,/<img|<script|onerror/);
    assert.match(html,/110 KRW/);
  }
  for(const currency of ['KRW','USD','IDR',' usd ']){
    c.validCurrency=currency;
    assert.equal(c.run('_money(110,validCurrency)'),`110 ${currency.trim().toUpperCase()}`);
  }
  assert.equal(c.run('_money(null,"USD")'),'-');
});

test('Review #9-2 staff role tolerates missing DOM nodes without losing form input',()=>{
  const {c,dom}=setup();
  c.run(between('function consSignup(){','/* =========================================================\n   APP SHELL'));
  const users=fs.readFileSync(path.join(root,'js/users.js'),'utf8');
  c.run(users.slice(0,users.indexOf('// ── 가입 승인: 역할 지정')));
  dom['cs-name']={value:'Draft name'};
  for(const present of [[],['cs-signup-title'],['cs-signup-role','cs-signup-submit']]){
    for(const id of ['cs-signup-role','cs-signup-title','cs-signup-submit']) delete dom[id];
    for(const id of present) dom[id]={textContent:''};
    assert.doesNotThrow(()=>c.App.staffSignupRole('auditor'));
    assert.equal(c.S.staffRole,'auditor');
    for(const id of present) assert.ok(dom[id].textContent.includes(c.run("t('role.auditor')")));
    assert.equal(dom['cs-name'].value,'Draft name');
  }
});
