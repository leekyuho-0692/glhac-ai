(function(root) {
  'use strict';
  const sections = ['documents', 'materials', 'process'];
  const states = ['draft_pending', 'in_review', 'supplement', 'ready', 'reject', 'closed'];
  function escape(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[ch]);
  }
  function statusView(status, role, detail = {}) {
    const key = states.includes(status) ? status : 'in_review';
    const applicant = role === 'applicant';
    const final = ['ready', 'supplement', 'reject'].includes(key);
    const needsIntake = detail.intake_check?.ok === false || (detail.supplement_items || []).some(i => i.active);
    return {key, final, showDraft: role === 'auditor' || role === 'admin',
      waiting: applicant && key === 'in_review' && !detail.draft_outdated && !needsIntake,
      canUpload: applicant && (['draft_pending', 'supplement'].includes(key) ||
        key === 'in_review' && (detail.draft_outdated === true || needsIntake)),
      submitKey: key === 'supplement' || detail.draft_outdated || needsIntake ? 'resubmit' : 'submit', canDownload: final};
  }
  function analysisPending(docs) {
    return docs.some(d => d.analysis_pending === true || d.autoparse_queued === true ||
      (Object.hasOwn(d, 'confidence') && d.confidence == null &&
        !['_ocr_error', '_llm_error', '_parse_error', '_empty'].some(key => (d.fields || {})[key])));
  }
  function requestItems(value) {
    if (value.some(row => row.doc_type === 'other' && !String(row.custom || '').trim())) {
      const error = new Error('CUSTOM_REQUIRED'); error.code = 'CUSTOM_REQUIRED'; throw error;
    }
    return value.slice(0, 50).map(row => ({
      doc_type: row.doc_type.slice(0, 100),
      ...(row.doc_type === 'other' ? {custom: row.custom.trim().slice(0, 100)} : {}),
      note: row.note.trim().slice(0, 1000)}));
  }
  function docLabel(value, labels, other) {
    if (value === 'other') return other;
    return labels[value] || (/^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/.test(value) ? other : value);
  }
  function requestTypes(types) { return [...new Set((types || []).filter(key => key !== 'other')), 'other']; }
  function sectionsOK(value) { return sections.every(key => value[key]?.ok === true); }
  function activeCase(c) { return c.active ?? !['ready', 'reject', 'closed'].includes(c.status); }
  function caseRows(cases, search = '', status = '', sort = 'updated') {
    const term = search.trim().toLocaleLowerCase();
    const number = term.replace(/[^0-9]/g, '');
    return cases.filter(c => (!status || c.status === status) && (!term ||
      [c.company_name, c.nib, c.case_id, ...(c.applicant_accounts || [])].some(v => String(v || '').toLocaleLowerCase().includes(term)) ||
      (number && /^[0-9\s-]+$/.test(term) && String(c.nib || '').replace(/[^0-9]/g, '').includes(number))))
      .slice().sort((a, b) => sort === 'company' ? String(a.company_name || '').localeCompare(String(b.company_name || '')) :
        sort === 'priority' ? (b.priority_count || 0) - (a.priority_count || 0) || String(b.updated_at || b.created_at).localeCompare(String(a.updated_at || a.created_at)) :
        String(b.updated_at || b.created_at).localeCompare(String(a.updated_at || a.created_at)));
  }
  function supplementTypes(c) {
    return new Map((c.supplement_items || []).filter(i => i.active && i.status !== 'confirmed')
      .map(i => [i.doc_type, (c.supplement_items || []).filter(row => row.doc_type === i.doc_type && row.active && row.status !== 'confirmed')
        .reduce((n, row) => n + (row.issue_count || 1), 0)]));
  }
  function formatDate(value, timeZone) {
    if (!value) return '';
    const raw = /(?:Z|[+-]\d{2}:?\d{2})$/.test(value) ? value : value + 'Z';
    const date = new Date(raw);
    if (Number.isNaN(date.getTime())) return '';
    const options = {
      year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
      hourCycle: 'h23', timeZoneName: 'longOffset'
    };
    let formatter;
    try { formatter = new Intl.DateTimeFormat('en-GB', {...options, timeZone: timeZone?.trim() || 'Asia/Seoul'}); }
    catch (_) { formatter = new Intl.DateTimeFormat('en-GB', {...options, timeZone: 'Asia/Seoul'}); }
    const parts = Object.fromEntries(formatter.formatToParts(date).map(p => [p.type, p.value]));
    const offset = parts.timeZoneName.replace('GMT', 'UTC').replace(/([+-])0(\d)/, '$1$2').replace(/:00$/, '');
    return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute} (${offset === 'UTC' ? 'UTC+0' : offset})`;
  }
  const api = {escape, statusView, analysisPending, requestItems, sections, states, docLabel, requestTypes, sectionsOK, formatDate,
    activeCase, caseRows, supplementTypes};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.PE = api;
})(typeof globalThis === 'undefined' ? this : globalThis);
