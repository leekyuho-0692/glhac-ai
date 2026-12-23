/* Standalone edition. Server values only enter text nodes / input.value. */
(async function() {
  'use strict';
  const $ = id => document.getElementById(id);
  const state = {token: sessionStorage.getItem('pe.token'), user: null, dictionary: {}, config: {},
    lang: localStorage.getItem('pe.lang'), signup: false, auth: false, quickCheck: null, quickConsent: false, quickDraft: null,
    quickChecks: {total: 0, items: []}, cases: [], selected: null, filter: '',
    uploads: [], uploadTask: null, submitting: false, extracting: false, controller: new AbortController(), editor: null,
    loading: false, documentFilter: 'all', documentGroups: {}, intakeExpanded: false, search: '', sort: 'updated'};
  const uploadMaxMb = () => {
    const mb = state.config?.upload_max_mb;
    return Number.isInteger(mb) && mb >= 1 && mb <= 200 ? mb : 20;
  };
  const t = (key, mb) => {
    const text = (state.dictionary[state.lang] || {})[key] || key;
    return text.includes('{mb}') ? text.replace(/\{mb\}/g, () => String(mb ?? uploadMaxMb())) : text;
  };
  const intakeActionText = row => row.code === 'missing_document' && row.doc_type === 'factory_registration'
    ? t('intake_action_facility_missing') : row.text;
  const companyPending = c => c.company_name_pending || !String(c.company_name || '').trim();
  const companyName = c => companyPending(c) ? t('company_pending_short') : c.company_name;
  const detailPath = id => '/pe/cases/' + encodeURIComponent(id) + '?lang=' + state.lang;
  const locked = () => !!state.uploadTask || state.submitting || state.extracting || state.loading;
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
      ACTIVE_CASE_EXISTS: 'active_case_exists', CASE_CLOSED: 'closed_notice',
      REVIEWER_REPORT_SENDING: 'reviewer_report_sending', NO_DUPLICATE_CASE: 'no_duplicate_case',
      UPLOAD_FAILED: 'upload_failed', TOO_LARGE: 'too_large', ARCHIVE_INCOMPLETE: 'archive_incomplete',
      UPLOAD_TOO_LARGE: 'too_large', ZIP_TOO_LARGE: 'too_large',
      BUSY: 'busy', SESSION_EXPIRED: 'session_expired', NETWORK: 'network'}[error.code];
    message(key ? t(key, key === 'too_large' && error.maxBytes ? error.maxBytes / (1024 * 1024) : undefined) :
      t('error') + (error.message ? ' ' + error.message : ''));
  }
  function httpError(status, data, fallback) {
    const detail = data?.detail || data || {};
    const error = codeError(status === 413 ? 'TOO_LARGE' : detail.code || fallback,
      detail.message || detail.code || String(status));
    if (Number.isFinite(detail.max_bytes) && detail.max_bytes > 0) error.maxBytes = detail.max_bytes;
    error.status = status;
    if (Number.isFinite(detail.retry_after) && detail.retry_after >= 0) error.retryAfter = detail.retry_after;
    return error;
  }
  async function errorResponse(response) {
    let data = {}; try { data = await response.json(); } catch (_) { /* No JSON response. */ }
    if (response.status === 401 && state.user) {
      state.token = null; state.user = null; sessionStorage.removeItem('pe.token'); render();
      return codeError('SESSION_EXPIRED');
    }
    return httpError(response.status, data, 'HTTP_' + response.status);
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
    state.user = data; state.selected = null; state.uploads = []; state.signup = false; state.auth = false;
    state.controller = new AbortController();
  }
  async function logout() {
    await api('/auth/logout', 'POST'); state.controller.abort();
    state.user = null; state.token = null; state.selected = null; state.editor = null; state.auth = false;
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
    form.append(button('qc_back', () => {state.auth = false; state.signup = false; message(''); render();}));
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
    const [cases, requests] = await Promise.all([json('/pe/cases'),
      ['admin', 'auditor'].includes(state.user.role) ? json('/pe/quick-checks') : Promise.resolve({total: 0, items: []})]);
    state.cases = cases.items; state.quickChecks = requests;
    render();
  }
  function badge(status) { return el('span', t(PE.statusView(status, state.user.role).key), 'badge ' + (PE.states.includes(status) ? status : '')); }
  function listView() {
    const main = $('main');
    if (['admin', 'auditor'].includes(state.user.role)) quickCheckList(main);
    main.append(el('h1', t(state.user.role === 'applicant' ? 'applications' : 'assigned')));
    const actions = el('div', null, 'actions');
    if (state.user.role === 'applicant') {
      if (!state.cases.some(PE.activeCase)) actions.append(button('new_case', newCase, 'primary'));
      else main.append(notice(t('active_case_exists')));
    }
    const filter = el('select'); filter.setAttribute('aria-label', t('status'));
    for (const key of ['', ...PE.states]) {const option = el('option', t(key || 'all')); option.value = key; filter.append(option);}
    filter.value = state.filter; filter.onchange = () => {state.filter = filter.value; render();};
    const search = el('input'); search.type = 'search'; search.value = state.search;
    search.placeholder = t('case_search'); search.setAttribute('aria-label', t('case_search'));
    search.addEventListener('input', () => {state.search = search.value; renderRows();});
    const sort = el('select'); sort.setAttribute('aria-label', t('sort'));
    for (const key of ['updated', 'company', 'priority']) {
      const option = el('option', t('sort_' + key)); option.value = key; sort.append(option);
    }
    sort.value = state.sort; sort.onchange = () => {state.sort = sort.value; renderRows();};
    actions.append(search, filter, sort, button('refresh', loadList)); main.append(actions);
    const container = el('div', null, 'case-list'); main.append(container);
    function renderRows() {
    container.replaceChildren();
    const cases = PE.caseRows(state.cases, state.search, state.filter, state.sort);
    if (!cases.length) container.append(notice(t('empty')));
    if (state.user.role !== 'applicant') {adminTable(cases, container); return;}
    for (const c of cases) {
      const card = el('article', null, 'card case');
      const link = button('company', () => openCase(c.case_id)); link.textContent = companyName(c);
      card.append(link, badge(c.status), el('span', PE.formatDate(c.updated_at || c.created_at, state.config.timezone), 'muted'));
      if (!PE.activeCase(c)) card.append(el('span', t('case_history'), 'muted'));
      container.append(card);
    }
    }
    renderRows();
  }
  const qcCategories = ['food', 'cosmetics', 'pharmaceuticals', 'livestock', 'supplements', 'other'];
  const qcText = (key, values = {}) => t(key).replace(/\{(\w+)\}/g, (match, name) => String(values[name] ?? match));
  const qcCategory = request => t('qc_category_' + request.category) +
    (request.category === 'other' ? ' (' + request.category_other + ')' : '');
  function quickCheckList(parent) {
    const section = el('details', null, 'qc qc-requests');
    section.append(el('summary', qcText('qc_requests', {count: state.quickChecks.total})));
    section.append(el('p', t('qc_recent')));
    const wrap = el('div', null, 'qc-table-scroll'), table = el('table');
    const head = el('thead'), headings = el('tr');
    for (const key of ['qc_company', 'qc_product', 'qc_category', 'qc_judgment', 'qc_tier_none', 'qc_tier_source_documents',
      'qc_tier_certificate', 'qc_requested_at']) {
      const th = el('th', t(key)); th.scope = 'col'; headings.append(th);
    }
    head.append(headings); table.append(head);
    const body = el('tbody');
    for (const request of state.quickChecks.items) {
      const row = el('tr');
      for (const value of [request.company, request.product, qcCategory(request),
        request.recommendation_key ? t(request.recommendation_key) : '—', request.counts.none,
        request.counts.source_documents, request.counts.certificate, PE.formatDate(request.created_at, state.config.timezone)]) {
        row.append(el('td', value));
      }
      body.append(row);
    }
    table.append(body); wrap.append(table); section.append(wrap);
    if (!state.quickChecks.items.length) section.append(el('p', t('qc_requests_empty')));
    parent.append(section);
  }
  function quickParts(value) {
    const pairs = {'(': ')', '（': '）', '[': ']', '{': '}'}, closers = Object.values(pairs);
    function splitTopLevel(raw, separators) {
      const stack = [], parts = [];
      let start = 0;
      for (let index = 0; index < raw.length; index++) {
        const char = raw[index];
        if (pairs[char]) stack.push(pairs[char]);
        else if (closers.includes(char) && stack.pop()?.replace('）', ')') !== char.replace('）', ')')) throw new Error('qc_error_parentheses');
        const numericComma = char === ',' && /[0-9]/.test(raw[index - 1] || '') && /[0-9]/.test(raw[index + 1] || '');
        if (separators.includes(char) && !stack.length && !numericComma) {
          parts.push(raw.slice(start, index)); start = index + 1;
        }
      }
      if (stack.length) throw new Error('qc_error_parentheses');
      return [...parts, raw.slice(start)];
    }
    function ingredientParts(value) {
      let groups;
      while (true) {
        groups = [];
        let depth = 0, start = 0;
        for (let index = 0; index < value.length; index++) {
          const char = value[index];
          if (pairs[char]) {if (!depth) start = index; depth++;}
          else if (closers.includes(char)) {depth--; if (!depth) groups.push([start, index]);}
        }
        if (groups.length === 1 && groups[0][0] === 0 && groups[0][1] === value.length - 1) {
          value = value.slice(1, -1).trim();
        } else break;
      }
      const outer = [], children = [];
      let cursor = 0;
      for (const [start, end] of groups) {
        outer.push(value.slice(cursor, start));
        const inside = value.slice(start + 1, end);
        children.push(...splitTopLevel(inside, ',;').map(part => part.trim()).filter(Boolean));
        cursor = end + 1;
      }
      outer.push(value.slice(cursor));
      const name = outer.join('').trim();
      if (!name) throw new Error('qc_error_ingredients');
      return {name, children: [...new Set(children)]};
    }
    const rows = [], seen = new Set();
    let error = '';
    try {
      for (const part of splitTopLevel(value, ',;\n\r')) {
        const inputName = part.trim();
        if (!inputName) continue;
        if ([...part].length > 300) throw new Error('qc_error_item_length');
        const {name, children} = ingredientParts(inputName);
        const key = JSON.stringify([name, ...children].map(n => n.toLowerCase().replace(/（/g, '(').replace(/）/g, ')')
          .replace(/\s*([(),;\[\]{}])\s*/g, '$1')));
        if (seen.has(key)) continue;
        seen.add(key); rows.push({input_name: inputName, name, original_names: [], children});
      }
      if (!rows.length) error = 'qc_error_ingredients';
      else if (rows.length > 200) error = 'qc_error_item_count';
    } catch (failure) {error = failure.message;}
    return {error, parts: rows.map(row => row.input_name), rows};
  }
  function quickMailText(status) {
    return t('qc_mail_' + (['sent', 'failed', 'not_configured', 'rate_limited'].includes(status) ? status : 'queued'));
  }
  async function pollQuickMail() {
    const request = state.quickCheck;
    if (!request || !['queued', 'sending'].includes(request.mail_status)) return;
    const response = await json('/pe/quick-check/' + encodeURIComponent(request.id) + '/mail-status', 'GET', undefined,
      {headers: {'X-Quick-Check-Token': request.mail_token}});
    if (state.quickCheck !== request) return;
    request.mail_status = response.mail_status;
    if ($('qc-mail-status')) $('qc-mail-status').textContent = quickMailText(response.mail_status);
  }
  function quickResult(parent) {
    parent.replaceChildren();
    const saved = state.quickCheck;
    if (!saved) {parent.hidden = true; return;}
    parent.hidden = false;
    parent.append(el('span', t('qc_step_3'), 'st'), el('h2', t('qc_result_title')));
    if (saved.result.recommendation_key) parent.append(el('h3', t(saved.result.recommendation_key)));
    parent.append(el('p', t('preassessment_evidence_hint'), 'hint'));
    const counts = el('div', null, 'qc-counts');
    for (const key of ['total', 'none', 'source_documents', 'certificate']) {
      counts.append(el('p', qcText('qc_count_' + key, {count: saved.result.counts[key]}), 'qc-count ' + key));
    }
    parent.append(counts);
    const wrap = el('div', null, 'qc-table-scroll'), table = el('table'), head = el('thead'), headings = el('tr');
    for (const key of ['qc_input_name', 'qc_judgment', 'material_evidence_tier', 'intake_mail_required', 'qc_basis']) {
      const th = el('th', t(key)); th.scope = 'col'; headings.append(th);
    }
    head.append(headings); table.append(head);
    const body = el('tbody');
    function appendSubResults(parent, results) {
      if (!results?.length) return;
      const list = el('ul');
      for (const result of results) {
        const item = el('li', result.input_name + ': ' +
          (result.preassessment_verdict ? t('preassessment_' + result.preassessment_verdict) + ' · ' : '') +
          t('qc_tier_' + result.tier) + ' — ' +
          result.basis.map(basis => qcText(basis.key, basis)).join(' / '));
        appendSubResults(item, result.sub_results); list.append(item);
      }
      parent.append(list);
    }
    for (const item of saved.result.rows) {
      const row = el('tr'), judgment = el('td'), basis = el('td', item.basis.map(basis => qcText(basis.key, basis)).join(' / '));
      judgment.append(el('span', item.preassessment_verdict ? t('preassessment_' + item.preassessment_verdict) : '—'));
      const tier = el('td'); tier.append(el('span', t('qc_tier_' + item.tier), 'qc-badge ' + item.tier));
      appendSubResults(basis, item.sub_results);
      row.append(el('td', item.input_name), judgment, tier, el('td', t(item.document_key)), basis);
      body.append(row);
    }
    table.append(body); wrap.append(table); parent.append(wrap, el('h2', t('qc_request_summary')));
    const summary = el('dl');
    const request = saved.request;
    for (const [key, value] of [['company', request.company], ['email', request.email], ['phone', request.phone],
      ['product', request.product], ['category', qcCategory(request)],
      ['ingredients', saved.result.rows.map(row => row.input_name).join(', ') + ' (' +
        qcText('qc_chips_count', {count: saved.result.counts.total}) + ')']]) {
      summary.append(el('dt', t('qc_' + key)), el('dd', value));
    }
    const mail = el('p', quickMailText(saved.mail_status)); mail.id = 'qc-mail-status';
    parent.append(summary, el('p', t('qc_disclaimer'), 'hint'), mail,
      button('qc_signup', () => {state.auth = true; state.signup = true; message(''); render();}, 'pri'));
  }
  function quickCheckView() {
    const headerNode = $('header'); headerNode.className = 'band';
    const wrap = el('div', null, 'wrap'), intro = el('div', null, 'qc-intro');
    const brand = el('div', null, 'brand'); brand.append(el('i'), el('span', t('qc_title')));
    const title = el('h1'); title.append(el('span', t('qc_headline_1')), el('br'), el('span', t('qc_headline_2')));
    intro.append(brand, title, el('p', t('qc_intro')));
    const steps = el('div', null, 'steps');
    for (let index = 1; index <= 3; index++) {
      const step = el('span'); step.append(el('b', index), document.createTextNode(t('qc_step_' + index))); steps.append(step);
    }
    intro.append(steps);
    const access = el('nav', null, 'qc-access');
    const language = el('select'); language.setAttribute('aria-label', t('language')); language.disabled = locked();
    for (const lang of ['ko', 'en', 'id']) {const option = el('option', lang.toUpperCase()); option.value = lang; language.append(option);}
    language.value = state.lang;
    language.onchange = () => {state.lang = language.value; localStorage.setItem('pe.lang', state.lang); message(''); render();};
    access.append(language, button('qc_auth', () => {state.auth = true; state.signup = false; message(''); render();}, 'sec', locked()));
    const svgNode = (tag, attributes) => {
      const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
      for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
      return node;
    };
    const seal = svgNode('svg', {class: 'seal', viewBox: '0 0 200 200', 'aria-hidden': 'true'});
    seal.append(svgNode('circle', {cx: 100, cy: 100, r: 92, fill: 'none', stroke: '#d9a521', 'stroke-width': 4}),
      svgNode('circle', {cx: 100, cy: 100, r: 80, fill: '#0f5c4b', stroke: '#d9a521', 'stroke-width': 1.5, 'stroke-dasharray': '3 5'}),
      svgNode('path', {d: 'M120 58a44 44 0 1 0 0 84a36 36 0 1 1 0-84z', fill: '#d9a521'}),
      svgNode('path', {d: 'M132 86l4 10 11 1-8 7 3 11-10-6-10 6 3-11-8-7 11-1z', fill: '#d9a521'}));
    wrap.append(intro, seal); headerNode.replaceChildren(wrap);
    document.title = t('qc_title');
    const main = $('main'); main.className = 'band';
    const content = el('div', null, 'wrap'), form = el('form'); form.noValidate = true;
    const fields = {}, boxes = {}, errors = {}, radios = [], key = 'halal-pre-draft';
    const draft = state.quickDraft ||= {files: [], chips: []};
    const section = (index, hint) => {
      const node = el('section'), heading = el('div', null, 'sh'), h2 = el('h2', t('qc_step_' + index));
      h2.id = 'qc-heading-' + index; node.setAttribute('aria-labelledby', h2.id);
      heading.append(el('span', index, 'no'), h2, el('p', t(hint))); node.append(heading); form.append(node); return node;
    };
    const requiredLabel = text => {const label = el('label', text, 'f'); label.append(el('em', '*')); return label;};
    const inputField = (parent, name, type, full, placeholder, maxLength = 200) => {
      const box = el('div', null, full ? 'full' : ''), label = requiredLabel(t('qc_' + name));
      const input = el('input'); input.type = type;
      input.id = 'qc-' + name; input.name = name; input.required = true; input.maxLength = maxLength;
      input.placeholder = t(placeholder); label.htmlFor = input.id;
      const msg = el('div', null, 'msg'); msg.id = input.id + '-error'; input.setAttribute('aria-describedby', msg.id);
      box.append(label, input, msg); parent.append(box); fields[name] = input; boxes[name] = box; errors[name] = msg;
      return {box, label, input};
    };
    const companySection = section(1, 'qc_contact_hint'), contact = el('div', null, 'grid'); companySection.append(contact);
    inputField(contact, 'company', 'text', true, 'qc_company_placeholder').input.autocomplete = 'organization';
    inputField(contact, 'email', 'email', false, 'qc_email_placeholder', 254).input.autocomplete = 'email';
    const phone = inputField(contact, 'phone', 'tel', false, 'qc_phone_placeholder', 20).input;
    phone.autocomplete = 'tel'; phone.inputMode = 'numeric';
    const productSection = section(2, 'qc_product_hint'), productGrid = el('div', null, 'grid'); productSection.append(productGrid);
    inputField(productGrid, 'product', 'text', true, 'qc_product_placeholder');
    const categoryBox = el('div', null, 'full'), categoryLabel = requiredLabel(t('qc_category'));
    categoryLabel.id = 'qc-category-label';
    const cats = el('div', null, 'cats'); cats.setAttribute('role', 'radiogroup'); cats.setAttribute('aria-labelledby', categoryLabel.id);
    for (const category of qcCategories) {
      const label = el('label'), input = el('input'); input.type = 'radio'; input.name = 'qc-category'; input.value = category;
      input.required = true; input.setAttribute('aria-describedby', 'qc-category-error');
      label.append(input, el('b', t('qc_category_' + category)), el('small', t('qc_category_' + category + '_hint')));
      cats.append(label); radios.push(input);
    }
    const otherBox = el('div', null, 'qc-other'), other = el('input'); other.type = 'text'; other.maxLength = 200;
    other.placeholder = t('qc_category_other_placeholder'); other.setAttribute('aria-label', t('qc_category_other_placeholder'));
    other.setAttribute('aria-describedby', 'qc-category-error'); otherBox.append(other); fields.category_other = other;
    const categoryError = el('div', null, 'msg'); categoryError.id = 'qc-category-error';
    boxes.category = categoryBox; errors.category = categoryError;
    categoryBox.append(categoryLabel, cats, otherBox, categoryError); productGrid.append(categoryBox);
    const attachments = el('div', null, 'full'), fileInput = el('input');
    fileInput.type = 'file'; fileInput.id = 'qc-files-input'; fileInput.hidden = true;
    fileInput.accept = '.jpg,.jpeg,.png,.pdf,.docx,.xlsx'; fileInput.multiple = true;
    const dropzone = el('div', t('qc_file_drop'), 'qc-dropzone'); dropzone.id = 'qc-files-drop';
    dropzone.setAttribute('role', 'button'); dropzone.tabIndex = 0;
    dropzone.setAttribute('aria-describedby', 'qc-file-limits qc-ingredients-error');
    const fileLimits = el('p', t('qc_file_limits'), 'hint'); fileLimits.id = 'qc-file-limits';
    const fileList = el('ul', null, 'qc-files'); fileList.id = 'qc-files';
    fileList.setAttribute('aria-live', 'polite'); fileList.setAttribute('aria-label', t('qc_files'));
    const fileStatus = el('p', null, 'hint qc-file-status'); fileStatus.id = 'qc-file-status';
    fileStatus.setAttribute('role', 'status'); fileStatus.setAttribute('aria-live', 'polite');
    const chips = el('div', null, 'chips'); chips.id = 'qc-chips'; chips.setAttribute('aria-live', 'polite');
    const ingredientsError = el('div', null, 'msg'); ingredientsError.id = 'qc-ingredients-error';
    boxes.ingredients = attachments; errors.ingredients = ingredientsError;
    attachments.append(dropzone, fileInput, fileLimits, fileStatus, fileList, chips, ingredientsError);
    productGrid.append(attachments);
    const footer = el('section', null, 'foot'), agreement = el('label', null, 'agree'), consent = el('input');
    consent.type = 'checkbox'; consent.id = 'qc-consent'; consent.required = true; consent.checked = state.quickConsent;
    const agreementText = el('span', t('qc_consent')); agreementText.append(el('em', '*'));
    agreement.append(consent, agreementText); boxes.consent = agreement; fields.consent = consent;
    const agreementWrap = el('div'), consentError = el('div', null, 'msg'); consentError.id = 'qc-consent-error';
    consent.setAttribute('aria-describedby', consentError.id); errors.consent = consentError;
    agreementWrap.append(agreement, consentError);
    const buttons = el('div', null, 'btns'), submit = el('button', t('qc_submit'), 'pri'); submit.type = 'submit';
    const reset = button('qc_reset', () => {
      form.reset(); state.quickConsent = false; state.quickCheck = null;
      draft.files = []; draft.chips = []; fileInput.value = '';
      for (const name of ['company', 'product', 'email', 'phone', 'category', 'category_other']) draft[name] = '';
      try {localStorage.removeItem(key);} catch (_) { /* Storage may be unavailable. */ }
      for (const name of Object.keys(boxes)) setError(name, '');
      formStatus.textContent = ''; fileStatus.textContent = ''; fileStatus.classList.remove('error');
      dropzone.classList.remove('dragging'); update(); renderFiles(); quickResult(result);
    }, 'sec');
    buttons.append(reset, submit); footer.append(agreementWrap, buttons); form.append(footer);
    const formStatus = el('p', null, 'msg qc-form-status'); formStatus.setAttribute('role', 'alert'); form.append(formStatus);
    const result = el('div', null, 'qc-result'); result.setAttribute('aria-live', 'polite');
    content.append(form, result, access); main.append(content);
    const category = () => radios.find(radio => radio.checked)?.value || '';
    const ingredientText = () => draft.chips.map(chip => chip.value).join('\n');
    const chipLabel = chip => [...chip.value].length > 300 ? [...chip.value].slice(0, 300).join('') + '…' : chip.value;
    function ingredientError() {
      const chip = draft.chips.find(chip => quickParts(chip.value).error);
      const text = ingredientText();
      const key = [...text].length > 20000 ? 'qc_error_ingredients_length'
        : chip ? quickParts(chip.value).error : quickParts(text).error;
      return {chip, message: key ? t(key) + (chip ? ' · ' + chipLabel(chip) : '') : ''};
    }
    function update() {
      chips.replaceChildren();
      for (const chip of draft.chips) {
        const item = el('span', null, 'qc-chip'), name = el('b', chipLabel(chip), 'qc-chip-name');
        const source = el('small', [...new Set(chip.sources.map(source => source.name))].join(', '), 'qc-chip-source');
        const outside = chip.sources.some(source => source.outside);
        const invalid = !!quickParts(chip.value).error;
        item.setAttribute('aria-invalid', String(invalid));
        if (invalid) item.setAttribute('aria-describedby', ingredientsError.id);
        item.title = source.textContent + (outside ? ' · ' + t('qc_file_risk_note') : '');
        const remove = button('qc_chip_remove', () => {
          draft.chips = draft.chips.filter(value => value !== chip); update(); save();
        }, 'qc-remove', state.submitting);
        remove.textContent = '×'; remove.setAttribute('aria-label', qcText('qc_chip_remove_name', {name: chipLabel(chip)}));
        if (invalid) remove.setAttribute('aria-describedby', ingredientsError.id);
        item.append(name, source);
        if (outside) item.append(el('small', t('qc_file_risk_note'), 'qc-chip-risk'));
        item.append(remove); chips.append(item);
      }
      chips.append(el('span', qcText('qc_chips_count', {count: draft.chips.length}), 'ct'));
      submit.hidden = !draft.chips.length;
      setError('ingredients', ingredientError().message);
      otherBox.hidden = category() !== 'other'; other.required = !otherBox.hidden;
    }
    function storedDraft() {
      // Keep review sentences and their file attribution, never file contents or contacts.
      const reviewFiles = draft.files.filter(item => item.reviewLines?.length || item.notices?.includes('qc_file_ai_labeled')).map(item => ({
        id: item.id, name: item.name, reviewLines: item.reviewLines, count: item.count,
        kindKey: item.kindKey, notices: item.notices
      }));
      return {company: draft.company || '', product: draft.product || '', chips: draft.chips,
        ...(reviewFiles.length ? {reviewFiles} : {})};
    }
    function save() {
      for (const name of ['company', 'email', 'phone', 'product', 'category_other']) draft[name] = fields[name].value;
      draft.category = category();
      state.quickConsent = consent.checked;
      try {localStorage.setItem(key, JSON.stringify(storedDraft()));} catch (_) { /* Storage may be unavailable. */ }
    }
    function renderFiles() {
      fileList.replaceChildren();
      for (const item of draft.files) {
        const row = el('li', null, 'qc-file-row'), name = el('span', item.name, 'qc-file-name');
        let text = t('qc_file_' + item.status);
        if (item.status === 'done') {
          const parts = [];
          if (item.kindKey && item.kindKey !== 'qc_kind_other') parts.push(qcText('qc_file_read_as', {kind: t(item.kindKey)}));
          if (item.count) parts.push(qcText('qc_file_ingredients_read', {count: item.count}));
          if (item.riskCount) parts.push(qcText('qc_file_risk_read', {count: item.riskCount}));
          text = parts.join(' · ') || t('qc_file_no_ingredients');
        } else if (item.status === 'error') text = t(item.error);
        const status = el('span', [text, ...(item.notices || []).map(key => t(key))].join('\n'), 'qc-file-state');
        if (item.status === 'error' || item.notices?.some(key => key !== 'qc_file_ai_labeled')) status.classList.add('error');
        const remove = button('qc_file_remove', () => {
          draft.files = draft.files.filter(value => value !== item);
          draft.chips = draft.chips.map(chip => ({...chip, sources: chip.sources.filter(source => source.id !== item.id)}))
            .filter(chip => chip.sources.length);
          renderFiles(); update(); save();
        }, 'sec qc-remove', state.submitting);
        remove.setAttribute('aria-label', qcText('qc_file_remove_name', {name: item.name}));
        row.append(name, status, remove);
        if (item.reviewLines?.length) {
          const review = el('section', null, 'qc-file-review');
          const heading = el('h3', t('qc_file_review_sentences'));
          heading.id = 'qc-file-review-' + item.id; review.setAttribute('aria-labelledby', heading.id);
          const list = el('ul', null, 'qc-file-review-lines');
          for (const line of item.reviewLines) list.append(el('li', line));
          review.append(heading, el('p', t('qc_file_review_sentences_hint'), 'hint'), list);
          row.append(review);
        }
        fileList.append(row);
      }
    }
    function addChips(text, item, outside) {
      if (!text) return new Set();
      const parsed = quickParts(text);
      function lineParts(line) {
        const parsed = quickParts(line);
        if (!parsed.error || parsed.error === 'qc_error_item_count') return parsed.parts;
        if (!['qc_error_item_length', 'qc_error_parentheses', 'qc_error_ingredients'].includes(parsed.error)) return [line];
        const pairs = {'(': ')', '（': '）', '[': ']', '{': '}'}, stack = [], spans = [];
        for (let index = 0; index < line.length; index++) {
          const char = line[index];
          if (pairs[char]) stack.push([index, pairs[char]]);
          else if (Object.values(pairs).includes(char)) {
            if (stack.length && stack.at(-1)[1].replace('）', ')') === char.replace('）', ')')) spans.push([stack.pop()[0], index]);
            else stack.length = 0;
          }
        }
        spans.sort((a, b) => a[0] - b[0]);
        const pieces = [];
        let cursor = 0, spanIndex = 0, protectedEnd = -1;
        for (const separator of line.matchAll(/(?<![0-9]),|,(?![0-9])|[;；，|｜\t]|\.\s+/g)) {
          while (spanIndex < spans.length && spans[spanIndex][0] <= separator.index) {
            protectedEnd = Math.max(protectedEnd, spans[spanIndex++][1]);
          }
          if (separator.index > protectedEnd) {pieces.push(line.slice(cursor, separator.index)); cursor = separator.index + separator[0].length;}
        }
        pieces.push(line.slice(cursor));
        const fragments = pieces.filter(piece => piece.trim()).flatMap(piece => {
          const words = piece.trim().split(/\s+/);
          if ([...piece.trim()].length <= 300 || words.length < 2) return [pieces.length > 1 ? piece.trim() : piece];
          // Use code points, matching Python, and protect balanced groups up to
          // 300 characters even inside an oversized or broken outer group.
          const chars = [...words.join(' ')], groupStack = [], groups = new Map();
          for (let index = 0; index < chars.length; index++) {
            const char = chars[index];
            if (pairs[char]) groupStack.push([index, pairs[char]]);
            else if (Object.values(pairs).includes(char)) {
              if (groupStack.length && groupStack.at(-1)[1].replace('）', ')') === char.replace('）', ')')) {
                const [start] = groupStack.pop();
                if (index + 1 - start <= 300) groups.set(start, index + 1);
              } else groupStack.length = 0;
            }
          }
          const units = [];
          for (let start = 0; start < chars.length;) {
            if (chars[start] === ' ') {start++; continue;}
            let end = groups.get(start) ?? start + 1;
            if (!groups.has(start)) {
              while (end < chars.length && chars[end] !== ' ' && !groups.has(end)) end++;
            }
            // Keep a compound name attached to its group when the item fits.
            if (units.length && units.at(-1)[1] === start && end - units.at(-1)[0] <= 300) units.at(-1)[1] = end;
            else units.push([start, end]);
            start = end;
          }
          const chunks = [];
          let chunk = '';
          for (const [start, end] of units) {
            const word = chars.slice(start, end).join('');
            let gap = chunk && start && chars[start - 1] === ' ' ? ' ' : '';
            if (chunk && [...chunk].length + gap.length + end - start > 200) {chunks.push(chunk); chunk = ''; gap = '';}
            chunk += gap + word;
          }
          if (chunk) chunks.push(chunk);
          return chunks;
        });
        return fragments.flatMap(fragment => {
          const part = quickParts(fragment);
          return !part.error || part.error === 'qc_error_item_count' ? part.parts : [fragment];
        });
      }
      // A bad OCR fragment must not trap readable risks in the same chip.
      // The count error already contains every parsed item, ready for removal.
      const values = !parsed.error || parsed.error === 'qc_error_item_count' ? parsed.parts
        : text.split(/\r\n|\n|\r/).filter(line => line.trim()).flatMap(lineParts);
      if (parsed.error) item.notices.push('qc_file_review');
      const valueKey = value => value.trim().toLowerCase();
      const byValue = new Map(draft.chips.map(chip => [valueKey(chip.value), chip]));
      for (const value of values) {
        const key = valueKey(value);
        if (!key) continue;
        let chip = byValue.get(key);
        if (!chip) {chip = {value, sources: []}; draft.chips.push(chip); byValue.set(key, chip);}
        const source = chip.sources.find(source => source.id === item.id);
        if (source) source.outside ||= outside;
        else chip.sources.push({id: item.id, name: item.name, outside});
      }
      return new Set(values.map(valueKey).filter(Boolean));
    }
    async function readFiles() {
      const controls = [fileInput, submit, language,
        ...access.querySelectorAll('button'), ...result.querySelectorAll('button')];
      state.extracting = true; controls.forEach(node => {node.disabled = true;});
      dropzone.setAttribute('aria-disabled', 'true');
      try {
        let item;
        while ((item = draft.files.find(item => item.status === 'queued'))) {
          item.status = 'reading'; renderFiles();
          try {
            const file_b64 = await fileBase64(item.file);
            if (!draft.files.includes(item)) continue;
            if (!file_b64) throw codeError('QC_FILE_INVALID');
            const extension = item.name.match(/\.[^.]*$/)?.[0] || '';
            const filename = [...item.name].length <= 200 ? item.name
              : [...item.name].slice(0, 200 - [...extension].length).join('') + extension;
            const response = await json('/pe/quick-check/extract', 'POST', {filename, file_b64});
            if (!draft.files.includes(item)) continue;
            if (!response.ok) throw codeError(response.code || 'QC_NO_TEXT');
            if (response.kind === 'nib_business_license' && !fields.company.value.trim() && response.company_name) {
              fields.company.value = response.company_name;
            }
            if (!fields.product.value.trim() && response.product_name) fields.product.value = response.product_name;
            if (!category() && qcCategories.includes(response.category) && response.category !== 'other') {
              radios.find(radio => radio.value === response.category).checked = true;
            }
            item.notices = [];
            const ingredientKeys = addChips(response.ingredients_text, item, response.mode === 'full_risk_outside');
            const reviewMode = ['full_no_label', 'ai_labeled'].includes(response.mode);
            item.reviewLines = reviewMode
              ? (response.risk_text || '').split(/\r\n|\n|\r/).map(line => line.trim()).filter(Boolean) : [];
            const riskKeys = reviewMode ? new Set() : addChips(response.risk_text, item, true);
            item.count = ingredientKeys.size;
            item.riskCount = item.reviewLines.length || [...riskKeys].filter(key => !ingredientKeys.has(key)).length;
            if (response.mode === 'full_risk_outside') item.notices.push('qc_file_risk_outside');
            else if (response.risk_text && !reviewMode) item.notices.push('qc_file_risk_note');
            if (response.mode === 'ai_labeled') item.notices.push('qc_file_ai_labeled');
            if (response.truncated) item.notices.push('qc_file_truncated');
            item.notices = [...new Set(item.notices)];
            item.kindKey = response.kind_key; item.status = 'done';
            update(); save();
          } catch (error) {
            item.status = 'error';
            item.error = {QC_FILE_TYPE: 'qc_file_type', QC_FILE_TOO_LARGE: 'qc_file_too_large',
              QC_FILE_INVALID: 'qc_file_invalid', QC_NO_TEXT: 'qc_file_no_text', QC_EXTRACT_BUSY: 'qc_file_busy',
              QC_FILE_TOO_MANY_PAGES: 'qc_file_too_many_pages', QC_TIMEOUT: 'qc_file_timeout',
              RATE_LIMITED: 'qc_file_rate_limited'}[error.code] || (error.status === 429 ? 'qc_file_rate_limited' :
              error.status === 413 ? 'qc_file_too_large' : 'qc_file_error');
          } finally {item.file = null; renderFiles();}
        }
      } finally {
        state.extracting = false; controls.forEach(node => {node.disabled = false;});
        dropzone.setAttribute('aria-disabled', 'false'); update();
      }
    }
    function attachFiles(files) {
      if (state.extracting || state.submitting || !files.length) return;
      fileStatus.textContent = ''; fileStatus.classList.remove('error');
      if (draft.files.length + files.length > 10) {
        fileStatus.textContent = t('qc_file_limit'); fileStatus.classList.add('error'); return;
      }
      for (const file of files) {
        const error = !/\.(jpe?g|png|pdf|docx|xlsx)$/i.test(file.name) ? 'qc_file_type'
          : file.size === 0 ? 'qc_file_invalid' : file.size > 20 * 1024 * 1024 ? 'qc_file_too_large' : '';
        draft.files.push({id: crypto.randomUUID(), name: file.name, file: error ? null : file,
          status: error ? 'error' : 'queued', error});
      }
      renderFiles();
      if (draft.files.some(item => item.status === 'queued')) return readFiles();
    }
    fileInput.addEventListener('change', event => {
      event.stopPropagation();
      const files = Array.from(fileInput.files || []); fileInput.value = '';
      return attachFiles(files);
    });
    dropzone.addEventListener('click', () => {if (!state.extracting && !state.submitting) fileInput.click();});
    dropzone.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {event.preventDefault(); dropzone.click();}
    });
    let dragDepth = 0;
    dropzone.addEventListener('dragenter', event => {
      event.preventDefault(); dragDepth++;
      if (!state.extracting && !state.submitting) dropzone.classList.add('dragging');
    });
    dropzone.addEventListener('dragover', event => {event.preventDefault();});
    dropzone.addEventListener('dragleave', event => {
      event.preventDefault(); if (--dragDepth <= 0) {dragDepth = 0; dropzone.classList.remove('dragging');}
    });
    dropzone.addEventListener('drop', event => {
      event.preventDefault(); event.stopPropagation(); dragDepth = 0; dropzone.classList.remove('dragging');
      return attachFiles(Array.from(event.dataTransfer?.files || []));
    });
    function setError(name, error) {
      boxes[name].classList.toggle('bad', !!error); errors[name].textContent = error;
      if (fields[name]) fields[name].setAttribute('aria-invalid', String(!!error));
      if (name === 'ingredients') dropzone.setAttribute('aria-invalid', String(!!error));
      if (name === 'category') for (const input of [...radios, other]) input.setAttribute('aria-invalid', String(!!error));
    }
    function check() {
      const value = name => fields[name].value.trim(), length = name => [...fields[name].value].length;
      const ingredients = ingredientError();
      const messages = {
        company: !value('company') ? 'qc_error_company' : length('company') > 200 ? 'qc_error_length' : '',
        email: !value('email') ? 'qc_error_email' : length('email') > 254 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value('email')) ? 'qc_error_email_format' : '',
        phone: !value('phone') ? 'qc_error_phone' : length('phone') > 20 || !/^\d{2,3}-\d{3,4}-\d{4}$/.test(value('phone')) ? 'qc_error_phone_format' : '',
        product: !value('product') ? 'qc_error_product' : length('product') > 200 ? 'qc_error_length' : '',
        category: !category() ? 'qc_error_category' : category() === 'other' && !value('category_other') ? 'qc_error_category_other'
          : length('category_other') > 200 ? 'qc_error_length' : '',
        ingredients: ingredients.message,
        consent: consent.checked ? '' : 'qc_error_consent'
      };
      for (const [name, error] of Object.entries(messages)) setError(name, name === 'ingredients' ? error : error ? t(error) : '');
      const first = Object.keys(messages).find(name => messages[name]);
      if (first) {
        const chipRemove = ingredients.chip && chips.children[draft.chips.indexOf(ingredients.chip)]?.querySelectorAll('button')[0];
        (first === 'ingredients' ? chipRemove || dropzone : first === 'category' ? category() === 'other' ? other : radios[0] : fields[first]).focus();
        return false;
      }
      return true;
    }
    phone.addEventListener('input', event => {
      let value = event.target.value.replace(/\D/g, '').slice(0, 11);
      const expression = value.startsWith('02') ? /^(02)(\d{0,4})(\d{0,4}).*/ : /^(\d{0,3})(\d{0,4})(\d{0,4}).*/;
      event.target.value = value.replace(expression, (match, a, b, c) => [a, b, c].filter(Boolean).join('-'));
    });
    form.addEventListener('input', () => {update(); save();}); form.addEventListener('change', () => {update(); save();});
    form.addEventListener('submit', async event => {
      event.preventDefault(); if (state.submitting || state.extracting || !check()) return;
      const request = {category: category(), consent: consent.checked, lang: state.lang};
      for (const name of ['company', 'email', 'phone', 'product', 'category_other']) request[name] = fields[name].value.trim();
      request.ingredients = ingredientText().trim();
      const controls = [...form.querySelectorAll('input, textarea, button'), language,
        ...access.querySelectorAll('button'), ...result.querySelectorAll('button')];
      state.submitting = true; controls.forEach(node => {node.disabled = true;}); dropzone.setAttribute('aria-disabled', 'true');
      submit.textContent = t('qc_submitting'); formStatus.textContent = '';
      try {
        const response = await json('/pe/quick-check', 'POST', request);
        state.quickCheck = {...response, request}; quickResult(result);
        pollQuickMail().catch(() => {});
        result.scrollIntoView({behavior: matchMedia('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth'});
      } catch (error) {
        formStatus.textContent = t(error.status === 429 ? 'qc_error_rate_limit' : error.status === 422 ?
          (Object.hasOwn(state.dictionary[state.lang], error.message) ? error.message : 'qc_error_validation') : 'qc_error_request');
      } finally {state.submitting = false; controls.forEach(node => {node.disabled = false;});
        dropzone.setAttribute('aria-disabled', 'false'); submit.textContent = t('qc_submit');}
    });
    try {
      if (!draft.loaded) {
        const stored = JSON.parse(localStorage.getItem(key) || '{}');
        for (const name of ['company', 'product']) if (typeof stored?.[name] === 'string') draft[name] = stored[name];
        if (Array.isArray(stored?.chips)) draft.chips = stored.chips.filter(chip => typeof chip?.value === 'string' && chip.value.trim())
          .map(chip => ({value: chip.value, sources: (Array.isArray(chip.sources) ? chip.sources : [])
            .filter(source => typeof source?.name === 'string').map(source => ({id: String(source.id || ''),
              name: source.name, outside: source.outside === true}))}));
        if (Array.isArray(stored?.reviewFiles)) draft.files = stored.reviewFiles
          .filter(item => typeof item?.name === 'string' && Array.isArray(item.reviewLines))
          .map(item => {
            const reviewLines = item.reviewLines.filter(line => typeof line === 'string' && line.trim());
            return {id: typeof item.id === 'string' && item.id ? item.id : crypto.randomUUID(), name: item.name,
              reviewLines, riskCount: reviewLines.length, status: 'done',
              count: Number.isInteger(item.count) && item.count > 0 ? item.count : 0,
              kindKey: typeof item.kindKey === 'string' ? item.kindKey : 'qc_kind_other',
              notices: Array.isArray(item.notices) ? item.notices.filter(key =>
                ['qc_file_truncated', 'qc_file_ai_labeled', 'qc_file_review'].includes(key)) : []};
          }).filter(item => item.reviewLines.length || item.notices.includes('qc_file_ai_labeled'));
        // Purge contact details and legacy textarea data from older drafts.
        if (localStorage.getItem(key)) localStorage.setItem(key, JSON.stringify(storedDraft()));
      }
    } catch (_) { /* Ignore malformed drafts. */ }
    draft.loaded = true;
    for (const name of ['company', 'product', 'email', 'phone', 'category_other']) fields[name].value = draft[name] || '';
    for (const radio of radios) radio.checked = draft.category === radio.value;
    update(); renderFiles(); quickResult(result);
  }
  function adminTable(cases, parent) {
    const wrap = el('div', null, 'table-scroll'), table = el('table', null, 'case-table');
    const head = el('thead'), headings = el('tr');
    for (const key of ['company', 'intake_field_nib', 'status', 'recommendation', 'list_missing', 'list_actions',
      'reviewer_priority', 'reviewer_report', 'updated_at']) {
      const th = el('th', t(key)); th.setAttribute('scope', 'col'); headings.append(th);
    }
    head.append(headings); table.append(head);
    const body = el('tbody');
    for (const c of cases) {
      const row = el('tr'); row.addEventListener('click', () => openCase(c.case_id).catch(showError));
      const company = el('td'), link = button('company', () => openCase(c.case_id)); link.textContent = companyName(c);
      link.addEventListener('click', event => event.stopPropagation?.());
      company.append(link, el('small', (c.applicant_accounts || []).join(', '), 'account-id'));
      if (c.duplicate_cases?.length) company.append(el('span', t('duplicate_warning'), 'badge supplement'));
      const status = el('td'); status.append(badge(c.status));
      row.append(company, el('td', c.nib || '—'), status, el('td', t(c.recommendation_key || c.recommendation || 'no_draft')),
        el('td', c.missing_required_count ?? '—'), el('td', c.applicant_action_count ?? '—'),
        el('td', c.priority_count ?? '—'), el('td', t('reviewer_report_' + (c.reviewer_report?.status || 'none'))),
        el('td', PE.formatDate(c.updated_at || c.created_at, state.config.timezone)));
      body.append(row);
    }
    table.append(body); wrap.append(table); parent.append(wrap);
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
    state.uploads = []; state.editor = null; state.documentFilter = 'all'; state.documentGroups = {}; state.intakeExpanded = false;
    message(''); render();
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
    }, '', locked()), button('refresh', reloadCase, '', locked())); main.append(top);
    if (view.waiting) main.append(notice(t('waiting')));
    if (c.submit_requested) main.append(notice(t('submit_requested')));
    if (c.draft_outdated) main.append(notice(t(state.user.role === 'applicant' ? 'resubmit_changed' : 'awaiting_resubmission'), true));
    if (c.status === 'reject') main.append(notice(t('rejected_hint')));
    const title = el('div', null, 'case-heading'), headline = el('div', null, 'case-title');
    headline.append(el('h1', companyName(c)), badge(c.status)); title.append(headline);
    const registration = c.nib || c.intake_check?.company?.filled?.find(row => row.field === 'nib')?.value;
    title.append(el('p', companyPending(c) ? t('company_pending_hint') : registration
      ? t('intake_field_nib') + ' · ' + registration : t('company_registration_pending'), 'muted case-subtitle'));
    main.append(title);
    if (state.user.role === 'applicant') currentStateView(c, main);
    else duplicateView(c, main);
    const supplements = state.user.role === 'applicant' && ((c.supplement_items || []).length || c.status === 'supplement');
    if (supplements) supplementView(c, main, view.canUpload);
    if (c.intake_check && !supplements) intakeCheckView(c, main);
    checklistView(main);
    if (view.canUpload && !supplements) uploadView(main);
    if (c.result) resultView(c.result, main);
    if (view.canDownload && state.user.role !== 'applicant') main.append(button('pdf', () => download('/pe/cases/' + encodeURIComponent(c.case_id) + '/report.pdf?lang=' + state.lang, 'preassess.pdf'), 'primary'));
    if (view.showDraft && c.draft) reviewerView(main);
    documentsView(main);
    if (c.doc_request_history.length) {
      const history = el('section', null, 'card'); history.append(el('h2', t('history')));
      for (const request of c.doc_request_history) {
        history.append(el('h3', t('round') + ' ' + request.round), el('p', request.message)); itemsView(history, request.items);
      }
      main.append(history);
    }
  }
  function currentStateView(c, parent) {
    const card = el('section', null, 'card current-state'); card.append(el('h2', t('current_state')));
    const stages = ['documents', 'analysis', 'intake', 'review', 'final'];
    const current = c.stage || (c.result ? 'final' : c.analysis_pending ? 'analysis' : c.status === 'in_review' ? 'review' : 'documents');
    const steps = el('ol', null, 'case-stages'); steps.setAttribute('aria-label', t('current_state'));
    for (const [i, key] of stages.entries()) {
      const step = el('li', t('stage_' + key), i <= stages.indexOf(current) ? 'reached' : '');
      if (current === key) step.setAttribute('aria-current', 'step');
      steps.append(step);
    }
    card.append(steps, notice(t(current === 'closed' ? 'closed_notice' : 'stage_' + current + '_description')));
    if (c.result) {
      card.append(el('strong', t('result') + ' · ' + t(c.result.verdict)));
      card.append(button('pdf', () => download('/pe/cases/' + encodeURIComponent(c.case_id) + '/report.pdf?lang=' + state.lang, 'preassess.pdf'), 'primary'));
    }
    parent.append(card);
  }
  function supplementView(c, parent, canUpload) {
    const card = el('section', null, 'card supplements'); card.append(el('h2', t('supplement_title')));
    for (const item of c.supplement_items || []) {
      const row = el('div', null, 'supplement-item');
      const description = el('div'); description.append(el('h3', item.label), el('p', intakeActionText(item)));
      const status = el('span', t('supplement_' + item.status), 'file-status ' + item.status);
      const input = el('input'); input.type = 'file'; input.multiple = true; input.hidden = true;
      const type = el('select');
      type.setAttribute('aria-label', t('intake_mail_required'));
      for (const kind of item.acceptable_doc_types || []) {
        const option = el('option', PE.docLabel(kind, (state.config.doc_types || {})[state.lang] || {}, t('other')));
        option.value = kind; type.append(option);
      }
      type.value = item.doc_type;
      input.accept = '.pdf,.png,.jpg,.jpeg,.webp,.docx,.xlsx,.csv,.txt,.hwp,.mp4,.mov,.webm,.m4v';
      input.setAttribute('aria-label', t('supplement_upload') + ': ' + item.label);
      input.addEventListener('change', () => {
        startUploads(Array.from(input.files), item.acceptable_doc_types?.length ? {...item, doc_type: type.value} : item);
        input.value = '';
      });
      row.append(description, status);
      if (canUpload && item.active && item.acceptable_doc_types?.length) row.append(type);
      if (canUpload && item.active) row.append(input, button('supplement_upload', () => input.click(), '', locked()));
      card.append(row);
    }
    if (canUpload) uploadView(card, true);
    card.append(el('p', t('intake_notice_' + intakeNoticeStatus(c)), 'muted supplement-notice'));
    parent.append(card);
  }
  function duplicateView(c, parent) {
    if (c.closure) parent.append(notice(t('closed') + ' · ' + c.closure.reason));
    if (state.user.role === 'admin' && c.can_reopen_duplicate) {
      const restore = el('section', null, 'card');
      const reason = field(restore, 'duplicate_reopen_reason', '', 'textarea'); reason.maxLength = 1000;
      restore.append(button('reopen_duplicate', async () => {
        if (!reason.value.trim()) throw codeError('REASON_REQUIRED');
        state.loading = true;
        try {
          await json('/pe/cases/' + encodeURIComponent(c.case_id) + '/reopen-duplicate', 'POST', {reason: reason.value.trim()});
          await reloadCase();
        } finally {state.loading = false; render();}
      }, '', locked()));
      parent.append(restore);
    }
    if (!c.duplicate_cases?.length) return;
    const card = el('section', null, 'card duplicate-warning'); card.append(el('h2', t('duplicate_warning')));
    for (const other of c.duplicate_cases) {
      const link = el(other.can_open === false ? 'span' : 'a', (other.company_name || t('company_pending_short')) + ' · ' + other.case_id);
      if (other.can_open !== false) link.href = other.href;
      card.append(link);
    }
    if (PE.activeCase(c) && c.can_close_duplicate !== false) {
      const reason = field(card, 'duplicate_close_reason', '', 'textarea'); reason.maxLength = 1000;
      card.append(button('close_duplicate', async () => {
        if (!reason.value.trim()) throw codeError('REASON_REQUIRED');
        state.loading = true;
        try {
          await json('/pe/cases/' + encodeURIComponent(c.case_id) + '/close-duplicate', 'POST', {reason: reason.value.trim()});
          await reloadCase();
        } finally {state.loading = false; render();}
      }, 'danger', locked()));
    }
    parent.append(card);
  }
  function intakeNoticeStatus(c) {
    const status = c.intake_notice?.status;
    return ['sent', 'failed', 'skipped_no_smtp', 'skipped_no_email', 'skipped_finalized'].includes(status)
      ? status : 'pending';
  }
  function intakeCheckView(c, parent) {
    const check = c.intake_check, card = el('section', null, 'card intake-check');
    const details = el('details', null, 'intake-details');
    details.open = state.intakeExpanded;
    details.addEventListener('toggle', () => {state.intakeExpanded = details.open;});
    details.append(el('summary', t('intake_details')));
    card.append(el('h2', t('intake_title')), notice(t(check.ok ? 'intake_received' : 'intake_supplement'), !check.ok));
    const status = c.intake_notice?.status;
    const statusKey = intakeNoticeStatus(c);
    card.append(notice(t('intake_notice_' + statusKey),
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
      details.append(el('h3', t(title)));
      const list = el(ordered ? 'ol' : 'ul');
      for (const value of values) list.append(el('li', value));
      if (!values.length) list.append(el('li', t('intake_none')));
      details.append(list);
    }
    const documentLabel = row => row.doc_type === 'factory_registration' ? t('production_facility_evidence') : row.label;
    rows('files', check.documents.map(d => d.filename + ' · ' + documentLabel(d) + ' · ' + d.status_label));
    rows('intake_company', [
      ...check.company.filled.map(row => row.label + ': ' + row.value + ' · ' + t('intake_filled')),
      ...check.company.empty.map(row => row.label + ' · ' + t('intake_empty'))]);
    for (const group of check.materials.groups || []) details.append(el('p', t('material_group_' + group.key) + ' · ' + group.count));
    const groupName = row => row.group ? t('material_group_' + row.group) + ' · ' : '';
    const evidenceStatus = row => {
      if (row.certificate_linked) return t('intake_certificate_linked').replace('{numbers}', row.certificate_numbers.join(', '));
      if (row.own_product || row.group === 'processing_aid' || row.reason_codes?.includes('staff_review')) return t('intake_mail_staff');
      if (row.reason_codes?.includes('origin_missing')) return t('intake_reason_origin_missing');
      if (row.evidence_tier === 'source_documents' || row.reason_codes?.includes('source_documents_missing')) return t('intake_reason_source_documents_missing');
      if (row.evidence_tier === 'none') return t('material_evidence_none');
      return t('intake_reason_certificate_missing');
    };
    rows('intake_registered', check.materials.registered.map(row => groupName(row) + row.name + ' · ' + evidenceStatus(row)));
    rows('intake_confirmation', check.materials.needs_confirmation.map(row => {
      const certificate = evidenceStatus(row);
      const reasons = (row.reasons || []).filter(reason => reason !== certificate);
      return groupName(row) + (row.name == null || row.name === '' ? t('empty_value') : row.name) + ' · ' + certificate +
        (row.certificate_issuers?.length ? ' · ' + row.certificate_issuers.join(' · ') : '') +
        (reasons.length ? ' · ' + reasons.join(' · ') : '');
    }));
    if (check.materials.reviewer_confirmation_count) {
      details.append(el('p', t('intake_reviewer_values').replace('{count}', check.materials.reviewer_confirmation_count)));
    }
    rows('intake_missing', check.missing.map(documentLabel));
    if (state.user.role !== 'applicant' || !c.supplement_items?.length) rows('intake_actions', check.actions.map(intakeActionText), true);
    card.append(details);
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
  function documentState(doc) {
    // Reading/attachment facts only; never use analysis or halal verdict fields.
    return ['recognized', 'unrecognized', 'unreadable', 'failed', 'pending', 'attached', 'unsupported', 'duplicate'].includes(doc.status)
      ? doc.status : doc.analysis_pending ? 'pending' : doc.recognized ? 'recognized' : 'unrecognized';
  }
  function documentStatus(doc) {
    const status = documentState(doc);
    return t(status === 'pending' ? 'file_pending' : status === 'unsupported' ? 'file_unsupported' : 'intake_doc_' + status);
  }
  function documentChip(doc) {
    return el('span', documentStatus(doc), 'file-status ' + documentState(doc));
  }
  function documentsView(parent) {
    const c = state.selected, labels = (state.config.doc_types || {})[state.lang] || {};
    const card = el('section', null, 'card document-files'); card.append(el('h2', t('files')));
    const counts = {recognized: 0, unrecognized: 0, pending: 0, attached: 0, unsupported: 0, unreadable: 0, failed: 0, duplicate: 0};
    for (const doc of c.documents) counts[documentState(doc)]++;
    let summary = t('files_summary').replace('{total}', c.documents.length)
      .replace('{recognized}', counts.recognized).replace('{unrecognized}', counts.unrecognized).replace('{pending}', counts.pending);
    for (const status of ['attached', 'unsupported', 'unreadable', 'failed', 'duplicate']) {
      if (counts[status]) summary += ' · ' + t('files_count_' + status).replace('{count}', counts[status]);
    }
    const toolbar = el('div', null, 'file-toolbar'), total = el('p', summary, 'file-summary');
    total.setAttribute('role', 'status');
    const filters = el('div', null, 'file-filters'); filters.setAttribute('role', 'group');
    filters.setAttribute('aria-label', t('files_filter'));
    const groups = el('div', null, 'file-groups'); groups.id = 'document-groups';
    const filterButtons = [];
    for (const [value, label] of [['all', 'files_filter_all'], ['unrecognized', 'files_filter_unrecognized']]) {
      const filter = button(label, () => {state.documentFilter = value; renderGroups();}, 'filter-chip');
      filter.setAttribute('aria-controls', groups.id); filterButtons.push([value, filter]); filters.append(filter);
    }
    toolbar.append(total, filters); card.append(toolbar, groups);
    function renderGroups() {
      for (const [value, filter] of filterButtons) filter.setAttribute('aria-pressed', String(state.documentFilter === value));
      groups.replaceChildren();
      const byType = new Map();
      for (const doc of c.documents) {
        const status = documentState(doc);
        if (state.documentFilter === 'unrecognized' && status !== 'unrecognized') continue;
        const type = ['pending', 'unrecognized'].includes(status) ? 'status:' + status
          : Object.hasOwn(labels, doc.doc_type) && doc.doc_type !== 'other' ? doc.doc_type : 'other';
        if (!byType.has(type)) byType.set(type, []);
        byType.get(type).push(doc);
      }
      const order = [...new Set([...(c.required_doc_types || []), ...Object.keys(labels)])].filter(type => type !== 'other');
      order.push('other', 'status:pending', 'status:unrecognized');
      for (const type of order) {
        const docs = byType.get(type); if (!docs) continue;
        const unrecognized = type === 'status:unrecognized', pending = type === 'status:pending';
        const group = el('details', null, 'file-group' + (unrecognized ? ' needs-attention' : pending ? ' analyzing' : ''));
        group.open = unrecognized || (Object.hasOwn(state.documentGroups, type) ? state.documentGroups[type] : docs.length <= 6);
        group.addEventListener('toggle', () => {state.documentGroups[type] = group.open;});
        const heading = el('summary'), count = el('span', docs.length, 'file-count');
        count.setAttribute('aria-label', t('files_group_count').replace('{count}', docs.length));
        heading.append(el('span', pending ? t('file_pending') : unrecognized ? t('other') + ' · ' + t('files_unrecognized')
          : PE.docLabel(type, labels, t('other')),
          'file-group-name'), count);
        group.append(heading);
        for (const doc of docs) {
          const row = el('div', null, 'file'), filename = doc.filename || t('file_unnamed');
          const extension = el('span', (/\.([a-z0-9]{1,8})$/i.exec(filename) || [null, 'FILE'])[1].toUpperCase(), 'file-extension');
          extension.setAttribute('aria-hidden', 'true');
          const name = el('span', filename, 'file-name'); name.title = filename;
          const preview = button('preview', () => download('/documents/' + encodeURIComponent(doc.document_id) + '/file', filename, true),
            'file-preview', !doc.has_file);
          const icon = el('span', '↗', 'file-preview-icon'); icon.setAttribute('aria-hidden', 'true');
          preview.replaceChildren(el('span', t('file_preview_label'), 'file-preview-label'), icon);
          preview.title = doc.has_file ? t('preview') : t('file_preview_unavailable');
          preview.setAttribute('aria-label', preview.title + ': ' + filename);
          row.append(extension, name, documentChip(doc), preview);
          if (doc.identity_check) row.append(el('span', t('nib_check_required'), 'muted file-note'));
          if (documentState(doc) === 'failed' && ['applicant', 'auditor', 'admin'].includes(state.user.role) &&
              PE.activeCase(c)) {
            row.append(button('reprocess', async () => {
              await api('/pe/cases/' + c.case_id + '/documents/' + doc.document_id + '/reprocess', 'POST');
              await reloadCase();
            }, 'file-reprocess'));
          }
          group.append(row);
        }
        groups.append(group);
      }
      if (!byType.size) groups.append(el('p', t(state.documentFilter === 'unrecognized' ? 'files_no_unrecognized' : 'no_files'), 'muted'));
    }
    renderGroups(); parent.append(card);
  }
  function checklistView(parent) {
    const c = state.selected, card = el('section', null, 'card document-checklist');
    const facility = c.facility_evidence;
    const alternative = type => type === 'factory_registration' && facility?.status === 'alternative';
    const submittedType = type => type === 'factory_registration' && facility ? facility.status === 'submitted'
      : c.documents.some(doc => doc.doc_type === type || (doc.auxiliary_doc_types || []).includes(type));
    const needs = PE.supplementTypes(c);
    const types = [...new Set([...(c.required_doc_types || []), ...needs.keys()])];
    const submitted = types.filter(type => alternative(type) || submittedType(type)).length;
    const heading = el('div', null, 'checklist-heading');
    const progressText = t('checklist_progress').replace('{count}', submitted).replace('{total}', types.length);
    heading.append(el('h2', t('document_checklist')), el('span', progressText, 'checklist-count'));
    const progress = el('progress'); progress.max = types.length || 1; progress.value = submitted;
    progress.setAttribute('aria-label', progressText); card.append(heading, progress);
    const list = el('ul'), labels = (state.config.doc_types || {})[state.lang] || {};
    for (const type of types) {
      const docs = c.documents.filter(d => d.doc_type === type || (d.auxiliary_doc_types || []).includes(type));
      const row = el('li');
      const statuses = el('span', null, 'checklist-statuses');
      statuses.append(el('span', alternative(type) ? t('checklist_alternative')
        : submittedType(type) ? '✓ ' + t('checklist_submitted') : t('checklist_missing'),
        'submission-chip ' + (alternative(type) ? 'alternative' : submittedType(type) ? 'submitted' : 'missing')));
      if (needs.has(type)) statuses.append(el('span', t('checklist_supplement').replace('{count}', needs.get(type)), 'submission-chip missing'));
      const seen = new Set();
      for (const doc of docs) {
        const status = documentState(doc);
        if (!seen.has(status)) {statuses.append(documentChip(doc)); seen.add(status);}
      }
      row.append(el('strong', PE.docLabel(type, labels, t('other'))), statuses);
      if (type === 'factory_registration') row.append(el('p', t('production_facility_requirement'), 'muted facility-requirement'));
      list.append(row);
    }
    card.append(list); parent.append(card);
  }
  function uploadView(parent, supplement = false) {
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
    const uploads = el('div', null, 'upload-progress'); uploads.id = 'upload-progress';
    card.append(notice(t('upload_hint')), drop, uploads); renderUploads(uploads);
    const status = el('p', state.submitting ? t('analysis') : '', 'muted'); status.id = 'analysis-status'; card.append(status);
    // Click once even while the upload task is running; submit awaits that task.
    card.append(button(supplement ? 'submit_supplement' : PE.statusView(state.selected.status, state.user.role, state.selected).submitKey,
      submit, 'primary', state.submitting || supplement && (!!state.uploadTask || state.selected.analysis_pending || state.selected.submit_requested)));
    if (supplement && state.selected.analysis_pending) card.append(notice(t('supplement_wait_analysis')));
    parent.append(card);
  }
  function overallUploadProgress() {
    return state.uploads.reduce((total, item) => total + item.progress, 0) / state.uploads.length;
  }
  function renderUploads(parent = $('upload-progress')) {
    if (!parent) return;
    const expanded = !!$('upload-details')?.open;
    parent.replaceChildren();
    if (!state.uploads.length) return;
    const active = state.uploads.filter(item => ['queued', 'uploading'].includes(item.status));
    const completed = state.uploads.filter(item => item.status === 'uploaded').length;
    const failed = state.uploads.filter(item => item.status === 'failed');
    let text = t(active.length ? 'uploads_progress' : 'uploads_complete')
      .replace('{count}', completed).replace('{total}', state.uploads.length);
    if (failed.length) text += ' · ' + t('uploads_failed').replace('{count}', failed.length);
    const summary = el('p', text, 'upload-summary' + (active.length ? '' : ' muted'));
    summary.setAttribute('role', 'status'); parent.append(summary);
    if (active.length) {
      const progress = el('progress'); progress.id = 'upload-total'; progress.max = 100;
      progress.value = overallUploadProgress(); progress.setAttribute('aria-label', t('uploads_overall_progress'));
      parent.append(progress);
    }
    for (const item of failed) {
      const row = el('div', null, 'upload-row failed');
      const retry = button('upload_retry', () => retryUploads(item), '', locked());
      retry.setAttribute('aria-label', t('upload_retry') + ': ' + item.file.name);
      row.append(el('span', item.file.name, 'upload-name'), el('small', t('failed')), retry); parent.append(row);
    }
    if (active.length) {
      const details = el('details', null, 'upload-details'); details.id = 'upload-details'; details.open = expanded;
      details.append(el('summary', t('uploads_details')));
      for (const item of active) {
        const i = state.uploads.indexOf(item), row = el('div', null, 'upload-row');
        const progress = el('progress'); progress.id = 'upload-' + i; progress.max = 100; progress.value = item.progress;
        progress.setAttribute('aria-label', item.file.name);
        const status = el('small', t(item.status) + ' ' + Math.round(item.progress) + '%'); status.id = 'upload-status-' + i;
        row.append(el('span', item.file.name, 'upload-name'), progress, status); details.append(row);
      }
      parent.append(details);
    }
  }
  function updateUpload(item, status, progress) {
    const changed = item.status !== status;
    item.status = status; item.progress = progress;
    if (changed) {renderUploads(); return;}
    const i = state.uploads.indexOf(item);
    if ($('upload-' + i)) $('upload-' + i).value = progress;
    if ($('upload-status-' + i)) $('upload-status-' + i).textContent = t(status) + ' ' + Math.round(progress) + '%';
    if ($('upload-total')) $('upload-total').value = overallUploadProgress();
  }
  function fileBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(',')[1]);
      reader.onerror = () => reject(codeError('UPLOAD_FAILED')); reader.readAsDataURL(file);
    });
  }
  function xhrUpload(path, body, item, archive, signal) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest(); xhr.open('POST', path); xhr.timeout = archive ? 1800000 : 120000;
      xhr.setRequestHeader('Content-Type', 'application/json'); xhr.setRequestHeader('Authorization', 'Bearer ' + state.token);
      const abort = () => xhr.abort(); signal.addEventListener('abort', abort, {once: true});
      xhr.onloadend = () => signal.removeEventListener('abort', abort);
      xhr.upload.onprogress = event => {if (event.lengthComputable) updateUpload(item, 'uploading', 95 * event.loaded / event.total);};
      xhr.onerror = () => reject(codeError('NETWORK')); xhr.ontimeout = () => reject(codeError('TIMEOUT'));
      xhr.onabort = () => reject(new DOMException('Aborted', 'AbortError'));
      xhr.onload = () => {
        if (xhr.status < 200 || xhr.status >= 300) {
          let data = {}; try {data = JSON.parse(xhr.responseText);} catch (_) { /* HTTP failure. */ }
          reject(httpError(xhr.status, data, 'UPLOAD_FAILED')); return;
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
      if (signal.aborted) {reject(new DOMException('Aborted', 'AbortError')); return;}
      xhr.send(JSON.stringify(body));
    });
  }
  async function uploadWithRetry(path, body, item, archive) {
    const signal = state.controller.signal;
    for (let attempt = 0; ; attempt++) {
      try {return await xhrUpload(path, body, item, archive, signal);}
      catch (error) {
        if (signal.aborted || error.status !== 429 || error.code !== 'BUSY' || attempt >= 5) throw error;
        await new Promise((resolve, reject) => {
          const abort = () => {clearTimeout(timer); reject(new DOMException('Aborted', 'AbortError'));};
          const timer = setTimeout(() => {signal.removeEventListener('abort', abort); resolve();},
            (error.retryAfter ?? 5) * 1000);
          signal.addEventListener('abort', abort, {once: true});
          if (signal.aborted) abort();
        });
      }
    }
  }
  async function runUploads(items) {
    const cid = encodeURIComponent(state.selected.case_id);
    for (const item of items) {
      try {
        if (item.file.size > uploadMaxMb() * 1024 * 1024) throw codeError('TOO_LARGE');
        updateUpload(item, 'uploading', 0);
        const b64 = await fileBase64(item.file), archive = /\.(zip|rar|7z)$/i.test(item.file.name);
        await uploadWithRetry('/cases/' + cid + (archive ? '/intake-zip-stream' : '/documents'), archive ? {zip_b64: b64} :
          {filename: item.file.webkitRelativePath || item.file.name, file_b64: b64, upload_id: item.id,
            ...(item.purpose ? {doc_type: item.purpose.doc_type, supplement_item_id: item.purpose.item_id} : {})}, item, archive);
        updateUpload(item, 'uploaded', 100);
      } catch (error) {updateUpload(item, 'failed', item.progress); showError(error);}
    }
  }
  function startUploads(files, purpose = null) {
    if (locked() || !files.length) return;
    if (purpose && files.some(file => /\.(zip|rar|7z)$/i.test(file.name))) {showError(codeError('UPLOAD_FAILED', t('supplement_individual_files'))); return;}
    const items = files.map(file => ({file, purpose, status: 'queued', progress: 0, id: crypto.randomUUID()}));
    state.uploads.push(...items); beginUploads(items);
  }
  function retryUploads(item) {if (!locked() && item.status === 'failed') beginUploads([item]);}
  function beginUploads(items) {
    for (const item of items) {item.status = 'queued'; item.progress = 0;}
    state.uploadTask = runUploads(items).finally(async () => {
      state.uploadTask = null; try {await reloadCase();} catch (error) {showError(error); render();}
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
      state.submitRequestId ||= Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
      const receipt = await json('/pe/cases/' + cid + '/submit', 'POST', {lang: state.lang, request_id: state.submitRequestId});
      state.submitRequestId = null;
      state.uploads = [];
      state.selected.submit_requested = !!receipt.submit_requested;
      // The server has acknowledged the request even if this follow-up read expires.
      try {await reloadCase();} catch (_) {}
      message(t(receipt.submit_requested ? 'submit_requested' :
        state.selected.intake_check?.ok === false ? 'intake_resubmit' : 'waiting'));
    } catch (error) {showError(error);} finally {state.submitting = false; render();}
  }
  function reviewerView(parent) {
    const c = state.selected, draft = c.draft, card = el('section', null, 'card');
    card.append(el('span', t('ai_draft'), 'badge ai'), el('p', t('draft_hint'), 'muted'),
      el('h2', t('recommendation') + ' · ' + t(draft.recommendation_key || draft.recommendation)));
    const report = c.reviewer_report;
    const mailStatus = el('div', null, 'reviewer-mail');
    mailStatus.append(el('strong', t('reviewer_report')), el('p', t('reviewer_report_' + (report?.status || 'none'))));
    if (report?.at) mailStatus.append(el('small', PE.formatDate(report.at, state.config.timezone)));
    if (c.status !== 'closed') mailStatus.append(button('reviewer_report_resend', async () => {
      state.loading = true; render();
      try {await json('/pe/cases/' + encodeURIComponent(c.case_id) + '/reviewer-report/resend', 'POST'); await reloadCase();}
      finally {state.loading = false; render();}
    }, '', locked() || ['queued', 'sending'].includes(report?.status)));
    card.append(mailStatus);
    const grid = el('div', null, 'grid assessment-grid');
    for (const key of PE.sections) {
      const section = draft.sections[key], part = el('section', null, 'card');
      part.append(el('h3', t(key)), badge(section.verdict));
      const list = el('ul');
      for (const ground of section.grounds) {
        const item = el('li', (ground.text_by_lang || {})[state.lang] || ground.text || ground.code);
        if (ground.param_key && ground.filename) item.append(el('p', ground.filename));
        if (ground.param_key && ground.reason_text) item.append(el('p', ground.reason_text));
        if (ground.param_key && typeof ground.evidence === 'string') item.append(el('p', ground.evidence));
        if (ground.review_restrictions?.length) {
          item.append(el('p', [ground.name, ground.filename].filter(Boolean).join(' · ')));
          for (const evidence of ground.evidence || []) item.append(el('p', evidence));
        }
        list.append(item);
      }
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
            const status = material.preassessment_verdict ? t('preassessment_' + material.preassessment_verdict)
              : material.status ? t('material_status_' + material.status)
              : (material.needs_confirmation ? t('needs_confirmation') : 'PASS');
            const row = el('li', (material.name || material.value) + ' · ' + status);
            if (material.review_restrictions?.length) row.append(el('span', t('processing_aid_alcohol_review'), 'badge'));
            if (material.evidence_tier) row.append(el('span', t('material_evidence_' + material.evidence_tier), 'badge'));
            for (const reason of material.risk_reasons || []) row.append(el('span', t('risk_' + reason), 'badge'));
            for (const number of material.certificate_numbers || []) row.append(el('span', number, 'badge'));
            for (const cert of material.certificates || []) row.append(el('p', cert.issuer + ' · ' + cert.filename));
            if ((material.original_names || []).length > 1) row.append(el('p', t('original_names') + ': ' + material.original_names.join(' / ')));
            const files = [...new Set((material.sources || []).map(source => source.filename))];
            for (const filename of files) row.append(el('p', filename));
            const origins = [...new Set((material.sources || []).map(source => source.material_type).filter(Boolean))];
            for (const origin of origins) row.append(el('p', origin));
            for (const maker of [...new Set([material.manufacturer, material.supplier].filter(Boolean))]) row.append(el('p', maker));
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
        for (const [field, title] of [['risk_keywords', 'risk_keywords'], ['negative_declarations', 'negative_declarations'],
                                     ['context_exclusions', 'context_exclusions']]) {
          if (!(section[field] || []).length) continue;
          part.append(el('h3', t(title)));
          const list = el('ul', null, field);
          for (const finding of section[field]) {
            const row = el('li', (finding.name || finding.declaration) + ' · ' + finding.filename);
            if (finding.disposition) row.append(el('span', t('keyword_' + finding.disposition), 'badge'));
            if (finding.review_restrictions?.length) row.append(el('span', t('processing_aid_alcohol_review'), 'badge'));
            if (finding.reason) row.append(el('p', t('context_' + finding.reason)));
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
            measurement.param_key + ' · ' + (measurement.value == null ? t('empty_value') : measurement.value) + ' ' + (measurement.unit || '') +
            ' · ' + (measurement.filename || '') + ' · ' + (measurement.reason_text || measurement.verdict || '') + ' · ' + (measurement.evidence || '')));
          part.append(details);
        }
      }
      grid.append(part);
    }
    card.append(grid, button('draft_pdf', () => download('/pe/cases/' + encodeURIComponent(c.case_id) + '/report.pdf?lang=' + state.lang, 'draft.pdf', true)));
    if (!c.result && c.can_finalize && !c.draft_outdated && !c.review_outdated && !c.analysis_pending) {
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
    const quick = !state.user && !state.auth;
    document.body?.classList.toggle('qc', quick);
    $('header').className = ''; $('main').className = '';
    if (!state.user) {if (quick) quickCheckView(); else authView(); return;}
    if (!state.config.reviewer_configured) $('main').append(notice(t('reviewer_missing'), true));
    if (!['applicant', 'auditor', 'admin'].includes(state.user.role)) {$('main').append(notice(t('no_permission'), true)); return;}
    if (state.selected) detailView(); else listView();
  }
  window.addEventListener('beforeunload', event => {if (locked()) {event.preventDefault(); event.returnValue = '';}});
  try {
    [state.config, state.dictionary] = await Promise.all([json('/pe/config').catch(() => ({})), json('/pre/i18n.json')]);
    state.config ||= {};
    if (!Object.hasOwn(state.dictionary, state.lang)) state.lang = state.config.default_lang || 'ko';
    if (state.token) {
      try {state.user = await json('/auth/me');} catch (_) {state.token = null; sessionStorage.removeItem('pe.token');}
    }
    if (state.user && ['applicant', 'auditor', 'admin'].includes(state.user.role)) {
      await loadList();
      const target = typeof location !== 'undefined' ? new URLSearchParams(location.search).get('case') : null;
      if (target) await openCase(target).catch(showError);
    } else render();
    setInterval(async () => {
      if (!state.user && !state.auth && !locked()) {await pollQuickMail().catch(() => {}); return;}
      if (!state.user || !state.selected || locked()) return;
      const applicantPending = state.user.role === 'applicant' &&
        (state.selected.status === 'in_review' || state.selected.analysis_pending);
      const reviewerPending = ['auditor', 'admin'].includes(state.user.role) && (state.selected.analysis_pending ||
        ['queued', 'sending'].includes(state.selected.reviewer_report?.status) ||
        state.selected.intake_check && !state.selected.result && (!state.selected.intake_notice ||
          ['queued', 'sending'].includes(state.selected.intake_notice.status)));
      if (!applicantPending && !reviewerPending) return;
      try {
        const id = state.selected.case_id, updated = await json(detailPath(id));
        if (!locked() && state.selected?.case_id === id && (state.selected.analysis_pending ||
            state.selected.status !== updated.status || state.selected.company_name !== updated.company_name ||
            state.selected.draft_outdated !== updated.draft_outdated ||
            state.selected.intake_notice?.status !== updated.intake_notice?.status ||
            state.selected.reviewer_report?.event_id !== updated.reviewer_report?.event_id ||
            state.selected.intake_notice?.event_id !== updated.intake_notice?.event_id)) {
          state.selected = updated; render();
        }
      } catch (error) {showError(error);}
    }, 10000);
  } catch (error) {message(error.message);}
})();
