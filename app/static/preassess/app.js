/* Standalone edition. Server values only enter text nodes / input.value. */
(async function() {
  'use strict';
  const $ = id => document.getElementById(id);
  const state = {token: sessionStorage.getItem('pe.token'), user: null, dictionary: {}, config: {},
    lang: localStorage.getItem('pe.lang'), signup: false, cases: [], selected: null, filter: '',
    uploads: [], uploadTask: null, submitting: false, controller: new AbortController(), editor: null,
    loading: false};
  const uploadMaxMb = () => {
    const mb = state.config.upload_max_mb;
    return Number.isInteger(mb) && mb >= 1 && mb <= 1024 ? mb : 20;
  };
  const t = key => ((state.dictionary[state.lang] || {})[key] || key).replace(/\{mb\}/g, String(uploadMaxMb()));
  const companyName = c => c.company_name_pending ? t('company_pending') : c.company_name || t('company_pending');
  const detailPath = id => '/pe/cases/' + encodeURIComponent(id) + '?lang=' + state.lang;
  const locked = () => !!state.uploadTask || state.submitting || state.loading;
  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function notice(text, warning) { return el('p', text, 'notice' + (warning ? ' warning' : '')); }
  function message(text) { $('message').textContent = text; }
  function button(label, handler, style = '', disabled = false) {
    const node = el('button', t(label), style);
    node.type = 'button'; node.disabled = disabled;
    node.addEventListener('click', () => Promise.resolve().then(handler).catch(showError));
    return node;
  }
  function field(parent, key, value = '', type = 'text', required = true) {
    const wrap = el('label', null, 'field'); wrap.append(el('span', t(key)));
    const input = el(type === 'textarea' ? 'textarea' : 'input');
    if (type !== 'textarea') input.type = type;
    input.value = value; input.required = required; input.name = key;
    input.maxLength = type === 'textarea' ? 8000 : 200;
    wrap.append(input); parent.append(wrap); return input;
  }
  function codeError(code, text) { const error = new Error(text || code); error.code = code; return error; }
  function showError(error) {
    if (error.name === 'AbortError') return;
    const key = {PE_REVIEWER_NOT_CONFIGURED: 'reviewer_missing', REASON_REQUIRED: 'reason_required',
      ITEMS_REQUIRED: 'items_required', CUSTOM_REQUIRED: 'custom_required',
      SECTIONS_NOT_OK: 'sections_not_ok', ALREADY_FINALIZED: 'already_finalized',
      DRAFT_OUTDATED: 'stale_draft', NO_DOCUMENTS: 'no_files', TIMEOUT: 'timeout',
      UPLOAD_FAILED: 'upload_failed', TOO_LARGE: 'too_large', ARCHIVE_INCOMPLETE: 'archive_incomplete',
      UPLOAD_TOO_LARGE: 'too_large', ZIP_TOO_LARGE: 'too_large',
      SESSION_EXPIRED: 'session_expired', NETWORK: 'network'}[error.code];
    message(key ? t(key) : t('error') + (error.message ? ' ' + error.message : ''));
  }
  async function errorResponse(response) {
    let data = {}; try { data = await response.json(); } catch (_) { /* No JSON response. */ }
    const detail = data.detail || data;
    if (response.status === 401 && state.user) {
      state.token = null; state.user = null; sessionStorage.removeItem('pe.token'); render();
      return codeError('SESSION_EXPIRED');
    }
    return codeError(detail.code || 'HTTP_' + response.status, detail.message || detail.code || String(response.status));
  }
  async function api(path, method = 'GET', body, options = {}) {
    let response;
    try {
      response = await fetch(path, {method, headers: {'Content-Type': 'application/json',
        ...(state.token ? {Authorization: 'Bearer ' + state.token} : {})},
        body: body === undefined ? undefined : JSON.stringify(body), signal: state.controller.signal, ...options});
    } catch (error) { if (error.name === 'AbortError') throw error; throw codeError('NETWORK'); }
    if (!response.ok) throw await errorResponse(response);
    return response;
  }
  const json = async (...args) => (await api(...args)).json();
  function setSession(data) {
    state.token = data.token; sessionStorage.setItem('pe.token', data.token);
    state.user = data; state.selected = null; state.uploads = []; state.signup = false;
    state.controller = new AbortController();
  }
  async function logout() {
    await api('/auth/logout', 'POST'); state.controller.abort();
    state.user = null; state.token = null; state.selected = null; state.editor = null;
    state.uploads = []; sessionStorage.removeItem('pe.token');
    state.controller = new AbortController(); message(''); render();
  }
  function header() {
    const brand = el('div', null, 'brand');
    if (state.config.logo_url) {
      const logo = el('img'); logo.src = '/pe/logo'; logo.alt = state.config.org_name;
      logo.addEventListener('error', () => logo.remove()); brand.append(logo);
    }
    const title = el('div'); title.append(el('strong', state.config.org_name), el('small', t('subtitle')));
    brand.append(title);
    const actions = el('div', null, 'actions');
    const language = el('select'); language.setAttribute('aria-label', t('language'));
    for (const lang of ['ko', 'en', 'id']) {
      const option = el('option', lang.toUpperCase()); option.value = lang; language.append(option);
    }
    language.value = state.lang; language.disabled = locked();
    language.addEventListener('change', async () => {
      state.lang = language.value; localStorage.setItem('pe.lang', state.lang); message('');
      try {if (state.selected) await reloadCase(); else render();} catch (error) {showError(error);}
    });
    actions.append(language);
    if (state.user) {
      actions.append(el('span', state.user.username), button('notification', showNotifications),
        button('logout', logout, '', locked()));
    }
    $('header').replaceChildren(brand, actions);
    document.documentElement.lang = state.lang; document.title = state.config.org_name + ' · ' + t('title');
  }
  function authView() {
    const form = el('form', null, 'card auth');
    form.append(el('h1', t(state.signup ? 'signup' : 'login')));
    const username = field(form, 'username'); username.autocomplete = 'username';
    const password = field(form, 'password', '', 'password');
    password.autocomplete = state.signup ? 'new-password' : 'current-password';
    let email, consent;
    if (state.signup) {
      password.minLength = 8; password.placeholder = t('password_hint');
      email = field(form, 'email', '', 'email');
      const label = el('label', null, 'check'); consent = el('input'); consent.type = 'checkbox'; consent.required = true;
      label.append(consent, el('span', t('consent'))); form.append(label, notice(t('signup_documents_hint')));
    }
    const submit = el('button', t(state.signup ? 'signup' : 'login'), 'primary'); submit.type = 'submit';
    form.append(submit, button(state.signup ? 'back_login' : 'signup', () => {state.signup = !state.signup; render();}));
    form.addEventListener('submit', async event => {
      event.preventDefault(); submit.disabled = true; message('');
      try {
        const body = {username: username.value.trim(), password: password.value};
        if (state.signup) Object.assign(body, {company_email: email.value.trim(), email_consent: consent.checked});
        setSession(await json(state.signup ? '/auth/register' : '/auth/login', 'POST', body));
        if (['applicant', 'auditor', 'admin'].includes(state.user.role)) await loadList(); else render();
      } catch (error) {showError(error);} finally {submit.disabled = false;}
    });
    $('main').append(form);
  }
  async function loadList() {
    state.cases = (await json('/pe/cases')).items;
    render();
  }
  function badge(status) { return el('span', t(PE.statusView(status, state.user.role).key), 'badge ' + (PE.states.includes(status) ? status : '')); }
  function listView() {
    const main = $('main');
    main.append(el('h1', t(state.user.role === 'applicant' ? 'applications' : 'assigned')));
    const actions = el('div', null, 'actions');
    if (state.user.role === 'applicant') actions.append(button('new_case', newCase, 'primary'));
    const filter = el('select'); filter.setAttribute('aria-label', t('status'));
    for (const key of ['', ...PE.states]) {const option = el('option', t(key || 'all')); option.value = key; filter.append(option);}
    filter.value = state.filter; filter.onchange = () => {state.filter = filter.value; render();};
    actions.append(filter, button('refresh', loadList)); main.append(actions);
    const cases = state.cases.filter(c => !state.filter || c.status === state.filter);
    if (!cases.length) main.append(notice(t('empty')));
    for (const c of cases) {
      const card = el('article', null, 'card case');
      const link = button('company', () => openCase(c.case_id)); link.textContent = companyName(c);
      card.append(link, badge(c.status), el('span', PE.formatDate(c.created_at, state.config.timezone), 'muted')); main.append(card);
    }
  }
  function newCase() {
    const main = $('main'); main.replaceChildren();
    const form = el('form', null, 'card auth'); form.append(el('h1', t('new_case')));
    const company = field(form, 'company_optional', '', 'text', false);
    form.append(notice(t('signup_documents_hint')));
    const submit = el('button', t('create'), 'primary'); submit.type = 'submit';
    form.append(submit, button('cancel', render)); main.append(form);
    form.addEventListener('submit', async event => {
      event.preventDefault(); submit.disabled = true;
      try {const c = await json('/pe/cases', 'POST', {company_name: company.value.trim()}); await openCase(c.case_id);}
      catch (error) {showError(error); submit.disabled = false;}
    });
  }
  async function openCase(id) {
    state.selected = await json(detailPath(id));
    state.uploads = []; state.editor = null; message(''); render();
  }
  async function reloadCase() {
    if (state.selected) state.selected = await json(detailPath(state.selected.case_id));
    render();
  }
  async function download(path, filename, preview = false) {
    const response = await api(path);
    const blob = await response.blob(); const url = URL.createObjectURL(blob);
    const link = el('a'); link.href = url; link.rel = 'noopener';
    if (preview && /^(application\/pdf|image\/(png|jpeg|gif|webp))($|;)/.test(blob.type)) link.target = '_blank';
    else link.download = filename || 'document';
    link.click(); setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  function detailView() {
    const c = state.selected, view = PE.statusView(c.status, state.user.role, c), main = $('main');
    const top = el('div', null, 'actions'); top.append(button('back', async () => {
      state.selected = null; state.editor = null; await loadList();
    }, '', locked()), button('refresh', reloadCase, '', locked()), badge(c.status)); main.append(top);
    main.append(el('h1', companyName(c)));
    if (c.intake_check) intakeCheckView(c, main);
    if (view.waiting) main.append(notice(t('waiting')));
    if (c.draft_outdated) main.append(notice(t(state.user.role === 'applicant' ? 'resubmit_changed' : 'awaiting_resubmission'), true));
    if (c.status === 'reject') main.append(notice(t('rejected_hint')));
    if (c.result) resultView(c.result, main);
    const files = el('section', null, 'card'); files.append(el('h2', t('files')));
    if (!c.documents.length) files.append(el('p', t('no_files'), 'muted'));
    for (const d of c.documents) {
      const row = el('div', null, 'file'); row.append(el('span', d.filename));
      if (d.has_file) row.append(button('preview', () => download('/documents/' + encodeURIComponent(d.document_id) + '/file', d.filename, true)));
      row.append(el('small', t('uploaded') + ' · ' +
        PE.docLabel(d.doc_type, (state.config.doc_types || {})[state.lang] || {}, t('other')) + ' · ' + documentStatus(d), 'muted'));
      files.append(row);
    }
    main.append(files);
    checklistView(main);
    if (view.canUpload) uploadView(main);
    if (view.canDownload) main.append(button('pdf', () => download('/pe/cases/' + encodeURIComponent(c.case_id) + '/report.pdf?lang=' + state.lang, 'preassess.pdf'), 'primary'));
    if (view.showDraft && c.draft) reviewerView(main);
    if (c.doc_request_history.length) {
      const history = el('section', null, 'card'); history.append(el('h2', t('history')));
      for (const request of c.doc_request_history) {
        history.append(el('h3', t('round') + ' ' + request.round), el('p', request.message)); itemsView(history, request.items);
      }
      main.append(history);
    }
  }
  function intakeCheckView(c, parent) {
    const check = c.intake_check, card = el('section', null, 'card intake-check');
    card.append(el('h2', t('intake_title')), notice(t(check.ok ? 'intake_received' : 'intake_supplement'), !check.ok));
    const status = c.intake_notice?.status;
    const statusKey = ['sent', 'failed', 'skipped_no_smtp', 'skipped_no_email', 'skipped_finalized'].includes(status)
      ? status : 'pending';
    const finalizedReason = {ko: '이메일 미발송(심사 확정)', en: 'Email not sent (review finalized)',
      id: 'Email tidak terkirim (penilaian sudah final)'};
    card.append(notice(statusKey === 'skipped_finalized' ? finalizedReason[state.lang] : t('intake_notice_' + statusKey),
      statusKey !== 'sent' && statusKey !== 'pending'));
    if (status === 'sent' && state.user.role !== 'applicant') {
      card.append(el('p', t('intake_reviewer_sent').replace('{count}', c.intake_notice.action_count)));
    }
    if (['admin', 'auditor'].includes(state.user.role) && !c.result &&
        ['failed', 'skipped_no_smtp', 'skipped_no_email'].includes(status)) {
      card.append(button('intake_notice_resend', async () => {
        if (locked()) return;
        state.loading = true; render();
        try {
          await json('/pe/cases/' + encodeURIComponent(c.case_id) + '/intake-notice/resend', 'POST');
          await reloadCase();
        } finally {state.loading = false; render();}
      }, '', locked()));
    }
    function rows(title, values, ordered = false) {
      card.append(el('h3', t(title)));
      const list = el(ordered ? 'ol' : 'ul');
      for (const value of values) list.append(el('li', value));
      if (!values.length) list.append(el('li', t('intake_none')));
      card.append(list);
    }
    rows('files', check.documents.map(d => d.filename + ' · ' + d.label + ' · ' + d.status_label));
    rows('intake_company', [
      ...check.company.filled.map(row => row.label + ': ' + row.value + ' · ' + t('intake_filled')),
      ...check.company.empty.map(row => row.label + ' · ' + t('intake_empty'))]);
    for (const group of check.materials.groups || []) card.append(el('p', t('material_group_' + group.key) + ' · ' + group.count));
    const groupName = row => row.group ? t('material_group_' + row.group) + ' · ' : '';
    rows('intake_registered', check.materials.registered.map(row => groupName(row) + row.name + ' · ' + (row.certificate_linked
      ? t('intake_certificate_linked').replace('{numbers}', row.certificate_numbers.join(', '))
      : row.evidence_request_needed === false ? t('intake_evidence_not_requested') : t('intake_reason_certificate_missing'))));
    rows('intake_confirmation', check.materials.needs_confirmation.map(row =>
      groupName(row) + (row.name == null || row.name === '' ? t('empty_value') : row.name) + ' · ' +
      (row.certificate_linked ? t('intake_certificate_linked').replace('{numbers}', row.certificate_numbers.join(', ')) + ' · ' : '') +
      (row.certificate_issuers || []).join(' · ') + (row.reasons.length ? row.reasons.join(' · ') :
        row.evidence_request_needed === false && !row.certificate_linked ? t('intake_evidence_not_requested') : '')));
    if (check.materials.reviewer_confirmation_count) {
      card.append(el('p', t('intake_reviewer_values').replace('{count}', check.materials.reviewer_confirmation_count)));
    }
    rows('intake_missing', check.missing.map(row => row.label));
    rows('intake_actions', check.actions.map(row => row.text), true);
    if (!check.ok) card.append(notice(t('intake_resubmit')));
    parent.append(card);
  }
  function itemsView(parent, items) {
    const list = el('ul');
    for (const item of items || []) list.append(el('li',
      PE.docLabel(item.doc_type || '', (state.config.doc_types || {})[state.lang] || {}, t('other')) + ' · ' + (item.note || '')));
    parent.append(list);
  }
  function resultView(result, parent) {
    const card = el('section', null, 'card'); card.append(el('h2', t('result')), badge(result.verdict), el('p', result.note || ''));
    for (const key of PE.sections) {
      const section = (result.sections || {})[key] || {};
      card.append(el('h3', t(key) + ' · ' + t(section.ok ? 'section_ok' : 'section_issue')), el('p', section.note || ''));
    }
    card.append(el('p', t('finalized_by') + ': ' + (result.finalized_by || '') + ' · ' + PE.formatDate(result.at, state.config.timezone), 'muted'));
    if ((result.doc_request_items || []).length) {card.append(el('h3', t('doc_requests'))); itemsView(card, result.doc_request_items);}
    parent.append(card);
  }
  function documentStatus(doc) {
    return doc.status_label || t(doc.analysis_pending ? 'analysis' : doc.recognized ? 'recognized' : 'unrecognized');
  }
  function checklistView(parent) {
    const c = state.selected, card = el('section', null, 'card document-checklist');
    card.append(el('h2', t('document_checklist')));
    const list = el('ul'), labels = (state.config.doc_types || {})[state.lang] || {};
    for (const type of c.required_doc_types || []) {
      const docs = c.documents.filter(d => d.doc_type === type);
      const status = !docs.length ? t('not_uploaded') : t('uploaded') + ' · ' +
        [...new Set(docs.map(documentStatus))].join(' / ');
      const row = el('li');
      row.append(el('strong', PE.docLabel(type, labels, t('other'))), el('span', t('required'), 'badge'), el('span', status));
      list.append(row);
    }
    card.append(list); parent.append(card);
  }
  function uploadView(parent) {
    const card = el('section', null, 'card'), drop = el('div', null, 'drop');
    const input = el('input'); input.type = 'file'; input.multiple = true; input.disabled = locked();
    input.accept = '.pdf,.png,.jpg,.jpeg,.webp,.gif,.doc,.docx,.xls,.xlsx,.csv,.txt,.hwp,.mp4,.mov,.webm,.m4v,.zip,.rar,.7z';
    input.hidden = true;
    input.setAttribute('aria-label', t('choose'));
    drop.append(el('strong', t('drop')), el('p', t('formats'), 'muted'), input,
      button('choose', () => input.click(), '', locked()),
      el('p', state.uploads.length ? t('files_selected').replace('{count}', state.uploads.length) : t('no_files_selected'), 'muted'));
    input.addEventListener('change', () => {startUploads(Array.from(input.files)); input.value = '';});
    drop.addEventListener('dragover', event => {event.preventDefault(); drop.classList.add('over');});
    drop.addEventListener('dragleave', () => drop.classList.remove('over'));
    drop.addEventListener('drop', event => {event.preventDefault(); drop.classList.remove('over'); if (!locked()) startUploads(Array.from(event.dataTransfer.files));});
    card.append(notice(t('upload_hint')), drop);
    state.uploads.forEach((item, i) => {
      const row = el('div', null, 'upload-row'); row.append(el('span', item.file.name));
      const progress = el('progress'); progress.id = 'upload-' + i; progress.max = 100; progress.value = item.progress;
      const text = el('small', t(item.status)); text.id = 'upload-status-' + i;
      row.append(progress, text); card.append(row);
    });
    if (state.uploads.some(item => item.status === 'failed')) card.append(button('retry', retryUploads, '', locked()));
    const status = el('p', state.submitting ? t('analysis') : '', 'muted'); status.id = 'analysis-status'; card.append(status);
    // Click once even while the upload task is running; submit awaits that task.
    card.append(button(PE.statusView(state.selected.status, state.user.role, state.selected).submitKey, submit, 'primary', state.submitting));
    parent.append(card);
  }
  function updateUpload(item, status, progress) {
    item.status = status; item.progress = progress;
    const i = state.uploads.indexOf(item);
    if ($('upload-' + i)) $('upload-' + i).value = progress;
    if ($('upload-status-' + i)) $('upload-status-' + i).textContent = t(status) + ' ' + Math.round(progress) + '%';
  }
  function fileBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(',')[1]);
      reader.onerror = () => reject(codeError('UPLOAD_FAILED')); reader.readAsDataURL(file);
    });
  }
  function xhrUpload(path, body, item, archive) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest(); xhr.open('POST', path); xhr.timeout = archive ? 1800000 : 120000;
      xhr.setRequestHeader('Content-Type', 'application/json'); xhr.setRequestHeader('Authorization', 'Bearer ' + state.token);
      const abort = () => xhr.abort(); state.controller.signal.addEventListener('abort', abort, {once: true});
      xhr.onloadend = () => state.controller.signal.removeEventListener('abort', abort);
      xhr.upload.onprogress = event => {if (event.lengthComputable) updateUpload(item, 'uploading', 95 * event.loaded / event.total);};
      xhr.onerror = () => reject(codeError('NETWORK')); xhr.ontimeout = () => reject(codeError('TIMEOUT'));
      xhr.onabort = () => reject(new DOMException('Aborted', 'AbortError'));
      xhr.onload = () => {
        if (xhr.status < 200 || xhr.status >= 300) {
          let data = {}; try {data = JSON.parse(xhr.responseText);} catch (_) { /* HTTP failure. */ }
          const detail = data.detail || data; reject(codeError(detail.code || 'UPLOAD_FAILED')); return;
        }
        if (archive) {
          const events = xhr.responseText.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => {
            try {return JSON.parse(line.slice(5));} catch (_) {return {};}
          });
          const result = events.find(event => event.type === 'result');
          if (!result || events.some(event => event.type === 'error') || result.skipped_entries) {
            reject(codeError('ARCHIVE_INCOMPLETE')); return;
          }
        }
        resolve();
      };
      xhr.send(JSON.stringify(body));
    });
  }
  async function runUploads(items) {
    const cid = encodeURIComponent(state.selected.case_id);
    for (const item of items) {
      try {
        if (item.file.size > uploadMaxMb() * 1024 * 1024) throw codeError('TOO_LARGE');
        updateUpload(item, 'uploading', 0);
        const b64 = await fileBase64(item.file), archive = /\.(zip|rar|7z)$/i.test(item.file.name);
        await xhrUpload('/cases/' + cid + (archive ? '/intake-zip-stream' : '/documents'), archive ? {zip_b64: b64} :
          {filename: item.file.webkitRelativePath || item.file.name, file_b64: b64, upload_id: item.id}, item, archive);
        updateUpload(item, 'uploaded', 100);
      } catch (error) {updateUpload(item, 'failed', item.progress); showError(error);}
    }
  }
  function startUploads(files) {
    if (locked() || !files.length) return;
    const items = files.map(file => ({file, status: 'queued', progress: 0, id: crypto.randomUUID()}));
    state.uploads.push(...items); beginUploads(items);
  }
  function retryUploads() {if (!locked()) beginUploads(state.uploads.filter(item => item.status === 'failed'));}
  function beginUploads(items) {
    state.uploadTask = runUploads(items).finally(async () => {
      state.uploadTask = null; try {await reloadCase();} catch (error) {showError(error);}
    }); render();
  }
  async function waitAnalysis() {
    const end = Date.now() + 30 * 60 * 1000;
    while (Date.now() < end) {
      const c = await json(detailPath(state.selected.case_id)); // Also includes verification queue state.
      if (!c.analysis_pending) return;
      if ($('analysis-status')) $('analysis-status').textContent = t('analysis') + ' · ' +
        c.documents.filter(d => !d.analysis_pending).length + '/' + c.documents.length;
      await new Promise(resolve => setTimeout(resolve, 2500));
    }
    throw codeError('TIMEOUT');
  }
  async function submit() {
    if (state.submitting) return;
    state.submitting = true; render(); message('');
    try {
      if (state.uploadTask) await state.uploadTask;
      if (state.uploads.some(item => item.status === 'failed')) throw codeError('UPLOAD_FAILED');
      const cid = encodeURIComponent(state.selected.case_id);
      // Server remains authoritative if verification starts between polling and submission.
      for (let attempt = 0; attempt < 3; attempt++) {
        await waitAnalysis();
        try {await json('/pe/cases/' + cid + '/submit', 'POST', {lang: state.lang}); break;}
        catch (error) {if (error.code !== 'ANALYSIS_IN_PROGRESS' || attempt === 2) throw error;}
      }
      state.uploads = []; await reloadCase();
      message(t(state.selected.intake_check?.ok === false ? 'intake_resubmit' : 'waiting'));
    } catch (error) {showError(error);} finally {state.submitting = false; render();}
  }
  function reviewerView(parent) {
    const c = state.selected, draft = c.draft, card = el('section', null, 'card');
    card.append(el('span', t('ai_draft'), 'badge ai'), el('p', t('draft_hint'), 'muted'),
      el('h2', t('recommendation') + ' · ' + t(draft.recommendation)));
    const grid = el('div', null, 'grid assessment-grid');
    for (const key of PE.sections) {
      const section = draft.sections[key], part = el('section', null, 'card');
      part.append(el('h3', t(key)), badge(section.verdict));
      const list = el('ul'); for (const ground of section.grounds) list.append(el('li', (ground.text_by_lang || {})[state.lang] || ground.text || ground.code));
      for (const step of section.process_steps || []) list.append(el('li', step));
      part.append(list);
      if (key === 'materials') {
        part.className = 'card material-section';
        part.append(el('h3', t('material_judgments')));
        const groups = section.material_groups || [{rows: [...(section.materials || []),
          ...(section.confirmation_needed || []).map(row => ({...row, needs_confirmation: true}))]}];
        for (const group of groups) {
          if (group.key) part.append(el('h3', t('material_group_' + group.key) + ' · ' + group.rows.length));
          const materials = el('ul'); materials.className = 'material-judgments';
          for (const material of group.rows) {
            const status = material.status ? t('material_status_' + material.status)
              : (material.needs_confirmation ? t('needs_confirmation') : 'PASS');
            const row = el('li', (material.name || material.value) + ' · ' + status);
            for (const reason of material.risk_reasons || []) row.append(el('span', t('risk_' + reason), 'badge'));
            for (const number of material.certificate_numbers || []) row.append(el('span', number, 'badge'));
            for (const cert of material.certificates || []) row.append(el('p', cert.issuer + ' · ' + cert.filename));
            if ((material.original_names || []).length > 1) row.append(el('p', t('original_names') + ': ' + material.original_names.join(' / ')));
            const files = [...new Set((material.sources || []).map(source => source.filename))];
            for (const filename of files) row.append(el('p', filename));
            if ((material.groups || []).length > 1) row.append(el('p', material.groups.map(g => t('material_group_' + g)).join(' / ')));
            materials.append(row);
          }
          part.append(materials);
        }
        if ((section.suspect_candidates || []).length) {
          part.append(el('h3', t('suspect_candidates')));
          const suspects = el('ul'); suspects.className = 'suspect-candidates';
          for (const candidate of section.suspect_candidates) {
            const row = el('li', candidate.value == null || candidate.value === '' ? t('empty_value') : candidate.value);
            row.append(el('span', (state.dictionary[state.lang] || {})['suspect_' + candidate.suspect] || t('needs_confirmation'), 'badge'));
            if (candidate.filename) row.append(el('p', candidate.filename));
            suspects.append(row);
          }
          part.append(suspects);
        }
        for (const [field, title] of [['risk_keywords', 'risk_keywords'], ['negative_declarations', 'negative_declarations']]) {
          if (!(section[field] || []).length) continue;
          part.append(el('h3', t(title)));
          const list = el('ul', null, field);
          for (const finding of section[field]) {
            const row = el('li', (finding.name || finding.declaration) + ' · ' + finding.filename);
            if (finding.disposition) row.append(el('span', t('keyword_' + finding.disposition), 'badge'));
            for (const evidence of Array.isArray(finding.evidence) ? finding.evidence : [finding.evidence]) {
              if (evidence) row.append(el('p', evidence));
            }
            list.append(row);
          }
          part.append(list);
        }
        if ((section.other_measurements || []).length) {
          const details = el('details', null, 'other-measurements');
          details.append(el('summary', t('other_measurements') + ' · ' + section.other_measurements.length));
          for (const measurement of section.other_measurements) details.append(el('p',
            measurement.param_key + ' · ' + (measurement.value == null ? t('empty_value') : measurement.value) + ' ' + (measurement.unit || '')));
          part.append(details);
        }
      }
      grid.append(part);
    }
    card.append(grid, button('draft_pdf', () => download('/pe/cases/' + encodeURIComponent(c.case_id) + '/report.pdf?lang=' + state.lang, 'draft.pdf', true)));
    if (!c.result && c.can_finalize && !c.draft_outdated) {
      if (!state.editor || state.editor.id !== draft.event_id) state.editor = {id: draft.event_id, note: '', items: [],
        sections: Object.fromEntries(PE.sections.map(key => [key, {ok: draft.sections[key].ok, note: ''}]))};
      const editor = state.editor;
      for (const key of PE.sections) {
        const section = el('div', null, 'section-edit'); section.append(el('h3', t(key)));
        const select = el('select'); select.setAttribute('aria-label', t(key));
        for (const [value, label] of [['true', 'section_ok'], ['false', 'section_issue']]) {
          const option = el('option', t(label)); option.value = value; select.append(option);
        }
        select.value = String(editor.sections[key].ok); select.onchange = () => {editor.sections[key].ok = select.value === 'true';};
        section.append(select); const note = field(section, 'section_note', editor.sections[key].note, 'textarea', false);
        note.oninput = () => {editor.sections[key].note = note.value;}; card.append(section);
      }
      const note = field(card, 'reason', editor.note, 'textarea', false); note.oninput = () => {editor.note = note.value;};
      requestEditor(card, editor);
      const actions = el('div', null, 'actions');
      for (const [verdict, label, style] of [['ready', 'confirm_ready', 'primary'], ['supplement', 'request_supplement', ''], ['reject', 'confirm_reject', 'danger']]) {
        actions.append(button(label, async () => {
          if (verdict === 'reject' && !editor.note.trim()) throw codeError('REASON_REQUIRED');
          if (verdict === 'ready' && !PE.sectionsOK(editor.sections)) throw codeError('SECTIONS_NOT_OK');
          const docItems = verdict === 'supplement' ? PE.requestItems(editor.items) : [];
          if (verdict === 'supplement' && !docItems.length) throw codeError('ITEMS_REQUIRED');
          state.loading = true; render();
          try {
            await json('/pe/cases/' + encodeURIComponent(c.case_id) + '/finalize', 'POST', {
              verdict, sections: editor.sections, note: editor.note, doc_request_items: docItems, pe_draft_id: editor.id});
            await reloadCase(); message(t('saved'));
          } finally {state.loading = false; render();}
        }, style, state.loading));
      }
      card.append(actions);
    }
    parent.append(card);
  }
  function requestEditor(card, editor) {
    const group = el('section'); group.append(el('h3', t('doc_requests')));
    const types = PE.requestTypes(state.selected.request_doc_types);
    for (const item of editor.items) {
      const row = el('div', null, 'request-row');
      const typeGroup = el('div');
      const label = el('label', t('document_type')), select = el('select');
      select.setAttribute('aria-label', t('document_type'));
      const labels = (state.config.doc_types || {})[state.lang] || {};
      for (const value of types) {
        const option = el('option', PE.docLabel(value, labels, t('other'))); option.value = value; select.append(option);
      }
      select.value = item.doc_type; select.onchange = () => {item.doc_type = select.value; render();};
      label.append(select); typeGroup.append(label); row.append(typeGroup);
      if (item.doc_type === 'other') {
        const custom = field(typeGroup, 'custom_document', item.custom); custom.maxLength = 100;
        custom.oninput = () => {item.custom = custom.value;};
      }
      const note = field(row, 'request_note', item.note, 'textarea', false); note.maxLength = 1000;
      note.oninput = () => {item.note = note.value;};
      row.append(button('remove_item', () => {editor.items.splice(editor.items.indexOf(item), 1); render();})); group.append(row);
    }
    group.append(button('add_item', () => {editor.items.push({doc_type: types.includes('material_list') ? 'material_list' : types[0], custom: '', note: ''}); render();}, '', editor.items.length >= 50));
    card.append(group);
  }
  async function showNotifications() {
    const notifications = await json('/notifications?lang=' + state.lang);
    message(notifications.length ? notifications.slice(0, 5).map(n => n.title + (n.body ? '\n' + n.body : '')).join('\n\n') : t('no_notifications'));
  }
  function render() {
    header(); $('main').replaceChildren();
    if (!state.config.reviewer_configured) $('main').append(notice(t('reviewer_missing'), true));
    if (!state.user) {authView(); return;}
    if (!['applicant', 'auditor', 'admin'].includes(state.user.role)) {$('main').append(notice(t('no_permission'), true)); return;}
    if (state.selected) detailView(); else listView();
  }
  window.addEventListener('beforeunload', event => {if (locked()) {event.preventDefault(); event.returnValue = '';}});
  try {
    [state.config, state.dictionary] = await Promise.all([json('/pe/config'), json('/pre/i18n.json')]);
    if (!Object.hasOwn(state.dictionary, state.lang)) state.lang = state.config.default_lang;
    if (state.token) {
      try {state.user = await json('/auth/me');} catch (_) {state.token = null; sessionStorage.removeItem('pe.token');}
    }
    if (state.user && ['applicant', 'auditor', 'admin'].includes(state.user.role)) await loadList(); else render();
    setInterval(async () => {
      if (!state.user || !state.selected || locked()) return;
      const applicantPending = state.user.role === 'applicant' &&
        (state.selected.status === 'in_review' || state.selected.analysis_pending);
      const reviewerPending = ['auditor', 'admin'].includes(state.user.role) && state.selected.intake_check &&
        !state.selected.result && (!state.selected.intake_notice ||
          ['queued', 'sending'].includes(state.selected.intake_notice.status));
      if (!applicantPending && !reviewerPending) return;
      try {
        const id = state.selected.case_id, updated = await json(detailPath(id));
        if (!locked() && state.selected?.case_id === id && (state.selected.analysis_pending ||
            state.selected.status !== updated.status || state.selected.company_name !== updated.company_name ||
            state.selected.draft_outdated !== updated.draft_outdated ||
            state.selected.intake_notice?.status !== updated.intake_notice?.status ||
            state.selected.intake_notice?.event_id !== updated.intake_notice?.event_id)) {
          state.selected = updated; render();
        }
      } catch (error) {showError(error);}
    }, 10000);
  } catch (error) {message(error.message);}
})();
