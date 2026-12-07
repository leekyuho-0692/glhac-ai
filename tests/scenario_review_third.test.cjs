const test = require('node:test');
const assert = require('node:assert/strict');
const {harness, source} = require('./fixtures/uiv4_frontend.cjs');

for(const lang of ['ko','en','id']) for(const role of ['applicant','auditor']) {
  test(`D02 ${role}/${lang}: suspect badges, escaped values and unchecked defaults`, async () => {
    const {c,dom} = harness(lang);
    c.AUTH.role=role;
    c.I18N_DOM={en:{},id:{}}; c.I18D_RE_CACHE={}; c.load('uiv4-audit-i18n.js');
    c.INTAKE_conflicts=()=>'';
    c.load('package-check.js');
    c.load('aud-docproc.js');
    const suspects=['country','company','category','header','non_name_column'];
    const items=suspects.map((suspect,i)=>({kind:'material_names',document_id:'d1',value:`Candidate <${i}>`,suspect}));
    items.push({kind:'material_names',document_id:'d1',value:'Water'});
    c.apiFetch=async()=>({ok:true,json:async()=>({items})});
    const state={cid:'c1',pending:[],rows:[]};
    c.S.pkgMaterial=state;
    dom['pk-material']={innerHTML:''};
    await c.PKG_pendingLoad(state,'material');
    assert.equal(state.pending.length,items.length);
    assert.ok(state.pending.every(item=>!item.selected));
    const html=c.PKG_pendingTable(state,'material');
    assert.equal((html.match(/class="badge material-suspect"/g)||[]).length,5);
    for(const suspect of suspects) {
      const label=c.run(`t('intake.suspect.${suspect}')`);
      assert.ok(!label.startsWith('intake.suspect.'));
      if(lang!=='ko') assert.doesNotMatch(label, /[가-힣]/);
      assert.ok(html.includes(label));
    }
    assert.doesNotMatch(html, /<Candidate|<0>|type="checkbox"[^>]*\schecked\b/);
    assert.match(html, /&lt;0&gt;/);
    c.RS.auddDocs={c1:{rows:[]}}; c.RS.auddPend={c1:{items}};
    const audit=c.AUDD_aiqPanel('c1');
    assert.equal((audit.match(/class="badge material-suspect"/g)||[]).length,5);
    assert.doesNotMatch(audit, /<0>|type="checkbox"[^>]*\schecked\b/);
    // A refresh keeps explicit selections; a newly suspicious item loses its old default selection.
    state.pending[0].selected=true;
    state.pending[5].selected=true;
    await c.PKG_pendingLoad(state,'material');
    assert.equal(state.pending[0].selected,true);
    assert.equal(state.pending[5].selected,true);
    items[5].suspect='non_name_column';
    await c.PKG_pendingLoad(state,'material');
    assert.equal(state.pending[5].selected,false);
  });
}

test('D02: unknown suspect reasons are escaped, and badges use neutral gray', () => {
  const {c}=harness();
  c.I18N_DOM={en:{},id:{}}; c.I18D_RE_CACHE={}; c.load('uiv4-audit-i18n.js');
  const html=c.UIV4_materialSuspectBadge({suspect:'unknown',suspect_reason:'<img src=x onerror=alert(1)>'});
  assert.match(html,/&lt;img/);
  assert.doesNotMatch(html,/<img/);
  assert.match(source,/\.badge\.material-suspect\{background:#f1f5f9;border-color:#cbd5e1;color:#475569\}/);
  assert.equal(c.UIV4_materialSuspectBadge({value:'Water'}),'');
});
