const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {harness, between, source, root} = require('./fixtures/uiv4_frontend.cjs');

function setup(role='aud', lang='ko'){
  const h=harness(lang), {c}=h;
  c.S.role=role; c.AUTH.role=role==='adm'?'admin':role==='aud'?'auditor':'applicant';
  c.S.view=role+'-pre';
  c.RS.pre={}; c.RS.entPre={}; c.SHELL_EXT={sideFoot:[]};
  c.closeModal=()=>{}; c.apiErr=async()=> 'error';
  c._docReviewNote=()=>'';
  c.INTAKE_button=()=>'<button onclick="App.intakeWrite()">접수 수정</button>';
  c.run(between('const NAV = {', 'const NAV_GROUP ='));
  c.run(between('const AUDQ = {', 'const SHELL_EXT ='));
  c.run(between('const materialTierBadge =', 'function _audMatDetail'));
  c.run(between('async function loadPre(cid){', '/* ===== P3 후속: aud-aiq'));
  c.run(between('async function loadEntPre(cid){', '/* ===== P4 슬라이스3:'));
  c.run(between('function navCount(v){', 'if(RS.admQna===undefined)'));
  for(const name of ['rbac.js','aud-docproc.js','problem-documents.js','i18n-dom.js',
                     'package-check.js','formal-app.js','case-insight.js']) c.load(name);
  return h;
}

function extensionData(c, cid){
  c.RS.pkg=c.RS.pkg||{};
  c.RS.pkg[cid]={complete:false,items:{company:{missing:['nib']}},gaps:['company'],
    unreadable:[{document_id:'d1',filename:'서류.txt',confidence:0.1}],unprocessed:[{document_id:'d1'}]};
  c.RS.auddDocs=c.RS.auddDocs||{};
  c.RS.auddDocs[cid]={rows:[{document_id:'d1',filename:'서류.txt',review_status:'pending'}]};
  c.RS.problemDocs[cid+':'+c.S.lang]={count:1,documents:[{filename:'서류.txt',reasons:[{explanation:'원문 확인 필요'}]}]};
  c.RS.cin['rd:'+cid]={readiness:30,counts:{}};
  c.RS.cin['cc:'+cid]={};
}

function dossier(){
  return {dossier:{company:{name:'시험 기업'},materials:[
    {name:'정제수',evidence_tier:'none',required_evidence:[]},
    {name:'레몬추출물',evidence_tier:'source_documents',required_evidence:['원료 출처 선언서']},
    {name:'젤라틴',evidence_tier:'certificate',required_evidence:['할랄 인증서']}
  ],review:{verdict:'ready',note:'검토 완료'}}};
}

test('v4 inline scripts and all touched extensions parse',()=>{
  for(const [,script] of source.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)){
    if(script.trim()) new vm.Script(script);
  }
  for(const name of ['formal-app.js','stage-list.js','package-check.js','aud-docproc.js',
                     'problem-documents.js','case-insight.js','i18n-dom.js','rbac.js'])
    new vm.Script(fs.readFileSync(path.join(root,'js',name),'utf8'));
});

test('administrator menu follows the stage list after modules load and preserves saved choices',()=>{
  const {c}=setup('adm');
  c.load('report.js'); c.load('stage-list.js'); c.load('nav-config.js');
  const menu=c.run('NAV.adm');
  assert.equal(menu[menu.indexOf('adm-stage')+1],'adm-pre');
  assert.equal(menu.filter(id=>id==='adm-pre').length,1);
  const cfg={role:{hidden:[],order:[]},user:{hidden:['adm-docs'],order:['adm-cert','adm-stage']}};
  const before=JSON.stringify(cfg);
  const effective=c.run('NVC_effective')('adm',cfg);
  assert.deepEqual(Array.from(effective.slice(0,2)),['adm-cert','adm-stage']);
  assert.ok(effective.includes('adm-pre')); assert.ok(!effective.includes('adm-docs'));
  assert.equal(JSON.stringify(cfg),before);
  cfg.user.hidden.push('adm-pre');
  assert.ok(!c.run('NVC_effective')('adm',cfg).includes('adm-pre'));
  for(const [lang,label] of [['ko','AI 사전심사 현황'],['en','AI Pre-assessment Status'],['id','Status Pra-audit AI']]){
    c.S.lang=lang; assert.equal(c.run("t('nav.adm-pre')"),label);
  }
});

