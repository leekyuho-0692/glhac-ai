/* GL HAC 하위 페이지 공통 스크립트: 언어 전환(KO/EN/ID), 모바일 메뉴, 탭, 서류 필터, 사진 확대 */
(function () {
  var KEY = 'glhac-lang'; // ※ 홈 화면이 쓰는 언어 저장 키와 같게 맞춰 주세요
  var D = {};
  try { D = JSON.parse(document.getElementById('i18n').textContent); } catch (e) {}
  function pick(v, l) { if (!v) return null; var s = v[l]; if (s === null || s === undefined || s === '') s = v.id || v.ko; return s; }
  function current() {
    var q = new URLSearchParams(location.search).get('lang');
    if (q && /^(ko|en|id)$/.test(q)) return q;
    try { return localStorage.getItem(KEY) || 'ko'; } catch (e) { return 'ko'; }
  }
  function apply(l) {
    document.documentElement.lang = l;
    document.querySelectorAll('[data-i18n]').forEach(function (el) { var s = pick(D[el.getAttribute('data-i18n')], l); if (s !== null) el.textContent = s; });
    document.querySelectorAll('[data-i18n-alt]').forEach(function (el) { var s = pick(D[el.getAttribute('data-i18n-alt')], l); if (s) el.alt = s; });
    document.querySelectorAll('[data-src-' + l + ']').forEach(function (el) { el.src = el.getAttribute('data-src-' + l); });
    document.querySelectorAll('[data-srcset-' + l + ']').forEach(function (el) { el.srcset = el.getAttribute('data-srcset-' + l); });
    document.querySelectorAll('[data-href-' + l + ']').forEach(function (el) { el.href = el.getAttribute('data-href-' + l); });
    document.querySelectorAll('.g-lang button').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.lang === l ? 'true' : 'false'); });
    var t = D.page_title && pick(D.page_title, l); if (t) document.title = t + ' · GLHAC';
    var n = document.querySelector('.g-ennote'); if (n) n.hidden = !(l === 'en' && document.body.hasAttribute('data-en-fallback'));
    try { localStorage.setItem(KEY, l); } catch (e) {}
  }
  document.querySelectorAll('.g-lang button').forEach(function (b) { b.addEventListener('click', function () { apply(b.dataset.lang); }); });
  var bg = document.querySelector('.g-burger'), menu = document.querySelector('.g-menu');
  if (bg) bg.addEventListener('click', function () { var o = menu.classList.toggle('open'); bg.setAttribute('aria-expanded', o); });
  // tabs
  document.querySelectorAll('.g-tabs').forEach(function (tabs) {
    tabs.querySelectorAll('[data-tab]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        tabs.querySelectorAll('[data-tab]').forEach(function (x) {
          x.setAttribute('aria-selected', x === btn ? 'true' : 'false');
          var p = document.querySelector('[data-panel="' + x.dataset.tab + '"]'); if (p) p.hidden = x !== btn;
        });
      });
    });
  });
  // 서류 필터 (브랜드사 = 공통 서류만)
  document.querySelectorAll('input[name=dtype]').forEach(function (r) {
    r.addEventListener('change', function () { var brand = r.value === 'brand' && r.checked;
      document.querySelectorAll('.g-doc').forEach(function (d) { d.style.display = brand && d.dataset.type === 'maker' ? 'none' : ''; }); });
  });
  // 흐름도 단계 링크: #step-05 로 들어오면 해당 아코디언 열기
  if (location.hash.indexOf('#step-') === 0) { var s = document.querySelector(location.hash); if (s) s.open = true; }
  // 사진 확대
  document.querySelectorAll('.g-lb').forEach(function (a) {
    a.addEventListener('click', function (e) {
      e.preventDefault();
      var group = Array.prototype.slice.call(document.querySelectorAll('.g-lb[data-group="' + a.dataset.group + '"]')).map(function (x) { return x.getAttribute('href'); });
      var i = group.indexOf(a.getAttribute('href'));
      var box = document.createElement('div'); box.className = 'g-lbx';
      box.innerHTML = '<img alt=""><button class="x" aria-label="close">×</button>' + (group.length > 1 ? '<button class="p" aria-label="prev">‹</button><button class="n" aria-label="next">›</button>' : '');
      var img = box.querySelector('img'); function show() { img.src = group[i]; } show();
      box.addEventListener('click', function (ev) {
        if (ev.target.classList.contains('p')) { i = (i - 1 + group.length) % group.length; show(); }
        else if (ev.target.classList.contains('n')) { i = (i + 1) % group.length; show(); }
        else if (ev.target !== img) box.remove();
      });
      document.body.appendChild(box);
    });
  });
  if (new URLSearchParams(location.search).get('preview') === '1') document.body.classList.add('g-preview');
  apply(current());
})();
