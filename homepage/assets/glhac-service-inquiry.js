/* Public service inquiries use the same anonymous contract as /board/. */
(function () {
  'use strict';
  var form = document.querySelector('[data-board-category="service-inquiry"]');
  if (!form) return;
  var API_BASE = (window.GLHAC_API_BASE || 'https://glhac.co.kr').replace(/\/+$/, '');
  var CATEGORY = '물류·포장·프로세스 문의';
  var TYPES = {transport: '운송(유통)', storage: '창고(보관)', packaging: '포장', process: '프로세스(가공)', other: '기타'};
  var dictionary = JSON.parse(document.getElementById('i18n').textContent);
  var submit = form.querySelector('[type="submit"]');
  var status = document.getElementById('service-inquiry-status');
  var message = status.querySelector('[data-inquiry-message]');
  var receipt = status.querySelector('[data-inquiry-receipt]');
  var number = status.querySelector('[data-inquiry-post-number]');
  var guidance = status.querySelector('[data-inquiry-guidance]');
  var board = status.querySelector('[data-inquiry-board]');
  var pending = false;

  function value(name) { return form.elements.namedItem(name).value.trim(); }
  function text(key) {
    return dictionary[key][document.documentElement.lang] || dictionary[key].ko;
  }
  function token() {
    try { return localStorage.getItem('glhac_home_token') || ''; } catch (error) { return ''; }
  }
  function urlRef() {
    // Match /board/: only the current URL, never a saved referral.
    var match = location.search.match(/[?&]ref=([A-Za-z0-9\-]+)/);
    return match ? match[1].toUpperCase() : null;
  }
  function show(key, postNumber) {
    message.setAttribute('data-i18n', key);
    message.textContent = text(key);
    number.textContent = postNumber || '';
    receipt.hidden = guidance.hidden = !postNumber;
    board.hidden = !postNumber && key !== 'inquiry_unconfirmed';
    board.href = '/board/' + (urlRef() ? '?ref=' + encodeURIComponent(urlRef()) : '');
    status.hidden = false;
    if (key !== 'inquiry_sending') status.focus();
  }
  function remember(id, title) {
    // Store exactly the metadata /board/ reads, never contact details or passwords.
    try {
      var recent = JSON.parse(localStorage.getItem('glhac_my_posts') || '[]');
      if (!Array.isArray(recent)) recent = [];
      recent.unshift({id: id, title: title, at: new Date().toISOString().slice(0, 10)});
      localStorage.setItem('glhac_my_posts', JSON.stringify(recent.slice(0, 10)));
    } catch (error) {}
  }
  function passwordUsesContact(password, contact) {
    var pw = password.trim(), digits = contact.replace(/[^0-9]/g, '');
    if (pw.toLowerCase() === contact.toLowerCase()) return true;
    var runs = pw.match(/\d+/g) || [];
    var compact = pw.replace(/[\s\-./_]/g, '');
    if (/^\d+$/.test(compact)) runs.push(compact);
    return runs.some(function (run) {
      for (var index = 0; index + 4 <= run.length; index++) {
        if (digits.indexOf(run.slice(index, index + 4)) !== -1) return true;
      }
      return false;
    });
  }

  form.addEventListener('submit', async function (event) {
    event.preventDefault();
    if (pending || !form.reportValidity()) return;
    var password = form.elements.namedItem('password').value;
    if (!value('f1') || !value('f2') || !TYPES[value('f5')] || value('f8').length < 10
        || !/^\d{7,15}$/.test(value('f4').replace(/[^0-9]/g, ''))) {
      show('inquiry_invalid');
      return;
    }
    if (password.length < 6 || password.length > 40 || passwordUsesContact(password, value('f4'))) {
      show('inquiry_password_error');
      return;
    }
    var payload = {
      title: '[' + CATEGORY + '] ' + value('f1'),
      body: ['분류: ' + CATEGORY, '회사명: ' + value('f1'), '담당자 이름: ' + value('f2'),
        '이메일: ' + value('f3'), '전화번호: ' + value('f4'), '인증 분야: ' + TYPES[value('f5')],
        '사업장 수·위치: ' + (value('f6') || '-'), '취급 품목: ' + (value('f7') || '-'),
        '문의 내용:\n' + value('f8')].join('\n'),
      author_name: value('f2'),
      contact: value('f4'),
      password: password,
      ref: urlRef()
    };
    pending = true;
    submit.disabled = true;
    form.setAttribute('aria-busy', 'true');
    show('inquiry_sending');
    try {
      var headers = {'Content-Type': 'application/json'};
      var savedToken = token();
      if (savedToken) headers.Authorization = 'Bearer ' + savedToken;
      var response = await fetch(API_BASE + '/board/posts', {
        method: 'POST', headers: headers, body: JSON.stringify(payload)
      });
      var result = await response.json().catch(function () { return {}; });
      if (!response.ok) {
        show(response.status === 429 ? 'inquiry_rate_limit'
          : response.status === 422 ? 'inquiry_invalid' : 'inquiry_failed');
        return;
      }
      var postNumber = result.post_no || result.post_id;
      if (typeof postNumber !== 'string' || !postNumber) {
        show('inquiry_unconfirmed');
        return;
      }
      remember(postNumber, payload.title);
      form.reset();
      show('inquiry_success', postNumber);
    } catch (error) {
      // A lost response may follow a successful write: ask users to check the board first.
      show('inquiry_unconfirmed');
    } finally {
      pending = false;
      submit.disabled = false;
      form.removeAttribute('aria-busy');
    }
  });
  submit.disabled = false;
})();