test('sys_menu route goes to the same read-only v4 screen',async()=>{
  const {c}=setup('adm');
  const legacy=fs.readFileSync(path.join(root,'../index.html'),'utf8');
  c.SCREEN={}; let target;
  c.window.location={assign:url=>{target=url;}};
  c.run(legacy.slice(legacy.indexOf("SCREEN['adm-pre']="),legacy.indexOf('SCREEN.preassess=async')));
  await c.SCREEN['adm-pre'](); assert.equal(target,'/ui/v4/?view=adm-pre');
  c.location=new URL('http://localhost'+target);
  c.ROLES={admin:{code:'adm',home:'adm-home'}};
  c.loadAdm=async()=>{};
  c.run(between('async function enterRole(ui){','/* 새로고침 —'));
  await c.enterRole('adm'); assert.equal(c.S.view,'adm-pre');
});

test('administrator sees results and all evaluated stages without any write action, including extension panel',()=>{
  const {c}=setup('adm');
  c.RS.cases=[{case_id:'c1',company_name:'보완 업체',step8:1,owner:'client',status:'supplementation_required'},
    {case_id:'c2',company_name:'계약 업체',step8:2,owner:'ops',status:'contract_signed'}];
  c.RS.pre.c1=dossier(); c.RS.pre.c2=dossier();
  c.RS.faElig.c1={preassess_ready:true,ai2_probability:99};
  c.RS.faElig.c2={verdict:'eligible',reason:'원문 검토 완료',ai2_probability:99};
  for(const cid of ['c1','c2']){
    extensionData(c,cid);
    c.S.selPre=cid;
    const html=c.VIEWS['adm-pre']();
    assert.match(html,/읽기 전용/); assert.match(html,/레몬추출물/); assert.match(html,/계약 업체/);
    assert.doesNotMatch(html,/App\.(?:preReview|preDocReq|faRunAi2|faVerdict|intakeWrite|auddReview|auddReviewReason|auddRepro|auddRecl|pkgEdit|pkgDocOk|pkgRequest|pkgReproc|problemDocsNotify)\(/);
    assert.match(html,/인증 가능성 99%/);
    if(cid==='c2') assert.match(html,/원문 검토 완료/);
  }
  assert.match(c.navCount('adm-pre'),/>2</);
});

for(const [uiRole,authRole] of [['adm','admin'],['aud','admin'],['adm','auditor']]){
  test(`direct aud-pre stays read-only for ${uiRole}/${authRole} after all extensions`,()=>{
    const {c}=setup(uiRole);
    c.AUTH.role=authRole; c.S.view='aud-pre'; c.S.selPre='c1';
    c.RS.cases=[{case_id:'c1',company_name:'시험 기업',status:'supplementation_required',step8:1}];
    c.RS.pre.c1=dossier(); c.RS.faElig.c1={preassess_ready:true,ai2_probability:99};
    extensionData(c,'c1');
    const html=c.VIEWS['aud-pre']();
    assert.match(html,/레몬추출물/);
    assert.match(html,/App\.docDownload\(/);
    assert.match(html,/App\.pkgRefresh\(/);
    assert.doesNotMatch(html,/App\.(?:preReview|preDocReq|faRunAi2|faVerdict|intakeWrite|auddReview|auddReviewReason|auddRepro|auddRecl|pkgEdit|pkgDocOk|pkgRequest|pkgReproc|problemDocsNotify)\(/);
  });
}

test('admin package actions remain available outside the pre-assessment read-only view',()=>{
  const {c}=setup('adm'); extensionData(c,'c1');
  const html=c.PKG_panel('c1');
  for(const action of ['pkgEdit','pkgDocOk','pkgRequest','pkgReproc'])
    assert.ok(html.includes('App.'+action+'('), action);
});

test('auditor retains decision controls while supplementation_required appears in list and badge',()=>{
  const {c}=setup();
  c.RS.cases=[{case_id:'c1',company_name:'보완 업체',step8:1,owner:'client',status:'supplementation_required'}];
  c.RS.pre.c1=dossier(); c.RS.faElig.c1={preassess_ready:true,ai2_probability:90};
  extensionData(c,'c1');
  const html=c.VIEWS['aud-pre']();
  assert.match(html,/보완 업체/); assert.match(html,/보완 필요/); assert.match(html,/supplementation_required/);
  assert.match(html,/App.preReview/); assert.match(html,/App.preDocReq/);
  assert.match(html,/App.faRunAi2/); assert.match(html,/App.faVerdict/);
  assert.match(html,/App.auddReview/); assert.match(html,/App.pkgRequest/);
  assert.match(html,/App.problemDocsNotify/);
  assert.match(c.navCount('aud-pre'),/>1</);
});

test('N01 dossier uses the identical material badges in every language and shows source requirements',async()=>{
  for(const lang of ['ko','en','id']){
    const {c,calls}=setup('aud',lang);
    c.RS.faElig.c1={};
    const d=dossier(), html=c._audPreDetail('c1',d);
    for(const row of d.dossier.materials) assert.ok(html.includes(c.run('materialTierBadge')(row)));
    assert.match(html,/원료 출처 선언서/); assert.match(html,/할랄 인증서/);
    c.apiFetch=async url=>{calls.push(url);return {ok:true,json:async()=>url.includes('/dossier')?d.dossier:{}}};
    await c.loadPre('c1');
    assert.ok(calls.includes('/cases/c1/preassess/dossier?lang='+lang));
  }
});

test('N02 applicant_15_b_supplement_deadend shows reasons and request sheet without a prior review or request',async()=>{
  const {c,calls,dom}=setup('ent');
  c.RS.cases=[{case_id:'c1',status:'supplementation_required'}];
  const initial={review:null,doc_request:null,doc_request_history:[],resubmit:null};
  const sheet={groups:[{code:'halal_cert',label:'공급사 할랄 인증서',reason_text:'제출되지 않았습니다.',
    materials:[{name:'젤라틴 <확인>'}],accepted_doc_types:[{doc_type:'halal_certificate',label:'할랄 인증서'}]}]};
  c.apiFetch=async(url,options={})=>{
    calls.push({url,options});
    if(options.method==='POST'){
      assert.equal(url,'/cases/c1/preassess/resubmit');
      return {ok:true,json:async()=>({ok:true,round:null})};
    }
    return {ok:true,json:async()=>url.includes('/document-requests')?sheet:initial};
  };
  c.loadEnt=async()=>{calls.push({url:'loadEnt'});c.RS.cases[0].status='supplementation_submitted';};
  await c.loadEntPre('c1');
  const html=c.VIEWS['ent-pre']();
  assert.match(html,/보완 필요/); assert.doesNotMatch(html,/오디터 검토 대기 중/);
  assert.match(html,/돼지·알코올 원료/); assert.match(html,/공급사 할랄 인증서/);
  assert.match(html,/젤라틴 &lt;확인&gt;/); assert.match(html,/제출되지 않았습니다/);
  assert.match(html,/App.entResubmit\('c1'\)/); assert.match(html,/App.go\('ent-docs'\)/);
  assert.ok(calls.some(x=>x.url==='/cases/c1/document-requests?lang=ko&all_materials=true'));
  dom['er-note']={value:' 인증서 업로드 완료 '};
  await c.App.entDoResubmit('c1');
  const submitted=calls.find(x=>x.options.method==='POST');
  assert.deepEqual(JSON.parse(submitted.options.body),{note:'인증서 업로드 완료'});
  assert.doesNotMatch(c.VIEWS['ent-pre'](),/App.entResubmit/);
  assert.equal(calls.filter(x=>x.url.includes('/document-requests')).length,1);
});

test('N02 review reason and requested document notes survive rendering; request errors retain resubmit path',async()=>{
  const {c}=setup('ent');
  c.RS.cases=[{case_id:'c1',status:'supplementation_required'}];
  c.RS.entPre.c1={review:{verdict:'supplement',note:'원산지 <확인>'},
    doc_request:{round:1,message:'다시 제출',items:[{doc_type:'공급사 선언서',note:'원산지를 명시'}]},requirements:{error:true}};
  const html=c.VIEWS['ent-pre']();
  assert.match(html,/원산지 &lt;확인&gt;/); assert.match(html,/공급사 선언서/);
  assert.match(html,/원산지를 명시/);
  assert.match(html,/요청 서류를 불러오지 못했습니다/); assert.match(html,/App.entResubmit/);
  c.canCall=()=>false;
  assert.doesNotMatch(c.VIEWS['ent-pre'](),/App.entResubmit/);
});

test('N02 entering supplementation after an earlier wait screen loads the current requirements',async()=>{
  const {c,calls}=setup('ent');
  c.RS.cases=[{case_id:'c1',status:'supplementation_required'}];
  c.RS.entPre.c1={review:null,doc_request:null};
  c.apiFetch=async url=>{calls.push(url); return {ok:true,json:async()=>url.includes('/document-requests')?{groups:[]}:{review:null}};};
  assert.match(c.VIEWS['ent-pre'](),/불러오는 중/);
  for(let n=0;n<8;n++) await new Promise(resolve=>setImmediate(resolve));
  assert.ok(calls.some(url=>url.includes('/document-requests')));
  assert.match(c.VIEWS['ent-pre'](),/App.entResubmit/);
});

test('only admin can see or directly open adm-pre after every extension loads',()=>{
  const {c}=setup('adm');
  assert.equal(c.canView('adm-pre'),true);
  for(const role of ['operator','auditor','consultant','applicant']){
    c.AUTH.role=role;
    assert.equal(c.canView('adm-pre'),false);
    c.rbacNav();
    assert.ok(!c.run('NAV.adm').includes('adm-pre'));
    for(const [lang,label] of [['ko','이 화면을 볼 권한이 없습니다.'],
                              ['en','You do not have permission to view this screen.'],
                              ['id','Anda tidak memiliki izin untuk melihat layar ini.']]){
      c.S.lang=lang;
      assert.ok(c.VIEWS['adm-pre']().includes(label));
    }
    assert.equal(c.S.selPre,undefined);
  }
  c.AUTH.role='admin'; c.rbacNav();
  assert.ok(c.run('NAV.adm').includes('adm-pre'));
});

for(const role of ['aud','ent']) for(const finalLang of ['en','ko']){
  test(`${role} language cache ignores an older response, including return to ${finalLang}`,async()=>{
    const {c}=setup(role), pending=[];
    c.RS.cases=[{case_id:'c1',status:'supplementation_required',step8:1}];
    c.apiFetch=async url=>{
      if(url.includes('?lang=')) return new Promise(resolve=>pending.push({url,resolve}));
      return {ok:true,json:async()=>({review:null})};
    };
    const loader=role==='aud'?c.loadPre:c.loadEntPre, cache=role==='aud'?'pre':'entPre';
    const old=loader('c1');
    for(let n=0;n<5;n++) await new Promise(resolve=>setImmediate(resolve));
    const oldCache=c.RS[cache];
    c.RS._preLoading={cid:'c1',lang:'ko'}; c.RS._entPreLoading={cid:'c1',lang:'ko'};
    c.App.setLang('en'); if(finalLang==='ko') c.App.setLang('ko');
    assert.notEqual(c.RS[cache],oldCache);
    assert.equal(c.RS._preLoading,null); assert.equal(c.RS._entPreLoading,null);
    const current=loader('c1');
    for(let n=0;n<5;n++) await new Promise(resolve=>setImmediate(resolve));
    assert.equal(pending.length,2);
    assert.ok(pending[0].url.includes('lang=ko'));
    assert.ok(pending[1].url.includes('lang='+finalLang));
    const data=label=>role==='aud'?{materials:[{required_evidence:[label]}]}:{groups:[{label}]};
    pending[1].resolve({ok:true,json:async()=>data('current '+finalLang)}); await current;
    pending[0].resolve({ok:true,json:async()=>data('stale ko')}); await old;
    assert.match(JSON.stringify(c.RS[cache].c1),new RegExp('current '+finalLang));
    assert.doesNotMatch(JSON.stringify(c.RS[cache].c1),/stale/);
  });
}

for(const role of ['aud','ent']){
  test(`${role} old language completion cannot clear a newer loading flag`,async()=>{
    const {c}=setup(role), pending=[];
    c.RS.cases=[{case_id:'c1',company_name:'시험',status:'supplementation_required',step8:1}];
    extensionData(c,'c1'); c.RS.faElig.c1={};
    c.apiFetch=async url=>url.includes('?lang=')
      ? new Promise(resolve=>pending.push(resolve)) : {ok:true,json:async()=>({review:null})};
    const flag=role==='aud'?'_preLoading':'_entPreLoading';
    c.VIEWS[role+'-pre']();
    for(let n=0;n<5;n++) await new Promise(resolve=>setImmediate(resolve));
    c.App.setLang('en'); extensionData(c,'c1');
    c.VIEWS[role+'-pre']();
    for(let n=0;n<5;n++) await new Promise(resolve=>setImmediate(resolve));
    const newer=c.RS[flag];
    pending[0]({ok:true,json:async()=>({})});
    for(let n=0;n<5;n++) await new Promise(resolve=>setImmediate(resolve));
    assert.equal(c.RS[flag],newer);
    pending[1]({ok:true,json:async()=>({})});
    for(let n=0;n<5;n++) await new Promise(resolve=>setImmediate(resolve));
    assert.equal(c.RS[flag],null);
  });
}

test('resubmission refreshes status first and removes unresolved requirement groups with auditor items',async()=>{
  const {c,calls,dom}=setup('ent');
  c.RS.cases=[{case_id:'c1',status:'supplementation_required'}];
  const request={doc_request:{round:1,items:[{doc_type:'서류',note:'검토 요청'}]}};
  c.RS.entPre.c1={...request,requirements:{groups:[{label:'남아 있으면 안 되는 요구사항'}]}};
  c.apiFetch=async(url,options={})=>{
    calls.push(url);
    if(options.method!=='POST') assert.equal(c.RS.cases[0].status,'supplementation_submitted');
    return {ok:true,json:async()=>request};
  };
  c.loadEnt=async()=>{calls.push('loadEnt');c.RS.cases[0].status='supplementation_submitted';};
  dom['er-note']={value:'완료'};
  await c.App.entDoResubmit('c1');
  assert.deepEqual(calls,['/cases/c1/preassess/resubmit','loadEnt','/cases/c1/preassess/review']);
  // Even an older cached requirements response cannot reintroduce active groups.
  c.RS.entPre.c1.requirements={groups:[{label:'남아 있으면 안 되는 요구사항'}]};
  const html=c.VIEWS['ent-pre']();
  assert.doesNotMatch(html,/남아 있으면 안 되는 요구사항|>2건<|App.entResubmit/);
  assert.match(html,/>1건</);
});
