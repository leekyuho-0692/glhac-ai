/* GL HAC 하위 페이지 공통 스크립트: 언어 전환(KO/EN/ID), 모바일 메뉴, 탭, 서류 필터, 사진 확대 */
(function () {
  var KEY = 'glhac-language';
  // 승인된 하위 페이지만 추가한다. 홈 glhac-kegiatan-menu의 목록도 동일하게 유지한다.
  var PUBLISHED = ['/keunggulan/','/struktur/','/auditor/','/kegiatan/','/halal-haram/','/regulasi/','/prosedur/','/biaya/','/ketentuan-logo/','/cakupan/','/layanan-kontak/','/berita/'];
  function allowed(href) {
    var url = new URL(href, location.href);
    if (url.origin !== location.origin && !/^(www\.)?glhac\.com$/.test(url.hostname)) return true;
    var path = url.pathname.replace(/\/index\.html$/, '/').replace(/\/+$/, '') + '/';
    // 기존 홈 앵커, 게시판, 이미지/다운로드 파일은 페이지 승인 목록과 무관하다.
    return path === '/' || path === '/board/' || /\.[^/]+\/$/.test(path) || PUBLISHED.indexOf(path) !== -1;
  }
  function publicLinks() {
    var ref = new URLSearchParams(location.search).get('ref') || '';
    ref = /^[A-Za-z0-9-]+$/.test(ref) ? ref.toUpperCase() : '';
    document.querySelectorAll('a[href], a[data-page-href]').forEach(function (a) {
      var href = a.getAttribute('data-page-href') || a.getAttribute('href');
      var visible = allowed(href);
      if (!visible || a.hasAttribute('data-page-href')) {
        a.setAttribute('data-page-href', href);
        a.hidden = !visible;
        if (visible) a.setAttribute('href', href);
        else a.removeAttribute('href');
      }
      if (visible && ref) {
        var url = new URL(href, location.href);
        if ((url.origin === location.origin && !/\.[^/]+$/.test(url.pathname))
            || url.hostname === 'glhac.co.kr') {
          url.searchParams.set('ref', ref);
          a.href = url.href;
        }
      }
    });
    document.querySelectorAll('.g-item').forEach(function (item) {
      item.hidden = item.querySelector(':scope > a').hidden;
    });
  }
  var D = {};
  try { D = JSON.parse(document.getElementById('i18n').textContent); } catch (e) {}
  function pick(v, l) { if (!v) return null; var s = v[l]; if (s === null || s === undefined || s === '') s = v.id || v.ko; return s; }
  function current() {
    var q = new URLSearchParams(location.search).get('lang');
    if (q && /^(ko|en|id)$/.test(q)) return q;
    try { var saved = localStorage.getItem(KEY); return /^(ko|en|id)$/.test(saved) ? saved : 'ko'; } catch (e) { return 'ko'; }
  }
  function apply(l) {
    if (!/^(ko|en|id)$/.test(l)) l = 'ko';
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
    if (new URLSearchParams(location.search).has('lang')) {
      var url = new URL(location.href); url.searchParams.set('lang', l);
      history.replaceState(null, '', url);
    }
    publicLinks();
  }
  document.querySelectorAll('.g-lang button').forEach(function (b) { b.addEventListener('click', function () { apply(b.dataset.lang); }); });
  var bg = document.querySelector('.g-burger'), menu = document.querySelector('.g-menu');
  function setSub(item, open) {
    item.toggleAttribute('data-sub-open', open);
    item.toggleAttribute('data-sub-dismissed', !open);
    item.querySelector('.g-sub-toggle').setAttribute('aria-expanded', String(open));
  }
  function closeMenu() {
    if (!menu) return;
    menu.classList.remove('open');
    if (bg) bg.setAttribute('aria-expanded', 'false');
    menu.querySelectorAll('.g-item').forEach(function (item) { setSub(item, false); });
  }
  if (bg && menu) {
    menu.id = 'glhac-sub-nav'; bg.setAttribute('aria-controls', menu.id);
    bg.addEventListener('click', function () { var o = menu.classList.toggle('open'); bg.setAttribute('aria-expanded', String(o)); });
    menu.addEventListener('click', function (e) { if (e.target.closest('a[href]')) closeMenu(); });
    document.addEventListener('click', function (e) {
      if (!menu.contains(e.target) && !bg.contains(e.target)) closeMenu();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        var open = menu.classList.contains('open'); closeMenu();
        if (open) bg.focus();
      }
    });
    menu.querySelectorAll('.g-item').forEach(function (item, index) {
      var sub = item.querySelector('.g-sub'), top = item.querySelector(':scope > a');
      var toggle = document.createElement('button');
      toggle.className = 'g-sub-toggle'; toggle.type = 'button';
      top.id = 'glhac-sub-label-' + index; sub.id = 'glhac-submenu-' + index;
      toggle.setAttribute('aria-labelledby', top.id);
      toggle.setAttribute('aria-controls', sub.id); toggle.setAttribute('aria-expanded', 'false');
      item.insertBefore(toggle, sub);
      toggle.addEventListener('click', function () {
        setSub(item, !item.hasAttribute('data-sub-open'));
      });
      item.addEventListener('mouseenter', function () { if (innerWidth > 1280) setSub(item, true); });
      item.addEventListener('mouseleave', function () { if (innerWidth > 1280) setSub(item, false); });
      item.addEventListener('focusin', function (e) {
        if (innerWidth > 1280 && e.target !== toggle) setSub(item, true);
      });
      item.addEventListener('focusout', function (e) { if (!item.contains(e.relatedTarget)) setSub(item, false); });
      item.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && item.hasAttribute('data-sub-open')) {
          e.preventDefault(); e.stopPropagation(); top.focus(); setSub(item, false);
        }
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault(); setSub(item, true);
          var links = Array.from(sub.querySelectorAll('a[href]:not([hidden])'));
          var index = links.indexOf(document.activeElement);
          var next = index < 0 ? (e.key === 'ArrowDown' ? 0 : links.length - 1)
            : (index + (e.key === 'ArrowDown' ? 1 : links.length - 1)) % links.length;
          if (links[next]) links[next].focus();
        }
      });
    });
  }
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
